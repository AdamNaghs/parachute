"""Entry point, state machine, usage guard and usage ledger. OWNER: task T4."""
import argparse
import copy
import dataclasses
import json
import math
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import numpy as np

from parachute import config, keyboard, overlay, settings, skydive
from parachute.audio import SAMPLE_RATE, Live, Mic, Vad, record_utterance, wait_for_speech
from parachute.config import debug
from parachute.ledger import Ledger, report
from parachute.wake import LOOP_RUN, WakeSpotter, loop_counts, parse_command, stop_prefix

POLL_S = 1.0
KEEP_WARM_S = 300  # K1: silent warm decode after this long idle so model pages aren't swapped out
HIDE_RETRY_EVERY_S = 1.0  # P5: a panel end_session left on screen is hidden again this often (start to start)...
HIDE_RETRY_FOR_S = 6.0  # ...this long (live: Skydive ignored a hide right after a stop, not 8 s later); then its icon
LATE_OPEN_WATCH_S = 6.0  # A1 #5: watch window for a cancelled open whose panel appears late
REWAKE_MAX = 2  # L1b: re-chimes in a row for a follow-up that is only the wake word, then no_followup
AX_HINT = ("Grant Accessibility: System Settings > Privacy & Security > Accessibility, "
           "for the app Parachute runs in (e.g. Terminal).")


def _chime() -> None:
    """Blocks until playback ends, so the follow-up never hears it (its frames are drained after)."""
    subprocess.run(["afplay", "/System/Library/Sounds/Tink.aiff"], check=False)


class _Early:
    """S1 (skydive.start_while_talking), one wake. S1c "muted first": Skydive opens mid-speech and is muted at once.
    S1h: the command words are typed into its composer as they're decoded, with no Return; the moment Skydive's
    capture is ready, Return and unmute at once with no chime so Skydive hears the rest live. Shared by the capture
    (fed, audio), the live worker (the confirmation) and the pool (steps 1-3); each field has one writer."""

    def __init__(self):
        self.fed = (0, 0.0, 0)  # (samples the capture has fed, clock() when its newest block came, samples fed by the
        # end of its last block the VAD called speech): one tuple, so a reader never sees half an update
        self.live = self.opened = self.preparing = self.audio = None  # Live worker; confirm job; KWS open job; audio
        self.early_open = self.early_open_wasted = False  # S1f item 9: opened at the KWS trigger; wasted on no confirm
        self.t_open_done = self.open_wait_s = self.early_mute_fail = None  # S1f item 9
        self.prep_failed = self.cleaned = self.voice_attempted = self.show_requested = False  # A1 #3-#5, #7
        self.t_kws = self.t_confirm = self.t_open = self.t_mic_on = self.t_muted = self.t_unmute = None  # S1e: the
        # stages: the KWS trigger, the stream's confirmation, the panel up, ensure_voice True, the mute, the unmute
        self.mute_fail = self.connect_s = self.mute_s = None  # S1e: skydive.mute()'s fail label; how long it read
        # Skydive connecting; ensure_voice to the confirmed mute
        self.mute_presses = None  # S1f: Mute presses (Skydive may ignore one)
        self.mute_buttons = None  # S1g: voice-group AXButton descriptions when confirm didn't see Unmute
        self.cancel = False  # S1e: _early_finish (a stop phrase or false trigger) or an error: the mute wait ends now
        self.t_box = None  # S1e: the first box shown for this wake (clock); None: off or never shown
        self.cut_end_s = self.unmute_at = None  # S1h: last typed word's audio end (s); unmute press (samples)
        self.t_ready = self.cut_to_unmute_s = None  # S1h: capture ready (clock); cut end -> Unmute press (s)
        self.held_back = 0  # S1h: 1 if the handover held back the last word (within HOLD_BACK_S of audio end)
        self.drafted = None  # S1d: what the rounds put in the composer and nothing has sent yet (memory only)
        self.handover = None  # S1h: "ready" (Return + unmute once capturing) or "end" (the rest typed, Return)
        self.rounds = 0  # S1d: typing rounds
        self.decode_s = self.type_s = 0.0  # S1d: the rounds' decodes and type_draft calls, in total
        self.return_to_unmute_s = None  # S1h: from just before Return to the Unmute press
        self.stop = threading.Event()  # set by _listen: the utterance is over, the pool's waits end, nothing more is
        # typed from it
        self.chimed = False  # one chime a wake: S1c's at the unmute; S1b's once the mute failed, or else _early_finish
        self.step, self.prefix_words, self.prefix_typed, self.return_ok = "open", 0, False, False
        self.mute_failed = self.captured_while_muted = self.typed_all = self.unmuted = False
        self.ready_wait_s = None  # S1c: from ensure_voice to the end of the ready wait
        self.unmute_via = "none"  # S1c: the button the unmute pressed: "unmute", "speak" or "none"

    def sample_at(self, t: float) -> float:
        """The capture's sample at clock t. Word times are seconds of the captured audio; the capture had fed n
        samples when its newest block came, at `at`; sounddevice hands a block over once its 0.1 s is full and the
        capture keeps up (the VAD takes ~1 ms a block), so the audio at t ends (t - at) s later. CoreAudio's own input
        latency (~10 ms, not visible here) is left out: far below half a word."""
        n, at, _ = self.fed
        return n + (t - at) * SAMPLE_RATE


class _Hiding:
    """P5: a session ended with Skydive's panel still on screen. Each try (hide_again) runs on Controller.hider, a
    worker thread, which makes every Skydive call; the poll (the audio loop's POLL_S timer) only schedules tries and
    reads their results. The session_end event (end) is logged once it settles: the panel's gone, the tries are
    over, or they were cancelled (a wake word, Parachute quitting), or Skydive turned busy."""

    def __init__(self, end: dict, now: float):
        self.end, self.started, self.next_at = end, now, now + HIDE_RETRY_EVERY_S
        self.cancel, self.job, self.last = skydive.HideCancel(), None, False  # last: the menu bar icon's try


class Controller:
    """IDLE until a command opens Skydive (ACTIVE). The session ends on "Computah, stop", on shutdown, when
    Skydive is done (not busy for done_grace_s after it was busy), or when it never looked busy for
    idle_timeout_s after the command (trivial answers never do). While Skydive works, time never ends the session.
    If an answer or question is drawn on screen when it's done, the panel stays up until reply_linger_s after the
    task ended (so max(done_grace_s, reply_linger_s) in all; less if the overlay goes; a wake word cancels it). If end_session reports "busy" (Skydive ignores Control+Space
    while busy), that counts as busy just now: the session stays ACTIVE and the done rule ends it later.

    delivery = "voice" (the default): Skydive only listens after Parachute's chime. The wake utterance is captured
    and transcribed as always. A bare wake word: Skydive opens, its stale draft is cleared, its mic goes on, the chime
    says "talk", and it is muted the moment the local VAD hears the end of speech. One breath ("Computah, open
    Safari"): typed if the keyboard helper answers, else the same listen flow with "say it again" on the menu.

    Every POLL_S it also polls Skydive's mic: counts listening seconds and runs the guard. Skydive errors are
    logged and never stop the daemon.
    """

    def __init__(self, cfg, mic, spotter, vad, transcriber, sky, ledger, clock=time.monotonic, chime=_chime):
        self.cfg, self.mic, self.spotter, self.vad = cfg, mic, spotter, vad
        config.set_live(cfg)  # config.debug() reads log.debug from this live object at every call
        self.stt, self.sky, self.ledger, self.clock, self.chime = transcriber, sky, ledger, clock, chime
        now = clock()
        self.wake = copy.copy(cfg.wake)  # the running wake word: the spotter was built with it; a new one needs a restart
        self.active = self.paused = False  # paused (menu bar): wake words are ignored; polls and the guard still run
        self.busy_now = False  # Skydive busy at the last poll, for status() (which never asks Skydive itself)
        self.billed_s = 0.0  # this session: seconds Skydive was busy or listening (what OpenAI bills)
        self.last_error = self.last_error_ts = None  # short fixed text for the menu bar: never str(e) (may hold text)
        self.thread = None  # the loop's thread under `parachute app`; None when the loop runs on the main thread
        self.loading = None  # the menu's text while Whisper loads (`parachute app`), else None
        self._down, self._down_lock = False, threading.Lock()
        self._end_lock = threading.Lock()  # A1 #4: one owner for final _end
        self._pre_confirm_hide = False  # A1 #4: P5-only hide policy until resolved or voice attempted
        self._active_early = None  # A1 #4: speculative early open still in progress
        self._late_open_until = None  # A1 #5: watch for a cancelled open appearing late
        self.session_start = self.last_command = self.last_busy = 0.0
        self.busy_seen = False  # Skydive looked busy since the last command
        self.linger_until = None  # reply linger deadline
        self.held = None  # busy_wake "queue": the command to send when Skydive is done (memory only, never logged)
        self.live_shown = None  # T1b: what the live box shows, (final, draft); None: it isn't up
        self.live_anchor = None  # Skydive's frame for this command; None: not up (yet), the box uses the run's last
        self.last_speech = self.last_guard = self.last_poll = self.mic_on_since = now
        self.mic_on = self.we_muted = False  # we_muted: our own ensure_typing since the last poll
        self.voice_window = False  # delivery=voice: from our ensure_voice to our mute, Skydive listening is ours
        self.mute_at = None  # S1: clock() when on_block mutes Skydive (the early_voice mute, put off); None: none
        self._pending_early = None  # S1d: the _Early whose early_voice waits for the put-off mute (gap_words after it)
        self.voiced = False  # we turned Skydive's mic on in this session: the guard leaves it, _end turns it off
        self.notice = None  # fixed text for the menu's status line while it applies (VOICE_REPEAT), else None
        self.usage = None  # Skydive's last usage reading (status["usage"]); main() loads the saved one
        self.usage_read_at = None  # clock() of the last read: at most one per USAGE_EVERY_S
        self.bad_mode_logged = False
        self.mic_s_session = self.mic_s_outside = 0.0
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="skydive")  # prewarm: opens Skydive while Whisper
        # transcribes; S1: steps 1-3 while the user talks
        self.hiding = None  # P5: the tries at a panel left on screen (_Hiding), else None
        self.hider = ThreadPoolExecutor(1, thread_name_prefix="hide")  # P5: runs those tries off the audio loop
        self.warm_job = None  # K1: in-flight keep-warm future, at most one
        self.warmer = ThreadPoolExecutor(1, thread_name_prefix="stt-warm")  # K1: never self.pool or the audio loop

    def on_block(self, block) -> None:
        if self.vad.is_speech(block):
            self.last_speech = self.clock()
        if self.mute_at is not None and self.clock() >= self.mute_at:
            self._late_mute()
        if self.spotter.feed(block) and not self.paused:  # paused ignores every wake, "Computah, stop" too
            self._on_wake()
        now = self.clock()
        if now - self.last_poll >= POLL_S:
            self._poll(now)

    def run(self) -> None:
        """Feed mic blocks to on_block until the stream ends, Ctrl+C or shutdown(); then shut down."""
        with self.mic:
            try:
                for block in self.mic.blocks():
                    if self._down:
                        break
                    self.on_block(block)
            except KeyboardInterrupt:
                pass
            except Exception as e:
                self.last_error, self.last_error_ts = f"listener stopped ({type(e).__name__})", time.time()
                raise
            finally:
                self.shutdown()

    def shutdown(self) -> None:
        """Idempotent, from any thread: stop the loop, close the mic stream, end the session like exit always did."""
        with self._down_lock:
            if self._down:
                return
            self._down = True
        if self._active_early is not None:  # A1 #4: cancel an in-flight speculative open before joining
            self._active_early.cancel = True
        close = getattr(self.mic, "__exit__", None)  # ends mic.blocks(); run()'s own __exit__ is then a no-op
        if close:
            close(None, None, None)
        if self.thread and self.thread is not threading.current_thread():
            # shortcut: if the loop is stuck past 10 s (e.g. mid-transcription) we end the session alongside it
            self.thread.join(10)
        self.warmer.shutdown(wait=False, cancel_futures=True)  # K1: never wait on an idle warm decode
        self._cancel_hide("exit")
        if self.active:
            self._end("exit", minimize_only=self._pre_confirm_hide)
        self._flush_mic()

    def restart(self) -> None:
        """Menu bar "Restart": shut down, then re-run the same command (settings.json is re-read at startup)."""
        self.shutdown()
        exe = _binary()
        os.execv(exe, [exe, *sys.orig_argv[1:]])

    def apply_settings(self) -> None:
        """Menu bar (main thread): re-read settings.json into cfg. Attribute updates only, never Skydive.
        busy_wake, mic_while_busy, prewarm and reply_linger_s are re-read from cfg each time; wake.word waits for a
        restart (self.wake)."""
        self.paused = settings.apply_overrides(self.cfg).get("paused", False)

    def warm_then_run(self, banner: str) -> None:
        """Load (or download) Whisper, then run(). Under `parachute app` this is the loop thread, so the menu is up
        first and says "loading"; wake words are only heard once Whisper is loaded (the mic opens in run())."""
        try:
            self.stt.warm()
        except Exception as e:
            menu = getattr(e, "menu", None)  # a fixed text the error carries (SEC2's model check)
            failed = menu or f"speech model failed to load ({type(e).__name__})"  # the type only: text may hold paths
            self.last_error, self.last_error_ts = failed, time.time()
            if not menu and (self.loading or "").startswith("Downloading"):  # first use of this model: no fallback, say which
                from parachute.stt import download_error  # lazy, like Transcriber: MLX is loaded by now
                self.last_error = download_error(getattr(self.stt, "model", self.cfg.stt.model))
            raise RuntimeError(failed) from None
        finally:
            self.loading = None
        if not self._down:  # Quit while loading: never open the mic
            print(banner, flush=True)
            self.run()

    def status(self) -> dict:
        """Menu bar (main thread, every second): values cached by the loop's last poll, never Skydive/AX calls."""
        stopped = self.thread is not None and not self.thread.is_alive()  # a dead listener is never "Listening"
        state = ("stopped" if stopped else "loading" if self.loading else "paused" if self.paused else
                 "busy" if self.active and self.busy_now else "session" if self.active else "idle")
        return {"state": state, "last_error": self.last_error, "last_error_ts": self.last_error_ts,
                "wake_word": self.wake.word, "loading": self.loading, "notice": self.notice, "usage": self.usage}

    def _listen(self, followup: bool = False, live_wake=None, early=None) -> str | None:
        """Record and transcribe one utterance. followup (after the bare wake word's chime): only audio from after
        the chime counts (the lookback still holds the wake word), and None if nobody speaks within
        capture.followup_wait_s. live_wake (T1b; the running wake config): show what's heard while it's said, if
        the box is on (_shows_box) and the model is Parakeet (T1b-2: Whisper shows only the final text, via finish).
        early (S1, an _Early): the live stream confirms the wake word instead, and Skydive opens mid-speech. With the
        box on (S1e): the confirmed partial shows at once (_early_confirm), then each typing round's draft
        (_early_rounds), then _early_finish shows the whole command; the stream itself ends at the confirmation (the
        rounds' decodes need the model)."""
        c = self.cfg.capture
        if followup:
            self.mic.drain()
            if not wait_for_speech(self.mic, self.vad, getattr(c, "followup_wait_s", 5.0)):
                return None
        live = feed = None
        if early is not None:
            live = early.live = Live(self.stt, lambda final, draft: self._early_confirm(final + draft, live_wake,
                                                                                         early))
            feed = lambda block, speech: self._early_feed(early, live_wake, block, speech)  # noqa: E731
        elif live_wake is not None and self._shows_box() and self.stt.backend == "parakeet":
            live = Live(self.stt, lambda final, draft: self._live_text(final, draft, live_wake, followup))
            feed = live.feed
        try:
            audio = record_utterance(self.mic, self.vad, c.end_silence_s, c.max_command_s, *([feed] if feed else []))
        finally:
            self.last_speech = self.heard_at = self.clock()  # before close(): its wait counts in stt_s and latency_s
            if early is not None:
                early.stop.set()  # S1: the pool's waits end now; it types nothing more from this utterance
            if live:
                live.close()  # the stream is closed: the batch transcription has the model
        if early is not None:
            early.audio = audio  # S1c: gap_words counts its words
        text = self._transcribe(audio)
        self.stt_s = self.clock() - self.heard_at
        return text

    def _transcribe(self, audio) -> str:
        """stt, plus the L1 loop check: a transcript with LOOP_RUN+ identical words in a row (any wake word counting
        as one) logs stt_loop, counts only; parse_command cuts the loop from the command."""
        text = self.stt.transcribe(audio)
        words, run = loop_counts(text, self.wake)
        if run >= LOOP_RUN:
            self.ledger.log("stt_loop", words=words, run=run)
            debug(lambda: f"stt_loop: {words} words, longest run {run}")
        return text

    def _live_text(self, final: str, draft: str, w, followup: bool) -> None:
        """T1b, on the live worker: show what's heard once it reads as a command, by the final text's own checks (the
        wake word, L1's loop guard, S1c's short command, stop phrases), the wake word stripped. A bare wake, a stop
        phrase or the start of one, a short command or a false trigger never shows. The text is never logged."""
        text = (final + draft).strip()
        parsed = parse_command(text, w, quiet=True) or (parse_command(f"{w.word}, {text}", w, quiet=True) if followup
                                                         else None)
        if not parsed or parsed[0] != "command" or stop_prefix(parsed[1], w):
            return
        rest, tail = parsed[1].strip(), draft.strip()
        shown = (rest[:-len(tail)].rstrip(), " " + tail) if tail and len(rest) > len(tail) and rest.endswith(tail) \
            else (rest, "")
        if self.live_anchor is None:  # T1b-3: a passive AX read per preview only until Skydive's frame is known
            self.live_anchor = self.sky.frame()
        overlay.show(*shown, self.live_anchor)
        self.live_shown = shown

    def _shows_box(self) -> bool:
        """V1: Typed mode always shows the box below Skydive; Voice mode follows stt.live_transcript."""
        return self.cfg.skydive.delivery == "text" or self.cfg.stt.live_transcript

    def _live_finish(self, text: str) -> None:
        """Show the final command text for 2 s below Skydive, moving the box if Skydive moved or wasn't placed yet."""
        anchor = self.sky.frame()  # T1b-3: Skydive may still have been animating; None: the run's last spot
        if anchor is not None and (not self.live_shown or anchor != self.live_anchor):
            self.live_anchor = anchor  # below Skydive: moves a box that is up; places Whisper's (no previews)
            overlay.show(text, "", anchor)
        overlay.finish(text, 2.0)
        self.live_shown = None

    def _hide_box(self) -> None:
        overlay.hide()
        self.live_shown = None

    def _live_off(self) -> None:
        if self.live_shown:  # shown but not typed: a bare wake, stop, short command, false trigger or error
            overlay.hide()
            self.live_shown = None

    def _on_wake(self) -> None:
        self._late_open_until = None  # A1 #5: a new wake adopts any late-appearing panel
        self._cancel_hide("wake")  # P5: never hide the panel the new session is opening
        self._late_mute()  # S1: a mute still put off happens now, before this wake reads or presses anything
        self.live_shown, self.live_anchor = None, None
        try:
            self._wake_flow()
        finally:
            self._live_off()

    def _wake_flow(self) -> None:
        t_kws = self.clock()  # S1e: the KWS trigger (after _on_wake's P5 cancel and any put-off S1 mute)
        # word + aliases: the ones the spotter was built with (a restart applies new ones); the rest is live
        w = dataclasses.replace(self.cfg.wake, word=self.wake.word, aliases=self.wake.aliases)
        self.ledger.log("wake")
        self.linger_until = None  # never hide the reply while the user may be answering it
        sky_busy = self.sky.busy()  # in our session or not: a busy Skydive is never opened, focused or typed into
        busy = sky_busy and self.cfg.skydive.busy_wake  # "listen" | "queue" | falsy
        voice = self._voice()
        if busy == "queue" and voice:  # audio can't be queued: Skydive hears the follow-up now, as with "listen"
            busy = "listen"
        heard_by_skydive = voice and not sky_busy  # voice delivery: classify the wake first, Skydive listens after
        if busy == "listen":  # open Skydive's mic now, while the user is still talking
            was_on = False
            try:  # ensure_voice would Control+Space a hidden panel: never while busy
                was_on = self.sky.mic_active()  # Skydive's own state, read before we press anything
                listening = self.sky.is_visible() and bool(self.sky.ensure_voice())
            except (RuntimeError, PermissionError) as e:
                self._error("ensure_voice", e)
                listening = False
            self.ledger.log("busy_listen", listening=listening, **(self._adopt() if listening else {}))
            self.voiced = self.voiced or listening
            if listening and not was_on:  # already listening (mic_while_busy): no chime, just keep talking
                self.chime()
            elif not listening:
                busy = "queue"
        early = _Early() if self._starts_while_talking(voice, sky_busy) else None  # S1
        if early:
            early.t_kws = t_kws  # S1e: confirm_s and first_box_s count from the KWS trigger
            if self.sky.is_running() and not self.sky.is_visible():  # A1 #5: never cold-launch before confirm
                early.early_open = True
                self._pre_confirm_hide = True  # A1 #4: P5-only until resolved or voice attempted
                self._active_early = early
                early.preparing = self.pool.submit(self._early_prepare, early)
        warm = warm_at = None
        if self.cfg.skydive.prewarm and not early and not sky_busy and not self.active and not self.sky.is_visible():
            self._flush_mic()
            warm, warm_at = self.pool.submit(self._prewarm), self.clock()
        busy_box = busy == "listen"
        live_wake = w if (not busy or busy_box) else None
        try:
            text = self._listen(live_wake=live_wake, early=early)
            if early and early.opened:
                return self._early_finish(early, text, w)
        except BaseException:  # S1d: the capture or the transcription failed: no draft or open mic outlives it
            if early and (early.opened or early.preparing):
                early.cancel = True  # S1e: a mute still waiting for Skydive's connection ends now
                if early.opened:
                    try:
                        early.opened.result()  # the rounds end at e.stop (_listen set it): wait for one in flight
                    except Exception:
                        pass  # the open's own error: the one raised here is reported
                    self._voice_mute()
                    self._early_clear(early)
                    skydive.drop_writing()
                else:
                    self._early_abort(early, "error")
            raise
        early_pre = bool(early and early.preparing and not early.opened)  # S1f item 9: opened, never confirmed
        parsed = None if text is None else parse_command(text, w)
        if early_pre and parsed and parsed[0] == "command":  # A1 #2: stay in S1, join open, never send_command
            early.t_confirm = early.t_confirm or self.clock()
            early.opened = early.preparing
            return self._early_finish(early, text, w)
        if early_pre and parsed and parsed[0] == "wake":  # A1 #2: join open, stay in S1 (no unrestricted clear)
            early.t_confirm = early.t_confirm or self.clock()
            early.opened = self.pool.submit(self._early_open, early, w)
            return self._early_finish(early, text, w)
        if parsed == ("wake", "short_command"):  # "Compute a": a bare wake (reason only; the text is debug-only)
            self.ledger.log("short_command")
        if parsed and parsed[0] == "wake" and not heard_by_skydive:  # bare "Computah": chime, then the command
            if not sky_busy and self.sky.is_visible():  # never take focus from a task Skydive is doing
                self.sky.focus_composer()  # AX only; never raises. send_command regrabs again before typing
            if busy != "listen":  # listen already chimed (or Skydive was already listening)
                self.chime()
            for rechimes in range(REWAKE_MAX + 1):
                text = self._listen(followup=True, live_wake=live_wake)
                again = text is not None and parse_command(text, w)
                if not (again and again[0] == "wake"):
                    break
                if rechimes == REWAKE_MAX:  # still only the wake word: give up quietly, like silence
                    text = None
                    break
                self.ledger.log("rechime")  # L1b: "Computah" said again after the chime; chime and wait again
                overlay.hide()  # T1b: never a live box across a re-chime
                self.live_shown = None
                if busy != "listen":
                    self.chime()
            parsed = None if text is None else again or parse_command(f"{w.word}, {text}", w)
        times = {"open_s": 0.0, "ensure_typing_s": 0.0, "type_s": 0.0}  # where latency_s went (no text)
        if warm:
            try:
                self._timed(times, "open_s", warm.result)  # re-raises a prewarm error; the wait is what latency sees
            except (RuntimeError, PermissionError) as e:
                self._error("prewarm", e)
                return self._end("error")
        if text is None:  # "Computah", then nothing: quietly back to listening for the wake word
            if busy_box and self._shows_box():
                self._hide_box()
            if early_pre:
                return self._early_abort(early, "no_followup")
            self.ledger.log("no_followup")
            return self._waste(warm_at)
        if parsed is None or (parsed[0] == "wake" and not heard_by_skydive):
            if busy_box and self._shows_box():
                self._hide_box()
            if early_pre:
                return self._early_abort(early, "false_trigger", text=text)
            self.ledger.log("false_trigger", text=text)
            return self._waste(warm_at)
        kind, cmd = parsed
        if kind == "stop" and warm:  # nothing was open before the prewarm: no task to stop
            return self._waste(warm_at)
        if kind == "stop":
            if busy_box and self._shows_box():
                self._hide_box()
            if early_pre:
                return self._early_abort(early, "stop")
            if not self.active and not (self.sky.is_visible() or self.sky.launcher_on_screen()):  # nothing to stop
                self.ledger.log("stop_ignored")
                return
            try:
                self.sky.stop_task()
            except (RuntimeError, PermissionError) as e:
                self._error("stop_task", e)  # still end the session: that's what "stop" asks for
            return self._end("stop")
        if heard_by_skydive:  # never turn Skydive's mic on during or for speech it would only hear part of
            debug("voice: classified as " + ("a bare wake word" if kind == "wake" else "one breath (wake + command)"))
            if kind == "command" and self._helper_answers():
                debug("voice: one breath: typed_fallback through the keyboard helper; Speak never pressed")
                return self._command(cmd, times, warm, warm_at, delivery="typed_fallback")
            if kind == "command":
                debug("voice: one breath with no keyboard helper: asking the user to say it again after the chime")
            self._live_off()  # Skydive hears it: the box goes before its session starts
            return self._voice_wake(w, warm_at, repeat=kind == "command")
        if busy == "listen":  # Skydive heard it by voice: typing it too would deliver it twice
            if busy_box and self._shows_box():
                self._live_finish(cmd)
            return
        if busy == "queue" and voice:  # Skydive couldn't listen and a spoken command can't be typed: dropped
            self.ledger.log("busy_dropped", **self._adopt())
            # never silent; no error sound exists (the only one is the "talk now" chime), so the menu says it
            self.last_error, self.last_error_ts = BUSY_DROPPED, time.time()
            return
        if busy == "queue":  # sent when the done rule fires; a newer command replaces it
            self.held = cmd
            self.ledger.log("queued", **self._adopt())
            return
        self._command(cmd, times, warm, warm_at)

    def _voice(self) -> bool:
        return getattr(self.cfg.skydive, "delivery", "voice") != "text"

    def _helper_answers(self) -> bool:
        """Asked at delivery time (the launch ping may be stale): can the keyboard helper type right now?"""
        try:
            reply = keyboard.ping(HELPER_PING_S)
        except RuntimeError as e:  # not installed, not running or too slow: ask the user to say it again instead
            reply = f"no answer ({e})"  # keyboard's own fixed messages: never user text
        debug(lambda: f"voice: keyboard helper ping ({HELPER_PING_S} s): {reply}")
        return reply == "OK ready"

    def _starts_while_talking(self, voice: bool, sky_busy: bool) -> bool:
        """S1 applies to this wake: the setting, voice delivery, an idle Skydive (the busy path is unchanged),
        Parakeet (its live stream confirms the wake word) and a keyboard helper that answers (it types the words
        Skydive missed). Each gate is checked only if the ones before it pass: with the setting off, nothing runs."""
        return bool(getattr(self.cfg.skydive, "start_while_talking", False) and voice and not sky_busy
                    and self.stt.backend == "parakeet" and self._helper_answers())

    def _early_confirm(self, text: str, w, e: "_Early") -> bool:
        """S1, on the live worker: the first partial that parse_command accepts with the wake word first (a bare
        wake or a command; never a stop phrase or the start of one) confirms the wake word, and Skydive opens now, on
        the pool. Stage 1 (the KWS) alone never opens it: a false trigger never starts billed listening. True ends
        the stream (the rounds' decodes need the model). S1e: the box (when on) shows the partial, the wake word
        stripped (empty for the wake word alone). The text is never logged."""
        parsed = parse_command(text.strip(), w, quiet=True)
        if not parsed or parsed[0] == "stop" or (parsed[0] == "command" and stop_prefix(parsed[1], w)):
            return False
        e.t_confirm = self.clock()
        e.opened = self.pool.submit(self._early_open, e, w)
        self._early_box(e, parsed[1] if parsed[0] == "command" else "")
        return True

    def _early_box(self, e: "_Early", text: str) -> None:
        """S1e: with the box on, show what's heard so far (the wake word stripped): the confirmed partial, then each
        round's draft. overlay.show is async on main, and no AX read here (the box sits at the run's last spot until
        _live_finish places it below Skydive): nothing on the pool waits for it. Never logged."""
        if not self._shows_box() or self.live_shown == (text, ""):
            return
        e.t_box = e.t_box or self.clock()
        self.live_shown = (text, "")
        overlay.show(text, "", self.live_anchor)

    def _early_feed(self, e: "_Early", w, block, speech: bool) -> None:
        """S1, the capture's on_block: feeds the stream and counts the capture's samples (the timebase)."""
        e.live.feed(block, speech)
        n = e.fed[0] + len(block)
        e.fed = (n, self.clock(), n if speech else e.fed[2])  # one assignment: the pool reads the triple

    def _early_mute_open(self, e: "_Early") -> bool:
        """S1f item 9: if opening left Skydive listening (remembered voice mode), mute at once (Mute, else
        ensure_typing). Never quits Skydive; returns False (with early_mute_fail set) if still listening."""
        if not self.sky.mic_active():
            return True
        fail, connect_s, presses = self.sky.mute(cancelled=lambda: self._down or e.cancel)
        e.connect_s, e.mute_presses = round(connect_s, 2), presses
        if fail or self.sky.mic_active():
            e.early_mute_fail = fail or "still_listening"
            try:
                return bool(self.sky.ensure_typing()) and not self.sky.mic_active()
            except Exception as err:
                debug(f"early: fallback mute failed: {type(err).__name__}")
                return False
        return True

    def _schedule_late_watch(self, e: "_Early") -> None:
        if e.show_requested and not self.sky.launcher_on_screen() and not self.sky.is_visible():
            self._late_open_until = self.clock() + LATE_OPEN_WATCH_S

    def _early_prepare(self, e: "_Early") -> None:
        """S1f item 9, on the pool from the KWS trigger: open Skydive, ensure_composer, mute if it came up listening,
        and clear only a Parachute-owned draft (item 10). Never calls ensure_voice."""
        if not self.active:
            self.active, self.session_start = True, e.t_kws
            self._flush_mic()
        if self._down or e.cancel:
            return
        e.step = "open"
        if not self.sky.is_visible():
            e.show_requested = True
            self.sky.open(cancelled=lambda: self._down or e.cancel)
        if self._down or e.cancel:
            if self.sky.mic_active() and not self._early_mute_open(e):
                e.prep_failed = True
                self._end("error", minimize_only=True, early=e)
            self._schedule_late_watch(e)
            return
        e.t_open, e.step = self.clock(), "ensure_composer"
        try:
            composer_ok = self.sky.ensure_composer()
        except Exception:
            if not self._early_mute_open(e):  # A1 #3: mute + P5 at once if composer raised while listening
                e.cancel, e.prep_failed = True, True
                self._end("error", minimize_only=True, early=e)
            raise
        if not self._early_mute_open(e):  # A1 #3: verify fallback mute; on failure veto confirm & P5 now
            e.cancel, e.prep_failed = True, True
            self._end("error", minimize_only=True, early=e)
            return
        if not composer_ok:
            raise skydive.NoComposer()
        if self._down or e.cancel:
            return
        skydive.drop_writing()  # A1 #6: never let a prior wake's _writing authorize this clear
        self._clear_draft(owned=True)  # item 10: never wipe unowned text before confirmation
        e.t_open_done = self.clock()

    def _early_abort(self, e: "_Early", reason: str, text: str | None = None) -> None:
        """S1f item 9: pre-confirmation exit (false trigger, no_followup, stop, error). Wait for the early open (after
        cancelling it), mute if listening (never quit), log on the existing end record, and hide via P5 only."""
        e.cancel = True
        failed = None
        try:
            e.preparing.result()
        except (RuntimeError, PermissionError) as err:
            failed = err
        except Exception as err:
            failed = RuntimeError(type(err).__name__)
        finally:
            skydive.drop_writing()  # A1 #6: expire partial-write authority on exit
        if self.sky.mic_active() and not e.early_mute_fail:
            if not self.sky.ensure_typing() and self.sky.mic_active():
                e.early_mute_fail = "still_listening"
        self._schedule_late_watch(e)
        meta = {"early_open": True, "open_s": None if e.t_open is None else round(e.t_open - e.t_kws, 2),
                **({"mute_fail": e.early_mute_fail} if e.early_mute_fail else {})}
        if failed is not None:
            self._error(e.step, failed, **meta)
            return self._end("error", minimize_only=True, early=e)
        if reason in ("false_trigger", "no_followup"):
            e.early_open_wasted = True
            meta["early_open_wasted"] = True
            self.ledger.log(reason, **({"text": text} if reason == "false_trigger" else {}), **meta)
        elif reason == "stop" and (self.sky.is_visible() or self.sky.launcher_on_screen()):
            try:
                self.sky.stop_task()
            except (RuntimeError, PermissionError) as err:
                self._error("stop_task", err)
        self._end(reason, minimize_only=True, early=e)  # P5 hide only, never minimize_verified's quit or failsafe

    def _early_open(self, e: "_Early", w) -> None:
        """S1c, on the pool (its one thread) while the user is still talking. Step 1: open Skydive (or wait for
        item 9's early open started at the KWS trigger), ensure_composer, clear Parachute's owned draft, turn voice
        on and mute it at once. Step 2: wait until its voice session looks ready. Step 3 (S1d):
        the typing rounds, then at the ready handover Return and unmute at once (no chime): Skydive hears the rest
        start. Unmutes nothing once the utterance is over (e.stop: _early_finish takes it from there,
        Skydive still muted) or Parachute quits. No _quiet_before_speak: in this mode the mic comes on mid-speech.
        A Mute press that still fails: S1b for this command, by voice: nothing typed, Skydive (listening anyway)
        hears the rest, the chime now, as busy_listen does; the words before its capture may be missed. Errors
        re-raise from e.opened.result(), with e.step."""
        if e.preparing is not None:
            e.preparing.result()
            e.open_wait_s = (0.0 if e.t_open_done is not None and e.t_open_done <= e.t_confirm
                             else round(max(0.0, self.clock() - e.t_confirm), 2))
            if self._down or e.cancel or e.prep_failed:
                return
            if not self.sky.is_visible():
                e.show_requested = True
                self.sky.open(cancelled=lambda: self._down or e.cancel)
                if self._down or e.cancel:
                    self._schedule_late_watch(e)
                    return
                e.t_open = e.t_open_done = self.clock()
        else:
            if not self.active:
                self.active, self.session_start = True, e.t_confirm
                self._flush_mic()
            if not self.sky.is_visible():
                e.show_requested = True
                self.sky.open(cancelled=lambda: self._down or e.cancel)
                if self._down or e.cancel:
                    self._schedule_late_watch(e)
                    return
            e.t_open, e.step = self.clock(), "ensure_composer"
            if not self.sky.ensure_composer():  # the voice pill that won't expand: no field for the prefix
                raise skydive.NoComposer()
            skydive.drop_writing()
            self._clear_draft(owned=True)  # item 10: never wipe unowned text
        if self._down or e.cancel:  # A1 #5: recheck cancel right before voice activation
            return
        e.step = "ensure_voice"
        e.voice_attempted = True  # A1 #7: confirmed Speak attempt -> normal verified cleanup even if it returns False
        self._pre_confirm_hide = False
        if not self.sky.ensure_voice(cancelled=lambda: self._down or e.cancel):
            if self._down or e.cancel:
                return
            raise RuntimeError("Skydive didn't start listening")
        e.t_mic_on, self.voice_window = self.clock(), True
        e.step = "mute"  # S1e: waits through a slow voice connection (skydive.mute), on this thread
        fail, connect_s, e.mute_presses = self.sky.mute(cancelled=lambda: self._down or e.cancel)
        e.connect_s = round(connect_s, 2)
        buttons = getattr(self.sky, "last_mute_buttons", None)
        e.mute_buttons = buttons if isinstance(buttons, list) else None
        if fail == "cancelled":  # a stop phrase, false trigger, error or quit while it connected: nothing typed;
            return  # _early_finish ends it (ensure_typing closes the voice, as ever)
        if fail:  # S1f (A1 #6): the panel read once more before the fallback; mute_fail kept
            e.mute_fail, after = fail, self.sky.voice_state()
            if after not in ("muted", "listening"):  # still connecting, or unknown: no chime; muted, ended (error)
                self._voice_mute()  # with VOICE_REPEAT (_early_finish)
                raise RuntimeError("Skydive's voice wasn't muted or listening")
            if after == "listening":  # S1b, logged as mute_failed, fallback "voice": no typing, no Return
                e.mute_failed, e.step = True, "voice"
                if not e.stop.is_set():  # over already: _early_finish chimes if the session goes on
                    self._early_chime(e)
                return
        e.t_muted, e.step = self.clock(), "ready"
        e.mute_s = round(e.t_muted - e.t_mic_on, 2)
        self._ready_wait(e)
        self._early_rounds(e, w)

    def _early_rounds(self, e: "_Early", w) -> None:
        """S1h (replaces S1d's pause handover), on the pool, Skydive muted, right after _ready_wait: hand over on the
        first decode that gives a sendable command, with no pause wait (a Return mid-speech is the point). Each round
        decodes all audio so far (timed_words) and holds back the last word if its end is within HOLD_BACK_S of the
        audio end (it may be cut off; Skydive hears it live). If the decode is a command (not a bare wake, a lone
        short word, or a stop phrase/prefix), type the delta, run the last-moment check (_early_ready), press Return,
        and press Unmute (else Speak) immediately with no chime; confirm listening afterwards. If not yet a sendable
        command, wait ROUND_S of new audio (typing any valid draft without Return) until one appears or the utterance
        ends (_early_finish handles the "end" path, bare wake, stop phrase or false trigger)."""
        last = None  # samples decoded on the last round
        while not (e.stop.is_set() or self._down):
            n, _, _ = e.fed
            if n == last or (last is not None and n - last < ROUND_S * SAMPLE_RATE):
                e.stop.wait(CAPTURE_POLL_S)  # returns at once when _listen sets it
                continue
            last, e.step, t0 = n, "prefix", self.clock()
            audio_end = n / SAMPLE_RATE
            words = self.stt.timed_words(e.live.audio()[:n])
            e.decode_s, e.rounds = e.decode_s + self.clock() - t0, e.rounds + 1
            held_back = 0
            if words and audio_end - words[-1][2] < HOLD_BACK_S - 1e-9:
                words = words[:-1]
                held_back = 1
            said = [word for word, _, _ in words]
            parsed = parse_command(" ".join(said), w, quiet=True)  # the final parse's rules: may it be sent?
            text = self._draft_text(said, parsed, w)
            if e.stop.is_set() or self._down:  # over during the decode: _early_finish takes it from here
                return
            if text and text != e.drafted:
                self._early_box(e, text)  # S1e: async on main, before the keys
                e.step, t0, e.drafted = "type_draft", self.clock(), text  # before: a failed type may leave keys
                self.sky.type_draft(text)  # RuntimeError: not typed (the field is cleared)
                e.type_s += self.clock() - t0
            if not (parsed and parsed[0] == "command" and text == parsed[1]):
                continue  # a bare wake so far, a lone short word, a stop phrase: wait for more, or the end
            if e.stop.is_set() or self._down:  # over while it typed: _early_finish takes it from here
                return
            cut_end_s = words[-1][2]
            e.step, t_return = "return", self.clock()
            sent = self.sky.submit_draft(text, lambda: self._early_ready(e, cut_end_s))
            if sent is None:  # _early_ready said no: the end or a quit
                return
            e.prefix_typed, e.prefix_words, e.return_ok = True, len(text.split()), sent
            if not sent:
                return
            e.drafted, e.handover, e.held_back = None, "ready", held_back
            if not (e.stop.is_set() or self._down):  # over during Return: Skydive would hear nothing more
                self._early_unmute(e, fast=True)
                if e.unmuted:
                    e.return_to_unmute_s = round(e.t_unmute - t_return, 2)
            return

    def _early_ready(self, e: "_Early", cut_end_s: float | None = None) -> bool:
        """S1h's last check before every Return (the ready handover's, the end's). skydive.submit_draft calls it
        after all of its AX reads (hidden, busy, exact field match, keyboard owner + frontmost), right before the
        key: memory reads only. False, no Return: Parachute quitting, or (on the ready handover) the utterance over
        (_early_finish sends the final text, or clears it). Left open: the key's own dispatch."""
        if self._down:
            return False
        if cut_end_s is None:
            return True
        if e.stop.is_set():
            return False
        e.cut_end_s = cut_end_s
        return True

    @staticmethod
    def _draft_text(said: list[str], parsed, w) -> str | None:
        """S1d: what goes in the composer: the command words, the wake word stripped. Never the short_command rule
        ("go …" keeps "go"); the handover still never sends a lone short word. None: nothing yet (a bare wake so
        far, a stop phrase or its start, a false trigger so far)."""
        cmd = parsed[1] if parsed and parsed[0] == "command" else None
        if parsed == ("wake", "short_command") and len(said) > 1 \
                and parse_command(" ".join(said[:-1]), w, quiet=True) == ("wake", ""):  # the wake word, then it
            cmd = said[-1]
        return cmd if cmd and not stop_prefix(cmd, w) else None

    def _early_clear(self, e: "_Early") -> bool:
        """S1d: a draft the rounds typed that nothing sent (a stop phrase, a false trigger, a bare wake, an error, a
        quit) is cleared with the existing clear (AX, no keys; its length is logged, never the text). The one layer
        that clears an S1 draft (skydive's typing never does), and only Parachute's own value (owned: skydive._owned;
        unknown or anyone else's text is left as it is). The marker goes once a clear worked: never a second
        clear. True: no S1 draft left."""
        if e.drafted and self._clear_draft(owned=True):
            e.drafted = None
        return not e.drafted

    def _ready_wait(self, e: "_Early") -> None:
        """S1c step 2, on the pool, Skydive muted: until its voice session looks ready (sky.capturing(): replayd's
        input, a proxy) or READY_CAP_S after ensure_voice, read every CAPTURE_POLL_S (no micwatch: one read, then
        the cap). Ends at once on e.stop or a quit. Logged only: ready_wait_s (from ensure_voice, as S1b's
        capture_lag_s was) and captured_while_muted."""
        cap, reading = e.t_mic_on + READY_CAP_S, True
        while not (e.stop.is_set() or self._down):
            on = self.sky.capturing() if reading else None
            now = self.clock()
            if on or now >= cap:
                e.captured_while_muted = bool(on)
                e.t_ready = now
                break
            reading = on is not None
            e.stop.wait(min(CAPTURE_POLL_S, cap - now) if reading else cap - now)
        e.ready_wait_s = round(self.clock() - e.t_mic_on, 2)

    def _early_unmute(self, e: "_Early", fast: bool = False) -> None:
        """S1c/S1h: AXPress Unmute, else Speak (while Skydive works on the typed start). On the S1h ready handover
        (fast=True): press immediately with no chime, record t_unmute/cut_to_unmute_s at the press, and confirm
        listening afterwards. On a bare wake (fast=False): confirm first, then chime with item 13's cancel check.
        Cancelled (a quit; on the ready handover, the utterance's end too): checked before each press and before
        committing; a press it raced is muted again at once."""
        e.step = "unmute"

        def cancelled():
            return self._down or (e.handover == "ready" and e.stop.is_set())

        e.voice_attempted = True  # A1 #7: confirmed unmute/Speak attempt -> verified cleanup on exit
        self._pre_confirm_hide = False
        if fast:
            e.unmute_via, _ = self.sky.unmute(cancelled=cancelled, confirm=False)
            t = self.clock()
            at = e.sample_at(t)
            if cancelled():
                if e.unmute_via != "none":
                    self._voice_mute()
                return
            if e.unmute_via == "none":
                raise RuntimeError("Skydive didn't unmute")
            e.t_unmute, e.unmuted, e.unmute_at = t, True, at
            e.cut_to_unmute_s = (None if e.cut_end_s is None
                                 else round(max(0.0, at / SAMPLE_RATE - e.cut_end_s), 2))
            if not self.sky.confirm_listening(cancelled=lambda: self._down):
                if self._down:
                    self._voice_mute()
                e.unmuted = False
                if self._down:
                    return
                raise RuntimeError("Skydive didn't unmute")
            return
        e.unmute_via, listening = self.sky.unmute(cancelled=cancelled)
        if cancelled():
            if e.unmute_via != "none":
                self._voice_mute()
            return
        if not listening:
            raise RuntimeError("Skydive didn't unmute")
        t = self.clock()
        at = e.sample_at(t)
        if cancelled():  # A1: the end came while it was timed: no chime over an utterance that's over
            self._voice_mute()
            return
        if not self._early_chime(e, cancelled):  # S1f (A1 #7): the end came at the chime: muted, unmuted stays False
            self._voice_mute()
            return
        e.t_unmute, e.unmuted, e.unmute_at = t, True, at

    def _early_chime(self, e: "_Early", cancelled=lambda: False) -> bool:
        """S1: the chime (afplay, ~0.6 s), at most once a wake. False: vetoed (a quit, or cancelled() read where it
        commits to playing); nothing played."""
        if self._down or cancelled():
            return False
        if not e.chimed:
            e.chimed = True
            self.chime()
        return True

    def _gap_words(self, e: "_Early") -> int | None:
        """S1h: how many words of the final transcript START between the cut (last typed word's audio end) and the
        Unmute press (mapped onto the capture by e.sample_at; never unmuted: to the end). A second decode of the
        utterance, on the audio loop after the mute. None if it fails or no cut ran (cut_end_s unset). The words are
        never logged."""
        if e.cut_end_s is None:
            return None
        start, end = e.cut_end_s, e.unmute_at / SAMPLE_RATE if e.unmuted else math.inf
        try:
            return sum(start <= a < end for _, a, _ in self.stt.timed_words(e.audio))
        except Exception:
            return None

    def _early_log(self, e: "_Early", count_gap=False, muted=False) -> None:
        """S1's early_voice event, once Skydive's mic is off: from _early_finish, or for a ready handover (the mute
        put off END_MUTE_S) from _late_mute. end_mute_s: the end of the capture to the confirmed mute, only if it was
        unmuted. gap_words is decoded after the mute (count_gap), so it never delays it. S1e's stages: confirm_s (the
        KWS trigger to the stream's confirmation), open_s (to the panel up), voice_s (to ensure_voice True), then
        mute_s (to the confirmed mute; connect_s of it read Skydive connecting) and first_box_s (the KWS trigger to
        the first box shown). fallback: "voice" when the mute failed (S1b: Skydive heard it, nothing typed). Numbers
        and fixed labels only."""
        end_mute_s = round(self.clock() - self.heard_at, 2) if muted and (e.unmuted or e.mute_failed) else None
        gap = self._gap_words(e) if count_gap and muted and not self._down else None
        span = lambda a, b: None if a is None or b is None else round(a - b, 2)  # noqa: E731
        open_from = e.t_kws if e.early_open else e.t_confirm
        voice_from = (max(e.t_open_done, e.t_confirm)
                      if e.early_open and e.t_open_done is not None and e.t_confirm is not None
                      else e.t_confirm if e.early_open else e.t_open)
        if e.t_mic_on is not None:
            self.ledger.log("early_voice", mic_on_s=round(e.t_mic_on - e.t_confirm, 2), ready_wait_s=e.ready_wait_s,
                            captured_while_muted=e.captured_while_muted, prefix_words=e.prefix_words,
                            typed_all=e.typed_all, unmuted=e.unmuted, unmute_via=e.unmute_via, gap_words=gap,
                            return_ok=e.return_ok, mute_failed=e.mute_failed, handover=e.handover, rounds=e.rounds,
                            decode_s=round(e.decode_s, 2), type_s=round(e.type_s, 2),
                            return_to_unmute_s=e.return_to_unmute_s, end_mute_s=end_mute_s,
                            cut_to_unmute_s=e.cut_to_unmute_s, ready_at_s=span(e.t_ready, e.t_kws),
                            held_back=e.held_back,
                            mute_fail=e.mute_fail or e.early_mute_fail, connect_s=e.connect_s, mute_s=e.mute_s,
                            confirm_s=span(e.t_confirm, e.t_kws), open_s=span(e.t_open, open_from),
                            open_wait_s=e.open_wait_s, voice_s=span(e.t_mic_on, voice_from),
                            first_box_s=span(e.t_box, e.t_kws), early_open=e.early_open,
                            fallback="voice" if e.mute_failed else None, mute_presses=e.mute_presses,
                            **({"mute_buttons": e.mute_buttons} if e.mute_buttons is not None else {}))

    def _early_finish(self, e: "_Early", text: str, w) -> None:
        """S1, on the audio loop after the whole utterance (e.stop is set: the pool types nothing more from it). S1d:
        if it ended with nothing sent (no ready handover), a command's rest is typed (type_draft finishes the draft)
        and Return pressed, and Skydive stays muted (step 4, handover "end"); a bare wake ("Compute a" too: the final
        parse's short_command) clears the draft, unmutes, chimes and listens on; anything else clears the draft, so
        nothing half-typed is left behind. A command Skydive heard
        after the unmute is never typed too (that would deliver it twice); it's muted END_MUTE_S after the end of
        speech (on on_block, via mute_at: the audio loop never sleeps). S1b (the mute failed): nothing typed, Skydive
        heard it by voice, muted as after an unmute. A bare wake's follow-up needs its draft cleared first; else it
        ends muted, an error. Every other exit mutes Skydive and ends the session as the voice flow does: an error
        (the open, NoComposer, Mute's wait, the prefix, Return, Unmute, the clear, anything unexpected), a stop
        phrase, a false trigger, or Parachute quitting (shutdown ends it)."""
        failed, parsed = None, parse_command(text, w)
        command = bool(parsed and parsed[0] == "command")
        muted = lambda: not (self._down or e.mute_failed or e.unmuted or e.prefix_typed)  # noqa: E731
        if not command and not (parsed and parsed[0] == "wake"):
            e.cancel = True  # S1e: a stop phrase or false trigger: a mute still waiting for Skydive's connection ends
        try:
            e.opened.result()  # re-raises the open's error
            if e.preparing is not None and e.open_wait_s is None:
                e.open_wait_s = (0.0 if e.t_open_done is not None and e.t_open_done <= e.t_confirm
                                 else round(max(0.0, self.clock() - e.t_confirm), 2))
            if e.prep_failed:  # A1 #3: both mute attempts failed during prepare; veto typing/unmute
                e.step, failed = "mute", RuntimeError("Skydive opened listening and wouldn't mute")
            elif command and muted():  # step 4: Skydive never hears it: all typed
                e.step, e.drafted = "send_prefix", parsed[1]
                sent = self.sky.send_prefix(parsed[1], lambda: self._early_ready(e))  # None: a quit at the check
                if sent is not None:
                    e.return_ok, e.prefix_typed, e.drafted = sent, True, None if sent else e.drafted
                    e.prefix_words, e.typed_all, e.handover = len(parsed[1].split()), True, "end"
            elif parsed and parsed[0] == "wake" and muted():  # a pause after the wake word: it hears the command
                if not self._early_clear(e):  # A1: never unmute and chime over a draft still in the field
                    e.step = "clear"
                    raise RuntimeError("the draft wasn't cleared")
                self._early_unmute(e)
            if e.prefix_typed and not e.return_ok:
                e.step, failed = "return", RuntimeError("Return wasn't pressed")
        except (RuntimeError, PermissionError) as err:
            failed = err
        except Exception as err:  # billing safety: whatever failed, Skydive's mic must not stay on
            failed = RuntimeError(type(err).__name__)  # the type only: an unexpected message may hold words
        parsed = None if failed else parsed
        command = bool(parsed and parsed[0] == "command")
        bare = parsed and parsed[0] == "wake" and not e.prefix_typed and not self._down  # it listens on, chimed
        if e.mute_failed and not self._down and (bare or command):  # S1b: the utterance ended before the capture
            self._early_chime(e)  # poll chimed: now, as the Voice path chimes, so _voice_listen never hears it
        voiced = e.unmuted or e.mute_failed  # Skydive heard the rest by voice: muted END_MUTE_S after it ended
        off = self.clock()  # when Skydive's mic goes off
        if command and voiced:
            off = max(off, self.heard_at + END_MUTE_S)
        confirmed = False
        if not bare:
            if off > self.clock() and not self._down:
                self.mute_at = off  # on_block mutes then; a new wake or the session's end, sooner
                self._pending_early = e
            else:
                confirmed = self._voice_mute()
        self._early_clear(e)  # whatever no Return sent: a stop phrase, false trigger, bare wake, error or quit
        skydive.drop_writing()  # A1 #6: expire partial-write authority at wake exit
        if self._pending_early is not e:
            self._early_log(e, count_gap=command and e.handover == "ready", muted=confirmed)
        if bare:
            return self._voice_listen(w, e.t_unmute or e.t_mic_on, 0.0, 0.0, delivery="early_voice")
        listen_s = 0.0
        if e.t_mic_on is not None:  # no poll ran during the capture: count Skydive's listening here, to the mute
            listen_s = off - e.t_mic_on - ((e.t_unmute if e.unmuted else off) - e.t_muted if e.t_muted else 0.0)
            listen_s = round(listen_s, 2)
            self.billed_s += listen_s
            self.mic_s_session += listen_s
            self.last_poll = off  # the next poll counts from the mute on
        if failed is not None:
            if self._shows_box() and not self._down:
                self._hide_box()
            self._error(e.step, failed, **getattr(failed, "flags", {}))  # S1f: NoKeyboard's owner, frontmost_changed
            if e.step == "mute" and e.mute_fail:  # S1f: Skydive's voice neither muted nor listening: say it again
                self.last_error = VOICE_REPEAT
            return self._end("error", minimize_only=e.early_open and not e.voice_attempted, early=e)  # A1 #7
        if self._down:  # Parachute is quitting: shutdown ends the session ("exit")
            return
        self._read_usage()
        if parsed and parsed[0] == "stop":
            if self._shows_box():
                self._hide_box()
            try:
                self.sky.stop_task()
            except (RuntimeError, PermissionError) as err:
                self._error("stop_task", err)
            return self._end("stop", minimize_only=e.early_open and not e.voice_attempted, early=e)
        if command:
            self.last_command, self.busy_seen = self.clock(), False
            self.ledger.log("command", text=parsed[1], delivery="early_voice", voice_listen_s=listen_s,
                            stt_s=round(self.stt_s, 2))
            if self._shows_box():  # S1e: the previews were the confirm's and the rounds'; now the whole command
                self._live_finish(parsed[1])
            return
        if self._shows_box():
            self._hide_box()
        self.ledger.log("false_trigger", text=text)  # or a bare wake after a typed prefix: Skydive got only that
        self._end("false_trigger", minimize_only=e.early_open and not e.voice_attempted, early=e)

    def _voice_wake(self, w, warm_at: float | None = None, repeat: bool = False) -> None:
        """delivery=voice, Skydive not busy, the wake already transcribed: a bare wake word, or (repeat) a one-breath
        command with no keyboard helper to type it. Open Skydive, clear its stale draft, turn its mic on, chime only
        once AX shows it listening, and mute it the moment the local VAD hears the end of speech. Whisper still
        reads the audio, for stop phrases. Speak waits for the room to go quiet first (_quiet_before_speak)."""
        t_wake, step = self.clock(), "open"
        try:
            if not self.active:
                self.active, self.session_start = True, warm_at or t_wake
                if warm_at is None:  # a prewarm already flushed and opened it
                    self._flush_mic()
            if not self.sky.is_visible():
                self.sky.open()
            step = "ensure_composer"
            if not self.sky.ensure_composer():  # the voice pill that won't expand: no controls to press
                raise skydive.NoComposer()
            self._clear_draft()
            before_s = self._quiet_before_speak()
            t_quiet = self.clock()  # audio from here until Skydive listens is the overlap (~0)
            step = "ensure_voice"
            if not self.sky.ensure_voice():
                raise RuntimeError("Skydive didn't start listening")
        except (RuntimeError, PermissionError) as e:
            self._error(step, e)
            return self._end("error")  # the fail-safe checks Skydive isn't left listening
        t_listen, self.voice_window = self.clock(), True
        debug(lambda: f"voice: Skydive listening {t_listen - t_wake:.2f} s after the wake was classified; chime now")
        if repeat:
            self.notice = VOICE_REPEAT
            self.ledger.log("voice_repeat_asked")
        self.chime()
        self._voice_listen(w, t_listen, t_listen - t_quiet, before_s)

    def _voice_listen(self, w, t_listen: float, listen_at: float, before_s: float, delivery: str = "voice") -> None:
        """Skydive listens since t_listen (listen_at: seconds into the capture that starts at the mic's lookback):
        mute it the moment the local VAD hears the end of speech, then log what it heard; a stop phrase stops it."""
        show_box = self._shows_box()
        live = None
        if show_box:
            self.live_anchor = None  # Skydive is open now: never reuse a pre-open wake frame
            if self.stt.backend == "parakeet":
                live = Live(self.stt, lambda final, draft: self._live_text(final, draft, w, True))
        try:
            try:
                audio, overlap_s, heard = self._voice_capture(listen_at, live.feed if live else None)
            finally:
                self.notice = None
            self._voice_mute()
            self._read_usage()  # the command is with Skydive now (muted at the end of speech): a notice may show
            listen_s = round(self.clock() - t_listen, 2)
            debug(lambda: f"voice: muted {listen_s:.2f} s after listening; overlap {overlap_s:.2f} s")
            self.billed_s += listen_s  # no poll runs inside the window: count Skydive's listening here
            self.mic_s_session += listen_s
            self.last_poll = self.clock()
            if live:
                live, closing = None, live
                closing.close()  # after _voice_mute(): never delay the mute, and release stt.lock before transcribe
        finally:
            if live:
                live.close()
        if not heard:  # nothing said after the chime: back to listening for the wake word
            if show_box:
                self._hide_box()
            self.ledger.log("voice_no_speech", voice_listen_s=listen_s, voice_overlap_s=overlap_s, voice_speech_before_speak_s=before_s)
            return self._end("no_speech")
        self.last_speech = self.heard_at = self.clock()
        text = self._transcribe(audio)
        self.stt_s = self.clock() - self.heard_at
        parsed = parse_command(text, w) or parse_command(f"{w.word}, {text}", w)
        if parsed and parsed[0] == "stop":
            if show_box:
                self._hide_box()
            try:
                self.sky.stop_task()
            except (RuntimeError, PermissionError) as e:
                self._error("stop_task", e)
            return self._end("stop")
        self.last_command, self.busy_seen = self.clock(), False
        if parsed and parsed[0] == "command":
            self.ledger.log("command", text=parsed[1], delivery=delivery, voice_listen_s=listen_s,
                            voice_overlap_s=overlap_s, voice_speech_before_speak_s=before_s, stt_s=round(self.stt_s, 2))
            if show_box:
                self._live_finish(parsed[1])
        else:  # Skydive heard it and decides; the done/idle rule ends the session
            self._live_off()
            self.ledger.log("voice_unparsed", voice_listen_s=listen_s, voice_overlap_s=overlap_s, voice_speech_before_speak_s=before_s)

    def _quiet_before_speak(self) -> float:
        """Skydive only listens after the chime, so Speak waits until the local VAD has heard QUIET_BEFORE_SPEAK_S of
        silence on the live stream (counted from now: what queued while Skydive opened is dropped), at most
        SPEAK_WAIT_CAP_S (a TV, a noisy room), then goes ahead anyway. Returns the seconds of speech it saw."""
        self.mic.drain()
        waited = quiet = speech = 0.0
        for block in self.mic.blocks():
            dt = len(block) / SAMPLE_RATE
            waited += dt
            if self.vad.is_speech(block):
                speech, quiet = speech + dt, 0.0
            else:
                quiet += dt
            if quiet + 1e-6 >= QUIET_BEFORE_SPEAK_S or waited + 1e-6 >= SPEAK_WAIT_CAP_S:  # 1e-6: summed blocks
                break
        self.mic.drain()  # the lookback now holds that wait: never hand it to Whisper with the command
        capped = quiet + 1e-6 < QUIET_BEFORE_SPEAK_S
        debug(lambda: f"voice: waited {waited:.2f} s for silence before Speak (speech {speech:.2f} s, cap hit: "
                      f"{'yes' if capped else 'no'})")
        return round(speech, 2)

    def _clear_draft(self, owned: bool = False) -> bool:
        """A draft left in the field would be sent along with what the user says. Length only, never the text;
        a failed clear is logged and the wake goes on (False). owned: only Parachute's own (skydive.clear_draft)."""
        try:
            if held := (self.sky.clear_draft(owned=True) if owned else self.sky.clear_draft()):
                self.ledger.log("voice_cleared_draft", chars=held)
            debug(lambda: f"voice: draft cleared ({held} chars)" if held else "voice: no draft to clear")
            return True
        except (RuntimeError, PermissionError) as e:
            self.ledger.log("voice_clear_failed", error=type(e).__name__)
            debug(f"voice: clearing the draft failed ({type(e).__name__}); listening anyway")
            return False

    def _voice_capture(self, listen_at: float, on_block=None):
        """Read the mic from the drain before opening on (blocks queue up while Skydive opens). listen_at: seconds
        of that audio when Skydive started listening. Ends at end_silence_s after speech Skydive heard, or
        followup_wait_s after it started listening with none. Returns (audio, overlap_s, heard): overlap_s is speech
        before Skydive listened (only Parachute's chime invites speech, so ~0), heard is speech after it did.
        on_block(block, speech): each block from listen_at onward (e.g. Live.feed)."""
        c = self.cfg.capture
        out, t, overlap, silent, heard = [self.mic.lookback()], 0.0, 0.0, 0.0, False
        first = last = None  # speech after listening, seconds from listen_at: for the debug line only
        for block in self.mic.blocks():
            out.append(block)
            dt = len(block) / SAMPLE_RATE
            t += dt
            speech = self.vad.is_speech(block)
            if speech and t <= listen_at:
                overlap += dt
            heard = heard or (speech and t > listen_at)
            if speech and t > listen_at:
                first, last = (max(t - dt - listen_at, 0.0) if first is None else first), t - listen_at
            if on_block and t > listen_at + 1e-6:
                on_block(block, speech)
            silent = 0.0 if speech else silent + dt
            waited = t - listen_at + 1e-6  # 1e-6: summed block lengths fall just short of round numbers
            if (heard and silent + 1e-6 >= c.end_silence_s) or (not heard and waited >= c.followup_wait_s) \
                    or waited >= c.max_command_s:
                break
        debug(lambda: f"voice: speech {first:.1f}-{last:.1f} s after listening" if heard else
              f"voice: no speech in {t - listen_at:.1f} s after listening")
        return np.concatenate(out), round(overlap, 2), heard

    def _voice_mute(self) -> bool:
        """AXPress Mute right away (probe C: Skydive still answers when muted at the end of speech)."""
        try:
            if self.sky.ensure_typing():
                self.we_muted = True
                return True
        except (RuntimeError, PermissionError) as e:
            self._error("mute", e)
        finally:
            self.voice_window = False
        return False

    def _late_mute(self) -> None:
        """S1: the mute _early_finish put off (mute_at), now: it's due (on_block), a new wake word came, or the
        session ends. Never dropped: Skydive's mic must not stay on."""
        if self.mute_at is not None:
            due = self.clock() >= self.mute_at
            self.mute_at = None
            pending, self._pending_early = self._pending_early, None
            confirmed = self._voice_mute()
            if pending is not None:
                self._early_log(pending, count_gap=due, muted=confirmed)  # skip on an intervening wake or exit

    def _adopt(self) -> dict:
        """A busy Skydive outside our session (a task the user started by hand) that we just turned the mic on for,
        or hold a command for: supervise it so the done rule mutes and hides it, or sends the held command."""
        if self.active:
            return {}
        now = self.clock()
        self.active, self.session_start, self.busy_seen, self.last_busy = True, now, True, now
        return {"adopted": True}

    def _timed(self, times: dict, key: str, fn, *args):
        t0 = self.clock()
        try:
            return fn(*args)
        finally:
            times[key] = round(self.clock() - t0, 2)

    def _command(self, cmd: str, times: dict | None = None, warm=None, warm_at: float | None = None,
                 delivery: str | None = None) -> None:
        """Open Skydive if needed, stop its listening, type and submit `cmd`, log it. Skydive must not be busy."""
        if self.sky.busy():  # it turned busy since the wake check: press nothing (no open, no ensure_typing)
            self.ledger.log("busy_refused")
            return
        times = times or {"open_s": 0.0, "ensure_typing_s": 0.0, "type_s": 0.0}
        step = "open"
        try:
            if not self.active:
                self.active, self.session_start = True, warm_at or self.clock()
                if not warm:
                    self._flush_mic()
                    self._timed(times, "open_s", self.sky.open)
            step = "ensure_typing"
            if warm or self._timed(times, "ensure_typing_s", self.sky.ensure_typing):  # prewarm ran ensure_typing
                self.we_muted = True
            step = "send_command"
            if self.live_shown and (anchor := self.sky.frame()) not in (None, self.live_anchor):
                self.live_anchor = anchor  # T1b-3: Skydive is open now, over the box: move it below before typing
                overlay.show(*self.live_shown, anchor)
            self._timed(times, "type_s", self.sky.send_command, cmd)  # first char + paste + exact match + Return
        except (RuntimeError, PermissionError) as e:
            self._error(step, e, **({"clipboard_restore_failed": True} if step == "send_command" and
                                    self.sky.last_send["clipboard_restore_failed"] else {}))
            return self._end("error")
        self.last_command, self.busy_seen = self.clock(), False
        self.ledger.log("command", text=cmd, latency_s=round(self.last_command - self.heard_at, 2),
                        stt_s=round(self.stt_s, 2), **times, **self.sky.last_send,
                        **({"delivery": delivery} if delivery else {}))
        if self._shows_box():  # T1b: the typed text stays ~2 s, then fades
            self._live_finish(cmd)
        self._read_usage()  # Return pressed: a notice may show now

    def _prewarm(self) -> None:
        self.sky.open()
        self.sky.ensure_typing()

    def _waste(self, warm_at: float | None) -> None:
        """Close a prewarmed Skydive that got no command; log what the false trigger cost."""
        if warm_at is not None:
            step = self._end_session()
            self.ledger.log("prewarm_wasted", open_s=round(self.clock() - warm_at, 1), end_step=step)

    def _error(self, step: str, e: Exception, **flags) -> None:
        self.ledger.log("skydive_error", step=step, error=str(e), **flags)
        fixed = str(e) if isinstance(e, skydive.NoComposer) else f"Skydive {step} failed ({type(e).__name__})"
        self.last_error, self.last_error_ts = fixed, time.time()  # never str(e) of other errors: may hold text
        hint = f" {AX_HINT}" if isinstance(e, PermissionError) and "Accessibility" not in str(e) else ""
        print(f"parachute: Skydive {step} failed: {e}{hint}", file=sys.stderr, flush=True)

    def _mic_while_busy(self) -> None:
        """skydive.mic_while_busy = "on": open Skydive's mic (AXPress only) as it starts working, so the user can
        just talk to add to the task. One try per command; a hidden panel is skipped (opening it needs Control+Space).
        """
        mode = getattr(self.cfg.skydive, "mic_while_busy", "off")
        if mode not in ("on", "off"):
            if not self.bad_mode_logged:
                self.bad_mode_logged = True
                self.ledger.log("bad_setting", mic_while_busy=str(mode)[:40])
            return
        if mode == "off":
            return
        try:
            listening = self.sky.is_visible() and bool(self.sky.ensure_voice())
        except (RuntimeError, PermissionError) as e:
            self._error("ensure_voice", e)
            listening = False
        self.voiced = self.voiced or listening
        self.ledger.log("busy_mic", listening=listening)

    def _read_usage(self) -> None:
        """Skydive's usage notice, read passively off its panel (sky.usage(): AX reads only). Kept with seen_at;
        a ledger event only when the numbers change."""
        self.usage_read_at = self.clock()
        try:
            u = self.sky.usage()
        except Exception:  # a reading is a nicety: never let it disturb the session
            return
        if not isinstance(u, dict):  # None: no notice on the panel (or it's hidden): keep the last reading
            return
        if self.usage is None or {k: self.usage[k] for k in u} != u:
            self.ledger.log("usage", **u)
            print(f"usage: {u['window']} {u['used_pct']}% used" + (f", resets {u['resets']}" if u["resets"] else ""),
                  flush=True)  # Skydive's UI text, not speech
        self.usage = {**u, "seen_at": round(time.time(), 1)}
        self.ledger.save_usage(self.usage)

    def _end_session(self, minimize_only: bool = False) -> str:
        sd = self.cfg.skydive
        self._read_usage()  # the last look before the panel goes
        try:
            # minimize_verified mutes inside end_session; plain minimize doesn't, so mute the mic we turned on
            action = "minimize" if minimize_only else sd.end_action
            if not minimize_only and self.voiced and action == "minimize" and not self.sky.busy() \
                    and not self.sky.ensure_typing():
                action = "minimize_verified"  # T2: not muted (it won't take the keyboard to): quit if it still listens
            return self.sky.end_session(action)
        except (RuntimeError, PermissionError) as e:
            self._error("end_session", e)
            return "error"

    def _end(self, reason: str, minimize_only: bool = False, early=None) -> None:
        with self._end_lock:  # A1 #4: one owner for the final end
            target = early if early is not None else self._active_early
            if target is not None and target.cleaned:
                return
            p5_only = minimize_only or self._pre_confirm_hide
            self._late_mute()  # S1: before end_session reads or presses anything
            self.held = None  # a held command never outlives its session, and "stop" drops it
            step = self._end_session(minimize_only=p5_only)
            if step == "busy" and reason != "exit":  # nothing was pressed: keep watching, the done rule ends it
                # shortcut: no cap if busy never clears (e.g. a stuck overlay); add one if the ledger ever shows it
                if not self.active:  # "stop" on a hand-opened Skydive: supervise it from now on
                    self.active, self.session_start = True, self.clock()
                self._pre_confirm_hide = p5_only
                self.busy_seen, self.last_busy, self.linger_until = True, self.clock(), None
                return
            if reason == "error" and not p5_only:  # we may have pressed Control+Space and lost the panel
                try:
                    self.sky.failsafe()
                except (RuntimeError, PermissionError) as e:
                    self._error("failsafe", e)
            open_s = self.clock() - self.session_start if self.active else 0.0
            h = self.sky.last_hide
            end = dict(open_s=round(open_s, 1), billed_s=round(min(self.billed_s, open_s), 1),
                       skydive_mic_s=round(self.mic_s_session, 1), end_reason=reason, end_step=step,
                       keyboard=h["keyboard"], hide_steps=list(h["hide_steps"]), hide_retries=0,
                       on_screen_after=h["on_screen_after"], ax_hidden_after=h["ax_hidden_after"])
            if step == "visible_idle" and reason != "exit":  # P5: try again off the audio loop; logged once it settles
                self.hiding = _Hiding(end, self.clock())
            else:
                self.ledger.log("session_end", **end)
            if target is not None:
                target.cleaned = True
            self._pre_confirm_hide, self._active_early = False, None
            self.active, self.mic_s_session, self.voiced, self.billed_s = False, 0.0, False, 0.0
            self.usage_read_at = None  # the next session starts its own 30 s timer: its first poll reads
            self.linger_until = None

    def _hide_tick(self, now: float) -> None:
        """P5, on the poll: read the last try's result, then schedule the next (every HIDE_RETRY_EVERY_S for
        HIDE_RETRY_FOR_S, then Skydive's menu bar icon once) on the worker. No Skydive call here."""
        h = self.hiding
        if h.job is not None:
            if not h.job.done():
                return
            left, h.job = self._hide_left(h.job), None
            h.end.update(on_screen_after=left["on_screen"], ax_hidden_after=left["ax_hidden"])
            if left["busy"] or not left["on_screen"] or h.last:
                return self._hide_settled("busy" if left["busy"] else None)
        if now - h.started >= HIDE_RETRY_FOR_S:
            h.last = True
            h.end["hide_steps"].append("status_item")
            h.job = self.hider.submit(self.sky.hide_again, h.cancel, True)
        elif now >= h.next_at:
            h.end["hide_steps"].append("retry")
            h.end["hide_retries"] += 1
            h.next_at = now + HIDE_RETRY_EVERY_S
            h.job = self.hider.submit(self.sky.hide_again, h.cancel)

    def _hide_left(self, job) -> dict:
        try:
            left = job.result()
        except Exception as e:  # a try that failed (AX, permission) leaves the panel up as far as we know
            print(f"parachute: hiding Skydive again failed ({type(e).__name__})", file=sys.stderr, flush=True)
            left = None
        return left if isinstance(left, dict) else {"busy": False, "on_screen": True, "ax_hidden": False}

    def _cancel_hide(self, why: str) -> None:
        """P5: stop the tries now (a wake word, Parachute quitting) and log the session's end as it stands. Once
        cancel.set() returns, no hide action is in flight and none can start (skydive.HideCancel): it waits for at
        most the one action in flight, never a whole try. A try still running only returns; nothing reads it."""
        h = self.hiding
        if h is None:
            return
        h.cancel.set()
        if h.job is not None and h.job.done() and not (left := self._hide_left(h.job)).get("cancelled"):
            h.end.update(on_screen_after=left["on_screen"], ax_hidden_after=left["ax_hidden"])
        self._hide_settled(why)

    def _hide_settled(self, stopped: str | None) -> None:
        h, self.hiding = self.hiding, None
        if not h.end["on_screen_after"]:
            h.end["end_step"] = "minimize"  # gone after all
        if stopped:
            h.end["hide_stopped"] = stopped
        self.ledger.log("session_end", **h.end)

    def _flush_mic(self) -> None:
        """Log Skydive listening that happened outside our sessions (e.g. opened by hand)."""
        if self.mic_s_outside:
            self.ledger.log("mic", s=round(self.mic_s_outside, 1))
            self.mic_s_outside = 0.0

    def _poll(self, now: float) -> None:
        # shortcut: mic seconds are sampled once per poll (±1 s per span), fine for minute-level reports
        dt, self.last_poll = now - self.last_poll, now
        if self.hiding is not None:
            self._hide_tick(now)
        if self._late_open_until is not None:  # A1 #5: clean up a cancelled open that appeared late
            if self.active or now > self._late_open_until:
                self._late_open_until = None
            elif self.sky.launcher_on_screen() or self.sky.is_visible():
                self._late_open_until = None
                if self.sky.mic_active():
                    self.sky.ensure_typing()
                return self._end("false_trigger", minimize_only=True)
        on = self.sky.mic_active()
        if on:
            if not self.mic_on:
                self.mic_on_since = now
            if self.active:
                self.mic_s_session += dt
            else:
                self.mic_s_outside += dt
        elif self.mic_on:
            self._flush_mic()
            if self.active and not self.we_muted:  # Skydive muted itself ("stop listening"): never undo it
                self.ledger.log("self_mute")
        self.mic_on, self.we_muted = on, False
        busy = (self.active or on) and self.sky.busy()  # skip the AX walk when nothing can be happening
        if self.active and (self.usage_read_at is None or now - self.usage_read_at >= USAGE_EVERY_S):
            self._read_usage()  # our session has the panel up: at most once per 30 s
        self.busy_now = busy
        if self.active and (on or busy):  # billed: Skydive working or listening (adopted sessions too)
            self.billed_s += dt
        if busy and self.active and not self.busy_seen:  # once per command: the first poll that sees it working
            self._mic_while_busy()
        if busy:
            self.busy_seen, self.last_busy, self.linger_until = True, now, None
        sd = self.cfg.skydive
        if self.active and not busy:
            done = ("done" if self.busy_seen and now - self.last_busy >= sd.done_grace_s else
                    "idle" if not self.busy_seen and now - self.last_command >= sd.idle_timeout_s else None)
            if done and self.held:  # the command said while Skydive was busy: send it now, keep the session
                cmd, self.held = self.held, None
                return self._command(cmd)
            if done:
                reply = self.sky.reply_on_screen()
                if reply and self.linger_until is None:
                    # counted from the task's end like done_grace_s, not after it: the two don't stack
                    self.linger_until = (self.last_busy if self.busy_seen else now) + sd.reply_linger_s
                    self.ledger.log("linger", s=sd.reply_linger_s)
                if not reply or now >= self.linger_until:
                    if self._pre_confirm_hide and self.sky.mic_active():
                        self.sky.ensure_typing()
                    return self._end(done)
        g = self.cfg.guard
        # Listening while Skydive works costs nothing extra and keeps voice redirects, so never mute then.
        # max(.., last_guard): wait a full silent period between presses so the guard can't flip-flop.
        # Never mute a mic we turned on in this session (mic_while_busy / busy_wake listen): _end turns it off.
        # P5: not while the panel is being hidden again: its ensure_typing may open the panel the worker hides
        if (on and not busy and not (self.active and self.voiced) and not self.voice_window and g.enabled
                and self.hiding is None
                and now - max(self.last_speech, self.last_guard) >= g.silent_listen_s):
            try:
                ok = self.sky.ensure_typing()
            except (RuntimeError, PermissionError) as e:
                self._error("ensure_typing", e)
                ok = False
            self.last_guard = now
            if ok:
                self.we_muted = True
            self.ledger.log("guard", mic_on_s=round(now - self.mic_on_since, 1))
        last_used = getattr(self.stt, "last_used", None)
        if (last_used is not None and not self.active and not self.paused and not self.loading and not self._down
                and self.mute_at is None and self._pending_early is None
                and now - last_used >= KEEP_WARM_S
                and (self.warm_job is None or self.warm_job.done())):
            self.warm_job = self.warmer.submit(self._keep_warm)

    def _keep_warm(self) -> None:
        try:
            self.stt.warm()
        except Exception as e:
            debug(lambda: f"stt: keep-warm failed ({type(e).__name__})")  # type only; no ledger event


def _prewarm_wasted(path: str, now: float | None = None) -> dict[str, int]:
    """prewarm_wasted counts for 'today' and 'last 7 days', the same periods as ledger.report."""
    now = time.time() if now is None else now
    out = {"today": 0, "last 7 days": 0}
    path = Path(path).expanduser()
    for line in path.read_text().splitlines() if path.exists() else []:
        e = json.loads(line)
        if e["event"] == "prewarm_wasted":
            out["last 7 days"] += now - e["ts"] < 7 * 86400
            out["today"] += date.fromtimestamp(e["ts"]) == date.fromtimestamp(now)
    return out


class DryRun:
    """Wraps the skydive module: reads pass through, actions are printed instead of performed."""

    READS = {"is_running", "is_visible", "mic_active", "capturing", "busy", "state", "reply_on_screen", "last_send",
             "usage", "launcher_on_screen", "last_hide"}
    RESULTS = {"ensure_typing": True, "ensure_voice": True, "ensure_composer": True, "end_session": "dry-run",
               "clear_draft": 0, "send_prefix": True, "mute": (None, 0.0, 1),
               "unmute": ("unmute", True), "confirm_listening": True, "submit_draft": True}

    def __getattr__(self, name):
        if name in self.READS:
            return getattr(skydive, name)

        def act(*args, **kwargs):
            ready = args[1] if len(args) > 1 else kwargs.get("ready")
            if name in ("submit_draft", "send_prefix") and ready is not None and not ready():
                return None  # A1: a simulated send honours the controller's last check, as the real one does
            if name in ("type_draft", "submit_draft", "send_prefix"):
                args = f"({len(args[0])} chars)"
            print(f"[dry-run] skydive.{name}{args}", flush=True)
            return self.RESULTS.get(name)
        return act


BUSY_DROPPED = "Skydive was busy and couldn't listen; say it again when it's done"
VOICE_REPEAT = "Say your command again after the chime"  # one breath, no keyboard helper: Skydive missed it
HELPER_PING_S = 0.3  # the delivery-time helper check: short, the user is waiting
CAPTURE_POLL_S = 0.05  # S1: how often sky.capturing() is read after ensure_voice
READY_CAP_S = 2.5  # S1c: the muted ready wait ends this long after ensure_voice if capturing() never reads true
HOLD_BACK_S = 0.15  # S1h: hold back the last word if its end is within this many seconds of the audio end
ROUND_S = 0.3  # S1d: wait this much new audio between decodes while no sendable command has appeared yet
END_MUTE_S = 0.3  # S1c: after an unmute Skydive hears in real time: muted this long after the voice mute would be
QUIET_BEFORE_SPEAK_S = 0.3  # silence the local VAD must hear before voice mode presses Speak
USAGE_EVERY_S = 30.0  # read Skydive's usage notice at most this often during our session (plus once at hiding)
SPEAK_WAIT_CAP_S = 3.0  # ...but never wait longer than this for it (TV, noisy room): Speak anyway
SOURCE_ONLY = "Typing needs the signed Parachute.app (see README); use --dry-run from source."
LOCK_WAIT_S = 5.0  # the app: a relaunched Parachute may start before the old one has quit and freed the lock


def _take_lock(wait_s: float):
    """The single-instance lock, retried for up to wait_s; None if another Parachute still holds it."""
    lock, deadline = config.single_instance(config.LOCK), time.monotonic() + wait_s
    while lock is None and time.monotonic() < deadline:
        time.sleep(0.2)
        lock = config.single_instance(config.LOCK)
    return lock


def _binary() -> str:
    """The program we run as: Python, or inside Parachute.app Briefcase's stub (it leaves sys.executable empty;
    argv[0] is the stub, and the rest of argv is ours: no -m)."""
    return sys.executable or sys.orig_argv[0]


def in_app_bundle(executable: str | None = None) -> bool:
    """True inside Parachute.app (Briefcase's stub, <name>.app/Contents/MacOS/<name>). Framework Python's own
    Python.app doesn't count. argv[0]-based: never use for security."""
    exe = executable or _binary()
    return ".app/Contents/" in exe and "/Python.app/" not in exe


def _drop_hf_env() -> list[str]:
    """Pop HF_* and HUGGINGFACE_* (HF_HOME, HF_ENDPOINT, ...: they redirect where models come from, SEC1 e).
    Returns the names, for one log line: never the values."""
    dropped = sorted(k for k in os.environ if k.startswith(("HF_", "HUGGINGFACE_")))
    for k in dropped:
        del os.environ[k]
    return [k if k.isidentifier() else repr(k)[:40] for k in dropped]


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="parachute", description="Wake-word gate for OpenAI Skydive.")
    p.add_argument("cmd", nargs="?", choices=["run", "app", "report"],
                   help="run: headless; app: plus a menu bar item; report: usage totals. "
                        "Default: run, or app inside Parachute.app")
    p.add_argument("--config", help="with --dry-run; default: ./config.toml if it exists (dry run only), "
                                    "else ~/.parachute/config.toml")
    p.add_argument("--wav", help="with --dry-run: feed this WAV file instead of the mic")
    p.add_argument("--dry-run", action="store_true", help="print Skydive actions instead of doing them")
    args = p.parse_args(argv)
    bundle = in_app_bundle()
    # The keyboard helper types for the signed app, so no caller may pick the audio, the config or the models of a
    # run that can type; only a dry run, which never types, takes them (R3 review, finding 1). Not tied to
    # in_app_bundle(): a caller sets argv[0], so the genuine app can look like a source run.
    locked = not args.dry_run
    if locked and (given := [flag for flag, v in (("--wav", args.wav), ("--config", args.config)) if v]):
        print(f"parachute: {' and '.join(given)} only with --dry-run", file=sys.stderr, flush=True)
        sys.exit(2)  # an int: Briefcase's stub shows its crash dialog only for a SystemExit message
    cmd = args.cmd or ("app" if bundle else "run")
    cfg_path = config.HOME_CONFIG if locked else config.resolve(args.config)  # not ./config.toml: cwd is the caller's
    cfg = config.load(cfg_path)

    if cmd == "report":
        wasted = _prewarm_wasted(cfg.log.ledger)
        for period, s in report(cfg.log.ledger).items():
            print(f"{period}: {s['sessions']} sessions, {s['open_min']:.1f} min Skydive open, "
                  f"{s['listen_min']:.1f} min Skydive listening, {s['guard']} guard interventions, "
                  f"{s['false_triggers']} false triggers, {wasted[period]} prewarm wasted")
        return

    # argv None: the real entry point (python -m, the console script, the app); tests always pass argv
    if argv is None and not sys.stdout.isatty():  # e.g. opened from Finder: stdout is /dev/null
        fd = config.open_log(config.LOG)
        for std in (1, 2):  # the fds, not sys.stdout: C libraries' output goes there too
            os.dup2(fd, std)
        os.close(fd)
        sys.stdout.reconfigure(line_buffering=True)
    if locked and os.environ.pop("PARACHUTE_MODELS", None) is not None:
        print("parachute: ignoring PARACHUTE_MODELS without --dry-run; using the bundled models", flush=True)
    if locked and (dropped := _drop_hf_env()):  # before anything imports huggingface_hub: it reads them at import
        print(f"parachute: ignoring Hugging Face environment settings: {', '.join(dropped)}", flush=True)
    lock = _take_lock(LOCK_WAIT_S if cmd == "app" else 0)  # held until exit; exec (restart) releases it too
    if lock is None:
        print("Parachute is already running", file=sys.stderr, flush=True)
        if cmd != "app":
            sys.exit(1)  # an int code: Briefcase's stub shows its crash dialog for a SystemExit message, not for this
        from parachute.menubar import alert_already_running
        return alert_already_running()  # then a normal exit 0: no crash dialog
    toml_wake = copy.deepcopy(cfg.wake)
    overrides = settings.apply_overrides(cfg)  # menu bar settings.json over config.toml, before anything uses cfg
    typed = cfg.skydive.delivery == "text"  # voice (the default) never uses the keyboard helper
    if typed and not bundle and not args.dry_run:  # UX only, the helper enforces: it refuses all but Parachute.app
        try:
            keyboard.ping()
        except RuntimeError:  # refused or not installed: say it once, before anything opens Skydive
            print(SOURCE_ONLY, file=sys.stderr, flush=True)
            sys.exit(1)

    from parachute.stt import Transcriber, load_message  # lazy: loads MLX, not needed for `report`

    try:  # built first: one tokenization (and one "skipped" line per bad alias) per startup
        spotter = WakeSpotter(cfg.wake)
    except ValueError:  # keyword_lines: nothing tokenizes
        if cfg.wake == toml_wake:
            raise
        # a bad override must never stop parachute (and its menu) starting
        print(f"settings: wake word '{cfg.wake.word}' doesn't tokenize, using config.toml's", flush=True)
        cfg.wake = toml_wake
        spotter = WakeSpotter(cfg.wake)
    stt = Transcriber(cfg.stt, cfg.wake.word, cfg.wake.aliases)
    mic = Mic.from_wav(args.wav, cfg.capture.lookback_s) if args.wav else Mic(cfg.capture.lookback_s)
    vad = Vad()
    ctl = Controller(cfg, mic, spotter, vad, stt, DryRun() if args.dry_run else skydive,
                     Ledger(cfg.log.ledger))
    ctl.paused = overrides.get("paused", False)  # a pause survives a restart
    ctl.usage = ctl.ledger.load_usage()  # the last reading, with its old seen_at, until Skydive shows a new one
    if cfg.log.debug:
        print("parachute: debug logging on (the log now records what you say)", flush=True)  # as the menu says it
    banner = f"parachute listening for '{cfg.wake.word}'" + (" (dry run)" if args.dry_run else "")
    ctl.loading = load_message(cfg.stt.model)  # the menu's status until warm() returns; the log says it too
    print(f"parachute: {ctl.loading}", flush=True)
    if cmd == "run":
        return ctl.warm_then_run(banner)
    from Foundation import NSUserName

    from parachute.menubar import run_menubar  # lazy: AppKit, only for the menu bar
    from parachute.setup import Setup, System, team_id

    ctl.thread = threading.Thread(target=ctl.warm_then_run, args=(banner,), name="parachute-loop", daemon=True)
    ctl.thread.start()
    # a dry run never touches the helper's socket or the login item
    setup = Setup(System(), team_id() if bundle else None, NSUserName(), helper=not args.dry_run,  # voice: 1 ping
                  login=bundle and not args.dry_run, relaunch=bundle and not args.dry_run,  # open -n runs it live
                  typed=lambda: cfg.skydive.delivery == "text")  # read live: the Delivery menu changes it
    print(f"setup: team {setup.team or 'none (install needs a signed build)'}", flush=True)
    setup.start()
    run_menubar(ctl, cfg_path, setup)  # takes the main thread until Quit


if __name__ == "__main__":
    main()

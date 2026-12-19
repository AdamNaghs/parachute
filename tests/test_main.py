import json
import os
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import parachute.__main__ as m
from parachute.audio import record_utterance as real_record_utterance
from parachute.audio import wait_for_speech as real_wait_for_speech
from parachute import config, keyboard, settings, setup, skydive
from parachute.config import Config
from parachute.ledger import Ledger, report

BLOCK = np.zeros(1600, dtype=np.float32)


class FakeOverlay:
    """T1b: the live box, recorded; the real panel is never built in tests."""
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):  # show / finish / hide
        return lambda *a: self.calls.append((name, *a))


class FakeLive:
    """T1b: the live worker. script: (final, draft) texts it reports while the capture runs (at close())."""
    script, made = [], []

    def __init__(self, stt, on_text):
        self.on_text, self.closed = on_text, False
        FakeLive.made.append(self)

    def feed(self, block, speech):
        pass

    def close(self):
        for final, draft in FakeLive.script:
            self.on_text(final, draft)
        FakeLive.script, self.closed = [], True


@pytest.fixture(autouse=True)
def fake_live(monkeypatch):
    box = FakeOverlay()
    monkeypatch.setattr(m, "overlay", box)
    monkeypatch.setattr(m, "Live", FakeLive)
    FakeLive.script, FakeLive.made = [], []
    return box


@pytest.fixture(autouse=True)
def tmp_settings(tmp_path, monkeypatch):
    """Tests never read or write the real ~/.parachute/settings.json (main() and apply_settings read it), nor take
    the real single-instance lock or write the real log."""
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")
    monkeypatch.setattr(config, "LOCK", tmp_path / "parachute.lock")
    monkeypatch.setattr(config, "LOG", tmp_path / "parachute.log")
    monkeypatch.setattr(config, "HOME_CONFIG", tmp_path / "c.toml")  # what every non-dry run reads
    for k, v in os.environ.items():  # a locked main() pops HF_* (SEC1b): put this process's back afterwards
        if k.startswith(("HF_", "HUGGINGFACE_")):
            monkeypatch.setenv(k, v)


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


class Sky:
    def __init__(self):
        self.calls, self.mic, self.visible, self.working, self.busy_reads = [], False, False, False, 0
        self.reply, self.end_step = False, "minimize"  # reply: Skydive's answer overlay is on screen
        self.running = True
        self.on_screen = False
        self.usage_reads, self.usage_shown = 0, None  # usage(): how often it was read, what the panel shows
        self.last_send = {"focus_retry": False, "paste_fallback": False, "clipboard_restore_failed": False}
        self.last_hide = {"keyboard": "unknown", "hide_steps": [], "on_screen_after": False, "ax_hidden_after": False}
        self.last_mute_buttons = None

    def mic_active(self):
        return self.mic

    def busy(self):
        self.busy_reads += 1
        return self.working

    def is_running(self):
        return self.running

    def is_visible(self):
        return self.visible

    def ensure_voice(self, cancelled=None):
        self.calls.append(("ensure_voice",))
        return True

    def reply_on_screen(self):
        return self.reply

    def launcher_on_screen(self):  # P5: a read, like is_visible(): not in calls. on_screen: up, though AX-hidden
        return self.visible or self.on_screen

    def frame(self):  # T1b-3: Skydive's frame for the live box; a read, like busy(): not in calls. None: not up
        return None

    def usage(self):  # a read, like busy(): not in calls
        self.usage_reads += 1
        return self.usage_shown

    def end_session(self, action):
        self.calls.append(("end_session", action))
        return self.end_step

    def open(self, cancelled=None):
        self.calls.append(("open",))
        self.visible = True
        return True

    def clear_draft(self, owned=False):
        self.calls.append(("clear_draft",))
        return 0

    def __getattr__(self, name):
        return lambda *a: self.calls.append((name, *a)) or True


class Spotter:
    fire = False

    def feed(self, block):
        fired, self.fire = self.fire, False
        return fired


class Vad:
    speech = False

    def is_speech(self, block):
        return self.speech


class Stt:
    backend = "parakeet"

    def __init__(self):
        self.texts, self.seen, self.sky = [], [], None

    def transcribe(self, audio):
        self.seen.append(names(self.sky))  # Skydive calls made before this transcript was ready
        return self.texts.pop(0)


def fake_parse(text, cfg):
    words = text.lower().replace(",", "").split()
    if not words or words[0] != "computah":
        return None
    rest = text.split(None, 1)[1] if len(words) > 1 else ""
    return ("stop", "") if rest.lower() == "stop" else ("command", rest) if rest else ("wake", "")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "record_utterance", lambda *a: BLOCK)
    monkeypatch.setattr(m, "wait_for_speech", lambda *a: True)  # the follow-up tests below use the real one
    monkeypatch.setattr(m, "parse_command", fake_parse)
    cfg = Config()
    cfg.skydive.prewarm = False  # tests below the prewarm section cover the plain flow
    cfg.skydive.delivery = "text"  # the typed flow; the voice tests (delivery = "voice", the default) set it back
    clock, sky, spotter, stt = Clock(), Sky(), Spotter(), Stt()
    stt.sky = sky
    path = tmp_path / "ledger.jsonl"
    chimes = []
    ctl = m.Controller(cfg, SimpleNamespace(drain=lambda: None), spotter, Vad(), stt, sky,
                       Ledger(str(path), now=time.time), clock,
                       chime=lambda: chimes.append(1))

    class E:
        pass
    e = E()
    e.__dict__.update(cfg=cfg, clock=clock, sky=sky, spotter=spotter, stt=stt, ctl=ctl, path=path, chimes=chimes)

    def say(*texts):
        stt.texts += texts
        spotter.fire = True
        ctl.on_block(BLOCK)
    e.say = say
    e.events = lambda: [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return e


def names(sky):
    return [c[0] for c in sky.calls]


def test_command_opens_types_and_logs(env):
    env.say("Computah, open Safari")
    assert env.sky.calls == [("open",), ("ensure_typing",), ("send_command", "open Safari")]
    assert env.stt.seen == [[]]  # prewarm off: nothing opens until the transcript is ready
    assert env.ctl.active
    ev = env.events()
    assert [e["event"] for e in ev] == ["wake", "command"]
    assert ev[1]["text"] == "open Safari" and "latency_s" in ev[1]
    env.say("Computah, go to apple.com")  # already ACTIVE: no second open
    assert names(env.sky)[3:] == ["ensure_typing", "send_command"]


def test_command_event_times_each_step(env):
    def slow(name, secs, result=True):
        def call(*a):
            env.sky.calls.append((name, *a))
            env.clock.t += secs
            return result
        return call
    transcribe = env.stt.transcribe
    env.stt.transcribe = lambda audio: (setattr(env.clock, "t", env.clock.t + 0.75), transcribe(audio))[1]
    env.sky.open, env.sky.ensure_typing = slow("open", 1.5), slow("ensure_typing", 0.25)
    send = slow("send_command", 2.0)
    env.sky.send_command = lambda cmd: (env.sky.last_send.update(focus_retry=True), send(cmd))  # needed the retry
    env.say("Computah, open Safari")
    ev = env.events()[-1]
    assert ev["event"] == "command" and ev["latency_s"] == 4.5
    assert (ev["stt_s"], ev["open_s"], ev["ensure_typing_s"], ev["type_s"], ev["focus_retry"]) == (
        0.75, 1.5, 0.25, 2.0, True)
    send = slow("send_command", 0.5)
    env.sky.send_command = lambda cmd: (env.sky.last_send.update(focus_retry=False), send(cmd))
    env.say("Computah, go to apple.com")  # already open: no open step
    ev = env.events()[-1]
    assert (ev["open_s"], ev["type_s"], ev["focus_retry"], ev["clipboard_restore_failed"]) == (0.0, 0.5, False, False)
    assert ev["paste_fallback"] is False
    assert [k for k, v in ev.items() if isinstance(v, str)] == ["event", "text"]  # the only text stays "text"


def test_clipboard_restore_failure_is_logged_without_contents(env):
    def send(cmd):
        env.sky.last_send["clipboard_restore_failed"] = True
        raise RuntimeError("pasted command (11 chars) didn't match Skydive's field; not submitted")
    env.sky.send_command = send
    env.say("Computah, open Safari")
    err = next(e for e in env.events() if e["event"] == "skydive_error")
    assert err["clipboard_restore_failed"] is True and err["step"] == "send_command"
    assert "open Safari" not in json.dumps(err)


def test_stop_ends_session(env):
    env.say("Computah, open Safari")
    env.clock.t += 5
    env.say("Computah stop")
    assert names(env.sky)[-2:] == ["stop_task", "end_session"]
    assert ("end_session", "minimize_verified") in env.sky.calls
    assert not env.ctl.active
    end = env.events()[-1]
    assert end["event"] == "session_end" and end["end_reason"] == "stop" and end["open_s"] == 5.0
    assert end["end_step"] == "minimize"


def test_stop_while_idle_and_hidden_is_ignored(env):
    env.say("Computah stop")
    assert env.sky.calls == []
    assert [e["event"] for e in env.events()] == ["wake", "stop_ignored"]


def test_stop_while_idle_ends_hand_opened_skydive(env):
    env.sky.visible = True
    env.say("Computah stop")
    assert names(env.sky) == ["stop_task", "end_session"]
    end = env.events()[-1]
    assert end["event"] == "session_end" and end["open_s"] == 0.0 and end["end_reason"] == "stop"


def test_idle_end_when_working_never_shows(env):
    env.say("Computah, what is 2 plus 2")  # trivial answers never show 'Working'
    poll(env, int(env.cfg.skydive.idle_timeout_s) - 1)
    assert env.ctl.active
    poll(env)
    assert not env.ctl.active and names(env.sky)[-1] == "end_session"
    assert env.events()[-1]["end_reason"] == "idle"


def test_done_after_grace_once_working_disappears(env):
    env.say("Computah, open Calculator")
    env.sky.working = True
    poll(env, 30)  # a long task: never ended for time
    assert env.ctl.active
    env.sky.working = False
    poll(env, int(env.cfg.skydive.done_grace_s) - 1)
    assert env.ctl.active
    poll(env)
    assert not env.ctl.active and env.events()[-1]["end_reason"] == "done"


def test_new_command_resets_busy_seen(env):
    env.say("Computah, open Calculator")
    env.sky.working = True
    poll(env, 2)
    env.sky.working = False
    env.say("Computah, what is 2 plus 2")  # this one never shows 'Working': idle rule, not done rule
    poll(env, int(env.cfg.skydive.done_grace_s) + 1)
    assert env.ctl.active
    poll(env, int(env.cfg.skydive.idle_timeout_s))
    assert env.events()[-1]["end_reason"] == "idle"


def test_short_gap_in_busy_is_not_done(env):
    env.say("Computah, open Calculator")
    for working in [True] * 3 + [False] + [True] * 5:  # 'Working' ends just before the agent windows appear
        env.sky.working = working
        poll(env)
    assert env.ctl.active and "end_session" not in names(env.sky)


def ended(env):
    return [e for e in env.events() if e["event"] == "session_end"]


def test_reply_lingers_then_ends(env):
    env.say("Computah, what is 2 plus 2")
    env.sky.reply = True  # "2+2=4" drawn on screen
    poll(env, int(env.cfg.skydive.idle_timeout_s))
    last = env.events()[-1]
    assert env.ctl.active and last["event"] == "linger" and last["s"] == env.cfg.skydive.reply_linger_s
    poll(env, int(env.cfg.skydive.reply_linger_s) - 1)
    assert env.ctl.active and not ended(env)
    poll(env)
    assert not env.ctl.active and ended(env)[-1]["end_reason"] == "idle"
    assert [e["event"] for e in env.events()].count("linger") == 1


def test_linger_ends_early_when_the_reply_goes(env):
    env.say("Computah, open Calculator")
    env.sky.working, env.sky.reply = True, True
    poll(env, 3)
    env.sky.working = False
    poll(env, int(env.cfg.skydive.done_grace_s) + 2)
    assert env.ctl.active
    env.sky.reply = False
    poll(env)
    assert not env.ctl.active and ended(env)[-1]["end_reason"] == "done"


def test_wake_word_during_linger_cancels_the_end(env):
    env.say("Computah, what is my favorite color? Ask me")
    env.sky.reply = True  # the question is on screen
    poll(env, int(env.cfg.skydive.idle_timeout_s) + 5)
    env.say("hmm")  # a false trigger mid-linger: the linger restarts rather than ending underneath it
    poll(env, int(env.cfg.skydive.reply_linger_s) - 1)
    assert env.ctl.active and not ended(env)
    env.say("Computah, banana")  # the answer: a new command, new done/idle timers
    poll(env, int(env.cfg.skydive.idle_timeout_s) - 1)
    assert env.ctl.active and not ended(env)
    assert names(env.sky)[-1] == "send_command"


def test_busy_end_keeps_watching_until_really_done(env):
    env.say("Computah, open Calculator")
    env.sky.working, env.sky.end_step = True, "busy"  # Skydive ignores Control+Space while busy
    env.say("Computah stop")
    assert env.ctl.active and not ended(env)
    poll(env, 120)  # a long task: supervised, no retries, no give-up
    assert env.ctl.active and names(env.sky).count("end_session") == 1 and not ended(env)
    env.sky.working, env.sky.end_step = False, "minimize"
    poll(env, int(env.cfg.skydive.done_grace_s) - 1)
    assert env.ctl.active
    poll(env)
    assert not env.ctl.active and ended(env)[-1]["end_reason"] == "done" and ended(env)[-1]["end_step"] == "minimize"


def test_busy_stop_on_hand_opened_skydive_is_supervised(env):
    env.sky.visible, env.sky.end_step = True, "busy"
    env.say("Computah stop")
    assert env.ctl.active and not ended(env)
    env.sky.end_step = "minimize"
    poll(env, int(env.cfg.skydive.done_grace_s))
    assert not env.ctl.active and ended(env)[-1]["end_reason"] == "done"


def test_shutdown_does_not_wait_on_busy(env):
    env.say("Computah, open Calculator")
    env.sky.end_step = "busy"
    env.ctl.shutdown()
    assert not env.ctl.active and ended(env)[-1]["end_reason"] == "exit" and ended(env)[-1]["end_step"] == "busy"


def test_busy_not_read_when_idle_and_mic_off(env):
    poll(env, 5)
    assert env.sky.busy_reads == 0
    env.sky.mic = True
    poll(env)
    assert env.sky.busy_reads == 1


def test_guard_skipped_while_busy(env):
    env.sky.mic = env.sky.working = True
    poll(env, int(env.cfg.guard.silent_listen_s) + 5)
    assert "ensure_typing" not in names(env.sky)
    env.sky.working = False
    poll(env)
    assert names(env.sky) == ["ensure_typing"]


def test_we_muted_only_when_ensure_typing_succeeds(env):
    env.sky.ensure_typing = lambda: env.sky.calls.append(("ensure_typing",)) or False
    env.sky.mic = True
    poll(env, int(env.cfg.guard.silent_listen_s) + 1)
    assert "guard" in [e["event"] for e in env.events()] and not env.ctl.we_muted
    env.say("Computah, open Safari")
    assert not env.ctl.we_muted


def boom(exc):
    def fail(*a):
        raise exc
    return fail


@pytest.mark.parametrize("step", ["open", "ensure_typing", "send_command", "stop_task"])
def test_skydive_errors_are_logged_and_end_the_session(env, capsys, step):
    setattr(env.sky, step, boom(RuntimeError(f"{step} broke")))
    env.sky.visible = True
    env.say("Computah stop" if step == "stop_task" else "Computah, open Safari")
    ev = env.events()
    err = next(e for e in ev if e["event"] == "skydive_error")
    assert err["step"] == step and err["error"] == f"{step} broke"
    assert ev[-1]["event"] == "session_end" and ev[-1]["end_reason"] == ("stop" if step == "stop_task" else "error")
    assert not env.ctl.active and f"Skydive {step} failed" in capsys.readouterr().err


def test_permission_error_prints_the_fix(env, capsys):
    env.sky.open = boom(PermissionError("not trusted"))
    env.say("Computah, open Safari")
    err = capsys.readouterr().err
    assert "Privacy & Security > Accessibility" in err and "e.g. Terminal" in err


def test_end_survives_end_session_error(env):
    env.sky.end_session = boom(RuntimeError("stuck"))
    env.say("Computah, open Safari")
    env.say("Computah stop")
    ev = env.events()
    assert {"event": "skydive_error", "step": "end_session", "error": "stuck"}.items() <= ev[-2].items()
    assert ev[-1]["event"] == "session_end" and ev[-1]["end_step"] == "error" and not env.ctl.active


def test_guard_error_is_logged(env):
    env.sky.ensure_typing = boom(PermissionError("not trusted"))
    env.sky.mic = True
    poll(env, int(env.cfg.guard.silent_listen_s) + 1)
    ev = [e["event"] for e in env.events()]
    assert "skydive_error" in ev and "guard" in ev and not env.ctl.we_muted


def test_dry_run_reads_busy_and_state_but_never_acts(monkeypatch, capsys):
    calls = []
    fake = type("Sky", (), {"busy": staticmethod(lambda: True), "state": staticmethod(lambda: "working"),
                            "stop_task": staticmethod(lambda: calls.append("stop_task"))})
    monkeypatch.setattr(m, "skydive", fake)
    dry = m.DryRun()
    assert dry.busy() is True and dry.state() == "working"
    assert dry.stop_task() is None and calls == []
    assert "[dry-run] skydive.stop_task()" in capsys.readouterr().out


def test_false_trigger_does_nothing(env):
    env.say("hey there")
    assert env.sky.calls == [] and not env.ctl.active
    assert [e["event"] for e in env.events()] == ["wake", "false_trigger"]


def test_bare_wake_chimes_then_takes_next_utterance(env):
    env.say("Computah", "open Finder")
    assert env.chimes == [1]
    assert env.sky.calls[-1] == ("send_command", "open Finder")


def test_wake_only_followup_rechimes_then_takes_the_command(env):
    env.say("Computah", "Computah", "open Finder")  # L1b: the user said the wake word again after the chime
    assert env.chimes == [1, 1] and env.stt.texts == []
    assert env.sky.calls[-1] == ("send_command", "open Finder")
    assert [e["event"] for e in env.events()] == ["wake", "rechime", "command"]
    assert env.events()[1].keys() == {"event", "ts"}  # no text, no counts beyond the event itself


def test_wake_only_followup_rechimes_at_most_twice_then_no_followup(env):
    env.say("Computah", "Computah", "Computah", "Computah", "open Finder")
    assert env.chimes == [1, 1, 1] and env.stt.texts == ["open Finder"]  # 1 chime + REWAKE_MAX re-chimes
    assert [e["event"] for e in env.events()] == ["wake", "rechime", "rechime", "no_followup"]
    assert env.sky.calls == [] and not env.ctl.active  # never a false_trigger, nothing typed


def test_rechime_count_resets_on_the_next_wake(env):
    env.say("Computah", "Computah", "Computah", "Computah")
    env.say("Computah", "Computah", "open Finder")
    assert env.chimes == [1] * 5 and env.sky.calls[-1] == ("send_command", "open Finder")
    assert "false_trigger" not in [e["event"] for e in env.events()]


WAKE, QUEUED, SPEECH = 0.5, 0.3, 0.9  # sample values: the wake word, audio captured before the chime ended, the command


class StreamMic:
    """Like Mic: one shared block stream; lookback() = the last 2 s of blocks read; drain() forgets the lookback
    and everything captured but not read yet (`queued`)."""

    def __init__(self, lookback, first, queued, after):
        self.ring = deque(lookback, maxlen=20)
        self.queue, self.after, self.drains = deque(first + queued), iter(after), 0

    def blocks(self):
        while self.queue:
            b = self.queue.popleft()
            self.ring.append(b)
            yield b
        for b in self.after:
            self.ring.append(b)
            yield b

    def lookback(self):
        return np.concatenate(self.ring)

    def drain(self):
        self.ring.clear()
        self.queue.clear()
        self.drains += 1


class LoudVad:
    def is_speech(self, block):
        return bool(block.any())


def blocks(value, n):
    return [np.full(1600, value, np.float32) for _ in range(n)]


@pytest.fixture
def stream(env, monkeypatch):
    """env's controller on a StreamMic with the real record_utterance and wait_for_speech; heard = STT input."""
    monkeypatch.setattr(m, "record_utterance", real_record_utterance)
    monkeypatch.setattr(m, "wait_for_speech", real_wait_for_speech)
    heard, transcribe = [], env.stt.transcribe
    env.stt.transcribe = lambda audio: (heard.append(audio), transcribe(audio))[1]
    silence_end = int(env.cfg.capture.end_silence_s * 10)  # 1600-sample blocks are 0.1 s

    def run(*texts, first=(), queued=(), after=()):
        mic = StreamMic(blocks(WAKE, 5), list(first) + blocks(0, silence_end), list(queued), list(after))
        env.ctl.mic, env.ctl.vad = mic, LoudVad()
        env.say(*texts)
        return mic
    return SimpleNamespace(run=run, heard=heard, silence_end=silence_end)


def test_one_breath_command_keeps_the_lookback(env, stream):
    mic = stream.run("Computah, open Finder")
    assert mic.drains == 0 and (stream.heard[0] == WAKE).any()  # the wake word is in what Whisper hears
    assert env.sky.calls[-1] == ("send_command", "open Finder") and env.chimes == []


def test_bare_wake_waits_through_a_pause_and_skips_pre_chime_audio(env, stream):
    after = blocks(0, 20) + blocks(SPEECH, 5) + blocks(0, stream.silence_end)  # 2 s pause, then the command
    mic = stream.run("Computah", "open Finder", queued=blocks(QUEUED, 6), after=after)
    assert env.chimes == [1] and mic.drains == 1
    followup = stream.heard[1]
    assert (followup == SPEECH).any() and not (followup == WAKE).any() and not (followup == QUEUED).any()
    assert env.sky.calls[-1] == ("send_command", "open Finder")
    assert [e["event"] for e in env.events()] == ["wake", "command"]


def test_bare_wake_then_silence_is_no_followup(env, stream):
    wait_blocks = int(env.cfg.capture.followup_wait_s * 10)
    stream.run("Computah", queued=blocks(QUEUED, 6), after=blocks(0, wait_blocks + 50))
    assert env.chimes == [1] and len(stream.heard) == 1  # never transcribed again
    assert [e["event"] for e in env.events()] == ["wake", "no_followup"] and env.events()[-1].keys() == {
        "event", "ts"}
    assert env.sky.calls == [] and not env.ctl.active


def _two_wakes(env, stream, monkeypatch, capsys):
    """A false trigger, then a bare wake with no follow-up, through the real parse_command; stdout, ts masked."""
    import re
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    wait_blocks = int(env.cfg.capture.followup_wait_s * 10)
    stream.run("My computer is slow")
    stream.run("Computah.", after=blocks(0, wait_blocks + 50))
    return re.sub(r'"ts": [0-9.]+', '"ts": T', capsys.readouterr().out).splitlines()


def test_debug_off_leaves_todays_log_lines_unchanged(env, stream, monkeypatch, capsys):
    off = _two_wakes(env, stream, monkeypatch, capsys)
    env.cfg.log.debug = True  # the controller registered env.cfg: the menu's apply_settings mutates it in place
    on = _two_wakes(env, stream, monkeypatch, capsys)
    assert not any(x.startswith("debug:") or "alias" in x or "similarity" in x for x in off)
    assert '"event": "false_trigger", "text": "My computer is slow"' in off[1]  # today's event, unchanged
    assert [x for x in on if not x.startswith("debug:")] == off  # byte for byte, bar the timestamps


def test_debug_on_explains_a_false_trigger_a_silent_bare_wake_and_a_command(env, stream, monkeypatch, capsys):
    env.cfg.log.debug = True
    lines = [x for x in _two_wakes(env, stream, monkeypatch, capsys) if x.startswith("debug:")]
    stream.run("Commuter, open Finder")
    lines += [x for x in capsys.readouterr().out.splitlines() if x.startswith("debug:")]
    assert lines == [
        "debug: capture: 1.30 s with 0.5 s lookback; speech none after the lookback; ended by silence",
        "debug: wake check: first words 'my computer is', best alias 'compute' similarity 0.22 (needs 0.80): rejected",
        "debug: capture: 1.30 s with 0.5 s lookback; speech none after the lookback; ended by silence",
        "debug: wake check: first words 'computah', best alias 'computah' similarity 1.00 (needs 0.80): accepted",
        "debug: wake check: nothing after the wake word: bare wake",
        "debug: followup: no speech in 5.0 s",
        "debug: capture: 1.30 s with 0.5 s lookback; speech none after the lookback; ended by silence",
        "debug: wake check: first words 'commuter', best alias 'computer' similarity 0.88 (needs 0.80): accepted",
        "debug: stop phrases: 'open finder' matched none: a command",
    ]
    assert env.sky.calls[-1] == ("send_command", "open Finder")


def test_debug_turned_off_mid_run_stops_at_once(env, stream, monkeypatch, capsys):
    env.cfg.log.debug = True
    assert any(x.startswith("debug:") for x in _two_wakes(env, stream, monkeypatch, capsys))
    env.cfg.log.debug = False  # the menu's apply_settings sets it on this same live object
    assert not any(x.startswith("debug:") for x in _two_wakes(env, stream, monkeypatch, capsys))


def test_bare_wake_while_visible_regrabs_focus_at_the_chime(env):
    env.ctl.chime = lambda: env.sky.calls.append(("chime",))
    env.sky.visible = True  # e.g. the reply linger: the panel is up, focus may be elsewhere
    env.say("Computah", "open Finder")
    assert names(env.sky) == ["focus_composer", "chime", "open", "ensure_typing", "send_command"]
    env.sky.calls.clear()
    env.sky.visible = False  # hidden: open() comes later; send_command regrabs before typing
    env.ctl.active = False
    env.say("Computah", "open Finder")
    assert names(env.sky) == ["chime", "open", "ensure_typing", "send_command"]


def busy_task(env, mode):
    """An active session whose task Skydive is still doing (panel up); Skydive calls recorded from here on."""
    env.cfg.skydive.busy_wake = mode
    env.ctl.chime = lambda: env.sky.calls.append(("chime",))
    env.say("Computah, uninstall Ollama")
    env.sky.working = env.sky.visible = True
    poll(env, 3)
    env.sky.calls.clear()
    return len(env.events())


def test_busy_wake_listen_opens_skydive_mic_before_transcribing(env):
    n = busy_task(env, "listen")
    env.say("Computah, also delete its models")
    assert env.stt.seen[-1] == ["ensure_voice", "chime"]  # Skydive was listening before Whisper ran
    assert names(env.sky) == ["ensure_voice", "chime"]  # Skydive heard it by voice: nothing typed or pasted
    assert [(e["event"], e.get("listening")) for e in env.events()[n:]] == [("wake", None), ("busy_listen", True)]
    assert env.ctl.active


def test_busy_wake_listen_still_hears_stop(env):
    busy_task(env, "listen")
    env.say("Computah stop")
    assert names(env.sky) == ["ensure_voice", "chime", "stop_task", "end_session"]


@pytest.mark.parametrize("why", ["ensure_voice_false", "ensure_voice_raises", "panel_hidden"])
def test_busy_wake_listen_failure_queues_the_command(env, why):
    n = busy_task(env, "listen")
    if why == "panel_hidden":
        env.sky.visible = False  # ensure_voice would Control+Space it open: not while busy
    else:
        env.sky.ensure_voice = (lambda: False) if why == "ensure_voice_false" else boom(RuntimeError("no Speak"))
    env.say("Computah, also delete its models")
    ev = [e["event"] for e in env.events()[n:]]
    assert ev[-2:] == ["busy_listen", "queued"] and env.events()[-2]["listening"] is False
    assert "chime" not in names(env.sky) and "send_command" not in names(env.sky)
    env.sky.working = False
    poll(env, int(env.cfg.skydive.done_grace_s))
    assert env.sky.calls[-1] == ("send_command", "also delete its models") and env.ctl.active


def test_busy_wake_queue_sends_the_newest_command_when_done(env):
    n = busy_task(env, "queue")
    env.say("Computah, also delete its models")
    env.say("Computah, actually open Finder")  # replaces the held one
    assert env.sky.calls == []  # no ensure_voice, no focus, no keys while busy
    queued = [e for e in env.events()[n:] if e["event"] == "queued"]
    assert len(queued) == 2 and all(e.keys() == {"event", "ts"} for e in queued)  # never the text
    env.sky.working = False
    poll(env, int(env.cfg.skydive.done_grace_s) - 1)
    assert "send_command" not in names(env.sky)
    poll(env)
    assert names(env.sky) == ["ensure_typing", "send_command"] and env.sky.calls[-1][1] == "actually open Finder"
    assert env.ctl.active and env.events()[-1]["event"] == "command" and not ended(env)
    assert env.ctl.busy_seen is False  # a new command: new done/idle timers


def test_held_command_is_dropped_when_the_session_ends(env):
    busy_task(env, "queue")
    env.say("Computah, also delete its models")
    env.say("Computah stop")
    assert names(env.sky) == ["stop_task", "end_session"] and env.ctl.held is None
    env.sky.working = False
    poll(env, 20)
    assert "send_command" not in names(env.sky)


@pytest.mark.parametrize("mode", ["listen", "queue"])
def test_busy_wake_never_grabs_focus_or_types(env, mode):
    busy_task(env, mode)
    env.say("Computah", "also delete its models")  # bare wake too: no regrab at the chime
    env.say("Computah, and empty the trash")
    assert set(names(env.sky)) <= {"ensure_voice", "chime"}  # not focus_composer/open/ensure_typing/send_command


def outside_busy(env, mode, visible=True):
    """Skydive doing a task the user started by hand (no parachute session); Skydive calls recorded from here."""
    env.cfg.skydive.busy_wake = mode
    env.ctl.chime = lambda: env.sky.calls.append(("chime",))
    env.sky.working, env.sky.visible = True, visible
    assert not env.ctl.active
    return len(env.events())


NEVER_WHILE_BUSY = {"open", "ensure_typing", "send_command", "focus_composer", "end_session"}  # + Control+Space


def test_outside_session_busy_listen_adopts_and_hides_when_done(env):
    n = outside_busy(env, "listen")
    env.say("Computah, also delete its models")
    assert names(env.sky) == ["ensure_voice", "chime"] and env.ctl.active
    assert [(e["event"], e.get("adopted")) for e in env.events()[n:]] == [("wake", None), ("busy_listen", True)]
    env.sky.working = False
    poll(env, int(env.cfg.skydive.done_grace_s))
    assert names(env.sky)[-1] == "end_session" and ended(env)[-1]["end_reason"] == "done"


def test_outside_session_busy_listen_needs_a_visible_panel(env):
    outside_busy(env, "listen", visible=False)
    env.say("Computah, also delete its models")
    assert env.sky.calls == []  # ensure_voice would Control+Space it open: queued instead
    last = env.events()[-1]
    assert last["event"] == "queued" and last["adopted"] is True


@pytest.mark.parametrize("bare", [False, True])
def test_outside_session_busy_queue_touches_nothing_then_sends_when_done(env, bare):
    env.cfg.skydive.prewarm = True  # and no prewarm either
    n = outside_busy(env, "queue")
    env.say(*(["Computah", "open Finder"] if bare else ["Computah, open Finder"]))
    assert names(env.sky) == (["chime"] if bare else [])  # no open/regrab/ensure_typing/send_command
    assert [e["event"] for e in env.events()[n:]] == ["wake", "queued"] and env.events()[-1]["adopted"] is True
    env.sky.working = False
    poll(env, int(env.cfg.skydive.done_grace_s))
    assert names(env.sky)[-2:] == ["ensure_typing", "send_command"] and env.sky.calls[-1][1] == "open Finder"
    assert env.ctl.active and not NEVER_WHILE_BUSY & set(names(env.sky)[:-2])


def test_bare_wake_never_regrabs_a_busy_skydive_outside_a_session(env):
    outside_busy(env, "listen")
    env.say("Computah", "open Finder")
    assert names(env.sky) == ["ensure_voice", "chime"]  # no focus_composer at the chime


def test_command_refuses_a_skydive_that_turned_busy(env):
    env.sky.working = True  # busy after the wake check (a race), or busy_wake set to something else
    env.cfg.skydive.busy_wake = ""
    env.say("Computah, open Finder")
    assert env.sky.calls == [] and env.events()[-1].keys() == {"event", "ts"}
    assert env.events()[-1]["event"] == "busy_refused"


def test_guard_fires_only_after_silence(env):
    env.sky.mic = True
    silent = env.cfg.guard.silent_listen_s
    for _ in range(int(silent) - 1):
        env.clock.t += 1
        env.ctl.on_block(BLOCK)
    assert "ensure_typing" not in names(env.sky)
    env.clock.t += 1
    env.ctl.on_block(BLOCK)
    assert names(env.sky) == ["ensure_typing"]
    assert env.events()[-1]["event"] == "guard"
    env.clock.t += 1  # no second press until another full silent period
    env.ctl.on_block(BLOCK)
    assert names(env.sky) == ["ensure_typing"]


def test_guard_waits_while_user_speaks(env):
    env.sky.mic = True
    env.ctl.vad.speech = True
    for _ in range(30):
        env.clock.t += 1
        env.ctl.on_block(BLOCK)
    assert env.sky.calls == []


def test_mic_seconds_in_and_out_of_session(env):
    env.sky.mic = True
    for _ in range(3):  # 3 s of hand-opened Skydive listening
        env.clock.t += 1
        env.ctl.on_block(BLOCK)
    env.say("Computah, open Safari")  # flushes the outside span
    for _ in range(2):
        env.clock.t += 1
        env.ctl.on_block(BLOCK)
    env.ctl.shutdown()
    ev = env.events()
    assert {"event": "mic", "s": 3.0}.items() <= next(e for e in ev if e["event"] == "mic").items()
    end = ev[-1]
    assert end["event"] == "session_end" and end["end_reason"] == "exit" and end["skydive_mic_s"] == 2.0


def test_report_sums(tmp_path):
    now = time.time()
    lines = [
        {"ts": now - 1, "event": "session_end", "open_s": 120, "skydive_mic_s": 30},
        {"ts": now - 1, "event": "mic", "s": 30},
        {"ts": now - 1, "event": "guard"},
        {"ts": now - 1, "event": "false_trigger", "text": "x"},
        {"ts": now - 3 * 86400, "event": "session_end", "open_s": 60, "skydive_mic_s": 0},
        {"ts": now - 3 * 86400, "event": "false_trigger", "text": "y"},
        {"ts": now - 10 * 86400, "event": "session_end", "open_s": 999, "skydive_mic_s": 999},
    ]
    path = tmp_path / "l.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in lines))
    r = report(str(path), now)
    assert r["today"] == {"sessions": 1, "open_min": 2.0, "listen_min": 1.0, "guard": 1, "false_triggers": 1,
                          "commands": 0, "billed_min": 2.5, "saved_min": 0.0, "outside_min": 0.5}
    assert r["last 7 days"] == {"sessions": 2, "open_min": 3.0, "listen_min": 1.0, "guard": 1, "false_triggers": 2,
                                "commands": 0, "billed_min": 3.5, "saved_min": 0.0, "outside_min": 0.5}


def test_cli_report(tmp_path, capsys):
    (tmp_path / "c.toml").write_text(f'[log]\nledger = "{tmp_path / "l.jsonl"}"\n')
    m.main(["report"])
    assert "today: 0 sessions" in capsys.readouterr().out


def poll(env, n=1):
    for _ in range(n):
        env.clock.t += 1
        env.ctl.on_block(BLOCK)


def test_self_mute_is_logged_and_not_undone(env):
    env.say("Computah, open Safari")
    env.sky.mic = True  # user switched Skydive to voice by hand
    poll(env, 2)
    env.sky.mic = False  # user told Skydive "stop listening"
    poll(env, 2)
    assert names(env.sky) == ["open", "ensure_typing", "send_command"]
    assert "self_mute" in [e["event"] for e in env.events()]


def test_own_mute_is_not_self_mute(env):
    def ensure_typing():  # like the real one: returns True once the mic is off
        env.sky.calls.append(("ensure_typing",))
        env.sky.mic = False
        return True
    env.sky.ensure_typing = ensure_typing
    env.sky.mic = True
    poll(env, 2)
    env.say("Computah, open Safari")  # our ensure_typing turns it off
    poll(env, 2)
    env.sky.mic = True
    poll(env, int(env.cfg.guard.silent_listen_s) + 2)  # guard's ensure_typing turns it off
    assert ("guard" in [e["event"] for e in env.events()]) and env.sky.mic is False
    env.sky.mic = True
    poll(env, 1)
    env.say("Computah stop")  # end_session: session over, mic off is ours too
    env.sky.mic = False
    poll(env, 2)
    assert "self_mute" not in [e["event"] for e in env.events()]


# --- prewarm: open Skydive (Typing) while Whisper transcribes


@pytest.fixture
def warm(env):
    env.cfg.skydive.prewarm = True
    opened = threading.Event()
    env.sky.open = lambda: env.sky.calls.append(("open",)) or opened.set()
    transcribe = env.stt.transcribe

    def slow_transcribe(audio):  # returns only once the prewarm thread has opened Skydive
        assert opened.wait(2), "open() did not run while transcribing"
        return transcribe(audio)
    env.stt.transcribe = slow_transcribe
    return env


def test_prewarm_overlaps_transcription(warm):
    warm.say("Computah, open Safari")
    assert warm.stt.seen[0][:1] == ["open"]
    assert names(warm.sky) == ["open", "ensure_typing", "send_command"]  # no second ensure_typing
    assert warm.ctl.active and [e["event"] for e in warm.events()] == ["wake", "command"]


@pytest.mark.parametrize("text", ["hey there", "Computah stop"])
def test_prewarm_wasted_on_false_trigger_or_stop(warm, text):
    warm.stt.texts.append(text)
    warm.spotter.fire = True
    real = warm.stt.transcribe
    warm.stt.transcribe = lambda a: (setattr(warm.clock, "t", warm.clock.t + 1.5), real(a))[1]
    warm.ctl.on_block(BLOCK)
    assert names(warm.sky) == ["open", "ensure_typing", "end_session"]
    assert not warm.ctl.active
    ev = warm.events()[-1]
    assert ev["event"] == "prewarm_wasted" and ev["open_s"] == 1.5 and ev["end_step"] == "minimize"


def test_prewarm_skipped_when_session_open(warm):
    warm.say("Computah, open Safari")
    warm.say("Computah, go to apple.com")
    assert names(warm.sky)[3:] == ["ensure_typing", "send_command"]


def test_prewarm_error_is_logged_not_raised(env):
    env.cfg.skydive.prewarm = True
    env.sky.open = boom(RuntimeError("no accessibility"))
    env.say("Computah, open Safari")
    assert "send_command" not in names(env.sky)
    ev = env.events()
    assert {"event": "skydive_error", "step": "prewarm"}.items() <= ev[-2].items()
    assert ev[-1]["end_reason"] == "error" and not env.ctl.active


def test_cli_report_counts_prewarm_wasted(tmp_path, capsys):
    led = tmp_path / "l.jsonl"
    led.write_text(json.dumps({"ts": time.time(), "event": "prewarm_wasted", "open_s": 1.2}) + "\n")
    (tmp_path / "c.toml").write_text(f'[log]\nledger = "{led}"\n')
    m.main(["report"])
    assert "0 false triggers, 1 prewarm wasted" in capsys.readouterr().out


# --- skydive.mic_while_busy = "on": Skydive's mic opens as it starts a task, so the user just talks to add to it


def mic_busy(env, mode="on", visible=True):
    """A command, then Skydive starts working on it; Skydive calls recorded from the busy edge on."""
    env.cfg.skydive.mic_while_busy = mode
    env.ctl.chime = lambda: env.sky.calls.append(("chime",))
    env.sky.ensure_voice = lambda: env.sky.calls.append(("ensure_voice",)) or setattr(env.sky, "mic", True) or True
    env.say("Computah, uninstall Ollama")
    env.sky.calls.clear()
    n = len(env.events())
    env.sky.working, env.sky.visible = True, visible
    poll(env, 3)
    return n


def busy_mics(env, n=0):
    return [e["listening"] for e in env.events()[n:] if e["event"] == "busy_mic"]


def test_mic_while_busy_opens_skydive_mic_once_per_command(env):
    n = mic_busy(env)
    assert names(env.sky) == ["ensure_voice"] and busy_mics(env, n) == [True]
    assert env.events()[-1].keys() == {"event", "ts", "listening"}  # no text


def test_mic_while_busy_never_touches_a_hidden_panel(env):
    n = mic_busy(env, visible=False)
    assert env.sky.calls == [] and busy_mics(env, n) == [False]


def test_mic_while_busy_off_and_bad_values_do_nothing(env):
    n = mic_busy(env, mode="off")
    assert env.sky.calls == [] and busy_mics(env, n) == []
    env.sky.working = False
    poll(env, int(env.cfg.skydive.done_grace_s))
    env.cfg.skydive.mic_while_busy = "always"
    for _ in range(2):
        env.say("Computah, open Finder")
        env.sky.working = True
        poll(env, 2)
        env.sky.working = False
        poll(env, int(env.cfg.skydive.done_grace_s))
    assert "ensure_voice" not in names(env.sky)
    bad = [e for e in env.events() if e["event"] == "bad_setting"]
    assert bad == [{"event": "bad_setting", "ts": bad[0]["ts"], "mic_while_busy": "always"}]  # logged once


def test_mic_while_busy_failure_is_safe_and_not_retried(env):
    n = mic_busy(env)
    env.sky.calls.clear()
    env.sky.ensure_voice = lambda: env.sky.calls.append(("ensure_voice",)) and False  # AXPress found no button
    env.sky.mic = False
    env.ctl.voiced = False
    env.say("Computah, open Finder")  # busy: queued by busy_wake, not typed
    env.sky.working = False
    poll(env, int(env.cfg.skydive.done_grace_s))  # the held command goes out
    env.sky.calls.clear()
    env.sky.working = True
    poll(env, 4)
    assert names(env.sky) == ["ensure_voice"] and busy_mics(env, n)[-1] is False


def test_mic_while_busy_rearms_after_the_next_command(env):
    n = mic_busy(env)
    env.sky.working, env.sky.mic = False, False  # Skydive muted itself after its reply
    poll(env, 1)
    env.say("Computah, now delete its models")  # not busy: typed as usual, a new command
    env.sky.calls.clear()
    env.sky.working = True
    poll(env, 3)
    assert names(env.sky) == ["ensure_voice"] and busy_mics(env, n) == [True, True]


def test_mic_while_busy_never_opens_focuses_types_or_presses(env):
    mic_busy(env)  # records Skydive calls from the busy edge on
    poll(env, 20)
    assert names(env.sky) == ["ensure_voice"]  # never open/focus_composer/send_command/end_session (Control+Space)


def test_wake_while_skydive_already_listening_has_no_chime(env):
    mic_busy(env)
    env.cfg.skydive.busy_wake = "listen"
    env.sky.calls.clear()
    env.say("Computah, also delete its models")
    assert names(env.sky) == ["ensure_voice"]  # no chime, nothing typed: Skydive heard it
    env.say("Computah stop")
    assert names(env.sky)[-2:] == ["stop_task", "end_session"]


def test_guard_never_mutes_the_mic_we_turned_on(env):
    mic_busy(env)
    env.sky.working, env.sky.reply = False, True  # done, reply on screen: linger, mic still on
    env.cfg.skydive.reply_linger_s = env.cfg.guard.silent_listen_s + 10
    env.cfg.skydive.idle_timeout_s = 10**6
    poll(env, int(env.cfg.guard.silent_listen_s) + 5)
    assert "ensure_typing" not in names(env.sky) and "guard" not in [e["event"] for e in env.events()]
    assert env.ctl.active and env.ctl.mic_s_session > 0  # still billed as session mic time


@pytest.mark.parametrize("action", ["minimize", "minimize_verified"])
def test_session_end_turns_off_the_mic_we_turned_on(env, action):
    env.cfg.skydive.end_action = action
    mic_busy(env)
    env.sky.working = False
    poll(env, int(env.cfg.skydive.done_grace_s))
    assert ended(env)[-1]["end_reason"] == "done" and not env.ctl.voiced
    # minimize_verified: end_session itself mutes first (ensure_typing; test_end_session_stops_listening_...)
    want = ["ensure_typing", "end_session"] if action == "minimize" else ["end_session"]
    assert names(env.sky)[1:] == want


def test_minimize_end_verifies_when_the_mic_couldnt_be_muted(env):
    """T2: ensure_typing won't open a hidden Skydive while another app has the keyboard; plain minimize then ends
    as minimize_verified, which quits a Skydive that still listens (no billed listening)."""
    env.cfg.skydive.end_action = "minimize"
    mic_busy(env)
    env.sky.working = False
    env.sky.ensure_typing = lambda: env.sky.calls.append(("ensure_typing",)) or False
    poll(env, int(env.cfg.skydive.done_grace_s))
    assert env.sky.calls[-2:] == [("ensure_typing",), ("end_session", "minimize_verified")]


# --- menu bar (T16 part B): status(), pause, billed_s, settings, shutdown/restart, `parachute app`


def test_status_is_cached_and_never_asks_skydive(env):
    st = env.ctl.status
    assert st() == {"state": "idle", "last_error": None, "last_error_ts": None, "wake_word": "computah", "loading": None,
                    "notice": None, "usage": None}
    env.say("Computah, uninstall Ollama")
    assert st()["state"] == "session"
    env.sky.working = True
    poll(env, 1)
    for name in ("busy", "is_visible", "mic_active", "reply_on_screen"):
        setattr(env.sky, name, lambda: pytest.fail("status() asked Skydive"))
    assert st()["state"] == "busy"
    env.ctl.paused = True
    assert st()["state"] == "paused"


def test_status_error_never_holds_command_text(env):
    def send(text):
        raise RuntimeError(f"typed {text!r} but the field shows {text[:3]!r}")
    env.sky.send_command = send
    before = time.time()
    env.say("Computah, email my secret plan")
    st = env.ctl.status()
    assert st["last_error"] == "Skydive send_command failed (RuntimeError)" and st["last_error_ts"] >= before
    assert "secret" not in json.dumps(st) and "ema" not in json.dumps(st)


def test_billed_s_counts_busy_or_listening_only(env):
    env.say("Computah, uninstall Ollama")
    env.sky.working = True
    poll(env, 3)  # busy: billed
    env.sky.working, env.sky.mic = False, True
    poll(env, 2)  # Skydive listening: billed
    env.sky.mic = False
    poll(env, int(env.cfg.skydive.done_grace_s))  # neither: free
    end = ended(env)[-1]
    assert end["end_reason"] == "done" and end["billed_s"] == 5.0 and end["billed_s"] <= end["open_s"]
    assert env.ctl.billed_s == 0.0  # reset for the next session


def test_billed_s_never_exceeds_open_s(env):
    env.say("Computah, uninstall Ollama")
    env.ctl.billed_s = 999.0  # e.g. a long poll gap from before the session started
    env.clock.t += 2
    env.ctl.shutdown()
    end = ended(env)[-1]
    assert end["open_s"] == 2.0 and end["billed_s"] == 2.0


def test_paused_ignores_every_wake_but_finishes_the_session_and_guards(env):
    env.say("Computah, uninstall Ollama")
    env.ctl.paused = True
    env.sky.working = True
    poll(env, 2)
    n = len(env.events())
    env.say("Computah stop")
    assert env.stt.texts == ["Computah stop"] and not env.spotter.fire  # spotter fed, wake ignored
    assert "stop_task" not in names(env.sky) and env.events()[n:] == [] and env.ctl.active
    env.sky.working = False
    poll(env, int(env.cfg.skydive.done_grace_s))
    assert ended(env)[-1]["end_reason"] == "done"
    env.sky.mic = True  # a hand-opened Skydive left listening: the guard still mutes it
    poll(env, int(env.cfg.guard.silent_listen_s) + 1)
    assert "guard" in [e["event"] for e in env.events()]


def test_apply_settings_live_but_wake_word_waits_for_restart(env, monkeypatch):
    for key, value in [("skydive.busy_wake", "queue"), ("skydive.reply_linger_s", 20), ("wake.word", "Jarvis"),
                       ("paused", True)]:
        settings.save(key, value)
    env.ctl.apply_settings()
    sd = env.cfg.skydive
    assert (sd.busy_wake, sd.reply_linger_s, env.cfg.wake.word) == ("queue", 20.0, "Jarvis")
    assert env.ctl.status()["state"] == "paused" and env.ctl.status()["wake_word"] == "computah"
    settings.save("paused", False)
    env.ctl.apply_settings()
    seen = []
    monkeypatch.setattr(m, "parse_command", lambda text, w: seen.append(w) or fake_parse(text, w))
    env.cfg.wake.aliases, env.cfg.wake.stop_phrases = ["jarvy"], ["halt"]
    env.say("Computah, open Safari")  # still the running word until a restart
    assert env.sky.calls[-1] == ("send_command", "open Safari")
    w = seen[-1]  # word and aliases: what the spotter was built with; stop phrases: live
    assert (w.word, "jarvy" in w.aliases, w.stop_phrases) == ("computah", False, ["halt"])


class LoopMic:
    """A live-like mic: blocks until closed (closing ends blocks(), like the real stream's end marker)."""

    def __init__(self):
        self.closed, self.exits = threading.Event(), 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.exits += 1
        self.closed.set()

    def drain(self):
        pass

    def blocks(self):
        while not self.closed.wait(0.001):
            yield BLOCK


def test_shutdown_is_idempotent_and_closes_the_mic(env):
    env.ctl.mic = mic = LoopMic()
    env.say("Computah, uninstall Ollama")
    env.ctl.shutdown()
    env.ctl.shutdown()
    assert mic.exits == 1 and [e["end_reason"] for e in ended(env)] == ["exit"]


def test_shutdown_from_the_menu_stops_the_loop_thread(env):
    env.ctl.mic = mic = LoopMic()
    env.say("Computah, uninstall Ollama")
    env.ctl.thread = t = threading.Thread(target=env.ctl.run, daemon=True)
    t.start()
    env.ctl.shutdown()  # the menu's Quit, on the main thread
    assert not t.is_alive() and mic.closed.is_set() and [e["end_reason"] for e in ended(env)] == ["exit"]


def test_restart_reexecs_the_same_command(env, monkeypatch):
    execs = []
    monkeypatch.setattr(m.os, "execv", lambda *a: execs.append(a))  # never exec for real
    monkeypatch.setattr(m.sys, "orig_argv", ["/usr/bin/python3", "-m", "parachute", "app", "--config", "c.toml"])
    env.say("Computah, uninstall Ollama")
    env.ctl.restart()
    assert ended(env)[-1]["end_reason"] == "exit"
    assert execs == [(m.sys.executable, [m.sys.executable, "-m", "parachute", "app", "--config", "c.toml"])]


@pytest.mark.parametrize("delivery", ["text", "voice"])
@pytest.mark.parametrize("cmd, extra, bundle", [("run", [], False), ("app", [], False), ("app", ["--dry-run"], False),
                                                 ("app", [], True), ("app", ["--dry-run"], True)])
def test_cli_app_runs_the_loop_in_a_thread_and_the_menu_bar_on_main(tmp_path, monkeypatch, cmd, extra, bundle,
                                                                     delivery):
    import types

    import parachute.menubar as menubar
    import parachute.setup as setup
    stt = types.ModuleType("parachute.stt")
    stt.Transcriber = lambda cfg, word, aliases=(): SimpleNamespace(warm=lambda: None)  # no MLX
    stt.load_message = lambda model: "Loading speech model…"
    monkeypatch.setitem(__import__("sys").modules, "parachute.stt", stt)
    words, calls = [], []
    monkeypatch.setattr(m, "Mic", lambda lookback: LoopMic())
    monkeypatch.setattr(m, "Vad", lambda: Vad())
    monkeypatch.setattr(m, "WakeSpotter", lambda w: words.append(w.word) or Spotter())
    monkeypatch.setattr(m.Controller, "run", lambda self: calls.append(("run", threading.current_thread())))

    class Thread:
        def __init__(self, target, args, name, daemon):
            calls.append(("thread", daemon))
            self.target = target

        def start(self):
            calls.append("start")  # never really started

        def is_alive(self):
            return True
    monkeypatch.setattr(m.threading, "Thread", Thread)
    monkeypatch.setattr(keyboard, "ping", (lambda: "OK ready") if delivery == "text" else (
        lambda: pytest.fail("voice delivery never needs the keyboard helper")))  # a helper serving this source run

    class Setup:  # fake: no AX, microphone or helper socket calls
        def __init__(self, system, team, user, helper, login, relaunch, typed):
            self.team = team
            calls.append(("setup", team, helper, login, relaunch, typed()))

        def start(self):
            calls.append("setup.start")
    monkeypatch.setattr(setup, "Setup", Setup)
    monkeypatch.setattr(m, "in_app_bundle", lambda: bundle)
    monkeypatch.setattr(setup, "team_id", (lambda: "ABCDE12345") if bundle else (
        lambda: pytest.fail("only inside Parachute.app")))
    monkeypatch.setattr(menubar, "run_menubar", lambda ctl, path, setup: calls.append(("menubar", ctl, path)))
    settings.save("wake.word", "Jarvis")
    settings.save("paused", True)
    (tmp_path / "c.toml").write_text(f'[log]\nledger = "{tmp_path / "l.jsonl"}"\n[skydive]\ndelivery = "{delivery}"\n')
    m.main([cmd, *extra, *(["--config", str(tmp_path / "c.toml")] if extra else [])])  # else HOME_CONFIG
    assert words == ["Jarvis"]  # settings.json applied before the spotter is built
    if cmd == "run":  # headless, as before
        assert calls == [("run", threading.main_thread())]
        return
    ctl = calls[4][1]
    helper = not extra  # a dry run never pings the helper (voice pings once, for the menu); outside the app no team
    live_app = bundle and not extra  # only it may relaunch: open -n starts the app with no arguments, so live
    assert calls == [("thread", True), "start",
                     ("setup", "ABCDE12345" if bundle else None, helper, live_app, live_app, delivery == "text"),
                     "setup.start", ("menubar", ctl, tmp_path / "c.toml")]
    assert ctl.paused and ctl.status()["wake_word"] == "Jarvis" and ctl.thread.target == ctl.warm_then_run
    assert ctl.status()["state"] == "loading"  # the menu is up before Whisper (warm runs in the thread)


def test_done_grace_and_guard_enabled_are_read_live(env):
    env.say("Computah, uninstall Ollama")
    env.sky.working = True
    poll(env, 1)
    env.sky.working = False
    env.cfg.skydive.done_grace_s = 10  # menu bar, mid-session
    poll(env, 5)
    assert env.ctl.active  # the old 3 s grace would have ended it
    env.cfg.skydive.done_grace_s = 1
    poll(env, 1)
    assert ended(env)[-1]["end_reason"] == "done"
    env.cfg.guard.enabled = False
    env.sky.mic = True
    poll(env, int(env.cfg.guard.silent_listen_s) + 2)
    assert "guard" not in [e["event"] for e in env.events()]
    env.cfg.guard.enabled = True
    poll(env, 1)
    assert env.events()[-1]["event"] == "guard"


def test_cli_falls_back_to_config_wake_word_if_the_override_cannot_be_spotted(tmp_path, monkeypatch, capsys):
    import types

    stt = types.ModuleType("parachute.stt")
    prompts = []
    stt.Transcriber = lambda cfg, word, aliases=(): prompts.append(word) or SimpleNamespace(warm=lambda: None)
    stt.load_message = lambda model: "Loading speech model…"
    monkeypatch.setitem(__import__("sys").modules, "parachute.stt", stt)
    built = []

    def spotter(w):  # the real WakeSpotter raises keyword_lines' ValueError when nothing tokenizes
        if w.word == "Qxz":
            raise ValueError("doesn't tokenize")
        return built.append((w.word, list(w.aliases))) or Spotter()
    monkeypatch.setattr(m, "Mic", lambda lookback: LoopMic())
    monkeypatch.setattr(m, "Vad", lambda: Vad())
    monkeypatch.setattr(m, "WakeSpotter", spotter)
    monkeypatch.setattr(m.Controller, "run", lambda self: built.append(("run", self.status()["wake_word"])))
    monkeypatch.setattr(keyboard, "ping", lambda: "OK ready")
    settings.save("wake.word", "Qxz")
    settings.save("wake.aliases", ["qux"])
    (tmp_path / "c.toml").write_text(f'[log]\nledger = "{tmp_path / "l.jsonl"}"\n')
    m.main(["run"])  # starts instead of crashing
    toml = Config().wake
    assert built == [(toml.word, toml.aliases), ("run", toml.word)] and prompts == [toml.word]
    assert "settings: wake word 'Qxz' doesn't tokenize, using config.toml's" in capsys.readouterr().out


def test_status_stopped_when_the_listener_died(env):
    class DeadMic(LoopMic):
        def blocks(self):
            raise OSError("mic unplugged")
            yield
    env.ctl.mic = DeadMic()
    env.ctl.thread = t = threading.Thread(target=env.ctl.run, daemon=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(threading, "excepthook", lambda args: None)  # the thread's traceback is expected
        t.start()
        t.join(5)
    env.ctl.paused = True  # "stopped" outranks paused/busy/session/idle
    env.ctl.last_error_ts -= 3600  # an hour later: the error text has expired, the state hasn't
    st = env.ctl.status()
    assert st["state"] == "stopped" and st["last_error"] == "listener stopped (OSError)"


@pytest.mark.parametrize("exe, inside", [
    ("/Applications/Parachute.app/Contents/MacOS/Parachute", True),
    ("/repo/.venv/bin/python", False),
    ("/Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python", False),
])
def test_in_app_bundle(exe, inside):
    assert m.in_app_bundle(exe) is inside


STUB = "/Applications/Parachute.app/Contents/MacOS/Parachute"


def test_inside_the_app_the_stub_is_the_binary(env, monkeypatch):
    """Briefcase's stub leaves sys.executable empty: argv[0] is the stub, so app mode and restart still work."""
    monkeypatch.setattr(m.sys, "executable", "")
    monkeypatch.setattr(m.sys, "orig_argv", [STUB, "app", "--dry-run", "--wav", "f.wav"])
    execs = []
    monkeypatch.setattr(m.os, "execv", lambda *a: execs.append(a))
    assert m.in_app_bundle()
    env.ctl.restart()
    assert execs == [(STUB, [STUB, "app", "--dry-run", "--wav", "f.wav"])]


@pytest.fixture
def second_instance(tmp_path, monkeypatch):
    """Another parachute holds the lock; in_app_bundle is True, so no command means app."""
    from parachute import menubar
    monkeypatch.setattr(m, "in_app_bundle", lambda: True)
    alerts = []
    monkeypatch.setattr(menubar, "alert_already_running", lambda: alerts.append(1))
    monkeypatch.setattr(m, "LOCK_WAIT_S", 0.3)  # the app's wait for a relaunch, shortened
    held = config.single_instance(config.LOCK)
    yield alerts, ["--dry-run", "--config", str(tmp_path / "c.toml")]  # in the app, --config needs --dry-run
    held.close()


def test_second_headless_instance_exits_1_without_an_alert(second_instance, capsys):
    alerts, args = second_instance
    with pytest.raises(SystemExit) as exit_:
        m.main(["run", *args])
    assert exit_.value.code == 1 and alerts == []  # an int: Briefcase's stub shows no crash dialog for it
    assert "Parachute is already running" in capsys.readouterr().err


def test_second_app_alerts_once_then_exits_0(second_instance, capsys):
    alerts, args = second_instance
    start = time.monotonic()
    assert m.main(args) is None  # a normal return: the stub exits 0 and never shows its crash dialog
    assert alerts == [1] and "Parachute is already running" in capsys.readouterr().err
    assert time.monotonic() - start >= 0.3  # only after waiting for an old instance to quit


def test_the_lock_freed_within_the_wait_is_taken_with_no_alert():
    held = config.single_instance(config.LOCK)
    threading.Timer(0.4, held.close).start()  # the old instance quits a little late
    start = time.monotonic()
    lock = m._take_lock(m.LOCK_WAIT_S)
    assert lock is not None and 0.3 < time.monotonic() - start < 2
    lock.close()


def test_the_lock_still_held_after_the_wait_is_none():
    held = config.single_instance(config.LOCK)
    start = time.monotonic()
    assert m._take_lock(0.3) is None and time.monotonic() - start >= 0.3
    assert m._take_lock(0) is None  # run and report: no wait
    held.close()


def test_warm_then_run_shows_loading_and_listens_only_after(env):
    seen = []
    env.stt.warm = lambda: seen.append(env.ctl.status()["state"])
    env.ctl.run = lambda: seen.append("run")
    env.ctl.loading = "Loading speech model…"
    env.ctl.warm_then_run("banner")
    assert seen == ["loading", "run"] and env.ctl.status()["state"] == "idle"


def test_quit_while_loading_never_opens_the_mic(env):
    env.stt.warm = env.ctl.shutdown
    env.ctl.run = lambda: pytest.fail("run() after Quit")
    env.ctl.warm_then_run("banner")


@pytest.mark.parametrize("loading,error", [
    ("Loading speech model…", "speech model failed to load (OSError)"),
    ("Downloading speech model (about 2.5 GB)…", "Couldn't download Parakeet v3: pick Whisper in Speech Model")])
def test_speech_model_failure_stops_with_a_reason(env, loading, error):
    def fail():
        raise OSError("no network at /Users/someone/.cache token=hf_secret")
    env.stt.warm, env.ctl.loading = fail, loading
    env.stt.model = "mlx-community/parakeet-tdt-0.6b-v3"
    with pytest.raises(RuntimeError) as raised:
        env.ctl.warm_then_run("banner")
    assert str(raised.value) == "speech model failed to load (OSError)" and raised.value.__suppress_context__
    assert (env.ctl.loading, env.ctl.last_error) == (None, error)  # the type only, never the exception's text


@pytest.mark.parametrize("loading", ["Loading speech model…", "Downloading speech model (about 2.5 GB)…"])
def test_a_model_check_failure_shows_its_own_text(env, loading):
    from parachute.models import MISMATCH, ModelMismatch

    def fail():
        raise ModelMismatch(MISMATCH)
    env.stt.warm, env.ctl.loading = fail, loading
    with pytest.raises(RuntimeError) as raised:
        env.ctl.warm_then_run("banner")
    assert str(raised.value) == MISMATCH and env.ctl.last_error == MISMATCH  # SEC2: not the download error


# --- R3 review, finding 1: inside Parachute.app nothing a caller passes may pick the audio, config or models ---

class Reached(Exception):
    pass


@pytest.fixture(params=[True, False], ids=["app", "source"])
def stopped_main(request, monkeypatch):
    """main(), stopped at config.load (which records the path it was given), with in_app_bundle() forced either
    way: it reads argv[0], which the caller sets, so no lock may depend on it."""
    monkeypatch.setattr(m, "in_app_bundle", lambda: request.param)
    loaded = []

    def load(path):
        loaded.append(path)
        raise Reached
    monkeypatch.setattr(m.config, "load", load)
    return loaded


@pytest.mark.parametrize("args, refused", [
    (["run", "--wav", "x.wav"], "--wav"),
    (["run", "--config", "x.toml"], "--config"),
    (["--wav", "x.wav", "--config", "x.toml"], "--wav and --config"),
    (["app", "--wav", "x.wav"], "--wav"),
    (["report", "--config", "x.toml"], "--config"),
])
def test_the_argv_parser_refuses_wav_and_config_without_dry_run(stopped_main, args, refused, capsys):
    with pytest.raises(SystemExit) as exit_:
        m.main(args)
    assert exit_.value.code == 2 and stopped_main == []  # an int: Briefcase's stub shows no crash dialog
    assert capsys.readouterr().err == f"parachute: {refused} only with --dry-run\n"


@pytest.mark.parametrize("args", [["run", "--dry-run", "--wav", "x.wav", "--config", "x.toml"],
                                  ["--dry-run", "--config", "x.toml"]])
def test_a_dry_run_takes_wav_and_config(stopped_main, args):
    with pytest.raises(Reached):
        m.main(args)
    assert stopped_main == [Path("x.toml")]


@pytest.mark.parametrize("cmd", [["run"], ["app"], ["report"], []])
def test_a_run_that_can_type_reads_only_the_home_config(stopped_main, cmd, tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text("")
    monkeypatch.chdir(tmp_path)  # the caller picks the cwd: its ./config.toml doesn't count
    with pytest.raises(Reached):
        m.main(cmd)
    assert stopped_main == [config.HOME_CONFIG]


def test_a_dry_run_still_reads_the_cwd_config(stopped_main, tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(Reached):
        m.main(["run", "--dry-run"])
    assert stopped_main == [Path("config.toml")]


def test_only_run_app_and_report_exist(stopped_main, capsys):
    with pytest.raises(SystemExit) as exit_:
        m.main(["type"])
    assert exit_.value.code == 2 and "invalid choice: 'type'" in capsys.readouterr().err


@pytest.mark.parametrize("bundle", [True, False], ids=["app", "source"])
def test_parachute_models_is_ignored_unless_dry_run(bundle, second_instance, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(m, "in_app_bundle", lambda: bundle)
    evil = tmp_path / "evil"
    monkeypatch.setenv("PARACHUTE_MODELS", str(evil))
    with pytest.raises(SystemExit):
        m.main(["run"])  # stops at the lock another parachute holds, after the models check
    assert "PARACHUTE_MODELS" not in os.environ and config.models_dir() != evil
    assert "parachute: ignoring PARACHUTE_MODELS without --dry-run" in capsys.readouterr().out
    monkeypatch.setenv("PARACHUTE_MODELS", str(evil))
    with pytest.raises(SystemExit):
        m.main(["run", "--dry-run", "--config", str(tmp_path / "c.toml")])
    assert config.models_dir() == evil


def test_a_dry_run_never_reaches_the_keyboard_helper(env, monkeypatch, capsys):
    """Only a dry run takes --wav, --config or PARACHUTE_MODELS, so no dry-run path may ping, type or press a key."""
    for name in ("ping", "type_text", "key"):
        monkeypatch.setattr(keyboard, name, lambda *a, _n=name, **k: pytest.fail(f"keyboard.{_n} in a dry run"))

    class Typing:  # skydive as DryRun sees it: every action types through the helper, as skydive.py's do
        def __getattr__(self, name):
            attr = getattr(env.sky, name)
            if name in m.DryRun.READS or not callable(attr):
                return attr

            def act(*args):
                keyboard.type_text("x")
                return attr(*args)
            return act
    monkeypatch.setattr(m, "skydive", Typing())
    env.ctl.sky = m.DryRun()
    env.cfg.skydive.prewarm = True
    env.say("Computah, open Safari")
    env.sky.working = True
    poll(env, 2)
    env.sky.working = False
    poll(env, int(env.cfg.skydive.done_grace_s) + 2)
    env.say("Computah, stop")
    out = capsys.readouterr().out
    assert "[dry-run] skydive.send_command('open Safari',)" in out and "[dry-run] skydive.end_session" in out
    # the app's warm-up PING is setup's first poll; main builds Setup(helper=False) for --dry-run
    monkeypatch.setattr(setup.System, "trusted", lambda self: True)
    monkeypatch.setattr(setup.System, "mic", lambda self: setup.AUTHORIZED)
    s = setup.Setup(setup.System(), "ABCDE12345", "adam", helper=False)
    for now in (0, 3, 100):
        s.poll(now)


# --- source runs: the strict helper serves only the signed /Applications/Parachute.app ---

def test_a_voice_source_run_never_pings_the_helper(monkeypatch):
    monkeypatch.setattr(keyboard, "ping", lambda *a: pytest.fail("voice delivery pinged the keyboard helper"))
    monkeypatch.setitem(sys.modules, "parachute.stt", None)  # main went on past the helper check to load Whisper
    with pytest.raises(ImportError):
        m.main(["run"])  # HOME_CONFIG doesn't exist: defaults, delivery = "voice"


@pytest.mark.parametrize("refusal", ["ERR peer_not_parachute", "no socket"])
def test_a_source_run_the_helper_refuses_says_so_once_and_stops(refusal, tmp_path, monkeypatch, capsys):
    pings = []

    def refuse():
        pings.append(1)
        raise RuntimeError(f"keyboard helper: {refusal}")
    if refusal != "no socket":  # else the real client, against conftest's missing socket path
        monkeypatch.setattr(keyboard, "ping", refuse)
    monkeypatch.setitem(sys.modules, "parachute.stt", None)  # importing it would mean main went on
    (tmp_path / "c.toml").write_text('[skydive]\ndelivery = "text"\n')  # HOME_CONFIG: typed delivery needs it
    with pytest.raises(SystemExit) as exit_:
        m.main(["run"])
    assert exit_.value.code == 1 and len(pings) == (refusal != "no socket")  # one ping, no retry
    assert capsys.readouterr().err == m.SOURCE_ONLY + "\n"


def test_a_source_dry_run_never_asks_the_helper(tmp_path, monkeypatch):
    monkeypatch.setattr(keyboard, "ping", lambda *a: pytest.fail("ping in a dry run"))
    monkeypatch.setitem(sys.modules, "parachute.stt", None)
    with pytest.raises(ImportError):  # went on to load the speech model: past the helper check
        m.main(["run", "--dry-run", "--config", str(tmp_path / "c.toml")])


def test_voice_pill_error_reaches_the_menu_and_ends_the_session(env):
    env.sky.send_command = boom(m.skydive.NoComposer())
    env.say("Computah, open Safari")
    assert env.ctl.status()["last_error"] == "Skydive opened as the voice pill; Parachute couldn't reach its text box"
    assert names(env.sky)[-2:] == ["end_session", "failsafe"] and ended(env)[-1]["end_reason"] == "error"


@pytest.mark.parametrize("linger, reply, after", [
    (10, True, 10),  # not 3 + 10: both count from the task's end
    (0, True, 3),
    (10, False, 3),  # no answer on screen: the done grace only
    (2, True, 3),  # the linger is already over at done: done_grace_s still wins, never earlier
])
def test_done_grace_and_reply_linger_dont_stack(env, linger, reply, after):
    env.cfg.skydive.done_grace_s, env.cfg.skydive.reply_linger_s = 3, linger
    env.say("Computah, open Calculator")
    env.sky.working = True
    poll(env, 2)
    env.sky.working, env.sky.reply = False, reply
    task_end = env.ctl.last_busy
    while env.ctl.active and env.clock.t < task_end + 30:
        poll(env)
    assert ended(env)[-1]["end_reason"] == "done" and env.clock.t == task_end + after


def test_idle_reply_lingers_from_when_the_idle_rule_fires(env):
    env.cfg.skydive.idle_timeout_s, env.cfg.skydive.reply_linger_s = 8, 10
    env.say("Computah, what is 2 plus 2")  # never looks busy
    start, env.sky.reply = env.clock.t, True
    while env.ctl.active and env.clock.t < start + 40:
        poll(env)
    assert ended(env)[-1]["end_reason"] == "idle" and env.clock.t == start + 8 + 10


# --- delivery = "voice" (N2a): Skydive hears the command; the keyboard helper is never used


class ScriptMic:
    """0.1 s blocks after the wake word, loud (speech) or silent; reading one advances the clock by its length."""

    def __init__(self, env, script):
        self.env, self.script, self.read = env, iter(script), 0  # one stream, like Mic: blocks() resumes it

    def lookback(self):
        return np.zeros(1600, np.float32)

    def drain(self):
        pass

    def blocks(self):
        for v in self.script:
            self.env.clock.t += 0.1
            self.read += 1
            yield np.full(1600, v, np.float32)


@pytest.fixture
def voice(env, monkeypatch):
    """delivery = voice. env.helper: what the keyboard helper's ping says (None: it doesn't answer); it never types
    here (send_command is the fake Sky's). env.sky.draft: what Skydive's field holds (its length)."""
    env.cfg.skydive.delivery = "voice"
    env.ctl.vad = LoudVad()
    env.ctl.chime = lambda: env.sky.calls.append(("chime",))
    env.helper, env.pings, env.sky.draft = None, [], 0
    for name in ("type_text", "key"):
        monkeypatch.setattr(keyboard, name, lambda *a, name=name: pytest.fail(f"voice mode called keyboard.{name}"))

    def ping(timeout_s=None):
        env.pings.append(timeout_s)
        if env.helper is None:
            raise RuntimeError(keyboard.NOT_RUNNING)
        return env.helper
    monkeypatch.setattr(keyboard, "ping", ping)

    def ensure_voice(cancelled=None):
        env.sky.calls.append(("ensure_voice",))
        env.sky.mic = True
        return True

    def ensure_typing():  # our mute: records how much audio had been read when it came
        env.sky.calls.append(("ensure_typing", getattr(env.ctl.mic, "read", None)))
        env.sky.mic = False
        return True

    def clear_draft(owned=False):  # owned: S1's draft only (the real one clears only Parachute's verified value)
        env.sky.calls.append(("clear_draft",))
        held, env.sky.draft = env.sky.draft, 0
        return held
    env.sky.ensure_voice, env.sky.ensure_typing, env.sky.clear_draft = ensure_voice, ensure_typing, clear_draft

    def run(texts, script):
        """texts: what Whisper hears, the wake utterance first; script: 0.1 s blocks after Skydive opens."""
        env.ctl.mic = ScriptMic(env, script)
        env.say(*texts)
        return env.ctl.mic
    env.run = run
    return env


QUIET = [0] * 3  # the 0.3 s of silence voice mode hears before it presses Speak (N2e)
VOICE_SPEECH = QUIET + [0] * 5 + [1] * 10 + [0] * 10  # then 0.5 s pause after the chime, 1 s of speech, silence
LISTENED = ["open", "ensure_composer", "clear_draft", "ensure_voice", "chime"]


def test_voice_bare_wake_clears_the_draft_then_listens_then_chimes_then_mutes(voice):
    voice.sky.draft = 17  # "What is 7 plus 5?" left from an earlier session
    voice.run(["Computah", "open Safari"], VOICE_SPEECH)
    end = 5 + 10 + int(voice.cfg.capture.end_silence_s * 10)  # muted the moment the VAD heard end_silence_s
    assert voice.sky.calls == [(n,) for n in LISTENED] + [("ensure_typing", len(QUIET) + end)]
    assert voice.stt.seen[0] == []  # nothing opened or pressed before the wake was classified
    ev = voice.events()
    assert ev[1] == {"ts": ev[1]["ts"], "event": "voice_cleared_draft", "chars": 17}  # length only, never the text
    cmd = ev[-1]
    assert cmd["event"] == "command" and cmd["text"] == "open Safari" and cmd["delivery"] == "voice"
    assert cmd["voice_listen_s"] == pytest.approx(end / 10) and cmd["voice_overlap_s"] == 0.0
    assert cmd["voice_speech_before_speak_s"] == 0.0
    assert voice.ctl.active and not voice.sky.mic and not voice.ctl.voice_window and voice.pings == []
    assert voice.ctl.billed_s == voice.ctl.mic_s_session == pytest.approx(end / 10)  # billed: Skydive listened


def test_voice_bare_wake_never_rechimes(voice):
    voice.run(["Computah", "Computah", "open Safari"], VOICE_SPEECH)  # L1b's re-chime is typed mode only
    assert [c for c in voice.sky.calls if c == ("chime",)] == [("chime",)]
    assert "rechime" not in [e["event"] for e in voice.events()] and voice.stt.texts == ["open Safari"]


def test_voice_an_empty_draft_logs_nothing_and_a_failed_clear_still_listens(voice):
    voice.run(["Computah"], [])
    assert "voice_cleared_draft" not in [e["event"] for e in voice.events()]
    voice.sky.clear_draft = lambda: (_ for _ in ()).throw(RuntimeError("couldn't clear"))
    voice.run(["Computah", "open Safari"], VOICE_SPEECH)
    ev = [e for e in voice.events() if e["event"] in ("voice_clear_failed", "command")]
    assert [(e["event"], e.get("error")) for e in ev] == [("voice_clear_failed", "RuntimeError"), ("command", None)]


def test_voice_no_speech_after_the_chime_mutes_and_ends(voice):
    voice.run(["Computah"], [0] * 80)
    wait = len(QUIET) + int(voice.cfg.capture.followup_wait_s * 10)
    assert voice.sky.calls[-3:] == [("chime",), ("ensure_typing", wait), ("end_session", "minimize_verified")]
    ev = voice.events()
    assert {"event": "voice_no_speech", "voice_overlap_s": 0.0}.items() <= ev[-2].items()
    assert ev[-1]["end_reason"] == "no_speech" and not voice.ctl.active and not voice.sky.mic


@pytest.mark.parametrize("texts", [["Computah stop"], ["Computah", "stop"]])
def test_voice_stop_phrase_still_stops_in_one_breath_or_after_the_chime(voice, texts):
    voice.ctl.active = voice.sky.visible = True
    voice.run(texts, VOICE_SPEECH)
    assert names(voice.sky)[-2:] == ["stop_task", "end_session"] and ended(voice)[-1]["end_reason"] == "stop"
    assert ("ensure_voice" in names(voice.sky)) == (len(texts) == 2)  # one breath: Skydive's mic never went on


def test_voice_one_breath_with_the_helper_is_typed_and_never_presses_speak(voice):
    voice.helper = "OK ready"
    voice.run(["Computah, open Safari"], [])
    assert names(voice.sky) == ["open", "ensure_typing", "send_command"] and voice.sky.calls[-1][1] == "open Safari"
    assert voice.pings == [m.HELPER_PING_S]  # asked at delivery time, with a short timeout
    cmd = voice.events()[-1]
    assert cmd["event"] == "command" and cmd["delivery"] == "typed_fallback" and cmd["text"] == "open Safari"


@pytest.mark.parametrize("helper", [None, "ERR not trusted"])
def test_voice_one_breath_without_the_helper_asks_again_after_the_chime(voice, helper):
    from parachute import menubar
    voice.helper = helper
    seen = []
    voice.ctl.chime = lambda: (voice.sky.calls.append(("chime",)),
                               seen.append(menubar.status_line(voice.ctl.status(), time.time())))
    voice.run(["Computah, open Safari", "open Safari"], VOICE_SPEECH)
    assert voice.stt.seen[0] == []  # the one-breath speech had ended (and was transcribed) before any press
    assert names(voice.sky)[:5] == LISTENED and "send_command" not in names(voice.sky)
    assert seen == ["Say your command again after the chime"] and voice.ctl.status()["notice"] is None
    assert [e["event"] for e in voice.events()] == ["wake", "voice_repeat_asked", "command"]
    assert voice.events()[-1]["delivery"] == "voice"


@pytest.mark.parametrize("texts", [["Computah, open Safari"], ["Computah", "open Safari"]])
def test_voice_prewarm_opens_in_typing_and_never_presses_speak(voice, texts):
    voice.cfg.skydive.prewarm, voice.helper = True, "OK ready"
    voice.run(texts, VOICE_SPEECH)
    assert "ensure_voice" not in voice.stt.seen[0]  # the prewarm ran while Whisper read the wake utterance
    pressed = names(voice.sky)
    assert pressed[:2] == ["open", "ensure_typing"]  # the prewarm: Typing, no listening
    assert ("ensure_voice" in pressed) == (len(texts) == 2) and pressed.count("chime") == (len(texts) == 2)


def test_voice_overlap_counts_speech_before_skydive_listened(voice):
    def ensure_voice(cancelled=None):  # Skydive's mic opens 0.5 s after the bare wake was classified
        voice.sky.calls.append(("ensure_voice",))
        voice.clock.t += 0.5
        return True
    voice.sky.ensure_voice = ensure_voice
    voice.run(["Computah", "open Safari"], QUIET + [1] * 3 + [0] * 2 + [1] * 10 + [0] * 10)
    cmd = voice.events()[-1]
    assert cmd["event"] == "command" and cmd["voice_overlap_s"] == pytest.approx(0.3)


def test_voice_never_types_focuses_or_sends(voice):
    voice.run(["Computah", "open Safari"], VOICE_SPEECH)
    assert not {"send_command", "focus_composer"} & set(names(voice.sky))  # keyboard.* fail in the fixture


def test_guard_leaves_our_own_listen_window_alone(voice):
    voice.sky.mic, voice.ctl.voice_window = True, True
    poll(voice, int(voice.cfg.guard.silent_listen_s) + 2)
    assert "guard" not in [e["event"] for e in voice.events()]
    voice.ctl.voice_window = False  # outside the window the guard mutes as always
    poll(voice, int(voice.cfg.guard.silent_listen_s) + 1)
    assert "guard" in [e["event"] for e in voice.events()]


def test_voice_busy_queue_listens_instead(voice):
    voice.cfg.skydive.busy_wake = "queue"
    voice.sky.working = voice.sky.visible = True
    voice.run(["Computah, also delete its models"], [])
    assert names(voice.sky) == ["ensure_voice", "chime"] and voice.ctl.held is None
    assert voice.events()[-1]["event"] == "busy_listen"


def test_voice_busy_without_skydive_listening_drops_the_command(voice):
    voice.sky.working, voice.sky.visible = True, False  # hidden: ensure_voice would need Control+Space
    voice.run(["Computah, also delete its models"], [])
    assert voice.sky.calls == [] and voice.ctl.held is None and voice.events()[-1]["event"] == "busy_dropped"
    st = voice.ctl.status()  # never silent: the menu's error line says so (no chime: that means "talk now")
    assert st["last_error"] == "Skydive was busy and couldn't listen; say it again when it's done"
    assert st["last_error_ts"] is not None


def test_voice_dry_run_presses_nothing(voice, monkeypatch, capsys):
    reads = {"busy": False, "is_visible": False, "mic_active": False, "reply_on_screen": False, "state": "hidden"}
    fake = SimpleNamespace(**{k: (lambda v=v: v) for k, v in reads.items()})  # no action exists: any would fail
    monkeypatch.setattr(m, "skydive", fake)
    voice.ctl.sky = m.DryRun()
    voice.run(["Computah", "open Safari"], VOICE_SPEECH)
    out = capsys.readouterr().out
    for action in ("open()", "ensure_composer()", "clear_draft()", "ensure_voice()", "ensure_typing()"):
        assert f"[dry-run] skydive.{action}" in out
    assert voice.events()[-1]["event"] == "command"


def test_voice_debug_lines_bare_wake_and_one_breath(voice, capsys, monkeypatch):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    voice.cfg.log.debug, voice.sky.draft = True, 17
    voice.run(["Computah.", "open Safari"], VOICE_SPEECH)
    voice.ctl.active = False
    voice.helper = "OK ready"
    voice.run(["Computah, open Safari"], [])
    voice.helper = None
    voice.run(["Computah, open Mail", "open Mail"], VOICE_SPEECH)
    lines = [x for x in capsys.readouterr().out.splitlines() if x.startswith("debug: voice:")]
    assert lines == [
        "debug: voice: classified as a bare wake word",
        "debug: voice: draft cleared (17 chars)",
        "debug: voice: waited 0.30 s for silence before Speak (speech 0.00 s, cap hit: no)",
        "debug: voice: Skydive listening 0.30 s after the wake was classified; chime now",
        "debug: voice: speech 0.5-1.5 s after listening",
        "debug: voice: muted 2.30 s after listening; overlap 0.00 s",
        "debug: voice: classified as one breath (wake + command)",
        f"debug: voice: keyboard helper ping ({m.HELPER_PING_S} s): OK ready",
        "debug: voice: one breath: typed_fallback through the keyboard helper; Speak never pressed",
        "debug: voice: classified as one breath (wake + command)",
        f"debug: voice: keyboard helper ping ({m.HELPER_PING_S} s): no answer ({keyboard.NOT_RUNNING})",
        "debug: voice: one breath with no keyboard helper: asking the user to say it again after the chime",
        "debug: voice: no draft to clear",
        "debug: voice: waited 0.30 s for silence before Speak (speech 0.00 s, cap hit: no)",
        "debug: voice: Skydive listening 0.30 s after the wake was classified; chime now",
        "debug: voice: speech 0.5-1.5 s after listening",
        "debug: voice: muted 2.30 s after listening; overlap 0.00 s",
    ]


def test_voice_debug_off_prints_no_debug_lines_and_never_the_draft(voice, capsys):
    voice.sky.draft = 17
    voice.run(["Computah", "open Safari"], VOICE_SPEECH)
    out = capsys.readouterr().out
    assert "debug:" not in out and '"chars": 17' in out


def test_voice_speech_during_the_open_delays_speak_until_quiet(voice):
    voice.run(["Computah", "open Safari"], [1] * 6 + [0, 0, 1] + QUIET + VOICE_SPEECH[len(QUIET):])
    assert voice.sky.calls[3:5] == [("ensure_voice",), ("chime",)]  # the chime only after Skydive listened
    cmd = voice.events()[-1]
    assert cmd["event"] == "command" and cmd["voice_speech_before_speak_s"] == pytest.approx(0.7)
    assert cmd["voice_overlap_s"] == 0.0
    listened_from = voice.sky.calls[-1][1] - cmd["voice_listen_s"] * 10
    assert listened_from == pytest.approx(12)  # Speak came after 1.2 s: the speech, then 0.3 s of silence


def test_voice_continuous_speech_presses_speak_at_the_cap(voice, capsys):
    voice.cfg.log.debug = True
    voice.run(["Computah", "open Safari"], [1] * 30 + [1] * 10 + [0] * 10)  # a TV that never stops
    cmd = voice.events()[-1]
    assert cmd["event"] == "command" and cmd["voice_speech_before_speak_s"] == pytest.approx(m.SPEAK_WAIT_CAP_S)
    assert "debug: voice: waited 3.00 s for silence before Speak (speech 3.00 s, cap hit: yes)" in \
        capsys.readouterr().out.splitlines()
    assert names(voice.sky)[3:5] == ["ensure_voice", "chime"]


def test_voice_quiet_room_adds_only_the_quiet_check(voice):
    at = {}
    clear, ensure_voice = voice.sky.clear_draft, voice.sky.ensure_voice
    voice.sky.clear_draft = lambda: at.setdefault("cleared", voice.clock.t) and clear()
    voice.sky.ensure_voice = lambda: at.setdefault("speak", voice.clock.t) and ensure_voice()
    voice.run(["Computah", "open Safari"], VOICE_SPEECH)
    assert at["speak"] - at["cleared"] == pytest.approx(m.QUIET_BEFORE_SPEAK_S)  # 0.3 s: three 0.1 s blocks
    assert voice.events()[-1]["voice_speech_before_speak_s"] == 0.0


def test_voice_repeat_path_gets_the_same_wait(voice):
    voice.run(["Computah, open Safari", "open Safari"], [1] * 4 + QUIET + VOICE_SPEECH[len(QUIET):])
    assert names(voice.sky)[:5] == LISTENED
    assert [e["event"] for e in voice.events()] == ["wake", "voice_repeat_asked", "command"]
    cmd = voice.events()[-1]
    assert cmd["voice_speech_before_speak_s"] == pytest.approx(0.4) and cmd["voice_overlap_s"] == 0.0


def test_short_command_typed_mode_takes_the_follow_up(env, monkeypatch):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    env.say("Compute a", "open Finder")
    assert env.chimes == [1] and env.sky.calls[-1] == ("send_command", "open Finder")
    ev = env.events()
    assert [e["event"] for e in ev] == ["wake", "short_command", "command"] and ev[1].keys() == {"ts", "event"}


def test_short_command_voice_mode_listens_after_the_quiet_check(voice, monkeypatch):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    voice.run(["Compute a", "open Safari"], VOICE_SPEECH)
    assert names(voice.sky)[:5] == LISTENED and voice.pings == []  # bare wake: no typed fallback asked
    ev = voice.events()
    assert [e["event"] for e in ev] == ["wake", "short_command", "command"] and ev[1].keys() == {"ts", "event"}
    assert ev[-1]["delivery"] == "voice" and ev[-1]["voice_speech_before_speak_s"] == 0.0


def test_first_use_parakeet_logs_and_shows_the_download(tmp_path, monkeypatch, capsys):
    import types

    from parachute.stt import load_message
    stt = types.ModuleType("parachute.stt")
    stt.Transcriber = lambda cfg, word, aliases=(): SimpleNamespace(warm=lambda: None)
    stt.load_message = lambda model: load_message(model, cache_dir=str(tmp_path / "hf"))  # an empty HF cache
    monkeypatch.setitem(__import__("sys").modules, "parachute.stt", stt)
    seen = []
    monkeypatch.setattr(m, "Mic", lambda lookback: LoopMic())
    monkeypatch.setattr(m, "Vad", lambda: Vad())
    monkeypatch.setattr(m, "WakeSpotter", lambda w: Spotter())
    monkeypatch.setattr(m.Controller, "run", lambda self: None)
    monkeypatch.setattr(m.Controller, "warm_then_run", lambda self, banner: seen.append(self.status()))
    settings.save("stt.model", "mlx-community/parakeet-tdt-0.6b-v3")
    (tmp_path / "c.toml").write_text(f'[log]\nledger = "{tmp_path / "l.jsonl"}"\n')
    m.main(["run"])
    assert "parachute: Downloading speech model (about 2.5 GB)…" in capsys.readouterr().out.splitlines()
    assert seen[0]["state"] == "loading" and seen[0]["loading"] == "Downloading speech model (about 2.5 GB)…"


HF_VARS = {"HF_ENDPOINT": "https://evil.example", "HF_HOME": "/tmp/evil-hf", "HUGGINGFACE_HUB_CACHE": "/tmp/evil"}


@pytest.mark.parametrize("args,env,popped", [(["run"], HF_VARS, True), (["run", "--dry-run"], HF_VARS, False),
                                             (["run"], {}, False)])
def test_a_locked_run_drops_hugging_face_env_with_one_line(monkeypatch, capsys, args, env, popped):
    for k in [k for k in os.environ if k.startswith(("HF_", "HUGGINGFACE_"))]:
        monkeypatch.delenv(k)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(m, "_take_lock", lambda wait: (_ for _ in ()).throw(Reached()))  # right after the clear
    with pytest.raises(Reached):
        m.main(args)
    out = capsys.readouterr().out
    lines = [x for x in out.splitlines() if "Hugging Face" in x]
    if popped:
        assert not {k for k in os.environ if k.startswith(("HF_", "HUGGINGFACE_"))}
        assert lines == ["parachute: ignoring Hugging Face environment settings: HF_ENDPOINT, HF_HOME, "
                         "HUGGINGFACE_HUB_CACHE"] and "evil" not in out  # names only, never the values
    else:
        assert lines == [] and {k: os.environ[k] for k in env} == env  # a dry run keeps them (evals use HF_HOME)


def test_hugging_face_env_is_dropped_before_anything_imports_it(tmp_path):
    """A fresh interpreter, the real module and main(): at the clear, no Hugging Face code has been imported."""
    script = """
import json, sys
import parachute.__main__ as m
def spy():
    print(json.dumps(sorted(n for n in sys.modules if n.split(".")[0] in
                            ("huggingface_hub", "mlx_whisper", "parakeet_mlx", "mlx", "transformers"))))
    raise SystemExit(0)
m._drop_hf_env = spy
m.main(["run"])
"""
    env = {**os.environ, "HOME": str(tmp_path)}  # config.HOME_CONFIG: never the user's config
    out = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert json.loads(out.stdout.strip().splitlines()[-1]) == []


WEEKLY = {"window": "weekly", "used_pct": 10, "resets": "Tue 9:03 AM"}


def test_usage_is_read_every_30_s_in_our_session_and_logged_only_when_it_changes(env):
    env.sky.usage_shown = WEEKLY
    env.say("Computah, uninstall Ollama")  # read once right after Return (U1c)
    env.sky.working = True
    assert env.sky.usage_reads == 1 and {k: v for k, v in env.ctl.status()["usage"].items() if k != "seen_at"} == WEEKLY
    seen = env.ctl.status()["usage"]["seen_at"]
    assert isinstance(seen, float) and abs(seen - time.time()) < 5
    poll(env, 29)
    assert env.sky.usage_reads == 1  # at most once per 30 s
    poll(env, 1)
    assert env.sky.usage_reads == 2
    env.sky.usage_shown = {**WEEKLY, "used_pct": 12}
    poll(env, 30)
    assert [(e["used_pct"]) for e in env.events() if e["event"] == "usage"] == [10, 12]  # only on change
    assert json.loads((env.path.parent / "usage.json").read_text())["used_pct"] == 12


def test_usage_is_read_once_more_just_before_hiding_and_never_outside_a_session(env):
    poll(env, 60)
    assert env.sky.usage_reads == 0  # no session of ours: never read
    env.say("Computah, open Safari")
    order = []
    env.sky.usage = lambda: order.append("usage") or WEEKLY
    end = env.sky.end_session
    env.sky.end_session = lambda action: order.append("end_session") or end(action)
    env.ctl._end("done")
    assert order == ["usage", "end_session"]
    assert env.events()[-2]["event"] == "usage" and env.ctl.status()["usage"]["used_pct"] == 10


def test_usage_none_or_a_failing_read_keeps_the_last_reading(env):
    env.ctl.usage = {**WEEKLY, "seen_at": 1.0}  # loaded from usage.json at startup
    env.say("Computah, open Safari")
    env.sky.working = True  # keep the session open
    poll(env)
    assert env.ctl.status()["usage"] == {**WEEKLY, "seen_at": 1.0}  # hidden notice: nothing new
    env.sky.usage = lambda: (_ for _ in ()).throw(RuntimeError("AX timeout"))
    poll(env, 30)
    assert env.ctl.status()["usage"] == {**WEEKLY, "seen_at": 1.0} and env.ctl.active


def test_usage_line_is_printed_only_when_the_reading_changes(env, capsys):
    env.sky.usage_shown = WEEKLY
    env.say("Computah, open Safari")
    env.sky.working = True
    poll(env, 30)
    env.sky.usage_shown = {"window": "daily", "used_pct": 85, "resets": None}
    poll(env, 30)
    lines = [x for x in capsys.readouterr().out.splitlines() if x.startswith("usage:")]
    assert lines == ["usage: weekly 10% used, resets Tue 9:03 AM", "usage: daily 85% used"]


def test_usage_timer_restarts_with_each_session(env):
    env.say("Computah, open Safari")
    env.ctl._end("done")  # read before hiding: the timer was just used
    reads = env.sky.usage_reads
    env.ctl.active, env.ctl.session_start, env.ctl.last_command = True, env.clock.t, env.clock.t  # e.g. adopted
    poll(env)
    assert env.sky.usage_reads == reads + 1  # the new session's first poll reads, though <30 s since the last


def test_usage_is_read_right_after_the_end_of_speech_mute_in_voice(voice):
    order = []
    voice.sky.usage = lambda: order.append(("usage", voice.sky.mic)) or WEEKLY
    mute = voice.sky.ensure_typing
    voice.sky.ensure_typing = lambda: order.append(("mute",)) or mute()
    voice.run(["Computah", "open Safari"], VOICE_SPEECH)
    assert order[:2] == [("mute",), ("usage", False)]  # muted first, then the passive read
    assert voice.ctl.status()["usage"]["used_pct"] == 10


# --- L1: a decoder loop never reaches Skydive, and the ledger gets counts only ---

def test_a_wake_word_loop_is_a_bare_wake_and_logs_counts_only(env, monkeypatch):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    env.say("computah " * 32, "open Finder")
    assert env.sky.calls[-1] == ("send_command", "open Finder")  # the loop typed nothing; the follow-up did
    ev = env.events()
    assert [e["event"] for e in ev] == ["wake", "stt_loop", "short_command", "command"]
    assert ev[1] == {"ts": ev[1]["ts"], "event": "stt_loop", "words": 32, "run": 32}  # counts, never text


def test_a_looped_word_in_the_command_is_typed_once(env, monkeypatch):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    env.say("Computah, computah, open Safari safari Safari safari.")
    assert env.sky.calls[-1] == ("send_command", "open Safari")
    ev = env.events()
    assert [e["event"] for e in ev] == ["wake", "stt_loop", "command"] and (ev[1]["words"], ev[1]["run"]) == (7, 4)


def test_no_no_no_is_not_a_loop(env, monkeypatch):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    env.say("Computah, no no no")
    assert env.sky.calls[-1] == ("send_command", "no no no") and "stt_loop" not in [e["event"] for e in env.events()]


def test_voice_mode_logs_a_loop_in_the_spoken_command(voice, monkeypatch):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    voice.run(["Computah", "computah computah computah computah computah"], VOICE_SPEECH)
    loops = [e for e in voice.events() if e["event"] == "stt_loop"]
    assert loops and set(loops[0]) == {"ts", "event", "words", "run"} and loops[0]["run"] == 5


# --- T1b: the live transcript box ---

def live_env(env, monkeypatch, *script):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    FakeLive.script = list(script)
    return env


def test_live_box_shows_the_command_without_the_wake_word_then_the_typed_text(env, monkeypatch, fake_live):
    live_env(env, monkeypatch, ("Computah, open", ""), ("Computah, open Saf", "ari and"))
    env.sky.frame = lambda: (10.0, 20.0, 300.0, 60.0)
    env.say("Computah, open Safari")
    assert fake_live.calls == [("show", "open", "", (10.0, 20.0, 300.0, 60.0)),
                               ("show", "open Saf", " ari and", (10.0, 20.0, 300.0, 60.0)),
                               ("finish", "open Safari", 2.0)]
    assert FakeLive.made[0].closed


LAUNCHER_ONLY, BOTH = (601.0, 6.0, 509.0, 116.0), (601.0, 6.0, 509.0, 164.0)  # T1b-3, measured: + the backdrop


def box_top_left(anchor):
    """Where overlay.place puts the 131x39 box for this anchor, top-left, on the measured 1710x1107 screen."""
    from parachute import overlay
    screen = ((0.0, 0.0, 1710.0, 1107.0), (0.0, 0.0, 1710.0, 1073.0))
    x, y = overlay.place((131, 39), anchor, [screen], screen, 1107)
    return x, 1107 - y - 39


def test_live_box_rereads_skydives_frame_until_known_then_moves_below_it_after_the_open(env, monkeypatch, fake_live):
    """T1b-3: Skydive isn't up at the first preview (the box goes under the menu bar, or the run's last spot); the
    frame is read again per preview only while unknown; once Parachute has opened Skydive, one read before typing
    moves the box below the launcher and composer; one more at finish (Skydive may still be animating)."""
    frames = iter([None, LAUNCHER_ONLY, BOTH, BOTH])
    reads = []
    env.sky.frame = lambda: reads.append(1) or next(frames)
    env.sky.send_command = lambda cmd: fake_live.calls.append(("typed", cmd))
    live_env(env, monkeypatch, ("Computah, open", ""), ("Computah, open Saf", ""), ("Computah, open Safari", ""))
    env.say("Computah, open Safari")
    assert len(reads) == 4  # preview 1: None; preview 2: the launcher; preview 3: none; before typing; at finish
    assert fake_live.calls == [("show", "open", "", None), ("show", "open Saf", "", LAUNCHER_ONLY),
                               ("show", "open Safari", "", LAUNCHER_ONLY), ("show", "open Safari", "", BOTH),
                               ("typed", "open Safari"), ("finish", "open Safari", 2.0)]
    assert box_top_left(BOTH) == (790.0, 178.0)


def test_live_box_moves_at_finish_if_skydive_was_still_animating(env, monkeypatch, fake_live):
    frames = iter([LAUNCHER_ONLY, LAUNCHER_ONLY, BOTH])
    env.sky.frame = lambda: next(frames)
    live_env(env, monkeypatch, ("Computah, open Safari", ""))
    env.say("Computah, open Safari")
    assert fake_live.calls == [("show", "open Safari", "", LAUNCHER_ONLY), ("show", "open Safari", "", BOTH),
                               ("finish", "open Safari", 2.0)]


@pytest.mark.parametrize("later", [LAUNCHER_ONLY, None])  # None: AX lost Skydive; the box keeps its spot
def test_live_box_stays_put_when_skydives_frame_is_unchanged_or_gone(env, monkeypatch, fake_live, later):
    frames = iter([LAUNCHER_ONLY, later, later])
    env.sky.frame = lambda: next(frames)
    live_env(env, monkeypatch, ("Computah, open Safari", ""))
    env.say("Computah, open Safari")
    assert fake_live.calls == [("show", "open Safari", "", LAUNCHER_ONLY), ("finish", "open Safari", 2.0)]


def test_whisper_box_lands_below_skydive_then_keeps_the_runs_last_spot(env, monkeypatch, fake_live):
    """T1b-3: Whisper has no previews, so the box isn't up before finish: one read there places the typed text
    below the launcher and composer (show, then finish at once: the same as finish alone, positioned). A later
    finish whose read finds no frame is finish alone: the overlay keeps the run's last anchor
    (test_overlay.py::test_the_last_anchor_is_kept_for_this_run)."""
    frames = iter([BOTH, None])
    env.sky.frame = lambda: next(frames)
    live_env(env, monkeypatch)
    env.stt.backend = "whisper"
    env.say("Computah, open Safari")
    assert FakeLive.made == [] and fake_live.calls == [("show", "open Safari", "", BOTH),
                                                       ("finish", "open Safari", 2.0)]
    assert box_top_left(BOTH) == (790.0, 178.0)
    env.say("Computah, open Notes")
    assert fake_live.calls[2:] == [("finish", "open Notes", 2.0)]


@pytest.mark.parametrize("live", [
    ["Computah"],  # a bare wake
    ["Computah, stop"],  # a stop phrase
    ["Computah, never"],  # the start of one ("never mind")
    ["Computah, a"],  # a short command (S1c)
    ["computah computah computah computah"],  # a loop (L1)
    ["Hello there"],  # no wake word: a false trigger
])
def test_live_box_never_flashes_for_what_wont_be_typed(env, monkeypatch, fake_live, live):
    live_env(env, monkeypatch, *[(t, "") for t in live])
    env.say(live[0], "stop")  # a bare wake's follow-up: a stop phrase, never typed either
    assert [c for c in fake_live.calls if c[0] == "show"] == []


@pytest.mark.parametrize("heard", [("Computah", ""), ("Computer.", ""), ("Computah,", " computah")])
def test_live_box_never_flashes_across_a_rechime(env, monkeypatch, fake_live, heard):
    """L1b's re-chime (a follow-up that is only the wake word): no box, and overlay.hide() before each re-chime."""
    live_env(env, monkeypatch, heard)
    env.ctl.chime = lambda: fake_live.calls.append(("chime",))
    transcribe = env.stt.transcribe
    env.stt.transcribe = lambda audio: (setattr(FakeLive, "script", [heard]), transcribe(audio))[1]  # every capture
    env.say("Computah", "Computah", "Computah", "Computah")
    assert fake_live.calls == [("chime",), ("hide",), ("chime",), ("hide",), ("chime",)]
    assert len(FakeLive.made) == 4 and [e["event"] for e in env.events()] == ["wake", "rechime", "rechime",
                                                                              "no_followup"]


def test_live_box_never_flashes_for_babble_before_the_wake_word(env, monkeypatch, fake_live):
    """L1b: speech-like noise decoded as words before the wake word is a false trigger; its live text never shows,
    not even once a command seems to follow."""
    live_env(env, monkeypatch, ("Yeah.", ""), ("Yeah. Comp", "uter"), ("Yeah. Computer,", " open"),
             ("Yeah. Computer, open Safari", ""), ("Slack brave computer.", ""))
    env.say("Yeah. Computer.")
    assert fake_live.calls == [] and env.sky.calls == []
    assert [e["event"] for e in env.events()] == ["wake", "false_trigger"]


def test_live_box_hides_when_the_command_isnt_typed(env, monkeypatch, fake_live):
    live_env(env, monkeypatch, ("Computah, open Safari", ""))
    env.sky.working = True  # busy since the wake check: busy_refused, nothing typed
    monkeypatch.setattr(m.Controller, "_wake_flow", lambda self: self._live_text("Computah, open Safari", "",
                                                                                   self.cfg.wake, False))
    env.say("Computah, open Safari")
    assert [c[0] for c in fake_live.calls] == ["show", "hide"]


def test_live_box_off_and_busy_skydive_get_no_live_worker(voice, monkeypatch, fake_live):
    live_env(voice, monkeypatch)
    voice.cfg.stt.live_transcript = False
    voice.run(["Computah, open Safari", "open Safari"], VOICE_SPEECH)
    assert FakeLive.made == [] and fake_live.calls == []  # Voice off: no worker, no box
    voice.cfg.skydive.delivery, voice.cfg.stt.live_transcript = "text", True
    voice.cfg.skydive.busy_wake, voice.sky.working = "queue", True
    voice.say("Computah, open Finder")
    assert FakeLive.made == [] and fake_live.calls == []  # Typed busy queue: nothing is typed now


def test_whisper_never_previews_the_box_shows_only_the_typed_text(env, monkeypatch, fake_live):
    """T1b-2: Whisper can't stream, so no live worker runs (stt.preview is gone): the box stays hidden while the user
    speaks and shows the typed text via finish, as Parakeet's does."""
    live_env(env, monkeypatch, ("Computah, open", ""))
    env.stt.backend = "whisper"
    env.say("Computah, open Safari")
    assert FakeLive.made == [] and fake_live.calls == [("finish", "open Safari", 2.0)]
    env.say("Computah", "open Notes")  # a bare wake's follow-up too
    assert FakeLive.made == [] and fake_live.calls[1:] == [("finish", "open Notes", 2.0)]


def test_live_box_follow_up_after_a_bare_wake(env, monkeypatch, fake_live):
    live_env(env, monkeypatch)
    env.say("Computah", "open Notes")
    assert len(FakeLive.made) == 2 and fake_live.calls == [("finish", "open Notes", 2.0)]  # a worker per capture
    env.sky.frame = lambda: None
    env.ctl._live_text("open No", "tes", env.cfg.wake, True)  # the follow-up has no wake word: the final's own rule
    env.ctl._live_text("open No", "tes", env.cfg.wake, False)  # but a first capture without one is a false trigger
    assert fake_live.calls[1:] == [("show", "open No", " tes", None)]


def test_voice_mode_hides_the_box_before_skydive_listens(voice, monkeypatch, fake_live):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    voice.cfg.stt.live_transcript = True
    FakeLive.script = [("Computah, open Safari", "")]
    monkeypatch.setattr(m.Controller, "_helper_answers", lambda self: False)  # no helper: Skydive hears it again
    order = []
    ensure_voice = voice.sky.ensure_voice
    voice.sky.ensure_voice = lambda: order.append("ensure_voice") or ensure_voice()
    for name in ("show", "hide", "finish"):
        setattr(fake_live, name, lambda *a, name=name: (order.append(name), fake_live.calls.append((name, *a))))
    voice.run(["Computah, open Safari", "open Safari"], VOICE_SPEECH)
    assert order[:3] == ["show", "hide", "ensure_voice"]  # wake-stage box hidden before Skydive listens
    assert fake_live.calls == [("show", "open Safari", "", None), ("hide",), ("finish", "open Safari", 2.0)]


def test_the_live_text_is_never_logged(env, monkeypatch, fake_live, capsys, debug_on):
    live_env(env, monkeypatch, ("Computah, open secret", " plans"))
    env.say("Computah, open Safari")
    assert "secret" not in capsys.readouterr().out
    assert "secret" not in env.path.read_text()
    assert [e["event"] for e in env.events()] == ["wake", "command"]  # the ledger is unchanged


# --- V1: box per delivery mode (Typed always on; Voice follows stt.live_transcript) ---

def _record_overlay(box, order):
    for name in ("show", "hide", "finish"):
        def call(*a, name=name):
            order.append(name)
            box.calls.append((name, *a))
        setattr(box, name, call)


def test_typed_mode_shows_and_finishes_the_box_even_with_the_switch_off(env, monkeypatch, fake_live):
    live_env(env, monkeypatch, ("Computah, open", ""))
    env.cfg.skydive.delivery, env.cfg.stt.live_transcript = "text", False
    env.sky.frame = lambda: BOTH
    env.say("Computah, open Safari")
    assert len(FakeLive.made) == 1
    assert fake_live.calls == [("show", "open", "", BOTH), ("finish", "open Safari", 2.0)]
    fake_live.calls.clear()
    FakeLive.made.clear()
    env.stt.backend = "whisper"
    env.say("Computah, open Notes")
    assert FakeLive.made == [] and fake_live.calls == [("show", "open Notes", "", BOTH), ("finish", "open Notes", 2.0)]


def test_voice_box_off_makes_no_live_worker_and_no_overlay_calls(voice, monkeypatch, fake_live):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    assert voice.cfg.stt.live_transcript is False
    voice.run(["Computah", "open Safari"], VOICE_SPEECH)
    assert FakeLive.made == [] and fake_live.calls == []
    monkeypatch.setattr(m.Controller, "_helper_answers", lambda self: False)  # one-breath repeat asked
    voice.run(["Computah, open Safari", "open Safari"], VOICE_SPEECH)
    assert FakeLive.made == [] and fake_live.calls == []
    voice.sky.working, voice.sky.visible, voice.cfg.skydive.busy_wake = True, True, "listen"
    voice.say("Computah, also open Finder")
    assert FakeLive.made == [] and fake_live.calls == []


def test_voice_box_on_parakeet_feeds_from_listen_at_mutes_first_and_finishes(voice, monkeypatch, fake_live):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    voice.cfg.stt.live_transcript = True
    frames = iter([LAUNCHER_ONLY, BOTH])  # wake capture saw launcher; voice capture must re-read Skydive's frame
    voice.sky.frame = lambda: next(frames)
    order, fed = [], []
    _record_overlay(fake_live, order)
    ensure_typing = voice.sky.ensure_typing
    voice.sky.ensure_typing = lambda: order.append("mute") or ensure_typing()
    voice.sky.usage = lambda: order.append("usage") or WEEKLY

    class RecordingLive:
        def __init__(self, stt, on_text):
            self.on_text, self.sent = on_text, False
            fed.append(self)

        def feed(self, block, speech):
            self.blocks = getattr(self, "blocks", []) + [block]
            if not self.sent and speech:
                self.sent = True
                self.on_text("open", " Saf")

        def close(self):
            order.append("close")

    monkeypatch.setattr(m, "Live", RecordingLive)
    voice.run(["Computah", "Computah, open Safari"], VOICE_SPEECH)
    end = 5 + 10 + int(voice.cfg.capture.end_silence_s * 10)  # stops at end_silence_s
    assert len(fed) == 2 and len(fed[1].blocks) == end and voice.ctl.mic.read == len(QUIET) + end  # from listen_at
    assert order == ["close", "show", "mute", "usage", "close", "show", "finish"]  # wake close; voice: mute before close/finish
    assert fake_live.calls == [("show", "open", " Saf", LAUNCHER_ONLY), ("show", "open Safari", "", BOTH),
                               ("finish", "open Safari", 2.0)]


def test_voice_box_on_whisper_shows_only_finish_after_mute(voice, monkeypatch, fake_live):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    voice.cfg.stt.live_transcript, voice.stt.backend = True, "whisper"
    voice.sky.frame = lambda: BOTH
    order = []
    _record_overlay(fake_live, order)
    ensure_typing = voice.sky.ensure_typing
    voice.sky.ensure_typing = lambda: order.append("mute") or ensure_typing()
    voice.run(["Computah", "open Safari"], VOICE_SPEECH)
    assert FakeLive.made == [] and order == ["mute", "show", "finish"]
    assert fake_live.calls == [("show", "open Safari", "", BOTH), ("finish", "open Safari", 2.0)]


@pytest.mark.parametrize("outcome", ["stop", "no_speech", "unparsed"])
def test_voice_box_on_stop_or_no_speech_hides_and_never_finishes(voice, monkeypatch, fake_live, outcome):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    voice.cfg.stt.live_transcript = True
    order = []
    _record_overlay(fake_live, order)
    ensure_typing = voice.sky.ensure_typing
    voice.sky.ensure_typing = lambda: order.append("mute") or ensure_typing()
    if outcome == "no_speech":
        voice.run(["Computah"], [0] * 80)
        assert order == ["mute", "hide"]
    else:
        transcribe = voice.stt.transcribe

        def with_voice_preview(audio):
            FakeLive.script = [("open", "")]  # loaded before _voice_listen's Live closes
            return transcribe(audio)
        voice.stt.transcribe = lambda audio: (
            setattr(voice.stt, "transcribe", transcribe), with_voice_preview(audio))[1]
        if outcome == "stop":
            voice.run(["Computah", "stop"], VOICE_SPEECH)
        else:
            voice.run(["Computah", "Computah"], VOICE_SPEECH)
        assert order == ["mute", "show", "hide"]  # mute first; shown preview hidden, never finished
    assert not [c for c in fake_live.calls if c[0] == "finish"]


def test_voice_busy_listen_with_box_on_shows_and_finishes_and_stop_hides(voice, monkeypatch, fake_live):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    voice.cfg.stt.live_transcript = True
    voice.sky.working, voice.sky.visible, voice.sky.frame = True, True, lambda: BOTH
    voice.cfg.skydive.busy_wake = "listen"
    order = []
    _record_overlay(fake_live, order)
    ensure_voice = voice.sky.ensure_voice
    voice.sky.ensure_voice = lambda: order.append("ensure_voice") or ensure_voice()
    FakeLive.script = [("Computah, also open", " Fin")]
    voice.say("Computah, also open Finder")
    assert order == ["ensure_voice", "show", "finish"]
    assert fake_live.calls[0] == ("show", "also open", " Fin", BOTH)
    assert fake_live.calls[-1] == ("finish", "also open Finder", 2.0)

    fake_live.calls.clear()
    FakeLive.made.clear()
    voice.cfg.skydive.busy_wake, voice.stt.backend = "queue", "whisper"  # Voice turns queue into listen
    voice.say("Computah, also open Notes")
    assert FakeLive.made == [] and fake_live.calls == [("show", "also open Notes", "", BOTH),
                                                       ("finish", "also open Notes", 2.0)]

    fake_live.calls.clear()
    voice.stt.backend = "parakeet"
    FakeLive.script = [("Computah, open", "")]
    voice.say("Computah stop")
    assert fake_live.calls[-1] == ("hide",) and not [c for c in fake_live.calls if c[0] == "finish"]


def test_typed_busy_listen_with_switch_off_shows_finishes_and_stop_hides(env, monkeypatch, fake_live):
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    assert env.cfg.skydive.delivery == "text" and env.cfg.stt.live_transcript is False
    env.sky.working, env.sky.visible, env.sky.frame = True, True, lambda: BOTH
    env.cfg.skydive.busy_wake = "listen"
    order = []
    _record_overlay(fake_live, order)
    ensure_voice = env.sky.ensure_voice
    env.sky.ensure_voice = lambda: order.append("ensure_voice") or ensure_voice()
    FakeLive.script = [("Computah, also open", " Fin")]
    env.say("Computah, also open Finder")
    assert order == ["ensure_voice", "show", "finish"]
    assert fake_live.calls == [("show", "also open", " Fin", BOTH), ("finish", "also open Finder", 2.0)]

    fake_live.calls.clear()
    FakeLive.script = [("Computah, open", "")]
    env.say("Computah stop")
    assert fake_live.calls == [("show", "open", "", BOTH), ("hide",)]

    fake_live.calls.clear()
    FakeLive.made.clear()
    env.cfg.skydive.busy_wake = "queue"  # Typed queue stays untouched: no box until typed
    env.say("Computah, also open Notes")
    assert FakeLive.made == [] and fake_live.calls == []


@pytest.mark.parametrize("case", ["unmuted", "typed_all", "stop", "bare_wake", "s1b"])
def test_s1e_with_box_on_shows_the_confirm_then_each_draft_then_the_finish(early, fake_live, case):
    """S1e (replaces V1 d): the box shows the confirmed partial (wake word stripped: empty here), then each typing
    round's draft (before its keys; at the run's last spot, no AX read), then the whole command below Skydive. The
    order mute, type, Return, unmute is unchanged. S1b (the mute failed): the confirm, then the final."""
    early.cfg.stt.live_transcript = True
    early.sky.frame = lambda: BOTH
    for name in ("show", "hide", "finish"):
        setattr(fake_live, name, lambda *a, name=name: (early.sky.calls.append((name,)),
                                                        fake_live.calls.append((name, *a))))
    confirm = ("show", "", "", None)
    if case == "unmuted":
        early.go(ONE_BREATH, heard={2: "Comp", 3: "Hello", 5: "Computah,"})
        shows = [c for c in fake_live.calls if c[0] == "show"]
        assert shows[0] == confirm and [c[1:] for c in shows[1:-1]] == [(d, "", None) for d in drafts(early)]
        assert fake_live.calls[-2:] == [("show", ONE_BREATH[10:], "", BOTH), ("finish", ONE_BREATH[10:], 2.0)]
        n = names(early.sky)
        assert all(n[i - 1] == "show" for i, x in enumerate(n) if x == "type_draft")  # the box first, then the keys
        handed_over_in_order(early)
        assert early.ctl.mute_at == pytest.approx(early.ctl.heard_at + m.END_MUTE_S)
        finish_pause(early)  # early_voice comes with the put-off mute
    elif case == "typed_all":
        early.lag = None
        early.go("Computah, open Safari", ready=99, n=10)
        assert names(early.sky) == ["show"] + OPENED + ["send_prefix", "ensure_typing", "show", "finish"]
        assert fake_live.calls == [confirm, ("show", "open Safari", "", BOTH), ("finish", "open Safari", 2.0)]
    elif case == "stop":
        early.words = [W, ("stop", 0.7, 1.0)]
        early.go("Computah, stop", ready=12)
        assert names(early.sky)[-4:] == ["ensure_typing", "hide", "stop_task", "end_session"]
        assert fake_live.calls == [confirm, ("hide",)]
    elif case == "bare_wake":
        early.words = [W]
        early.go("Computah", "open Safari", after=[0] * 3 + [1] * 10 + [0] * 10)
        assert names(early.sky) == ["show"] + OPENED + ["unmute", "chime", "ensure_typing", "show", "finish"]
        assert fake_live.calls == [confirm, ("show", "open Safari", "", BOTH), ("finish", "open Safari", 2.0)]
    else:
        early.mutes = "no_button"
        early.go(ONE_BREATH)
        assert fake_live.calls == [confirm, ("show", ONE_BREATH[10:], "", BOTH), ("finish", ONE_BREATH[10:], 2.0)]
        finish_pause(early)  # S1b's early_voice comes with the put-off mute, as after an unmute
    assert early_fields(early, "first_box_s") == {"first_box_s": 0.4}  # the KWS trigger to the confirm's show


def test_s1e_the_confirmed_partial_shows_its_words_and_a_stop_phrase_never_shows(early, fake_live):
    early.cfg.stt.live_transcript = True
    early.go(ONE_BREATH, heard={4: "Computah, never", 5: "Computah, open"})  # "never" (of "never mind"): no confirm
    assert fake_live.calls[0] == ("show", "open", "", None)
    assert [c[1] for c in fake_live.calls if c[0] == "show"].count("open") == 1  # the first round's "open": no repeat


# --- S1: start while talking (skydive.start_while_talking): Skydive's mic goes on once the wake word is confirmed

W = ("Computah,", 0.1, 0.6)
S1_WORDS = [W, ("open", 0.7, 0.9), ("Safari", 0.95, 1.3), ("and", 1.4, 1.6),
            ("go", 1.65, 1.8), ("to", 1.85, 1.95), ("apple.com", 2.0, 2.6)]  # seconds into the capture
ONE_BREATH = "Computah, open Safari and go to apple.com"
PAUSED = [W, ("open", 0.7, 0.9), ("Safari", 0.95, 1.3),  # S1d: then 0.5 s of silence (the VAD's blocks 13-17)
          ("and", 1.8, 2.0), ("go", 2.05, 2.2), ("to", 2.25, 2.35), ("apple.com", 2.4, 2.9)]


class LazyJob:
    """A pool job: it runs when the fake capture says Skydive is ready (opening takes time), or when waited on."""

    def __init__(self, fn, args):
        self.fn, self.args, self.ran, self.value, self.error = fn, args, False, None, None

    def run(self):
        if not self.ran:
            self.ran = True
            try:
                self.value = self.fn(*self.args)
            except Exception as e:
                self.error = e

    def result(self):
        self.run()
        if self.error is not None:
            raise self.error
        return self.value


class LazyPool:
    def __init__(self):
        self.jobs = []

    def submit(self, fn, *args):
        self.jobs.append(LazyJob(fn, args))
        return self.jobs[-1]

    def run(self):
        for job in list(self.jobs):
            job.run()


class ClockStop(threading.Event):
    """_Early.stop in the early fixture: the pool's 50 ms waits move the fake clock on (tick) instead of sleeping;
    S1d: the capture's blocks that came meanwhile are fed (the audio loop runs on while the pool waits)."""

    def __init__(self, tick):
        super().__init__()
        self.tick = tick

    def wait(self, timeout=None):
        if not self.is_set():  # a set Event returns at once
            self.tick(timeout)
        return self.is_set()


class EarlyLive:
    """S1's live stream: reports heard[n] once n blocks (the lookback first) are fed, until on_text says stop."""
    heard, made = {}, []

    def __init__(self, stt, on_text):
        self.on_text, self.blocks, self.stopped = on_text, [], False
        EarlyLive.made.append(self)

    def feed(self, block, speech):
        self.blocks.append(block)
        text = EarlyLive.heard.get(len(self.blocks))
        if text is not None and not self.stopped:
            self.stopped = bool(self.on_text(text, ""))

    def audio(self):
        return np.concatenate(self.blocks)

    def close(self):
        pass


@pytest.fixture
def early(voice, monkeypatch):
    """start_while_talking on, Parakeet, the helper answering. early.go(texts) says texts[0]: a 0.1 s lookback, then
    n 0.1 s blocks, block i due 0.1 i s after the capture starts; the VAD calls a block speech where a word of
    early.words overlaps it (or `speech`, one flag a block, the lookback first); the stream hears `heard` ({blocks
    fed: partial}); the pool's jobs run from block `ready` (the open takes time); ensure_voice reports listening
    `late` s after the newest block. S1d: while the pool waits (e.stop.wait) or types (typing_s a type_draft) or
    unmutes (unmute_s), the clock moves on and the blocks due by then are fed; the last one ends the utterance
    (e.stop, as _listen sets it). early.words: what a decode hears (seconds into the capture), or a function of the
    audio's length (a revision); early.cuts: how much audio each decode got. early.mutes: True (Mute works) or
    skydive.mute's fail label ("no_button", "no_confirm"), after Skydive reads as connecting for early.connect s (S1e);
    early.presses: the Mute presses it reports (S1f). early.unmutes: the button the unmute presses ("unmute", "speak"; "none": neither shows). Skydive's capture starts
    early.lag s after ensure_voice (None: never; early.micwatch False: no signal); early.reads counts the reads (the
    ready wait's). early.e: the wake's _Early. early.stop_at: s after the mic when the utterance ends while
    a wait runs. early.chimes: when each chime played, in s after the mic came on. early.quiet_at_return: samples of
    silence the VAD had heard at each submit_draft."""
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    monkeypatch.setattr(m, "Live", EarlyLive)
    voice.cfg.skydive.start_while_talking, voice.helper = True, "OK ready"
    voice.ctl.pool = LazyPool()
    voice.words, voice.cuts, voice.late, voice.listens = list(S1_WORDS), [], 0.05, True
    voice.lag, voice.micwatch, voice.reads, voice.mic_on_t = 0.0, True, 0, None
    voice.stop_at, voice.chimes, voice.mutes, voice.unmutes, voice.connect = None, [], True, "unmute", 0.0
    voice.presses = 1  # S1f: the Mute presses a mute that reached the button reports
    voice.after = "listening"  # S1f item 12: the panel read once more after a failed mute
    voice.typing_s, voice.unmute_s, voice.cap, voice.quiet_at_return = 0.0, 0.0, None, []

    def tick(dt):
        voice.clock.t += dt
        if voice.cap:
            voice.cap()
    voice.tick = tick

    def chime():
        voice.sky.calls.append(("chime",))
        voice.chimes.append(round(voice.clock.t - voice.mic_on_t, 2))
    voice.ctl.chime = chime
    EarlyLive.heard, EarlyLive.made = {}, []
    made = m._Early

    def early_state():
        voice.e = made()
        voice.e.stop = ClockStop(tick)
        return voice.e
    monkeypatch.setattr(m, "_Early", early_state)

    def capturing():  # a read, like busy(): not in calls
        voice.reads += 1
        if voice.stop_at is not None and voice.clock.t >= voice.mic_on_t + voice.stop_at - 1e-6:
            voice.e.stop.set()
        if not voice.micwatch:
            return None
        return voice.lag is not None and voice.clock.t >= voice.mic_on_t + voice.lag - 1e-6
    voice.sky.capturing = capturing

    def heard(seconds):
        return voice.words(seconds) if callable(voice.words) else voice.words

    def timed_words(audio):
        voice.cuts.append(len(audio))
        return [w for w in heard(len(audio) / 16000) if w[1] < len(audio) / 16000]
    voice.stt.timed_words = timed_words
    ensure_voice = voice.sky.ensure_voice

    def slow_voice(cancelled=None):
        voice.clock.t += voice.late
        voice.mic_on_t = voice.clock.t
        return voice.listens and ensure_voice()
    voice.sky.ensure_voice = slow_voice

    def mute(cancelled):  # S1e: reads Skydive connecting for early.connect s (the clock moves on, blocks come),
        voice.sky.calls.append(("mute",))  # cancelled() read every 50 ms; then early.mutes (True, or the fail label)
        waited = 0.0
        while not cancelled():
            if waited >= voice.connect - 1e-9:
                voice.sky.mic = voice.sky.mic and voice.mutes is not True
                return (None if voice.mutes is True else voice.mutes), waited, (voice.mutes != "no_button") * voice.presses
            tick(0.05)
            waited = round(waited + 0.05, 2)
        return "cancelled", waited, 0

    def unmute(cancelled):  # early.unmutes: the button it presses, "unmute", "speak" or "none" (then not listening)
        voice.sky.calls.append(("unmute",))
        tick(voice.unmute_s)
        voice.sky.mic = voice.sky.mic or voice.unmutes != "none"
        return voice.unmutes, voice.unmutes != "none"
    voice.sky.mute, voice.sky.unmute = mute, unmute
    voice.sky.voice_state = lambda: voice.after

    def type_draft(text):  # the composer holds text (its length: what clear_draft reports), no Return
        voice.sky.calls.append(("type_draft", text))
        voice.sky.draft = len(text)
        tick(voice.typing_s)

    def submit_draft(text, ready):
        if not ready():
            return None
        voice.sky.calls.append(("submit_draft", text))
        voice.quiet_at_return.append(voice.e.fed[0] - voice.e.fed[2])
        voice.sky.draft = 0
        return True
    voice.sky.type_draft, voice.sky.submit_draft = type_draft, submit_draft

    def go(*texts, heard=None, ready=12, n=30, after=(), speech=None):
        EarlyLive.heard = heard or {5: "Computah,"}
        said = voice.words(99) if callable(voice.words) else voice.words
        flags = list(speech) if speech is not None else [
            i == 0 or any(a < (i + 1) / 10 and b > i / 10 for _, a, b in said) for i in range(n + 1)]

        def capture(mic, vad, end_silence_s, max_s, on_block=None):
            out, t0 = [], voice.clock.t

            def due():  # every block whose 0.1 s is over by now; the last one ends the utterance
                while len(out) <= n and voice.clock.t >= t0 + len(out) / 10 - 1e-6:
                    out.append(np.ones(1600, np.float32))
                    on_block(out[-1], bool(flags[len(out) - 1]))
                if len(out) > n:
                    voice.e.stop.set()
            voice.cap = due
            while len(out) <= n:
                voice.clock.t = max(voice.clock.t, t0 + len(out) / 10)
                due()
                if len(out) > ready:
                    voice.ctl.pool.run()
            voice.cap = None
            return np.concatenate(out)
        monkeypatch.setattr(m, "record_utterance", capture)
        return voice.run(list(texts), list(after))
    voice.go = go
    return voice


@pytest.fixture
def s1b(early):
    """S1c's Mute press still fails: S1b, by voice (Skydive listening on, nothing typed)."""
    early.mutes = "no_button"
    return early


def prefixes(env):
    return [c[1] for c in env.sky.calls if c[0] == "send_prefix"]


def drafts(env):
    return [c[1] for c in env.sky.calls if c[0] == "type_draft"]


def sent(env):  # each Return: at a pause (submit_draft), or the rest typed at the end (send_prefix)
    return [c[1] for c in env.sky.calls if c[0] in ("submit_draft", "send_prefix")]


def untyped(env):
    return [n for n in names(env.sky) if n != "type_draft"]


def finish_pause(early):
    """Drive the audio loop through the deferred mute before inspecting its timing event."""
    early.clock.t = early.ctl.mute_at
    early.ctl.on_block(BLOCK)


def early_fields(env, *keys):
    ev = next(e for e in env.events() if e["event"] == "early_voice")
    return {k: ev[k] for k in keys}


def handed_over_in_order(env):
    """S1d: mute, type, Return, unmute, chime; nothing typed after the Return; Return only after PAUSE_S of
    silence."""
    n = names(env.sky)
    assert n.index("mute") < n.index("type_draft") < n.index("submit_draft") < n.index("unmute") < n.index("chime")
    assert not {"type_draft", "submit_draft", "send_prefix"} & set(n[n.index("submit_draft") + 1:])
    assert n.count("submit_draft") == 1 and min(env.quiet_at_return) >= m.PAUSE_S * 16000


OPENED = ["open", "ensure_composer", "clear_draft", "ensure_voice", "mute"]  # S1c step 1


def real_return(early, monkeypatch, read):
    """S1d's Return through the real skydive.submit_draft and send_prefix: fake AX (one Instructions row whose
    AXValue is read(), which may move the capture on), busy, hidden and T2's owner read; keys: each Return, with the
    samples of silence the VAD had heard when it was pressed."""
    keys = []
    early.sky.submit_draft, early.sky.send_prefix = skydive.submit_draft, skydive.send_prefix
    monkeypatch.setattr(skydive, "type_draft", early.sky.type_draft)
    field = (1, {"Role": "AXTextArea", "Description": "Instructions"}, "field")
    monkeypatch.setattr(skydive, "_ax_rows", lambda: [field])
    monkeypatch.setattr(skydive, "_ax_attr", lambda el, name: read())
    monkeypatch.setattr(skydive, "clear_draft", early.sky.clear_draft)
    monkeypatch.setattr(skydive, "_busy", lambda rows: False)
    monkeypatch.setattr(skydive, "is_visible", lambda: True)
    monkeypatch.setattr(skydive, "keyboard_owner", lambda: "skydive")  # T2's owner read (S1f: _draft_keyboard)
    monkeypatch.setattr(keyboard, "key", lambda k: keys.append((k, early.e.fed[0] - early.e.fed[2]))
                        or setattr(early.sky, "draft", 0))  # Return sends the field's text
    return keys


def test_s1d_speech_during_the_last_ax_read_holds_the_return_until_the_next_pause(early, monkeypatch):
    """#1: the pause's checks pass, then the user speaks again while submit_draft reads the field (0.3 s). The last
    check (_early_ready, after every AX read) sees it: no Return; the next pause hands all of it over."""
    early.words = PAUSED

    def read():
        if early.e.resumed == 0:
            early.tick(0.3)  # "and" (from 1.8 s) starts during the read
        return drafts(early)[-1]
    keys = real_return(early, monkeypatch, read)
    early.go(ONE_BREATH, n=38)
    assert len(keys) == 1 and keys[0][1] >= m.PAUSE_S * 16000  # one Return, after 0.4 s of silence
    assert early.e.resumed == 1 and drafts(early)[-1] == ONE_BREATH[10:]


@pytest.mark.parametrize("when", ["pause_read", "end_typing", "decode", "keyboard"])
def test_s1d_a_quit_or_a_lost_keyboard_before_return_sends_nothing(early, monkeypatch, when):
    """No Return, no unmute, the draft cleared, Skydive muted: Parachute quits during the pause's last AX read
    (#1), during the end path's typing (#3), or during a decode (#4: nothing typed after it); or another app has the
    keyboard at the pause's Return (#2: an error end)."""
    if when == "end_typing":
        typed = early.sky.type_draft

        def type_draft(text):
            typed(text)
            early.ctl._down = True  # the menu's Quit, from another thread
        early.sky.type_draft = type_draft
    if when == "decode":
        decode = early.stt.timed_words
        early.stt.timed_words = lambda audio: setattr(early.ctl, "_down", True) or decode(audio)

    def read():
        early.ctl._down = early.ctl._down or when == "pause_read"
        return drafts(early)[-1]
    keys = real_return(early, monkeypatch, read)
    if when == "keyboard":
        monkeypatch.setattr(skydive, "keyboard_owner", lambda: "other")  # the user clicked another app
    early.go(ONE_BREATH, ready=99 if when == "end_typing" else 12)
    assert not keys and not early.sky.draft and not early.sky.mic and not early.chimes
    assert "unmute" not in names(early.sky) and bool(drafts(early)) == (when != "decode")
    if when == "keyboard":
        assert [e["step"] for e in early.events() if e["event"] == "skydive_error"] == ["return"]
        assert ended(early)[-1]["end_reason"] == "error"
    else:
        assert ended(early) == [] and "command" not in [e["event"] for e in early.events()]  # shutdown ends it


def test_s1d_the_utterance_ending_at_the_last_check_hands_over_at_the_end(early, monkeypatch):
    """The capture ends (e.stop, as _listen sets it) during the pause's last AX read: no Return there and no unmute.
    _early_finish owns the final text: typed, Return, Skydive muted all along (handover "end")."""
    early.words = [W, ("open", 0.7, 0.9), ("Safari", 0.95, 1.3)]

    def read():
        early.e.stop.set()
        return drafts(early)[-1]
    keys = real_return(early, monkeypatch, read)
    early.go("Computah, open Safari", n=18)
    assert [k for k, _ in keys] == ["return"] and "unmute" not in names(early.sky) and not early.chimes
    assert early_fields(early, "handover", "typed_all", "unmuted") == {"handover": "end", "typed_all": True,
                                                                      "unmuted": False}
    assert early.events()[-1]["event"] == "command" and not early.sky.mic and not early.sky.draft


@pytest.mark.parametrize("where", ["transcription", "submit", "type"])
def test_s1d_a_typed_draft_is_cleared_whatever_raises_after_it(early, where):
    """#4: the final transcription raises (it still propagates: the listener stops), submit_draft raises (an AX
    read), or type_draft raises after its keys landed: the draft is cleared, Skydive muted, nothing sent."""
    def fail(*args):
        raise RuntimeError("test failure")
    if where == "transcription":
        early.stt.transcribe = fail
        with pytest.raises(RuntimeError, match="test failure"):
            early.go(ONE_BREATH, n=21)
    else:
        if where == "submit":
            early.sky.submit_draft = fail
        else:
            typed = early.sky.type_draft
            early.sky.type_draft = lambda text: typed(text) or fail()
        early.go(ONE_BREATH)
    assert drafts(early) and early.sky.draft == 0
    assert not early.sky.mic and not sent(early) and not early.chimes


def test_s1d_a_rejected_return_is_cleared_once_and_never_erases_a_fresh_edit(early, monkeypatch):
    """A1 (5ad5962) #4: the pause's Return is rejected (another app took the keyboard). The old submit_draft cleared
    the field, then _early_clear cleared it again at the end, erasing what the user had typed there meanwhile. Now
    one layer clears (_early_clear), only text Parachute typed (skydive.clear_draft's expect): the user's edit stays.
    Real submit_draft and clear_draft; fake AX (one Instructions field)."""
    box = {"text": ""}
    field = (1, {"Role": "AXTextArea", "Description": "Instructions"}, "field")
    monkeypatch.setattr(skydive, "_ax_rows", lambda: [field])
    monkeypatch.setattr(skydive, "_ax_attr", lambda el, name: box["text"])
    monkeypatch.setattr(skydive, "_ax_set_value", lambda el, v: box.update(text=v) or 0)
    monkeypatch.setattr(skydive, "_busy", lambda rows: False)
    monkeypatch.setattr(skydive, "is_visible", lambda: True)
    monkeypatch.setattr(skydive, "keyboard_owner", lambda: "other")  # lost before the Return
    monkeypatch.setattr(keyboard, "key", lambda k: pytest.fail("a key was pressed"))
    typed, mute = early.sky.type_draft, early.sky.ensure_typing
    early.sky.type_draft = lambda text: typed(text) or box.update(text=text)
    early.sky.submit_draft, early.sky.clear_draft = skydive.submit_draft, skydive.clear_draft
    early.sky.ensure_typing = lambda: box.update(text="my own note") or mute()  # the user types meanwhile
    early.words = PAUSED
    early.go(ONE_BREATH)
    assert box["text"] == "my own note" and drafts(early) and not early.sky.mic
    assert ended(early)[-1]["end_reason"] == "error"


def test_s1d_a_draft_that_wont_clear_ends_muted_with_no_follow_up(early):
    """A1 (5ad5962) #5: a short first word is drafted, the final parse says bare wake, and its clear fails: the old
    code unmuted and chimed over the stale text. Now the follow-up needs the clear: it ends muted, with an error,
    nothing unmuted or chimed. The open's clear (a stale draft) still goes on after a failure, as before."""
    early.words, clears = [W, ("a", 1.0, 1.1)], []
    clear = early.sky.clear_draft

    def clear_draft(**k):
        clears.append(k)
        if len(clears) > 1:  # the open's clear works; the S1 draft's doesn't
            raise RuntimeError("couldn't clear Skydive's Instructions field (AX error -25200)")
        return clear()
    early.sky.clear_draft = clear_draft
    early.go("Computah, a", after=[0] * 60)
    assert drafts(early) == ["a"] and sent(early) == [] and clears[1] == {"owned": True}
    assert "unmute" not in names(early.sky) and not early.chimes and not early.sky.mic
    assert ended(early)[-1]["end_reason"] == "error"


def test_s1d_the_end_while_the_unmute_is_timed_mutes_again_with_no_chime(early):
    """A1 (5ad5962): Unmute worked and the first cancel check passed; the utterance ended while the unmute's time was
    mapped onto the capture. The old code chimed and put the mute off END_MUTE_S, Skydive listening. Now the cancel
    is read again right before the chime: muted again at once, no chime, no second (deferred) mute."""
    early.words, armed = PAUSED, []
    unmute, clock = early.sky.unmute, early.ctl.clock
    early.sky.unmute = lambda cancelled: armed.append(1) or unmute(cancelled)

    def ctl_clock():  # the first clock read after the press: the end comes
        if armed:
            armed.clear()
            early.e.stop.set()
        return clock()
    early.ctl.clock = ctl_clock
    early.go(ONE_BREATH)
    assert sent(early) == ["open Safari"] and not early.chimes and not early.sky.mic
    assert early.ctl.mute_at is None and early.ctl._pending_early is None
    assert "skydive_error" not in [e["event"] for e in early.events()]
    assert early_fields(early, "unmuted", "handover") == {"unmuted": False, "handover": "pause"}


def test_dry_run_sends_ask_ready_and_a_pause_handover_finishes(early):
    """A1 (5ad5962): the dry run's submit_draft returned True without calling ready(), so check_at stayed unset and
    the deferred mute's gap count raised TypeError. A simulated send now asks ready() first (None on a veto)."""
    dry = m.DryRun()
    early.sky.submit_draft, early.words = dry.submit_draft, PAUSED
    early.go(ONE_BREATH)
    finish_pause(early)
    assert early_fields(early, "handover", "gap_words") == {"handover": "pause", "gap_words": 0}
    assert dry.submit_draft("x", lambda: False) is None and dry.send_prefix("x", ready=lambda: False) is None
    assert dry.submit_draft("x") is True  # no ready(): as before


def test_gap_words_is_skipped_with_no_check_position(env):
    """A1 (5ad5962): no silence check before a Return (check_at unset): no count, never a TypeError."""
    assert env.ctl._gap_words(m._Early()) is None


def test_dry_run_prints_a_drafts_length_never_its_words(capsys):
    dry = m.DryRun()  # #7
    for name in ("type_draft", "submit_draft", "send_prefix"):
        getattr(dry, name)("provisional")
        out = capsys.readouterr().out
        assert name in out and "11 chars" in out and "provisional" not in out


@pytest.mark.parametrize("when", ["poll", "press", "before_speak"])
def test_s1d_the_end_during_the_unmute_presses_nothing_more_and_mutes_again(early, monkeypatch, when):
    """#8, the real skydive.unmute (fake AX): the utterance ends (e.stop) after the pause's Return, while it looks
    for the button (poll), as it presses Unmute (press), or after Unmute was missing, before Speak. No press after
    it; a press it raced is muted again at once; no chime, no error."""
    presses = []
    early.sky.unmute = skydive.unmute

    def rows():
        if when == "poll":
            early.e.stop.set()
        return []

    def press(rows, name):
        early.e.stop.set()
        if when == "before_speak" and name == skydive.UNMUTE:
            return False  # no Unmute button; the end comes before Speak is tried
        presses.append(name)
        early.sky.mic = True
        return True
    monkeypatch.setattr(skydive, "_ax_rows", rows)
    monkeypatch.setattr(skydive, "_press_named", press)
    monkeypatch.setattr(skydive, "_ax_listening", lambda rows: early.sky.mic)
    early.go(ONE_BREATH)
    assert len(presses) == (when == "press") and not early.chimes
    assert not early.sky.mic and early.ctl.mute_at is None
    assert "skydive_error" not in [e["event"] for e in early.events()] and early.events()[-1]["event"] == "command"


def test_s1d_gap_words_is_counted_after_the_end_mute_never_before(early):
    """#9: gap_words' second decode (0.8 s here) never puts off the mute END_MUTE_S after the capture: muted on
    time, then counted; early_voice logs the confirmed mute's time (end_mute_s)."""
    decode, mute = early.stt.timed_words, early.sky.ensure_typing
    muted, counted = [], []

    def timed_words(audio):
        if early.e.stop.is_set():  # the count, not a round
            counted.append(early.sky.mic)
            early.clock.t += 0.8
        return decode(audio)

    def ensure_typing():
        muted.append(early.clock.t)
        return mute()
    early.stt.timed_words, early.sky.ensure_typing = timed_words, ensure_typing
    early.go(ONE_BREATH)
    early.clock.t += m.END_MUTE_S
    early.ctl.on_block(BLOCK)
    assert muted == [pytest.approx(early.ctl.heard_at + m.END_MUTE_S)] and counted == [False]
    assert early_fields(early, "end_mute_s", "gap_words") == {"end_mute_s": m.END_MUTE_S, "gap_words": 0}


def test_s1d_types_as_it_hears_then_at_a_pause_returns_unmutes_and_chimes(early, fake_live):
    early.words = PAUSED
    early.go(ONE_BREATH, heard={2: "Comp", 3: "Hello", 5: "Computah,"})  # the 5th block confirms the wake word
    assert early.sky.calls == [("open",), ("ensure_composer",), ("clear_draft",), ("ensure_voice",), ("mute",),
                               ("type_draft", "open"),  # 1.3 s: its last word waits (it may be cut off)
                               ("type_draft", "open Safari"),  # 0.4 s of silence after it: all of it
                               ("submit_draft", "open Safari"), ("unmute",), ("chime",)]  # Return, then the unmute
    handed_over_in_order(early)
    ctl = early.ctl
    assert ctl.active and early.sky.mic and ctl.voice_window  # Skydive hears the rest of the command...
    assert ctl.mute_at == pytest.approx(ctl.heard_at + m.END_MUTE_S)  # ...muted 0.3 s after the voice mute's time
    early.clock.t += 0.29
    ctl.on_block(BLOCK)
    assert names(early.sky)[-1] == "chime"
    early.clock.t += 0.02
    ctl.on_block(BLOCK)
    assert names(early.sky)[-1] == "ensure_typing" and not early.sky.mic and not ctl.voice_window
    assert early.cuts == [13 * 1600, 16 * 1600, 17 * 1600, 31 * 1600]  # each round: all the audio so far; gap_words
    ev = early.events()
    assert [e["event"] for e in ev] == ["wake", "command", "early_voice"]
    assert ev[2] == {"ts": ev[2]["ts"], "event": "early_voice", "mic_on_s": 0.85, "ready_wait_s": 0.0,
                     "captured_while_muted": True, "prefix_words": 2, "typed_all": False, "unmuted": True,
                     "unmute_via": "unmute", "gap_words": 0, "return_ok": True, "mute_failed": False,
                     "handover": "pause", "rounds": 3, "decode_s": 0.0, "type_s": 0.0, "return_to_unmute_s": 0.0,
                     "resumed": 0, "end_mute_s": 0.31, "mute_fail": None, "connect_s": 0.0, "mute_s": 0.0,
                     "confirm_s": 0.4, "open_s": 1.2, "open_wait_s": 0.8, "voice_s": 0.05,  # S1e/S1f: from KWS trigger
                     "first_box_s": None, "early_open": True, "fallback": None,
                     "mute_presses": 1}  # counts, times, booleans and fixed labels: never the words
    assert (ev[1]["text"], ev[1]["delivery"], ev[1]["voice_listen_s"]) == (ONE_BREATH[10:], "early_voice", 1.7)
    assert early.pings == [m.HELPER_PING_S] and fake_live.calls == []  # the gate's ping; no live box in this mode


def test_s1d_speech_during_the_check_before_return_holds_it_until_the_next_pause(early):
    """Typing the words at the pause takes 0.15 s; the user speaks again meanwhile ("and", from 1.7 s): no Return.
    The rounds go on, and the next pause hands all of it over."""
    early.words = [W, ("open", 0.7, 0.9), ("Safari", 0.95, 1.3), ("and", 1.7, 1.9), ("go", 1.95, 2.1),
                   ("to", 2.15, 2.25), ("apple.com", 2.3, 2.8)]
    early.typing_s = 0.15
    early.go(ONE_BREATH, n=35)
    assert drafts(early)[:2] == ["open", "open Safari"] and sent(early) == [ONE_BREATH[10:]]
    finish_pause(early)
    assert early_fields(early, "resumed", "handover", "gap_words", "unmuted", "type_s") == {
        "resumed": 1, "handover": "pause", "gap_words": 0, "unmuted": True,
        "type_s": round(0.15 * len(drafts(early)), 2)}
    handed_over_in_order(early)


def test_s1d_with_no_pause_it_is_typed_whole_at_the_end_and_never_unmuted(early):
    early.go(ONE_BREATH, speech=[1] * 31)  # the VAD never hears 0.4 s of silence before the utterance ends
    assert drafts(early) == ["open", "open Safari", "open Safari and go", "open Safari and go to"]
    assert untyped(early) == OPENED + ["send_prefix", "ensure_typing"] and sent(early) == [ONE_BREATH[10:]]
    assert early.chimes == [] and not early.sky.mic and early.ctl.mute_at is None  # muted all along
    assert early_fields(early, "handover", "typed_all", "unmuted", "gap_words", "rounds", "resumed") == {
        "handover": "end", "typed_all": True, "unmuted": False, "gap_words": None, "rounds": 6, "resumed": 0}


def test_s1d_a_revised_word_is_fixed_and_the_sent_text_is_the_latest_decode(early):
    """The short decodes hear "often"; the pause's longer one, "open": the composer is fixed (type_draft: clear and
    retype, test_skydive) and the text sent is that last decode's."""
    early.words = lambda s: [W, ("often" if s < 1.65 else "open", 0.7, 0.9), ("Safari", 0.95, 1.3)]
    early.go("Computah, open Safari")
    assert drafts(early) == ["often", "open Safari"] and sent(early) == ["open Safari"]
    handed_over_in_order(early)


@pytest.mark.parametrize("words, typing_s", [(PAUSED, 0.0), (S1_WORDS, 0.0), (PAUSED, 0.15), (S1_WORDS, 0.25)])
def test_s1d_the_order_is_always_mute_type_return_unmute(early, words, typing_s):
    early.words, early.typing_s = words, typing_s
    early.go(ONE_BREATH, n=40)
    handed_over_in_order(early)


@pytest.mark.parametrize("during", ["typing", "return"])
def test_s1d_an_utterance_over_before_the_unmute_is_never_unmuted(early, during):
    """The capture ends (e.stop) while the words at the pause are typed (0.3 s): no Return from the rounds; the end
    types the final text and presses Return (step 4). Or it ends during the Return: sent, never unmuted. Either way
    Skydive would hear nothing more, so it stays muted."""
    early.words, early.typing_s = [W, ("open", 0.7, 0.9), ("Safari", 0.95, 1.3)], 0.3
    if during == "return":
        early.typing_s, submit = 0.0, early.sky.submit_draft
        def during_return(text, ready):
            sent = submit(text, ready)
            early.e.stop.set()  # after dispatch, before the helper replies
            return sent
        early.sky.submit_draft = during_return
    early.go("Computah, open Safari", n=18)
    end = ["send_prefix"] if during == "typing" else ["submit_draft"]
    assert untyped(early) == OPENED + end + ["ensure_typing"] and sent(early) == ["open Safari"]
    assert early.chimes == [] and not early.sky.mic and early.ctl.mute_at is None
    assert early_fields(early, "handover", "unmuted", "typed_all", "gap_words", "return_to_unmute_s") == {
        "handover": "end" if during == "typing" else "pause", "unmuted": False, "typed_all": during == "typing",
        "gap_words": None if during == "typing" else 0, "return_to_unmute_s": None}
    assert early.events()[-1]["event"] == "command"


def test_s1d_a_quit_while_the_pause_is_typed_sends_nothing_and_clears_it(early):
    typed = early.sky.type_draft

    def type_draft(text):
        typed(text)
        early.ctl._down = text == "open Safari"  # the menu's Quit, from another thread, at the pause's typing
    early.words, early.sky.type_draft = [W, ("open", 0.7, 0.9), ("Safari", 0.95, 1.3)], type_draft
    early.go("Computah, open Safari")
    assert untyped(early) == OPENED + ["ensure_typing", "clear_draft"] and sent(early) == [] and not early.sky.mic
    assert "command" not in [e["event"] for e in early.events()] and ended(early) == []


def test_s1d_counts_the_words_said_between_the_last_silence_check_and_the_unmute(early):
    """The check before Return at 1.7 s of the capture (block 16 fed); Return and the unmute take 0.3 s: "and"
    (midpoint 1.775 s) and "go" (1.95 s) are said meanwhile, neither typed nor heard; "to" (2.2 s) is heard."""
    early.words = [W, ("open", 0.7, 0.9), ("Safari", 0.95, 1.3), ("and", 1.7, 1.85), ("go", 1.9, 2.0),
                   ("to", 2.15, 2.25)]
    early.unmute_s = 0.3
    early.go("Computah, open Safari and go to")
    assert sent(early) == ["open Safari"]
    finish_pause(early)
    assert early_fields(early, "gap_words", "return_to_unmute_s") == {"gap_words": 2, "return_to_unmute_s": 0.3}


def test_s1_never_opens_on_the_kws_alone(early, monkeypatch):
    early.sky.end_step = "visible_idle"
    early.sky.hide_again = lambda cancel=None, icon=False: GONE
    early.ctl.hider = SyncPool()
    early.go("Hello there", heard={3: "Hello", 6: "Hello there"})
    assert names(early.sky) == ["open", "ensure_composer", "clear_draft", "end_session"]
    assert early.ctl.hiding is not None
    poll(early, 4)
    ev = [e for e in early.events()]
    assert [e["event"] for e in ev] == ["wake", "false_trigger", "session_end"]
    assert ev[1]["early_open"] is True and ev[1]["early_open_wasted"] is True


@pytest.mark.parametrize("lag, micwatch, waited, seen, fed", [(0.4, True, 0.4, True, 17),  # capturing() read true
                                                              (None, True, 2.5, False, 38),  # never: the cap
                                                              (None, False, 2.5, False, 38)])  # no micwatch: 1 read
def test_s1c_the_ready_wait_ends_on_capturing_or_its_cap(early, lag, micwatch, waited, seen, fed):
    early.lag, early.micwatch = lag, micwatch
    early.go(ONE_BREATH, n=50)
    finish_pause(early)
    assert early_fields(early, "ready_wait_s", "captured_while_muted") == {"ready_wait_s": waited,
                                                                           "captured_while_muted": seen}
    assert early.reads == 9 if lag else early.reads >= 50 if micwatch else early.reads == 1  # every 50 ms
    assert early.cuts[0] == fed * 1600  # the first round decodes only after the wait
    handed_over_in_order(early)


def test_s1c_the_ready_wait_stops_mid_wait_when_the_utterance_ends(env):
    """_listen sets e.stop: the wait on the pool's thread ends at its 50 ms wait. Real threads and waits; the fake
    clock never moves, so only e.stop can end it."""
    third, reads = threading.Event(), []

    def capturing():
        reads.append(1)
        if len(reads) == 3:
            third.set()
        return False
    env.sky.capturing = capturing
    e = m._Early()
    e.t_mic_on = env.clock()
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(env.ctl._ready_wait, e)
        assert third.wait(2)
        e.stop.set()
        assert job.result(timeout=1) is None
    assert len(reads) < 10 and e.ready_wait_s == 0.0 and not e.captured_while_muted


def test_s1d_the_rounds_stop_mid_wait_when_the_utterance_ends(env, monkeypatch):
    """The rounds wait on e.stop between decodes (pool thread); _listen sets it: they end at once, nothing sent.
    Real threads and waits; after the first round no audio comes, so only e.stop can end them."""
    e = m._Early()
    e.live, env.stt.timed_words = SimpleNamespace(audio=lambda: BLOCK), lambda audio: [W]
    e.fed = (1600, env.clock(), 1600)  # speech so far: no pause
    from parachute.wake import parse_command
    monkeypatch.setattr(m, "parse_command", parse_command)
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(env.ctl._early_rounds, e, env.ctl.wake)
        time.sleep(0.12)
        assert not job.done()
        e.stop.set()
        assert job.result(timeout=1) is None
    assert e.rounds == 1 and e.handover is None and env.sky.calls == []


def test_s1c_a_command_over_before_skydive_is_ready_is_typed_whole_and_never_unmuted(early):
    early.lag = None  # its capture never seen: the wait would run to the cap
    early.go("Computah, open Safari", ready=99, n=10)  # over before the pool ran: e.stop came first
    assert names(early.sky) == OPENED + ["send_prefix", "ensure_typing"] and prefixes(early) == ["open Safari"]
    assert early.reads == 0 and early.cuts == [] and early.chimes == [] and not early.sky.mic  # muted all along
    assert early_fields(early, "prefix_words", "typed_all", "unmuted", "gap_words", "return_ok", "ready_wait_s",
                        "handover", "rounds") == {
        "prefix_words": 2, "typed_all": True, "unmuted": False, "gap_words": None, "return_ok": True,
        "ready_wait_s": 0.0, "handover": "end", "rounds": 0}
    ev = early.events()[-1]
    assert (ev["event"], ev["delivery"]) == ("command", "early_voice") and early.ctl.active  # the done rule ends it
    assert "send_command" not in names(early.sky)


def test_s1d_a_pause_after_the_wake_word_alone_hands_nothing_over(early):
    """Only the wake word before the first pause: nothing typed, Skydive stays muted; the command after it is typed
    and handed over at its own pause."""
    early.words = [W, ("open", 1.8, 2.0), ("Safari", 2.05, 2.5)]
    early.go("Computah, open Safari")
    assert early.cuts[0] == 13 * 1600 and drafts(early) == ["open", "open Safari"] and sent(early) == ["open Safari"]
    ev = early.events()[-1]
    finish_pause(early)
    assert early_fields(early, "prefix_words", "typed_all", "unmuted", "gap_words", "return_ok", "handover") == {
        "prefix_words": 2, "typed_all": False, "unmuted": True, "gap_words": 0, "return_ok": True,
        "handover": "pause"}
    assert ev["event"] == "command" and ev["delivery"] == "early_voice"


@pytest.mark.parametrize("ready, said", [(12, [("stop", 0.7, 1.0)]),  # the stop phrase heard by the rounds
                                         (99, [("stop", 0.7, 1.0)]),  # or over before them
                                         (12, [("never", 0.7, 0.9), ("mind", 1.25, 1.5)])])  # its start: "never"
def test_s1_a_stop_phrase_before_the_unmute_is_never_typed_and_stops(early, ready, said):
    early.words = [W, *said]
    early.go("Computah, " + " ".join(w for w, _, _ in said), ready=ready)
    assert sent(early) == drafts(early) == [] and "unmute" not in names(early.sky) and early.chimes == []
    assert names(early.sky)[-3:] == ["ensure_typing", "stop_task", "end_session"]
    assert ended(early)[-1]["end_reason"] == "stop" and not early.sky.mic


@pytest.mark.parametrize("ready, typed", [(12, [ONE_BREATH[10:]]),  # handed over at its pause before the final
                                          (99, [])])  # over before the rounds: nothing typed
def test_s1_a_final_false_trigger_mutes_and_ends_with_nothing_more_typed(early, ready, typed):
    early.go("Hello there", ready=ready)  # the batch transcription disagrees with the stream's confirmation
    assert sent(early) == typed and names(early.sky)[-2:] == ["ensure_typing", "end_session"]
    assert [e["event"] for e in early.events()][-2:] == ["false_trigger", "session_end"]
    assert ended(early)[-1]["end_reason"] == "false_trigger" and not early.sky.mic


@pytest.mark.parametrize("says", ["stop", "false_trigger", "quit"])
def test_s1c_the_utterance_ending_or_a_quit_mid_wait_types_nothing_and_ends_muted(early, says):
    """Mid ready-wait (Skydive muted, 0.3 s after the mic): the end of speech (e.stop), with a stop phrase or a
    false trigger; or Parachute quitting (the menu's Quit, from another thread). Nothing is typed or unmuted."""
    early.lag = None
    if says == "quit":
        early.stop_at = None
        early.sky.capturing, real = lambda: setattr(early.ctl, "_down", True) or real(), early.sky.capturing
    else:
        early.stop_at = 0.3
    early.go({"stop": "Computah, stop", "false_trigger": "Hello there", "quit": ONE_BREATH}[says])
    assert sent(early) == drafts(early) == [] and early.chimes == []
    assert not {"unmute", "send_command"} & set(names(early.sky))
    assert "ensure_typing" in names(early.sky) and not early.sky.mic and early.ctl.mute_at is None
    assert early.reads == (7 if says != "quit" else 1)  # every 50 ms to the end of speech; a quit ends it at once
    if says == "quit":
        assert "command" not in [e["event"] for e in early.events()] and ended(early) == [] and early.ctl.active
        early.ctl._end("exit")  # what shutdown() does once the loop has returned (the test set _down itself)
        assert ended(early)[-1]["end_reason"] == "exit"
    else:
        assert ended(early)[-1]["end_reason"] == says


@pytest.mark.parametrize("ends", ["stop", "false_trigger", "error", "quit", "bare_wake"])
def test_s1d_a_draft_nothing_sent_is_cleared_and_skydive_stays_muted(early, ends):
    """The utterance ends before any handover with words in the composer: a stop phrase, a false trigger, an error, a
    quit, or a bare wake ("Computah, go": the final parse's short command). No Return; the draft is cleared (the
    existing AX clear: its length logged); Skydive stays muted (a bare wake: unmuted after the clear, to listen)."""
    said = {"stop": "Computah, stop", "false_trigger": "Hello there", "bare_wake": "Computah, go"}.get(ends, ONE_BREATH)
    follow = ["open Safari"] if ends == "bare_wake" else []  # what it hears after the chime
    speech = [1] * 22  # no pause: the rounds type, never hand over
    if ends == "bare_wake":
        early.words, speech = [W, ("go", 1.0, 1.2)], None  # typed at its pause, never sent: too short a command
    if ends in ("error", "quit"):
        typed = early.sky.type_draft

        def type_draft(text):
            if len(drafts(early)) == 1 and ends == "error":
                raise RuntimeError("Skydive's composer didn't have keyboard focus")
            typed(text)
            early.ctl._down = early.ctl._down or ends == "quit"  # the menu's Quit, from another thread
        early.sky.type_draft = type_draft
    early.go(said, *follow, n=21, speech=speech, after=[0] * 3 + [1] * 10 + [0] * 10)
    n = names(early.sky)
    last = drafts(early)[-1]
    assert last == {"bare_wake": "go", "error": "open", "quit": "open"}.get(ends, "open Safari and go")
    assert sent(early) == []
    assert n.index("clear_draft", n.index("type_draft")) > n.index("type_draft")  # cleared after the typing
    assert [e["chars"] for e in early.events() if e["event"] == "voice_cleared_draft"] == [len(last)]
    if ends == "bare_wake":
        assert n[n.index("clear_draft", 5):][:3] == ["clear_draft", "unmute", "chime"]
        assert early.events()[-1]["event"] == "command" and not early.sky.mic
        return
    assert "unmute" not in n and early.chimes == [] and not early.sky.mic
    if ends == "quit":
        assert ended(early) == [] and early.ctl.active
    else:
        assert ended(early)[-1]["end_reason"] == ends


@pytest.mark.parametrize("speech, last", [([0] * 3 + [1] * 10 + [0] * 10, "command"), ([0] * 60, "session_end")])
def test_s1_a_bare_wake_listens_on_until_the_end_of_speech(early, speech, last):
    """A pause after the wake word longer than the capture waits: Skydive, unmuted at the end, heard the chime and
    listens for the command, as after voice mode's chime; muted at the end of speech, or ended if none comes."""
    early.words = [W]
    early.go("Computah", "open Safari", after=speech)
    assert sent(early) == drafts(early) == [] and names(early.sky)[5:8] == ["unmute", "chime", "ensure_typing"]
    assert not early.sky.mic
    ev = early.events()
    assert ev[-1]["event"] == last and (last != "command" or ev[-1]["delivery"] == "early_voice")


def test_s1c_a_bare_wake_over_before_step_3_unmutes_chimes_and_listens(early):
    early.go("Computah", "open Safari", ready=99, n=10, after=[0] * 3 + [1] * 10 + [0] * 10)
    assert prefixes(early) == [] and names(early.sky) == OPENED + ["unmute", "chime", "ensure_typing"]
    assert early.events()[-1]["event"] == "command" and not early.sky.mic


def helper_fails(*a):
    raise RuntimeError("keyboard helper: ERR unsupported_char 0x7f")


def ax_fails(*a):
    raise RuntimeError("AX error -25204")


@pytest.mark.parametrize("fail, step", [("no_composer", "ensure_composer"), ("not_listening", "ensure_voice"),
                                        ("mute_error", "mute"), ("not_typed", "type_draft"),
                                        ("no_return", "return"), ("unexpected", "prefix"), ("no_unmute", "unmute")])
def test_s1_every_failure_mutes_and_ends(early, fail, step):
    if fail == "no_composer":
        early.sky.ensure_composer = lambda: False
    early.listens = fail != "not_listening"
    if fail == "mute_error":  # an AX error, not a Mute that isn't there (that's S1b)
        early.sky.mute = ax_fails
    if fail == "not_typed":
        early.sky.type_draft = helper_fails
    if fail == "no_return":
        early.sky.submit_draft = lambda text, ready: False
    if fail == "unexpected":
        early.stt.timed_words = lambda audio: 1 / 0
    early.unmutes = "none" if fail == "no_unmute" else "unmute"
    early.go(ONE_BREATH)
    cleanup = ["clear_draft"] if fail in ("not_typed", "no_return") else []
    expected = (["end_session"] if fail == "no_composer"
                else ["ensure_typing", *cleanup, "end_session", "failsafe"])
    assert names(early.sky)[-len(expected):] == expected
    assert not early.sky.mic
    errors = [e for e in early.events() if e["event"] == "skydive_error"]
    assert [e["step"] for e in errors] == [step] and ended(early)[-1]["end_reason"] == "error"
    assert "send_command" not in names(early.sky) and early.stt.texts == []  # no second delivery
    assert early.chimes == [] and (fail == "no_unmute" or "unmute" not in names(early.sky))
    if fail == "no_return":
        assert early_fields(early, "prefix_words", "return_ok") == {"prefix_words": 6, "return_ok": False}


@pytest.mark.parametrize("gate", ["off", "whisper", "no_helper", "busy"])
def test_s1_is_ignored_unless_every_gate_passes(early, monkeypatch, gate):
    """Any gate failing: today's path, untouched (no S1 state is even made)."""
    monkeypatch.setattr(m, "_Early", lambda: pytest.fail("S1 ran"))
    monkeypatch.setattr(m, "record_utterance", lambda *a: BLOCK)
    monkeypatch.setattr(m, "Live", FakeLive)
    early.cfg.skydive.start_while_talking = gate != "off"
    early.stt.backend = "whisper" if gate == "whisper" else "parakeet"
    early.helper = None if gate == "no_helper" else "OK ready"
    early.sky.working = gate == "busy"
    early.run(["Computah, open Safari", "open Safari"], VOICE_SPEECH)
    events = [e["event"] for e in early.events()]
    if gate in ("off", "whisper"):  # today's one breath with the helper: typed
        assert names(early.sky) == ["open", "ensure_typing", "send_command"] and early.pings == [m.HELPER_PING_S]
    if gate == "no_helper":  # today's one breath without it: say it again after the chime (pinged twice: the gate)
        assert names(early.sky)[:5] == LISTENED and early.pings == [m.HELPER_PING_S] * 2
    if gate == "busy":  # today's busy path: Skydive (hidden) couldn't listen, the spoken command is dropped
        assert events == ["wake", "busy_listen", "busy_dropped"] and early.pings == []
    assert "early_voice" not in events and not {"send_prefix", "type_draft", "mute", "unmute"} & set(names(early.sky))


@pytest.mark.parametrize("via, unmuted", [("unmute", True),
                                          ("speak", True),  # after Return the panel shows Speak, not Unmute
                                          ("none", False)])  # neither within the waits: the error end
def test_s1c_the_unmute_presses_unmute_else_speak_and_logs_which(early, via, unmuted):
    early.unmutes = via
    early.go(ONE_BREATH)
    n = names(early.sky)
    assert n[n.index("unmute") - 1] == "submit_draft"
    assert len(early.chimes) == unmuted  # the chime only once Skydive hears
    if unmuted:
        assert early.events()[-1]["event"] == "command" and early.ctl.mute_at is not None
        finish_pause(early)
    else:
        assert [e["step"] for e in early.events() if e["event"] == "skydive_error"] == ["unmute"]
        assert ended(early)[-1]["end_reason"] == "error" and not early.sky.mic
    assert early_fields(early, "unmute_via", "unmuted") == {"unmute_via": via, "unmuted": unmuted}


@pytest.mark.parametrize("comes", ["wake", "session_end"])
def test_s1c_a_new_wake_or_the_sessions_end_mutes_at_once_mid_delay(early, comes):
    early.go(ONE_BREATH)
    seen = len(early.sky.calls)
    early.clock.t += 0.1  # 0.2 s of END_MUTE_S left
    if comes == "wake":
        EarlyLive.heard = {}
        early.say("Hello there")
    else:
        early.ctl.shutdown()
    assert names(early.sky)[seen] == "ensure_typing" and early.ctl.mute_at is None
    assert not early.ctl.voice_window and not early.sky.mic
    if comes == "session_end":
        assert names(early.sky)[seen:] == ["ensure_typing", "end_session"]


# S1d point 7: a first word of up to 2 letters is typed (never S1c's short_command rule); alone, it is never sent:
# the final parse decides (a bare wake)
def test_s1d_a_first_word_of_2_letters_is_kept(early):
    early.words = [W, ("go", 1.0, 1.2), ("to", 1.5, 1.6), ("reddit", 1.7, 2.0)]
    early.go("Computah, go to reddit")
    assert drafts(early) == ["go", "go to", "go to reddit"] and sent(early) == ["go to reddit"]
    finish_pause(early)
    assert early_fields(early, "prefix_words", "handover") == {"prefix_words": 3, "handover": "pause"}
    handed_over_in_order(early)


def test_s1d_a_lone_short_word_is_a_bare_wake_never_sent(early):
    early.words = [W, ("a", 1.0, 1.1)]
    early.go("Computah, a", after=[0] * 60)
    assert drafts(early) == ["a"] and sent(early) == []
    assert untyped(early)[5:8] == ["clear_draft", "unmute", "chime"]  # cleared, then it listens: S1c's bare wake
    assert ended(early)[-1]["end_reason"] == "no_speech"


# --- S1e: the mute waits through a slow voice connection; stage timings

def test_s1e_a_slow_connection_is_waited_through_then_muted_not_s1b(early):
    """Skydive connects for 4 s after ensure_voice (not capturing): the mute waits on the pool, then the rounds type
    everything said meanwhile; the handover as ever."""
    early.words, early.connect = PAUSED, 4.0
    early.go(ONE_BREATH, n=70)
    assert sent(early) == [ONE_BREATH[10:]] and "send_prefix" not in names(early.sky)
    handed_over_in_order(early)
    finish_pause(early)
    assert early_fields(early, "mute_fail", "mute_failed", "connect_s", "mute_s", "handover") == {
        "mute_fail": None, "mute_failed": False, "connect_s": 4.0, "mute_s": 4.0, "handover": "pause"}


@pytest.mark.parametrize("fail, connect", [("no_button", 8.0),  # still connecting at the 8 s cap
                                           ("no_confirm", 0.0)])  # pressed, Unmute never showed
def test_s1e_a_mute_that_still_fails_logs_why_and_runs_s1b(s1b, fail, connect):
    s1b.mutes, s1b.connect = fail, connect
    s1b.go(ONE_BREATH, n=30)
    assert not {"type_draft", "send_prefix", "unmute"} & set(names(s1b.sky))  # S1b by voice: nothing typed
    finish_pause(s1b)
    assert early_fields(s1b, "mute_fail", "mute_failed", "connect_s", "mute_s", "handover", "fallback") == {
        "mute_fail": fail, "mute_failed": True, "connect_s": connect, "mute_s": None, "handover": None,
        "fallback": "voice"}


@pytest.mark.parametrize("comes", ["stop", "false_trigger", "error", "quit"])
def test_s1e_a_cancel_mid_connect_ends_the_mute_wait_at_once_and_types_nothing(early, comes):
    """Skydive never stops connecting. A final stop phrase or false trigger (_early_finish), an error (the final
    transcription raising) or a quit (1 s into the wait): the wait ends at once (no 8 s), nothing is typed or
    unmuted, no S1b; the existing end path closes the voice (ensure_typing)."""
    early.connect = 99
    early.sky.visible = True  # test post-confirm cancel mid-connect (pre-confirm cancel is tested by item 9)
    said = {"stop": "Computah, stop", "false_trigger": "Hello there"}.get(comes, ONE_BREATH)
    if comes == "error":
        early.stt.transcribe = lambda audio: 1 / 0
    if comes == "quit":
        fake = early.sky.mute

        def mute(cancelled):
            t0 = early.clock.t
            return fake(lambda: setattr(early.ctl, "_down", early.clock.t - t0 >= 1.0) or cancelled())
        early.sky.mute = mute
    if comes == "error":
        with pytest.raises(ZeroDivisionError):
            early.go(said, ready=99)
    else:
        early.go(said, ready=12 if comes == "quit" else 99)  # 99: the job waits for _early_finish's cancel
    n = names(early.sky)
    assert not {"type_draft", "send_prefix", "submit_draft", "unmute"} & set(n)
    assert "ensure_typing" in n and not early.sky.mic and early.chimes == []
    if comes == "quit":
        assert n[:4] == OPENED[1:] and early.e.step == "mute"
        assert not early.e.mute_failed and early.e.connect_s == pytest.approx(1.0, abs=0.06)
        assert ended(early) == []  # shutdown ends it
    else:  # A1 #5: cancelled before ensure_voice -> never pressed ensure_voice or mute
        assert "ensure_voice" not in n and "mute" not in n
        if comes in ("stop", "false_trigger"):
            assert ended(early)[-1]["end_reason"] == comes


def test_s1e_the_mute_wait_runs_on_the_pool_thread_and_ends_mid_wait_on_cancel(env):
    """Real threads: the open runs on Controller.pool ("skydive_0"); the mute wait there ends within a poll of
    _early_finish setting e.cancel. Nothing after the mute runs."""
    waiting, seen = threading.Event(), []

    def mute(cancelled):
        seen.append(threading.current_thread().name)
        waiting.set()
        while not cancelled():
            time.sleep(0.01)
        return "cancelled", 0.5, 0
    env.sky.mute = mute
    e = m._Early()
    e.t_confirm = env.clock()
    job = env.ctl.pool.submit(env.ctl._early_open, e, None)
    assert waiting.wait(2) and not job.done()
    e.cancel = True
    assert job.result(timeout=1) is None
    assert seen == ["skydive_0"] and e.t_muted is None and e.connect_s == 0.5 and e.mute_fail is None
    assert "type_draft" not in names(env.sky) and "capturing" not in names(env.sky)


def test_s1e_logs_the_stage_timings_from_the_kws_trigger(early):
    """confirm_s: the KWS trigger to the stream's confirmation (block 5: 0.4 s); open_s: to the panel up (the pool
    from block 15, the open 0.2 s); voice_s: to ensure_voice True (0.3 s); mute_s: to the mute (1.5 s connecting)."""
    early.late, early.connect = 0.3, 1.5
    early.sky.open = lambda cancelled=None: early.sky.calls.append(("open",)) or setattr(early.clock, "t", early.clock.t + 0.2)
    early.go(ONE_BREATH, ready=15, n=50)
    finish_pause(early)
    assert early_fields(early, "confirm_s", "open_s", "open_wait_s", "voice_s", "mic_on_s", "connect_s", "mute_s",
                        "first_box_s", "early_open") == {
        "confirm_s": 0.4, "open_s": 1.9, "open_wait_s": 1.3, "voice_s": 0.3, "mic_on_s": 1.8,
        "connect_s": 1.5, "mute_s": 1.5, "first_box_s": None, "early_open": True}  # box off


# --- S1f items 10-13 (A1's re-check of 4c7151d)

def real_field(early, monkeypatch):
    """The real skydive type_draft / submit_draft / send_prefix / clear_draft on a fake Instructions field: box
    text (readable False: AXValue unreadable), busy, stuck (an AX write is accepted but changes nothing and the value
    turns unreadable); keys typed into the box; keys: the named keys pressed."""
    box, keys = {"text": "", "busy": False, "readable": True, "stuck": False}, []
    field = (1, {"Role": "AXTextArea", "Description": "Instructions"}, "field")

    def set_value(el, v):
        if box["stuck"]:
            box["readable"] = False
        else:
            box["text"] = v
        return 0

    def key(k):
        keys.append(k)
        box["text"] = "" if k == "return" else box["text"][:-1] if k == "backspace" else box["text"]
    for name, value in [("_ax_rows", lambda: [field]), ("_ax_set_value", set_value),
                        ("_ax_attr", lambda el, name: box["text"] if box["readable"] else None),
                        ("_busy", lambda rows: box["busy"]), ("is_visible", lambda: True),
                        ("keyboard_owner", lambda: "skydive"), ("_frontmost_pid", lambda: 1),
                        ("focus_composer", lambda: True), ("_wait", lambda pred, timeout_s, step_s=0.1: pred()),
                        ("_owned", None), ("_writing", None), ("_draft_front", None)]:
        monkeypatch.setattr(skydive, name, value, raising=False)
    monkeypatch.setattr(keyboard, "type_text", lambda t: box.update(text=box["text"] + t))
    monkeypatch.setattr(keyboard, "key", key)
    for name in ("type_draft", "submit_draft", "send_prefix", "clear_draft"):
        setattr(early.sky, name, getattr(skydive, name))
    return box, keys


@pytest.mark.parametrize("case", ["first_write_refused", "unreadable_field", "revision_refused",
                                  "foreign_replacement", "shortened", "unreadable_after_clear"])
def test_s1f_cleanup_clears_only_the_verified_owned_value(early, monkeypatch, case):
    """Item 10 (A1 #1, #3, #4), A1's event orders through the real skydive calls:
    - first_write_refused: after the opening clear the user types the start of the draft and busy blocks the first
      write (zero keys): the old cleanup erased the user's text. Nothing was owned: it stays.
    - unreadable_field: the same with AXValue unreadable: it read as "" and passed every prefix. Unknown: no clear.
    - revision_refused: "often" landed, the revision "open Safari" is blocked by busy: the old prefix guard left
      "often" behind. The last verified value is still owned: cleared.
    - foreign_replacement: between rounds the user replaced the field: the old retype erased it and Return sent the
      new decode. Not Parachute's: no keys over it, no Return; it stays.
    - shortened: the user shortened the typed draft before the pause's Return: refused, and the old cleanup erased
      the edit. Only an exact match with the owned value is cleared: it stays.
    - unreadable_after_clear: a bare wake's clear is accepted by AX but leaves the draft, then AXValue is
      unreadable: the old wait read "" and unmuted and chimed over it. Removal needs a read of "": no follow-up."""
    box, keys = real_field(early, monkeypatch)
    said, after = ONE_BREATH, None
    if case in ("first_write_refused", "unreadable_field"):
        mute = early.sky.mute

        def user_then_busy(cancelled):  # after the opening clear (and ensure_voice), before the first round
            box.update(text="open" if case == "first_write_refused" else "my note", busy=True,
                       readable=case == "first_write_refused")
            return mute(cancelled)
        early.sky.mute = user_then_busy
    elif case == "revision_refused":
        early.words, said = lambda s: [W, ("often" if s < 1.65 else "open", 0.7, 0.9), ("Safari", 0.95, 1.3)], \
            "Computah, open Safari"
        after = lambda: box.update(busy=True)  # noqa: E731
    elif case == "foreign_replacement":
        after = lambda: box.update(text="hello")  # noqa: E731
    elif case == "shortened":
        early.words = PAUSED
        monkeypatch.setattr(skydive, "is_visible", lambda: box["text"] != "open Safari" or
                            not box.update(text="open Saf"))  # the first read of submit_draft
    else:
        early.words, said = [W, ("a", 1.0, 1.1)], "Computah, a"
        after = lambda: box.update(stuck=True)  # noqa: E731
    if after:
        typed = early.sky.type_draft

        def type_draft(text):
            typed(text)
            if not box.get("done"):
                box["done"] = True
                after()
        early.sky.type_draft = type_draft
    early.go(said, after=[0] * 60)
    assert "return" not in keys and not early.chimes and "unmute" not in names(early.sky) and not early.sky.mic
    assert box["text"] == {"first_write_refused": "open", "unreadable_field": "my note", "revision_refused": "",
                           "foreign_replacement": "hello", "shortened": "open Saf",
                           "unreadable_after_clear": "a"}[case]
    assert ended(early)[-1]["end_reason"] == "error"


def test_s1f_dry_run_never_prints_a_drafts_words_on_cleanup(early, capsys):
    """Item 11 (A1 #2): the rounds drafted words (simulated), the final parse rejected the wake, and the cleanup's
    clear_draft printed its argument: the words. Both clears (the opening one and the cleanup) print no words."""
    dry = m.DryRun()
    early.sky.type_draft, early.sky.clear_draft = dry.type_draft, dry.clear_draft
    early.words = [W, ("open", 0.7, 0.9), ("Safari", 0.95, 1.3)]
    early.go("Hello there", n=15)  # over 0.2 s after the last word: no pause, nothing sent
    out = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[dry-run]")]
    assert sum("clear_draft" in line for line in out) == 2 and any("type_draft" in line for line in out)
    assert not any(word in line for line in out for word in ("open", "Safari"))


@pytest.mark.parametrize("fail", ["no_button", "no_confirm"])
@pytest.mark.parametrize("after", ["muted", "connecting", "unknown"])
def test_s1f_a_failed_mute_reads_the_panel_once_more_before_the_fallback(early, fail, after):
    """Item 12 (A1 #6): mute() ended no_button (still connecting at the cap) or no_confirm (Mute took, its
    confirmation late). One more read: muted after all → the normal S1 path (rounds, handover); listening → the
    voice fallback (test_s1b_*); still connecting or unknown → no chime, muted at once, nothing typed, ended (error)
    with VOICE_REPEAT on the menu. mute_fail kept."""
    early.mutes, early.after, early.words = fail, after, PAUSED
    early.go(ONE_BREATH)
    if after == "muted":
        handed_over_in_order(early)
        finish_pause(early)
        assert early_fields(early, "mute_fail", "mute_failed", "fallback", "handover") == {
            "mute_fail": fail, "mute_failed": False, "fallback": None, "handover": "pause"}
    else:
        assert not early.chimes and not early.sky.mic
        assert not {"type_draft", "send_prefix", "submit_draft", "unmute"} & set(names(early.sky))
        assert early.ctl.last_error == m.VOICE_REPEAT and ended(early)[-1]["end_reason"] == "error"
        assert early_fields(early, "mute_fail", "mute_failed", "fallback") == {
            "mute_fail": fail, "mute_failed": False, "fallback": None}


def test_s1f_the_end_at_the_chime_helper_vetoes_the_chime_and_mutes(early):
    """Item 13 (A1 #7): the unmute's checks passed; the utterance ended at entry to the chime helper, which read
    only a quit: it chimed and finish put the mute off with Skydive listening. Now the helper reads the pause's
    cancel where it commits to playing: no chime, muted at once, unmuted false, no deferred mute."""
    early.words, chime = PAUSED, early.ctl._early_chime
    early.ctl._early_chime = lambda e, *a, **k: (early.e.stop.set(), chime(e, *a, **k))[1]
    early.go(ONE_BREATH)
    assert sent(early) == ["open Safari"] and not early.chimes and not early.sky.mic
    assert early.ctl.mute_at is None and early.ctl._pending_early is None
    assert early_fields(early, "unmuted", "handover") == {"unmuted": False, "handover": "pause"}


# --- S1f (0.4e live, 23:44): a failed mute never ends the session; the keyboard owner's "unknown"; Mute pressed again

@pytest.mark.parametrize("fail", ["no_button", "no_confirm"])
def test_s1f_a_failed_mute_never_ends_the_session_with_an_error(s1b, monkeypatch, fail):
    """0.4e: no_confirm, S1b typed the command, submit_draft refused the Return (owner unknown) and _end("error")
    dismissed Skydive, which was listening and had heard the command. S1b now types nothing, so a failed mute never
    errors or ends the session: Skydive keeps listening and gets the command by voice. The typing calls here refuse
    as live; none is made."""
    ends = []
    monkeypatch.setattr(s1b.ctl, "_end", ends.append)
    s1b.sky.type_draft = s1b.sky.submit_draft = s1b.sky.send_prefix = helper_fails
    s1b.mutes = fail
    s1b.go(ONE_BREATH, n=30)
    finish_pause(s1b)
    assert ends == [] and "skydive_error" not in [e["event"] for e in s1b.events()] and not s1b.sky.mic
    assert s1b.events()[-1]["event"] == "early_voice" and s1b.events()[-2]["event"] == "command"


def test_s1f_a_refused_return_logs_why_as_fixed_words(early, monkeypatch):
    """The pause's Return through the real submit_draft: AX can't tell who has the keyboard (unknown on every
    re-read) and the frontmost app isn't the one at the draft's first char: no Return; skydive_error carries owner
    and frontmost_changed (fixed words), never the text."""
    early.words = PAUSED
    keys = real_return(early, monkeypatch, lambda: drafts(early)[-1])
    monkeypatch.setattr(skydive, "keyboard_owner", lambda: "unknown")
    monkeypatch.setattr(skydive, "_draft_front", 7, raising=False)  # the frontmost pid at the first char's proof
    monkeypatch.setattr(skydive, "_frontmost_pid", lambda: 8, raising=False)  # the user switched apps since
    early.go(ONE_BREATH)
    err = [e for e in early.events() if e["event"] == "skydive_error"]
    assert not keys and len(err) == 1 and (err[0]["step"], err[0]["owner"], err[0]["frontmost_changed"]) == (
        "return", "unknown", True)
    assert "Safari" not in json.dumps(err[0]) and ended(early)[-1]["end_reason"] == "error"


def test_s1f_logs_how_many_mute_presses_it_took(early):
    early.words, early.presses = PAUSED, 2  # the first press ignored, the second worked (skydive.mute)
    early.go(ONE_BREATH)
    finish_pause(early)
    assert early_fields(early, "mute_presses", "mute_fail") == {"mute_presses": 2, "mute_fail": None}


# --- S1b, only when the mute still fails (mute_failed): nothing typed; Skydive, listening anyway, hears the rest by
# voice (as busy_listen does). The words said before its capture may be missed.

@pytest.mark.parametrize("ends, said", [("command", ONE_BREATH), ("stop", "Computah, stop"),
                                        ("false_trigger", "Hello there"), ("bare_wake", "Computah")])
def test_s1b_a_failed_mute_types_nothing_and_skydive_hears_the_rest_by_voice(s1b, ends, said):
    """A1 (5ad5962) #1: the old cutoff job typed the prefix and pressed Return mid-capture, even when the final parse
    then said stop or false trigger. Now nothing is typed, decoded or sent, ever: the chime once the mute failed
    (Skydive listens), a command muted END_MUTE_S after the end of speech as after an unmute, early_voice logged
    then, with fallback "voice"; a stop phrase or false trigger muted at once; a bare wake listens on."""
    if ends == "bare_wake":
        s1b.words = [W]
    s1b.go(said, n=30, after=[0] * 60)
    n = names(s1b.sky)
    assert not {"type_draft", "send_prefix", "submit_draft", "unmute"} & set(n) and s1b.cuts == []
    assert n[:6] == OPENED + ["chime"] and s1b.chimes == [0.0]
    if ends == "command":
        assert s1b.sky.mic and s1b.ctl.mute_at == pytest.approx(s1b.ctl.heard_at + m.END_MUTE_S)
        finish_pause(s1b)
    assert not s1b.sky.mic
    if ends in ("stop", "false_trigger"):
        assert ended(s1b)[-1]["end_reason"] == ends
    assert early_fields(s1b, "fallback", "mute_fail", "mute_failed", "prefix_words", "return_ok", "handover") == {
        "fallback": "voice", "mute_fail": "no_button", "mute_failed": True, "prefix_words": 0, "return_ok": False,
        "handover": None}


def test_s1b_a_failed_transcription_after_a_failed_mute_types_nothing(s1b):
    """A1 (5ad5962) #2: the final transcription raised with the old cutoff job pending: it typed and pressed Return
    around the cleanup. There's no such job now: nothing typed, Skydive muted."""
    s1b.stt.transcribe = lambda audio: 1 / 0
    with pytest.raises(ZeroDivisionError):
        s1b.go(ONE_BREATH, n=30)
    assert not sent(s1b) and not drafts(s1b) and not s1b.sky.mic


def test_s1b_the_voice_mute_is_never_put_off(voice):
    """delivery=voice (no S1): muted the moment the VAD hears the end of speech, as before."""
    voice.run(["Computah", "open Safari"], VOICE_SPEECH)
    end = 5 + 10 + int(voice.cfg.capture.end_silence_s * 10)
    assert voice.sky.calls[-1] == ("ensure_typing", len(QUIET) + end) and voice.ctl.mute_at is None


def test_s1b_the_voice_chime_is_unchanged(voice):
    """delivery=voice (no S1): the chime right after ensure_voice, before any speech is read; no capture poll."""
    voice.sky.capturing = lambda: pytest.fail("the Voice path read the capture signal")
    voice.run(["Computah", "open Safari"], VOICE_SPEECH)
    assert names(voice.sky)[:5] == LISTENED and names(voice.sky)[5] == "ensure_typing"


# --- P5: the panel left on screen is hidden again, off the audio loop, then by Skydive's menu bar icon

UP = {"busy": False, "on_screen": True, "ax_hidden": True}
GONE = {"busy": False, "on_screen": False, "ax_hidden": True}
BUSY = {"busy": True, "on_screen": True, "ax_hidden": True}


class SyncPool:
    """The hider, run in line: each try's result is ready at the next poll."""

    def submit(self, fn, *args):
        from concurrent.futures import Future
        f = Future()
        f.set_result(fn(*args))
        return f


def left_up(env, *results):
    """A session that "Computah, stop" ends with the panel still on screen (end_session: visible_idle); each try
    (hide_again, on the hider) returns the next of results."""
    env.sky.end_step = "visible_idle"
    env.sky.last_hide = {"keyboard": "other", "hide_steps": ["app_hide"], "on_screen_after": True,
                         "ax_hidden_after": True}
    env.tries, script = [], list(results)
    env.sky.hide_again = lambda cancel=None, icon=False: env.tries.append("icon" if icon else "retry") or script.pop(0)
    env.ctl.hider, env.ctl.active = SyncPool(), True
    env.say("Computah stop")
    assert ended(env) == [] and env.ctl.hiding is not None  # logged once the hide settles


def test_session_end_carries_the_hide_diagnostics(env):
    env.sky.last_hide = {"keyboard": "skydive", "hide_steps": ["ctrl_space"], "on_screen_after": False,
                         "ax_hidden_after": False}
    env.ctl.active = True
    env.say("Computah stop")
    end = ended(env)[-1]
    assert {k: end[k] for k in ("end_step", "keyboard", "hide_steps", "hide_retries", "on_screen_after",
                                "ax_hidden_after")} == {"end_step": "minimize", "keyboard": "skydive",
                                                        "hide_steps": ["ctrl_space"], "hide_retries": 0,
                                                        "on_screen_after": False, "ax_hidden_after": False}
    assert "hide_stopped" not in end and env.ctl.hiding is None


def test_the_first_retry_hides_it_minimize_with_no_icon(env):
    left_up(env, GONE)
    poll(env, 4)
    end = ended(env)
    assert len(end) == 1 and env.tries == ["retry"] and env.ctl.hiding is None
    assert {k: end[0][k] for k in ("end_reason", "end_step", "hide_steps", "hide_retries", "on_screen_after")} == {
        "end_reason": "stop", "end_step": "minimize", "hide_steps": ["app_hide", "retry"], "hide_retries": 1,
        "on_screen_after": False}


def test_retries_for_6_s_then_the_icon_hides_it(env):
    left_up(env, *[UP] * 5, GONE)
    poll(env, 10)
    end = ended(env)[-1]
    assert env.tries == ["retry"] * 5 + ["icon"]  # one a second; with real 1.5 s waits, fewer fit in the 6 s
    assert (end["end_step"], end["hide_retries"], end["hide_steps"][-1]) == ("minimize", 5, "status_item")


def test_when_the_retries_and_the_icon_all_fail_it_is_left_up_never_quit(env):
    left_up(env, *[UP] * 6)
    poll(env, 12)
    end = ended(env)
    assert len(end) == 1 and env.tries == ["retry"] * 5 + ["icon"]
    assert (end[0]["end_step"], end[0]["on_screen_after"], end[0]["ax_hidden_after"]) == ("visible_idle", True, True)
    assert names(env.sky).count("end_session") == 1 and "quit" not in names(env.sky)


def test_skydive_busy_mid_retry_stops_the_tries(env):
    left_up(env, UP, BUSY, GONE)
    poll(env, 8)
    end = ended(env)
    assert env.tries == ["retry", "retry"] and len(end) == 1
    assert (end[0]["end_step"], end[0]["hide_stopped"], end[0]["hide_retries"]) == ("visible_idle", "busy", 2)


def test_a_wake_word_mid_retry_cancels_it_and_the_new_session_is_undisturbed(env):
    """The try in flight (on the real worker thread) ends on the cancel; nothing is pressed after the wake word."""
    from concurrent.futures import ThreadPoolExecutor
    left_up(env)
    running = threading.Event()

    def hide_again(cancel=None, icon=False):
        env.tries.append("retry")
        running.set()
        while not cancel.is_set():  # its 1.5 s check, as hide_again's waits do
            time.sleep(0.01)
        return {"cancelled": True}
    env.sky.hide_again, env.ctl.hider = hide_again, ThreadPoolExecutor(1)
    poll(env)
    assert running.wait(5)
    env.sky.calls.clear()
    env.say("Computah, open Safari")
    assert env.sky.calls == [("open",), ("ensure_typing",), ("send_command", "open Safari")]
    assert [e["event"] for e in env.events()][-3:] == ["session_end", "wake", "command"]
    assert ended(env)[-1]["hide_stopped"] == "wake" and env.ctl.hiding is None
    poll(env, 5)  # under idle_timeout_s: the new session's own end would start its own tries
    assert env.tries == ["retry"] and len(ended(env)) == 1


def test_quitting_parachute_mid_retry_cancels_and_logs_the_end(env):
    left_up(env, UP, UP)
    poll(env)
    env.ctl.shutdown()
    end = ended(env)
    assert len(end) == 1 and end[0]["hide_stopped"] == "exit" and end[0]["hide_retries"] == 1
    assert env.ctl.hiding is None and env.tries == ["retry"]


def test_stop_reaches_a_panel_on_screen_that_ax_calls_hidden(env):
    env.sky.on_screen = True  # app-hidden, yet up: is_visible() is False
    env.say("Computah stop")
    assert names(env.sky) == ["stop_task", "end_session"] and "stop_ignored" not in [e["event"] for e in env.events()]


def gated(cancel, presses, n, during=None):
    """A try's n presses, each behind skydive's own gate (as _hide and the icon press are); during(i): in press i."""
    for i in range(n):
        with skydive._unless(cancel) as go:
            if not go:
                return {"cancelled": True}
            presses.append(i)
            if during:
                during(i)
    return UP


def test_a_wake_word_while_a_press_is_in_flight_waits_for_it_then_nothing_more_is_pressed(env):
    from concurrent.futures import ThreadPoolExecutor
    left_up(env)
    order, in_flight, release = [], threading.Event(), threading.Event()

    def pressing(i):
        in_flight.set()
        release.wait(5)
        order.append(f"press {i} returned")
    env.sky.hide_again = lambda cancel=None, icon=False: gated(cancel, env.tries, 2, pressing)
    env.ctl.hider = hider = ThreadPoolExecutor(1)
    env.sky.open = lambda: order.append("open") or env.sky.calls.append(("open",))
    poll(env)
    assert in_flight.wait(5)
    threading.Timer(0.2, release.set).start()  # the press returns 0.2 s into the wake word's cancel
    env.sky.calls.clear()
    env.say("Computah, open Safari")
    hider.shutdown(wait=True)
    assert env.tries == [0] and order == ["press 0 returned", "open"]  # the 2nd press never started
    assert env.sky.calls == [("open",), ("ensure_typing",), ("send_command", "open Safari")]
    assert ended(env)[-1]["hide_stopped"] == "wake" and [e["event"] for e in env.events()][-2:] == ["wake", "command"]


def test_a_wake_word_between_retries_leaves_zero_presses_after_it(env):
    left_up(env)
    env.sky.hide_again = lambda cancel=None, icon=False: gated(cancel, env.tries, 2)
    poll(env)  # one try (two presses) done; the next starts at the next poll
    assert env.tries == [0, 1] and env.ctl.hiding is not None
    env.say("Computah, open Safari")
    poll(env, 5)  # under idle_timeout_s: the new session is still on (its own end would start its own tries)
    assert env.tries == [0, 1] and ended(env)[-1]["hide_stopped"] == "wake" and len(ended(env)) == 1
    assert env.ctl.active and env.ctl.hiding is None


# --- K1: keep the speech model warm while idle ---

def warm_env(env):
    env.warms = []
    env.stt.last_used = env.clock()
    transcribe = env.stt.transcribe

    def tracked_transcribe(audio):
        env.stt.last_used = env.clock()
        return transcribe(audio)

    def warm():
        env.warms.append((threading.current_thread().name, env.clock()))
        env.stt.last_used = env.clock()

    env.stt.transcribe = tracked_transcribe
    env.stt.warm = warm
    return env


def test_keep_warm_runs_once_after_300_s_idle_on_stt_warm_thread(env):
    warm_env(env)
    caller = threading.current_thread().name
    poll(env, m.KEEP_WARM_S - 1)
    assert env.warms == [] and env.ctl.warm_job is None
    poll(env, 1)
    env.ctl.warm_job.result(timeout=2)
    assert len(env.warms) == 1
    thread_name, _ = env.warms[0]
    assert thread_name.startswith("stt-warm") and thread_name != caller
    poll(env, m.KEEP_WARM_S - 1)
    assert len(env.warms) == 1


@pytest.mark.parametrize("flag", ["active", "paused", "loading", "mute_at", "pending_early"])
def test_keep_warm_skips_when_active_paused_loading_or_early(env, flag):
    warm_env(env)
    if flag == "loading":
        env.ctl.loading = "Loading speech model…"
    elif flag == "mute_at":
        env.ctl.mute_at = env.clock() + m.KEEP_WARM_S + 10.0
    elif flag == "pending_early":
        env.ctl._pending_early = m._Early()
    elif flag == "active":
        env.ctl.active, env.sky.working = True, True
    else:
        setattr(env.ctl, flag, True)
    poll(env, m.KEEP_WARM_S)
    assert env.warms == [] and env.ctl.warm_job is None


def test_keep_warm_resets_after_a_command(env):
    warm_env(env)
    poll(env, 200)
    env.say("Computah, open Safari")
    env.ctl._end("done")
    poll(env, m.KEEP_WARM_S - 1)
    assert env.warms == [] and env.ctl.warm_job is None
    poll(env, 1)
    env.ctl.warm_job.result(timeout=2)
    assert len(env.warms) == 1


def test_keep_warm_starts_no_second_warm_while_one_is_in_flight(env):
    warm_env(env)
    started, release = threading.Event(), threading.Event()

    def slow_warm():
        env.warms.append((threading.current_thread().name, env.clock()))
        started.set()
        release.wait(5)
        env.stt.last_used = env.clock()

    env.stt.warm = slow_warm
    try:
        poll(env, m.KEEP_WARM_S)
        assert started.wait(2)
        job = env.ctl.warm_job
        poll(env, m.KEEP_WARM_S * 2)
        assert env.ctl.warm_job is job and len(env.warms) == 1
    finally:
        release.set()
        if env.ctl.warm_job is not None:
            env.ctl.warm_job.result(timeout=2)


def test_keep_warm_swallows_errors_and_debug_logs_type_only(env, capsys, debug_on):
    warm_env(env)

    def failing_warm():
        env.stt.last_used = env.clock()
        raise RuntimeError("secret transcript text")

    env.stt.warm = failing_warm
    poll(env, m.KEEP_WARM_S)
    env.ctl.warm_job.result(timeout=2)
    out = capsys.readouterr().out
    assert "debug: stt: keep-warm failed (RuntimeError)\n" in out
    assert "secret" not in out and env.events() == []


def test_shutdown_with_a_warm_in_flight_doesnt_hang(env):
    warm_env(env)
    started, release = threading.Event(), threading.Event()

    def blocked_warm():
        started.set()
        release.wait(5)

    env.stt.warm = blocked_warm
    try:
        poll(env, m.KEEP_WARM_S)
        assert started.wait(2)
        t0 = time.monotonic()
        env.ctl.shutdown()
        assert time.monotonic() - t0 < 1.0 and not env.ctl.warm_job.done()
    finally:
        release.set()
        if env.ctl.warm_job is not None:
            env.ctl.warm_job.result(timeout=2)


# --- S1f item 9: open Skydive at the KWS trigger (no ensure_voice until confirmation) ---

def _record_open_and_clear(env, on_open=None, on_clear=None):
    clears = []

    def fake_open(cancelled=None):
        env.sky.calls.append(("open",))
        env.sky.visible = True
        if on_open:
            on_open(cancelled)

    def fake_clear(owned=False):
        clears.append(owned)
        env.sky.calls.append(("clear_draft",))
        if on_clear:
            return on_clear(owned)
        held, env.sky.draft = env.sky.draft, 0
        return held

    env.sky.open = fake_open
    env.sky.clear_draft = fake_clear
    return clears


def _run_capture_with_early_pool(early, monkeypatch, texts, heard, run_at=0, n=30):
    EarlyLive.heard = heard
    said = early.words(99) if callable(early.words) else early.words
    flags = [i == 0 or any(a < (i + 1) / 10 and b > i / 10 for _, a, b in said) for i in range(n + 1)]
    early.snapshot = None

    def capture(mic, vad, end_silence_s, max_s, on_block=None):
        out, t0 = [], early.clock.t

        def due():
            while len(out) <= n and early.clock.t >= t0 + len(out) / 10 - 1e-6:
                idx = len(out)
                out.append(np.ones(1600, np.float32))
                on_block(out[-1], bool(flags[idx]))
                if idx == run_at:
                    early.ctl.pool.run()
                    early.snapshot = (list(early.sky.calls), early.e.opened, early.sky.mic)
            if len(out) > n:
                early.e.stop.set()
        early.cap = due
        while len(out) <= n:
            early.clock.t = max(early.clock.t, t0 + len(out) / 10)
            due()
            if len(out) > run_at:
                early.ctl.pool.run()
        early.cap = None
        return np.concatenate(out)
    monkeypatch.setattr(m, "record_utterance", capture)
    return early.run(list(texts), [])


def test_s1f_early_open_starts_at_kws_trigger_before_confirmation(early, monkeypatch):
    clears = _record_open_and_clear(early)
    early.late = 0.25
    _run_capture_with_early_pool(early, monkeypatch, [ONE_BREATH], {5: "Computah,"}, run_at=0)
    calls_at_block0, opened_at_block0, mic_at_block0 = early.snapshot
    assert opened_at_block0 is None and mic_at_block0 is False
    assert calls_at_block0 == [("open",), ("ensure_composer",), ("clear_draft",)]
    assert clears == [True]
    finish_pause(early)
    assert early_fields(early, "early_open", "open_s", "open_wait_s", "voice_s") == {
        "early_open": True, "open_s": 0.0, "open_wait_s": 0.0, "voice_s": 0.25}


def test_s1f_early_open_never_calls_ensure_voice_before_confirmation(early, monkeypatch):
    _record_open_and_clear(early)
    _run_capture_with_early_pool(early, monkeypatch, ["Hello there"], {3: "Hello", 6: "Hello there"}, run_at=0)
    assert "ensure_voice" not in names(early.sky) and not early.sky.mic
    assert early.snapshot[0] == [("open",), ("ensure_composer",), ("clear_draft",)]


@pytest.mark.parametrize("mode", ["mute_ok", "mute_fails_fallback", "both_fail"])
def test_s1f_early_open_mutes_at_once_if_panel_opens_listening(early, monkeypatch, mode):
    order = []

    def on_open(cancelled):
        order.append("open")
        early.sky.mic = True  # Skydive remembered voice mode

    clears = _record_open_and_clear(early, on_open=on_open, on_clear=lambda owned: order.append("clear") or 0)
    ensure_typing = early.sky.ensure_typing

    def tracked_ensure_typing():
        order.append("ensure_typing")
        if mode == "both_fail":
            early.sky.calls.append(("ensure_typing",))
            return False  # stays listening despite both mute and ensure_typing failing
        return ensure_typing()
    early.sky.ensure_typing = tracked_ensure_typing
    early.sky.quit = lambda: pytest.fail("pre-confirm early open must never quit Skydive")
    early.sky.failsafe = lambda: pytest.fail("pre-confirm early open must never call failsafe")
    early.mutes = True if mode == "mute_ok" else "no_button"
    _run_capture_with_early_pool(early, monkeypatch, ["Hello there"], {3: "Hello"}, run_at=0)
    assert "ensure_voice" not in names(early.sky)
    if mode == "both_fail":  # A1 #3: aborted before clearing draft; P5 ends at once
        assert clears == [] and "mute" in names(early.sky) and early.e.prep_failed and early.e.cancel
        ev = next(e for e in early.events() if e["event"] == "false_trigger")
        assert ev["mute_fail"] == "no_button" and ev["early_open"] is True and ev["early_open_wasted"] is True
        assert ended(early)[-1]["end_reason"] == "error"
    else:
        assert clears == [True] and order.index("open") < order.index("clear")
        assert "mute" in names(early.sky) and not early.sky.mic
        if mode == "mute_fails_fallback":
            assert "ensure_typing" in order


def test_s1f_early_open_false_trigger_hides_via_p5_and_logs_wasted(early, monkeypatch):
    _record_open_and_clear(early, on_open=lambda c: setattr(early.clock, "t", early.clock.t + 0.3))
    early.sky.end_step = "visible_idle"
    early.sky.last_hide = {"keyboard": "other", "hide_steps": ["app_hide"], "on_screen_after": True,
                           "ax_hidden_after": True}
    tries = []
    early.sky.hide_again = lambda cancel=None, icon=False: tries.append("retry") or GONE
    early.ctl.hider = SyncPool()
    early.sky.quit = lambda: pytest.fail("never quit Skydive")
    early.sky.failsafe = lambda: pytest.fail("never call failsafe")
    _run_capture_with_early_pool(early, monkeypatch, ["Hello there"], {3: "Hello"}, run_at=0)
    assert ("end_session", "minimize") in early.sky.calls
    assert not any(c == ("end_session", "minimize_verified") for c in early.sky.calls)
    poll(early, 4)
    assert tries == ["retry"] and ended(early)[-1]["end_step"] == "minimize"
    ft = next(e for e in early.events() if e["event"] == "false_trigger")
    assert (ft["early_open"], ft["early_open_wasted"], ft["open_s"]) == (True, True, 0.3)


@pytest.mark.parametrize("reason", ["false_trigger", "stop", "no_followup", "error"])
def test_s1f_early_open_pre_confirm_exits_hide_via_p5_never_quit_or_failsafe(early, monkeypatch, reason):
    def on_open(cancelled):
        if reason == "error":
            raise RuntimeError("open boom")
    _record_open_and_clear(early, on_open=on_open)
    early.sky.end_step = "visible_idle"
    tries = []
    early.sky.hide_again = lambda cancel=None, icon=False: tries.append("retry") or GONE
    early.ctl.hider = SyncPool()
    early.sky.quit = lambda: pytest.fail("never quit Skydive")
    early.sky.failsafe = lambda: pytest.fail("never call failsafe")
    if reason == "no_followup":
        monkeypatch.setattr(early.ctl, "_listen", lambda followup=False, live_wake=None, early=None: None)
        early.say()
    elif reason == "stop":
        _run_capture_with_early_pool(early, monkeypatch, ["Computah, stop"], {3: "Computah, stop"}, run_at=0)
    else:
        _run_capture_with_early_pool(early, monkeypatch, ["Hello there"], {3: "Hello"}, run_at=0)
    assert ("end_session", "minimize") in early.sky.calls
    assert "quit" not in names(early.sky) and "failsafe" not in names(early.sky)
    poll(early, 4)
    assert tries == ["retry"]
    ev_name = {"false_trigger": "false_trigger", "stop": "session_end", "no_followup": "no_followup",
               "error": "skydive_error"}[reason]
    ev = next(e for e in early.events() if e["event"] == ev_name)
    if reason != "stop":
        assert ev["early_open"] is True
    if reason in ("false_trigger", "no_followup"):
        assert ev["early_open_wasted"] is True
    else:
        assert next(e for e in early.events() if e["event"] == "session_end")["end_reason"] == reason


def test_s1f_confirmation_during_early_open_waits_then_calls_ensure_voice(early, monkeypatch):
    early.ctl.pool = ThreadPoolExecutor(1, thread_name_prefix="skydive")
    in_open, release = threading.Event(), threading.Event()
    clears = _record_open_and_clear(early, on_open=lambda c: (in_open.set(), release.wait(5),
                                                              setattr(early.clock, "t", early.clock.t + 0.6)))
    early.late = 0.2
    voice_started_while_blocked = []
    voice_done = threading.Event()
    ensure_voice = early.sky.ensure_voice

    def tracked_voice(cancelled=None):
        if not release.is_set():
            voice_started_while_blocked.append(True)
        ok = ensure_voice()
        voice_done.set()
        return ok
    early.sky.ensure_voice = tracked_voice
    EarlyLive.heard = {5: "Computah,"}

    def capture(mic, vad, end_silence_s, max_s, on_block=None):
        out = []
        for i in range(31):
            early.clock.t += 0.1 if i else 0.0
            out.append(np.ones(1600, np.float32))
            on_block(out[-1], True)
            if i == 0:
                assert in_open.wait(2)
            if i == 6:
                assert early.e.opened is not None and not voice_started_while_blocked
                release.set()
                assert voice_done.wait(2)
        early.e.stop.set()
        return np.concatenate(out)
    monkeypatch.setattr(m, "record_utterance", capture)
    try:
        early.run([ONE_BREATH], [])
    finally:
        release.set()
        early.ctl.pool.shutdown(wait=True)
    assert not voice_started_while_blocked and clears == [True]
    assert names(early.sky)[:5] == OPENED
    ev = early_fields(early, "early_open", "open_s", "open_wait_s", "voice_s")
    assert ev["early_open"] is True and ev["open_wait_s"] > 0 and ev["voice_s"] == 0.2


@pytest.mark.parametrize("gate", ["off", "whisper", "no_helper", "busy", "visible"])
def test_s1f_no_early_open_when_s1_off_or_visible(early, monkeypatch, gate):
    early.cfg.skydive.start_while_talking = gate != "off"
    early.stt.backend = "whisper" if gate == "whisper" else "parakeet"
    early.helper = None if gate == "no_helper" else "OK ready"
    early.sky.working = gate == "busy"
    early.sky.visible = gate == "visible"
    if gate == "visible":
        clears = _record_open_and_clear(early)
        early.go(ONE_BREATH)
        finish_pause(early)
        assert early.e.preparing is None and early.e.early_open is False and clears == [True]
        assert early_fields(early, "early_open", "open_wait_s") == {"early_open": False, "open_wait_s": None}
    else:
        monkeypatch.setattr(m, "record_utterance", lambda *a: BLOCK)
        monkeypatch.setattr(m, "Live", FakeLive)
        early.run(["Computah, open Safari", "open Safari"], VOICE_SPEECH)
        assert early.ctl.pool.jobs == []


def test_s1f_false_trigger_during_slow_open_cancels_within_one_step(early, monkeypatch):
    early.ctl.pool = ThreadPoolExecutor(1, thread_name_prefix="skydive")
    wait_calls, entered, end_utterance = [], threading.Event(), threading.Event()
    monkeypatch.setattr(skydive, "_check_accessibility", lambda: None)
    monkeypatch.setattr(skydive, "is_running", lambda: True)  # A1 #5: early open runs only when already running
    monkeypatch.setattr(skydive, "_app_hidden", lambda: True)
    monkeypatch.setattr(skydive, "_apps", lambda: [SimpleNamespace(unhide=lambda: None)])
    monkeypatch.setattr(skydive, "is_visible", lambda: False)
    monkeypatch.setattr(skydive, "_press", lambda *a: pytest.fail("cancelled open must not press Control+Space"))

    def fake_wait(pred, timeout_s, step_s=0.1):
        wait_calls.append(timeout_s)
        entered.set()
        end_utterance.wait(2)
        return pred()
    monkeypatch.setattr(skydive, "_wait", fake_wait)
    early.sky.open = skydive.open
    early.sky.end_step = "visible_idle"
    early.sky.hide_again = lambda cancel=None, icon=False: GONE
    early.ctl.hider = SyncPool()

    def capture(mic, vad, end_silence_s, max_s, on_block=None):
        assert entered.wait(2)
        threading.Timer(0.05, end_utterance.set).start()
        return BLOCK
    monkeypatch.setattr(m, "record_utterance", capture)
    try:
        early.run(["Hello there"], [])
    finally:
        end_utterance.set()
        early.ctl.pool.shutdown(wait=True)
    assert wait_calls == [1] and ("end_session", "minimize") in early.sky.calls


def test_s1f_early_open_clear_draft_passes_owned_true_and_keeps_unowned_text(early, monkeypatch):
    box, _ = real_field(early, monkeypatch)
    box["text"] = "user note"
    _run_capture_with_early_pool(early, monkeypatch, ["Hello there"], {3: "Hello"}, run_at=0)
    assert box["text"] == "user note"  # never cleared unowned text
    assert any(e["event"] == "voice_clear_failed" for e in early.events())


def test_s1f_early_open_ledger_fields_open_wait_and_voice_s(early, monkeypatch):
    # Case A: open finishes before confirm -> open_wait_s == 0.0, voice_s from t_confirm
    _record_open_and_clear(early, on_open=lambda c: setattr(early.clock, "t", early.clock.t + 0.1))
    early.late = 0.25
    _run_capture_with_early_pool(early, monkeypatch, [ONE_BREATH], {5: "Computah,"}, run_at=0)
    finish_pause(early)
    assert early_fields(early, "early_open", "open_s", "open_wait_s", "voice_s") == {
        "early_open": True, "open_s": 0.1, "open_wait_s": 0.0, "voice_s": 0.25}


# --- A1 0.4f recheck (#2, #3, #4, #5, #6b, #7) ---

def test_a1_2_final_command_without_live_confirmation_waits_for_open_and_stays_in_s1(early, monkeypatch):
    early.ctl.pool = ThreadPoolExecutor(1, thread_name_prefix="skydive")
    in_open, release = threading.Event(), threading.Event()
    order = []

    def on_open(cancelled):
        order.append("open_start")
        in_open.set()
        release.wait(2)
        order.append("open_done")

    clears = _record_open_and_clear(early, on_open=on_open)
    prefix = early.sky.send_prefix
    early.sky.send_prefix = lambda text, ready=None: order.append("send_prefix") or prefix(text, ready)
    early.sky.send_command = lambda *a: pytest.fail("ordinary send_command raced pending open")
    early.sky.quit = lambda: pytest.fail("never quit while open pending")
    early.sky.failsafe = lambda: pytest.fail("never failsafe while open pending")
    EarlyLive.heard = {}  # live stream produced NO accepted partial (22:36 incident)

    def capture(mic, vad, end_silence_s, max_s, on_block=None):
        assert in_open.wait(2)
        threading.Timer(0.05, release.set).start()  # open finishes after _listen returns
        return BLOCK
    monkeypatch.setattr(m, "record_utterance", capture)
    try:
        early.run(["Computah, open Safari"], [])
    finally:
        release.set()
        early.ctl.pool.shutdown(wait=True)
    assert order == ["open_start", "open_done", "send_prefix"] and clears == [True]
    assert "send_command" not in names(early.sky) and "ensure_voice" not in names(early.sky)
    assert early.events()[-1]["event"] == "command" and early.events()[-1]["delivery"] == "early_voice"


@pytest.mark.parametrize("composer", ["returns", "raises"])
def test_a1_3_both_mute_attempts_failing_aborts_open_and_vetoes_confirmation(early, monkeypatch, composer):
    def on_open(cancelled):
        early.sky.mic = True  # reopened listening
    clears = _record_open_and_clear(early, on_open=on_open)
    if composer == "raises":
        early.sky.ensure_composer = lambda: (_ for _ in ()).throw(RuntimeError("composer boom"))
    early.mutes = "no_button"
    early.sky.ensure_typing = lambda: early.sky.calls.append(("ensure_typing",)) or False  # fallback also fails
    early.sky.end_step = "visible_idle"
    early.sky.hide_again = lambda cancel=None, icon=False: GONE
    early.ctl.hider = SyncPool()
    early.sky.quit = lambda: pytest.fail("never quit")
    early.sky.failsafe = lambda: pytest.fail("never failsafe")
    _run_capture_with_early_pool(early, monkeypatch, [ONE_BREATH], {5: "Computah,"}, run_at=0)
    assert clears == []  # aborted before clearing draft
    assert "ensure_voice" not in names(early.sky) and not early.chimes
    assert ("end_session", "minimize") in early.sky.calls
    assert early.e.cancel is True and early.e.early_mute_fail == "no_button"


def test_a1_3_fallback_mute_raising_hides_immediately_and_vetoes_confirmation(early, monkeypatch):
    def on_open(cancelled):
        early.sky.mic = True  # reopened listening
    clears = _record_open_and_clear(early, on_open=on_open)
    early.mutes = "no_button"
    snap = {}

    def raising_fallback():
        early.sky.calls.append(("ensure_typing",))
        raise RuntimeError("fallback boom")

    early.sky.ensure_typing = raising_fallback
    early.sky.end_step = "minimize"
    early.sky.quit = lambda: pytest.fail("never quit")
    early.sky.failsafe = lambda: pytest.fail("never failsafe")
    early.ctl.pool = ThreadPoolExecutor(1, thread_name_prefix="skydive")
    EarlyLive.heard = {5: "Computah,"}

    def capture(mic, vad, end_silence_s, max_s, on_block=None):
        out = []
        for i in range(10):
            early.clock.t += 0.1 if i else 0.0
            out.append(np.ones(1600, np.float32))
            on_block(out[-1], True)
            if i == 1:
                wait_done = threading.Event()
                early.e.preparing.add_done_callback(lambda f: wait_done.set())
                assert wait_done.wait(2)
                snap["calls"] = list(early.sky.calls)
                snap["cancel"] = early.e.cancel
                snap["prep_failed"] = early.e.prep_failed
                snap["mute_fail"] = early.e.early_mute_fail
        early.e.stop.set()
        return np.concatenate(out)

    monkeypatch.setattr(m, "record_utterance", capture)
    try:
        early.run([ONE_BREATH], [])
    finally:
        early.ctl.pool.shutdown(wait=True)
    assert ("end_session", "minimize") in snap["calls"]  # hidden immediately, not at capture end
    assert snap["cancel"] is True and snap["prep_failed"] is True and snap["mute_fail"] == "no_button"
    assert clears == [] and "ensure_voice" not in names(early.sky) and not early.chimes
    assert ended(early)[-1]["end_reason"] == "error"


# --- S1g (0.4f live 01:02): muted without Unmute; mute_buttons on early_voice; 3 presses → fallback ---

def test_s1g_mute_without_unmute_runs_rounds_and_logs_mute_buttons(early):
    early.sky.last_mute_buttons = ["Mic off", "Stop Skydive"]
    early.words = PAUSED
    early.go(ONE_BREATH)
    handed_over_in_order(early)
    finish_pause(early)
    assert early_fields(early, "mute_buttons", "handover", "fallback") == {
        "mute_buttons": ["Mic off", "Stop Skydive"], "handover": "pause", "fallback": None}


def test_s1g_still_listening_after_three_presses_takes_voice_fallback(s1b):
    s1b.sky.last_mute_buttons = ["Mute microphone", "Stop Skydive"]
    s1b.mutes, s1b.connect = "no_confirm", 0.0
    s1b.sky.mute = lambda cancelled=lambda: False: ("no_confirm", 0.0, 3)
    s1b.go(ONE_BREATH, n=30)
    assert not {"type_draft", "send_prefix", "unmute"} & set(names(s1b.sky))
    finish_pause(s1b)
    assert early_fields(s1b, "mute_fail", "mute_failed", "mute_presses", "fallback", "mute_buttons") == {
        "mute_fail": "no_confirm", "mute_failed": True, "mute_presses": 3, "fallback": "voice",
        "mute_buttons": ["Mute microphone", "Stop Skydive"]}


@pytest.mark.parametrize("case", ["shutdown_expired", "deferred_busy"])
def test_a1_4_shutdown_and_deferred_busy_keep_p5_only_with_single_end_owner(early, monkeypatch, case):
    early.sky.quit = lambda: pytest.fail("must never quit Skydive for unresolved speculative open")
    early.sky.failsafe = lambda: pytest.fail("must never failsafe for unresolved speculative open")
    if case == "shutdown_expired":
        early.ctl.pool = ThreadPoolExecutor(1, thread_name_prefix="skydive")
        in_comp, release = threading.Event(), threading.Event()
        _record_open_and_clear(early)
        early.sky.ensure_composer = lambda: (in_comp.set(), release.wait(2), True)[2]
        e = m._Early()
        e.t_kws = early.clock()
        e.early_open = True
        early.ctl._pre_confirm_hide = True
        early.ctl._active_early = e
        e.preparing = early.ctl.pool.submit(early.ctl._early_prepare, e)
        assert in_comp.wait(2)
        early.ctl.shutdown()
        release.set()
        e.preparing.result(timeout=2)
        early.ctl.pool.shutdown(wait=True)
        assert [c for c in early.sky.calls if c[0] == "end_session"] == [("end_session", "minimize")]
    else:
        _record_open_and_clear(early)
        early.sky.end_step = "busy"
        _run_capture_with_early_pool(early, monkeypatch, ["Hello there"], {}, run_at=0)
        assert early.ctl.active and early.ctl._pre_confirm_hide is True
        early.sky.end_step, early.sky.working = "minimize", False
        poll(early, int(early.cfg.skydive.idle_timeout_s) + 1)
        assert [c for c in early.sky.calls if c[0] == "end_session"] == [
            ("end_session", "minimize"), ("end_session", "minimize")]
        assert not early.ctl.active and early.ctl._pre_confirm_hide is False


def test_a1_5_no_early_open_when_skydive_not_running(early, monkeypatch):
    early.sky.running = False
    early.sky.visible = False
    _run_capture_with_early_pool(early, monkeypatch, [ONE_BREATH], {5: "Computah,"}, run_at=0)
    calls_at_block0, opened_at_block0, _ = early.snapshot
    assert opened_at_block0 is None and calls_at_block0 == []  # did NOT cold-launch at KWS trigger
    assert early.e.early_open is False and early.e.preparing is None


def test_a1_5_late_panel_after_cancelled_open_is_cleaned_by_p5(early, monkeypatch):
    early.sky.running = True
    early.sky.visible = False
    early.ctl.pool = ThreadPoolExecutor(1, thread_name_prefix="skydive")
    entered, release = threading.Event(), threading.Event()
    early.sky.open = lambda cancelled=None: (entered.set(), release.wait(2))
    early.sky.on_screen = False
    early.sky.end_step = "minimize"
    early.sky.quit = lambda: pytest.fail("never quit late-appearing panel")

    def capture(mic, vad, end_silence_s, max_s, on_block=None):
        assert entered.wait(2)
        threading.Timer(0.05, release.set).start()
        return BLOCK
    monkeypatch.setattr(m, "record_utterance", capture)
    EarlyLive.heard = {}
    try:
        early.run(["Hello there"], [])
    finally:
        release.set()
        early.ctl.pool.shutdown(wait=True)
    early.sky.calls.clear()
    early.sky.on_screen = True  # panel popped up late after _early_abort already finished
    poll(early, 1)
    assert ("end_session", "minimize") in early.sky.calls


def test_a1_6_failed_append_on_previous_wake_cannot_erase_next_wakes_user_prefix(early, monkeypatch):
    box, _ = real_field(early, monkeypatch)
    monkeypatch.setattr(skydive, "_owned", "open")
    monkeypatch.setattr(skydive, "_writing", "open Safari")
    # Simulate wake 1 exiting with unreadable AX (cleanup failed)
    box["readable"] = False
    early.go("Hello there", heard={})
    # Wake 2: user types "op" (2-char prefix of previous draft), readable again, panel hidden
    early.sky.visible = False
    box["readable"], box["text"] = True, "op"
    _run_capture_with_early_pool(early, monkeypatch, ["Hello there"], {}, run_at=0)
    assert box["text"] == "op"  # previous wake's _writing expired


def test_a1_7_confirmed_speak_timeout_runs_verified_cleanup_and_stops_leak(early, monkeypatch):
    def leaky_voice(cancelled=None):
        early.sky.calls.append(("ensure_voice",))
        early.sky.mic = True  # Speak enabled listening, then verification timed out!
        return False

    def end_session(action):
        early.sky.calls.append(("end_session", action))
        if action == "minimize_verified":
            early.sky.mic = False
        return "minimize"

    early.sky.ensure_voice = leaky_voice
    early.sky.ensure_typing = lambda: early.sky.calls.append(("ensure_typing",)) or False
    early.sky.end_session = end_session
    early.sky.failsafe = lambda: early.sky.calls.append(("failsafe",)) or setattr(early.sky, "mic", False)
    _run_capture_with_early_pool(early, monkeypatch, [ONE_BREATH], {5: "Computah,"}, run_at=0)
    assert ("end_session", "minimize_verified") in early.sky.calls
    assert "failsafe" in names(early.sky) and not early.sky.mic

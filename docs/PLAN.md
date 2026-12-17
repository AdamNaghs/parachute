# parachute: design and task specs

parachute is built by AI worker sessions coordinated by a planner. This file is both the design doc and their only shared brief: verified Skydive facts, architecture, file ownership, rules, and per-task acceptance criteria. Every worker reads it in full first.
Repo: https://github.com/AdamNaghs/parachute (branch `main`).

## 1. Goal

**Spend as little of the user's Skydive usage allowance as possible while keeping hands-free voice control.**

OpenAI Skydive (ChatGPT for macOS, launched 2026-12-14) controls the Mac by voice or typed text. It bills the shared ChatGPT/Codex allowance: "Usage starts when you type or Skydive begins listening", and "listening in the background counts even when you're not speaking". Pro 100 gets about 5 hours of Skydive a week. Every second Skydive listens while the user is silent is wasted allowance.

parachute is a local Python daemon. It listens on-device (free) for a configurable wake word ("Computah"), transcribes the command locally with Whisper, then opens Skydive, switches it to Typing (so it isn't billing for listening), types the command, and closes Skydive down again when the work is done.

Every design choice is judged by one question: **does it reduce the seconds Skydive is listening or open?**

## 2. Verified facts about Skydive (2026-12-16, Skydive 26.1214.1002552, macOS 27.2, Apple M4, 24 GB)

- App: `~/.codex/skydive/Skydive.app`, bundle id `com.openai.sky.dive`. Helper service: `com.openai.sky.CUAService`. Both show up as CoreAudio client processes.
- **Control+Space** opens Skydive. Pressing it again **minimizes** it; it does not end the session. It starts almost instantly.
- **Command+D** switches between Voice and Typing. In the expanded text field, a mic icon mutes.
- **Esc twice within 1 s** stops the current task (Esc in a text field with a draft clears the draft).
- No URL scheme, AppleScript, Shortcuts or API. No idle timeout. No wake word.
- Saved preferences/custom instructions persist across sessions, so quitting Skydive loses little.
- `helpers/bin/micwatch` (built from `helpers/micwatch.swift` by `scripts/build_helpers.sh`) prints `pid<TAB>isRunningInput<TAB>bundleID` for every CoreAudio client. Verified working, needs no permissions, **but in every probe v2 sample Skydive's own process showed input 0, even while its panel said "Listening"**. Cause unconfirmed (user-side setup is possible). In one sample taken during a voice step, `com.apple.replayd` showed input 1 while Skydive showed 0. That suggests Skydive captures audio through ScreenCaptureKit; any screen recorder can also trigger replayd. To settle it: while Skydive says Listening, Control Center's mic indicator names the app actually using the mic. Read listening from the Accessibility tree instead (see probe v2 below).
- User-reported: you can tell Skydive "stop listening" by voice and it stops listening by itself. parachute must treat this as a normal state: decide everything from `mic_active()`, never from what parachute last pressed, and resume with "Computah". Unknown: whether self-mute leaves Skydive in Typing mode or in Voice-muted, whether micwatch then shows input 0, and whether Command+D resumes listening from that state.
- **Billing is by time.** Credits are charged "by the second": 50 credits/min at Default; the help article's example implies ~500/min at Fastest (10x). The clock runs while Skydive is **listening or acting** (the union, as far as we know). Typing a request also starts usage.
- **Skydive never speaks.** Output is on-screen text in its panel, overlay drawings/notes and its own cursor.
- In Voice mode it listens **while it acts**; you can redirect it by voice mid-task, and it can start acting before you finish speaking. No documented auto-stop of listening after a task; OpenAI and reviewers advise muting or minimizing between tasks. **So the waste is listening while Skydive is NOT acting** (before you speak, and after it finishes). Muting while it acts saves nothing and loses voice redirects.
- Stop (button) ends the current task and keeps Skydive open. Your own mouse movement or typing pauses Skydive. At 50% of an allowance window it pauses, stops listening and asks to continue. Review pause of "a few seconds" before sending or deleting.
- From the app binary's UI strings (not yet seen live): "Listening", "Microphone muted", "Unmute microphone", "Voice paused", a "Working" pill, a Stop button, "Stop Skydive and Hide Composer", and a second stop shortcut "Command Shift Period". These suggest Skydive's state can be read, and its buttons pressed, through the Accessibility tree with no keystrokes (to be confirmed by the probe).
- **Probe run 1 (2026-12-17):** Control+Space opens Skydive, in **Typing** mode (mic off), and its panel **does take keyboard focus** (the user saw the caret in its field), although the frontmost app still reports the previous app and its AX windows show focused=False. Any click elsewhere moves focus away. In the probe, the user had to click Terminal to answer prompts, so all 3 Command+D presses split the Terminal window and none reached Skydive. **Keyboard focus can't be relied on** (the user may click another app at any time), so system-wide keystrokes other than Control+Space (a global hotkey) are unsafe. Drive Skydive through Accessibility, which works regardless of focus.
- Skydive's panel is drivable through Accessibility with no focus needed. Under window "Skydive Launcher" (after it finishes rendering; the first snapshot right after open had only 5 nodes): `AXStaticText` "Control computer"; `AXScrollArea` > `AXTextArea` description "Instructions" (actions AXShowMenu, AXPress); `AXButton` description "Stop Skydive" (AXPress); `AXButton` description/help "Speak to Skydive" (AXPress); three `AXUnknown`. Another window: "Skydive composer backdrop". The user saw a text cursor in the field after open, even though Skydive wasn't focused.
- **Probe v2 (2026-12-17), AX only.** Skydive has three panel states, all under window "Skydive Launcher":
  - **Typing composer:** "Control computer", Instructions field, "Stop Skydive", "Speak to Skydive". Mic off.
  - **Voice composer:** "Talk or type", Instructions field, `AXButton` "Mute microphone" with **value 'Listening'**, "Stop Skydive". While connecting it shows "Starting voice…" and a "Cancel voice connection" button (value 'Starting voice…') instead of Mute.
  - **Voice pill:** after a few seconds in Voice the composer **collapses by itself** into a compact pill: `AXButton` "Expand voice input" (value 'Listening', shown twice) and "Stop Skydive". There is no Instructions field and no Mute button, so a stop-listening search by label finds nothing. The user says the pill's middle button stops listening; AX calls it "Expand voice input", so it may only expand the composer. Unconfirmed.
  - Control+Space can open in **either** mode: Typing (probe run 1) or already connecting voice ("Starting voice…"). It seems to resume the last mode, so `open()` alone can start billing.
  - Pressing "Speak to Skydive" gives the Voice composer. Pressing "Mute microphone" gives a **muted** composer: "Control computer", Instructions, `AXButton` **"Unmute microphone"** with value **'Microphone muted'**, and "Stop Skydive". **"Unmute microphone" contains both "mute" and "microphone"**, so any stop-listening search by those words must exclude "unmute", or it will turn the mic back on.
  - Usage is readable: `AXStaticText` "Usage", value "Weekly usage · 10%", help "Resets Tue 9:03 AM", plus a "Dismiss usage notice" button. It is shown in Voice states only.
  - **Listening = some Skydive AX element has value 'Listening' or 'Starting voice…'.** `com.apple.replayd` showed input 1 in micwatch once during a voice step and 0 with Skydive hidden and idle. It may be the only signal while the panel is hidden; to be confirmed.
  - **Submitting:** setting the Instructions AXValue works (err 0). The field has no AXConfirm and there is no Send button. Return sent with `CGEventPostToPid` to Skydive's pid submits, but the AX tree shows nothing for about 4.5 s.
  - **Task timeline** (typed "What is 2 plus 2?", sent while muted):
    - +4.5 s: an `AXButton` "Stop and hide composer" appears and stays for the whole task. This is the best "acting" signal.
    - +5 s: the mic control flips to "Speak to Skydive".
    - +8.5 s: Skydive **starts voice by itself**: "Cancel voice connection", then 'Listening' at +9.5 s, while it acts.
    - +13.5 s: "Working" appears briefly.
    - +15.5 s: the whole panel disappears, and Skydive has no AX windows at all.
    - Unknown: whether it is still listening while hidden after the task.
  - So a typed command does not keep Skydive muted: it listens while it acts. That costs nothing extra (billing is the union), but **after** the task it must be stopped.
- **Probe v3 (2026-12-17 00:59, `--auto`, the planner launched it in Terminal):**
  - Control+Space again opened straight into 'Starting voice…'. `ensure_typing` pressed "Cancel voice connection", and the state went to not listening.
  - **replayd tracks Skydive's capture.** micwatch showed replayd 0 during 'Starting voice…', and 1 from about 2 s after 'Listening'. It was still 1 right after Mute (whether it drops later is unknown). After Control+Space minimized a listening Skydive, replayd was 0 from the first sample and AX showed no windows. **Minimizing appears to stop listening.**
  - The listening composer did **not** collapse into the pill during 12 s untouched, so the pill's trigger is unknown. `ensure_typing` handles both.
  - The Instructions draft persists across minimize/open.
  - **Text submit works.** The user saw Skydive draw "2+2=4" on screen. But **no busy signal** ("Stop and hide composer" / "Working") appeared within 8 s, so the probe skipped the task timeline.
  - The second command ("Open Calculator…"), set and sent right after, never ran: Calculator never opened. It was probably sent while the first task was still running. The AX tree after Return wasn't sampled, which leaves a gap.
- **Probe v3.1 (2026-12-17 01:16, `--auto --steps bcdegh`):**
  - **Mute keeps the voice session open.** replayd stayed 1 for 4 s after Mute (state muted). In v3, minimizing a *listening* Skydive took replayd to 0 immediately. So replayd means "voice session open", not "listening". Whether muted-open bills is unknown.
  - **Submit is unreliable.** d ("What is 2 plus 2?", sent from muted 4 s after Mute) produced no AX change in 15 s. g ("Open Calculator…", sent after 5 s idle) showed `AXStaticText` **'Working'** 1.5 s after Return. That text stayed for 20+ s, through the stop attempt and step h. Calculator launched at 01:17:34, about 24 s after Return and after the probe had ended. The Instructions text is **not** cleared on submit, so it can't confirm a submit. It was empty after the task finished.
  - **'Working' is the reliable busy signal.** "Stop and hide composer" appeared only for a moment, after Unmute during the task. In g it was never present, so the stop test couldn't press it.
  - **Control+Space did not hide the panel while it was working** (h: 3 windows stayed, still listening). It also didn't hide it once the task had finished (muted, visible). In v3, before any task, it hid at once. So minimize can't be relied on after or during a task.
  - Cleanup after h pressed Mute, so Skydive was left muted with the voice session open (replayd 1) and visible.
  - The user **saw "2+2=4"** from d, even though AX showed nothing. Trivial answers are drawn on screen with no 'Working'.
  - The user saw the Calculator text sit in the composer and believed that task "never started". Yet 'Working' showed, and Calculator's process launched 24 s after Return. **Submitted text staying in the box looks unsent to the user.**
  - About 2 min later Skydive was by itself in the **Typing composer with replayd 0**: the muted voice session had closed on its own (exact timing unknown).
  - **Correction:** the Calculator command ran only because the **user pressed Enter** after the probe. **Our Return to Skydive's pid never reached the field.**
  - Submit tests run by the planner, twice, with the user watching:
    - Keyboard events posted with `CGEventPostToPid`, unicode chars or Return, **never reach the Instructions field** while another app (Terminal) is active. The AX-set text appears and stays unsent.
    - Earlier "successes" happened only when the panel happened to have keyboard focus.
  - **Submit rounds 2–5 (2026-12-17 01:37–01:50, planner ad-hoc scripts in Terminal, the user watching): nothing submitted.**
    - `AXSelectedText` insert works and shows the text. An inserted "\n" just adds a newline.
    - `AXFocused=True` on the field returns 0, but the field stays unfocused.
    - Control+Space then Return to the pid: no effect.
    - **System-wide AXFocusedUIElement stays the front app's control (Terminal's shell) even right after a synthetic Control+Space opens Skydive.**
    - A system-wide HID Return sent then **landed in Terminal** (an extra shell prompt), not in Skydive.
    - The user says that after a *physical* Control+Space, their typing goes straight into Skydive's box and Enter sends it. So either Skydive takes key focus only for a real keypress, or it reads only real (non-synthetic) keyboard input. A computer-use agent that tells its own input apart from the user's would plausibly filter by event source.
  - **Diagnostic (01:55):** the user pressed a *physical* Control+Space with Terminal in front.
    - Skydive opened. System-wide AXFocusedUIElement **stayed on Terminal's shell**, and the front app stayed Terminal.
    - A synthetic HID Return after AX-inserting "What is 12 plus 12?" **landed in Terminal** (an extra prompt), and Skydive did not submit.
    - So Skydive never takes keyboard focus. It must read the user's real keystrokes through an event tap that swallows them and ignores synthetic events.
    - **Text delivery is impossible with synthetic CGEvents.** (Superseded: a virtual HID keyboard works, see below.)
  - **Virtual keyboard WORKS (2026-12-17 02:02).** Setup:
    - Karabiner-DriverKit-VirtualHIDDevice v9.0.0 (signed/notarized pkg, supports macOS 27) installed and activated, the driver extension approved, and its daemon run with sudo.
    - A tiny root client `~/vhid-test/vhidtype "TEXT" [--enter]`, built from the repo's header-only C++ client, posts real HID keyboard reports.
    - The first use pops macOS's Keyboard Setup Assistant ("pqrs.org device cannot be identified"); Quit is fine.
  - Test (Terminal in front, `sudo -v` cached), with the user watching:
    1. Synthetic Control+Space opens Skydive fresh.
    2. `ensure_typing`, then AX-clear the field.
    3. `vhidtype "What is 16 plus 16?"`. After 1 s, **AX read the field as exactly that text**.
    4. `vhidtype "" --enter` → **field cleared and state 'working'**.
  - Real hardware-level keys go where the user's typing goes (Skydive's composer) even though AX reports the front app as focused.
  - **Guard: type, read the field via AX, send Enter only on an exact match.**
  - **E2 retries (02:00–02:05):** fresh open, then unicode key events posted to Skydive's pid. **The user heard the system beep once per keystroke** and no text appeared: the events reach Skydive's process, but its text view is not first responder, so nothing accepts them. `AXRaise` on the Launcher window returns 0. **`AXPress` on the Instructions field returns -25206 (action unsupported)**, even though the field lists it, and the field stays unfocused. The v3/v3.1 "2+2" answers are best explained by a stray real keypress or a briefly focused panel submitting Skydive's own (stale) copy of the text. Not reproducible, not usable.
  - **A second Control+Space hides the panel.** When the panel is visible but unfocused, the first press focuses it (or does nothing visible) and the second hides it. End sessions with up to two presses.
  - `micwatch` timed out after 5 s once (binary on the SMB share). `_replayd_input()` raised `subprocess.TimeoutExpired`, which crashed the caller. It must return False on SubprocessError/OSError.
  - Focus-free routes still untested. The field's settable AX attributes are `AXFocused`, `AXSelectedText`, `AXSelectedTextRange` and `AXValue`; its parameterized ones include `AXReplaceRangeWithText`. Actions: AXPress, AXShowMenu. The Launcher window allows only AXRaise, and its `AXFocused`/`AXMain` aren't settable.
  - **Control+Space doesn't hide the panel after a task:** it was visible at the end of every planner test.
  - **AXPress 'Stop Skydive' while idle (Typing composer) did nothing** (err 0). There was no change in 6 s and the panel stayed visible. It is probably a task-stop only.
- **Live done-detection runs 1–3 (2026-12-17 02:20–02:37)** were typed through vhidtype with the user watching. Logs are in `~/.parachute/live*-*.txt`; the scripts are in `~/parachute-live/`.
  - **'Working' is NOT the acting signal.** It covers only planning, and sometimes not even that:

    | Task | 'Working' | Actually acting |
    |---|---|---|
    | Wikipedia task | 0–0.7 s | 0.9–7.5 s |
    | "Banana" task | none | TextEdit launched at +2.2 s |
    | Calculator 99×99 | 0–4.0 s | — |
    | Calculator 1234×5678 | 0–3.2 s | — |

  - **What does mark acting:**
    - On-screen Skydive windows at **CGWindow layer 105 (28×40, the agent cursor)** and **layer 106 (full screen, the overlay)**. They were present exactly while acting (D: 2.7–4.0 s; A2: 0.9–7.5 s) and need no AX.
    - While acting, a **task-title AXStaticText** (depth 4) shows, e.g. "Skydiving history" or "Write banana in TextEdit". It vanishes when the task ends.
  - **Layer 102 (full screen) is the on-screen text overlay.** Skydive draws answers and questions directly on the screen, e.g. "2+2=4" and "What's your favorite color?". It stays up until the panel is hidden, and **hiding the panel removes it**. In run 1 a question also appeared in AX as a label ("Which fruit should I write?"), but in run 3 it didn't.
  - **Context survives hide and reopen.** After Skydive asked a question, the panel was hidden; after reopening, typing "banana" continued the task ("Write banana in TextEdit", done).
  - **Control+Space is ignored while 'Working' is up.** The panel stayed visible, and the task finished anyway.
  - **After a task, ONE Control+Space hides the panel in about 0.75 s.** The AX window "Skydive Launcher" disappears at the same moment.
    - `is_visible()` counts any on-screen window, so it can stay True after a successful hide. end_session then pressed a second time, which **re-opened** the panel; the user saw this.
    - So the earlier "doesn't hide after a task" result was this measurement bug, not Skydive.
  - **Keyboard Setup Assistant popped up on every vhidtype run.** loginwindow looks up the keyboard type by `ProductID-VendorID-CountryCode`, and the virtual keyboard reports 10203-5824-33.
    - Fix: `com.apple.keyboardtype` → `keyboardtype` → `10203-5824-33 = 40` (ANSI).
    - Verified: `ktype = 40`, and the assistant no longer launches.
  - `NSWorkspace.runningApplications()` is stale in a process without a run loop: an app launched after start isn't listed.
- **First live end-to-end "Computah" sessions** (2026-12-17 02:50, parachute 8815d5c, helper installed via setup_keyboard.sh): both worked.
  - Session 1, "Open Calculator and calculate 12 times 12": typed and verified, done, lingered 10 s, one-press hide. open_s 20.4, mic 0.
  - Session 2, a multi-step "close windows / clear the screen" command: the user confirmed it worked. open_s 28.5, mic 0.
  - Issues → T11:
    - latency_s was 10.0 s and 6.57 s (end of speech → Return);
    - Whisper appended a hallucinated "Since 12.".
- Unknown: whether a visible or minimized Skydive in **Typing** mode with no task bills. The ledger (T4) lets the user measure this.

## 3. Architecture

```mermaid
flowchart LR
  mic[Mic 16 kHz] --> spot[WakeSpotter sherpa-onnx KWS]
  spot -- fired --> rec[record_utterance lookback + until silence]
  rec --> stt[Transcriber Whisper large-v3-turbo]
  stt --> parse[parse_command]
  parse -- command --> sky[skydive: open, ensure_typing, send_command]
  parse -- stop --> end[skydive.end_session]
  sky --> active[ACTIVE: idle timer, guard]
  active -- timeout or stop --> end
  watch[micwatch poll 1 s] --> guard[Guard: Skydive mic on + user silent -> ensure_typing]
```

- **Two-stage wake**: the KWS model (tiny, always on) fires on "computah". Then Whisper transcribes lookback + command and `parse_command` must find the wake word or an alias at the start. This rejects false triggers and gives the command text in one Whisper call.
- **Stop**: "Computah, stop" (any of `stop_phrases`) → `stop_task()` + `end_session()`.
- **Guard**: whether or not parachute opened Skydive, if Skydive's mic is on and parachute's VAD hears no user speech for `guard.silent_listen_s`, call `ensure_typing()`. This catches sessions the user started by hand. Once T6 lands, the guard must also require that Skydive is **not working**: silence while Skydive acts is normal and muting then saves nothing.
- **Ledger**: one JSON line per event in `~/.parachute/ledger.jsonl`; `parachute report` sums it.

## 4. Repo layout and file ownership

Parallel sessions share one checkout. **Only edit files your task owns.** If you need a change in someone else's file, write it in your final report instead.

| Path | Owner | Status |
|---|---|---|
| `docs/PLAN.md`, `config.example.toml`, `parachute/config.py`, `pyproject.toml`, `.gitignore` | planner | done; ask before changing |
| `helpers/micwatch.swift`, `scripts/build_helpers.sh`, `scripts/make_clips.sh` | planner | done |
| `parachute/audio.py`, `parachute/wake.py`, `scripts/fetch_models.sh`, `tests/test_wake.py`, `tests/test_audio.py` | T1 | stub |
| `parachute/stt.py`, `scripts/accent_eval.py`, `tests/test_stt.py` | T2 | stub |
| `parachute/skydive.py`, `scripts/skydive_probe.py`, `tests/test_skydive.py` | T3 | stub |
| `parachute/__main__.py`, `parachute/ledger.py`, `tests/test_main.py` | T4 | stub |
| `README.md` | T5 | outdated |
| `scripts/activity_probe.py`; adds `is_busy()` to `skydive.py` after T3 lands | T6 | later |
| voice-delivery changes in `__main__.py`/`skydive.py` after T4 lands | T7 | later |

The stubs in `parachute/*.py` are the **interface contract**: keep their names, signatures and docstring behaviour. You may add private helpers.

## 5. Rules for every worker session

1. **Never spend the user's Skydive usage.** Do not open, focus, type into, or send keystrokes to Skydive yourself. Do not run anything that presses Control+Space or Command+D. Steps that need real Skydive go into a script the **user** runs (`scripts/*_probe.py`), which asks before each step and always leaves Skydive minimized-and-muted or quit. Only the user, or the planner with the user's OK, runs probes. The planner starts the unattended mode (`--auto`) in a Terminal window, because Terminal is Accessibility-trusted. Workers never run them.
2. **Never post mouse events** anywhere in parachute. Keyboard only.
3. Python env: `uv sync` then `uv run pytest -q`. Python 3.12 (`.python-version`). The checkout is on a slow SMB network share, so `.venv` is a symlink to local disk (`~/.venvs/parachute`, already set up and synced). **Never delete or recreate `.venv` in the checkout.** Put large or generated files (downloaded models, audio clips, scratch work) where the specs say; `models/` and `testdata/clips/` are gitignored. Don't add dependencies without saying why in your report; if you must, edit `pyproject.toml` minimally and run `uv sync`.
4. Test audio without speaking: `scripts/make_clips.sh OUT_DIR "Daniel (English (UK))" "Computah, open Safari"` writes a 16 kHz WAV. Accent voices: `say -v '?' | grep -E 'en_(US|GB|IN|AU|IE|ZA)'` (for example Daniel/Flo/Eddy en_GB, Aman en_IN, plus en_AU/en_IE/en_ZA voices if installed). Generated audio goes in `testdata/clips/` (gitignored).
5. Keep code small: no options, layers or features this file doesn't ask for. Comment only the non-obvious why. A known limitation gets `# shortcut: <limit>, <when to upgrade>`.
6. Library APIs: check current docs (Context7 or the library repo) before using sherpa-onnx, mlx-whisper, sounddevice or pyobjc APIs. Don't guess.
7. Git: commit only your owned files, with the Nimbalyst commit tool (`developer_git_commit_proposal`); fall back to plain git if it rejects the repo. Before pushing: `git pull --rebase origin main`, then `git push origin main`. Message style: `feat: ...`, `test: ...`, under 72 chars per line.
8. Finish with a short report: what works, how you verified it (commands + results), anything the user must run by hand, and any change you need in a file you don't own.

## 6. Tasks

Wave 1 (T1–T4) run in parallel. T5 starts when T1–T4 are merged. Then the planner renames the project to **parachute**. Then T6 and T8 in parallel, then T7.

### T1: Ears (audio capture, VAD, wake word)

Implement `parachute/audio.py` and `parachute/wake.py` per their stubs.

- `scripts/fetch_models.sh` downloads into `models/` (gitignored): the sherpa-onnx **English** KWS model `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01` (from the sherpa-onnx GitHub releases, `kws-models` tag) and `silero_vad.onnx`. Idempotent.
- `Mic`: sounddevice `InputStream`, 16 kHz mono float32, 0.1 s blocks through a queue; ring buffer of `lookback_s`. `Mic.from_wav(path)` yields the same blocks from a WAV file (resample only if needed) and then ends.
- `Vad`: `sherpa_onnx.VoiceActivityDetector` with silero; `is_speech(block)`.
- `WakeSpotter`: `sherpa_onnx.KeywordSpotter`. Build the keywords text from `cfg.word` (plus each alias that tokenizes) with `sherpa_onnx.text2token` and the model's `bpe.model`/`tokens.txt`. Per line: tokens, then `:<boost> #<threshold> @<word>`. Pass it inline to `create_stream(...)` (no file needed). Reset the stream after a detection.
- `parse_command`: pure function, case/punctuation-insensitive; fuzzy match for the first one or two words against word + aliases (`difflib.SequenceMatcher` ratio ≥ 0.8 is fine). Returns per the stub docstring.
- Tests: `tests/test_wake.py` unit-tests `parse_command` (e.g. "Computer, open Safari." → ("command", "open Safari."); "Computah stop" → ("stop", ""); "Hey there" → None). Recall check (can be a skipped-if-no-models test or a script): generate "Computah, <command>" clips in ≥5 accent voices plus ≥10 clips **without** the wake word; feed each through `Mic.from_wav` + `WakeSpotter`; print hit rate and false triggers.
- **Acceptance**: ≥ 90 % KWS hits on wake clips across accents, 0 false triggers on the negative clips at the chosen default `boost`/`threshold` (update the defaults in your report if needed; the planner changes `config.py`). Changing `wake.word` in a config to another word (try "jarvis") works on restart. If the KWS model can't reach 90 % on "computah", report numbers and try spelling variants in the keyword line (e.g. "COMPUTER", "COMPUTA") before giving up.

### T2: Speech-to-text quality and accents

Implement `parachute/stt.py` per its stub with `mlx_whisper.transcribe` (`path_or_hf_repo=cfg.model`, `initial_prompt`, `language` or None for auto, default temperature fallback). `warm()` transcribes 1 s of silence so weights are downloaded and loaded.

- `scripts/accent_eval.py`: ~15 realistic Skydive commands (e.g. "Computah, open Brave and search for flights to Lisbon", "Computah, reply to the last Slack message saying I'll be late") × ≥6 English accent voices via `scripts/make_clips.sh`. Print per-voice word error rate (simple word-level edit distance, no new dependency) and median/95th-percentile latency.
- `tests/test_stt.py`: one test that transcribes one generated clip and checks key words appear; skip if the model isn't downloaded.
- **Acceptance**: median latency < 1.0 s for a ~4 s command on this M4; mean WER < 10 % across voices. Report the table. If a voice is much worse, try `initial_prompt`/`language="en"` and report which defaults to use.

### T3: Hands (driving Skydive safely)

Implement `parachute/skydive.py` per its stub. Facts in section 2.

- `mic_active()`: run `helpers/bin/micwatch` (build it with `scripts/build_helpers.sh` if missing), true if any line with bundle id starting `com.openai.sky.` has input `1`. Subprocess per call is fine (called about once a second).
- `is_running()`/`quit()`: `NSRunningApplication.runningApplicationsWithBundleIdentifier_(APP_BUNDLE_ID)`; `terminate()`, wait ≤ 3 s, then `forceTerminate()`.
- `is_visible()`: `CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, ...)`, any window whose owner PID is Skydive's.
- Keystrokes: Quartz `CGEventCreateKeyboardEvent` + `CGEventSetFlags`, posted with `CGEventPost(kCGHIDEventTap, ...)` so global shortcuts fire. `send_command` types with `CGEventKeyboardSetUnicodeString` in chunks of ≤ 20 chars (doesn't clobber the clipboard), then Return. Needs Accessibility permission for the process running parachute: detect with `AXIsProcessTrusted()` and raise a clear error telling the user where to grant it.
- `open()`: if not running, launch with `NSWorkspace` by bundle id and wait for it; if not visible, Control+Space; wait until visible (≤ 2 s).
- `end_session()` per the stub's ladder. Log nothing here; return the step.
- `scripts/skydive_probe.py` (**the user runs this, not you**): checks Accessibility permission, then step by step with an Enter-to-continue prompt and a printout of `is_running/is_visible/mic_active` after each: open → note whether Skydive starts in Voice or Typing → ensure_typing → send_command("What time is it?") → wait 10 s → end_session("minimize_verified"). It must answer: does the text field have focus after open? does Command+D reliably flip the mic? does minimizing stop the mic? Print a summary the user can paste back.
- `tests/test_skydive.py`: tests for pure logic only (micwatch output parsing, end_session ladder with the low-level calls monkeypatched). Nothing that sends keys.
- **Acceptance**: tests pass; `mic_active()` correctly reports another app recording (verify by recording with `sounddevice` in a test process: its own PID shows input 1); probe script reviewed and ready for the user.

### T4: Brain (state machine, guard, ledger, CLI)

Implement `parachute/__main__.py` and `parachute/ledger.py`.

- A `Controller` class with injected dependencies (spotter, vad, transcriber, skydive module, ledger, clock) and `on_block(block)`; the real loop only feeds mic blocks to it. States: `IDLE`, `ACTIVE` (Skydive session opened by us).
  - Wake fired → `record_utterance` → `transcribe` → `parse_command`:
    - None → log `false_trigger`, stay.
    - ("stop") → `stop_task()` then `end_session(cfg.skydive.end_action)` → IDLE.
    - ("wake") with no command → play `afplay /System/Library/Sounds/Tink.aiff` and listen again once for a command (T7 will add voice mode here).
    - ("command", text) → if IDLE: `open()`; then `ensure_typing()`; `send_command(text)`; ACTIVE; reset idle timer.
  - ACTIVE and `now - last_command > idle_timeout_s` → `end_session` → IDLE. (T6 will replace this with "Skydive not busy".)
  - Guard (any state, every ~1 s): `mic_active()` true and VAD has heard no user speech for `guard.silent_listen_s` → `ensure_typing()`; log `guard`.
  - While transcribing (blocking ~1 s), blocks queue up in `Mic`; that's fine.
- Ledger (`parachute/ledger.py`): append JSON lines `{ts, event, ...}` for `wake`, `false_trigger`, `command` (text, latency), `session_end` (open_s, skydive_mic_s while open, end_reason, end_step), `guard` (mic seconds saved estimate). Track Skydive mic-on seconds from the 1 s polls, both inside and outside our sessions.
- CLI: `parachute` (run), `parachute --config PATH`, `parachute --wav FILE` (feed a WAV instead of the mic), `parachute --dry-run` (print Skydive actions instead of performing them; **use this for all your own testing**), `parachute report` (today and last 7 days: sessions, Skydive open minutes, Skydive listening minutes, guard interventions, false triggers).
- `tests/test_main.py`: fakes for every dependency and a fake clock. Cover: command flow calls open→ensure_typing→send_command; stop phrase ends session; idle timeout ends session; false trigger does nothing; guard fires only after silence; ledger lines written; report sums correctly.
- **Acceptance**: tests pass without models or Skydive. `parachute --dry-run --wav <clip>` works once T1/T2 are merged (if they aren't yet, say so in your report).

### T5: Integration and docs (after T1–T4 are merged)

- `uv run pytest -q` green; fix integration mismatches (coordinate via report if it's in another task's file and that task is done, then you may edit it).
- Run end to end in `--dry-run --wav` with clips in 3 accents, including a stop command and a false-trigger clip.
- Rewrite `README.md`: what it saves, install (`uv sync`, `scripts/fetch_models.sh`, `scripts/build_helpers.sh`, `cp config.example.toml config.toml`), permissions (Microphone, Accessibility for the terminal), how to change the wake word, `parachute report`, and the **calibration step**: open Skydive in Typing mode and leave it idle 10 minutes while watching the ChatGPT usage meter; if it doesn't move, `end_action = "minimize"` is enough, otherwise use `minimize_verified`/`quit`.
- In the wake-word section, note: recall comes mostly from a common-English alias ("computer" for "computah"); a custom word with no such twin may trigger less reliably, so add aliases for it.
- List for the user: run `scripts/skydive_probe.py`, then the first live test ("Computah, open Safari and go to apple.com").

### T6: Read and drive Skydive through Accessibility; detect "done acting" (CORE, after the rename)

The billing clock is listening ∪ acting, so the key signal is "Skydive has finished acting". This replaces the fixed idle timeout.
- Inputs: the probe output (AX tree snapshots in each state, the working timeline, self-mute behaviour).
- `skydive.state() -> str`: one of `hidden`, `idle_typing`, `listening`, `muted`, `voice_paused`, `working`, `review`, read from Skydive's AX tree (labels such as "Listening", "Microphone muted", "Voice paused", the "Working" pill, the Stop button). micwatch stays the ground truth for "is the mic on".
- Prefer AX actions over keystrokes wherever the tree allows it: AXPress on the mic/unmute button instead of Command+D, AXPress on Stop instead of Esc twice, set the text field's AXValue and confirm instead of typing. AX actions target Skydive's elements directly, so nothing can land in another app. Keep keystrokes only for Control+Space and as a fallback, behind the focus guard.
- Controller: "done" = state left `working`/`review` and stayed out for 2 s. Then start the done-timer (T7) and the idle timer; `idle_timeout_s` remains only as a hard cap if state can't be read.
- Guard: fire only when the mic is on, state is not `working`/`review`, and the user has been silent `silent_listen_s`.
- Ledger: log state transitions; `parachute report` shows estimated billed minutes = time in (mic on ∪ working).
- Tests with the AX source faked.

### T7: Voice-first mode with mute-when-done (after T6)

The natural Skydive experience is talking to it. Keep that, and cut only the listening that happens while it isn't acting.
- `skydive.delivery = "voice"` (becomes the default once this is solid): "Computah" alone → open if needed, unmute/ensure_voice; the user talks to Skydive directly, including mid-task redirects.
- When Skydive is done acting (T6) and the user hasn't spoken for `voice.done_grace_s` (default 4 s), mute Skydive. "Computah" unmutes it.
- **Local follow-up window** (user-requested): for `voice.followup_s` (default 8 s) after muting, parachute listens locally without needing the wake word. If the user speaks, transcribe locally and send the text to Skydive (AXValue or typing), so a quick follow-up never re-opens Skydive's mic.
- Self-mute: when Skydive's mic goes off without parachute acting (the user said "stop listening", or a custom instruction made Skydive mute itself), log `self_mute`, treat it like mute-when-done, and never undo it.
- "Computah, <command>" still uses typed delivery (one-shot, no listening at all).
- Ledger: listening seconds per voice turn, so `parachute report` can compare voice vs typed cost.

### T8: Small wins (after T5, parallel with T6)
- Open Skydive (Typing) in parallel with Whisper transcription in the typed path to hide latency; the command is sent once both finish.
- Auto-extend Whisper's `initial_prompt` with installed app names (`/Applications`, `~/Applications`) at startup.
- README: recommended Skydive settings (Model speed Default, not Fastest: ~10x the cost per minute; try Action speed Fast) and the recommended Skydive custom instructions text, exactly: "When you've finished a task, stop listening. I'll wake you when I need you again."

### T9: Type commands through a virtual HID keyboard (briefed 2026-12-17)
Skydive reads only hardware-level keys (§2), so typed delivery goes through Karabiner's DriverKit virtual keyboard.
- `helpers/keyboard.cpp`: a root LaunchDaemon holding the pqrs client (v9.0.0, commit 361020b). It serves one uid on `/var/run/parachute-keyboard.sock` (0600, getpeereid check) with a line protocol: `PING` / `TYPE <ascii>` / `KEY return|backspace`.
- `scripts/setup_keyboard.sh` / `uninstall_keyboard.sh` (sudo):
  - install the pinned driver pkg (sha256 854caad5…) unless Karabiner-Elements or the driver is already present;
  - activate the driver; the user approves it in System Settings;
  - copy the helper root-owned to `/Library/Application Support/parachute/`;
  - bootstrap the daemons.
  - Uninstall removes the driver only if setup installed it.
- `send_command`:
  1. normalize to ASCII and AX-clear the field;
  2. type the first char and check the field; if it's missing, send Backspace and raise;
  3. type the rest and require an exact match, otherwise raise without Enter;
  4. send Return through the helper.
- Live install and test: the planner with the user. Before setup, stop any manually started Karabiner daemon.

### T10: Done detection from the agent windows; one-press hide (briefed 2026-12-17, after live runs 1–3)
- `busy` = 'Working' in AX **or** an on-screen Skydive window at layer 105/106. Done = not busy for done_grace_s (3 s). If nothing is busy within idle_timeout_s (8 s), it is also done.
- **Reply linger:** when done and the layer-102 text overlay is on screen, keep the panel up `reply_linger_s` (default 10 s) so the user can read the answer or question. Then hide it.
- **Visibility:** `is_visible()` is True only while AX shows the "Skydive Launcher" window.
- **end_session:**
  - Never press while the launcher is gone, or while busy (the press is ignored then).
  - Press once, then wait up to 1.5 s.
  - Press a second time only if the launcher is still up and Skydive isn't busy (the panel was unfocused).
- **App lookups:** keep them fresh. NSWorkspace is stale without a run loop.

### T11–T13 (briefed 2026-12-17 ~02:55)
- **T11:**
  - per-step timings in the `command` ledger event;
  - trim trailing non-speech before STT (the "Since 12." hallucination);
  - `condition_on_previous_text=False`.
- **T12 (helper):** key rollover, plus `KEY paste` (⌘V).
- **T13, instant delivery (the user's choice):**
  1. type the first char (proves focus);
  2. put the rest on the clipboard, marked CurrentHostOnly, Transient and Concealed, then ⌘V;
  3. require an exact match;
  4. restore the clipboard if its changeCount is still ours;
  5. Return.

### T14–T16 (landed 2026-12-17, main at 46d5048, 344 tests)
- **T14:** a bare "Computah" chimes, skips the pre-chime audio, and waits `capture.followup_wait_s` for the command.
- **T15a–e: never touch a busy Skydive.**
  - focus regrab by AX only;
  - `busy_wake` listen|queue;
  - adopt a busy Skydive the user started by hand;
  - `mic_while_busy` off|on;
  - no Control+Space while busy, even at exit.
- **T16 menu bar (`parachute app`):**
  - status line, including "Stopped" when the listener dies;
  - today and 7-day commands, saved and billed minutes;
  - every user-facing setting, saved to `~/.parachute/settings.json`. Only the wake word and aliases restart.

### Release as a signed app (decided by the user 2026-12-17: signed app before going public)
Goal: a notarized `parachute.app` (menu bar only, Apple Silicon, macOS 14+) that a non-developer downloads as a .dmg from GitHub Releases. The repo stays private until R5. A source install stays supported for developers.

Why sign:
- Gatekeeper accepts it.
- Microphone and Accessibility are granted to parachute itself, not to Terminal, which today lends both to anything run in it.
- The grants survive updates because the signing identity is stable.
- The keyboard helper can check that the caller really is parachute.app.

Phases:
- **R0: DONE 2026-12-17.** The Developer ID Application certificate was made on the website (Xcode refused with a stale "only the Account Holder" error). The notary credentials were validated and stored as keychain profile `briefcase-macOS-<TEAM>`.
- **R0, user (needs the Account Holder role):**
  - create a **Developer ID Application** certificate in Xcode → Settings → Accounts → Manage Certificates. Only the Apple Development certificate exists today.
  - store notarization credentials with `xcrun notarytool store-credentials`, using an app-specific password. The user does this themselves; secrets never go in chat.
  - No Developer ID Installer certificate is needed: we ship a .dmg, not a .pkg.
- **R1, spike (no certificates needed, ad-hoc signing).** Briefcase (`[tool.briefcase]` in pyproject) builds the app:
  - prove mlx (mlx.metallib next to libmlx), sherpa-onnx, sounddevice (PortAudio) and pyobjc load inside the bundle;
  - check `--dry-run --wav` transcribes and the menu appears;
  - report bundle size, and whether the stub ignores PYTHONPATH and user site-packages.
  - Fallback if Briefcase can't do it: PyInstaller (onedir).
- **R2, app mode:**
  - config moves to `~/.parachute/config.toml`; the KWS and VAD models ship inside the app (Apache-2.0 and MIT);
  - the menu appears before Whisper loads, with "Downloading speech model…" on first run;
  - a menu onboarding section: Accessibility, Microphone, "Install keyboard helper…" (admin prompt running the bundled setup script), "Uninstall…";
  - "Open at login" via SMAppService (pyobjc-framework-ServiceManagement);
  - `permission.microphone`, `LSUIElement`, `min_os_version` 14.
- **R3, helper:**
  - a release build checks the peer's code signature over the socket (audit token → SecCode → requirement: identifier `io.github.adamnaghs.parachute`, team = ours), and the exact path /Applications/Parachute.app. Decided by the user 2026-12-17: strict only, no uid mode, so source runs are dry-run only (DONE: d11508a, eadd215).
  - It's signed with hardened runtime and bundled in the app.
  - The app turns library validation on (`disable-library-validation = false`), so the signature check means something.
- **R4, sign, notarize, staple:** `briefcase package macOS` with the user's identity, run by the planner with the user present (keychain prompts). Verify with `spctl -a -vvv` and `stapler validate`. DONE 2026-12-17 via `scripts/build_app.sh --team --identity` (473b91c): app and dmg notarized, stapled, accepted by Gatekeeper, library validation on.
- **R5, fresh-install test, then public** (first run 2026-12-17 on the user's account after a clean slate: the app never prompted for setup, so R6 and R7 came first):
  - install on a fresh macOS user account from the .dmg, following only the README;
  - then show the user and make the repo public;
  - publish GitHub Release v0.1.0 with the .dmg and its SHA-256.
- **R6, guided first-run setup** (DONE 0a3574e, 4934959): a "Set up Parachute" alert lists what's missing; Set Up runs login, microphone, Accessibility and the keyboard helper one at a time, opens Driver Extensions on exit 2 and finishes the install once the driver is approved. Later does nothing until the next launch.
- **R7, "Parachute" with a capital P** (user decision 2026-12-17): in all UI text, the app name (Parachute.app) and the dmg. The command, package, paths, bundle id and labels stay lowercase. License: Apache-2.0 (3c017bc).

Not planned: auto-update (Sparkle; users check Releases), Intel builds (MLX needs Apple Silicon), Mac App Store (sandboxing rules out the helper and AX control).

## 7. Open questions (planner tracks these)
- Answered live 2026-12-17 ~11:17: AXPress "Speak to Skydive" works while Skydive is busy (`busy_listen listening=true`, then the session ended normally). TV dialogue saying "Computer…" wakes parachute through the `computer` alias (with prewarm on, Skydive opened about 10 s for it). This is a recall vs false-trigger trade-off; the user decides.
- Answered live at 03:05 with helper 6f7944f: ⌘V from the virtual keyboard pastes into Skydive's composer (85 chars, exact match, in 0.05 s). Saving the clipboard (0.01 s) and restoring it raised no macOS prompt.

- Answered by live runs 1–3 (see §2): 'Working' drops mid-task, so T10 uses the agent windows instead. A clarifying question keeps its context across hide and reopen.
- Does a visible, idle Typing panel showing an answer bill? This decides how long `reply_linger_s` can be.

- Is an open/minimized Skydive in Typing mode billed while idle? → user calibration (T5).
- Does the text field have focus right after Control+Space? Does minimizing stop the mic? → `scripts/skydive_probe.py` (T3, user-run).
- Does the 3.3M KWS model hit "computah" reliably across accents? → T1 numbers.
- What state does Skydive's own "stop listening" leave it in, and how do we resume? → user's manual self-mute check.
- Can Skydive's state (listening / muted / working / review) be read from its Accessibility tree, and can its buttons be pressed with AXPress? → extended probe (user-run).
- Does a custom instruction like "stop listening when you finish a task" make Skydive mute itself reliably? → user test.

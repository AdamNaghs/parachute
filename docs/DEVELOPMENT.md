# Development

## Running from source

Source runs are for development. They can't type into Skydive, because the keyboard helper only answers the signed app in `/Applications`; use `--dry-run`, which prints Skydive actions instead of doing them.

You need an Apple silicon Mac, [uv](https://docs.astral.sh/uv/), the Xcode command line tools, and Microphone permission for the terminal you run it from.

```sh
git clone https://github.com/AdamNaghs/parachute && cd parachute
# On a network share (SMB), keep the virtualenv on local disk first:
#   mkdir -p ~/.venvs/parachute && ln -s ~/.venvs/parachute .venv
uv sync
scripts/fetch_models.sh        # wake-word and VAD models into parachute/models/
scripts/build_helpers.sh       # helpers/bin/micwatch (which processes use the mic)
cp parachute/config.example.toml config.toml

uv run parachute --dry-run                 # listen on the mic, print Skydive actions
uv run parachute --dry-run --wav clip.wav  # the same, from a 16 kHz WAV file
uv run parachute app --dry-run             # the same, with the menu bar item
uv run parachute report                    # usage report from the ledger
```

`./config.toml` is used when it exists; otherwise `~/.parachute/config.toml`. Every key is documented in [config.example.toml](../parachute/config.example.toml).

## Tests

```sh
uv run pytest
```

Tests never touch Skydive, the real microphone, the pasteboard, or your `~/.parachute`. UI code is tested through its pure parts (the menu model, the Settings values, the setup steps); windows are only ever built offscreen.

`scripts/accent_eval.py` compares speech models on synthetic commands in several macOS voices (word error rate, wake-word pass rate, latency). `scripts/skydive_probe.py` and `scripts/test_keyboard.sh` exercise a real Skydive and the real helper; run them only on purpose, with Skydive in front of you.

## Building the app

You need an Apple Developer ID Application certificate and a notarytool keychain profile named `briefcase-macOS-<TEAMID>`.

```sh
scripts/build_app.sh --team TEAMID --identity "Developer ID Application: Your Name (TEAMID)"
scripts/build_app.sh --team TEAMID --identity "…" --quick   # signed but not notarized: a test build in about half the time
scripts/build_app.sh --team TEAMID --print-plan   # show the steps without running them
```

It builds the keyboard helper for your Team ID and `micwatch`, fetches the models, and packages the app with [Briefcase](https://briefcase.readthedocs.io), dropping what the app never uses (torch, numba, llvmlite, scipy, Python's test suite, Tcl/Tk). Then it checks the bundle:

- **smoke:** the app's own Python imports every module Parachute loads;
- **launch guard:** the signed app refuses to run another module (see [SECURITY.md](SECURITY.md));
- the signature still verifies after both checks.

Finally it notarizes and staples the app, then builds, notarizes and staples `dist/Parachute-<version>.dmg`. The version comes from `pyproject.toml`. Without `--identity` you get an ad-hoc build for local checks; the launch-guard check is skipped there, because an ad-hoc app can't start.

**`--quick`** signs and checks everything as above, but skips Apple's notarization, which takes about 3 of a full build's 5 minutes. It writes `dist/Parachute-<version>-quick.dmg` and never the release name, because a quick build must not ship. It runs on your Mac, but the keyboard helper refuses an app without a notarization ticket, so Typed mode and instant one-breath commands don't work in it. Use quick builds for setup, Settings, menu and Voice-mode checks.

**Reusing dependencies:** a build reinstalls the app's dependencies (`briefcase create`) only when `pyproject.toml`, `uv.lock`, the app icon or the Briefcase or Python version changed since the last one, or when that build was notarized (re-signing would invalidate its stapled ticket). Otherwise it only replaces Parachute's own code (`briefcase update`). The build prints `create: reuse` or `create: clean (<reason>)`. **`--clean`** forces a full reinstall.

The keyboard helper only trusts the Team ID it was built for, so your build gets its own helper that only types for your build.

## Layout

| Path | What it is |
|---|---|
| `parachute/__main__.py` | the session state machine: wake → open Skydive → deliver → wait for the task → hide; the guard; the CLI |
| `parachute/audio.py`, `wake.py` | microphone capture, voice activity (Silero), the keyword spotter (sherpa-onnx) and the wake check |
| `parachute/stt.py` | the speech models (Parakeet, Whisper) behind one interface |
| `parachute/skydive.py` | everything that reads or drives Skydive through Accessibility |
| `parachute/keyboard.py`, `clipboard.py` | the keyboard helper's client, and the clipboard hand-off used to paste a command |
| `parachute/menubar.py`, `settings_window.py`, `setup.py` | the menu, the Settings window and the setup window |
| `parachute/config.py`, `settings.py` | `config.toml` and the menu's `settings.json` overrides |
| `parachute/ledger.py` | the usage ledger and report |
| `helpers/keyboard.cpp`, `micwatch.swift` | the root keyboard helper and the microphone watcher |
| `bundle/sitecustomize.py` | the launch guard |
| `scripts/` | model download, helper builds and installers, the app build, evaluation and probes |

## How it works

```mermaid
flowchart LR
  mic[Microphone] --> spot[Keyword spotter]
  spot -- fired --> rec[Record until silence]
  rec --> stt[Speech model]
  stt --> parse[Wake check + command]
  parse -- wake only --> voice[Open Skydive, mic on, chime; mute at end of speech]
  parse -- command, Typed --> type[Open Skydive, type it, verify, Return]
  parse -- stop --> stop[Stop the task, hide Skydive]
  voice --> wait[Wait for the task to end]
  type --> wait
  wait --> hide[Hide Skydive]
  watch[micwatch + Accessibility] --> guard[Guard: Skydive listening while idle and you're silent → mute]
```

- **Two-stage wake.** A tiny always-on keyword spotter fires on the wake word or its spellings. The speech model then transcribes the clip, and the wake word must start the text; this rejects most false triggers. Filler after the wake word ("Computah, uh") counts as the wake word alone.
- **Voice delivery.** Parachute opens Skydive, clears any old draft, waits until you've been quiet for a moment, turns on Skydive's microphone and chimes once it's listening. Its own voice-activity detector hears you finish, and it mutes Skydive straight away; Skydive still answers.
- **Typed delivery.** The command is flattened to one line of plain ASCII. The helper types its first character; once that is seen in Skydive's text box, the rest is pasted (Command-V) and your clipboard restored. The box is read back, and Return is pressed only on an exact match.
- **Done detection.** Skydive is working while its agent windows are on screen (cursor and overlay, CGWindow layers 105/106) or it shows a task title. Parachute hides it `done_grace_s` after the work ends, or `reply_linger_s` after it if Skydive drew an answer on screen.

## Skydive facts the code relies on

Verified against Skydive 26.1214 on macOS 27 (December 2026). A Skydive update can change any of them; `scripts/skydive_probe.py` re-checks most.

- Skydive is `~/.codex/skydive/Skydive.app` (`com.openai.sky.dive`). It has no API, URL scheme, AppleScript, wake word or idle timeout.
- **Billing** is by the second while Skydive is listening or acting. Listening counts even in silence.
- **Control+Space** opens Skydive (in whichever mode it was last in) and, after a task, hides it in about 0.75 s. It's ignored while Skydive is working.
- **The panel is driven through Accessibility**, which needs no keyboard focus. It lives under the window "Skydive Launcher":
  - the "Instructions" text area;
  - "Speak to Skydive", "Mute microphone" / "Unmute microphone";
  - "Stop Skydive".

  While listening, an element's value is 'Listening'. After a while in Voice the composer may collapse into a pill ("Expand voice input"), which has no text field.
- **Skydive ignores synthetic key events.** CGEvents never reach its text box, posted globally or to its process. Accessibility can set the text but can't submit it. Real HID input (the virtual keyboard) works.
- **Drafts persist** across hide and open, so Parachute clears the box before each command. **Context persists too:** a task can continue after a hide.
- **Skydive may start listening by itself** (for example after a typed command) and can be told "stop listening" by voice. Parachute decides from what it reads, never from what it last pressed.
- **Answers are drawn on screen** (CGWindow layer 102) and disappear when the panel hides.
- **Skydive's voice capture** shows in CoreAudio as `com.apple.replayd` capturing input; `micwatch` reports it.

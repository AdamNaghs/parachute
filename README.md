# Parachute

A local wake-word gate for OpenAI Skydive, the voice computer-control mode in the ChatGPT macOS app.

Parachute is an independent project. It is not affiliated with or endorsed by OpenAI; Skydive and ChatGPT are OpenAI products.

## What it saves, and why

Skydive bills your ChatGPT/Codex allowance by the second whenever it is **listening or acting**, and listening counts even while you say nothing. Typing a request also starts usage, but only for the time it takes Skydive to act on it. So most of the waste is Skydive listening while you're silent.

Parachute keeps Skydive off and listens on your Mac for the wake word **"Computah"**. Nothing billable happens until it hears the wake word. Then it:

1. records your command and transcribes it on-device with Whisper,
2. opens Skydive, switches it to **Typing** (so Skydive never listens) and types the command,
3. ends the session (minimizes or quits Skydive) when you say "Computah, stop" or after 20 s without a new command.

A **guard** also watches Skydive's microphone through CoreAudio. If Skydive is listening and you've been silent for 15 s, even in a session you opened by hand, Parachute switches it to Typing. If you tell Skydive "stop listening" yourself, Parachute logs it as `self_mute` and leaves it alone.

The wake word, transcription and guard all run on-device: sherpa-onnx for the wake word, Whisper large-v3-turbo (mlx-whisper) for speech-to-text. No API keys, and none of your ChatGPT usage.

## Requirements

- macOS 26+ on Apple Silicon, with Skydive (ChatGPT for macOS)
- Your administrator password once, to install the keyboard helper

## Install

1. Download `Parachute-<version>.dmg` from [Releases](https://github.com/AdamNaghs/parachute/releases), open it and drag **Parachute** to **Applications**. It must run from `/Applications`: the keyboard helper only types for that copy.
2. Open Parachute. A parachute icon appears in the menu bar, and **Set up Parachute** lists what's still missing. Click **Set Up** and Parachute asks for each in turn:
   - **Microphone**: allow it when macOS asks, so Parachute can hear the wake word.
   - **Accessibility**: macOS's prompt opens System Settings; turn on Parachute. It lets Parachute open Skydive and press its buttons.
   - **Keyboard helper**: enter your administrator password (see [Keyboard helper](#keyboard-helper)). If macOS then needs you to allow the driver, Parachute opens System Settings at Login Items & Extensions: under **Driver Extensions**, turn on **Karabiner-DriverKit-VirtualHIDDevice**. Parachute finishes the install by itself and asks for your password once more.
   - **Open Parachute when you log in**: leave it ticked to start Parachute with your Mac.
3. **Parachute is ready** appears. Say "Computah, open Safari".

Choose **Later** to skip setup for now; it comes back on the next launch. While something is missing, the menu has the same items: **Allow Accessibility…**, **Allow Microphone…** and **Install keyboard helper…**. **Open at login** is always there.

The Whisper model (about 1.5 GB) downloads the first time Parachute transcribes a command.

## Use it

Say "Computah, open Safari and go to apple.com". To end the session, say "Computah, stop" (or "cancel", "never mind", "that's all", "done"). Saying "Computah" alone plays a chime, and your next sentence is the command.

## Menu bar

The icon dims while Parachute is paused or stopped. The menu shows:

- what Parachute is doing: listening for the wake word, Skydive session open, Skydive working, paused, setup needed, or the last error. If its listener stops (for example after a microphone error), the menu says "Stopped" until you choose **Restart Parachute**;
- for today and the last 7 days: commands sent, minutes of Skydive usage Parachute saved, and minutes Skydive was billed (including listening outside Parachute, for example when you open Skydive by hand).

What you can change there:

- **Pause listening**: Parachute ignores the wake word, including "Computah, stop", until you resume. A session that's already open still closes when Skydive is done, and the guard still mutes a forgotten Skydive mic. The pause is remembered across restarts.
- **Wake word**: the wake word and its aliases (other spellings that also wake Parachute), and the stop phrases. If you change the word but leave the aliases as they were, the old aliases are cleared. Parachute checks that it can listen for every word before it saves. A new wake word or aliases restart Parachute; stop phrases apply at once.
- **While Skydive works**: `mic_while_busy` and `busy_wake` (see below).
- **Timing**: the pause that ends a command, how long to wait for a command after the wake word alone, how soon Skydive hides after a task, and how long answers stay on screen.
- **Speech recognition**: English or automatic language detection, words Whisper should spell right (Parachute adds the wake word to these by itself), and `app_vocab`.
- Prewarm, the listening guard, **Open at login**, **Edit config.toml…** for everything else, **Show log**, **Uninstall keyboard helper…**, **Restart Parachute** and **Quit Parachute**. Quit and Restart first end an open session the usual way (mute, then hide, unless Skydive is busy).

Parachute keeps its files in `~/.parachute`: `config.toml` (created by **Edit config.toml…**), `settings.json`, `ledger.jsonl` and `parachute.log`. Menu changes are saved to `settings.json` and applied over `config.toml`, which Parachute never rewrites. A setting in settings.json wins over the same setting in config.toml; delete its key (or the whole file) to go back to config.toml. Everything except the wake word and aliases applies at once. A bad value is ignored with a log line; a wake word that Parachute can't listen for falls back to the one in config.toml.

## Recommended Skydive settings

In Skydive's settings:

- **Model speed: Default.** Fastest costs about 10x as much per minute (about 500 credits a minute, against 50 at Default).
- **Action speed: try Fast.** Shorter tasks mean fewer billed seconds. Switch back if it starts making mistakes.
- **Custom instructions** (Skydive settings → Custom instructions → Edit), paste exactly:

  > When you've finished a task, stop listening. I'll wake you when I need you again.

Four Parachute options in `config.toml` (all four are also in the menu bar):

- `mic_while_busy` (`[skydive]`): whether Skydive's microphone is on while it works on a task.
  - `"off"` (default): Skydive can't hear you while it works. Say "Computah" to add to the task; `busy_wake` decides what happens next.
  - `"on"`: Parachute turns Skydive's microphone on once the task starts, so you can just talk to add to it, and turns it off when the task ends. Skydive hears everything said near the Mac during the task, and listening may use extra Skydive usage.
- `busy_wake` (`[skydive]`): what "Computah" does while Skydive is still working on a task.
  - `"listen"` (default) turns on Skydive's microphone, so you can add to the task out loud. "Computah, stop" still stops it.
  - `"queue"` holds your command and sends it as soon as the task finishes.
- `prewarm` (`[skydive]`): opens Skydive in Typing mode while Whisper transcribes, so the command is sent sooner. It is off by default because a false wake-word trigger would also open Skydive; Parachute closes it again and logs `prewarm_wasted`, which the usage report counts. It is safe to enable after the calibration step below.
- `app_vocab` (`[stt]`, off by default): adds the names of the apps in `/Applications` and `~/Applications` to Whisper's prompt, so it can spell unusual app names. On the built-in accent test it raised the word error rate from 1.5% to 4.1% (Whisper copies the list's Title Case and runs words together, e.g. "OpenSafari"), so turn it on only if Whisper keeps mishearing one of your apps.

## Changing the wake word

In the menu bar (**Wake word ▸**), or in `config.toml`: set `word` under `[wake]` and restart. No training is needed:

```toml
[wake]
word = "jarvis"
aliases = []
```

Most of the recall for "computah" comes from its common-English aliases "computer" and "compute". The spotter matches the word's own spelling only about 7% of the time, and Whisper usually writes it as "Computer". A custom word with no common-English look-alike may trigger less reliably, so give it `aliases` (other ways to spell it). `boost` and `threshold` tune how easily the spotter fires.

## Calibration: does an idle Skydive bill?

It isn't known yet whether Skydive bills while it is open or minimized in Typing mode with no task. Check once:

1. Open Skydive, switch it to Typing (Command+D) and give it no task.
2. Leave it idle for 10 minutes while you watch the ChatGPT usage meter.
3. If the meter doesn't move, set `end_action = "minimize"` under `[skydive]` (fastest to reopen). If it moves, use `minimize_verified` (the default: minimizes, then checks the mic is off and escalates if not) or `quit`.

## Keyboard helper

Skydive only accepts keystrokes that come from a keyboard, so Parachute types your command through a virtual keyboard: Karabiner's DriverKit virtual HID device, driven by a small root helper (`helpers/keyboard.cpp`). Installing it (from setup, or **Install keyboard helper…**):

1. installs Karabiner-DriverKit-VirtualHIDDevice 9.0.0, downloaded from GitHub and checked against a fixed checksum. It skips this if the driver or Karabiner-Elements is already there.
2. activates the driver. macOS may ask you to allow it under **System Settings > General > Login Items & Extensions > Driver Extensions**.
3. copies the helper from Parachute.app to `/Library/Application Support/parachute/`, owned by root.
4. registers the virtual keyboard as a US (ANSI) keyboard, so macOS doesn't open Keyboard Setup Assistant every time it appears.
5. starts the helper, plus Karabiner's background service if Karabiner-Elements isn't installed, as LaunchDaemons (`io.github.adamnaghs.parachute.*`).
6. checks that the helper answers.

macOS lists two new items under System Settings > General > Login Items & Extensions > Allow in the Background:

- **Fumihiko Takayama**: Karabiner's developer, who signed its background service.
- **parachute-keyboard**: the helper.

Both must stay on for typing to work. **Uninstall keyboard helper…** in the menu removes the helper, its background items, and the driver and keyboard-type entry if Parachute added them (macOS asks you to approve removing the driver). It never touches Karabiner-Elements.

How Parachute uses it:

- Commands are converted to plain ASCII on one line first: accents stripped, smart quotes straightened, emoji dropped.
- Parachute types the first character and checks that it landed in Skydive's text box before typing the rest. It presses Enter only if the box then holds exactly your command.
- If anything lands elsewhere, Parachute deletes the stray character and doesn't submit.
- Keep the **ABC / U.S.** input source. On other layouts the typed text won't match, so nothing is submitted.

**Who can use it.** The helper only takes commands from Parachute: the copy at `/Applications/Parachute.app`, signed by its developer and notarized by Apple. It checks the caller's code signature on every connection, so no other program, even one running as you, can make it type. It types only printable characters, Return, Backspace and Command-V (paste), and never logs what it types; its log is `/Library/Logs/parachute-keyboard.log`.

That doesn't close every gap: a program running as you could still try to steer what Parachute hears, for example through a fake microphone or by swapping the Whisper model in your user folder. Parachute still only ever submits to Skydive, flattens the text to one line, and presses Enter only if Skydive's text box holds exactly that text. That's about the same reach such a program would have by playing audio to Skydive directly.

## Usage report

Every event goes to `~/.parachute/ledger.jsonl`, and the menu shows the totals. From a source checkout, `uv run parachute report` prints, for today and the last 7 days: sessions, minutes Skydive was open, minutes Skydive was listening (inside and outside Parachute's sessions), guard interventions, false triggers, and prewarms that were wasted (Skydive opened for a false trigger).

## Running from source

Source runs can't type into Skydive: the keyboard helper only answers the signed app. They're for development, with `--dry-run`, which prints Skydive actions instead of doing them. You need [uv](https://docs.astral.sh/uv/), the Xcode command line tools, and Microphone permission for the terminal app you run it from.

```sh
git clone https://github.com/AdamNaghs/parachute && cd parachute
# On a network share (SMB), keep the virtualenv on local disk first:
#   mkdir -p ~/.venvs/parachute && ln -s ~/.venvs/parachute .venv
uv sync
scripts/fetch_models.sh        # wake-word and VAD models into parachute/models/
scripts/build_helpers.sh       # builds helpers/bin/micwatch (reads which apps use the mic)
cp parachute/config.example.toml config.toml

uv run parachute --dry-run                 # listen on the mic, print Skydive actions
uv run parachute --dry-run --wav clip.wav  # same, from a 16 kHz WAV file
uv run parachute app --dry-run             # same, with the menu bar item
uv run parachute report                    # the usage report
```

To build your own signed app, you need an Apple Developer ID Application certificate and a notarytool keychain profile named `briefcase-macOS-<TEAMID>`:

```sh
scripts/build_app.sh --team TEAMID --identity "Developer ID Application: Your Name (TEAMID)"
```

The keyboard helper is compiled for your Team ID, so it only types for your build.

## How it works

See [docs/PLAN.md](docs/PLAN.md) for the verified Skydive facts, the architecture and the task specs.

## License

Apache License 2.0. Copyright 2026 AdamNaghs. See [LICENSE](LICENSE).

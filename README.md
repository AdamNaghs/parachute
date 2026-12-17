# parachute

A local wake-word gate for OpenAI Skydive, the voice computer-control mode in the ChatGPT macOS app.

parachute is an independent project. It is not affiliated with or endorsed by OpenAI; Skydive and ChatGPT are OpenAI products.

## What it saves, and why

Skydive bills your ChatGPT/Codex allowance by the second whenever it is **listening or acting**, and listening counts even while you say nothing. Typing a request also starts usage, but only for the time it takes Skydive to act on it. So most of the waste is Skydive listening while you're silent.

`parachute` keeps Skydive off and listens on your Mac for the wake word **"Computah"**. Nothing billable happens until it hears the wake word. Then it:

1. records your command and transcribes it on-device with Whisper,
2. opens Skydive, switches it to **Typing** (so Skydive never listens) and types the command,
3. ends the session (minimizes or quits Skydive) when you say "Computah, stop" or after 20 s without a new command.

A **guard** also watches Skydive's microphone through CoreAudio. If Skydive is listening and you've been silent for 15 s, even in a session you opened by hand, parachute switches it to Typing. If you tell Skydive "stop listening" yourself, parachute logs it as `self_mute` and leaves it alone.

The wake word, transcription and guard all run on-device: sherpa-onnx for the wake word, Whisper large-v3-turbo (mlx-whisper) for speech-to-text. No API keys, and none of your ChatGPT usage.

> [!WARNING]
> Without `--dry-run`, parachute sends **real keystrokes** (Control+Space, Command+D, typed text, Return, Esc). Run it live only after you've run `scripts/skydive_probe.py` and the focus guard has been added to `skydive._press`. Until then, use `--dry-run`.

## Requirements

- macOS 26+ on Apple Silicon, with Skydive (ChatGPT for macOS)
- [uv](https://docs.astral.sh/uv/) and the Xcode command line tools
- Admin rights once, to install the keyboard helper (see below)

## Install

```sh
git clone https://github.com/AdamNaghs/parachute && cd parachute
# On a network share (SMB), keep the virtualenv on local disk first:
#   mkdir -p ~/.venvs/parachute && ln -s ~/.venvs/parachute .venv
uv sync
scripts/fetch_models.sh        # wake-word and VAD models into models/
scripts/build_helpers.sh       # builds helpers/bin/micwatch (reads which apps use the mic)
cp parachute/config.example.toml config.toml
```

The Whisper model (about 1.5 GB) downloads on the first run.

### Keyboard helper (one-time, needs your admin password)

Skydive only accepts keystrokes that come from a keyboard, so parachute types your command through a virtual keyboard: Karabiner's DriverKit virtual HID device, driven by a small root helper (`helpers/keyboard.cpp`).

```sh
sudo scripts/setup_keyboard.sh      # about two minutes; safe to re-run
sudo scripts/uninstall_keyboard.sh  # removes everything setup added
```

Setup:

1. installs Karabiner-DriverKit-VirtualHIDDevice 9.0.0, checksum-verified. It skips this if the driver or Karabiner-Elements is already there.
2. activates the driver. When asked, approve it in **System Settings > General > Login Items & Extensions > Driver Extensions**.
3. builds the helper and installs a root-owned copy in `/Library/Application Support/parachute/`.
4. registers the virtual keyboard as a US (ANSI) keyboard, so macOS doesn't open Keyboard Setup Assistant every time it appears.
5. starts the helper, plus Karabiner's background service if Karabiner-Elements isn't installed, as LaunchDaemons (`io.github.adamnaghs.parachute.*`).
6. checks that the helper answers.

Uninstall removes the driver and the keyboard-type entry only if setup added them. It never touches Karabiner-Elements.

macOS will list two new items under System Settings > General > Login Items & Extensions > Allow in the Background:

- **Fumihiko Takayama**: Karabiner's developer, who signed its background service.
- **parachute-keyboard**: the helper.

Both must stay on for typing to work.

How parachute uses it:

- Commands are converted to plain ASCII first: accents stripped, smart quotes straightened, emoji dropped.
- parachute types the first character and checks that it landed in Skydive's text box before typing the rest. It presses Enter only if the box then holds exactly your command.
- If anything lands elsewhere, parachute deletes the stray character and doesn't submit.
- Keep the **ABC / U.S.** input source. On other layouts the typed text won't match, so nothing is submitted.

**Trade-off to know about.** Only your account can use the helper: its socket is `/var/run/parachute-keyboard.sock`, mode 0600, and it checks the caller's user id. But any program running as you can ask it to type, which normally needs Accessibility permission. Karabiner-Elements has the same property. The helper only types printable characters, Return, Backspace and Command-V (paste), and never logs what it types; its log is `/Library/Logs/parachute-keyboard.log`. Because of Command-V, such a program could also paste whatever it puts on the clipboard, including line breaks, into the app in front. If that trade-off isn't right for you, don't install it, or remove it with the uninstall script.

The signed parachute.app (see Releases) installs a stricter helper, which only accepts parachute.app signed by its developer and installed in `/Applications`. It doesn't close every gap: a program running as you can still try to steer what parachute hears, for example through a fake microphone or by swapping its speech model. parachute still only ever submits to Skydive. Text is flattened to one line, and Enter is pressed only if Skydive's text box holds exactly that text. That's about the same reach such a program would have by playing audio to Skydive directly.

## Permissions

In System Settings > Privacy & Security, give the terminal app you run parachute from:

- **Microphone**, to hear the wake word.
- **Accessibility**, to read Skydive's state, press its buttons, and open or hide it with Control+Space. Without it, parachute stops with an error that says where to grant it.

## Run

```sh
uv run parachute --dry-run                 # listen on the mic, print Skydive actions instead of doing them
uv run parachute --dry-run --wav clip.wav  # same, from a 16 kHz WAV file
uv run parachute                           # live (see the warning above)
uv run parachute app                       # live, with a menu bar item
```

Say "Computah, open Safari and go to apple.com". To end the session, say "Computah, stop" (or "cancel", "never mind", "that's all", "done"). Saying "Computah" alone plays a chime, and your next sentence is the command.

## Menu bar

`parachute app` adds a parachute icon to the menu bar; `parachute` (or `parachute run`) is the same without it. The icon dims while parachute is paused or stopped. The menu shows:

- what parachute is doing: listening for the wake word, Skydive session open, Skydive working, paused, or the last error. If its listener stops (for example after a microphone error), the menu says "Stopped" until you choose **Restart parachute**;
- for today and the last 7 days: commands sent, minutes of Skydive usage parachute saved, and minutes Skydive was billed (including listening outside parachute, for example when you open Skydive by hand).

What you can change there:

- **Pause listening**: parachute ignores the wake word, including "Computah, stop", until you resume. A session that's already open still closes when Skydive is done, and the guard still mutes a forgotten Skydive mic. The pause is remembered across restarts.
- **Wake word**: the wake word and its aliases (other spellings that also wake parachute), and the stop phrases. If you change the word but leave the aliases as they were, the old aliases are cleared. parachute checks that it can listen for every word before it saves. A new wake word or aliases restart parachute; stop phrases apply at once.
- **While Skydive works**: `mic_while_busy` and `busy_wake` (see below).
- **Timing**: the pause that ends a command, how long to wait for a command after the wake word alone, how soon Skydive hides after a task, and how long answers stay on screen.
- **Speech recognition**: English or automatic language detection, words Whisper should spell right (parachute adds the wake word to these by itself), and `app_vocab`.
- Prewarm, the listening guard, **Edit config.toml…** for everything else, **Restart parachute** and **Quit parachute**. Quit and Restart first end an open session the usual way (mute, then hide, unless Skydive is busy).

Menu changes are saved to `~/.parachute/settings.json` and applied over `config.toml`, which parachute never rewrites. A setting in settings.json wins over the same setting in config.toml; delete its key (or the whole file) to go back to config.toml. Everything except the wake word and aliases applies at once. A bad value is ignored with a log line; a wake word that parachute can't listen for falls back to the one in config.toml.

## Usage report

Every event goes to `~/.parachute/ledger.jsonl`. To see the totals:

```sh
uv run parachute report
```

This prints, for today and the last 7 days: sessions, minutes Skydive was open, minutes Skydive was listening (inside and outside parachute's sessions), guard interventions, false triggers, and prewarms that were wasted (Skydive opened for a false trigger).

## Recommended Skydive settings

In Skydive's settings:

- **Model speed: Default.** Fastest costs about 10x as much per minute (about 500 credits a minute, against 50 at Default).
- **Action speed: try Fast.** Shorter tasks mean fewer billed seconds. Switch back if it starts making mistakes.
- **Custom instructions** (Skydive settings → Custom instructions → Edit), paste exactly:

  > When you've finished a task, stop listening. I'll wake you when I need you again.

Four parachute options in `config.toml` (all four are also in the menu bar):

- `mic_while_busy` (`[skydive]`): whether Skydive's microphone is on while it works on a task.
  - `"off"` (default): Skydive can't hear you while it works. Say "Computah" to add to the task; `busy_wake` decides what happens next.
  - `"on"`: parachute turns Skydive's microphone on once the task starts, so you can just talk to add to it, and turns it off when the task ends. Skydive hears everything said near the Mac during the task, and listening may use extra Skydive usage.
- `busy_wake` (`[skydive]`): what "Computah" does while Skydive is still working on a task.
  - `"listen"` (default) turns on Skydive's microphone, so you can add to the task out loud. "Computah, stop" still stops it.
  - `"queue"` holds your command and sends it as soon as the task finishes.
- `prewarm` (`[skydive]`): opens Skydive in Typing mode while Whisper transcribes, so the command is sent sooner. It is off by default because a false wake-word trigger would also open Skydive; parachute closes it again and logs `prewarm_wasted`, which `parachute report` counts. It is safe to enable after the calibration step below.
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

## How it works

See [docs/PLAN.md](docs/PLAN.md) for the verified Skydive facts, the architecture and the task specs.

## License

Apache License 2.0. Copyright 2026 AdamNaghs. See [LICENSE](LICENSE).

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

## Install

```sh
git clone https://github.com/AdamNaghs/parachute && cd parachute
# On a network share (SMB), keep the virtualenv on local disk first:
#   mkdir -p ~/.venvs/parachute && ln -s ~/.venvs/parachute .venv
uv sync
scripts/fetch_models.sh        # wake-word and VAD models into models/
scripts/build_helpers.sh       # builds helpers/bin/micwatch (reads which apps use the mic)
cp config.example.toml config.toml
```

The Whisper model (about 1.5 GB) downloads on the first run.

## Permissions

In System Settings > Privacy & Security, give the terminal app you run parachute from:

- **Microphone**, to hear the wake word.
- **Accessibility**, to send keystrokes to Skydive. Without it, parachute stops with an error that says where to grant it.

## Run

```sh
uv run parachute --dry-run                 # listen on the mic, print Skydive actions instead of doing them
uv run parachute --dry-run --wav clip.wav  # same, from a 16 kHz WAV file
uv run parachute                           # live (see the warning above)
```

Say "Computah, open Safari and go to apple.com". To end the session, say "Computah, stop" (or "cancel", "never mind", "that's all", "done"). Saying "Computah" alone plays a chime, and your next sentence is the command.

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

Two parachute options in `config.toml`:

- `prewarm` (`[skydive]`): opens Skydive in Typing mode while Whisper transcribes, so the command is sent sooner. It is off by default because a false wake-word trigger would also open Skydive; parachute closes it again and logs `prewarm_wasted`, which `parachute report` counts. It is safe to enable after the calibration step below.
- `app_vocab` (`[stt]`, on by default): adds the names of the apps in `/Applications` and `~/Applications` to Whisper's prompt, so it can spell unusual app names. On the built-in accent test it raised the word error rate from 1.5% to 4.1% (Whisper copies the list's Title Case and runs words together, e.g. "OpenSafari"), so set `app_vocab = false` unless Whisper keeps mishearing one of your apps.

## Changing the wake word

In `config.toml`, set `word` under `[wake]` and restart. No training is needed:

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

MIT. See [LICENSE](LICENSE).

# Security

Parachute holds two powerful macOS permissions and, optionally, a root helper that can type. This page explains what each one is for, how they're protected, and what they don't protect against.

## Reporting a vulnerability

Please report it privately through GitHub: the repository's **Security** tab → **Report a vulnerability**. Don't open a public issue.

## Permissions

| Permission | Why Parachute needs it |
|---|---|
| Microphone | to hear the wake word. Audio is processed on your Mac and never sent anywhere. |
| Accessibility | to open Skydive, read its state (listening, working) and press its buttons (microphone, stop). |
| Keyboard helper (optional, admin password) | to type commands into Skydive, which ignores synthetic key events. |

Parachute doesn't need Screen Recording, Full Disk Access or Input Monitoring.

## What leaves your Mac

- Nothing you say, and no transcripts or usage data.
- The speech model is downloaded from Hugging Face (`mlx-community/parakeet-tdt-0.6b-v3` or `mlx-community/whisper-large-v3-turbo`), and Hugging Face may be checked for updates when Parachute starts.
- If you install the keyboard helper: Karabiner-DriverKit-VirtualHIDDevice 9.0.0 is downloaded from GitHub and checked against a fixed SHA-256 before it's installed.

## The keyboard helper

The helper (`helpers/keyboard.cpp`) runs as root, because driving the virtual HID keyboard needs root. It is the most sensitive part of Parachute, so it trusts almost nothing:

- **One caller.** On every connection it checks the caller's code signature: the identifier `io.github.adamnaghs.parachute`, the developer's Team ID, Apple notarization, and that the caller's executable is exactly `/Applications/Parachute.app`. Any other program, even one running as you, is refused. A copy of Parachute run from anywhere else can't use it either.
- **A small vocabulary.** It types printable ASCII, Return, Backspace and Command-V, and nothing else: no other modifiers, shortcuts or function keys.
- **No logging of content.** Its log (`/Library/Logs/parachute-keyboard.log`) records connections and errors, never what it types.
- **Verified submission.** Parachute types the first character and checks it landed in Skydive's text box. It pastes the rest from the clipboard (marked transient and kept off Universal Clipboard), then puts your clipboard back. It presses Return only if the box then holds exactly the command. Anything that lands elsewhere is deleted and nothing is submitted.

The helper is built for one Team ID, so a build signed by someone else gets its own helper that only trusts that build.

## The app

- **Launch guard.** The app's launcher (from Briefcase) lets whoever starts it choose which bundled Python module runs. Left open, any program could start the signed Parachute running its own code, inheriting Parachute's Microphone and Accessibility permissions and passing the helper's signature check. A guard that runs before any module refuses to start unless the module is Parachute's own, and every signed build checks that it does.
- **Isolated Python.** The app's Python ignores `PYTHONPATH`, `PYTHONSTARTUP` and the other `PYTHON*` variables, doesn't parse interpreter options from its arguments, and loads code only from inside the signed app bundle.
- **Two speech models only.** Both `settings.json` and `config.toml` accept only the two supported model ids. Hugging Face environment variables (`HF_ENDPOINT`, `HF_HOME` and the like) are cleared at startup, so they can't point Parachute at another model server or folder.
- **Pinned, verified models.** Each speech model is pinned to an exact Hugging Face revision, with the size and SHA-256 of every file Parachute loads ([parachute/models.py](../parachute/models.py)). Before every load Parachute checks each file and then loads from those verified files, never by name. If anything doesn't match, it refuses to load, says so in the menu, and downloads the files again on the next start.
- **Safe model formats.** The model loaders read JSON, safetensors, npz, ONNX and plain text. Nothing they load is unpickled or executed. The wake-word and voice-activity models ship inside the signed app.

## Known limits

Parachute protects you from other programs *using its permissions*. It can't fully protect against a program that already runs as you and sets out to steer what Parachute hears:

- **Model files.** The downloaded speech models live in `~/.cache/huggingface`, which any program running as you can write to. Parachute verifies every file before it loads it, but about a second passes between the check and the load. A program that swapped a file in exactly that window could make Parachute "hear" something you didn't say. Winning that race is much harder than the other options such a program has (below).
- **Audio.** Such a program could play audio, or install a virtual microphone, to say the wake word and a command. That is about the same reach it would have by playing audio to Skydive directly.
- **Your files.** `~/.parachute` (settings, config, log, usage history) is yours and readable by programs running as you. The usage history contains the text of transcribed commands; debug logging, when on, writes what the speech model heard.
- **Screen capture.** The box below Skydive that shows what you say appears in screenshots, recordings and screen sharing; macOS no longer lets an app keep a window out of them. Turn it off with Settings → General → Show what you say.

Whatever Parachute is made to hear, it only ever delivers it to Skydive: as one line of plain text, and only if Skydive's text box then holds exactly that text.

<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.png">
    <img src="docs/assets/banner-light.png" alt="Parachute" height="72">
  </picture>
</h1>

<p align="center">
  <a href="https://github.com/AdamNaghs/parachute/actions/workflows/test.yml"><img src="https://img.shields.io/github/actions/workflow/status/AdamNaghs/parachute/test.yml?branch=main&label=CI&logo=github" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License: Apache 2.0"></a>
  <img src="https://img.shields.io/badge/macOS-14.2%2B-black?logo=apple" alt="macOS 14.2+">
  <img src="https://img.shields.io/badge/Apple%20silicon-required-black" alt="Apple silicon required">
</p>

<p align="center">A wake word for OpenAI Skydive. Skydive stays off until you call it, so it only uses your allowance while it's working for you.</p>

Parachute is an independent project. It is not affiliated with or endorsed by OpenAI; Skydive and ChatGPT are OpenAI products.

## Why

Skydive bills your ChatGPT/Codex allowance by the second whenever it is **listening or acting**, and listening counts even while you say nothing. Leave it open between tasks and the allowance drains while you're silent.

Parachute sits in the menu bar and listens on your Mac for **"Computah"**. Listening for the wake word happens entirely on your Mac and costs nothing. When it hears the wake word, it:

1. opens Skydive and turns on its microphone, then plays a chime;
2. lets Skydive hear your command, and mutes it the moment you stop talking;
3. hides Skydive a few seconds after the task ends (longer if Skydive left an answer on screen for you to read).

A **guard** also mutes Skydive whenever it's listening while idle and you've been silent for 15 seconds, even in a session you opened by hand.

## Requirements

- A Mac with Apple silicon, with Skydive installed. Parachute itself needs macOS 14.2 or later.
- About 3 GB of free disk space for the speech model, which downloads on first launch.
- Your administrator password, only if you install the optional [keyboard helper](#keyboard-helper-optional).

## Install

1. Download `Parachute-<version>.dmg` from [Releases](https://github.com/AdamNaghs/parachute/releases), open it and drag **Parachute** to **Applications**.
2. Open Parachute. A parachute appears in the menu bar, and the **Welcome to Parachute** window lists what it needs. Each row ticks itself off as you allow it:
   - **Microphone**, to hear the wake word. Audio never leaves your Mac.
   - **Accessibility**, to open Skydive and press its buttons. Click **Allow…**, turn on Parachute in System Settings, and Parachute restarts itself.
   - **Keyboard helper** (optional), see [below](#keyboard-helper-optional).
   - **Open at login**, on by default.
3. Click **Done**. **Later** closes the window; **Finish Setup…** in the menu brings it back.
4. Wait for the menu to change from "Downloading speech model…" to **Listening for "computah"**. The default model is about 2.5 GB.

## Use it

Say **"Computah"**, wait for the chime, then say your command: "open Safari and go to apple.com". Skydive hears you directly and starts working.

- **Stop:** "Computah, stop" (or cancel, never mind, that's all, done) stops the task and hides Skydive.
- **While Skydive works:** say "Computah" to turn its microphone back on and add to the task. In Settings you can make it queue your command until the task ends instead, or keep the microphone on for the whole task.
- **In one breath:** "Computah, open Safari" without waiting for the chime works if the keyboard helper is installed (Parachute types it). Otherwise Parachute chimes and asks you to say the command again.
- **See what you say:** whenever Parachute types a command for you, a small box just below Skydive shows your words as you speak (with Whisper, once you've finished). Turn it off with **Settings → General → Show what you say**.

### Voice or Typed

**Settings → General → Delivery** decides who listens to your command: Skydive itself (Voice) or Parachute (Typed).

| | Voice (default) | Typed |
|---|---|---|
| "Computah", chime, then your command | Skydive's microphone turns on and **Skydive hears you**. Parachute mutes it the moment you stop. | **Parachute hears you**, transcribes it on your Mac and types it into Skydive. Skydive never listens. |
| "Computah, open Safari" in one breath | Parachute types it, as in Typed (needs the keyboard helper; without it, Parachute asks you to say it again after the chime) | Parachute types it |
| Who understands your words | Skydive's own speech recognition | Parachute's speech model (Parakeet or Whisper) |
| Keyboard helper | optional (only for one-breath commands) | required |
| Billing | Skydive listens for a few seconds per command | a few seconds less: no listening |
| What reaches Skydive | exactly what you said | one line of plain text: accents and emoji removed, up to about 15 seconds of speech |
| You can see what was sent | no (Skydive heard it) | yes, in Skydive's text box |

In both modes, saying "Computah" again while Skydive works turns its microphone back on so you can add to the task (**Settings → Skydive** can change this).

**Pick Voice** if you don't want to install the keyboard helper, or Skydive understands you better than Parachute's speech model does. **Pick Typed** for the smallest bill and to see exactly what was sent.

### Speech model

Parachute uses a speech model on your Mac to confirm the wake word (and, in Typed mode, to transcribe your command). Choose it under **Speech Model** in the menu or **Settings → Speech**; switching restarts Parachute and downloads the new model the first time.

| | Parakeet v3 (default) | Whisper large-v3-turbo |
|---|---|---|
| Speed | about 3× faster | |
| Accuracy | good; weaker with strong accents | most accurate |
| Languages | English and 24 European languages | 99 languages |
| Download / memory | 2.5 GB / 1 GB | 1.6 GB / 1.8 GB |

## Menu and Settings

The menu shows what Parachute is doing, and how many commands you sent, minutes of Skydive usage it saved and minutes Skydive was billed, today and over the last 7 days. From there: **Pause Listening**, **Delivery**, **Speech Model**, **Settings…** (⌘,), **Show Log**, **Restart Parachute** and **Quit Parachute**.

**Settings** has five tabs:

- **General:** open at login, pause, delivery, the box that shows what you say, and this week's usage.
- **Wake Word:** the wake word, other spellings to accept, stop phrases, how long to wait for a command after the chime, and the pause that ends a command.
- **Speech:** the speech model, language, words it should spell right (names like Xcode or Nimbalyst), and whether to learn your installed apps' names.
- **Skydive:** the microphone while Skydive works, how soon Skydive hides after a task, how long answers stay on screen, opening Skydive early, and the guard.
- **Advanced:** the keyboard helper, debug logging, the log and config file, and reset.

Settings apply at once, except the wake word and speech model, which restart Parachute.

### Changing the wake word

**Settings → Wake Word**: type a new word, add other spellings the speech model might hear for it under **Also accept**, then **Save and Restart**. No training needed. A made-up word with no common-English look-alike triggers less reliably, so give it a few spellings; most of "computah"'s reliability comes from its spellings "computer" and "compute".

## Recommended Skydive settings

In Skydive's own settings:

- **Model speed: Default.** Fastest costs about 10× as much per minute.
- **Action speed: try Fast.** Shorter tasks bill fewer seconds; switch back if it makes mistakes.
- **Custom instructions:** "When you've finished a task, stop listening. I'll wake you when I need you again."

## Keyboard helper (optional)

Skydive only accepts keystrokes from a real keyboard, so to type a command Parachute uses a virtual keyboard: Karabiner's DriverKit virtual HID device, driven by a small helper that runs as root. You need it for **Typed** delivery and for one-breath commands; Voice works without it.

Install it from the setup window or **Settings → Advanced**. It asks for your administrator password, and macOS may ask you to allow the driver under **System Settings → General → Login Items & Extensions → Driver Extensions**. Two items appear under **Allow in the Background**, "Fumihiko Takayama" (Karabiner's developer) and "parachute-keyboard"; both must stay on.

The helper only types for the signed, notarized copy of Parachute in `/Applications`; no other program can make it type. It types only plain characters, Return, Backspace and paste, and never logs what it types. Parachute pastes most of the command through the clipboard and then puts your clipboard back, and presses Return only if Skydive's text box holds exactly your command. Details in [SECURITY.md](docs/SECURITY.md).

**Uninstall…** in Settings → Advanced removes the helper and, if Parachute installed them, the driver and its keyboard-type entry. It never touches Karabiner-Elements.

## Privacy

- Wake-word listening, speech recognition and the guard all run on your Mac. Parachute sends no audio, text or usage data anywhere.
- It connects to the internet only to download the speech model from Hugging Face (and check it for updates), and to download Karabiner's driver from GitHub if you install the keyboard helper.
- Its files are in `~/.parachute`: `settings.json` (your Settings), `config.toml` (only if you open **Edit config.toml…**), `parachute.log`, and `ledger.jsonl`, the usage history behind the menu's numbers. The ledger stores the text of each command Parachute transcribed and of rejected wake words, on your Mac only.
- **Debug logging** (Settings → Advanced) also writes what the speech model heard to the log. It's off by default; turn it off again when you're done.
- **The box that shows what you say** is a normal window, so it appears in screenshots, recordings and screen sharing (macOS no longer lets an app hide a window from capture). Turn it off in Settings → General before you share your screen if that matters.

## Troubleshooting

- **Nothing happens after allowing Accessibility:** Parachute restarts itself once you allow it. If the menu still says setup is needed, choose **Restart Parachute**.
- **The wake word isn't heard, or fires by mistake:** start with the wake word: anything you say in the second or two before it makes Parachute ignore the whole thing. If that's not it, add spellings under **Also accept**, or try the other speech model. **Debug logging** shows what the model heard and why each wake was accepted or rejected.
- **The old icon still shows after an update:** macOS caches app icons; it updates after you log out and back in.

## Uninstall

1. If you installed the keyboard helper: **Settings → Advanced → Uninstall…**.
2. Turn off **Open at login** (Settings → General), then quit Parachute and drag it from Applications to the Trash.
3. Optionally delete `~/.parachute`, and the speech models in `~/.cache/huggingface/hub` (`models--mlx-community--parakeet-tdt-0.6b-v3`, `models--mlx-community--whisper-large-v3-turbo`).
4. Remove Parachute from **System Settings → Privacy & Security → Accessibility** and **Microphone**.

## More

- [SECURITY.md](docs/SECURITY.md): permissions, the keyboard helper's trust model, and known limits.
- [DEVELOPMENT.md](docs/DEVELOPMENT.md): running from source, tests, building the app, and how Parachute drives Skydive.

## Credits

- Parachute icon: [Phosphor Icons](https://phosphoricons.com) (MIT).
- Parakeet TDT 0.6B v3 (the default speech model, downloaded on first launch) is © NVIDIA, licensed [CC BY 4.0](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3); MLX conversion by mlx-community; [parakeet-mlx](https://github.com/senstella/parakeet-mlx) is Apache-2.0.
- [Whisper](https://github.com/openai/whisper) (MIT), run with [mlx-whisper](https://github.com/ml-explore/mlx-examples) on [MLX](https://github.com/ml-explore/mlx) (MIT).
- Wake word and voice activity: [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) (Apache-2.0) and [Silero VAD](https://github.com/snakers4/silero-vad) (MIT).
- Virtual keyboard: [Karabiner-DriverKit-VirtualHIDDevice](https://github.com/pqrs-org/Karabiner-DriverKit-VirtualHIDDevice) by pqrs.org.

## License

Apache License 2.0. Copyright 2026 AdamNaghs. See [LICENSE](LICENSE).

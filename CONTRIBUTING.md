# Contributing

Thanks for helping with Parachute. Bug reports from real voices and real Macs are the most useful thing right now.

## Reporting a bug

Open an issue with the **Bug report** template. It asks for your macOS version, the Parachute version, the speech model, and Voice or Typed mode.

**If the wake word misses or fires by mistake,** also say how you said it, roughly how often it happens, and what was going on around you (quiet room, TV, music).

**Keep private things out of issues.** Parachute's log (`~/.parachute/parachute.log`) and ledger (`~/.parachute/ledger.jsonl`) contain the text of your commands, and with **Debug logging** on, everything the speech model heard. Paste only the lines that matter, and remove anything you wouldn't post publicly.

**Security problems** go through private reporting instead of a public issue: see [SECURITY.md](docs/SECURITY.md).

## Working on the code

1. Read [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md): it covers running from source, the tests, building the app and how Parachute works.
2. Run `uv run pytest` before you open a pull request, and add a test for any new behaviour. The tests use fakes, so they never drive Skydive, your microphone or your clipboard.
3. Keep pull requests small and focused. Describe what changed and how you tested it, especially anything you checked by hand with Skydive.

Issues labelled [help wanted](https://github.com/AdamNaghs/parachute/labels/help%20wanted) are good places to start.

## License

Parachute is licensed under the [Apache License 2.0](LICENSE). Unless you say otherwise, anything you contribute is licensed under it too (section 5 of the license).

# Contributing

Thanks for taking a look. This project is one Python file plus one test file, so getting
set up takes a minute.

## Set up

```bash
git clone <your fork>
cd instinct-bridge
python -m pip install -r requirements.txt
python -m pip install ruff mypy
```

Python 3.9 or newer. The tests never touch Telegram and never need an account, so you can
run everything offline.

## Run the tests

```bash
python tests/test_bridge.py
```

The suite must pass before a pull request. It runs the same way in CI on Ubuntu and Windows
for Python 3.9, 3.11 and 3.13.

If you add behaviour, add a test for it in `tests/test_bridge.py`, next to the tests for
the part you touched. Bug fixes get a test that fails without the fix.

## Style

- `ruff check .` must pass. The configuration is in `pyproject.toml`: line length 110,
  target Python 3.9, rules `E`, `F`, `W`, `I` and `B`.
- `mypy bridge.py` must pass. It runs with `ignore_missing_imports`, so new type
  annotations should be correct rather than defensive.
- Keep every file pure ASCII. No curly quotes, no dashes other than `-`, no other
  alphabets, and no non-English text anywhere: this is a Windows-friendly script and an
  ASCII-only file cannot be mis-decoded by an older console.
- Follow the style already in `bridge.py`: two blank lines between top-level blocks, short
  functions with a docstring that says what they do, and log lines that say what happened
  in plain words.
- Keep the existing behaviour. The Telegram message shapes, the error messages and the
  settings are what clients depend on. If a change alters one of them, say so in the pull
  request and in `CHANGELOG.md`.

## Pull requests

- One topic per pull request. A fix and an unrelated refactor in the same branch is hard to
  review.
- Say what changed and why, and how you tested it. Paste the test count from your run.
- Note anything you could not test (a real Telegram account, a specific client, Windows)
  instead of leaving it out. Reviewers need to know what is unverified.
- Do not commit `.env`, `*.session`, `*.session-journal`, api hashes, API keys or any other
  secret. The `.gitignore` covers these; check `git status` before you push.
- Do not add a dependency without a reason in the pull request. The bridge aims to stay at
  `telethon` plus the standard library.
- Update `CHANGELOG.md` under `## [Unreleased]` for anything a user would notice.

## Reporting a bug

Include the version (the `VERSION` value at the top of `bridge.py`, also sent as the
`=== INSTINCT BRIDGE x.y.z ===` header of every request), the operating
system, the client (opencode, VS Code Copilot Chat, Claude Code, curl, or the CLI), the
error message exactly as it appeared, and the relevant log lines with `BRIDGE_LOG_LEVEL=DEBUG`.

Never paste your `api_hash`, your API key or the contents of your `.session` file into an
issue. The bridge redacts them from its own log, but anything you copy by hand is your
responsibility.

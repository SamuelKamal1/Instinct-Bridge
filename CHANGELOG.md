# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Release dates were not recorded before 1.5.0, so those headings carry no date. The
entries for 1.2.0 to 1.4.0 are written from the version notes in the README.

## [Unreleased]

## [1.5.0] - 2026-12-14

Packaging, CI, documentation, and two behaviour fixes. No change to the client protocol.

### Added

- MIT license (2026, Samuel Kamal).
- `pyproject.toml` with PEP 621 metadata: name `instinct-telegram-bridge`, version 1.5.0,
  `requires-python >= 3.9`, the `telethon` dependency, and the console script
  `instinct-bridge = bridge:main`. `requirements.txt` still works.
- GitHub Actions CI (`.github/workflows/ci.yml`): the test suite on Ubuntu and Windows for
  Python 3.9, 3.11 and 3.13, plus `ruff` and `mypy`.
- ruff configuration (line length 110, target Python 3.9) and mypy configuration
  (`ignore_missing_imports`) in `pyproject.toml`.
- `.env.example` listing every setting, with no real values.
- `Dockerfile` (`python:3.12-slim`, non-root user, `python bridge.py --serve`) and
  `docker-compose.yml` with a named volume for the session file.
- `CONTRIBUTING.md`, this changelog, and `.dockerignore`.
- README: a "See it work" section, an architecture section, a compatibility table for
  opencode, VS Code Copilot Chat and Claude Code, a section on running it in Docker, and a
  plain warning about automating a personal Telegram account.
- New setting `BRIDGE_QUEUE_TIMEOUT` (default 120 seconds).

### Changed

- A request that has to wait for the single Telegram conversation now waits at most
  `BRIDGE_QUEUE_TIMEOUT` seconds and then fails cleanly with HTTP 503 (`bridge_busy`)
  instead of hanging until the client gives up. Queue waits are logged.
- Flood waits are handled inside the send: the bridge waits the number of seconds Telegram
  asks for, capped at 120 seconds, and sends again, instead of failing the request on the
  first flood wait.

### Fixed

- A flood wait no longer aborts a request that still had time left. Two waits are allowed;
  after that the bridge returns a clear error naming the wait.
- Two type annotations the type checker could not follow (no behaviour change).
- Two test names said "arabic" although the messages they check are English.

## [1.4.0]

### Added

- Anthropic Messages API: `POST /v1/messages` and `POST /v1/messages/count_tokens`, plain
  JSON and SSE streaming, so Claude Code can use the bridge as its model.
- Anthropic tools with `input_schema` come back as `tool_use` blocks with
  `stop_reason: "tool_use"`, and `tool_result` parts go back to Instinct as tool results.
- `claude.ps1`, which reads the three `ANTHROPIC_*` values from `.env` and starts Claude Code.

## [1.3.0]

### Changed

- Speed: a typical agent request travels as two Telegram messages instead of four to six,
  with every tool name kept.
- `BRIDGE_MAX_PROMPT_CHARS` default is 8000 (was 60000) and `BRIDGE_MAX_MESSAGES` is 12
  (was 60).
- Client rule lines are capped at 400 characters (was 800) and tool results are quoted at
  2000 characters (was 4000).
- Tool descriptions are cut to 80 characters; when space runs out the descriptions go first
  and every tool name stays.

### Added

- `<system_reminder>` blocks are stripped from message text before sending.

## [1.2.0]

The release the 1.3.0 speed work was measured against. It already had both modes (CLI and
the OpenAI-compatible server), tool calling with a compact `[TOOLS]` list, images and files
as photos and documents, and the caption and quiet-gap rules.

### Known limits at that version

- `BRIDGE_MAX_PROMPT_CHARS` default 60000 and `BRIDGE_MAX_MESSAGES` default 60, so one
  agent turn often arrived as four to six Telegram messages.
- Client `<system_reminder>` blocks were forwarded as they came.
- Tool descriptions were sent in full, and client rule lines could take up to 800
  characters.

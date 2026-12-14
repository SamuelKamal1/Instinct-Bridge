# Instinct bridge over Telegram

One script that lets you talk to Instinct from a terminal or from any program that
speaks OpenAI, over Telegram.

How it works: the script signs in with your own Telegram account (Telethon), sends
your request to the bot `@instinct_telegram_bot`, waits for the reply and hands it
back to you. Two modes:

1. **CLI**: `python bridge.py "your request"` prints the reply.
2. **Local OpenAI-compatible server**: `GET /v1/models` and
   `POST /v1/chat/completions` (plain JSON or SSE streaming), so you can plug it into
   opencode, VS Code Copilot Chat, or any other client.

It also does **tool calling**: when the client sends `tools`, the bridge sends a short list
of tool names with a one-line description each, plus explicit instructions. Instinct answers
either with plain text or with JSON in a fixed shape, and the bridge turns that into proper
`tool_calls` with `finish_reason: "tool_calls"`. That gives real multi-step agent use, one
Telegram round trip per step.

The bridge forwards only the client's system-prompt rule lines, capped at 400 characters;
other system-prompt prose and the **full JSON schemas** of the tools stay out of the message.
Client `<system_reminder>` blocks are dropped before sending: they repeat on every turn and
are what pushed one request over Telegram's 4096-character limit.

It also carries **images and files**: an image in a content part (base64 data URL or an
http(s) link) goes to the bot as a photo, any other file goes as a document, and the answer
comes back the usual way. See section 9 for the caps.

## See it work

A short terminal recording belongs here, at `docs/demo.gif`. It is not in the repository
yet, so nothing is shown above this line until you record it and drop the file in.

What the recording should show, in order:

1. `python bridge.py --status` printing the account and the resolved bot.
2. `python bridge.py "write me a short apology to a client about the late delivery"` and the
   reply arriving.
3. `python bridge.py --serve` starting, then one `curl` call to
   `POST /v1/chat/completions`.
4. One step from opencode or Claude Code that uses a tool, so the reply comes back as
   `tool_calls`.

Any terminal recorder works: `asciinema` with `agg` gives a small gif, and on Windows the
Xbox Game Bar (Win+G) records a window. Keep it about 700 pixels wide and under 10 MB, and
check the frames for anything private: no phone number, no `api_hash`, no session path.

Once `docs/demo.gif` exists, add this line where the paragraph above is:

```markdown
![The bridge answering a request in a terminal](docs/demo.gif)
```

## Warning: this drives your own Telegram account

Read this before you log in. It is the one part of this project that can cost you your
Telegram account.

The bridge does not use a bot token. It signs in as **you**, with your `api_id`, your
`api_hash` and a session file, and it sends your requests to `@instinct_telegram_bot` from
your own account. That is what makes it work at all, and it is also what makes it automated
activity on a user account.

Telegram's terms of service do not allow automating a user account; this is the thing people
call a self-bot. Telegram enforces its rules with limits and bans, and it enforces them on
the account, not on this script.

What can happen, most likely first:

- **A flood wait.** Telegram answers "wait N seconds" instead of accepting the message. The
  bridge waits and sends again (at most 120 seconds per wait, at most two waits per send),
  so the request usually still goes through. This is the common case.
- **Temporary limits.** Repeated flood waits, or many messages in a short time, can put the
  account on a temporary restriction: messages refused, or only some chats accepting them,
  for hours or days.
- **A rare permanent ban.** Automated use of a user account can end with the account banned.
  That is uncommon for low, human-paced use, and it does happen to accounts that push hard.

Mitigations, in order of effect:

1. **Use an account you can lose.** A separate Telegram account, not the number you give
   people. The bridge works with any account that can message the bot.
2. **Keep the pace human.** One request at a time is built in, but every agent step is a
   message. Do not run loops, and do not drive two clients at once.
3. **Let the backoff do its job.** `FLOOD_WAIT_CAP` and `MAX_FLOOD_WAITS` in `bridge.py`
   exist to slow down, not to push harder. Do not raise them to get past a wait.
4. **Keep the session file private.** Anyone who has it can sign in as that account. See
   section 12.
5. **Stop when Telegram pushes back.** A second flood wait in a row means slow down and come
   back later, not retry now.

If that trade is not acceptable to you, do not use this bridge.

## Architecture

One process, one conversation:

```
  client (opencode, VS Code Copilot Chat, Claude Code, curl, any SDK)
     |
     |  1. POST /v1/chat/completions, or POST /v1/messages
     v
  bridge.py: local server on 127.0.0.1:8787
     |
     |  2. one prompt: request id, client rule lines, [TOOLS],
     |     [CONVERSATION], [INSTRUCTIONS]
     v
  bridge.py: Telethon, signed in as your own Telegram account
     |
     |  3. one message, plus a photo or a document when the request carries one
     v
  Telegram: the chat with @instinct_telegram_bot
     |
     |  4. Instinct reads the message and answers in the same chat
     v
  bridge.py: reply collector, reads until the chat is quiet
     |
     |  5. text, or JSON turned into tool_calls
     v
  client
```

- **Client to local server.** `POST /v1/chat/completions` (OpenAI shape) or
  `POST /v1/messages` (Anthropic shape), on `127.0.0.1:8787` by default, with an optional
  bearer key.
- **Local server to Telegram.** The bridge builds one prompt, trims it to
  `BRIDGE_MAX_PROMPT_CHARS`, and sends it from your account with Telethon. An attachment
  rides as a photo or a document, with the text as its caption.
- **Telegram to Instinct.** The bot reads that message in its chat with you and answers
  there.
- **Instinct back.** The bridge reads every message after the id it sent, keeps reading
  until the chat is quiet for `BRIDGE_QUIET_GAP` seconds, joins the parts in order, and
  turns JSON in the `{"tool_calls": [...]}` shape into real tool calls.
- **Back to the client.** The shape the client asked in: OpenAI `choices`, or Anthropic
  `content` blocks, plain or streamed as SSE.

Nothing else sits in the path: no database, no queue, no second service. The state that
matters is the session file (your login) and one in-memory lock (one request at a time).

## Which clients work

| Client                  | What you set up                                                                              | Endpoint it calls                                        | Notes                                           |
| ----------------------- | -------------------------------------------------------------------------------------------- | -------------------------------------------------------- | ----------------------------------------------- |
| opencode                | `config/opencode.json` (section 7)                                                           | `POST /v1/chat/completions`                              | OpenAI-compatible provider, tools and images on |
| VS Code Copilot Chat    | `config/chatLanguageModels.json`, Custom Endpoint, API type **Chat Completions** (section 8) | `POST /v1/chat/completions`                              | needs `toolCalling: true` for agent mode        |
| Claude Code             | `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_MODEL`, or `claude.ps1`             | `POST /v1/messages` and `POST /v1/messages/count_tokens` | Anthropic Messages API, tools as `tool_use`     |
| curl, or any OpenAI SDK | base URL `http://127.0.0.1:8787/v1`                                                          | `POST /v1/chat/completions`                              | the quickest check                              |
| any Anthropic SDK       | base URL `http://127.0.0.1:8787`                                                             | `POST /v1/messages`                                      | no `/v1` suffix in the base URL                 |

Every client can also call `GET /v1/models` (send the key when `BRIDGE_API_KEY` is set) and `GET /health`.

### What changed in 1.5.0

Packaging and documentation, plus two behaviour fixes. Clients need no change.

- **It is a proper project now**: MIT license, `pyproject.toml` with the console script
  `instinct-bridge`, a CI workflow that runs the tests on Ubuntu and Windows for Python
  3.9, 3.11 and 3.13 with `ruff` and `mypy`, `CHANGELOG.md`, `CONTRIBUTING.md`,
  `.env.example`, a `Dockerfile` and `docker-compose.yml`.
- **Flood waits no longer fail a request.** When Telegram asks for a wait, the bridge waits
  (capped at 120 seconds) and sends again, up to two waits, then reports clearly. Before,
  a flood wait that did not fit the remaining time ended the request.
- **A request that has to queue is bounded.** The bridge still serves one request at a time,
  but a request that waits more than `BRIDGE_QUEUE_TIMEOUT` (120 seconds) now gets HTTP 503
  `bridge_busy` instead of hanging until the client times out. Waits are logged.

### What changed in 1.4.0

**Claude Code works now.** The server also speaks the Anthropic Messages API, so Claude
Code can use the bridge as its model:

- `POST /v1/messages` (plain JSON and SSE streaming) and `POST /v1/messages/count_tokens`.
- Tools arrive as Anthropic `tools` with `input_schema`, and go back as `tool_use` blocks
  with `stop_reason: "tool_use"`. Tool results come in as `tool_result` parts.
- Text, tool_use, tool_result and base64 images all map onto the same prompt builder the
  OpenAI route uses, so both clients behave the same over Telegram.

`claude.ps1` sets the three values from `.env` and starts Claude Code; see
"Using it from Claude Code" below.

### What changed in 1.3.0

Speed, with every tool and its description kept. A typical agent request now travels as
two Telegram messages instead of four to six:

- `BRIDGE_MAX_PROMPT_CHARS` defaults to 8000 (was 60000) and `BRIDGE_MAX_MESSAGES` to 12 (was 60).
- `<system_reminder>` blocks are stripped from message text before sending.
- Tool descriptions are cut to 80 characters, and when space runs out the descriptions go
  first while **every tool name stays**.
- Client rule lines are capped at 400 characters (was 800), and tool results are quoted at
  2000 characters (was 4000).

8000 characters is the balance point: about two Telegram messages, so roughly two extra
seconds per step, while the model still sees every tool with its description and a real
conversation window. Raise it to 12000 if you would rather have more memory than speed.

If your `.env` still sets `BRIDGE_MAX_PROMPT_CHARS=60000` and `BRIDGE_MAX_MESSAGES=60`,
change those two lines or delete them to get the new defaults.

---

## Using it from Claude Code

Claude Code talks the Anthropic Messages API, which the bridge serves at `/v1/messages`.

**The short way:** keep the three values in `.env` and run `claude.ps1` from this folder.
It reads them from `.env`, sets them for that window only, and starts Claude Code:

```
ANTHROPIC_BASE_URL=http://127.0.0.1:8787
ANTHROPIC_AUTH_TOKEN=instinct
ANTHROPIC_MODEL=instinct-telegram
```

```powershell
.\claude.ps1
```

If Windows refuses to run the script, use
`powershell -ExecutionPolicy Bypass -File .\claude.ps1`.

**The manual way**, in a PowerShell window:

```powershell
$env:ANTHROPIC_BASE_URL="http://127.0.0.1:8787"
$env:ANTHROPIC_AUTH_TOKEN="instinct"
$env:ANTHROPIC_MODEL="instinct-telegram"
claude
```

- `ANTHROPIC_BASE_URL` points Claude Code at the bridge. Do not add `/v1`; the client adds it.
- `ANTHROPIC_AUTH_TOKEN` is any non-empty value. If you set `BRIDGE_API_KEY` in `.env`, use
  that same value here.
- `ANTHROPIC_MODEL` must match `BRIDGE_MODEL` (default `instinct-telegram`).
- Claude Desktop and claude.ai cannot take a custom endpoint, so this is Claude Code only.

---

## Files

```
bridge.py                       the whole script (CLI + server + transport + attachments)
requirements.txt                telethon
pyproject.toml                  packaging, the instinct-bridge command, ruff and mypy config
README.md                       this file
CHANGELOG.md                    what changed in each version
CONTRIBUTING.md                 how to run the tests, style, pull request rules
LICENSE                         MIT
.env                            your settings (not in git): replace the two api values
.env.example                    every setting, no real values
config/opencode.json            ready-made opencode config
config/chatLanguageModels.json  ready-made VS Code Copilot Chat config (Custom Endpoint)
start.ps1                       one-click server start on Windows
claude.ps1                      starts Claude Code with the bridge as its model
tests/test_bridge.py            100 local tests (no Telegram)
Dockerfile                      container image, non-root, python:3.12-slim
docker-compose.yml              the same image with a volume for the session file
.dockerignore                   keeps .env and the session file out of the image
.github/workflows/ci.yml        the test matrix, ruff and mypy
.gitignore
```

---

## Requirements

- Python 3.9 or newer. CI runs the tests on 3.9, 3.11 and 3.13, on Linux and Windows.
- The `telethon` package:

```powershell
pip install -r requirements.txt
```

Or install it as a package, which also gives you an `instinct-bridge` command:

```bash
pip install .
instinct-bridge --status
```

- A Telegram account on your phone (for the first-run login code).

---

## 1) Get api_id and api_hash

1. Open <https://my.telegram.org> in a browser.
2. Type your phone number in international Telegram format, for example `+201200000000`,
   and press Next.
3. A code arrives inside Telegram itself (a Telegram message, usually not an SMS).
   Type it.
4. Once you are in, choose **API development tools**.
5. First time only, fill in the form.
   - **App title**: any name, for example `Instinct Bridge`
   - **Short name**: anything, for example `instinct`
   - **URL**: leave it empty
   - **Platform**: choose `Other` and type `Desktop`
   - **Description**: anything
6. Press **Create application**.
7. You get `App api_id` (a number) and `App api_hash` (a string of letters and digits).

Both are **free**. The `api_hash` is like a password: do not send it to anyone and do not
commit it to git.

> Note: if the account has two-step verification on, you also need the 2FA password
> during `--login`.

---

## 2) Configuration (environment variables only)

No key is written inside the code. Everything comes from environment variables:

| Variable                  | Required | Default                  | Purpose                                                                           |
| ------------------------- | -------- | ------------------------ | --------------------------------------------------------------------------------- |
| `TELEGRAM_API_ID`         | yes      | -                        | the api_id number                                                                 |
| `TELEGRAM_API_HASH`       | yes      | -                        | the api_hash                                                                      |
| `TELEGRAM_SESSION`        | no       | `instinct_bridge`        | session file path (`.session` is appended)                                        |
| `INSTINCT_BOT`            | no       | `@instinct_telegram_bot` | Instinct bot username                                                             |
| `BRIDGE_TIMEOUT`          | no       | `180`                    | maximum seconds to wait for a reply                                               |
| `BRIDGE_HOST`             | no       | `127.0.0.1`              | server address                                                                    |
| `BRIDGE_PORT`             | no       | `8787`                   | server port                                                                       |
| `BRIDGE_MODEL`            | no       | `instinct-telegram`      | model name the server advertises                                                  |
| `BRIDGE_API_KEY`          | no       | empty                    | if set, every request must send `Authorization: Bearer <key>`                     |
| `BRIDGE_MAX_MESSAGES`     | no       | `12`                     | maximum conversation messages forwarded in a request                              |
| `BRIDGE_MAX_PROMPT_CHARS` | no       | `8000`                   | maximum length of the text the bridge sends to Telegram: two messages, not six    |
| `BRIDGE_MAX_FILE_MB`      | no       | `10`                     | biggest single attachment, in MB                                                  |
| `BRIDGE_MAX_TOTAL_MB`     | no       | `25`                     | all attachments of one request together, in MB                                    |
| `BRIDGE_MAX_ATTACHMENTS`  | no       | `10`                     | how many attachments one request may carry                                        |
| `BRIDGE_QUIET_GAP`        | no       | `1.5`                    | seconds of silence after the last message that count as end of reply              |
| `BRIDGE_QUEUE_TIMEOUT`    | no       | `120`                    | seconds a request may wait for the one Telegram conversation before it gets a 503 |
| `BRIDGE_LOG_LEVEL`        | no       | `INFO`                   | `DEBUG` if you want to see everything                                             |
| `BRIDGE_FAKE`             | no       | `0`                      | `1` = demo mode without Telegram                                                  |

**PowerShell (Windows):**

```powershell
$env:TELEGRAM_API_ID="1234567"
$env:TELEGRAM_API_HASH="0123456789abcdef0123456789abcdef"
$env:INSTINCT_BOT="@instinct_telegram_bot"
```

**bash / zsh:**

```bash
export TELEGRAM_API_ID=1234567
export TELEGRAM_API_HASH=0123456789abcdef0123456789abcdef
```

Alternative: put the same lines in a `.env` file next to `bridge.py` (as `KEY=VALUE`) and
the script reads it by itself. Real environment variables always win over the file, and
`.env` is excluded in `.gitignore`.

**`.env` is not in the repository** (it is in `.gitignore`). Copy `.env.example` to `.env`
and fill in `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` with your own values from
my.telegram.org. Everything else in `.env.example` is already set to the values this README
documents, including the raised limits, so `python bridge.py --serve` works straight away
once the two api values are real.

Want the settings to survive closing the terminal?

```powershell
setx TELEGRAM_API_ID "1234567"
setx TELEGRAM_API_HASH "0123456789abcdef0123456789abcdef"
```

(Open a new terminal after `setx`.)

---

## 3) First run: log in once

```powershell
python bridge.py --login
```

- It asks for your phone number (Telegram format: `+201200000000`).
- A code arrives in Telegram, type it.
- If you have a 2FA password, type it.
- Then `instinct_bridge.session` is saved next to the script and you never need the code
  again.

To check:

```powershell
python bridge.py --status
```

It prints the login state, the username, and whether the bot was resolved.

**Important, before anything else:** open the `@instinct_telegram_bot` chat in Telegram and
press **Start** once. Without that, Telegram refuses to let the script write to it.

---

## 4) Mode one: CLI

```powershell
python bridge.py "write me a short apology to the client about the late delivery"
```

- The reply is printed as it is.
- `--json` prints `{"content": "..."}` if you want to use it from another script.
- You can also send the request from a file or a pipe:

```powershell
Get-Content prompt.txt -Raw | python bridge.py
```

```bash
cat prompt.txt | python bridge.py
```

- `--timeout 300` if the request is long and needs more time.

---

## 5) Mode two: the OpenAI-compatible server

```powershell
python bridge.py --serve
```

```
Instinct bridge listening on http://127.0.0.1:8787/v1
Model: instinct-telegram | Bot: @instinct_telegram_bot | Timeout: 180s
```

Routes:

- `GET /v1/models`
- `POST /v1/chat/completions` (supports `stream: true`, `tools`, and images or files in the
  content parts; see section 9)
- `GET /health`

Quick check:

```powershell
curl.exe http://127.0.0.1:8787/v1/models
```

```powershell
curl.exe http://127.0.0.1:8787/v1/chat/completions `
  -H "Content-Type: application/json" `
  -d "{\"messages\":[{\"role\":\"user\",\"content\":\"hello, tell me something about Cairo\"}]}"
```

```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"hello"}],"stream":true}'
```

> On PowerShell use `curl.exe`, not `curl`: in PowerShell 5 `curl` is an alias for
> `Invoke-WebRequest` and does not understand the same options.

The server listens on `127.0.0.1` only by default, so it is reachable from your own
machine. If you open it to the network (`BRIDGE_HOST=0.0.0.0`), set `BRIDGE_API_KEY` and
open the port in the firewall.

---

## One request at a time (and what a client sees)

The bridge is one Telegram conversation on one account. Two requests at the same moment
would interleave in the same chat and each could read the other's reply, so requests are
served one after another. That is deliberate.

- A request that arrives while another is running **waits its turn**. The wait is bounded by
  `BRIDGE_QUEUE_TIMEOUT`, 120 seconds by default.
- If the wait runs out, the client gets HTTP **503** with `"type": "bridge_busy"` and a plain
  message, instead of a request that hangs until the client's own timeout:

```json
{
  "error": {
    "message": "The bridge is busy with another request. It waited 120 seconds for its turn and gave up. The bridge handles one request at a time because it is one Telegram conversation, so send this request again in a moment.",
    "type": "bridge_busy",
    "code": "bridge_busy",
    "param": null
  }
}
```

- Waits are logged: `Request req_... waited 3.2 seconds for the previous request to finish`,
  and a give-up is a warning naming the wait. Look there first when a client is slow.
- `BRIDGE_QUEUE_TIMEOUT=0` makes a second request fail at once instead of waiting.
- A 503 is the right signal to retry. It is also a sign that two clients are driving the
  bridge at the same time: run one.

The queue is in the server. The CLI (`python bridge.py "..."`) runs one request and exits,
so it never queues.

---

## Running it in Docker

The image is `python:3.12-slim` with the bridge installed and a non-root user, entrypoint
`python bridge.py --serve`. It listens on `0.0.0.0:8787` inside the container, because
`127.0.0.1` there would only be reachable from inside the container.

**The session file must be persisted and never committed.** It is your Telegram login:
whoever has it can sign in as that account. In Docker it lives in `/data`, which is a named
volume. Lose the volume and you log in again with a code from your phone; leak it and the
account is gone.

Build and log in once:

```bash
docker build -t instinct-bridge:1.5.0 .

# The login asks for your phone number and the code, so it needs a terminal.
docker run --rm -it \
  --env-file .env \
  -v instinct-bridge-data:/data \
  --entrypoint python instinct-bridge:1.5.0 bridge.py --login
```

Run it:

```bash
docker run -d --name instinct-bridge \
  --env-file .env \
  -p 127.0.0.1:8787:8787 \
  -v instinct-bridge-data:/data \
  instinct-bridge:1.5.0
```

Or with Compose, which does the same thing and keeps the volume:

```bash
cp .env.example .env      # then fill in TELEGRAM_API_ID and TELEGRAM_API_HASH
docker compose build
docker compose run --rm --entrypoint python bridge bridge.py --login
docker compose up -d
docker compose logs -f
```

Notes:

- `.env` is passed with `--env-file` (or `env_file` in Compose). It is in `.gitignore` and
  in `.dockerignore`, so it never lands in the image.
- The port is published on `127.0.0.1` only. Inside Docker, `BRIDGE_HOST=0.0.0.0` is
  already set; if you publish the port to your network, set `BRIDGE_API_KEY` in `.env` and
  put a reverse proxy with authentication in front.
- `HEALTHCHECK` calls `GET /health`, so `docker ps` shows the bridge as healthy once it is
  serving.
- To update: rebuild the image and `docker compose up -d`. The volume keeps your login, so
  you do not log in again.

---

## 6) Tools (the agent part): how it works

When the client sends `tools` in the request, the bridge adds to the message it sends to
Instinct:

- A `[TOOLS]` section: **one line per tool**, the name, the required arguments in brackets,
  and a one-line description. No JSON schema, no properties. With no `tools` in the request
  the section is left out completely.
- An `[INSTRUCTIONS]` section containing exactly this:

````
- If you need to run a tool, send one message that holds only JSON, with no words before or after it, and no ```:
{"tool_calls":[{"name":"<tool name>","arguments":{...}}]}
- You can put more than one tool in the same tool_calls array.
- arguments must be an object that matches the tool parameters.
- Use only tool names listed in [TOOLS], never invent new ones.
- If no tool is needed, send plain text only. Never mix text and JSON in one message.
````

**The reply comes back in one of two shapes:**

1. Plain text: the bridge returns it as `content` with `finish_reason: "stop"`.
2. JSON with `tool_calls` naming tools that really exist: the bridge returns:

```json
{
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": null,
        "tool_calls": [
          {
            "id": "call_9cf5ed144016e0eed00d7673",
            "type": "function",
            "function": {
              "name": "read_file",
              "arguments": "{\"path\":\"main.py\"}"
            }
          }
        ]
      },
      "finish_reason": "tool_calls"
    }
  ]
}
```

**The full loop (multi-step):**

```
client --request(tools)--> bridge --Telegram message--> Instinct
client <--tool_calls------ bridge <--JSON with tool-----+
client runs the tool itself
client --request + role:"tool" + result--> bridge --> Instinct (sees the tool result)
client <--tool_calls or final text------- bridge <--+
```

Every step is one Telegram round trip (seconds, not minutes like email). The conversation
history and the tool results are sent with every request, so Instinct continues without
losing context.

What the `[TOOLS]` section looks like, for a request that carries one tool:

```
[TOOLS]
- read_file(path): Reads a file from the project
```

**The client's system prompt is reduced, not forwarded in full.** The bridge extracts only
lines that start with `*`, `-`, or a numbered marker (`1.`, `1)`, `(1)`), preserves their
order, and keeps the `[CLIENT RULES]` block at 800 characters or less. If a line would push
the block over 800 characters, it and all later lines are omitted. Non-rule prose is ignored.
With no rule lines, no block is sent. The block appears before `[CONVERSATION]`; all other
client prompt text stays out of the request.

**Limits you should know:**

- The model sees the tool **name, required argument names and a one-line description**, not
  the schema, so a good description is what tells it which tool to pick. It still has to
  choose the argument values itself, exactly as the description implies them.
- If the reply holds JSON for a tool that is **not** in `tools`, the bridge treats it as
  plain text (protection against invented tools).
- If the request has no `tools`, any JSON in the reply stays plain text.
- `arguments` is sent as a string holding JSON, exactly like OpenAI.
- A very long tool result is truncated (4000 characters) so the message stays reasonable.

---

## 7) opencode setup

Copy `config/opencode.json` to an `opencode.json` file in the project folder (or
`~/.config/opencode/opencode.json` for global use):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "instinct": {
      "name": "Instinct (Telegram Bridge)",
      "env": ["INSTINCT_BRIDGE_KEY"],
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:8787/v1"
      },
      "models": {
        "instinct-telegram": {
          "name": "Instinct (Telegram)",
          "capabilities": {
            "tools": true,
            "input": ["text", "image"],
            "output": ["text"]
          },
          "limit": {
            "context": 23192,
            "output": 8192
          }
        }
      }
    }
  }
}
```

Then:

```powershell
$env:INSTINCT_BRIDGE_KEY="local"
opencode
```

Inside opencode: `/models` and pick `instinct/instinct-telegram`.

- The value `local` is just a placeholder key, because the server does not enforce a key
  unless you set `BRIDGE_API_KEY`. If you set it, put the same value in
  `INSTINCT_BRIDGE_KEY`.
- `capabilities.input` with `image` in it is what tells opencode this model takes pictures,
  so it sends them instead of leaving them out. `limit.context` is 23192 = 15000 input
  tokens (60000 characters / 4) plus 8192 output tokens, the same numbers as the Copilot
  config in section 8.
- If your opencode build is older and does not understand `providers` / `package` /
  `settings`, use the older shape (I did not check whether that older shape can declare
  image input; if images matter to you, use Copilot or the current shape above):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "instinct": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Instinct (Telegram Bridge)",
      "options": { "baseURL": "http://127.0.0.1:8787/v1", "apiKey": "local" },
      "models": { "instinct-telegram": { "name": "Instinct (Telegram)" } }
    }
  }
}
```

---

## 8) VS Code Copilot Chat setup (Custom Endpoint)

VS Code accepts an external endpoint through **Custom Endpoint** (which replaced the old
OpenAI Compatible option). Steps:

1. Start the server: `python bridge.py --serve`.
2. In VS Code: open the Command Palette, then **Chat: Manage Language Models**.
3. **Add Models**, then **Custom Endpoint**.
4. Type a group name, for example `Instinct`.
5. Type a display name and an API key: anything (`local`), unless you set
   `BRIDGE_API_KEY`.
6. Choose the API type: **Chat Completions**.
7. VS Code opens `chatLanguageModels.json`. Make it look like this (or copy
   `config/chatLanguageModels.json`):

```json
[
  {
    "name": "Instinct Telegram",
    "vendor": "customendpoint",
    "apiKey": "${input:instinctBridgeKey}",
    "apiType": "chat-completions",
    "models": [
      {
        "id": "instinct-telegram",
        "name": "Instinct (Telegram)",
        "url": "http://127.0.0.1:8787/v1/chat/completions",
        "toolCalling": true,
        "vision": true,
        "maxInputTokens": 15000,
        "maxOutputTokens": 8192
      }
    ]
  }
]
```

8. Save the file, then pick the model from the model list in the chat (if it does not show
   up, reload the window).

Important notes:

- **`toolCalling: true`** is required for agent mode (reading files, editing, running
  commands). Without it you only get chat.
- Agent mode in Copilot also needs this setting enabled:
  `chat.agentHost.byokModels.enabled` = `true`.
- **`vision: true`** tells Copilot this model takes images, so it sends them instead of
  leaving them out. The bridge forwards each one to the bot as a photo.
- **`maxInputTokens: 200000`** is only the client-side declaration. The bridge trims every
  request to `BRIDGE_MAX_PROMPT_CHARS` (8000 characters) before it goes to Telegram, so a
  large value here costs nothing and keeps Copilot from refusing the request when the tool
  schemas alone look big to it.
- **`maxOutputTokens: 8192`** is about 32000 characters, roughly eight full Telegram
  messages. The bridge never cuts a reply, so this is only the client-side budget.
- If you are not signed in to GitHub Copilot, set a model for the utility tasks:
  `chat.utilityModel` and `chat.utilitySmallModel` to the same model, otherwise things
  like chat title generation will not work.
- `url` must be the full path (`.../v1/chat/completions`).

---

## 9) Images and files (and what really caps a request)

The bridge carries attachments, not only text. When a client puts an image or a file in a
content part, the bridge reads it, sends it to the bot, and the bot answers about it.

### What the bridge accepts

| Part the client sends                                                      | What the bridge does                             |
| -------------------------------------------------------------------------- | ------------------------------------------------ |
| `{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}` | decodes it, sends a **photo**                    |
| `{"type": "image_url", "image_url": {"url": "https://..."}}`               | downloads it (30 s timeout), sends a **photo**   |
| `{"type": "file", "file": {"filename": "x.pdf", "file_data": "data:..."}}` | sends a **document**                             |
| `{"type": "input_file", "filename": "x.pdf", "file_data": "data:..."}`     | sends a **document**                             |
| `{"type": "file", "file": {"file_id": "file-abc"}}`                        | refused: the bridge cannot download a file by id |

The photo path takes **png and jpeg**, which is what Telegram and Telethon build a photo
from. A gif or a webp still travels, but as a document, so it is not dropped. Anything that
claims to be an image and is not a real png, jpeg, gif or webp is refused with a clear
message.

### Order on Telegram, and the caption rule

A caption holds 1024 characters, so:

- **Text up to 1024 characters**: the text rides as the caption of the first attachment.
- **Longer text**: the text goes first as its own message (split at 3800 characters), then
  the attachments follow with no caption.

Either way the bridge remembers the id of the **last** message it sent and waits for the
reply after that id, so an answer to the text and an answer to the photo are both picked up.

### Caps (the guard rails)

| Limit                    | Default | Variable                                         |
| ------------------------ | ------- | ------------------------------------------------ |
| one file                 | 10 MB   | `BRIDGE_MAX_FILE_MB`                             |
| all files of one request | 25 MB   | `BRIDGE_MAX_TOTAL_MB`                            |
| number of files          | 10      | `BRIDGE_MAX_ATTACHMENTS`                         |
| whole request body       | 64 MB   | fixed (base64 makes a file about a third bigger) |

Go over a cap and the client gets a normal 400 with a plain sentence, never a silent drop:

```
The file 'photo.png' is 12.4 MB, over the 10.0 MB limit for one file. Send a smaller file, or split it into parts.
```

### What really caps the size of a request

Three separate things, and the smallest one wins:

1. **Telegram's own message size**: 4096 characters per message. The bridge splits anything
   longer at 3800 and marks the parts `[part 1/3]`.
2. **The prompt cap**: `BRIDGE_MAX_PROMPT_CHARS`, 8000 characters by default, chosen so the
   whole request fits in **two** Telegram messages. When a request goes over it, the bridge
   trims in this order: client `<system_reminder>` blocks are dropped, then the oldest
   messages, then the newest message is shortened, then the tool one-line descriptions go
   while every tool name stays, and only after that are whole tool lines and the client
   rules dropped. It also adds one line at the top so the model knows what happened instead
   of quietly getting half a request:
   `[NOTE] This request was longer than the bridge can send, so it was trimmed: older
messages were dropped and the newest one may be shortened. Ask for the missing part if
you need it.`
3. **The reply side**: the bridge keeps reading messages from the bot until Telegram is
   quiet for `BRIDGE_QUIET_GAP` seconds (1.5 by default), or until `BRIDGE_TIMEOUT` (180 s)
   runs out. A long answer arrives as several messages and is joined in order.

By the bridge's own count (4 characters to a token) 8000 characters is about **2000
tokens**. That is the part that makes the bridge fast: one Telegram round trip per step
instead of three or six. Output is
set to **8192 tokens** (about 32000 characters, roughly eight full Telegram messages); the
bridge itself never cuts a reply, so a longer answer keeps arriving until the quiet gap
closes it.

How long a request takes: it is one Telegram round trip, and what drives it is the upload of
the attachments, the bot's own reading time, then the quiet gap at the end. I could not
measure the real number from here (no Telegram access from the sandbox), so use the log: the
bridge prints `Request req_... finished in N seconds` for every request. A text-only request
is a few seconds. A request with a 10 MB photo is an upload plus that reading time, so give
it more room with `BRIDGE_TIMEOUT` if you push big files.

---

## 10) Demo mode (without Telegram)

Want to check that the server and your client work before touching Telegram?

```powershell
python bridge.py --serve --fake
```

This runs a fake transport: it answers "Fake bridge reply" to the text, and if the request
carries tools it returns `tool_calls` for the first tool (filling the required fields with
`test`). Good for testing opencode, Copilot or any other client, and for testing tools,
with no account and no login code.

---

## 11) Common errors

| Message                                                                          | Cause                                                                    | Fix                                                                                                |
| -------------------------------------------------------------------------------- | ------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------- |
| `This account is not logged in to Telegram...`                                   | no valid session                                                         | `python bridge.py --login`                                                                         |
| `Cannot find the bot @instinct_telegram_bot...`                                  | wrong username, or the chat is not open                                  | open the chat and press Start, or fix `INSTINCT_BOT`                                               |
| `Not allowed to write in the chat with...`                                       | the bot chat is closed or blocked                                        | open the chat in Telegram and press Start                                                          |
| `Telegram asked for a N second wait before sending (flood wait)`                 | too many requests too fast, and less time is left than the wait needs    | the bridge waits and retries by itself when it can; if you see this, wait N seconds and send again |
| `Telegram kept asking for a flood wait, so the bridge stopped retrying the send` | two waits in a row and Telegram still refuses                            | wait a few minutes, send again, and slow down                                                      |
| `The bridge is busy with another request` (HTTP 503)                             | another request held the conversation longer than `BRIDGE_QUEUE_TIMEOUT` | retry; run one client at a time, or raise the timeout                                              |
| `No reply from Instinct within N seconds`                                        | the bot was slow, or no connection                                       | raise `BRIDGE_TIMEOUT`, and check with `--status`                                                  |
| `Cannot open port 8787...`                                                       | the port is busy                                                         | `--port 8788`, or close the other program                                                          |
| `Wrong API key`                                                                  | `BRIDGE_API_KEY` does not match                                          | put the same key in the client                                                                     |
| `The telethon package is not installed`                                          | the library is missing                                                   | `pip install -r requirements.txt`                                                                  |
| `Could not send the message to Telegram after several attempts`                  | network or Telegram server                                               | check your connection and retry                                                                    |
| `No user message in the request`                                                 | the client sent empty `messages`                                         | not a bridge problem, check the client config                                                      |
| `The file 'x' is 12.4 MB, over the 10.0 MB limit for one file`                   | the attachment is too big                                                | compress it, or raise `BRIDGE_MAX_FILE_MB`                                                         |
| `The attachments in this request add up to ...`                                  | too much in one request                                                  | send fewer files, or raise `BRIDGE_MAX_TOTAL_MB`                                                   |
| `This request carries more attachments than the limit of 10`                     | too many files                                                           | send fewer, or raise `BRIDGE_MAX_ATTACHMENTS`                                                      |
| `The image 'x' is not a png, jpeg, gif or webp file`                             | the payload is not a real image                                          | convert it to png or jpeg                                                                          |
| `This request sends a file by id`                                                | the client sent `file_id`, not data                                      | send inline data or an http(s) link                                                                |

Every error goes back to the client in standard OpenAI shape:

```json
{
  "error": {
    "message": "...",
    "type": "timeout",
    "code": "timeout",
    "param": null
  }
}
```

---

## 12) Security

- **The api_hash is a password**: keep it in environment variables or a `.env` excluded
  from git, and never in a place you share. The bridge scrubs it from every log line before
  printing.
- **The session file is your account key**: whoever gets it can sign in as you. On
  Linux/macOS the bridge sets its permissions to `600`. On Windows do not put it in a
  shared or cloud-synced folder.
- **No secret logging**: the code logs message lengths and timings only, never message
  content and never a key.
- **The server is local**: `127.0.0.1` by default. If you open it to the network, set
  `BRIDGE_API_KEY`.
- **Account risk**: using Telethon on your personal account is automated activity, and
  Telegram's terms do not allow it. The bridge sends one message per request, waits out
  flood waits (capped at 120 seconds, two waits) and serves one request at a time, but none
  of that removes the risk. Read the warning near the top of this file before you log in.
- **Email is not a substitute here**: this is a Telegram bridge only.

---

## 13) What was actually tested, and what you have to try yourself

### Tested here (sandbox: Python 3.10.12, no telethon installed, no internet to Telegram)

1. `python tests/test_bridge.py` gives **100 tests, all passing**. They cover:
   - Prompt building: client rule lines are extracted in order, kept at or below 400
     characters, non-rule prose is ignored, and no block is sent if there are no rules.
     With tools and during trimming, the rules stay before the conversation and the complete
     request remains within the existing character cap. Conversation history and tool results
     are forwarded, with multi-part content conversion and
     a text-only turn whose shape is checked character for character.
   - Tools: the compact one-line list is built (name, required arguments, description), no
     schema or `properties` reaches the message, fifty tools stay under 3000 characters, a
     tool without a description is still listed, and the list appears only when the request
     has tools.
   - The cap: an oversized request is trimmed and carries the trim note, the note is absent
     when the request fits, the newest message is shortened with its `[N characters cut]`
     marker, and the cap still holds when the tool list alone is too big (only the tool
     lines that fit are sent).
   - Attachments: an image data URL becomes a photo, a jpeg is a photo, a gif travels as a
     document, a `file` part and an `input_file` part become documents, an http(s) image is
     downloaded from a local server, the per-file cap, the total cap, the count cap, a
     payload that is not a real image, a `file_id` part, and a text-only request that ends up
     with no attachment at all.
   - The caption rule and the send order: short text rides as the caption, text over 1024
     characters goes first and the media follows without one, a second attachment never
     takes a caption, the photo path and the document path are used for the right file, and
     a flood wait is retried for a file as well as for text.
   - Reply parsing: plain text, JSON, JSON inside ` `, the OpenAI shape, one tool,
     several tools, `arguments` as a string, an unknown tool (falls back to text), broken
     JSON.
   - The server: `/v1/models`, plain `/v1/chat/completions`, with tools, text streaming,
     tool streaming, 504 on timeout with the error message, 400 for a bad request, 401 for
     a wrong key, `/health`, a tool result carried into the next request, a too-big
     attachment answered with 400 and the plain sentence, and attachments reaching the
     transport.
   - Transport logic: retry after flood wait, the 120-second cap on a long wait, giving up
     after two waits with a clear message, the warning line in the log, fast failure when
     the wait is longer than the time left, retry on server errors, the "chat closed"
     message, joining a multi-message reply in the right order (Telegram returns newest
     first), and ignoring your own messages.
   - Concurrency: a second request gets 503 `bridge_busy` on both the OpenAI and the
     Anthropic route instead of hanging, a queued request waits and then runs, the wait is
     logged, `BRIDGE_QUEUE_TIMEOUT=0` fails at once, and the lock is released after a
     failed request.
   - Redaction of api_hash and session in the log.
2. Starting the real server with `--serve --fake` and calling it with `curl`:
   `GET /v1/models`, `POST /v1/chat/completions` (plain text, tools, stream, an image and a
   file), `GET /health`, all answering in the right shape. The image request came back with
   `Fake bridge: 1 attachment(s) would go to Telegram: attachment-1.png (208 bytes, photo)`.
3. The too-big path against a live server: with `BRIDGE_MAX_FILE_MB=0.1`, a 300 KB image
   answered 400 with `The file 'attachment-1' is 293 KB, over the 102 KB limit for one file.
Send a smaller file, or split it into parts.`
4. The `.env` in the archive is read by the script: `BRIDGE_MAX_PROMPT_CHARS=8000` and
   `BRIDGE_MAX_MESSAGES=12` arrive in `Config` without any environment variable set.
5. Running the CLI with `--fake` and `--status`.
6. The telethon 1.46.0 API the media path uses: the real `send_file` signature (`caption`,
   `force_document`, `mime_type`), and that it builds a photo from a png/jpeg stream and a
   document from anything else.
7. The Copilot agent-mode shape against a live `--serve --fake` server: a 3843-character
   system prompt plus 50 full tool schemas (10131 characters of JSON) came out as a
   3940-character message, 2 Telegram parts, with only bounded client rule lines and no schema in it. The
   reply was a proper `tool_calls` carrying `{"path":"test"}`.
8. A byte scan of every file in the archive: 0 non-ASCII bytes, so any Windows console
   (including Windows PowerShell 5.1, which reads scripts as ANSI without a BOM) renders
   every string, log line and comment correctly.
9. Packaging: `python -m pip wheel --no-deps .` builds
   `instinct_telegram_bridge-1.5.0-py3-none-any.whl` carrying the `pyproject.toml` metadata
   (`requires-python >=3.9`, the `telethon` dependency, the MIT license file, and the
   `instinct-bridge = bridge:main` entry point). Installing that wheel in a clean virtual
   environment gives an `instinct-bridge --fake --status` that answers.
10. `ruff check .` and `mypy bridge.py` pass on this exact tree, with the configuration in
    `pyproject.toml`.

### You have to try yourself (I cannot reach Telegram or the bot from here)

1. `python bridge.py --login` with a real code on your phone.
2. `python bridge.py --status`: is the bot resolved?
3. `python bridge.py "hello"`: does a reply come back, and how fast?
4. A request with tools from a real client (opencode or Copilot): does Instinct answer with
   the right JSON, and do the tools run and come back in the next step?
5. Flood wait: if you send a lot quickly, does the message appear as expected?
6. Both configs (opencode / Copilot) on your exact version.
7. An image from Copilot (vision is on now) or from opencode: does the bot answer about the
   picture itself? This is the part I could not test, because it needs the real bot.
8. A 9 MB photo and a 12 MB file: the first should go through, the second should come back
   as a 400 with the size sentence.
9. Docker: `docker build -t instinct-bridge:1.5.0 .` and `docker compose up -d`. There is no
   Docker in this sandbox, so the `Dockerfile` and `docker-compose.yml` were checked by
   reading them, not by building.
10. GitHub Actions: the workflow runs after your first push, so the first green run is yours
    to see. It runs the same commands that pass here: `python tests/test_bridge.py`,
    `ruff check .`, `mypy bridge.py`.

If the bot answers in late pieces (a first message and then a 3 to 4 second continuation),
raise `BRIDGE_QUIET_GAP` to `3` so the bridge waits for it to finish.

---

## 14) Known limits (on purpose in this version)

- **A photo only for png and jpeg**: a gif or a webp travels as a document, so the bot sees
  a file rather than a picture. Convert to png or jpeg when the bot has to look at it.
- **No video or voice handling**: those travel as plain documents, without a preview.
- **A file id is refused**: a client that sends `file_id` instead of inline data gets a 400,
  because the bridge cannot download files hosted by someone else.
- **Attachments sit in memory**: the whole file is decoded before it is sent, so the caps in
  section 9 are also the memory ceiling.
- **Not real streaming**: the server waits for the whole reply from Telegram, then splits
  it into SSE. The benefit is that the client receives the right shape, but there is no
  progress indicator while waiting.
- **One request at a time**: every request goes through a single lock because it is one
  conversation. A second request waits up to `BRIDGE_QUEUE_TIMEOUT` (120 seconds) and then
  gets a 503, so a client sees a clean error instead of a hang. Raise the timeout if your
  requests are long, but running two clients at once still means waiting.
- **Usage numbers are estimates** (text length / 4), not a real token counter.
- **Message limit**: any message longer than `BRIDGE_MAX_PROMPT_CHARS` (8000 characters)
  is trimmed in the order described in section 8, and old history is dropped first.
- **Depends on the reply format**: the bridge reads the reply in the
  `{"tool_calls":[...]}` shape. If Instinct answers in another shape, the bridge treats it
  as text (nothing breaks, but no tool runs).
- **No tool schemas travel**: the model gets names, required argument names and one-line
  descriptions. If a tool needs a precise argument shape, put it in the description; the
  bridge will not send the JSON schema.
- Only the client's rule-list lines are forwarded, capped at 400 characters. Other system
  prompt prose and content are omitted, and `<system_reminder>` blocks are removed.
- **Default bot name**: `@instinct_telegram_bot`. If the username is different, change it
  with `INSTINCT_BOT`.

---

## 15) Ideas if you want to extend it

- Add `POST /v1/responses` if a particular client needs it.
- Read the media the bot sends back and hand it to the client as `image_url`.
- Stream attachments to disk instead of memory, if you ever need files past the caps.
- Caching for repeated replies, or a priority queue for requests.
- Pass `temperature` and `max_tokens` through as a hint in the message (currently they have
  no effect).

---

## License

MIT, 2026, Samuel Kamal. See `LICENSE`.

Contributions are welcome: read `CONTRIBUTING.md` first. Run `python tests/test_bridge.py`,
`ruff check .` and `mypy bridge.py` before you open a pull request.

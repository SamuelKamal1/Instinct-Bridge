#!/usr/bin/env python3
"""
Instinct bridge over Telegram.

Uses your own Telegram account (Telethon) to send the request to the bot
@instinct_telegram_bot, waits for the reply, and serves it in two modes:

  1) CLI:      python bridge.py "your request"
  2) Server:   python bridge.py --serve
     Local OpenAI-compatible server: GET /v1/models and POST /v1/chat/completions
     (plain JSON or SSE streaming) with tool calling support.

Images and files travel too: a client can put an image in a content part as a
data URL (base64) or as an http(s) link, and can send any other file the same
way. Images go to the bot as photos, everything else as documents.

All configuration comes from environment variables:
  TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_SESSION, INSTINCT_BOT,
  BRIDGE_TIMEOUT, BRIDGE_HOST, BRIDGE_PORT, BRIDGE_MODEL, BRIDGE_API_KEY,
  BRIDGE_MAX_MESSAGES, BRIDGE_MAX_PROMPT_CHARS, BRIDGE_MAX_FILE_MB,
  BRIDGE_MAX_TOTAL_MB, BRIDGE_MAX_ATTACHMENTS, BRIDGE_QUIET_GAP, BRIDGE_LOG_LEVEL,
  BRIDGE_QUEUE_TIMEOUT

No key and no session is ever written to the log: api_hash and session are
redacted before printing.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import concurrent.futures
import io
import json
import logging
import mimetypes
import os
import random
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterable, Optional
from urllib.parse import unquote_to_bytes

VERSION = "1.5.0"

DEFAULT_BOT = "@instinct_telegram_bot"
DEFAULT_MODEL = "instinct-telegram"
DEFAULT_TIMEOUT = 180.0
DEFAULT_MAX_MESSAGES = 12
DEFAULT_MAX_PROMPT_CHARS = 8000   # two Telegram messages, not six
DEFAULT_QUIET_GAP = 1.5
TOOL_DESC_CHARS = 80          # one-line tool hint; the name and arguments carry the rest
RULES_CHARS = 400             # client rule lines are trimmed to this budget
TOOL_RESULT_CHARS = 2000      # a tool result is quoted short; it is not the request
TELEGRAM_LIMIT = 4096          # maximum message length on Telegram
CAPTION_LIMIT = 1024           # maximum caption length on a Telegram photo or document
CHUNK_LIMIT = 3800             # safety margin below the hard limit
MAX_BODY_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_FILE_MB = 10       # Telegram's own photo limit, so nothing is refused after upload
DEFAULT_MAX_TOTAL_MB = 25      # all attachments of one request together
DEFAULT_MAX_ATTACHMENTS = 10
FETCH_TIMEOUT = 30.0           # seconds allowed for one http(s) attachment
FLOOD_WAIT_CAP = 120.0         # longest single flood-wait sleep, in seconds
MAX_FLOOD_WAITS = 2            # bounded: two waits, then a clear error
DEFAULT_QUEUE_TIMEOUT = 120.0  # seconds a request may wait for the one Telegram conversation

# Images that go to the bot as a photo. Telethon only builds a photo for png and
# jpeg, so gif and webp travel as documents instead of being dropped.
PHOTO_MIME_TYPES = ("image/png", "image/jpeg")
IMAGE_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}

LOG = logging.getLogger("instinct.bridge")

# Values that must be scrubbed from every log line (filled in during setup).
_SECRETS: list[str] = []


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class BridgeError(Exception):
    """Bridge error. Its message is what the client sees."""

    http_status = 502
    error_type = "bridge_error"

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail


class ConfigError(BridgeError):
    http_status = 500
    error_type = "config_error"


class BadRequest(BridgeError):
    http_status = 400
    error_type = "invalid_request_error"


class Unauthorized(BridgeError):
    http_status = 401
    error_type = "invalid_api_key"


class BridgeTimeout(BridgeError):
    http_status = 504
    error_type = "timeout"


class TelegramError(BridgeError):
    http_status = 502
    error_type = "telegram_error"


class NotAuthorized(BridgeError):
    http_status = 503
    error_type = "not_authorized"


class BridgeBusy(BridgeError):
    """Another request holds the one Telegram conversation for too long."""

    http_status = 503
    error_type = "bridge_busy"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class Config:
    api_id: int = 0
    api_hash: str = ""
    session: str = "instinct_bridge"
    bot: str = DEFAULT_BOT
    timeout: float = DEFAULT_TIMEOUT
    host: str = "127.0.0.1"
    port: int = 8787
    model: str = DEFAULT_MODEL
    api_key: str = ""
    max_messages: int = DEFAULT_MAX_MESSAGES
    max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS
    max_file_bytes: int = DEFAULT_MAX_FILE_MB * 1024 * 1024
    max_total_bytes: int = DEFAULT_MAX_TOTAL_MB * 1024 * 1024
    max_attachments: int = DEFAULT_MAX_ATTACHMENTS
    quiet_gap: float = DEFAULT_QUIET_GAP
    queue_timeout: float = DEFAULT_QUEUE_TIMEOUT
    log_level: str = "INFO"
    fake: bool = False

    @classmethod
    def from_env(cls) -> "Config":
        cfg = cls()

        def _get(name: str) -> Optional[str]:
            raw = os.environ.get(name)
            if raw is None:
                return None
            raw = raw.strip()
            return raw or None

        def _num(name: str, cast):
            raw = _get(name)
            if raw is None:
                return None
            try:
                return cast(raw)
            except ValueError as exc:
                raise ConfigError(
                    f"Environment value for {name} is not a valid number: {raw!r}"
                ) from exc

        val = _num("TELEGRAM_API_ID", int)
        if val is not None:
            cfg.api_id = val
        if (v := _get("TELEGRAM_API_HASH")) is not None:
            cfg.api_hash = v
        if (v := _get("TELEGRAM_SESSION")) is not None:
            cfg.session = v
        if (v := _get("INSTINCT_BOT")) is not None:
            cfg.bot = v if v.startswith("@") or not v.replace("_", "").isalnum() else "@" + v
        if (v := _num("BRIDGE_TIMEOUT", float)) is not None:
            cfg.timeout = max(5.0, v)
        if (v := _get("BRIDGE_HOST")) is not None:
            cfg.host = v
        if (v := _num("BRIDGE_PORT", int)) is not None:
            cfg.port = v
        if (v := _get("BRIDGE_MODEL")) is not None:
            cfg.model = v
        if (v := _get("BRIDGE_API_KEY")) is not None:
            cfg.api_key = v
        if (v := _num("BRIDGE_MAX_MESSAGES", int)) is not None:
            cfg.max_messages = max(1, v)
        if (v := _num("BRIDGE_MAX_PROMPT_CHARS", int)) is not None:
            cfg.max_prompt_chars = max(1000, v)
        if (v := _num("BRIDGE_MAX_FILE_MB", float)) is not None:
            cfg.max_file_bytes = int(max(0.1, v) * 1024 * 1024)
        if (v := _num("BRIDGE_MAX_TOTAL_MB", float)) is not None:
            cfg.max_total_bytes = int(max(0.1, v) * 1024 * 1024)
        if (v := _num("BRIDGE_MAX_ATTACHMENTS", int)) is not None:
            cfg.max_attachments = max(1, v)
        if (v := _num("BRIDGE_QUIET_GAP", float)) is not None:
            cfg.quiet_gap = max(0.3, v)
        if (v := _num("BRIDGE_QUEUE_TIMEOUT", float)) is not None:
            cfg.queue_timeout = max(0.0, v)
        if (v := _get("BRIDGE_LOG_LEVEL")) is not None:
            cfg.log_level = v.upper()
        if (v := _get("BRIDGE_FAKE")) is not None:
            cfg.fake = v.lower() in ("1", "true", "yes", "on")
        return cfg

    def require_telegram(self) -> None:
        if not self.api_id or not self.api_hash:
            raise ConfigError(
                "TELEGRAM_API_ID and TELEGRAM_API_HASH are required. Get them from my.telegram.org "
                "(API development tools) and put them in the environment."
            )


def load_env_file(path: str = ".env") -> None:
    """Read a simple .env file (KEY=VALUE). Real environment variables always win."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


# ---------------------------------------------------------------------------
# Logging and redaction
# ---------------------------------------------------------------------------

class RedactFilter(logging.Filter):
    """Removes api_hash, the session and any other secret from every log line."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        for secret in _SECRETS:
            if secret and secret in message:
                message = message.replace(secret, "***")
        record.msg = message
        record.args = ()
        return True


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactFilter())
    root = logging.getLogger("instinct")
    root.handlers = [handler]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.propagate = False


def register_secrets(cfg: Config) -> None:
    _SECRETS.clear()
    for value in (cfg.api_hash, cfg.session, os.environ.get("TELEGRAM_API_HASH")):
        if value:
            _SECRETS.append(value)


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

def content_to_text(content: Any, cfg: Optional[Config] = None,
                    sink: Optional[list] = None) -> str:
    """Turn OpenAI content (a string or a list of parts) into one string.

    When a sink list is given, image and file parts are decoded into Attachment
    objects, added to the sink, and replaced by a short placeholder.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                kind = part.get("type", "")
                if kind in ("text", "input_text") and isinstance(part.get("text"), str):
                    parts.append(part["text"])
                    continue
                spec = part_attachment(part)
                if spec is not None:
                    if sink is None or cfg is None:
                        parts.append("[image]" if spec["image"] else "[file]")
                        continue
                    attachment = add_attachment(spec, cfg, sink)
                    label = "image" if spec["image"] else "file"
                    parts.append(f"[{label} attached: {attachment.filename}]")
                    continue
                if kind:
                    parts.append(f"[{kind}]")
            elif part is not None:
                parts.append(str(part))
        return "\n".join(parts)
    return str(content)


def truncate(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head = int(limit * 0.65)
    tail = max(0, limit - head - 40)
    cut = len(text) - head - tail
    return f"{text[:head]}\n... [{cut} characters cut] ...\n{text[-tail:] if tail else ''}"


def split_message(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Split text into Telegram messages without breaking the limit or cutting a line in half."""
    if len(text) <= limit:
        return [text]
    # Leave room for the "[part 1/3]" marker added afterwards.
    body_limit = limit - 24
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > body_limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:body_limit])
            line = line[body_limit:]
        if len(current) + len(line) > body_limit:
            chunks.append(current)
            current = line
        else:
            current += line
    if current:
        chunks.append(current)
    total = len(chunks)
    if total > 1:
        chunks = [f"[part {i}/{total}]\n{chunk}" for i, chunk in enumerate(chunks, 1)]
    return chunks


# ---------------------------------------------------------------------------
# Attachments: images and files from the client
# ---------------------------------------------------------------------------

@dataclass
class Attachment:
    """One file that travels to the bot next to the text."""

    filename: str
    data: bytes
    mime: str = "application/octet-stream"
    kind: str = "document"        # "photo" or "document"

    @property
    def size(self) -> int:
        return len(self.data)

    def __str__(self) -> str:
        return f"{self.filename} ({size_label(self.size)}, {self.kind})"


def mb(size: int) -> float:
    """Bytes as megabytes, for messages and logs."""
    return size / (1024.0 * 1024.0)


def sniff_image(data: bytes) -> str:
    """Read the image type from the first bytes. Returns "" when it is not an image."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def size_label(size: int) -> str:
    """A size a person can read, in MB, KB or bytes."""
    if size >= 1024 * 1024:
        return f"{mb(size):.1f} MB"
    if size >= 1024:
        return f"{size / 1024.0:.0f} KB"
    return f"{size} bytes"


def too_big_error(name: str, size: int, cfg: Config) -> BadRequest:
    return BadRequest(
        f"The file '{name}' is {size_label(size)}, over the {size_label(cfg.max_file_bytes)} limit "
        "for one file. Send a smaller file, or split it into parts."
    )


def decode_data_url(url: str) -> tuple[str, bytes]:
    """Turn data:<mime>;base64,<payload> into (mime, bytes)."""
    header, _, payload = url.partition(",")
    if not header.startswith("data:") or not payload:
        raise BadRequest(
            "The bridge could not read one attachment. Send it as a data URL or an http(s) link."
        )
    meta = header[5:]
    is_base64 = meta.endswith(";base64")
    mime = meta[:-7] if is_base64 else meta
    mime = mime.split(";")[0].strip() or "application/octet-stream"
    if is_base64:
        try:
            return mime, base64.b64decode(payload, validate=False)
        except Exception:
            raise BadRequest(
                "One attachment is not valid base64. Ask the client to send it again."
            ) from None
    return mime, unquote_to_bytes(payload)


def fetch_attachment(url: str, cfg: Config, name: str) -> tuple[str, bytes]:
    """Download an http(s) attachment, stopping as soon as it passes the size cap."""
    if not url.lower().startswith(("http://", "https://")):
        raise BadRequest(f"The link for '{name}' is not http or https, so the bridge will not fetch it.")
    request = urllib.request.Request(url, headers={"User-Agent": f"instinct-bridge/{VERSION}"})
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT) as response:
            declared = (response.headers.get("Content-Length") or "").strip()
            if declared.isdigit() and int(declared) > cfg.max_file_bytes:
                raise too_big_error(name, int(declared), cfg)
            blocks: list[bytes] = []
            total = 0
            while True:
                block = response.read(65536)
                if not block:
                    break
                total += len(block)
                if total > cfg.max_file_bytes:
                    raise too_big_error(name, total, cfg)
                blocks.append(block)
            mime = (response.headers.get("Content-Type") or "").split(";")[0].strip()
            return mime or "application/octet-stream", b"".join(blocks)
    except BadRequest:
        raise
    except urllib.error.HTTPError as exc:
        raise BadRequest(
            f"The bridge could not download '{name}': the server answered {exc.code}."
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise BadRequest(
            f"The bridge could not download '{name}'. Check the link and try again.", str(exc)
        ) from exc


def _url_of(node: Any) -> Optional[str]:
    """Pick the data or http(s) source out of a part or a nested object."""
    if isinstance(node, str):
        return node.strip() or None
    if isinstance(node, dict):
        for key in ("url", "file_data", "file_url", "data"):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def part_attachment(part: dict) -> Optional[dict]:
    """Read the attachment out of one content part, or None when it holds none."""
    kind = str(part.get("type") or "").lower()
    image = kind in ("image_url", "input_image", "image")
    if not image and kind not in ("file", "input_file", "attachment", "document"):
        return None
    file_node = part.get("file")
    node: dict = file_node if isinstance(file_node, dict) else part
    source = None
    for candidate in (node.get("image_url"), node.get("image"), node):
        source = _url_of(candidate)
        if source:
            break
    name = node.get("filename") or part.get("filename") or ""
    return {
        "image": image,
        "source": source,
        "name": str(name),
        "file_id": node.get("file_id") or part.get("file_id"),
    }


def build_attachment(spec: dict, cfg: Config, index: int) -> Attachment:
    """Turn one parsed part into bytes, and check the size cap before anything is sent."""
    source = spec.get("source")
    name = (spec.get("name") or "").strip()
    if not source:
        if spec.get("file_id"):
            raise BadRequest(
                "This request sends a file by id, and the bridge cannot download it. Send the file inline "
                "as a data URL, or as an http(s) link."
            )
        raise BadRequest(
            "One attachment in this request has no data. Send it as a data URL or an http(s) link."
        )
    if source.startswith("data:"):
        mime, data = decode_data_url(source)
    else:
        mime, data = fetch_attachment(source, cfg, name or f"attachment-{index}")
    if not data:
        raise BadRequest(f"The attachment '{name or index}' is empty. Send a file with content in it.")
    if len(data) > cfg.max_file_bytes:
        raise too_big_error(name or f"attachment-{index}", len(data), cfg)

    sniffed = sniff_image(data)
    if spec.get("image"):
        if not sniffed:
            raise BadRequest(
                f"The image '{name or index}' is not a png, jpeg, gif or webp file. "
                "Convert it to png or jpeg and send it again."
            )
        mime = sniffed
    elif sniffed:
        mime = sniffed

    if not name:
        name = f"attachment-{index}{IMAGE_EXTENSIONS.get(mime) or mimetypes.guess_extension(mime) or '.bin'}"
    elif sniffed and not name.lower().endswith(IMAGE_EXTENSIONS[mime]):
        name = os.path.splitext(name)[0] + IMAGE_EXTENSIONS[mime]

    kind = "photo" if spec.get("image") and mime in PHOTO_MIME_TYPES else "document"
    return Attachment(filename=name, data=data, mime=mime, kind=kind)


def add_attachment(spec: dict, cfg: Config, sink: list) -> Attachment:
    """Build one attachment and add it to the sink, holding the count and total caps."""
    if len(sink) >= cfg.max_attachments:
        raise BadRequest(
            f"This request carries more attachments than the limit of {cfg.max_attachments}. "
            "Send fewer files."
        )
    attachment = build_attachment(spec, cfg, len(sink) + 1)
    total = sum(item.size for item in sink) + attachment.size
    if total > cfg.max_total_bytes:
        raise BadRequest(
            f"The attachments in this request add up to {size_label(total)}, over the "
            f"{size_label(cfg.max_total_bytes)} total limit. Send fewer files or smaller ones."
        )
    sink.append(attachment)
    LOG.info("Attachment ready: %s", attachment)
    return attachment


def plan_sends(text: str, attachments: Optional[list] = None) -> list[dict]:
    """Decide what goes to Telegram and in which order.

    A caption holds 1024 characters, so long text goes first as its own message
    and the media follows without a caption. Reply detection waits after the id
    of the last message in the plan, whichever message carries the text.
    """
    text = text or ""
    attachments = list(attachments or [])
    if not attachments:
        return [{"kind": "text", "text": chunk} for chunk in split_message(text)]
    steps: list[dict] = []
    caption = ""
    if text.strip():
        if len(text) <= CAPTION_LIMIT:
            caption = text
        else:
            steps.extend({"kind": "text", "text": chunk} for chunk in split_message(text))
    for position, attachment in enumerate(attachments):
        steps.append({
            "kind": "media",
            "attachment": attachment,
            "caption": caption if position == 0 else "",
        })
    return steps


def normalize_tools(tools: Any) -> list[dict]:
    """Reduce tool definitions to a small shape (name/description/parameters)."""
    out: list[dict] = []
    if not isinstance(tools, list):
        return out
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function_node = tool.get("function")
        fn: dict = function_node if isinstance(function_node, dict) else tool
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        item: dict[str, Any] = {"name": name.strip()}
        description = fn.get("description")
        if isinstance(description, str) and description.strip():
            item["description"] = description.strip()[:600]
        params = fn.get("parameters")
        if isinstance(params, dict):
            item["parameters"] = params
        out.append(item)
    return out


BASE_INSTRUCTIONS = (
    "- Answer the last USER message, in the language it uses.\n"
    "- Your reply goes straight to the client, so make it the final answer: no preambles like \"ok\" "
    "or \"I will send it\", and no remark about reading a message from a bridge."
)

AGENT_INSTRUCTIONS = BASE_INSTRUCTIONS + (
    "\n- If you need to run a tool, send one message that holds only JSON, with no words before or after it, "
    "and no ```:\n"
    '{"tool_calls":[{"name":"<tool name>","arguments":{...}}]}\n'
    "- You can put more than one tool in the same tool_calls array.\n"
    "- arguments must be an object that matches the tool parameters.\n"
    "- Use only tool names listed in [TOOLS], never invent new ones.\n"
    "- If no tool is needed, send plain text only. Never mix text and JSON in one message."
)

# Sent to the model when the request had to be trimmed to fit the cap.
TRIM_NOTE = (
    "[NOTE] This request was longer than the bridge can send, so it was trimmed: older messages "
    "were dropped and the newest one may be shortened. Ask for the missing part if you need it."
)


SYSTEM_REMINDER_RE = re.compile(r"<system_reminder>.*?</system_reminder>", re.S | re.I)


def strip_system_reminders(text: str) -> str:
    """Drop client system reminders from message text.

    They are large, they repeat on every turn, and they are the client's own housekeeping,
    not something the user said. Keeping them pushed every request over Telegram's limit.
    """
    if not text or "<system_reminder" not in text.lower():
        return text
    cleaned = SYSTEM_REMINDER_RE.sub("", text)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def one_line(text: Any, limit: int = 160) -> str:
    """Keep a description on one short line."""
    line = " ".join(str(text or "").split())
    if len(line) > limit:
        line = line[: limit - 3].rstrip() + "..."
    return line


def compact_tools(tools: list[dict]) -> list[str]:
    """One line per tool: the name, the required arguments, and a one-line description.

    The full JSON schema stays out of the message: it is what made one turn arrive as
    fourteen Telegram parts, and the bot only needs to know which tools exist.
    """
    lines: list[str] = []
    for tool in tools:
        name = str(tool.get("name") or "").strip()
        if not name:
            continue
        params = tool.get("parameters")
        required: list[str] = []
        if isinstance(params, dict) and isinstance(params.get("required"), list):
            required = [str(item) for item in params["required"] if isinstance(item, str)]
        head = f"{name}({', '.join(required)})" if required else name
        description = one_line(tool.get("description"), TOOL_DESC_CHARS)
        lines.append(f"- {head}: {description}" if description else f"- {head}")
    return lines


def tools_block_for(tools: list[dict]) -> str:
    """The compact [TOOLS] block, or nothing at all when the request carries no tools."""
    lines = compact_tools(tools)
    if not lines:
        return ""
    return "[TOOLS]\n" + "\n".join(lines) + "\n"


def client_rules_block(messages: list) -> str:
    """Extract client rule-list lines in order, keeping the complete block <= 800 chars."""
    rule_lines: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").lower() not in ("system", "developer"):
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        for line in content.splitlines():
            if re.match(r"^\s*(?:[*-]|(?:\d+[.)])|(?:\(\d+\)))\s+", line):
                rule_lines.append(line.strip())

    if not rule_lines:
        return ""
    block = "[CLIENT RULES]"
    for line in rule_lines:
        candidate = block + "\n" + line
        if len(candidate) > RULES_CHARS:
            break
        block = candidate
    return block if block != "[CLIENT RULES]" else ""


def build_prompt(body: dict, cfg: Config, request_id: str,
                 attachments: Optional[list] = None) -> tuple[str, list[dict]]:
    """Build the message that is sent to Instinct from an OpenAI request.

    Attachments found in content parts are added to the attachments list when one
    is given, and the text keeps a short placeholder in their place.
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise BadRequest("The request has no messages. Send messages with at least one entry.")
    tools = normalize_tools(body.get("tools"))

    conv: list[tuple[str, str]] = []
    system_dropped = 0
    client_rules = client_rules_block(messages)

    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user").lower()
        if role in ("system", "developer"):
            # Only the bounded rule-list lines are forwarded; all other client prompt text stays out.
            system_dropped += 1
            continue
        if role == "tool":
            call_id = message.get("tool_call_id") or "?"
            result = content_to_text(message.get("content"), cfg, attachments)
            conv.append(("TOOL_RESULT", f"(call_id={call_id})\n{truncate(result, TOOL_RESULT_CHARS)}"))
            continue
        if role == "assistant":
            calls = message.get("tool_calls")
            if isinstance(calls, list) and calls:
                rendered = []
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    call_fn_node = call.get("function")
                    fn: dict = call_fn_node if isinstance(call_fn_node, dict) else call
                    args = fn.get("arguments")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except Exception:
                            pass
                    rendered.append({"name": fn.get("name") or call.get("name"), "arguments": args})
                if rendered:
                    conv.append(("ASSISTANT", "Tool calls requested: " +
                                 json.dumps({"tool_calls": rendered}, ensure_ascii=False)))
            text = strip_system_reminders(content_to_text(message.get("content"), cfg, attachments)).strip()
            if text:
                conv.append(("ASSISTANT", truncate(text, cfg.max_prompt_chars)))
            continue
        text = strip_system_reminders(content_to_text(message.get("content"), cfg, attachments)).strip()
        if text:
            conv.append(("USER", truncate(text, cfg.max_prompt_chars)))

    if not conv:
        raise BadRequest("No user message in the request. Send at least one message with role=user.")

    if len(conv) > cfg.max_messages:
        conv = conv[-cfg.max_messages:]

    header = (
        f"=== INSTINCT BRIDGE {VERSION} ===\n"
        f"[REQUEST] {request_id} | mode={'agent' if tools else 'chat'}\n"
    )
    tools_block = tools_block_for(tools)
    instructions = AGENT_INSTRUCTIONS if tools else BASE_INSTRUCTIONS
    instructions_block = "[INSTRUCTIONS]\n" + instructions + "\n"

    def compose(items: list[tuple[str, str]], note_text: str = "") -> str:
        conv_text = "[CONVERSATION]\n" + "\n\n".join(f"{label}:\n{text}" for label, text in items)
        head = header + (client_rules + "\n" if client_rules else "")
        head += (note_text + "\n" if note_text else "") + tools_block
        return head + conv_text + "\n\n" + instructions_block

    note = ""
    prompt = compose(conv)
    if len(prompt) > cfg.max_prompt_chars:
        note = TRIM_NOTE
        dropped = 0
        while len(conv) > 1 and len(compose(conv, note)) > cfg.max_prompt_chars:
            conv.pop(0)
            dropped += 1
        prompt = compose(conv, note)
        if len(prompt) > cfg.max_prompt_chars:
            label, text = conv[-1]
            room = cfg.max_prompt_chars - (len(prompt) - len(text))
            for _ in range(4):
                conv[-1] = (label, truncate(text, max(200, room)))
                prompt = compose(conv, note)
                if len(prompt) <= cfg.max_prompt_chars:
                    break
                room -= (len(prompt) - cfg.max_prompt_chars) + 20
        LOG.info("Request %s trimmed: %d older message(s) dropped, %d characters sent (cap %d)",
                 request_id, dropped, len(prompt), cfg.max_prompt_chars)

    if len(prompt) > cfg.max_prompt_chars and tools_block:
        # Keep every tool if possible: strip the one-line descriptions first, and only
        # then drop whole lines.
        lines = compact_tools(tools)
        if any(": " in line for line in lines):
            lines = [line.split(": ", 1)[0] for line in lines]
            tools_block = "[TOOLS]\n" + "\n".join(lines) + "\n"
            prompt = compose(conv, note)
        while lines and len(prompt) > cfg.max_prompt_chars:
            lines.pop()
            tools_block = ("[TOOLS]\n" + "\n".join(lines) + "\n") if lines else ""
            prompt = compose(conv, note)
        LOG.warning("Request %s: kept %d of %d tools to stay under the cap of %d characters",
                    request_id, len(lines), len(tools), cfg.max_prompt_chars)

    if len(prompt) > cfg.max_prompt_chars and client_rules:
        # The client-rule block is optional context; drop whole lines from its end as needed.
        rule_lines = client_rules.splitlines()[1:]
        while len(prompt) > cfg.max_prompt_chars and rule_lines:
            rule_lines.pop()
            client_rules = "[CLIENT RULES]" + ("\n" + "\n".join(rule_lines) if rule_lines else "")
            prompt = compose(conv, note)
        if len(prompt) > cfg.max_prompt_chars and client_rules:
            client_rules = ""
            prompt = compose(conv, note)

    if len(prompt) > cfg.max_prompt_chars:
        LOG.warning("Request %s: %d characters, over the cap of %d, even after trimming",
                    request_id, len(prompt), cfg.max_prompt_chars)

    if system_dropped:
        LOG.debug("Request %s: reduced %d client prompt message(s) to bounded rules",
                  request_id, system_dropped)

    return prompt, tools


# ---------------------------------------------------------------------------
# Reading the Instinct reply and turning it into tool_calls
# ---------------------------------------------------------------------------

def strip_fences(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def iter_json_objects(text: str) -> Iterable[str]:
    """Every balanced JSON object found inside the text."""
    index = 0
    length = len(text)
    while index < length:
        start = text.find("{", index)
        if start < 0:
            return
        depth = 0
        in_string = False
        escaped = False
        for pos in range(start, length):
            char = text[pos]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    yield text[start:pos + 1]
                    index = pos + 1
                    break
        else:
            return


def normalize_calls(obj: Any, allowed: set[str]) -> Optional[list[dict]]:
    """Convert the shape returned by Instinct into a list of tool calls."""
    if not isinstance(obj, dict):
        return None

    items: Any = None
    if isinstance(obj.get("tool_calls"), list):
        items = obj["tool_calls"]
    elif isinstance(obj.get("tool_calls"), dict):
        items = [obj["tool_calls"]]
    elif isinstance(obj.get("tool_call"), dict):
        items = [obj["tool_call"]]
    elif isinstance(obj.get("tool_call"), list):
        items = obj["tool_call"]
    elif isinstance(obj.get("function"), dict) and obj["function"].get("name"):
        items = [obj]
    elif isinstance(obj.get("name"), str) and any(
        key in obj for key in ("arguments", "args", "parameters")
    ):
        items = [obj]

    if not items:
        return None

    calls: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_fn_node = item.get("function")
        fn: dict = item_fn_node if isinstance(item_fn_node, dict) else item
        name = fn.get("name") or item.get("tool") or item.get("tool_name")
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if allowed and name not in allowed:
            LOG.warning("Reply asked for a tool that is not in the request: %s", name)
            continue
        args: Any = fn.get("arguments", fn.get("args", fn.get("parameters", {})))
        if isinstance(args, str):
            candidate = args.strip()
            if not candidate:
                args = {}
            else:
                try:
                    parsed = json.loads(candidate)
                    args = parsed if isinstance(parsed, dict) else {"value": parsed}
                except Exception:
                    args = {"input": args}
        elif not isinstance(args, dict):
            args = {} if args is None else {"value": args}
        calls.append({"name": name, "arguments": args})
    return calls or None


def extract_tool_calls(text: str, allowed: set[str]) -> Optional[list[dict]]:
    """Return tool calls if the reply holds valid JSON for allowed tools, else None (plain text)."""
    raw = strip_fences(text)
    candidates = [raw]
    candidates.extend(iter_json_objects(raw))
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            obj = json.loads(candidate)
        except Exception:
            continue
        calls = normalize_calls(obj, allowed)
        if calls:
            return calls
    return None


def to_openai_tool_calls(calls: list[dict]) -> list[dict]:
    out = []
    for call in calls:
        out.append({
            "id": "call_" + secrets.token_hex(12),
            "type": "function",
            "function": {
                "name": call["name"],
                "arguments": json.dumps(call["arguments"], ensure_ascii=False, separators=(",", ":")),
            },
        })
    return out


# ---------------------------------------------------------------------------
# Transport: Telegram
# ---------------------------------------------------------------------------

class TelegramTransport:
    """Telethon connection on the user account, sending to and receiving from the Instinct bot."""

    MAX_SEND_ATTEMPTS = 4

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._client: Any = None
        self._entity: Any = None
        self._errors: Any = None
        self._lock: Optional[asyncio.Lock] = None
        self._sleep = asyncio.sleep
        self._started = threading.Event()

    # -- Lifecycle -------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run_loop, name="telegram-loop", daemon=True)
        self._thread.start()
        if not self._started.wait(timeout=30):
            raise TelegramError("The Telegram loop did not start within 30 seconds.")
        self._call(self._connect(), timeout=90)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        self._started.set()
        try:
            loop.run_forever()
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()

    def _call(self, coro, timeout: float):
        if self._loop is None:
            raise TelegramError("The Telegram loop is not running.")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise BridgeTimeout(
                f"Telegram did not answer within {int(timeout)} seconds. "
                "Check your connection and try again."
            ) from None

    def close(self) -> None:
        try:
            if self._client is not None and self._loop is not None:
                self._call(self._client.disconnect(), timeout=10)
        except Exception:
            pass
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
            if self._thread is not None:
                self._thread.join(timeout=5)
        self._client = None
        self._entity = None
        self._thread = None
        self._loop = None

    # -- Login -----------------------------------------------------------
    def login(self) -> None:
        """One-time interactive login (code on your phone plus the 2FA password if you have one)."""
        self.cfg.require_telegram()
        try:
            from telethon import TelegramClient
        except ImportError:
            raise ConfigError(
                "The telethon package is not installed. Run: pip install telethon"
            ) from None

        client = TelegramClient(
            self.cfg.session,
            self.cfg.api_id,
            self.cfg.api_hash,
            device_model="Instinct Bridge",
            system_version="Python",
            app_version=VERSION,
        )
        print("A code is on its way in Telegram. Type it here (and the 2FA password if you have one).",
              flush=True)
        client.start()
        me = client.get_me()
        print(f"Logged in as: {getattr(me, 'first_name', '') or ''} "
              f"({getattr(me, 'username', '') or getattr(me, 'id', '')})", flush=True)
        print(f"Session file saved to: {self._session_path()}", flush=True)
        client.disconnect()

    def status(self) -> dict:
        try:
            self.start()
        except NotAuthorized as exc:
            return {
                "authorized": False,
                "bot": self.cfg.bot,
                "session": self._session_path(),
                "message": exc.message,
            }
        return self._call(self._status(), timeout=60)

    async def _status(self) -> dict:
        client = self._client
        authorized = bool(client and await client.is_user_authorized())
        info: dict[str, Any] = {
            "authorized": authorized,
            "bot": self.cfg.bot,
            "session": self._session_path(),
            "model": self.cfg.model,
            "timeout": self.cfg.timeout,
        }
        if authorized:
            me = await client.get_me()
            info["user"] = getattr(me, "username", None) or getattr(me, "id", None)
        if authorized and self._entity is None:
            try:
                self._entity = await client.get_entity(self.cfg.bot)
            except Exception as exc:  # noqa: BLE001
                info["bot_error"] = str(exc)
        if self._entity is not None:
            info["bot_resolved"] = True
            info["bot_id"] = getattr(self._entity, "id", None)
        return info

    # -- Connection ------------------------------------------------------
    def _session_path(self) -> str:
        path = self.cfg.session
        return path if path.endswith(".session") else path + ".session"

    def _secure_session_file(self) -> None:
        try:
            if os.name == "posix":
                os.chmod(self._session_path(), 0o600)
        except OSError:
            pass

    async def _connect(self) -> None:
        if self._client is not None and self._client.is_connected() and self._entity is not None:
            return
        try:
            from telethon import TelegramClient, errors
        except ImportError:
            raise ConfigError(
                "The telethon package is not installed. Run: pip install telethon"
            ) from None
        self._errors = errors
        if self._lock is None:
            self._lock = asyncio.Lock()
        if self._client is None:
            self._client = TelegramClient(
                self.cfg.session,
                self.cfg.api_id,
                self.cfg.api_hash,
                device_model="Instinct Bridge",
                system_version="Python",
                app_version=VERSION,
            )
        await self._client.connect()
        self._secure_session_file()
        if not await self._client.is_user_authorized():
            raise NotAuthorized(
                "This account is not logged in to Telegram. Run once: python bridge.py --login"
            )
        if self._entity is None:
            try:
                self._entity = await self._client.get_entity(self.cfg.bot)
            except Exception as exc:  # noqa: BLE001
                raise TelegramError(
                    f"Cannot find the bot {self.cfg.bot}. Open the chat with it in Telegram, press Start, "
                    "then try again.",
                    str(exc),
                ) from exc

    # -- Request ---------------------------------------------------------
    def complete(self, prompt: str, timeout: Optional[float] = None,
                 attachments: Optional[list] = None) -> str:
        timeout = float(timeout if timeout is not None else self.cfg.timeout)
        self.start()
        loop = self._loop
        if loop is None:
            raise TelegramError("The Telegram loop is not running.")
        deadline = time.monotonic() + timeout
        future = asyncio.run_coroutine_threadsafe(self._ask(prompt, deadline, attachments), loop)
        try:
            return future.result(timeout=timeout + 20)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise BridgeTimeout(
                f"No reply from Instinct within {int(timeout)} seconds. "
                "Try again, or raise BRIDGE_TIMEOUT."
            ) from None

    async def _ask(self, prompt: str, deadline: float,
                   attachments: Optional[list] = None) -> str:
        await self._connect()
        assert self._lock is not None
        async with self._lock:
            plan = plan_sends(prompt, attachments)
            media = sum(1 for step in plan if step["kind"] == "media")
            LOG.info("Sending request to %s (%d characters, %d attachment(s))",
                     self.cfg.bot, len(prompt), media)
            first_id = await self._send_plan(plan, deadline)
            if not first_id:
                raise TelegramError(
                    "Telegram accepted the message but returned no id, so no reply can be awaited."
                )
            text = await self._collect(first_id - 1, deadline)
        if not text.strip():
            raise BridgeTimeout(
                f"No reply from Instinct within {int(self.cfg.timeout)} seconds. Try again, "
                "or raise BRIDGE_TIMEOUT."
            )
        LOG.info("Reply received (%d characters)", len(text))
        return text

    async def _send_plan(self, plan: list[dict], deadline: float) -> int:
        """Send the planned messages in order and return the id of the first one.

        The reply is collected after the first message, not the last, so an answer the bot
        sends while a big attachment is still uploading is not missed.
        """
        first_id = 0
        for step in plan:
            if step["kind"] == "text":
                message = await self._send(step["text"], deadline)
            else:
                message = await self._send_file(step["attachment"], step["caption"], deadline)
            message_id = getattr(message, "id", 0) or 0
            if not first_id:
                first_id = message_id
        return first_id

    async def _send(self, text: str, deadline: float):
        return await self._retry_send(
            lambda: self._client.send_message(self._entity, text, parse_mode=None, link_preview=False),
            deadline,
        )

    async def _send_file(self, attachment: Attachment, caption: str, deadline: float):
        """Send one attachment: an allow-listed image as a photo, anything else as a document."""

        def build():
            buffer = io.BytesIO(attachment.data)
            # Telethon reads the name to decide the photo path, so it must carry the extension.
            buffer.name = attachment.filename
            return self._client.send_file(
                self._entity,
                buffer,
                caption=caption or None,
                force_document=attachment.kind != "photo",
                mime_type=attachment.mime,
                parse_mode=None,
            )

        return await self._retry_send(build, deadline)

    async def _retry_send(self, build, deadline: float):
        """Run one send call, with flood-wait and network handling for text and files alike.

        A flood wait is not a failure: Telegram names the number of seconds it wants, so
        the bridge waits (never more than FLOOD_WAIT_CAP seconds) and sends again. It does
        that at most MAX_FLOOD_WAITS times, then gives up with a clear message instead of
        letting the request die on the first one.
        """
        errors = self._errors
        last_error: Optional[Exception] = None
        flood_waits = 0
        network_attempts = 0
        while True:
            try:
                return await build()
            except (errors.FloodWaitError, errors.SlowModeWaitError) as exc:
                flood_waits += 1
                requested = float(getattr(exc, "seconds", 0) or 30.0)
                wait = min(requested, FLOOD_WAIT_CAP) + 1.0 + random.uniform(0, 1.5)
                if flood_waits > MAX_FLOOD_WAITS:
                    raise TelegramError(
                        "Telegram kept asking for a flood wait, so the bridge stopped retrying the send. "
                        f"It waited {MAX_FLOOD_WAITS} times. Wait a few minutes, then try again.",
                        f"flood wait {int(requested)} seconds on wait {flood_waits}",
                    ) from exc
                remaining = deadline - time.monotonic()
                if wait >= remaining:
                    raise TelegramError(
                        f"Telegram asked for a {int(requested)} second wait before sending (flood wait), "
                        f"and this request has less time left than that. Try again in {int(wait)} seconds."
                    ) from exc
                LOG.warning(
                    "Telegram flood wait: %d second(s) requested, waiting %.0f seconds "
                    "(wait %d of %d) and then sending again",
                    int(requested), wait, flood_waits, MAX_FLOOD_WAITS,
                )
                await self._sleep(wait)
            except errors.ChatWriteForbiddenError as exc:
                raise TelegramError(
                    f"Not allowed to write in the chat with {self.cfg.bot}. "
                    "Open the chat and press Start.",
                    str(exc),
                ) from exc
            except errors.UserIsBlockedError as exc:
                raise TelegramError(
                    "The account has blocked the bot, or the bot closed the chat.", str(exc)
                ) from exc
            except errors.InputUserDeactivatedError as exc:
                raise TelegramError(
                    "The Telegram account is deactivated and cannot send.", str(exc)
                ) from exc
            except (errors.ServerError, errors.TimedOutError, ConnectionError, OSError) as exc:
                last_error = exc
                network_attempts += 1
                if network_attempts >= self.MAX_SEND_ATTEMPTS:
                    break
                backoff = min(8.0, 1.5 * network_attempts) + random.uniform(0, 1.0)
                LOG.warning(
                    "Network problem while sending (%s), retrying in %.1f seconds",
                    type(exc).__name__, backoff,
                )
                await self._sleep(backoff)
            except errors.RPCError as exc:
                raise TelegramError(
                    "Telegram rejected the message. Try again in a moment.", str(exc)
                ) from exc
        raise TelegramError(
            "Could not send the message to Telegram after several attempts. "
            "Check your connection and try again.",
            str(last_error) if last_error else "",
        )

    async def _collect(self, min_id: int, deadline: float) -> str:
        """Collect the bot reply (it may arrive as several messages) until it goes quiet or time runs out."""
        parts: list[tuple[int, str]] = []
        quiet = self.cfg.quiet_gap
        last_at = 0.0
        while time.monotonic() < deadline:
            try:
                async for message in self._client.iter_messages(
                    self._entity, min_id=min_id, wait_time=quiet
                ):
                    if getattr(message, "out", False):
                        continue
                    text = (message.text or message.message or "").strip()
                    if text:
                        parts.append((getattr(message, "id", 0) or 0, text))
                        last_at = time.monotonic()
                        min_id = max(min_id, getattr(message, "id", min_id) or min_id)
                    if time.monotonic() >= deadline:
                        break
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if parts:
                    LOG.warning("Error while waiting for the rest of the reply: %s", exc)
                    break
                raise TelegramError(
                    "An error occurred while waiting for the Instinct reply from Telegram.", str(exc)
                ) from exc
            if parts and (time.monotonic() - last_at) >= quiet * 0.9:
                break
        # iter_messages yields newest first, so sort by message id to keep the reply in order.
        return "\n".join(text for _, text in sorted(parts, key=lambda item: item[0]))


class FakeTransport:
    """Local stand-in without Telegram, for demos and for server tests."""

    def __init__(self, cfg: Optional[Config] = None) -> None:
        self.cfg = cfg or Config()
        self.prompts: list[str] = []
        self.attachments: list[Attachment] = []

    def start(self) -> None:
        return None

    def close(self) -> None:
        return None

    def login(self) -> None:
        return None

    def status(self) -> dict:
        return {
            "authorized": True,
            "user": "fake-user",
            "bot": self.cfg.bot + " (fake)",
            "session": "(fake)",
            "model": self.cfg.model,
            "timeout": self.cfg.timeout,
        }

    def complete(self, prompt: str, timeout: Optional[float] = None,
                 attachments: Optional[list] = None) -> str:
        self.prompts.append(prompt)
        self.attachments.extend(attachments or [])
        time.sleep(0.02)
        note = ""
        if attachments:
            names = ", ".join(f"{item.filename} ({item.size} bytes, {item.kind})" for item in attachments)
            note = f"Fake bridge: {len(attachments)} attachment(s) would go to Telegram: {names}\n"
        tools = self._tools_from_prompt(prompt)
        if tools:
            first = tools[0]
            params_node = first.get("parameters")
            params: dict = params_node if isinstance(params_node, dict) else {}
            required_node = params.get("required")
            required: list = required_node if isinstance(required_node, list) else []
            args = {key: "test" for key in required if isinstance(key, str)}
            return json.dumps(
                {"tool_calls": [{"name": first.get("name"), "arguments": args}]},
                ensure_ascii=False,
            )
        last_user = ""
        marker = "USER:\n"
        if marker in prompt:
            tail = prompt.rsplit(marker, 1)[1]
            last_user = tail.split("\n\n[INSTRUCTIONS]", 1)[0]
        return note + "Fake bridge reply (no Telegram):\n" + last_user.strip()[:300]

    @staticmethod
    def _tools_from_prompt(prompt: str) -> list[dict]:
        """Read the compact tool list: "- name(required args): description"."""
        marker = "[TOOLS]\n"
        if marker not in prompt:
            return []
        block = prompt.split(marker, 1)[1].split("[CONVERSATION]", 1)[0]
        tools: list[dict] = []
        for line in block.splitlines():
            line = line.strip()
            if not line.startswith("- "):
                continue
            head = line[2:].split(":", 1)[0].strip()
            name, _, rest = head.partition("(")
            required = [item.strip() for item in rest.rstrip(")").split(",") if item.strip()]
            if name.strip():
                tools.append({"name": name.strip(), "parameters": {"required": required}})
        return tools


# ---------------------------------------------------------------------------
# OpenAI-compatible server
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Anthropic Messages API (Claude Code, and any other client that speaks it)
# ---------------------------------------------------------------------------

def _anthropic_text(content: Any) -> str:
    """Join the text parts of an Anthropic content value."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text") or ""))
        return "\n".join(item for item in parts if item)
    return ""


def anthropic_to_openai(body: dict) -> dict:
    """Turn an Anthropic /v1/messages request into the shape build_prompt reads.

    Text, tool_use, tool_result and base64 images all map onto the OpenAI shapes the
    rest of the bridge already handles, so one prompt builder serves both clients.
    """
    messages: list[dict] = []
    system = _anthropic_text(body.get("system"))
    if system.strip():
        messages.append({"role": "system", "content": system})

    raw = body.get("messages")
    if not isinstance(raw, list) or not raw:
        raise BadRequest("The request has no messages. Send messages with at least one entry.")

    for message in raw:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user").lower()
        content = message.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            continue
        texts: list[str] = []
        calls: list[dict] = []
        results: list[dict] = []
        images: list[dict] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                texts.append(str(part.get("text") or ""))
            elif ptype == "tool_use":
                calls.append({
                    "id": str(part.get("id") or "toolu_" + secrets.token_hex(8)),
                    "type": "function",
                    "function": {
                        "name": str(part.get("name") or ""),
                        "arguments": json.dumps(part.get("input") or {}, ensure_ascii=False),
                    },
                })
            elif ptype == "tool_result":
                value = part.get("content")
                if isinstance(value, str):
                    text = value
                else:
                    text = _anthropic_text(value)
                    if not text:
                        try:
                            text = json.dumps(value, ensure_ascii=False)
                        except Exception:
                            text = str(value)
                results.append({
                    "role": "tool",
                    "tool_call_id": str(part.get("tool_use_id") or "?"),
                    "content": text,
                })
            elif ptype == "image":
                source_node = part.get("source")
                source: dict = source_node if isinstance(source_node, dict) else {}
                if source.get("type") == "base64":
                    media = str(source.get("media_type") or "image/png")
                    data = str(source.get("data") or "")
                    images.append({"type": "image_url", "image_url": {"url": f"data:{media};base64,{data}"}})
        if results:
            messages.extend(results)
        if role == "assistant":
            item: dict[str, Any] = {"role": "assistant", "content": "\n".join(t for t in texts if t)}
            if calls:
                item["tool_calls"] = calls
            if item["content"] or calls:
                messages.append(item)
        else:
            text = "\n".join(t for t in texts if t)
            if text or images:
                if images:
                    parts = images + ([{"type": "text", "text": text}] if text else [])
                    messages.append({"role": role, "content": parts})
                else:
                    messages.append({"role": role, "content": text})

    tools: list[dict] = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        schema = tool.get("input_schema")
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        tools.append({"type": "function", "function": {
            "name": name.strip(),
            "description": tool.get("description") or "",
            "parameters": schema,
        }})

    out: dict[str, Any] = {"messages": messages}
    if tools:
        out["tools"] = tools
    return out


@dataclass
class ChatResult:
    id: str
    created: int
    model: str
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    finish_reason: str = "stop"
    prompt_chars: int = 0

    @property
    def message(self) -> dict:
        message: dict[str, Any] = {"role": "assistant"}
        if self.tool_calls:
            message["content"] = None
            message["tool_calls"] = self.tool_calls
        else:
            message["content"] = self.content
        return message

    def usage(self) -> dict:
        prompt_tokens = max(1, self.prompt_chars // 4)
        completion_chars = len(self.content) + sum(
            len(call.get("function", {}).get("arguments", "")) for call in self.tool_calls
        )
        completion_tokens = max(1, completion_chars // 4)
        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }

    def response(self) -> dict:
        return {
            "id": self.id,
            "object": "chat.completion",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "message": self.message, "finish_reason": self.finish_reason}],
            "usage": self.usage(),
        }


    def anthropic_response(self) -> dict:
        content: list[dict] = []
        if self.tool_calls:
            for call in self.tool_calls:
                fn = call.get("function") or {}
                try:
                    parsed = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    parsed = {}
                content.append({
                    "type": "tool_use",
                    "id": call.get("id") or "toolu_" + secrets.token_hex(8),
                    "name": fn.get("name") or "",
                    "input": parsed if isinstance(parsed, dict) else {"value": parsed},
                })
        else:
            content.append({"type": "text", "text": self.content})
        usage = self.usage()
        return {
            "id": self.id.replace("chatcmpl-", "msg_"),
            "type": "message",
            "role": "assistant",
            "model": self.model,
            "content": content,
            "stop_reason": "tool_use" if self.tool_calls else "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": usage["prompt_tokens"], "output_tokens": usage["completion_tokens"]},
        }


class BridgeApp:
    def __init__(self, cfg: Config, transport: Any) -> None:
        self.cfg = cfg
        self.transport = transport
        # One Telegram conversation means one request at a time. A request that has to
        # wait holds this lock; it gives up with a 503 instead of hanging forever.
        self._conversation = threading.Lock()

    def start(self) -> None:
        self.transport.start()

    def close(self) -> None:
        try:
            self.transport.close()
        except Exception:  # noqa: BLE001
            pass

    # -- One conversation at a time ---------------------------------------
    def _take_conversation(self, request_id: str) -> None:
        """Take the single conversation slot, or fail cleanly after a bounded wait.

        Two requests at once would interleave in the same bot chat and each could read
        the other's reply, so the bridge serves them one after another. Waiting is
        bounded by BRIDGE_QUEUE_TIMEOUT (120 seconds by default): past that the client
        gets a 503 with a plain message instead of a request that hangs.
        """
        limit = max(0.0, float(self.cfg.queue_timeout))
        started = time.monotonic()
        acquired = (self._conversation.acquire(timeout=limit) if limit > 0
                    else self._conversation.acquire(blocking=False))
        waited = time.monotonic() - started
        if not acquired:
            LOG.warning(
                "Request %s gave up after waiting %.1f seconds: the bridge is busy with another request",
                request_id, waited,
            )
            raise BridgeBusy(
                f"The bridge is busy with another request. It waited {int(limit)} seconds for its turn "
                "and gave up. The bridge handles one request at a time because it is one Telegram "
                "conversation, so send this request again in a moment."
            )
        if waited >= 0.1:
            LOG.info("Request %s waited %.1f seconds for the previous request to finish",
                     request_id, waited)

    def _release_conversation(self) -> None:
        try:
            self._conversation.release()
        except RuntimeError:  # released by a thread that never took it
            LOG.warning("Tried to release the conversation lock without holding it")

    def models(self) -> dict:
        return {
            "object": "list",
            "data": [{
                "id": self.cfg.model,
                "object": "model",
                "created": 1735689600,
                "owned_by": "instinct-bridge",
            }],
        }

    def messages(self, body: dict) -> ChatResult:
        """Handle an Anthropic /v1/messages request."""
        return self.chat(anthropic_to_openai(body))

    def chat(self, body: dict) -> ChatResult:
        request_id = "req_" + secrets.token_hex(8)
        attachments: list[Attachment] = []
        # Build the prompt first: a bad request is refused at once, before it queues.
        prompt, tools = build_prompt(body, self.cfg, request_id, attachments)
        allowed = {tool["name"] for tool in tools}
        self._take_conversation(request_id)
        try:
            started = time.monotonic()
            reply = self.transport.complete(prompt, self.cfg.timeout, attachments=attachments)
            LOG.info("Request %s finished in %.1f seconds", request_id, time.monotonic() - started)
        finally:
            self._release_conversation()

        calls = extract_tool_calls(reply, allowed) if tools else None
        if calls:
            return ChatResult(
                id="chatcmpl-" + secrets.token_hex(10),
                created=int(time.time()),
                model=self.cfg.model,
                tool_calls=to_openai_tool_calls(calls),
                finish_reason="tool_calls",
                prompt_chars=len(prompt),
            )
        return ChatResult(
            id="chatcmpl-" + secrets.token_hex(10),
            created=int(time.time()),
            model=self.cfg.model,
            content=strip_fences(reply),
            finish_reason="stop",
            prompt_chars=len(prompt),
        )


def openai_error(exc: BridgeError) -> dict:
    return {
        "error": {
            "message": exc.message,
            "type": exc.error_type,
            "code": exc.error_type,
            "param": None,
        }
    }


class BridgeHandler(BaseHTTPRequestHandler):
    app: BridgeApp  # set by make_handler
    server_version = f"InstinctBridge/{VERSION}"
    protocol_version = "HTTP/1.1"

    # -- Reply helpers ---------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        LOG.debug("%s - %s", self.address_string(), fmt % args)

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, x-api-key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self._cors()
        self.end_headers()
        self.wfile.write(raw)

    def _fail(self, exc: BridgeError) -> None:
        if exc.detail:
            LOG.warning("%s: %s", exc.error_type, exc.detail)
        self._json(exc.http_status, openai_error(exc))

    def _authorized(self) -> bool:
        key = self.app.cfg.api_key
        if not key:
            return True
        header = self.headers.get("Authorization", "") or ""
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not token:
            token = (self.headers.get("x-api-key", "") or "").strip()
        try:
            return secrets.compare_digest(token, key)
        except TypeError:
            return False

    def _read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise BadRequest("The request body is malformed (bad Content-Length).") from None
        if length <= 0:
            raise BadRequest("The request body is empty. Send JSON with model and messages.")
        if length > MAX_BODY_BYTES:
            raise BadRequest(
                f"The request body is larger than the allowed limit ({MAX_BODY_BYTES // (1024 * 1024)} MB). "
                "Send fewer or smaller attachments."
            )
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            raise BadRequest("Cannot parse the request JSON. Make sure it is valid JSON.") from None
        if not isinstance(body, dict):
            raise BadRequest("The request body must be a JSON object.")
        return body

    # -- Routes ----------------------------------------------------------
    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path in ("/health", "/healthz"):
            self._json(200, {
                "status": "ok",
                "model": self.app.cfg.model,
                "bot": self.app.cfg.bot,
                "version": VERSION,
            })
            return
        if path in ("/v1/models", "/models"):
            if not self._authorized():
                self._fail(Unauthorized("Wrong API key. Use the same BRIDGE_API_KEY in the client."))
                return
            self._json(200, self.app.models())
            return
        if path.startswith("/v1/models/"):
            model_id = path[len("/v1/models/"):]
            self._json(200, {
                "id": model_id or self.app.cfg.model,
                "object": "model",
                "created": 1735689600,
                "owned_by": "instinct-bridge",
            })
            return
        self._json(404, {"error": {"message": "Route not found.", "type": "not_found"}})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path in ("/v1/messages", "/messages", "/v1/messages/count_tokens"):
            self._post_messages(path)
            return
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._json(404, {"error": {"message": "Route not found.", "type": "not_found"}})
            return
        if not self._authorized():
            self._fail(Unauthorized("Wrong API key. Use the same BRIDGE_API_KEY in the client."))
            return
        try:
            body = self._read_body()
            stream = bool(body.get("stream"))
            result = self.app.chat(body)
        except BridgeError as exc:
            self._fail(exc)
            return
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Unexpected error")
            self._fail(BridgeError("Unexpected bridge error. Check the log.", str(exc)))
            return
        if stream:
            self._stream(result)
        else:
            self._json(200, result.response())

    # -- Anthropic Messages API -------------------------------------------
    def _fail_anthropic(self, exc: BridgeError) -> None:
        if exc.detail:
            LOG.warning("%s: %s", exc.error_type, exc.detail)
        self._json(exc.http_status, {"type": "error", "error": {
            "type": exc.error_type,
            "message": str(exc),
        }})

    def _post_messages(self, path: str) -> None:
        if not self._authorized():
            self._fail_anthropic(Unauthorized("Wrong API key. Use the same BRIDGE_API_KEY in the client."))
            return
        try:
            body = self._read_body()
            if path.endswith("/count_tokens"):
                prompt, _ = build_prompt(anthropic_to_openai(body), self.app.cfg, "req_count")
                self._json(200, {"input_tokens": max(1, len(prompt) // 4)})
                return
            stream = bool(body.get("stream"))
            result = self.app.messages(body)
        except BridgeError as exc:
            self._fail_anthropic(exc)
            return
        except Exception as exc:  # noqa: BLE001
            LOG.exception("Unexpected error")
            self._fail_anthropic(BridgeError("Unexpected bridge error. Check the log.", str(exc)))
            return
        if stream:
            self._stream_anthropic(result)
        else:
            self._json(200, result.anthropic_response())

    def _stream_anthropic(self, result: ChatResult) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self._cors()
        self.end_headers()
        self.close_connection = True

        usage = result.usage()
        message = result.anthropic_response()

        def emit(event: str, payload: dict) -> None:
            data = json.dumps(payload, ensure_ascii=False)
            try:
                self.wfile.write(f"event: {event}\ndata: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                raise

        try:
            emit("message_start", {"type": "message_start", "message": {
                "id": message["id"], "type": "message", "role": "assistant", "model": result.model,
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": usage["prompt_tokens"], "output_tokens": 0},
            }})
            emit("ping", {"type": "ping"})
            if result.tool_calls:
                for index, block in enumerate(message["content"]):
                    emit("content_block_start", {"type": "content_block_start", "index": index,
                                                 "content_block": {"type": "tool_use", "id": block["id"],
                                                                   "name": block["name"], "input": {}}})
                    emit("content_block_delta", {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": json.dumps(block["input"], ensure_ascii=False),
                        },
                    })
                    emit("content_block_stop", {"type": "content_block_stop", "index": index})
            else:
                emit("content_block_start", {"type": "content_block_start", "index": 0,
                                             "content_block": {"type": "text", "text": ""}})
                text = result.content
                step = 80
                for start in range(0, len(text), step):
                    emit("content_block_delta", {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": text[start:start + step]},
                    })
                emit("content_block_stop", {"type": "content_block_stop", "index": 0})
            emit("message_delta", {"type": "message_delta",
                                   "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
                                   "usage": {"output_tokens": usage["completion_tokens"]}})
            emit("message_stop", {"type": "message_stop"})
        except (BrokenPipeError, ConnectionResetError):
            LOG.info("Client closed the Anthropic stream early")
            return

    # -- SSE --------------------------------------------------------------
    def _stream(self, result: ChatResult) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self._cors()
        self.end_headers()
        self.close_connection = True

        def send(delta: dict, finish: Optional[str] = None) -> None:
            payload = {
                "id": result.id,
                "object": "chat.completion.chunk",
                "created": result.created,
                "model": result.model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            self._write_sse(payload)

        try:
            send({"role": "assistant", "content": ""})
            if result.tool_calls:
                send({"tool_calls": [
                    {
                        "index": index,
                        "id": call["id"],
                        "type": "function",
                        "function": call["function"],
                    }
                    for index, call in enumerate(result.tool_calls)
                ]})
            else:
                text = result.content
                step = 80
                for start in range(0, len(text), step):
                    send({"content": text[start:start + step]})
            final = {
                "id": result.id,
                "object": "chat.completion.chunk",
                "created": result.created,
                "model": result.model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": result.finish_reason}],
                "usage": result.usage(),
            }
            self._write_sse(final)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            LOG.debug("The client closed the connection while the stream was being written")

    def _write_sse(self, payload: dict) -> None:
        chunk = "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
        self.wfile.write(chunk.encode("utf-8"))
        self.wfile.flush()


def make_handler(app: BridgeApp):
    class _Handler(BridgeHandler):
        pass

    _Handler.app = app
    return _Handler


def serve(app: BridgeApp) -> None:
    try:
        httpd = ThreadingHTTPServer((app.cfg.host, app.cfg.port), make_handler(app))
    except OSError as exc:
        raise ConfigError(
            f"Cannot open port {app.cfg.port} on {app.cfg.host}. Is the port busy? "
            "Change it with BRIDGE_PORT.",
            str(exc),
        ) from exc
    httpd.daemon_threads = True
    print(f"Instinct bridge listening on http://{app.cfg.host}:{app.cfg.port}/v1", flush=True)
    print(f"Model: {app.cfg.model} | Bot: {app.cfg.bot} | Timeout: {int(app.cfg.timeout)}s",
          flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.", flush=True)
    finally:
        httpd.server_close()
        app.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bridge.py",
        description="Bridge between you and Instinct over Telegram (CLI + OpenAI-compatible server).",
    )
    parser.add_argument("prompt", nargs="*", help="The request to send to Instinct")
    parser.add_argument("--serve", action="store_true", help="Run the OpenAI-compatible server")
    parser.add_argument("--host", default=None, help="Server address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Server port (default 8787)")
    parser.add_argument("--timeout", type=float, default=None, help="Maximum seconds to wait for a reply")
    parser.add_argument("--model", default=None, help="Model name the server advertises")
    parser.add_argument("--bot", default=None, help="Instinct bot username")
    parser.add_argument("--session", default=None, help="Telethon session file path")
    parser.add_argument("--login", action="store_true", help="Interactive login, run once")
    parser.add_argument("--status", action="store_true", help="Show the connection status")
    parser.add_argument("--fake", action="store_true", help="Demo mode without Telegram")
    parser.add_argument("--json", action="store_true", help="Print the result as JSON")
    parser.add_argument("--log-level", default=None, help="DEBUG/INFO/WARNING/ERROR")
    parser.add_argument("--env-file", default=".env", help="Optional .env file (default .env)")
    return parser


def apply_args(cfg: Config, args: argparse.Namespace) -> Config:
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    if args.timeout:
        cfg.timeout = max(5.0, args.timeout)
    if args.model:
        cfg.model = args.model
    if args.bot:
        cfg.bot = args.bot if args.bot.startswith("@") else "@" + args.bot
    if args.session:
        cfg.session = args.session
    if args.log_level:
        cfg.log_level = args.log_level.upper()
    if args.fake:
        cfg.fake = True
    return cfg


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        load_env_file(args.env_file)
        cfg = apply_args(Config.from_env(), args)
        register_secrets(cfg)
        setup_logging(cfg.log_level)

        if args.fake:
            LOG.warning("Demo mode (--fake): no Telegram, no real replies.")
        else:
            cfg.require_telegram()

        if args.login:
            TelegramTransport(cfg).login()
            return 0

        transport: Any = FakeTransport(cfg) if cfg.fake else TelegramTransport(cfg)

        if args.status:
            info = transport.status()
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return 0

        if args.serve:
            app = BridgeApp(cfg, transport)
            app.start()
            serve(app)
            return 0

        text = " ".join(args.prompt).strip()
        if not text and not sys.stdin.isatty():
            text = sys.stdin.read().strip()
        if not text:
            parser.error('Type the request: python bridge.py "your request"')
        body = {"messages": [{"role": "user", "content": text}]}
        prompt, _ = build_prompt(body, cfg, "cli_" + secrets.token_hex(4))
        reply = transport.complete(prompt, cfg.timeout)
        if args.json:
            print(json.dumps({"content": strip_fences(reply)}, ensure_ascii=False, indent=2))
        else:
            print(strip_fences(reply))
        return 0
    except BridgeError as exc:
        if exc.detail:
            LOG.debug("Details: %s", exc.detail)
        print(f"Error: {exc.message}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())

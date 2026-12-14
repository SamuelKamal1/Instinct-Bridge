#!/usr/bin/env python3
"""Local tests for the bridge: no Telegram and no internet.

Run:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import base64
import http.client
import json
import logging
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402

# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------

class ScriptedTransport:
    """A transport that returns prepared replies in order."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []
        self.attachments = []
        self.started = False

    def start(self):
        self.started = True

    def close(self):
        return None

    def status(self):
        return {"authorized": True, "user": "test", "bot": "test", "session": "test"}

    def complete(self, prompt, timeout=None, attachments=None):
        self.prompts.append(prompt)
        self.attachments.append(list(attachments or []))
        if not self.replies:
            raise AssertionError("No prepared reply left for this request")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def make_cfg(**kwargs):
    cfg = bridge.Config()
    cfg.timeout = 30.0
    for key, value in kwargs.items():
        setattr(cfg, key, value)
    return cfg


class ServerHarness:
    """A real server on a random port, backed by a fake transport."""

    def __init__(self, replies, cfg=None, transport=None):
        self.cfg = cfg or make_cfg()
        self.transport = transport if transport is not None else ScriptedTransport(replies)
        self.app = bridge.BridgeApp(self.cfg, self.transport)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), bridge.make_handler(self.app))
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=payload, headers=hdrs)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, raw


TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Reads a file from the project",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
}


# ---------------------------------------------------------------------------
# Building the prompt
# ---------------------------------------------------------------------------

class PromptTests(unittest.TestCase):
    def test_tools_and_instruction_are_included(self):
        body = {
            "messages": [{"role": "user", "content": "read main.py"}],
            "tools": [TOOL],
        }
        prompt, tools = bridge.build_prompt(body, make_cfg(), "req_1")
        self.assertEqual([t["name"] for t in tools], ["read_file"])
        self.assertIn("[TOOLS]", prompt)
        self.assertIn("read_file", prompt)
        self.assertIn("tool_calls", prompt)
        self.assertIn("mode=agent", prompt)
        self.assertIn("read main.py", prompt)

    def test_no_tools_no_instruction(self):
        prompt, tools = bridge.build_prompt(
            {"messages": [{"role": "user", "content": "ping"}]}, make_cfg(), "req_2"
        )
        self.assertEqual(tools, [])
        self.assertNotIn("[TOOLS]", prompt)
        self.assertNotIn('"tool_calls"', prompt)
        self.assertIn("mode=chat", prompt)

    def test_system_rules_are_forwarded_and_history_is_kept(self):
        body = {"messages": [
            {"role": "system", "content": "Intro prose\n- Be precise\n1. Keep context"},
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "second question"},
        ]}
        prompt, _ = bridge.build_prompt(body, make_cfg(), "req_3")
        self.assertIn("[CLIENT RULES]\n- Be precise\n1. Keep context", prompt)
        self.assertNotIn("Intro prose", prompt)
        self.assertNotIn("[SYSTEM]", prompt)
        self.assertLess(prompt.index("[CLIENT RULES]"), prompt.index("[CONVERSATION]"))
        self.assertLess(prompt.index("first question"), prompt.index("first answer"))
        self.assertLess(prompt.index("first answer"), prompt.index("second question"))

    def test_tool_results_are_forwarded(self):
        body = {"messages": [
            {"role": "user", "content": "read the file"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"path":"main.py"}'}}
            ]},
            {"role": "tool", "tool_call_id": "call_1", "content": "print('hello')"},
        ]}
        prompt, _ = bridge.build_prompt(body, make_cfg(), "req_4")
        self.assertIn("TOOL_RESULT", prompt)
        self.assertIn("call_id=call_1", prompt)
        self.assertIn("print('hello')", prompt)
        self.assertIn("read_file", prompt)

    def test_multipart_content_is_flattened(self):
        body = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "look at the image"},
            {"type": "image_url", "image_url": {"url": "http://x/y.png"}},
        ]}]}
        prompt, _ = bridge.build_prompt(body, make_cfg(), "req_5")
        self.assertIn("look at the image", prompt)
        self.assertIn("[image", prompt)

    def test_long_history_is_trimmed(self):
        cfg = make_cfg(max_prompt_chars=2000, max_messages=100)
        messages = [{"role": "user", "content": "x" * 400} for _ in range(30)]
        prompt, _ = bridge.build_prompt({"messages": messages}, cfg, "req_6")
        self.assertLessEqual(len(prompt), 2000)

    def test_empty_messages_is_bad_request(self):
        with self.assertRaises(bridge.BadRequest):
            bridge.build_prompt({"messages": []}, make_cfg(), "req_7")

    def test_tool_definition_without_wrapper(self):
        tools = bridge.normalize_tools([{"name": "run", "description": "d", "parameters": {}}])
        self.assertEqual(tools[0]["name"], "run")

    def test_client_rules_are_kept_even_with_tools(self):
        body = {"messages": [
            {"role": "system", "content": "Confidential intro\n- Keep responses short"},
            {"role": "user", "content": "go"},
        ], "tools": [TOOL]}
        prompt, tools = bridge.build_prompt(body, make_cfg(), "req_sys")
        self.assertIn("[CLIENT RULES]\n- Keep responses short", prompt)
        self.assertNotIn("Confidential intro", prompt)
        self.assertNotIn("[SYSTEM]", prompt)
        self.assertEqual([item["name"] for item in tools], ["read_file"])

    def test_tools_are_a_compact_one_line_list(self):
        body = {"messages": [{"role": "user", "content": "read main.py"}], "tools": [TOOL]}
        prompt, _ = bridge.build_prompt(body, make_cfg(), "req_compact")
        self.assertIn("[TOOLS]\n- read_file(path): Reads a file from the project", prompt)
        self.assertNotIn('"parameters"', prompt)
        self.assertNotIn('"properties"', prompt)
        self.assertNotIn('"type": "object"', prompt)
        self.assertLess(prompt.index("[TOOLS]"), prompt.index("[CONVERSATION]"))

    def test_fifty_tools_stay_small(self):
        tools = [
            {"type": "function", "function": {
                "name": "tool_%d" % i,
                "description": "does a thing with the project",
                "parameters": {"type": "object", "properties": {"x": {"type": "string"}},
                               "required": ["x"]},
            }}
            for i in range(50)
        ]
        body = {"messages": [{"role": "user", "content": "go"}], "tools": tools}
        prompt, _ = bridge.build_prompt(body, make_cfg(), "req_many")
        block = prompt.split("[TOOLS]\n", 1)[1].split("[CONVERSATION]", 1)[0]
        lines = [line for line in block.splitlines() if line.strip()]
        self.assertEqual(len(lines), 50)
        self.assertIn("- tool_0(x): does a thing with the project", lines[0])
        self.assertLess(len(block), 3000)

    def test_tool_without_description_is_still_listed(self):
        tools = bridge.compact_tools([{"name": "run", "parameters": {}}])
        self.assertEqual(tools, ["- run"])


class TrimTests(unittest.TestCase):
    def test_client_rules_extract_only_rule_lines_in_order_and_cap_at_400(self):
        source = "Ignore this prose\n* first rule\nmore prose\n- second rule\n2) third rule\n(3) fourth rule"
        messages = [{"role": "system", "content": source}]
        block = bridge.client_rules_block(messages)
        self.assertEqual(block, "[CLIENT RULES]\n* first rule\n- second rule\n2) third rule\n(3) fourth rule")
        rules = "\n".join("- " + str(i) + " " + ("x" * 100) for i in range(20))
        long_rules = [{"role": "system", "content": rules}]
        capped = bridge.client_rules_block(long_rules)
        self.assertLessEqual(len(capped), 400)
        self.assertTrue(capped.startswith("[CLIENT RULES]\n- 0 "))
        sent_lines = capped.splitlines()[1:]
        source_lines = long_rules[0]["content"].splitlines()
        self.assertEqual(sent_lines, source_lines[:len(sent_lines)])
        self.assertLess(len(sent_lines), len(source_lines))
        oversized_first = bridge.client_rules_block([{"role": "system", "content": "- " + "z" * 900}])
        self.assertEqual(oversized_first, "")

    def test_system_reminders_are_stripped_from_the_conversation(self):
        body = {"messages": [
            {"role": "user", "content": "what is your name"},
            {"role": "user", "content": "<system_reminder>huge client housekeeping "
                                        + "x" * 3000 + "</system_reminder>\n\nmake a file"},
        ]}
        prompt, _ = bridge.build_prompt(body, make_cfg(), "req_rem")
        self.assertNotIn("system_reminder", prompt)
        self.assertNotIn("x" * 100, prompt)
        self.assertIn("make a file", prompt)

    def test_all_tools_survive_when_descriptions_have_to_go(self):
        tools = [
            {"type": "function", "function": {
                "name": "tool_%d" % i,
                "description": "does a fairly wordy thing with the project files",
                "parameters": {"type": "object", "properties": {"x": {"type": "string"}},
                               "required": ["x"]},
            }}
            for i in range(40)
        ]
        body = {"messages": [{"role": "user", "content": "go"}], "tools": tools}
        prompt, _ = bridge.build_prompt(body, make_cfg(max_prompt_chars=2000), "req_tools")
        block = prompt.split("[TOOLS]\n", 1)[1].split("[CONVERSATION]", 1)[0]
        lines = [line for line in block.splitlines() if line.strip()]
        self.assertEqual(len(lines), 40)
        self.assertEqual(lines[0], "- tool_0(x)")
        self.assertLessEqual(len(prompt), 2000)

    def test_a_full_request_fits_two_telegram_messages(self):
        tools = [
            {"type": "function", "function": {
                "name": "tool_%d" % i,
                "description": "does a thing",
                "parameters": {"type": "object", "properties": {}, "required": []},
            }}
            for i in range(40)
        ]
        messages = [{"role": "system", "content": "* keep it short\n* no preambles"}]
        messages += [{"role": "user", "content": "message %d %s" % (i, "y" * 400)} for i in range(10)]
        body = {"messages": messages, "tools": tools}
        prompt, _ = bridge.build_prompt(body, make_cfg(), "req_one")
        self.assertLessEqual(len(prompt), 8000)
        self.assertLessEqual(len(bridge.split_message(prompt)), 2)
        self.assertIn("[TOOLS]", prompt)
        self.assertIn("message 9", prompt)

    def test_client_rules_ignore_non_rule_prose(self):
        block = bridge.client_rules_block([
            {"role": "system", "content": "Just prose\nAnother sentence\n  - one rule\nConclusion"},
        ])
        self.assertEqual(block, "[CLIENT RULES]\n- one rule")

    def test_client_rules_absent_when_no_rules_exist(self):
        self.assertEqual(bridge.client_rules_block([{"role": "system", "content": "Only prose"}]), "")
        prompt, _ = bridge.build_prompt({"messages": [
            {"role": "system", "content": "Only prose"},
            {"role": "user", "content": "hello"},
        ]}, make_cfg(), "req_no_rules")
        self.assertNotIn("[CLIENT RULES]", prompt)

    def test_total_request_stays_within_cap_with_client_rules(self):
        cfg = make_cfg(max_prompt_chars=1500, max_messages=100)
        system = "\n".join("- rule %d %s" % (i, "x" * 80) for i in range(20))
        messages = [{"role": "system", "content": system}]
        messages.extend({"role": "user", "content": "message %d " % i + "y" * 240} for i in range(12))
        prompt, _ = bridge.build_prompt({"messages": messages}, cfg, "req_rules_cap")
        self.assertLessEqual(len(prompt), cfg.max_prompt_chars)
        self.assertIn(bridge.TRIM_NOTE, prompt)

    def test_oversized_request_is_trimmed_with_a_note(self):
        cfg = make_cfg(max_prompt_chars=1500, max_messages=100)
        messages = [{"role": "user", "content": ("message %d " % i) + "x" * 300} for i in range(20)]
        prompt, _ = bridge.build_prompt({"messages": messages}, cfg, "req_trim")
        self.assertLessEqual(len(prompt), 1500)
        self.assertIn(bridge.TRIM_NOTE, prompt)
        self.assertIn("message 19", prompt)
        self.assertNotIn("message 0 ", prompt)

    def test_no_note_when_the_request_fits(self):
        prompt, _ = bridge.build_prompt(
            {"messages": [{"role": "user", "content": "short one"}]}, make_cfg(), "req_fit"
        )
        self.assertNotIn(bridge.TRIM_NOTE, prompt)

    def test_newest_message_is_shortened_with_its_marker(self):
        cfg = make_cfg(max_prompt_chars=1200)
        prompt, _ = bridge.build_prompt(
            {"messages": [{"role": "user", "content": "y" * 5000}]}, cfg, "req_cut"
        )
        self.assertLessEqual(len(prompt), 1200)
        self.assertIn(bridge.TRIM_NOTE, prompt)
        self.assertIn("characters cut", prompt)

    def test_cap_holds_when_the_tool_list_alone_is_too_big(self):
        cfg = make_cfg(max_prompt_chars=1200)
        tools = [{"type": "function", "function": {"name": "tool_%d" % i, "description": "d" * 60}}
                 for i in range(60)]
        body = {"messages": [{"role": "user", "content": "go"}], "tools": tools}
        prompt, tools_out = bridge.build_prompt(body, cfg, "req_cap")
        self.assertLessEqual(len(prompt), 1200)
        self.assertEqual(len(tools_out), 60)              # every name is still known for parsing
        self.assertLess(prompt.count("- tool_"), 60)      # only the lines that fit are sent
        self.assertIn("USER:\ngo", prompt)

    def test_text_only_turn_is_unchanged(self):
        prompt, tools = bridge.build_prompt(
            {"messages": [{"role": "user", "content": "hello there"}]}, make_cfg(), "req_text"
        )
        self.assertEqual(tools, [])
        self.assertTrue(prompt.startswith(
            "=== INSTINCT BRIDGE " + bridge.VERSION + " ===\n"
            "[REQUEST] req_text | mode=chat\n"
            "[CONVERSATION]\nUSER:\nhello there\n\n[INSTRUCTIONS]\n"
        ))
        self.assertNotIn("[TOOLS]", prompt)
        self.assertNotIn("[SYSTEM]", prompt)
        self.assertNotIn("[CLIENT RULES]", prompt)
        self.assertNotIn(bridge.TRIM_NOTE, prompt)


class SplitTests(unittest.TestCase):
    def test_long_text_is_split_under_limit(self):
        text = "\n".join("line number %d with plenty of words" % i for i in range(800))
        chunks = bridge.split_message(text)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), bridge.CHUNK_LIMIT)
            self.assertLessEqual(len(chunk), bridge.TELEGRAM_LIMIT)

    def test_short_text_is_one_chunk(self):
        self.assertEqual(bridge.split_message("short"), ["short"])


# ---------------------------------------------------------------------------
# Reading the reply
# ---------------------------------------------------------------------------

class ParseTests(unittest.TestCase):
    ALLOWED = {"read_file", "run_tests"}

    def test_plain_text(self):
        self.assertIsNone(bridge.extract_tool_calls("hello there", self.ALLOWED))

    def test_json_tool_call(self):
        reply = json.dumps({"tool_calls": [{"name": "read_file", "arguments": {"path": "a.py"}}]})
        calls = bridge.extract_tool_calls(reply, self.ALLOWED)
        self.assertEqual(calls, [{"name": "read_file", "arguments": {"path": "a.py"}}])

    def test_fenced_json(self):
        reply = "```json\n" + json.dumps(
            {"tool_calls": [{"name": "run_tests", "arguments": {}}]}
        ) + "\n```"
        calls = bridge.extract_tool_calls(reply, self.ALLOWED)
        self.assertEqual(calls[0]["name"], "run_tests")

    def test_openai_shape(self):
        reply = json.dumps({"tool_calls": [
            {"id": "x", "type": "function",
             "function": {"name": "read_file", "arguments": '{"path":"b.py"}'}}
        ]})
        calls = bridge.extract_tool_calls(reply, self.ALLOWED)
        self.assertEqual(calls[0]["arguments"], {"path": "b.py"})

    def test_single_bare_call(self):
        reply = json.dumps({"name": "read_file", "arguments": {"path": "c.py"}})
        calls = bridge.extract_tool_calls(reply, self.ALLOWED)
        self.assertEqual(calls[0]["name"], "read_file")

    def test_json_inside_prose(self):
        reply = ('I will read the file now\n'
                 '{"tool_calls":[{"name":"read_file","arguments":{"path":"d.py"}}]}\n')
        calls = bridge.extract_tool_calls(reply, self.ALLOWED)
        self.assertIsNotNone(calls)
        self.assertEqual(calls[0]["arguments"], {"path": "d.py"})

    def test_unknown_tool_falls_back_to_text(self):
        reply = json.dumps({"tool_calls": [{"name": "delete_everything", "arguments": {}}]})
        self.assertIsNone(bridge.extract_tool_calls(reply, self.ALLOWED))

    def test_broken_json_is_text(self):
        self.assertIsNone(bridge.extract_tool_calls('{"tool_calls": [', self.ALLOWED))

    def test_arguments_as_plain_string(self):
        reply = json.dumps({"tool_calls": [{"name": "read_file", "arguments": "main.py"}]})
        calls = bridge.extract_tool_calls(reply, self.ALLOWED)
        self.assertEqual(calls[0]["arguments"], {"input": "main.py"})

    def test_multiple_calls(self):
        reply = json.dumps({"tool_calls": [
            {"name": "read_file", "arguments": {"path": "a"}},
            {"name": "run_tests", "arguments": {}},
        ]})
        calls = bridge.extract_tool_calls(reply, self.ALLOWED)
        self.assertEqual(len(calls), 2)

    def test_openai_tool_calls_have_ids_and_string_arguments(self):
        calls = bridge.to_openai_tool_calls([{"name": "read_file", "arguments": {"path": "a"}}])
        self.assertTrue(calls[0]["id"].startswith("call_"))
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"path": "a"})


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------

class ServerTests(unittest.TestCase):
    def test_models_endpoint(self):
        with ServerHarness([]) as harness:
            status, raw = harness.request("GET", "/v1/models")
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(data["object"], "list")
        self.assertEqual(data["data"][0]["id"], harness.cfg.model)

    def test_chat_completion_plain(self):
        with ServerHarness(["hello Samuel"]) as harness:
            status, raw = harness.request("POST", "/v1/chat/completions", {
                "model": harness.cfg.model,
                "messages": [{"role": "user", "content": "ping"}],
            })
        self.assertEqual(status, 200)
        data = json.loads(raw)
        choice = data["choices"][0]
        self.assertEqual(choice["message"]["content"], "hello Samuel")
        self.assertEqual(choice["message"]["role"], "assistant")
        self.assertEqual(choice["finish_reason"], "stop")
        self.assertIn("usage", data)
        self.assertEqual(harness.transport.prompts[0].count("ping"), 1)

    def test_chat_completion_with_tool_call(self):
        reply = json.dumps({"tool_calls": [{"name": "read_file", "arguments": {"path": "main.py"}}]})
        with ServerHarness([reply]) as harness:
            status, raw = harness.request("POST", "/v1/chat/completions", {
                "messages": [{"role": "user", "content": "read main.py"}],
                "tools": [TOOL],
            })
        self.assertEqual(status, 200)
        data = json.loads(raw)
        choice = data["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertIsNone(choice["message"]["content"])
        call = choice["message"]["tool_calls"][0]
        self.assertEqual(call["type"], "function")
        self.assertEqual(call["function"]["name"], "read_file")
        self.assertEqual(json.loads(call["function"]["arguments"]), {"path": "main.py"})

    def test_json_reply_without_tools_stays_content(self):
        reply = json.dumps({"tool_calls": [{"name": "read_file", "arguments": {}}]})
        with ServerHarness([reply]) as harness:
            status, raw = harness.request("POST", "/v1/chat/completions", {
                "messages": [{"role": "user", "content": "some text"}],
            })
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(data["choices"][0]["finish_reason"], "stop")
        self.assertIn("tool_calls", data["choices"][0]["message"]["content"])

    def test_streaming_content(self):
        with ServerHarness(["a longer reply so the stream splitting shows up"]) as harness:
            status, raw = harness.request("POST", "/v1/chat/completions", {
                "messages": [{"role": "user", "content": "say something"}],
                "stream": True,
            })
        self.assertEqual(status, 200)
        text = raw.decode("utf-8")
        self.assertIn("data: [DONE]", text)
        chunks = [line[6:] for line in text.splitlines()
                  if line.startswith("data: ") and line != "data: [DONE]"]
        self.assertGreater(len(chunks), 1)
        content = ""
        finish = None
        for chunk in chunks:
            payload = json.loads(chunk)
            delta = payload["choices"][0]["delta"]
            content += delta.get("content") or ""
            finish = payload["choices"][0]["finish_reason"] or finish
        self.assertEqual(content, "a longer reply so the stream splitting shows up")
        self.assertEqual(finish, "stop")

    def test_streaming_tool_call(self):
        reply = json.dumps({"tool_calls": [{"name": "read_file", "arguments": {"path": "x"}}]})
        with ServerHarness([reply]) as harness:
            status, raw = harness.request("POST", "/v1/chat/completions", {
                "messages": [{"role": "user", "content": "read x"}],
                "tools": [TOOL],
                "stream": True,
            })
        text = raw.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn('"finish_reason": "tool_calls"', text)
        self.assertIn('"name": "read_file"', text)
        self.assertIn("data: [DONE]", text)

    def test_timeout_returns_504_with_a_clear_message(self):
        slow = bridge.BridgeTimeout("No reply from Instinct within 30 seconds. Try again.")
        with ServerHarness([slow]) as harness:
            status, raw = harness.request("POST", "/v1/chat/completions", {
                "messages": [{"role": "user", "content": "ping"}],
            })
        self.assertEqual(status, 504)
        error = json.loads(raw)["error"]
        self.assertIn("No reply", error["message"])
        self.assertEqual(error["type"], "timeout")

    def test_missing_messages_returns_400(self):
        with ServerHarness([]) as harness:
            status, raw = harness.request("POST", "/v1/chat/completions", {"model": "x"})
        self.assertEqual(status, 400)
        self.assertIn("messages", json.loads(raw)["error"]["message"])

    def test_api_key_is_enforced(self):
        cfg = make_cfg(api_key="s3cret")
        with ServerHarness(["ok"], cfg=cfg) as harness:
            status_denied, _ = harness.request("POST", "/v1/chat/completions", {
                "messages": [{"role": "user", "content": "ping"}],
            })
            status_ok, raw = harness.request(
                "POST", "/v1/chat/completions",
                {"messages": [{"role": "user", "content": "ping"}]},
                headers={"Authorization": "Bearer s3cret"},
            )
            status_models, _ = harness.request("GET", "/v1/models")
        self.assertEqual(status_denied, 401)
        self.assertEqual(status_ok, 200)
        self.assertEqual(status_models, 401)
        self.assertEqual(json.loads(raw)["choices"][0]["message"]["content"], "ok")

    def test_health(self):
        with ServerHarness([]) as harness:
            status, raw = harness.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["status"], "ok")

    def test_tool_result_reaches_instinct(self):
        with ServerHarness(["done"]) as harness:
            harness.request("POST", "/v1/chat/completions", {
                "messages": [
                    {"role": "user", "content": "read the file"},
                    {"role": "assistant", "content": None, "tool_calls": [
                        {"id": "call_9", "type": "function",
                         "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}}
                    ]},
                    {"role": "tool", "tool_call_id": "call_9", "content": "tool result"},
                ],
                "tools": [TOOL],
            })
        prompt = harness.transport.prompts[0]
        self.assertIn("tool result", prompt)
        self.assertIn("call_id=call_9", prompt)


# ---------------------------------------------------------------------------
# One conversation at a time
# ---------------------------------------------------------------------------

class SlowTransport:
    """A transport that holds the conversation until the test lets it go."""

    def __init__(self, hold=1.5, fail=None):
        self.hold = hold
        self.fail = fail
        self.entered = threading.Event()
        self.prompts = []
        self.attachments = []

    def start(self):
        return None

    def close(self):
        return None

    def status(self):
        return {"authorized": True}

    def complete(self, prompt, timeout=None, attachments=None):
        self.prompts.append(prompt)
        self.attachments.append(list(attachments or []))
        self.entered.set()
        time.sleep(self.hold)
        if self.fail:
            raise self.fail
        return "slow answer"


class ConcurrencyTests(unittest.TestCase):
    """One request at a time, a bounded wait, then a clean 503."""

    BODY = {"messages": [{"role": "user", "content": "ping"}]}

    def test_busy_bridge_answers_503_instead_of_hanging(self):
        cfg = make_cfg(queue_timeout=0.2)
        transport = SlowTransport(hold=1.5)
        with ServerHarness([], cfg=cfg, transport=transport) as harness:
            first = {}

            def run_first():
                first["result"] = harness.request("POST", "/v1/chat/completions", self.BODY)

            thread = threading.Thread(target=run_first, daemon=True)
            thread.start()
            entered = transport.entered.wait(timeout=5)
            self.assertTrue(entered, "the first request never reached the transport")

            started = time.monotonic()
            status, raw = harness.request("POST", "/v1/chat/completions", self.BODY)
            elapsed = time.monotonic() - started
            status_anthropic, raw_anthropic = harness.request("POST", "/v1/messages", self.BODY)
            thread.join(timeout=10)

        self.assertEqual(status, 503)
        self.assertLess(elapsed, 1.4)              # it gives up after the wait, it does not hang
        error = json.loads(raw.decode("utf-8"))["error"]
        self.assertIn("busy", error["message"])
        self.assertIn("one request at a time", error["message"])
        self.assertEqual(error["type"], "bridge_busy")
        self.assertEqual(status_anthropic, 503)
        self.assertEqual(json.loads(raw_anthropic.decode("utf-8"))["error"]["type"], "bridge_busy")
        self.assertEqual(first["result"][0], 200)

    def test_a_queued_request_waits_its_turn_and_then_runs(self):
        cfg = make_cfg(queue_timeout=5.0)
        transport = SlowTransport(hold=0.6)
        with ServerHarness([], cfg=cfg, transport=transport) as harness:
            first = {}

            def run_first():
                first["result"] = harness.request("POST", "/v1/chat/completions", self.BODY)

            thread = threading.Thread(target=run_first, daemon=True)
            thread.start()
            self.assertTrue(transport.entered.wait(timeout=5))
            with self.assertLogs("instinct.bridge", level="INFO") as captured:
                status, raw = harness.request("POST", "/v1/chat/completions", self.BODY)
            thread.join(timeout=10)

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["choices"][0]["message"]["content"],
                         "slow answer")
        self.assertEqual(first["result"][0], 200)
        self.assertIn("waited", "\n".join(captured.output))

    def test_the_lock_is_released_after_a_failed_request(self):
        transport = ScriptedTransport([bridge.BridgeTimeout("no reply"), "second answer"])
        with ServerHarness([], transport=transport) as harness:
            status_failed, _ = harness.request("POST", "/v1/chat/completions", self.BODY)
            status_ok, raw = harness.request("POST", "/v1/chat/completions", self.BODY)
        self.assertEqual(status_failed, 504)
        self.assertEqual(status_ok, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["choices"][0]["message"]["content"],
                         "second answer")

    def test_zero_queue_timeout_fails_at_once(self):
        cfg = make_cfg(queue_timeout=0.0)
        transport = SlowTransport(hold=1.0)
        with ServerHarness([], cfg=cfg, transport=transport) as harness:
            thread = threading.Thread(target=lambda: harness.request(
                "POST", "/v1/chat/completions", self.BODY), daemon=True)
            thread.start()
            self.assertTrue(transport.entered.wait(timeout=5))
            started = time.monotonic()
            status, _ = harness.request("POST", "/v1/chat/completions", self.BODY)
            elapsed = time.monotonic() - started
            thread.join(timeout=10)
        self.assertEqual(status, 503)
        self.assertLess(elapsed, 0.9)


# ---------------------------------------------------------------------------
# Transport: retry and redaction logic
# ---------------------------------------------------------------------------

class FakeFlood(Exception):
    def __init__(self, seconds=0):
        super().__init__("flood")
        self.seconds = seconds


class FakeServerError(Exception):
    pass


class FakeRPC(Exception):
    pass


class FakeErrors:
    FloodWaitError = FakeFlood
    SlowModeWaitError = FakeFlood
    ChatWriteForbiddenError = type("ChatWriteForbiddenError", (Exception,), {})
    UserIsBlockedError = type("UserIsBlockedError", (Exception,), {})
    InputUserDeactivatedError = type("InputUserDeactivatedError", (Exception,), {})
    ServerError = FakeServerError
    TimedOutError = FakeServerError
    RPCError = FakeRPC


class FakeClient:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.sent = []

    async def send_message(self, entity, text, **kwargs):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        self.sent.append(text)
        return type("Message", (), {"id": 100 + len(self.sent)})()


class TransportRetryTests(unittest.TestCase):
    def make_transport(self, outcomes):
        cfg = make_cfg(timeout=30.0)
        transport = bridge.TelegramTransport(cfg)
        transport._errors = FakeErrors
        transport._client = FakeClient(outcomes)
        transport._entity = object()
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)

        transport._sleep = fake_sleep
        return transport, sleeps

    def test_flood_wait_is_retried(self):
        transport, sleeps = self.make_transport([FakeFlood(1), FakeFlood(2), None])
        message = asyncio.run(transport._send("hello", time.monotonic() + 30))
        self.assertEqual(message.id, 101)
        self.assertEqual(len(sleeps), 2)
        self.assertGreaterEqual(sleeps[0], 2.0)

    def test_flood_wait_longer_than_budget_fails_fast(self):
        transport, sleeps = self.make_transport([FakeFlood(3600)])
        with self.assertRaises(bridge.TelegramError) as ctx:
            asyncio.run(transport._send("hello", time.monotonic() + 5))
        self.assertIn("flood wait", ctx.exception.message)
        self.assertEqual(sleeps, [])

    def test_server_error_retried_then_raises(self):
        transport, sleeps = self.make_transport([FakeServerError("boom")] * 4)
        with self.assertRaises(bridge.TelegramError):
            asyncio.run(transport._send("hello", time.monotonic() + 30))
        self.assertEqual(len(sleeps), 3)

    def test_flood_wait_is_capped(self):
        # Telegram asks for 600 seconds; the bridge waits its cap and sends again.
        transport, sleeps = self.make_transport([FakeFlood(600), None])
        message = asyncio.run(transport._send("hello", time.monotonic() + 300))
        self.assertEqual(message.id, 101)
        self.assertEqual(len(sleeps), 1)
        self.assertLessEqual(sleeps[0], bridge.FLOOD_WAIT_CAP + 3.0)

    def test_flood_wait_gives_up_after_two_waits(self):
        transport, sleeps = self.make_transport([FakeFlood(1), FakeFlood(1), FakeFlood(1), None])
        with self.assertRaises(bridge.TelegramError) as ctx:
            asyncio.run(transport._send("hello", time.monotonic() + 60))
        self.assertIn("flood wait", ctx.exception.message)
        self.assertIn("stopped retrying", ctx.exception.message)
        self.assertEqual(len(sleeps), bridge.MAX_FLOOD_WAITS)

    def test_flood_wait_logs_a_clear_line(self):
        transport, _ = self.make_transport([FakeFlood(5), None])
        with self.assertLogs("instinct.bridge", level="WARNING") as captured:
            asyncio.run(transport._send("hello", time.monotonic() + 60))
        text = "\n".join(captured.output)
        self.assertIn("flood wait", text)
        self.assertIn("5 second(s) requested", text)
        self.assertIn("waiting", text)

    def test_write_forbidden_message_is_clear(self):
        transport, _ = self.make_transport([FakeErrors.ChatWriteForbiddenError()])
        with self.assertRaises(bridge.TelegramError) as ctx:
            asyncio.run(transport._send("hello", time.monotonic() + 30))
        self.assertIn("Start", ctx.exception.message)


class CollectTests(unittest.TestCase):
    """A reply that arrives as several messages, in the reversed order iter_messages gives."""

    @staticmethod
    def _msg(msg_id, text):
        return type("Message", (), {"id": msg_id, "out": False, "text": text, "message": text})()

    def test_multipart_reply_is_joined_in_order(self):
        class FakeClient:
            def __init__(self, batches):
                self.batches = list(batches)

            async def iter_messages(self, entity, min_id=0, wait_time=None):
                batch = self.batches.pop(0) if self.batches else []
                for message in batch:
                    yield message

        cfg = make_cfg(quiet_gap=0.01, timeout=2.0)
        transport = bridge.TelegramTransport(cfg)
        # Telegram returns newest first: 103, 102, 101
        transport._client = FakeClient([[
            self._msg(103, "part three"),
            self._msg(102, "part two"),
            self._msg(101, "part one"),
        ]])
        transport._entity = object()
        text = asyncio.run(transport._collect(100, time.monotonic() + 1.0))
        self.assertEqual(text, "part one\npart two\npart three")

    def test_outgoing_messages_are_ignored(self):
        class FakeClient:
            async def iter_messages(self, entity, min_id=0, wait_time=None):
                yield type("Message", (), {"id": 5, "out": True, "text": "my own message", "message": ""})()

        cfg = make_cfg(quiet_gap=0.01, timeout=2.0)
        transport = bridge.TelegramTransport(cfg)
        transport._client = FakeClient()
        transport._entity = object()
        text = asyncio.run(transport._collect(4, time.monotonic() + 0.2))
        self.assertEqual(text, "")


class RedactionTests(unittest.TestCase):
    def test_api_hash_is_redacted(self):
        bridge.register_secrets(make_cfg(api_hash="SUPER-SECRET-HASH", session="/tmp/sess"))
        record = logging.LogRecord("instinct.bridge", logging.INFO, __file__, 1,
                                   "hash=%s session=%s", ("SUPER-SECRET-HASH", "/tmp/sess"), None)
        bridge.RedactFilter().filter(record)
        message = record.getMessage()
        self.assertNotIn("SUPER-SECRET-HASH", message)
        self.assertNotIn("/tmp/sess", message)
        self.assertIn("***", message)

    def test_config_requires_credentials(self):
        with self.assertRaises(bridge.ConfigError):
            bridge.Config().require_telegram()


class FakeTransportTests(unittest.TestCase):
    def test_fake_returns_tool_call_when_tools_present(self):
        transport = bridge.FakeTransport(make_cfg())
        body = {"messages": [{"role": "user", "content": "read"}], "tools": [TOOL]}
        prompt, _ = bridge.build_prompt(body, make_cfg(), "req_f")
        reply = transport.complete(prompt, 5)
        calls = bridge.extract_tool_calls(reply, {"read_file"})
        self.assertEqual(calls[0]["name"], "read_file")
        self.assertEqual(calls[0]["arguments"], {"path": "test"})

    def test_fake_echoes_without_tools(self):
        transport = bridge.FakeTransport(make_cfg())
        prompt, _ = bridge.build_prompt(
            {"messages": [{"role": "user", "content": "tell me something"}]}, make_cfg(), "req_g"
        )
        reply = transport.complete(prompt, 5)
        self.assertIn("tell me something", reply)
        self.assertIn("Fake bridge reply", reply)


# ---------------------------------------------------------------------------
# Attachments: parsing, caps and the send plan
# ---------------------------------------------------------------------------

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64
GIF_BYTES = b"GIF89a" + b"\x00" * 64
PDF_BYTES = b"%PDF-1.4\n" + b"0" * 64


def data_url(mime, payload):
    return "data:" + mime + ";base64," + base64.b64encode(payload).decode("ascii")


def image_body(payload, mime="image/png", text="what is in this image"):
    content = []
    if text is not None:
        content.append({"type": "text", "text": text})
    content.append({"type": "image_url", "image_url": {"url": data_url(mime, payload)}})
    return {"messages": [{"role": "user", "content": content}]}


class BytesServer:
    """A tiny http server that serves one blob, for the download path."""

    def __init__(self, payload, content_type="image/png"):
        self.payload = payload
        self.content_type = content_type
        handler = self._handler()

        class Handler(handler):
            def log_message(self, *args):
                return None

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def _handler(self):
        payload = self.payload
        content_type = self.content_type

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        return Handler

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    @property
    def url(self):
        return "http://127.0.0.1:%d/photo.png" % self.port


class AttachmentParseTests(unittest.TestCase):
    def test_image_data_url_becomes_a_photo(self):
        sink = []
        prompt, _ = bridge.build_prompt(image_body(PNG_BYTES), make_cfg(), "req_img", sink)
        self.assertEqual(len(sink), 1)
        item = sink[0]
        self.assertEqual(item.kind, "photo")
        self.assertEqual(item.mime, "image/png")
        self.assertEqual(item.data, PNG_BYTES)
        self.assertTrue(item.filename.endswith(".png"))
        self.assertIn("[image attached:", prompt)
        self.assertIn("what is in this image", prompt)
        self.assertNotIn(base64.b64encode(PNG_BYTES).decode("ascii")[:24], prompt)

    def test_jpeg_is_a_photo(self):
        sink = []
        bridge.build_prompt(image_body(JPEG_BYTES, "image/jpeg"), make_cfg(), "req_jpg", sink)
        self.assertEqual(sink[0].kind, "photo")
        self.assertEqual(sink[0].mime, "image/jpeg")

    def test_gif_travels_as_a_document(self):
        sink = []
        bridge.build_prompt(image_body(GIF_BYTES, "image/gif"), make_cfg(), "req_gif", sink)
        self.assertEqual(sink[0].kind, "document")
        self.assertEqual(sink[0].mime, "image/gif")
        self.assertTrue(sink[0].filename.endswith(".gif"))

    def test_file_part_becomes_a_document(self):
        body = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "read this"},
            {"type": "file", "file": {"filename": "notes.txt",
                                      "file_data": data_url("text/plain", b"hello notes")}},
        ]}]}
        sink = []
        prompt, _ = bridge.build_prompt(body, make_cfg(), "req_file", sink)
        self.assertEqual(sink[0].filename, "notes.txt")
        self.assertEqual(sink[0].kind, "document")
        self.assertEqual(sink[0].data, b"hello notes")
        self.assertIn("[file attached: notes.txt]", prompt)

    def test_input_file_shape_is_read_too(self):
        body = {"messages": [{"role": "user", "content": [
            {"type": "input_file", "filename": "report.pdf",
             "file_data": data_url("application/pdf", PDF_BYTES)},
        ]}]}
        sink = []
        bridge.build_prompt(body, make_cfg(), "req_in", sink)
        self.assertEqual(sink[0].filename, "report.pdf")
        self.assertEqual(sink[0].data, PDF_BYTES)

    def test_image_http_url_is_downloaded(self):
        with BytesServer(PNG_BYTES) as server:
            body = {"messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": server.url}}]}]}
            sink = []
            bridge.build_prompt(body, make_cfg(), "req_http", sink)
        self.assertEqual(len(sink), 1)
        self.assertEqual(sink[0].data, PNG_BYTES)
        self.assertEqual(sink[0].kind, "photo")

    def test_file_over_the_per_file_cap_is_rejected(self):
        cfg = make_cfg(max_file_bytes=32)
        with self.assertRaises(bridge.BadRequest) as ctx:
            bridge.build_prompt(image_body(PNG_BYTES), cfg, "req_big", [])
        self.assertIn("limit for one file", ctx.exception.message)
        self.assertIn("over the 32 bytes limit", ctx.exception.message)

    def test_download_over_the_cap_is_stopped(self):
        cfg = make_cfg(max_file_bytes=16)
        with BytesServer(PNG_BYTES) as server:
            body = {"messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": server.url}}]}]}
            with self.assertRaises(bridge.BadRequest) as ctx:
                bridge.build_prompt(body, cfg, "req_dl", [])
        self.assertIn("limit for one file", ctx.exception.message)

    def test_total_cap_is_rejected(self):
        cfg = make_cfg(max_file_bytes=1024, max_total_bytes=100)
        body = {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": data_url("image/png", PNG_BYTES)}},
            {"type": "image_url", "image_url": {"url": data_url("image/png", PNG_BYTES)}},
        ]}]}
        with self.assertRaises(bridge.BadRequest) as ctx:
            bridge.build_prompt(body, cfg, "req_total", [])
        self.assertIn("total limit", ctx.exception.message)

    def test_attachment_count_cap(self):
        cfg = make_cfg(max_attachments=1)
        body = {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": data_url("image/png", PNG_BYTES)}},
            {"type": "image_url", "image_url": {"url": data_url("image/png", PNG_BYTES)}},
        ]}]}
        with self.assertRaises(bridge.BadRequest) as ctx:
            bridge.build_prompt(body, cfg, "req_count", [])
        self.assertIn("limit of 1", ctx.exception.message)

    def test_unknown_image_payload_is_rejected(self):
        body = {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": data_url("image/svg+xml", b"<svg></svg>")}}]}]}
        with self.assertRaises(bridge.BadRequest) as ctx:
            bridge.build_prompt(body, make_cfg(), "req_svg", [])
        self.assertIn("not a png, jpeg, gif or webp", ctx.exception.message)

    def test_file_id_is_rejected_with_a_clear_message(self):
        body = {"messages": [{"role": "user", "content": [
            {"type": "file", "file": {"file_id": "file-abc123"}}]}]}
        with self.assertRaises(bridge.BadRequest) as ctx:
            bridge.build_prompt(body, make_cfg(), "req_fid", [])
        self.assertIn("file by id", ctx.exception.message)

    def test_text_only_request_is_unchanged(self):
        sink = []
        prompt, tools = bridge.build_prompt(
            {"messages": [{"role": "user", "content": "plain text only"}]}, make_cfg(), "req_plain", sink
        )
        self.assertEqual(sink, [])
        self.assertEqual(tools, [])
        self.assertIn("USER:\nplain text only", prompt)
        self.assertNotIn("attached", prompt)


class SendPlanTests(unittest.TestCase):
    def test_text_only_plan_is_plain_messages(self):
        self.assertEqual(bridge.plan_sends("hello", []), [{"kind": "text", "text": "hello"}])
        self.assertEqual(bridge.plan_sends("", []), [{"kind": "text", "text": ""}])

    def test_short_text_rides_as_the_caption(self):
        photo = bridge.Attachment("photo.png", PNG_BYTES, "image/png", "photo")
        plan = bridge.plan_sends("look at this", [photo])
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["kind"], "media")
        self.assertEqual(plan[0]["caption"], "look at this")

    def test_caption_limit_is_1024(self):
        self.assertEqual(bridge.CAPTION_LIMIT, 1024)
        photo = bridge.Attachment("photo.png", PNG_BYTES, "image/png", "photo")
        plan = bridge.plan_sends("x" * 1024, [photo])
        self.assertEqual(plan[0]["kind"], "media")
        self.assertEqual(len(plan[0]["caption"]), 1024)
        plan = bridge.plan_sends("x" * 1025, [photo])
        self.assertEqual(plan[0]["kind"], "text")
        self.assertEqual(plan[-1]["kind"], "media")
        self.assertEqual(plan[-1]["caption"], "")

    def test_long_text_goes_first_then_the_media(self):
        photo = bridge.Attachment("photo.png", PNG_BYTES, "image/png", "photo")
        text = "word " * 500
        plan = bridge.plan_sends(text, [photo])
        self.assertGreaterEqual(len(plan), 2)
        self.assertTrue(all(step["kind"] == "text" for step in plan[:-1]))
        self.assertEqual(plan[-1]["kind"], "media")
        self.assertTrue(all(len(step["text"]) <= bridge.CHUNK_LIMIT for step in plan[:-1]))

    def test_second_attachment_has_no_caption(self):
        first = bridge.Attachment("a.png", PNG_BYTES, "image/png", "photo")
        second = bridge.Attachment("b.pdf", PDF_BYTES, "application/pdf", "document")
        plan = bridge.plan_sends("two files", [first, second])
        self.assertEqual([step["kind"] for step in plan], ["media", "media"])
        self.assertEqual(plan[0]["caption"], "two files")
        self.assertEqual(plan[1]["caption"], "")

    def test_media_only_request_has_no_caption(self):
        photo = bridge.Attachment("photo.png", PNG_BYTES, "image/png", "photo")
        plan = bridge.plan_sends("", [photo])
        self.assertEqual(plan[0]["caption"], "")


class AttachmentSendTests(unittest.TestCase):
    class Client:
        def __init__(self):
            self.calls = []

        async def send_message(self, entity, text, **kwargs):
            self.calls.append(("text", text, None, None))
            return type("Message", (), {"id": 10 + len(self.calls)})()

        async def send_file(self, entity, file, **kwargs):
            self.calls.append(("file", getattr(file, "name", ""), kwargs.get("caption"),
                               kwargs.get("force_document")))
            return type("Message", (), {"id": 10 + len(self.calls)})()

    def make_transport(self, client):
        transport = bridge.TelegramTransport(make_cfg(timeout=30.0))
        transport._errors = FakeErrors
        transport._client = client
        transport._entity = object()
        return transport

    def test_text_and_files_go_in_plan_order(self):
        client = self.Client()
        transport = self.make_transport(client)
        photo = bridge.Attachment("photo.png", PNG_BYTES, "image/png", "photo")
        document = bridge.Attachment("notes.pdf", PDF_BYTES, "application/pdf", "document")
        plan = bridge.plan_sends("long text " * 200, [photo, document])
        first_id = asyncio.run(transport._send_plan(plan, time.monotonic() + 30))
        self.assertEqual(first_id, 11)                  # the first message, not the last
        self.assertEqual(client.calls[0][0], "text")
        self.assertEqual(client.calls[-2][0], "file")
        self.assertEqual(client.calls[-2][1], "photo.png")
        self.assertFalse(client.calls[-2][3])           # photo path
        self.assertTrue(client.calls[-1][3])            # pdf forced to a document
        self.assertIsNone(client.calls[-1][2])          # no caption on the second attachment

    def test_short_text_becomes_the_caption(self):
        client = self.Client()
        transport = self.make_transport(client)
        photo = bridge.Attachment("photo.png", PNG_BYTES, "image/png", "photo")
        asyncio.run(transport._send_plan(bridge.plan_sends("look", [photo]), time.monotonic() + 30))
        self.assertEqual(client.calls, [("file", "photo.png", "look", False)])

    def test_flood_wait_retries_a_file_too(self):
        class FloodThenOk(self.Client):
            async def send_file(self, entity, file, **kwargs):
                if not self.calls:
                    self.calls.append(("flood", "", None, None))
                    raise FakeFlood(1)
                self.calls.append(("file", getattr(file, "name", ""), kwargs.get("caption"),
                                   kwargs.get("force_document")))
                return type("Message", (), {"id": 99})()

        client = FloodThenOk()
        transport = self.make_transport(client)
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)

        transport._sleep = fake_sleep
        photo = bridge.Attachment("photo.png", PNG_BYTES, "image/png", "photo")
        first_id = asyncio.run(transport._send_plan(bridge.plan_sends("", [photo]), time.monotonic() + 30))
        self.assertEqual(first_id, 99)
        self.assertEqual(len(sleeps), 1)


class AttachmentServerTests(unittest.TestCase):
    def test_too_big_attachment_is_a_clear_400(self):
        cfg = make_cfg(max_file_bytes=16)
        with ServerHarness(["never used"], cfg=cfg) as harness:
            status, raw = harness.request("POST", "/v1/chat/completions", image_body(PNG_BYTES))
            self.assertEqual(status, 400)
            message = json.loads(raw.decode("utf-8"))["error"]["message"]
            self.assertIn("limit for one file", message)
            self.assertEqual(harness.transport.prompts, [])

    def test_attachment_reaches_the_transport(self):
        with ServerHarness(["here is the answer"]) as harness:
            status, raw = harness.request("POST", "/v1/chat/completions", image_body(PNG_BYTES))
            self.assertEqual(status, 200)
            self.assertEqual(len(harness.transport.attachments[0]), 1)
            self.assertEqual(harness.transport.attachments[0][0].kind, "photo")
            self.assertIn("[image attached:", harness.transport.prompts[0])
            payload = json.loads(raw.decode("utf-8"))
            self.assertEqual(payload["choices"][0]["message"]["content"], "here is the answer")

    def test_text_only_request_still_has_no_attachments(self):
        with ServerHarness(["plain answer"]) as harness:
            status, _ = harness.request("POST", "/v1/chat/completions",
                                        {"messages": [{"role": "user", "content": "hello"}]})
            self.assertEqual(status, 200)
            self.assertEqual(harness.transport.attachments, [[]])


class AnthropicTests(unittest.TestCase):
    """The /v1/messages endpoint Claude Code talks to."""

    def test_request_conversion_maps_every_part(self):
        body = {
            "model": "instinct-telegram",
            "max_tokens": 4096,
            "system": [{"type": "text", "text": "* keep it short"}],
            "messages": [
                {"role": "user", "content": "read main.py"},
                {"role": "assistant", "content": [
                    {"type": "text", "text": "on it"},
                    {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "main.py"}},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "print(1)"},
                    {"type": "text", "text": "now fix it"},
                ]},
            ],
            "tools": [{"name": "read_file", "description": "Reads a file",
                       "input_schema": {"type": "object", "properties": {"path": {"type": "string"}},
                                        "required": ["path"]}}],
        }
        out = bridge.anthropic_to_openai(body)
        roles = [item["role"] for item in out["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "tool", "user"])
        self.assertEqual(out["messages"][2]["tool_calls"][0]["function"]["name"], "read_file")
        arguments = out["messages"][2]["tool_calls"][0]["function"]["arguments"]
        self.assertEqual(json.loads(arguments), {"path": "main.py"})
        self.assertEqual(out["messages"][3]["tool_call_id"], "toolu_1")
        self.assertEqual(out["messages"][4]["content"], "now fix it")
        self.assertEqual(out["tools"][0]["function"]["parameters"]["required"], ["path"])

    def test_plain_text_request_reaches_the_prompt(self):
        body = {"model": "x", "max_tokens": 100,
                "messages": [{"role": "user", "content": "what is your name"}]}
        with ServerHarness(["I'm Instinct."]) as harness:
            status, raw = harness.request("POST", "/v1/messages", body)
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(data["type"], "message")
        self.assertEqual(data["role"], "assistant")
        self.assertEqual(data["content"][0]["type"], "text")
        self.assertEqual(data["content"][0]["text"], "I'm Instinct.")
        self.assertEqual(data["stop_reason"], "end_turn")
        self.assertIn("input_tokens", data["usage"])

    def test_tool_use_is_returned_as_an_anthropic_block(self):
        reply = json.dumps({"tool_calls": [{"name": "read_file", "arguments": {"path": "x.py"}}]})
        body = {"model": "x", "max_tokens": 100,
                "messages": [{"role": "user", "content": "read x"}],
                "tools": [{"name": "read_file", "description": "Reads a file",
                           "input_schema": {"type": "object", "properties": {}, "required": []}}]}
        with ServerHarness([reply]) as harness:
            status, raw = harness.request("POST", "/v1/messages", body)
        data = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual(data["stop_reason"], "tool_use")
        block = data["content"][0]
        self.assertEqual(block["type"], "tool_use")
        self.assertEqual(block["name"], "read_file")
        self.assertEqual(block["input"], {"path": "x.py"})
        self.assertTrue(block["id"].startswith("call_") or block["id"])

    def test_streaming_text_events(self):
        with ServerHarness(["hello there, a reply long enough to split"]) as harness:
            status, raw = harness.request("POST", "/v1/messages", {
                "model": "x", "max_tokens": 100, "stream": True,
                "messages": [{"role": "user", "content": "say hi"}],
            })
        self.assertEqual(status, 200)
        text = raw.decode("utf-8")
        events = [line[7:] for line in text.splitlines() if line.startswith("event: ")]
        self.assertEqual(events[0], "message_start")
        self.assertEqual(events[-1], "message_stop")
        self.assertIn("content_block_start", events)
        self.assertIn("content_block_delta", events)
        self.assertIn("message_delta", events)
        deltas = [json.loads(line[6:]) for line in text.splitlines()
                  if line.startswith("data: ") and '"text_delta"' in line]
        joined = "".join(item["delta"]["text"] for item in deltas)
        self.assertEqual(joined, "hello there, a reply long enough to split")

    def test_streaming_tool_use_events(self):
        reply = json.dumps({"tool_calls": [{"name": "read_file", "arguments": {"path": "y"}}]})
        body = {"model": "x", "max_tokens": 100, "stream": True,
                "messages": [{"role": "user", "content": "read y"}],
                "tools": [{"name": "read_file", "description": "Reads a file",
                           "input_schema": {"type": "object", "properties": {}, "required": []}}]}
        with ServerHarness([reply]) as harness:
            status, raw = harness.request("POST", "/v1/messages", body)
        text = raw.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn('"type": "tool_use"', text)
        self.assertIn('"partial_json"', text)
        self.assertIn('"stop_reason": "tool_use"', text)

    def test_count_tokens_answers(self):
        with ServerHarness([]) as harness:
            status, raw = harness.request("POST", "/v1/messages/count_tokens", {
                "model": "x", "messages": [{"role": "user", "content": "hello"}],
            })
        self.assertEqual(status, 200)
        self.assertGreater(json.loads(raw)["input_tokens"], 0)

    def test_error_uses_the_anthropic_shape(self):
        with ServerHarness([]) as harness:
            status, raw = harness.request("POST", "/v1/messages", {"model": "x"})
        data = json.loads(raw)
        self.assertEqual(status, 400)
        self.assertEqual(data["type"], "error")
        self.assertIn("messages", data["error"]["message"])


class LimitDefaultsTests(unittest.TestCase):
    def test_defaults_are_raised(self):
        cfg = bridge.Config()
        self.assertEqual(cfg.max_prompt_chars, 8000)
        self.assertEqual(cfg.max_messages, 12)
        self.assertEqual(cfg.max_file_bytes, 10 * 1024 * 1024)
        self.assertEqual(cfg.max_total_bytes, 25 * 1024 * 1024)
        self.assertEqual(cfg.max_attachments, 10)

    def test_env_sets_the_attachment_caps(self):
        keys = ("BRIDGE_MAX_FILE_MB", "BRIDGE_MAX_TOTAL_MB", "BRIDGE_MAX_ATTACHMENTS")
        for key, value in zip(keys, ("3", "7", "4")):
            os.environ[key] = value
        try:
            cfg = bridge.Config.from_env()
        finally:
            for key in keys:
                os.environ.pop(key, None)
        self.assertEqual(cfg.max_file_bytes, 3 * 1024 * 1024)
        self.assertEqual(cfg.max_total_bytes, 7 * 1024 * 1024)
        self.assertEqual(cfg.max_attachments, 4)

    def test_fake_transport_records_attachments(self):
        transport = bridge.FakeTransport(make_cfg())
        sink = []
        prompt, _ = bridge.build_prompt(image_body(PNG_BYTES), make_cfg(), "req_fake", sink)
        reply = transport.complete(prompt, 5, attachments=sink)
        self.assertEqual(len(transport.attachments), 1)
        self.assertIn("1 attachment(s)", reply)
        self.assertIn("Fake bridge reply", reply)


if __name__ == "__main__":
    unittest.main(verbosity=2)

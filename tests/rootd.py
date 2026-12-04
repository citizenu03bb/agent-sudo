#!/usr/bin/env python3
"""Hermetic tests for rootd/agent-sudo-rootd.

The daemon runs as the current user (--allow-non-root) against a fake Telegram
Bot API served on 127.0.0.1. Nothing runs as root and nothing leaves the host.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DAEMON = ROOT / "rootd" / "agent-sudo-rootd"
SCRIPTS = ROOT / "plugin" / "skills" / "agent-sudo" / "scripts"
CLIENT = SCRIPTS / "agent-sudo-rootd-client"
USER_ID = 4242
TOKEN = "123456:" + "A" * 35
SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"   # RFC 6238 test key "12345678901234567890"

loader = importlib.machinery.SourceFileLoader("rootd", str(DAEMON))
spec = importlib.util.spec_from_loader("rootd", loader)
rootd = importlib.util.module_from_spec(spec)
loader.exec_module(rootd)


class FakeTelegram:
    """Just enough of the Bot API: records calls, serves queued updates."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.updates: list[dict] = []
        self.cond = threading.Condition()
        self.next_id = 100
        self.next_update = 1
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                prefix = f"/bot{TOKEN}/"
                if not self.path.startswith(prefix):
                    return self._send(404, {"ok": False, "description": "Not Found"})
                method = self.path[len(prefix):]
                if self.headers.get("Content-Type", "").startswith("application/json"):
                    params = json.loads(body)
                else:
                    params = {"raw": body.decode("latin-1")}     # every byte survives
                self._send(200, {"ok": True, "result": fake.handle(method, params)})

            def _send(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass   # the caller exited mid long-poll

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def handle(self, method, params):
        if method == "getUpdates":
            deadline = time.monotonic() + min(params.get("timeout", 0), 1)
            with self.cond:
                while True:
                    ready = [u for u in self.updates if u["update_id"] >= params.get("offset", 0)]
                    if ready or time.monotonic() >= deadline:
                        return ready
                    self.cond.wait(0.05)
        with self.cond:
            self.calls.append((method, params))
            self.cond.notify_all()
            if method == "getMe":
                return {"id": 1, "is_bot": True, "username": "test_rootd_bot"}
            if method in ("sendMessage", "sendDocument"):
                self.next_id += 1
                params["_message_id"] = self.next_id
                return {"message_id": self.next_id}
        return True

    def push(self, update):
        with self.cond:
            update["update_id"] = self.next_update
            self.next_update += 1
            self.updates.append(update)
            self.cond.notify_all()

    def wait_call(self, method, pred=lambda p: True, timeout=8.0, skip=0):
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                found = [p for m, p in self.calls if m == method and pred(p)]
                if len(found) > skip:
                    return found[skip]
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"no {method} call matching; calls: {self.calls}")
                self.cond.wait(left)

    def request_message(self, skip=0):
        return self.wait_call("sendMessage", lambda p: "reply_markup" in p
                              and "inline_keyboard" in p["reply_markup"], skip=skip)

    def press(self, msg, action, user=USER_ID, nonce=None, message_id=None, chat=USER_ID):
        data = next(b["callback_data"] for b in msg["reply_markup"]["inline_keyboard"][0]
                    if b["callback_data"].endswith(":" + action))
        if nonce is not None:
            rid, _, rest = data.partition(":")
            data = f"{rid}:{nonce}:{action}"
        where = {"message_id": message_id or msg["_message_id"], "chat": {"id": chat, "type": "private"}}
        self.push({"callback_query": {"id": "cq", "from": {"id": user}, "data": data,
                                      "message": where}})

    def say(self, text, user=USER_ID, reply_to=None):
        msg = {"message_id": 9000 + self.next_update, "from": {"id": user},
               "chat": {"id": user, "type": "private"}, "text": text}
        if reply_to:
            msg["reply_to_message"] = {"message_id": reply_to}
        self.push({"message": msg})

    def all_text(self):
        with self.cond:
            return json.dumps(self.calls)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class RootdTest(unittest.TestCase):
    totp = "off"
    extra = ""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rootd-test-"))
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.sock = str(self.tmp / "rootd.sock")
        self.log = self.tmp / "rootd.log"
        self.tg = FakeTelegram()
        self.start_daemon()

    def config(self, **over):
        cfg = {"bot_token": TOKEN, "telegram_user_id": USER_ID, "allowed_uids": os.getuid(),
               "api_base": self.tg.url, "socket": self.sock, "log": self.log,
               "state_dir": self.tmp / "state", "background_dir": self.tmp / "bg",
               "totp": self.totp, "poll_timeout": 1,
               "timeout": 30}
        if self.totp == "on":
            cfg["totp_secret"] = SECRET
        cfg.update(over)
        path = self.tmp / "config"
        path.write_text("".join(f"{k} = {v}\n" for k, v in cfg.items()))
        path.chmod(0o600)
        return path

    def start_daemon(self, **over):
        cfg = self.config(**over)
        with open(self.tmp / "daemon.err", "ab") as err:
            self.daemon = subprocess.Popen(
                [sys.executable, str(DAEMON), "serve", "--config", str(cfg), "--allow-non-root"],
                stderr=err)
        for _ in range(100):
            if os.path.exists(self.sock):
                return
            if self.daemon.poll() is not None:
                self.fail("daemon exited: " + (self.tmp / "daemon.err").read_text())
            time.sleep(0.05)
        self.fail("daemon socket never appeared")

    def tearDown(self):
        self.daemon.send_signal(signal.SIGTERM)
        try:
            self.daemon.wait(10)
        except subprocess.TimeoutExpired:
            self.daemon.kill()
        self.tg.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def client(self, *cmd, reason="test reason", timeout=None, stdin=None, agent="Test Agent"):
        args = [sys.executable, str(CLIENT), "--socket", self.sock, "--reason", reason,
                "--agent", agent]
        if timeout:
            args += ["--timeout", str(timeout)]
        if stdin is not None:
            f = self.tmp / "stdin"
            f.write_bytes(stdin)
            args += ["--stdin-file", str(f)]
        return subprocess.Popen(args + ["--", *cmd], cwd=self.work,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    @staticmethod
    def finish(proc, timeout=15):
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out.decode(), err.decode()

    def log_rows(self):
        if not self.log.exists():
            return []
        return [line.split("\t") for line in self.log.read_text().splitlines()]


class TapOnly(RootdTest):
    def test_approve_runs_with_client_fds_and_reset_env(self):
        p = self.client("sh", "-c", 'echo OUT$((6*7)); echo ERR >&2; pwd; echo "$PATH"; exit 3')
        msg = self.tg.request_message()
        self.assertIn("Reason (unverified): test reason", msg["text"])
        self.assertIn("Agent: Test Agent (detected: ", msg["text"])  # detected = caller's ancestry
        self.assertIn(f"Directory: {os.path.realpath(self.work)}", msg["text"])
        self.assertIn("echo OUT$((6*7))", msg["text"])
        self.tg.press(msg, "a")
        rc, out, err = self.finish(p)
        self.assertEqual(rc, 3)
        self.assertEqual(out.splitlines(), ["OUT42", str(self.work), rootd.ROOT_PATH])
        self.assertIn("ERR", err)
        self.tg.wait_call("editMessageText", lambda q: "Ran: exit 3" in q["text"])
        self.assertNotIn("OUT42", self.tg.all_text(), "command output must never reach Telegram")
        row = self.log_rows()[-1]
        self.assertEqual(len(row), 14)
        self.assertEqual(row[2:4], ["approved", "3"])
        self.assertEqual(row[11], "tap")

    def test_deny_does_not_run(self):
        marker = self.tmp / "marker"
        p = self.client("touch", str(marker))
        self.tg.press(self.tg.request_message(), "d")
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 77)
        self.assertIn("denied", err)
        self.assertFalse(marker.exists())
        self.assertEqual(self.log_rows()[-1][2], "denied")

    def test_other_user_and_bad_nonce_are_ignored(self):
        p = self.client("true")
        msg = self.tg.request_message()
        self.tg.press(msg, "a", user=USER_ID + 1)
        self.tg.wait_call("answerCallbackQuery", lambda q: q.get("text") == "Not allowed.")
        self.tg.press(msg, "a", nonce="0" * 16)
        self.tg.wait_call("answerCallbackQuery",
                          lambda q: q.get("text") == "Unknown or finished request.")
        self.assertIsNone(p.poll())
        self.tg.press(msg, "a")
        self.assertEqual(self.finish(p)[0], 0)

    def test_expiry(self):
        p = self.client("true", timeout=1)
        self.tg.request_message()
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 77)
        self.assertIn("expired", err)
        self.tg.wait_call("editMessageText", lambda q: "Expired" in q["text"])

    def test_client_disconnect_cancels(self):
        marker = self.tmp / "marker"
        p = self.client("touch", str(marker))
        msg = self.tg.request_message()
        p.kill()
        p.communicate()
        self.tg.wait_call("editMessageText", lambda q: "Cancelled" in q["text"])
        self.tg.press(msg, "a")
        self.tg.wait_call("answerCallbackQuery",
                          lambda q: q.get("text") == "Unknown or finished request.")
        self.assertFalse(marker.exists())

    def test_stdin_is_shown_and_passed(self):
        p = self.client("cat", stdin=b"hello root\n")
        msg = self.tg.request_message()
        self.assertIn("hello root", msg["text"])
        self.tg.press(msg, "a")
        rc, out, _ = self.finish(p)
        self.assertEqual((rc, out), (0, "hello root\n"))

    def test_long_stdin_goes_into_an_attachment(self):
        data = ("line of stdin\n" * 400).encode()
        p = self.client("wc", "-c", stdin=data)
        doc = self.tg.wait_call("sendDocument")
        self.assertIn("line of stdin", doc["raw"])
        msg = self.tg.request_message()
        self.assertIn("attached file", msg["text"])
        self.assertLess(len(msg["text"]), 4096)
        self.tg.press(msg, "a")
        rc, out, _ = self.finish(p)
        self.assertEqual((rc, out.strip()), (0, str(len(data))))

    def test_binary_stdin_is_attached_exactly(self):
        p = self.client("true", stdin=b"\x00\x01\xff")
        doc = self.tg.wait_call("sendDocument")
        self.assertIn('filename="stdin-', doc["raw"])
        self.assertIn(".bin", doc["raw"])
        self.assertIn("\r\n\x00\x01\xff\r\n", doc["raw"])        # the exact bytes, as the part's body
        msg = self.tg.request_message()
        self.assertIn("3 bytes, sha256", msg["text"])
        self.assertIn("not UTF-8 text", msg["text"])
        self.assertEqual(msg["reply_to_message_id"], doc["_message_id"])
        self.tg.press(msg, "d")
        self.finish(p)

    def test_signal_exit_code(self):
        p = self.client("sh", "-c", "kill -TERM $$")
        self.tg.press(self.tg.request_message(), "a")
        self.assertEqual(self.finish(p)[0], 143)

    def test_missing_command_is_127(self):
        p = self.client("/nonexistent/command")
        self.tg.press(self.tg.request_message(), "a")
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 127)
        self.assertIn("/nonexistent/command", err)

    def test_multiline_reason_is_one_log_record(self):
        p = self.client("true", reason="first\nsecond\tthird")
        self.tg.press(self.tg.request_message(), "a")
        self.finish(p)
        rows = self.log_rows()
        self.assertEqual([r[2] for r in rows], ["started", "approved"])
        self.assertEqual(rows[0][5], "first\\nsecond\\tthird")

    def test_max_pending(self):
        self.restart(max_pending=1)
        first = self.client("true")
        msg = self.tg.request_message()
        rc, _, err = self.finish(self.client("true"))
        self.assertEqual(rc, 69)
        self.assertIn("too many", err)
        self.tg.press(msg, "d")
        self.assertEqual(self.finish(first)[0], 77)

    def test_disallowed_uid(self):
        self.restart(allowed_uids=os.getuid() + 12345)
        rc, _, err = self.finish(self.client("true"))
        self.assertEqual(rc, 69)
        self.assertIn("may not ask", err)
        self.assertEqual(self.log_rows()[-1][2], "refused")

    def test_telegram_unreachable(self):
        self.restart(api_base="http://127.0.0.1:9")
        rc, _, err = self.finish(self.client("true"))
        self.assertEqual(rc, 69)
        self.assertIn("could not reach Telegram", err)

    def test_daemon_not_running(self):
        self.daemon.send_signal(signal.SIGTERM)
        self.daemon.wait(10)
        rc, _, err = self.finish(self.client("true"))
        self.assertEqual(rc, 69)
        self.assertIn("cannot reach", err)

    def test_forwarded_or_foreign_button_is_ignored(self):
        p = self.client("true")
        msg = self.tg.request_message()
        self.tg.press(msg, "a", message_id=msg["_message_id"] + 50)     # a forwarded copy
        self.tg.wait_call("answerCallbackQuery",
                          lambda q: q.get("text") == "Unknown or finished request.")
        self.tg.press(msg, "a", chat=USER_ID + 7)                       # another chat
        self.tg.wait_call("answerCallbackQuery",
                          lambda q: q.get("text") == "Unknown or finished request.", skip=1)
        self.assertIsNone(p.poll())
        self.tg.press(msg, "d")
        self.assertEqual(self.finish(p)[0], 77)

    def test_hidden_characters_are_shown_and_fields_set_apart(self):
        p = self.client("sh", "-c", "echo safe‮", "arg​x",
                        reason="ok\nCommand: harmless", agent="Agent⁦X")
        msg = self.tg.request_message()
        text = msg["text"]
        self.assertIn("echo safe⟦U+202E⟧", text)
        self.assertIn("$'arg\\u200bx'", text)
        self.assertIn("Reason (unverified): ok⟦U+000A⟧Command: harmless", text)
        self.assertIn("Agent⟦U+2066⟧X", text)
        self.assertNotIn("‮", text)
        kinds = {e["type"] for e in msg["entities"]}
        self.assertTrue({"bold", "code", "pre"} <= kinds, kinds)
        for e in msg["entities"]:            # offsets are UTF-16 and inside the text
            self.assertLessEqual(e["offset"] + e["length"], rootd.u16(text))
        self.tg.press(msg, "d")
        self.finish(p)

    def test_stdin_with_a_carriage_return_is_attached_exactly(self):
        data = b"echo a\r\necho b\n"
        p = self.client("sh", stdin=data)
        doc = self.tg.wait_call("sendDocument")
        self.assertIn('filename="stdin-', doc["raw"])
        self.assertIn("echo a\r\necho b\n", doc["raw"])
        msg = self.tg.request_message()
        self.assertIn("hidden characters", msg["text"])
        self.assertIn("echo a⟦U+000D⟧", msg["text"])
        self.tg.press(msg, "d")
        self.finish(p)

    def test_long_request_fits_one_message_with_the_full_text_attached(self):
        script = "echo " + "word " * 1500
        p = self.client("sh", "-c", script, reason="r" * 1900)
        doc = self.tg.wait_call("sendDocument")
        self.assertIn('filename="request-', doc["raw"])
        self.assertIn("| " + script[:200], doc["raw"])
        msg = self.tg.request_message()
        self.assertLess(rootd.u16(msg["text"]), 4096)
        self.assertIn("full request is in the attached file", msg["text"])
        self.assertEqual(msg["reply_to_message_id"], doc["_message_id"])
        self.tg.press(msg, "d")
        self.finish(p)

    def test_oversized_fields_are_refused(self):
        rc, _, err = self.finish(self.client("true", reason="r" * 2001))
        self.assertEqual(rc, 64)
        self.assertIn("reason is too long", err)
        rc, _, err = self.finish(self.client("true", agent="a" * 101))
        self.assertEqual(rc, 64)
        self.assertNotIn("sendMessage", self.tg.all_text())

    def test_directory_is_pinned_at_request_time(self):
        p = self.client("touch", "made-here")
        msg = self.tg.request_message()
        moved = self.tmp / "moved"
        self.work.rename(moved)
        self.work.mkdir()                    # same path, another directory
        self.tg.press(msg, "a")
        self.assertEqual(self.finish(p)[0], 0)
        self.assertTrue((moved / "made-here").exists())
        self.assertFalse((self.work / "made-here").exists())

    def test_start_record_comes_before_the_command(self):
        p = self.client("sh", "-c", "exit 4", stdin=b"in\n")
        self.tg.press(self.tg.request_message(), "a")
        self.assertEqual(self.finish(p)[0], 4)
        started, done = self.log_rows()[-2:]
        self.assertEqual((started[2], started[3], done[2], done[3]), ("started", "-", "approved", "4"))
        self.assertEqual(started[12], done[12])                        # request id
        self.assertEqual(started[13], __import__("hashlib").sha256(b"in\n").hexdigest())

    def test_command_finishes_when_the_client_dies_while_it_runs(self):
        marker = self.tmp / "marker"
        p = self.client("sh", "-c", f"sleep 1; echo out; touch {marker}")
        self.tg.press(self.tg.request_message(), "a")
        deadline = time.monotonic() + 8
        while not any(r[2] == "started" for r in self.log_rows()):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        p.kill()
        p.communicate()
        while not marker.exists():
            self.assertLess(time.monotonic(), deadline, "the command must not be killed")
            time.sleep(0.05)
        self.tg.wait_call("editMessageText", lambda q: "Ran: exit 0" in q["text"])
        self.assertEqual(self.log_rows()[-1][2:4], ["approved", "0"])

    def test_bytes_after_the_request_cancel_it(self):
        import base64
        import socket
        import struct
        marker = self.tmp / "marker"
        body = json.dumps({"protocol": 2, "argv": ["touch", str(marker)], "cwd": str(self.work),
                           "reason": "r", "stdin": base64.b64encode(b"").decode()}).encode()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(self.sock)
        s.sendall(struct.pack(">I", len(body)) + body)
        msg = self.tg.request_message()
        s.sendall(b"x")                      # protocol violation
        self.tg.wait_call("editMessageText", lambda q: "Cancelled" in q["text"])
        self.tg.press(msg, "a")
        self.tg.wait_call("answerCallbackQuery",
                          lambda q: q.get("text") == "Unknown or finished request.")
        s.close()
        self.assertFalse(marker.exists())

    def test_an_older_client_is_refused(self):
        import base64
        import socket
        import struct
        body = json.dumps({"argv": ["true"], "cwd": str(self.work), "reason": "r",
                           "stdin": base64.b64encode(b"").decode()}).encode()   # no protocol: fds era
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(self.sock)
        s.sendall(struct.pack(">I", len(body)) + body)
        rep = json.loads(s.makefile("rb").readline())
        s.close()
        self.assertEqual((rep["status"], rep["rc"]), ("error", 69))
        self.assertIn("older than agent-sudo-rootd", rep["message"])
        self.assertFalse(any(m == "sendMessage" for m, _ in self.tg.calls))

    def test_one_daemon_per_state_dir(self):
        cfg = self.config(socket=self.tmp / "other.sock")
        r = subprocess.run([sys.executable, str(DAEMON), "serve", "--config", str(cfg),
                            "--allow-non-root"], capture_output=True, text=True, timeout=15)
        self.config()                        # put the first daemon's config back for restarts
        self.assertEqual(r.returncode, 64)
        self.assertIn("another agent-sudo-rootd is using", r.stderr)
        self.assertFalse(os.path.exists(self.tmp / "other.sock"))

    def test_completion_record_failure_still_reports_the_exit(self):
        # The command makes the log unsafe, so the record after it can't be written.
        p = self.client("sh", "-c", f"chmod 666 {self.log}; exit 3")
        self.tg.press(self.tg.request_message(), "a")
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 3)              # it ran: the real exit code, not "not run"
        self.tg.wait_call("editMessageText",
                          lambda q: "Ran: exit 3" in q["text"] and "could not be written" in q["text"])
        self.assertEqual([r[2] for r in self.log_rows()][-1], "started")
        self.log.chmod(0o600)

    def test_connection_cap(self):
        import socket
        self.restart(max_connections=1)
        hold = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        hold.connect(self.sock)              # sends nothing: holds the only slot
        time.sleep(0.3)
        rc, _, err = self.finish(self.client("true"))
        self.assertEqual(rc, 69)
        self.assertIn("busy", err)
        hold.close()

    def test_second_daemon_refuses_a_live_socket(self):
        cfg = self.tmp / "config"
        r = subprocess.run([sys.executable, str(DAEMON), "serve", "--config", str(cfg),
                            "--allow-non-root"], capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 64)
        self.assertIn("is in use", r.stderr)
        self.assertTrue(os.path.exists(self.sock))
        p = self.client("true")              # the first daemon still answers
        self.tg.press(self.tg.request_message(), "d")
        self.assertEqual(self.finish(p)[0], 77)

    def test_unsafe_state_refuses_to_start(self):
        self.daemon.send_signal(signal.SIGTERM)
        self.daemon.wait(10)
        cfg = self.tmp / "config"
        serve = [sys.executable, str(DAEMON), "serve", "--config", str(cfg), "--allow-non-root"]
        state = self.tmp / "state"
        state.chmod(0o755)
        r = subprocess.run(serve, capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 64)
        self.assertIn("mode 0700", r.stderr)
        state.chmod(0o700)
        (state / "state.json").write_text("{not json")
        r = subprocess.run(serve, capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 64)
        self.assertIn("damaged", r.stderr)
        (state / "state.json").write_text('{"offset": 0, "last_totp_step": "x"}')
        r = subprocess.run(serve, capture_output=True, text=True, timeout=15)
        self.assertIn("damaged", r.stderr)
        (state / "state.json").unlink()
        self.start_daemon()

    def test_late_approval_does_not_count(self):
        req = rootd.Request("r1", ["true"], "/", 0, "/", "r", "a", "a", 1, 1, b"",
                            time.monotonic() - 1)
        self.assertTrue(rootd.Daemon._set(None, req, "approved", "tap"))
        self.assertEqual(req.state, "expired")
        req = rootd.Request("r2", ["true"], "/", 0, "/", "r", "a", "a", 1, 1, b"",
                            time.monotonic() + 60)
        req.gone = True
        rootd.Daemon._set(None, req, "approved", "tap")
        self.assertEqual(req.state, "cancelled")
        self.assertFalse(rootd.Daemon._set(None, req, "approved", "tap"))   # final stays final

    def wait_for(self, cond, seconds=10, what="condition"):
        deadline = time.monotonic() + seconds
        while not cond():
            if time.monotonic() > deadline:
                self.fail(f"timed out waiting for {what}")
            time.sleep(0.05)

    def test_background_output_goes_to_a_file_and_the_writer_lives(self):
        marker = self.tmp / "marker"
        p = self.client("sh", "-c", f"echo now; (sleep 2; echo late && touch {marker}) &")
        self.tg.press(self.tg.request_message(), "a")
        rc, out, err = self.finish(p)
        self.assertEqual((rc, out), (0, "now\n"))
        self.assertIn("left processes holding its output", err)
        files = list((self.tmp / "bg").glob("background-*.log"))
        self.assertEqual(len(files), 1)
        self.assertIn(str(files[0]), err)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        self.wait_for(marker.exists, what="the background writer (killed by SIGPIPE?)")
        self.wait_for(lambda: files[0].read_text() == "late\n", what="late output in the file")
        self.assertEqual(self.log_rows()[-1][2], "background-output")
        self.assertEqual(self.log_rows()[-1][5], str(files[0]))

    def test_background_output_cap(self):
        self.restart(background_cap=1000)
        marker = self.tmp / "marker"
        p = self.client("sh", "-c", f"(sleep 2; head -c 5000 /dev/zero | tr '\\0' x && touch {marker}) &")
        self.tg.press(self.tg.request_message(), "a")
        self.assertEqual(self.finish(p)[0], 0)
        self.wait_for(marker.exists, what="the writer past the cap")
        f = next((self.tmp / "bg").glob("background-*.log"))
        self.wait_for(lambda: "discarded" in f.read_text(), what="the cap note")
        self.assertEqual(f.read_text(), "x" * 1000 + "\n[agent-sudo-rootd: 1000 bytes kept; later "
                                         "output was read and discarded]\n")

    def test_output_exactly_at_the_cap_has_no_note(self):
        self.restart(background_cap=1000)
        marker = self.tmp / "marker"
        p = self.client("sh", "-c", f"(sleep 2; head -c 1000 /dev/zero | tr '\\0' x && touch {marker}) &")
        self.tg.press(self.tg.request_message(), "a")
        self.assertEqual(self.finish(p)[0], 0)
        self.wait_for(marker.exists, what="the writer")
        f = next((self.tmp / "bg").glob("background-*.log"))
        time.sleep(0.5)
        self.assertEqual(f.read_text(), "x" * 1000)

    def test_old_background_files_are_pruned(self):
        bg = self.tmp / "bg"
        bg.mkdir(mode=0o700, exist_ok=True)
        old, recent = bg / "background-0123abcd.log", bg / "background-4567cdef.log"
        for f, days in ((old, 100), (recent, 10)):
            f.write_text("x")
            t = time.time() - days * 86400
            os.utime(f, (t, t))
        p = self.client("sh", "-c", "echo now; (sleep 2; echo late) &")
        self.tg.press(self.tg.request_message(), "a")
        self.assertEqual(self.finish(p)[0], 0)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())

    def test_silent_background_process_leaves_no_file(self):
        p = self.client("sh", "-c", "sleep 2 &")
        self.tg.press(self.tg.request_message(), "a")
        self.assertEqual(self.finish(p)[0], 0)
        self.wait_for(lambda: not list((self.tmp / "bg").glob("background-*.log")), what="cleanup")

    def test_daemon_stop_while_a_command_runs(self):
        marker = self.tmp / "marker"
        p = self.client("sh", "-c", f"sleep 7; echo after && touch {marker}")
        self.tg.press(self.tg.request_message(), "a")
        self.wait_for(lambda: any(r[2] == "started" for r in self.log_rows()), what="start record")
        self.daemon.send_signal(signal.SIGTERM)
        self.daemon.wait(15)
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 1)
        self.assertIn("may still be running", err)
        self.assertIn("unmonitored", [r[2] for r in self.log_rows()])
        self.wait_for(marker.exists, seconds=12, what="the command after the daemon stopped")
        f = next((self.tmp / "bg").glob("background-*.log"))
        self.wait_for(lambda: f.read_text() == "after\n", what="its output in the file")

    def restart(self, **over):
        self.daemon.send_signal(signal.SIGTERM)
        self.daemon.wait(10)
        self.start_daemon(**over)


class WithTotp(RootdTest):
    totp = "on"

    def code(self, offset=0):
        step = int(time.time()) // rootd.TOTP_STEP + offset
        return rootd.hotp(rootd.b32decode(SECRET), step)

    def approve_with(self, msg, *codes, prompt_skip=0):
        self.tg.press(msg, "a")
        prompt = self.tg.wait_call("sendMessage", lambda q: "force_reply" in q.get("reply_markup", {}),
                                   skip=prompt_skip)
        for code in codes:
            self.tg.say(code, reply_to=prompt["_message_id"])
        return prompt

    def test_tap_alone_is_not_enough(self):
        p = self.client("true", timeout=2)
        msg = self.tg.request_message()
        self.tg.press(msg, "a")
        self.tg.wait_call("editMessageText", lambda q: "reply to the code prompt with your 6-digit code" in q["text"])
        self.assertEqual(self.finish(p)[0], 77)

    def test_correct_code_runs_and_cannot_be_replayed(self):
        code = self.code()
        p = self.client("echo", "ran")
        self.approve_with(self.tg.request_message(), "000000" if code != "000000" else "111111", code)
        self.tg.wait_call("sendMessage", lambda q: "Wrong code" in q.get("text", ""))
        rc, out, _ = self.finish(p)
        self.assertEqual((rc, out), (0, "ran\n"))
        self.assertEqual(self.log_rows()[-1][11], "tap+totp")
        self.tg.wait_call("deleteMessage")   # the code message is removed

        p = self.client("echo", "again", timeout=3)
        self.approve_with(self.tg.request_message(skip=1), code, prompt_skip=1)
        self.tg.wait_call("sendMessage", lambda q: "Wrong code" in q.get("text", ""), skip=1)
        self.assertEqual(self.finish(p)[0], 77)

    def test_three_wrong_codes_deny(self):
        marker = self.tmp / "marker"
        p = self.client("touch", str(marker))
        bad = [c for c in ("000001", "000002", "000003", "000004") if c != self.code()][:3]
        self.approve_with(self.tg.request_message(), *bad)
        self.assertEqual(self.finish(p)[0], 77)
        self.assertFalse(marker.exists())
        self.assertEqual(self.log_rows()[-1][11], "wrong code")

    def test_code_from_another_user_is_ignored(self):
        p = self.client("true", timeout=3)
        msg = self.tg.request_message()
        self.tg.press(msg, "a")
        self.tg.wait_call("sendMessage", lambda q: "force_reply" in q.get("reply_markup", {}))
        self.tg.say(self.code(), user=USER_ID + 1)
        self.assertEqual(self.finish(p)[0], 77)


    def test_code_without_reply_approves_nothing(self):
        p = self.client("echo", "ran", timeout=20)
        msg = self.tg.request_message()
        prompt = self.approve_with(msg)
        self.tg.say(self.code())                                 # not a reply
        self.tg.wait_call("sendMessage", lambda q: "approved nothing" in q.get("text", ""))
        self.assertIsNone(p.poll())
        self.tg.say(self.code(), reply_to=prompt["_message_id"])
        rc, out, _ = self.finish(p)
        self.assertEqual((rc, out), (0, "ran\n"))

    def test_code_for_an_expired_request_never_approves_another(self):
        marker = self.tmp / "marker"
        a = self.client("true", timeout=2)
        msg_a = self.tg.request_message()
        b = self.client("touch", str(marker), timeout=20)
        msg_b = self.tg.request_message(skip=1)
        prompt_a = self.approve_with(msg_a)
        self.approve_with(msg_b, prompt_skip=1)
        self.assertEqual(self.finish(a)[0], 77)                  # A expires
        self.tg.say(self.code(), reply_to=prompt_a["_message_id"])
        self.tg.wait_call("sendMessage", lambda q: "approved nothing" in q.get("text", ""))
        time.sleep(0.5)
        self.assertIsNone(b.poll())
        self.assertFalse(marker.exists())
        self.tg.press(msg_b, "d")
        self.assertEqual(self.finish(b)[0], 77)


class AgentSudoBackend(RootdTest):
    """scripts/agent-sudo with AGENT_SUDO_BACKEND=telegram, end to end."""

    def config(self, **over):
        over.setdefault("timeout", 600)       # let the client's 300 s default through
        return super().config(**over)

    def agent_sudo(self, *cmd, timeout=None, stdin=False, extra_env=None, prefix=()):
        env = {k: v for k, v in os.environ.items()
               if k not in ("DISPLAY", "WAYLAND_DISPLAY", "CLAUDECODE")
               and not k.startswith("AGENT_SUDO_")}
        env.update({"AGENT_SUDO_BACKEND": "telegram", "AGENT_SUDO_ROOTD_SOCKET": self.sock,
                    "XDG_STATE_HOME": str(self.tmp / "xdg-state"),
                    "XDG_CONFIG_HOME": str(self.tmp / "xdg-config"),
                    "XDG_CONFIG_DIRS": str(self.tmp / "xdg-etc")})
        env.update(extra_env or {})
        args = [*prefix, str(SCRIPTS / "agent-sudo"), "--reason", "backend test",
                "--agent", "Test Agent"]
        if timeout:
            args += ["--timeout", str(timeout)]
        return subprocess.Popen(args + ["--", *cmd], cwd=self.work, env=env,
                                stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def user_log(self):
        path = self.tmp / "xdg-state" / "agent-sudo" / "log.tsv"
        return [line.split("\t") for line in path.read_text().splitlines()] if path.exists() else []

    def test_approve_without_display(self):
        p = self.agent_sudo("sh", "-c", "echo OUT$((6*7)); echo ERR >&2; exit 5")
        msg = self.tg.request_message()
        self.assertIn("Expires in 5 min 0 s", msg["text"])   # backend default
        self.tg.press(msg, "a")
        out, err = p.communicate(timeout=15)
        self.assertEqual((p.returncode, out.decode()), (5, "OUT42\n"))
        self.assertIn("ERR", err.decode())
        row = self.user_log()[-1]
        self.assertEqual((row[2], row[3], row[7]), ("approved", "5", "telegram"))

    def test_explicit_timeout_and_deny(self):
        marker = self.tmp / "marker"
        p = self.agent_sudo("touch", str(marker), timeout=7)
        msg = self.tg.request_message()
        self.assertIn("Expires in 0 min 7 s", msg["text"])
        self.tg.press(msg, "d")
        _, err = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 77)
        self.assertIn("denied", err.decode())
        self.assertFalse(marker.exists())
        self.assertEqual(self.user_log()[-1][2], "denied")

    def test_heredoc_stdin_is_shown_and_used(self):
        p = self.agent_sudo("cat", stdin=True)
        p.stdin.write(b"line for root\n")
        p.stdin.close()
        msg = self.tg.request_message()
        self.assertIn("line for root", msg["text"])
        self.tg.press(msg, "a")
        out = p.stdout.read()
        p.wait(15)
        p.stderr.close()
        p.stdout.close()
        self.assertEqual((p.returncode, out), (0, b"line for root\n"))

    def test_signal_cancels_pending_request(self):
        p = self.agent_sudo("true")
        self.tg.request_message()
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=15)
        self.assertNotEqual(p.returncode, 0)
        self.tg.wait_call("editMessageText", lambda q: "Cancelled" in q["text"])
        self.assertEqual(self.user_log()[-1][2], "interrupted")

    def test_under_no_new_privs(self):
        setpriv = shutil.which("setpriv")
        if not setpriv:
            self.skipTest("setpriv not installed")
        p = self.agent_sudo("sh", "-c", "grep NoNewPrivs /proc/self/status",
                            prefix=(setpriv, "--no-new-privs"))
        self.tg.press(self.tg.request_message(), "a")
        out, _ = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 0)
        # The command runs from the daemon (here the test user, normally root),
        # not under the client's no_new_privs.
        self.assertIn("NoNewPrivs:\t0", out.decode())

    def test_daemon_absent(self):
        self.daemon.send_signal(signal.SIGTERM)
        self.daemon.wait(10)
        p = self.agent_sudo("true")
        _, err = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 69)
        self.assertIn("not installed or not running", err.decode())
        self.assertEqual(self.user_log()[-1][2], "rootd-unavailable")

    def test_outcome_file_tells_approval_from_exit_code(self):
        out = self.tmp / "outcome"
        p = self.agent_sudo("sh", "-c", "exit 77", extra_env={"AGENT_SUDO_OUTCOME_FILE": str(out)})
        self.tg.press(self.tg.request_message(), "a")
        p.communicate(timeout=15)
        self.assertEqual((p.returncode, out.read_text()), (77, "approved\n"))
        p = self.agent_sudo("true", extra_env={"AGENT_SUDO_OUTCOME_FILE": str(out)})
        self.tg.press(self.tg.request_message(skip=1), "d")
        p.communicate(timeout=15)
        self.assertEqual((p.returncode, out.read_text()), (77, "denied\n"))

    def test_dry_run_never_contacts_the_daemon(self):
        rec = self.tmp / "dry.jsonl"
        p = self.agent_sudo("true", extra_env={"AGENT_SUDO_DRY_RUN": str(rec)})
        p.communicate(timeout=15)
        self.assertEqual(p.returncode, 0)
        self.assertTrue(rec.exists())
        self.assertNotIn("sendMessage", self.tg.all_text())


class Setup(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rootd-setup-"))
        self.cfg = self.tmp / "etc" / "config"
        self.tg = FakeTelegram()

    def tearDown(self):
        self.tg.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def setup_proc(self, *extra, path="/usr/bin:/bin"):
        env = {k: v for k, v in os.environ.items() if k != "SUDO_UID"}
        env["PATH"] = path
        return subprocess.Popen(
            [sys.executable, str(DAEMON), "setup", "--config", str(self.cfg), "--allow-non-root",
             "--api-base", self.tg.url, "--wait", "5", *extra],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)

    def start_from(self, p, user=USER_ID, text=None):
        """Read setup's challenge, then send /start CHALLENGE (or text) from user."""
        for line in p.stdout:
            if "?start=" in line:
                challenge = line.split("?start=")[1].split()[0]
                break
        else:
            self.fail("no challenge; stderr: " + p.stderr.read())
        self.tg.push({"message": {"message_id": 1, "from": {"id": user, "first_name": "Test"},
                                  "chat": {"id": user, "type": "private"},
                                  "text": text or f"/start {challenge}"}})
        return challenge

    def run_until_uri(self, p, answers):
        p.stdin.write(answers)
        p.stdin.flush()
        self.start_from(p)
        for line in p.stdout:
            if "otpauth://" in line:
                return line[line.index("otpauth://"):].strip()
        self.fail("no otpauth URI; stderr: " + p.stderr.read())

    def test_setup_with_totp_writes_a_working_config(self):
        p = self.setup_proc()
        uri = self.run_until_uri(p, f"{TOKEN}\ny\n")
        secret = uri.split("secret=")[1].split("&")[0]
        code = rootd.hotp(rootd.b32decode(secret), int(time.time()) // rootd.TOTP_STEP)
        out, err = p.communicate(f"{code}\n", timeout=15)
        self.assertEqual(p.returncode, 0, out + err)
        self.assertEqual(self.cfg.stat().st_mode & 0o777, 0o600)
        cfg = rootd.load_config(str(self.cfg), allow_non_root=True)
        self.assertEqual((cfg["telegram_user_id"], cfg["allowed_uids"], cfg["totp"]),
                         (USER_ID, {os.getuid()}, "on"))
        self.assertEqual(cfg["totp_secret"], secret)
        self.tg.wait_call("sendMessage", lambda q: "is set up on" in q["text"])
        r = subprocess.run([sys.executable, str(DAEMON), "check", "--config", str(self.cfg),
                            "--allow-non-root", "--send-test"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("bot @test_rootd_bot", r.stdout)
        self.tg.wait_call("sendMessage", lambda q: "can reach you" in q["text"])

    def test_wrong_totp_code_writes_nothing(self):
        p = self.setup_proc()
        self.run_until_uri(p, f"{TOKEN}\ny\n")
        _, err = p.communicate("000000\n111111\n222222\n", timeout=15)
        self.assertEqual(p.returncode, 1)
        self.assertIn("nothing written", err)
        self.assertFalse(self.cfg.exists())

    def test_not_confirmed_writes_nothing(self):
        p = self.setup_proc()
        p.stdin.write(f"{TOKEN}\nn\n")
        p.stdin.flush()
        self.start_from(p)
        _, err = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 1)
        self.assertIn("not confirmed", err)
        self.assertFalse(self.cfg.exists())

    def test_no_totp(self):
        p = self.setup_proc("--no-totp", "--uid", "4321")
        p.stdin.write(f"{TOKEN}\ny\n")
        p.stdin.flush()
        self.start_from(p)
        out, err = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 0, out + err)
        cfg = rootd.load_config(str(self.cfg), allow_non_root=True)
        self.assertEqual((cfg["totp"], cfg["allowed_uids"]), ("off", {4321}))

    def test_no_start_message(self):
        p = self.setup_proc("--wait", "1")
        _, err = p.communicate(f"{TOKEN}\n", timeout=15)
        self.assertEqual(p.returncode, 1)
        self.assertIn("arrived; run setup again", err)

    def test_start_without_the_challenge_is_ignored(self):
        p = self.setup_proc("--wait", "2")
        p.stdin.write(f"{TOKEN}\ny\n")
        p.stdin.flush()
        self.start_from(p, user=USER_ID + 1, text="/start")       # an old or foreign /start
        self.tg.push({"message": {"message_id": 2, "from": {"id": USER_ID + 2},
                                  "chat": {"id": USER_ID + 2, "type": "private"},
                                  "text": "/start 00000000"}})
        _, err = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 1)
        self.assertIn("arrived; run setup again", err)
        self.assertFalse(self.cfg.exists())

    def test_qrencode_gets_the_secret_on_stdin_not_argv(self):
        bindir = self.tmp / "bin"
        bindir.mkdir()
        fake = bindir / "qrencode"
        fake.write_text(f"#!/bin/sh\nprintf '%s ' \"$@\" >{self.tmp}/qr-argv\ncat >{self.tmp}/qr-stdin\n")
        fake.chmod(0o755)
        p = self.setup_proc(path=f"{bindir}:/usr/bin:/bin")
        uri = self.run_until_uri(p, f"{TOKEN}\ny\n")
        p.communicate("000000\n111111\n222222\n", timeout=15)
        self.assertNotIn("secret=", (self.tmp / "qr-argv").read_text())
        self.assertEqual((self.tmp / "qr-stdin").read_text(), uri)

    def test_bad_token_and_existing_config(self):
        p = self.setup_proc()
        _, err = p.communicate("not a token\n", timeout=15)
        self.assertEqual(p.returncode, 1)
        self.assertIn("does not look like a bot token", err)
        self.cfg.parent.mkdir(parents=True, exist_ok=True)
        self.cfg.write_text("keep")
        p = self.setup_proc()
        _, err = p.communicate("", timeout=15)
        self.assertEqual(p.returncode, 1)
        self.assertIn("--force", err)
        self.assertEqual(self.cfg.read_text(), "keep")


class Install(unittest.TestCase):
    def setUp(self):
        self.stage = Path(tempfile.mkdtemp(prefix="rootd-stage-"))

    def tearDown(self):
        shutil.rmtree(self.stage, ignore_errors=True)

    def installer(self, *args):
        return subprocess.run([str(ROOT / "install.sh"), *args, "--root", str(self.stage)],
                              capture_output=True, text=True)

    def test_staged_install_and_purge(self):
        r = self.installer("--rootd")
        self.assertEqual(r.returncode, 0, r.stderr)
        daemon = self.stage / "usr/local/libexec/agent-sudo-rootd"
        units = self.stage / "etc/systemd/system"
        self.assertFalse(daemon.is_symlink(), "root must run a copy, not a link into the clone")
        self.assertEqual(daemon.read_bytes(), DAEMON.read_bytes())
        self.assertEqual(daemon.stat().st_mode & 0o777, 0o755)
        for unit in ("agent-sudo-rootd.socket", "agent-sudo-rootd.service"):
            self.assertEqual((units / unit).stat().st_mode & 0o777, 0o644)
        rotate = self.stage / "etc/logrotate.d/agent-sudo-rootd"
        self.assertIn("/var/log/agent-sudo-rootd.log", rotate.read_text())
        (self.stage / "etc/agent-sudo-rootd").mkdir(parents=True)
        (self.stage / "etc/agent-sudo-rootd/config").write_text("secret")
        r = self.installer("--uninstall-rootd")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(daemon.exists())
        self.assertFalse(rotate.exists())
        self.assertTrue((self.stage / "etc/agent-sudo-rootd/config").exists())
        r = self.installer("--uninstall-rootd", "--purge")
        self.assertFalse((self.stage / "etc/agent-sudo-rootd").exists())

    def test_needs_root_without_staging(self):
        if os.geteuid() == 0:
            self.skipTest("running as root")
        r = subprocess.run([str(ROOT / "install.sh"), "--rootd"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("sudo ./install.sh --rootd", r.stderr)

    def test_units_verify(self):
        if not shutil.which("systemd-analyze"):
            self.skipTest("systemd-analyze not installed")
        service = (ROOT / "rootd/agent-sudo-rootd.service").read_text()
        self.assertIn("ExecStart=/usr/bin/python3 -I /usr/local/libexec/agent-sudo-rootd serve", service)
        (self.stage / "agent-sudo-rootd.service").write_text(
            service.replace("/usr/local/libexec/agent-sudo-rootd", str(DAEMON)))
        shutil.copy(ROOT / "rootd/agent-sudo-rootd.socket", self.stage)
        r = subprocess.run(["systemd-analyze", "verify", str(self.stage / "agent-sudo-rootd.socket"),
                            str(self.stage / "agent-sudo-rootd.service")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("agent-sudo-rootd", r.stderr)


class Units(unittest.TestCase):
    def test_rfc6238_vector(self):
        key = b"12345678901234567890"
        self.assertEqual(rootd.hotp(key, 59 // 30, digits=8), "94287082")
        self.assertEqual(rootd.hotp(key, 1111111109 // 30, digits=8), "07081804")

    def test_totp_window_and_replay(self):
        key = rootd.b32decode(SECRET)
        now = 1_000_000_000
        step = now // 30
        self.assertEqual(rootd.totp_match(key, rootd.hotp(key, step - 1), now, -1), step - 1)
        self.assertIsNone(rootd.totp_match(key, rootd.hotp(key, step - 2), now, -1))
        self.assertIsNone(rootd.totp_match(key, rootd.hotp(key, step), now, step))

    def test_config_must_be_private(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config"
            path.write_text("bot_token = x\ntelegram_user_id = 1\nallowed_uids = 1\ntotp = off\n")
            path.chmod(0o644)
            with self.assertRaises(rootd.ConfigError):
                rootd.load_config(str(path), allow_non_root=True)
            path.chmod(0o600)
            rootd.load_config(str(path), allow_non_root=True)
            with self.assertRaises(rootd.ConfigError):     # not owned by root
                rootd.load_config(str(path), allow_non_root=False)

    def test_config_requires_totp_secret(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config"
            path.write_text("bot_token = x\ntelegram_user_id = 1\nallowed_uids = 1\n")
            path.chmod(0o600)
            with self.assertRaises(rootd.ConfigError):
                rootd.load_config(str(path), allow_non_root=True)

    def test_serve_refuses_without_root_or_flag(self):
        if os.geteuid() == 0:
            self.skipTest("running as root")
        r = subprocess.run([sys.executable, str(DAEMON), "serve", "--config", "/nonexistent"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 64)
        self.assertIn("must run as root", r.stderr)

    def test_command_display(self):
        self.assertEqual(rootd.command_display(["apt-get", "install", "a b"]),
                         ("apt-get install 'a b'", None))
        self.assertEqual(rootd.command_display(["sh", "-c", "echo hi", "x", "y z"]),
                         ("sh -c SCRIPT x 'y z'", "echo hi"))
        self.assertEqual(rootd.command_display(["/usrsh", "-c", "x"])[1], None)
        # Hidden characters can't hide: bash $'...' escapes, unambiguous.
        self.assertEqual(rootd.quote_arg("a\u202eb\nc'\\"), "$'a\\u202eb\\nc\\'\\\\'")
        self.assertEqual(rootd.visible("x\u200by\nz"), "x⟦U+200B⟧y⟦U+000A⟧z")
        self.assertEqual(rootd.visible("x\ny\tz", multiline=True), "x\ny\tz")
        self.assertEqual(rootd.visible("caf\u00e9 \u00a0"), "café ⟦U+00A0⟧")
        # Variation selectors change how the previous character looks; a written-out
        # marker must not pass for an escaped character.
        self.assertEqual(rootd.visible("a\ufe0fb\U000e0100"), "a⟦U+FE0F⟧b⟦U+E0100⟧")
        self.assertEqual(rootd.visible("⟦U+200B⟧"), "⟦U+27E6⟧U+200B⟧")
        self.assertTrue(rootd.quote_arg("x⟦y").startswith("$'"))

    def test_log_fields_are_escaped_and_capped(self):
        self.assertEqual(rootd.log_escape("a\tb\x1b[31m"), "a\\tb\\x1b[31m")
        long = "x" * 5000
        capped = rootd.log_cap(long)
        self.assertLess(len(capped), 2100)
        self.assertIn("[cut: 5000 characters, sha256 ", capped)

    def test_config_owner_checked_for_root_even_with_test_flag(self):
        if os.geteuid() == 0:
            self.skipTest("running as root")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config"
            path.write_text("bot_token = x\ntelegram_user_id = 1\nallowed_uids = 1\ntotp = off\n")
            path.chmod(0o600)
            real = os.geteuid
            rootd.os.geteuid = lambda: 0
            try:
                with self.assertRaises(rootd.ConfigError):
                    rootd.load_config(str(path), allow_non_root=True)
            finally:
                rootd.os.geteuid = real

    def test_config_symlink_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config"
            path.write_text("bot_token = x\ntelegram_user_id = 1\nallowed_uids = 1\ntotp = off\n")
            path.chmod(0o600)
            (Path(d) / "link").symlink_to(path)
            with self.assertRaises(rootd.ConfigError):
                rootd.load_config(str(Path(d) / "link"), allow_non_root=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)

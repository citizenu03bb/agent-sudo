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
                    params = {"raw": body.decode("utf-8", "replace")}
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

    def press(self, msg, action, user=USER_ID, nonce=None):
        data = next(b["callback_data"] for b in msg["reply_markup"]["inline_keyboard"][0]
                    if b["callback_data"].endswith(":" + action))
        if nonce is not None:
            rid, _, rest = data.partition(":")
            data = f"{rid}:{nonce}:{action}"
        self.push({"callback_query": {"id": "cq", "from": {"id": user}, "data": data}})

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
               "state_dir": self.tmp / "state", "totp": self.totp, "poll_timeout": 1,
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
        self.assertIn(f"Directory: {self.work}", msg["text"])
        self.assertIn("echo OUT$((6*7))", msg["text"])
        self.tg.press(msg, "a")
        rc, out, err = self.finish(p)
        self.assertEqual(rc, 3)
        self.assertEqual(out.splitlines(), ["OUT42", str(self.work), rootd.ROOT_PATH])
        self.assertIn("ERR", err)
        self.tg.wait_call("editMessageText", lambda q: "Ran: exit 3" in q["text"])
        self.assertNotIn("OUT42", self.tg.all_text(), "command output must never reach Telegram")
        row = self.log_rows()[-1]
        self.assertEqual(len(row), 12)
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

    def test_binary_stdin_shows_size_and_hash_only(self):
        p = self.client("true", stdin=b"\x00\x01\xff")
        msg = self.tg.request_message()
        self.assertIn("binary, 3 bytes, sha256", msg["text"])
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
        self.assertEqual(len(rows), 1)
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
        self.tg.wait_call("sendMessage", lambda q: "force_reply" in q.get("reply_markup", {}),
                          skip=prompt_skip)
        for code in codes:
            self.tg.say(code)

    def test_tap_alone_is_not_enough(self):
        p = self.client("true", timeout=2)
        msg = self.tg.request_message()
        self.tg.press(msg, "a")
        self.tg.wait_call("editMessageText", lambda q: "reply with your 6-digit code" in q["text"])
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

    def setup_proc(self, *extra):
        env = {k: v for k, v in os.environ.items() if k != "SUDO_UID"}
        env["PATH"] = "/usr/bin:/bin"          # keep qrencode output predictable either way
        return subprocess.Popen(
            [sys.executable, str(DAEMON), "setup", "--config", str(self.cfg), "--allow-non-root",
             "--api-base", self.tg.url, "--wait", "5", *extra],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)

    def start_from(self, user=USER_ID):
        self.tg.push({"message": {"message_id": 1, "from": {"id": user, "first_name": "Test"},
                                  "chat": {"id": user, "type": "private"}, "text": "/start"}})

    def run_until_uri(self, p, answers):
        p.stdin.write(answers)
        p.stdin.flush()
        for line in p.stdout:
            if "otpauth://" in line:
                return line[line.index("otpauth://"):].strip()
        self.fail("no otpauth URI; stderr: " + p.stderr.read())

    def test_setup_with_totp_writes_a_working_config(self):
        self.start_from()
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
        self.start_from()
        p = self.setup_proc()
        self.run_until_uri(p, f"{TOKEN}\ny\n")
        _, err = p.communicate("000000\n111111\n222222\n", timeout=15)
        self.assertEqual(p.returncode, 1)
        self.assertIn("nothing written", err)
        self.assertFalse(self.cfg.exists())

    def test_not_confirmed_writes_nothing(self):
        self.start_from()
        p = self.setup_proc()
        _, err = p.communicate(f"{TOKEN}\nn\n", timeout=15)
        self.assertEqual(p.returncode, 1)
        self.assertIn("not confirmed", err)
        self.assertFalse(self.cfg.exists())

    def test_no_totp(self):
        self.start_from()
        p = self.setup_proc("--no-totp", "--uid", "4321")
        out, err = p.communicate(f"{TOKEN}\ny\n", timeout=15)
        self.assertEqual(p.returncode, 0, out + err)
        cfg = rootd.load_config(str(self.cfg), allow_non_root=True)
        self.assertEqual((cfg["totp"], cfg["allowed_uids"]), ("off", {4321}))

    def test_no_start_message(self):
        p = self.setup_proc("--wait", "1")
        _, err = p.communicate(f"{TOKEN}\n", timeout=15)
        self.assertEqual(p.returncode, 1)
        self.assertIn("no /start arrived", err)

    def test_bad_token_and_existing_config(self):
        p = self.setup_proc()
        _, err = p.communicate("not a token\n", timeout=15)
        self.assertEqual(p.returncode, 1)
        self.assertIn("does not look like a bot token", err)
        self.cfg.parent.mkdir(parents=True)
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
        (self.stage / "etc/agent-sudo-rootd").mkdir(parents=True)
        (self.stage / "etc/agent-sudo-rootd/config").write_text("secret")
        r = self.installer("--uninstall-rootd")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(daemon.exists())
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
        self.assertEqual(rootd.command_display(["apt-get", "install", "a b"]), "apt-get install 'a b'")
        self.assertIn("script:\necho hi", rootd.command_display(["sh", "-c", "echo hi"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)

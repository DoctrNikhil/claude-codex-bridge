"""Offline regression checks; do not contact or modify the installed app."""
import argparse
from contextlib import closing, redirect_stdout
import io
import itertools
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "skills" / "agent-bridge" / "scripts"))
import antigravity as bridge

ID = "11111111-2222-3333-4444-555555555555"


def uint(value):
    out = bytearray()
    while value >= 128:
        out.append((value & 127) | 128)
        value >>= 7
    return bytes(out) + bytes([value])


def field(number, content):
    return uint(number * 8 + 2) + uint(len(content)) + content


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        (self.root / "conversations").mkdir()
        self.path = self.root / "conversations" / (ID + ".db")
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, metadata BLOB, step_payload BLOB, step_format INTEGER)")
            user = field(19, field(2, "first line\ncafé ✓".encode()))
            thought_only = field(20, field(3, b"private reasoning"))
            reply = field(20, field(1, b"PONG") + field(3, b"private reasoning"))
            conn.executemany("INSERT INTO steps VALUES (?,?,?,?,?,?)", [
                (0, 14, 3, b"", user, 0),
                (1, 15, 3, b"", thought_only, 0),
                (2, 132, 3, b"", b"not a message", 0),
                (3, 15, 3, b"", reply, 0)])
            conn.commit()
        self.store = bridge.Store(self.root)
        with closing(sqlite3.connect(self.root / "conversation_summaries.db")) as conn:
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, step_count INTEGER, last_modified_time TEXT, status TEXT, not_fully_idle INTEGER, killed INTEGER, workspace_uris TEXT)")
            conn.execute("INSERT INTO conversation_summaries VALUES (?, 'Synthetic test', '', 4, '2000-01-01', 'CASCADE_RUN_STATUS_IDLE', 0, 0, '')", (ID,))
            conn.commit()

    def tearDown(self):
        self.tmp.cleanup()

    def test_unicode_cursor_and_reasoning_exclusion(self):
        messages = self.store.messages(ID)
        self.assertEqual([(m["index"], m["role"], m["text"]) for m in messages],
                         [(0, "user", "first line\ncafé ✓"), (3, "assistant", "PONG")])
        self.assertEqual([m["index"] for m in self.store.messages(ID, after=0)], [3])
        self.assertEqual(self.store.max_index(ID), 3)

    def test_readonly_connection_and_path_validation(self):
        with closing(bridge.readonly(self.path)) as conn:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM steps")
        with self.assertRaises(bridge.BridgeError):
            self.store.path("../../some-file")
        with self.assertRaises(bridge.BridgeError):
            list(bridge.fields(b"\x0a\x10short"))

    def test_draft_is_preserved_without_typing_or_navigation(self):
        app = object.__new__(bridge.App)
        from unittest.mock import Mock
        app.cdp = Mock()
        app.state = lambda: {"draft": "user's existing unsent work"}
        with self.assertRaisesRegex(bridge.BridgeError, "unsent draft"):
            app.prepare(ID, float("inf"))
        self.assertEqual(app.cdp.call.call_count, 1)  # focus emulation only
        app.cdp.evaluate.assert_not_called()

    def test_busy_target_never_opens_ui(self):
        args = argparse.Namespace(message="harmless", thread=ID)
        with patch.object(self.store, "summaries", return_value=[{"conversation_id": ID}]), \
             patch.object(self.store, "idle", return_value=False), \
             patch.object(bridge, "App") as app:
            with self.assertRaisesRegex(bridge.BridgeError, "busy"):
                bridge.send_locked(args, self.store)
            app.assert_not_called()

    def test_two_sends_cannot_share_ui(self):
        with bridge.SendLock(self.root):
            with self.assertRaisesRegex(bridge.BridgeError, "Another bridge send"):
                with bridge.SendLock(self.root):
                    self.fail("concurrent UI lock was granted")
        with bridge.SendLock(self.root):
            pass  # lock released after the first owner exits

    def args(self, **kw):
        values = dict(data_dir=self.root, profile_dir=self.root, port=None, target=None,
                      cmd="read", thread=ID, after=None, last=10, all=False, only=None, max_chars=0)
        values.update(kw)
        return argparse.Namespace(**values)

    def test_shared_read_returns_peer_thread_and_filtered_text(self):
        out = io.StringIO()
        with redirect_stdout(out):
            result = bridge.dispatch(self.args(only="assistant", after=0))
        message = json.loads(out.getvalue())
        self.assertEqual(result, 0)
        self.assertEqual((message["peer"], message["thread"], message["text"]), ("antigravity", ID, "PONG"))

    def test_shared_dry_run_never_connects_or_changes_ui(self):
        out = io.StringIO()
        args = self.args(cmd="send", message="multi\nline", timeout=5, via="auto", extra=[], dry_run=True)
        with patch.object(bridge, "App") as app, redirect_stdout(out):
            self.assertEqual(bridge.dispatch(args), 0)
            app.assert_not_called()
        self.assertTrue(json.loads(out.getvalue())["dry_run"])

    def test_shared_send_waits_by_default(self):
        args = self.args(cmd="send", message="harmless", timeout=5, via="auto", extra=[], dry_run=False, no_wait=False)
        with patch.object(bridge, "send") as send:
            self.assertEqual(bridge.dispatch(args), 0)
            self.assertTrue(send.call_args[0][0].wait)
        args.no_wait = True
        with patch.object(bridge, "send") as send:
            self.assertEqual(bridge.dispatch(args), 0)
            self.assertFalse(send.call_args[0][0].wait)

    def test_remote_debugging_endpoints_are_rejected(self):
        from cdp import local_url
        for endpoint in ("ws://example.com/devtools/page/test", "file:///tmp/test", "ws://user@localhost/test"):
            with self.subTest(endpoint=endpoint), self.assertRaises(bridge.BridgeError):
                local_url(endpoint)

    def test_return_path_replays_cursor_and_finishes_without_ui_or_cli(self):
        args = self.args(after=0, from_start=False, only="assistant", until_reply=True,
                         timeout=5, poll=0.01, include_bridge=False)
        out = io.StringIO()
        with patch.object(bridge, "App") as app, \
             patch.object(bridge.time, "monotonic", side_effect=itertools.count(0, 0.2)), \
             patch.object(bridge.time, "sleep"), redirect_stdout(out):
            bridge.listen(args, self.store)
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([e["event"] for e in events], ["listening", "message", "turn_complete"])
        self.assertEqual((events[1]["text"], events[2]["index"], events[2]["reply"]), ("PONG", 3, "PONG"))
        app.assert_not_called()

    def test_prepare_new_accepts_navigation_to_new_uuid(self):
        app = object.__new__(bridge.App)
        from unittest.mock import Mock
        app.cdp = Mock()
        app.cdp.evaluate.return_value = True
        states = iter([
            {"url": f"http://127.0.0.1:9000/c/{ID}", "draft": "", "input": True, "stop": False},
            {"url": "http://127.0.0.1:9000/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
             "draft": "", "input": True, "stop": False},
        ])
        app.state = lambda: next(states)
        app.prepare("new", float("inf"))
        js = app.cdp.evaluate.call_args[0][0]
        self.assertIn("new-conversation-button", js)
        self.assertIn("New Conversation", js)

    def test_submit_accepts_normalized_whitespace_when_send_enabled(self):
        app = object.__new__(bridge.App)
        from unittest.mock import Mock
        app.cdp = Mock()
        app.cdp.evaluate.return_value = True
        states = iter([
            {"draft": "", "input": True, "stop": False, "send": False},
            {"draft": "line1 line2", "input": True, "stop": False, "send": True},
            {"draft": "line1 line2", "input": True, "stop": False, "send": True},
        ])
        app.state = lambda: next(states)
        app.submit("line1\n\nline2")

    def test_wait_reply_exits_when_busy_turn_returns_idle_without_text(self):
        out = io.StringIO()
        idle_seq = iter([False, True, True, True, True, True])
        with patch.object(self.store, "idle", side_effect=lambda _: next(idle_seq)), \
             patch.object(bridge.time, "monotonic", side_effect=itertools.count(0, 0.5)), \
             patch.object(bridge.time, "sleep"), redirect_stdout(out):
            bridge.wait_reply(self.store, ID, 3, 20, 0.1)
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(events[-1]["event"], "turn_complete")
        self.assertEqual(events[-1]["reply"], "")
        self.assertIn("without a visible assistant reply", events[-1]["note"])

    def test_pick_page_matches_by_url_or_workspace(self):
        p1 = {"id": "p1", "title": "alpha - Antigravity", "url": "http://127.0.0.1:1/"}
        p2 = {"id": "p2", "title": "beta - Antigravity", "url": f"http://127.0.0.1:1/c/{ID}"}
        self.assertEqual(bridge._pick_page([p1, p2], ident=ID)["id"], "p2")
        p2_plain = {"id": "p2", "title": "myproj - Antigravity", "url": "http://127.0.0.1:1/"}
        self.assertEqual(bridge._pick_page([p1, p2_plain], workspace_uris="file:///D:/work/myproj")["id"], "p2")

    def test_cdp_handshake_rejects_wrong_case_accept_and_extracts_exception_desc(self):
        import base64
        import hashlib
        from cdp import CDP, BridgeError

        captured = {}

        class FakeSock:
            def __init__(self):
                self.sent = bytearray()
                self.chunks = []

            def sendall(self, data):
                self.sent.extend(data)
                if not self.chunks:
                    for ln in data.decode().split("\r\n"):
                        if ln.lower().startswith("sec-websocket-key:"):
                            k = ln.split(":", 1)[1].strip()
                            acc = base64.b64encode(
                                hashlib.sha1((k + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                            ).decode()
                            captured["accept"] = acc
                            self.chunks.append(
                                f"HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: {acc.swapcase()}\r\n\r\n".encode()
                            )

            def recv(self, _):
                return self.chunks.pop(0) if self.chunks else b""

            def close(self):
                captured["closed"] = True

        with patch("cdp.socket.create_connection", return_value=FakeSock()):
            with self.assertRaisesRegex(BridgeError, "rejected"):
                CDP("ws://127.0.0.1:9222/devtools/page/1")
        self.assertTrue(captured.get("closed"))

        cdp_obj = object.__new__(CDP)
        cdp_obj.call = lambda m, p: {"exceptionDetails": {"text": "Uncaught", "exception": {"description": "TypeError: boom"}}}
        with self.assertRaisesRegex(BridgeError, "TypeError: boom"):
            cdp_obj.evaluate("bad()")

    def test_sidecar_relay_end_to_end_without_remote_debugging_port(self):
        import os
        import threading
        import antigravity_sidecar as sidecar

        relay_file = self.root / "antigravity-relay.json"
        fake_ls = self.root / "language_server.exe"
        fake_ls.write_text("stub", encoding="utf-8")
        srv = sidecar.RelayServer(("127.0.0.1", 0), "secret-tok", str(fake_ls))
        port = srv.server_address[1]
        sidecar.write_relay_info(relay_file, port, "secret-tok", str(fake_ls))
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            with patch.dict(os.environ, {
                "AGENT_BRIDGE_HOME": str(self.root),
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:59999",
                "ANTIGRAVITY_CSRF_TOKEN": "mem-only-csrf",
            }):
                # Token must never be written to relay file
                self.assertNotIn("mem-only-csrf", relay_file.read_text(encoding="utf-8"))
                relay = bridge.discover_sidecar(relay_file)
                self.assertEqual(relay["port"], port)

                # Doctor passes READY with sidecar even when CDP DevToolsActivePort is missing
                out = io.StringIO()
                err = io.StringIO()
                from contextlib import redirect_stderr
                with redirect_stdout(out), redirect_stderr(err):
                    rc = bridge.dispatch(self.args(cmd="doctor"))
                doc = json.loads(out.getvalue())
                self.assertEqual(rc, 0)
                self.assertTrue(doc["ready"])
                self.assertTrue(doc["sidecar_ready"])
                self.assertEqual(doc["route"], "sidecar-agentapi+sqlite")

                # send_locked routes through sidecar without opening App/CDP
                new_cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
                def fake_run_agentapi(ls_bin, thread, prompt, *, model=None, title=None, timeout=30.0):
                    # Commit synthetic user step and assistant idle reply in new DB
                    with closing(sqlite3.connect(self.root / "conversations" / f"{new_cid}.db")) as conn:
                        conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, metadata BLOB, step_payload BLOB, step_format INTEGER)")
                        conn.execute("INSERT INTO steps VALUES (0, 14, 3, ?, ?, 0)", (b"", field(19, field(2, prompt.encode()))))
                        conn.execute("INSERT INTO steps VALUES (1, 15, 3, ?, ?, 0)", (b"", field(20, field(1, b"SIDECAR_PONG"))))
                        conn.commit()
                    with closing(sqlite3.connect(self.root / "conversation_summaries.db")) as conn:
                        conn.execute("INSERT INTO conversation_summaries VALUES (?, 'Sidecar', '', 2, '2026-01-01', 'CASCADE_RUN_STATUS_IDLE', 0, 0, '')", (new_cid,))
                        conn.commit()
                    return {"ok": True, "conversation_id": new_cid, "route": "sidecar-agentapi"}

                send_out = io.StringIO()
                args = self.args(cmd="send", thread="new", message="ping via sidecar", timeout=5,
                                 via="auto", extra=[], dry_run=False, no_wait=False, model="flash_lite", window=None)
                with patch.object(sidecar, "run_agentapi", side_effect=fake_run_agentapi), \
                     patch.object(bridge, "App") as app, \
                     patch.object(bridge.time, "monotonic", side_effect=itertools.count(0, 0.3)), \
                     patch.object(bridge.time, "sleep"), \
                     redirect_stdout(send_out):
                    rc2 = bridge.dispatch(args)
                self.assertEqual(rc2, 0)
                app.assert_not_called()
                evs = [json.loads(ln) for ln in send_out.getvalue().splitlines()]
                self.assertEqual(evs[0]["via"], "sidecar-agentapi")
                self.assertEqual(evs[-1]["event"], "turn_complete")
                self.assertEqual(evs[-1]["reply"], "SIDECAR_PONG")
                self.assertEqual(evs[-1]["via"], "sidecar-agentapi")
        finally:
            srv.shutdown()
            srv.server_close()
            sidecar.remove_relay_info(relay_file, os.getpid())
        self.assertFalse(relay_file.exists())


if __name__ == "__main__":
    unittest.main()

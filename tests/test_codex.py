"""Guard the existing Codex CLI contract without contacting a live session."""
import argparse
from contextlib import redirect_stdout
import io
import json
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "skills" / "agent-bridge" / "scripts"))
import bridge


class CodexTests(unittest.TestCase):
    def test_visible_final_and_commentary_messages_keep_their_phases(self):
        for phase in ("commentary", "final_answer"):
            line = json.dumps({"type": "response_item", "timestamp": "2000-01-01", "payload": {
                "type": "message", "role": "assistant", "phase": phase,
                "content": [{"type": "output_text", "text": "synthetic reply"}]}})
            result = bridge.parse_line("codex", line)
            self.assertEqual(result["text"], "synthetic reply")
            self.assertEqual(bridge.is_final(result), phase == "final_answer")

    def test_codex_send_still_tags_and_uses_existing_delivery_function(self):
        args = argparse.Namespace(peer="codex", thread="synthetic-thread", message="hello",
                                  dry_run=False, via="auto", no_wait=False)
        out = io.StringIO()
        with patch.object(bridge, "resolve_thread", return_value=("synthetic-thread", "synthetic.log")), \
             patch.object(bridge, "find_cli", return_value="codex"), \
             patch.object(bridge, "read_messages", return_value=[]), \
             patch.object(bridge, "session_cwd", return_value=None), \
             patch.object(bridge, "send_codex", return_value=("queue", "PONG")) as send, \
             redirect_stdout(out):
            bridge.cmd_send(args)
        self.assertTrue(send.call_args[0][4].startswith("[agent-bridge] from claude (msg "))
        result = json.loads(out.getvalue())
        self.assertEqual((result["thread"], result["sent"], result["via"], result["reply"]),
                         ("synthetic-thread", True, "queue", "PONG"))

    def test_existing_codex_parser_defaults_and_routing_are_unchanged(self):
        with patch.object(sys, "argv", ["bridge.py", "send", "--peer", "codex", "--thread", "test", "hello"]), \
             patch.object(bridge, "cmd_send") as send:
            bridge.main()
        args = send.call_args[0][0]
        self.assertEqual((args.timeout, args.interval, args.via, args.no_wait, args.extra),
                         (600, 1.0, "auto", False, []))

    def test_antigravity_is_dispatched_from_the_same_entry_point(self):
        import antigravity
        with patch.object(sys, "argv", ["bridge.py", "doctor", "--peer", "antigravity"]), \
             patch.object(antigravity, "dispatch", return_value=0) as dispatch, \
             self.assertRaises(SystemExit) as result:
            bridge.main()
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(dispatch.call_args[0][0].cmd, "doctor")

    def test_read_last_zero_returns_empty_and_filters_only(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            log = pathlib.Path(tmp) / "rollout.jsonl"
            lines = [
                json.dumps({"type": "response_item", "payload": {
                    "type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}}),
                json.dumps({"type": "response_item", "payload": {
                    "type": "message", "role": "assistant", "phase": "final_answer",
                    "content": [{"type": "output_text", "text": "hello"}]}}),
            ]
            log.write_text("\n".join(lines) + "\n", encoding="utf-8")
            out = io.StringIO()
            args = argparse.Namespace(peer="codex", thread="t1", last=0, all=False, max_chars=0, only=None, after=None)
            with patch.object(bridge, "resolve_thread", return_value=("t1", str(log))), redirect_stdout(out):
                bridge.cmd_read(args)
            self.assertEqual(out.getvalue(), "")

            out2 = io.StringIO()
            args2 = argparse.Namespace(peer="codex", thread="t1", last=10, all=False, max_chars=0, only="assistant", after=None)
            with patch.object(bridge, "resolve_thread", return_value=("t1", str(log))), redirect_stdout(out2):
                bridge.cmd_read(args2)
            rows = [json.loads(x) for x in out2.getvalue().splitlines()]
            self.assertEqual([(r["role"], r["text"], r["peer"]) for r in rows], [("assistant", "hello", "codex")])

    def test_send_codex_falls_back_to_task_complete_last_agent_message(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            log = pathlib.Path(tmp) / "rollout.jsonl"
            log.write_text("", encoding="utf-8")
            args = argparse.Namespace(peer="codex", thread="t1", via="queue", no_wait=False,
                                      timeout=5, interval=0.01, extra=[])
            tail_events = [
                {"role": "user", "text": "[agent-bridge] (msg abc123): ping", "phase": ""},
                {"event": "turn_complete", "text": "PONG_FROM_TASK_COMPLETE"},
            ]
            fake_proc = argparse.Namespace(returncode=0, stdout="", stderr="")
            with patch.object(bridge, "run", return_value=fake_proc), \
                 patch.object(bridge, "tail", return_value=iter(tail_events)):
                via, reply = bridge.send_codex(args, "t1", str(log), "codex", "msg", "abc123", tmp)
            self.assertEqual((via, reply), ("queue", "PONG_FROM_TASK_COMPLETE"))


if __name__ == "__main__":
    unittest.main()

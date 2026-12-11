"""Offline tests for Antigravity <-> Claude hooks, nudging, and installer."""
import argparse
from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "agent-bridge" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import bridge
import claude_nudge

SID = "11111111-2222-3333-4444-555555555555"


class ClaudeNudgeAndHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.claude_dir = self.root / ".claude"
        self.bridge_dir = self.root / ".agent-bridge"
        self.proj = self.claude_dir / "projects" / "demo"
        self.proj.mkdir(parents=True)
        self.log = self.proj / f"{SID}.jsonl"
        self.log.write_text(json.dumps({"cwd": str(self.root)}) + "\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_hook_drains_inbox_and_blocks_stop_with_streak_cap(self):
        with patch.dict(os.environ, {"AGENT_BRIDGE_HOME": str(self.bridge_dir)}):
            path = bridge.send_inbox("claude", SID, "First nudge", "n1", sender="antigravity")
        self.assertTrue(pathlib.Path(path).is_file())

        payload = json.dumps({
            "session_id": SID,
            "hook_event_name": "UserPromptSubmit",
            "transcript_path": str(self.log),
        })
        resp = claude_nudge.handle_hook(payload, self.bridge_dir)
        self.assertEqual(resp["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("First nudge", resp["hookSpecificOutput"]["additionalContext"])
        self.assertIn("From antigravity", resp["hookSpecificOutput"]["additionalContext"])
        self.assertFalse(pathlib.Path(path).exists())
        self.assertTrue((self.bridge_dir / "inbox" / "claude" / SID / ".ack-n1").is_file())

        # Empty inbox emits nothing
        self.assertIsNone(claude_nudge.handle_hook(payload, self.bridge_dir))

        # Stop hook blocks up to MAX_STOP_STREAK times when stop_hook_active=True
        for i in range(claude_nudge.MAX_STOP_STREAK):
            with patch.dict(os.environ, {"AGENT_BRIDGE_HOME": str(self.bridge_dir)}):
                bridge.send_inbox("claude", SID, f"Stop nudge {i}", f"s{i}", sender="antigravity")
            stop_payload = json.dumps({
                "session_id": SID,
                "hook_event_name": "Stop",
                "stop_hook_active": True,
            })
            r = claude_nudge.handle_hook(stop_payload, self.bridge_dir)
            self.assertEqual(r["decision"], "block")

        with patch.dict(os.environ, {"AGENT_BRIDGE_HOME": str(self.bridge_dir)}):
            extra_path = bridge.send_inbox("claude", SID, "Capped nudge", "scap", sender="antigravity")
        self.assertIsNone(claude_nudge.handle_hook(
            json.dumps({"session_id": SID, "hook_event_name": "Stop", "stop_hook_active": True}),
            self.bridge_dir,
        ))
        self.assertTrue(pathlib.Path(extra_path).is_file())

    def test_hook_rejects_unsafe_session_id(self):
        bad = json.dumps({"session_id": "../../etc", "hook_event_name": "UserPromptSubmit"})
        self.assertIsNone(claude_nudge.handle_hook(bad, self.bridge_dir))

    def test_send_claude_headless_idle_uses_model_and_parses_json_reply(self):
        out = io.StringIO()
        fake_res = argparse.Namespace(
            returncode=0,
            stdout=json.dumps({"type": "result", "is_error": False, "result": "PONG_HAIKU"}),
            stderr="",
        )
        args = argparse.Namespace(
            peer="claude", thread=SID, message="Reply PONG", dry_run=False, via="auto",
            no_wait=False, timeout=30, interval=0.1, extra=[], sender="antigravity",
            model="haiku", window=None,
        )
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude_dir), "AGENT_BRIDGE_HOME": str(self.bridge_dir)}), \
             patch.object(bridge, "find_cli", return_value="claude"), \
             patch.object(claude_nudge, "find_active_session", return_value=None), \
             patch.object(bridge, "run", return_value=fake_res) as run_mock, \
             redirect_stdout(out):
            bridge.cmd_send(args)
        cmd = run_mock.call_args[0][0]
        self.assertIn("--model", cmd)
        self.assertIn("haiku", cmd)
        self.assertIn("--output-format", cmd)
        self.assertIn("json", cmd)
        self.assertIn("from antigravity", run_mock.call_args[0][1])
        res = json.loads(out.getvalue())
        self.assertEqual((res["sent"], res["via"], res["reply"], res["peer"]), (True, "print", "PONG_HAIKU", "claude"))

    def test_send_claude_live_session_nudges_without_listen_mode(self):
        out = io.StringIO()
        args = argparse.Namespace(
            peer="claude", thread=SID, message="Wake up", dry_run=False, via="auto",
            no_wait=False, timeout=30, interval=0.05, extra=[], sender="antigravity",
            model=None, window=None,
        )
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude_dir), "AGENT_BRIDGE_HOME": str(self.bridge_dir)}), \
             patch.object(bridge, "find_cli", return_value="claude"), \
             patch.object(claude_nudge, "find_active_session", return_value={"pid": 4242, "sessionId": SID, "status": "idle"}), \
             patch.object(claude_nudge, "is_session_busy", return_value=False), \
             patch.object(claude_nudge, "nudge_session", return_value=(True, "console")) as nudge_mock, \
             patch.object(bridge, "_wait_claude_log_reply", return_value="WOKE_UP"), \
             redirect_stdout(out):
            bridge.cmd_send(args)
        nudge_mock.assert_called_once()
        res = json.loads(out.getvalue())
        self.assertEqual((res["sent"], res["via"], res["reply"]), (True, "nudge:console", "WOKE_UP"))

    def test_send_claude_busy_session_uses_hook_pickup(self):
        out = io.StringIO()
        args = argparse.Namespace(
            peer="claude", thread=SID, message="Mid turn", dry_run=False, via="auto",
            no_wait=False, timeout=30, interval=0.05, extra=[], sender="antigravity",
            model=None, window=None,
        )

        def fake_send_inbox(peer, tid, body, nonce, sender=None):
            # Simulate hook immediately consuming the file before grace check finishes
            d = self.bridge_dir / "inbox" / peer / tid
            d.mkdir(parents=True, exist_ok=True)
            f = d / f"20260101T000000-{nonce}.json"
            (d / f".ack-{nonce}").write_text(json.dumps({"offset": 0, "event": "PostToolUse"}), encoding="utf-8")
            return str(f)

        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude_dir), "AGENT_BRIDGE_HOME": str(self.bridge_dir)}), \
             patch.object(bridge, "find_cli", return_value="claude"), \
             patch.object(claude_nudge, "find_active_session", return_value={"pid": 4242, "sessionId": SID, "status": "working"}), \
             patch.object(claude_nudge, "has_hooks_installed", return_value=True), \
             patch.object(claude_nudge, "is_session_busy", return_value=True), \
             patch.object(bridge, "send_inbox", side_effect=fake_send_inbox), \
             patch.object(bridge, "_wait_claude_log_reply", return_value="HOOK_REPLY"), \
             redirect_stdout(out):
            bridge.cmd_send(args)
        res = json.loads(out.getvalue())
        self.assertEqual((res["sent"], res["via"], res["reply"]), (True, "hook", "HOOK_REPLY"))

    def test_installer_merges_and_removes_hooks_preserving_user_settings(self):
        spec = importlib.util.spec_from_file_location("installer", ROOT / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)

        settings = self.claude_dir / "settings.json"
        settings.write_text(json.dumps({
            "model": "haiku",
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "echo user-custom-hook"}]}]
            },
        }), encoding="utf-8")
        bridge_script = self.claude_dir / "skills" / "agent-bridge" / "scripts" / "bridge.py"
        self.assertEqual(installer.configure_claude_hooks(settings, bridge_script), "installed")
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(data["model"], "haiku")
        self.assertEqual(len(data["hooks"]["Stop"]), 2)
        self.assertTrue(claude_nudge.has_hooks_installed(self.claude_dir))

        # Re-running is idempotent
        installer.configure_claude_hooks(settings, bridge_script)
        data2 = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(len(data2["hooks"]["Stop"]), 2)

        # Uninstall removes only agent-bridge hooks
        self.assertEqual(installer.configure_claude_hooks(settings, remove=True), "removed")
        data3 = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(len(data3["hooks"]["Stop"]), 1)
        self.assertEqual(data3["hooks"]["Stop"][0]["hooks"][0]["command"], "echo user-custom-hook")
        self.assertNotIn("UserPromptSubmit", data3["hooks"])

    def test_installer_configures_and_removes_antigravity_sidecar_preserving_config(self):
        spec = importlib.util.spec_from_file_location("installer", ROOT / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)

        gcfg = self.root / ".gemini" / "config"
        gcfg.mkdir(parents=True)
        (gcfg / "config.json").write_text(json.dumps({
            "sidecars": {"swarm/swarm_board": {"projectId": "p1"}},
            "userSettings": {"themeMode": "DARK"},
        }), encoding="utf-8")
        sc_script = self.root / "skills" / "agent-bridge" / "scripts" / "antigravity_sidecar.py"

        self.assertEqual(installer.configure_antigravity_sidecar(gcfg, sc_script), "installed")
        sc_json = json.loads((gcfg / "sidecars" / "agent-bridge" / "sidecar.json").read_text(encoding="utf-8"))
        self.assertIn(str(sc_script), sc_json["args"])
        cfg = json.loads((gcfg / "config.json").read_text(encoding="utf-8"))
        self.assertTrue(cfg["sidecars"]["agent-bridge"]["enabled"])
        self.assertEqual(cfg["sidecars"]["swarm/swarm_board"]["projectId"], "p1")
        self.assertEqual(cfg["userSettings"]["themeMode"], "DARK")

        self.assertEqual(installer.configure_antigravity_sidecar(gcfg, remove=True), "removed")
        self.assertFalse((gcfg / "sidecars" / "agent-bridge").exists())
        cfg2 = json.loads((gcfg / "config.json").read_text(encoding="utf-8"))
        self.assertNotIn("agent-bridge", cfg2["sidecars"])
        self.assertEqual(cfg2["sidecars"]["swarm/swarm_board"]["projectId"], "p1")


if __name__ == "__main__":
    unittest.main()

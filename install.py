#!/usr/bin/env python3
"""Install agent-bridge for Claude Code and/or Antigravity (~/.agents/skills).

    python3 install.py                 # install for Claude Code + inbox hooks (default)
    python3 install.py --antigravity   # install for Antigravity (~/.agents/skills)
    python3 install.py --all           # install for both Claude Code (with hooks) and Antigravity
    python3 install.py --uninstall     # remove installed skills and agent-bridge hooks
    python3 install.py --dest DIR      # copy into DIR/agent-bridge instead
    python3 install.py --no-hooks      # skip registering auto-delivery hooks in Claude settings.json

Pure Python 3.8+ standard library; Windows, macOS and Linux. Safe to re-run: it replaces the
installed copy with this one (that is also how you update). Skills directories used:
    Claude Code  $CLAUDE_CONFIG_DIR/skills  (default ~/.claude/skills)
    Antigravity  ~/.agents/skills           (shared with --antigravity / --codex / --all)
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

NAME = "agent-bridge"
HERE = Path(__file__).resolve().parent
SRC = HERE / "skills" / NAME
HOME = Path.home()
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop")

NEXT_STEPS = """
Next steps
  1. Start a NEW Claude Code / Antigravity session (restart or /clear) so it loads the skill & hooks.
  2. Test Claude -> Antigravity:
       bridge.py send --peer antigravity --thread new "Reply with the single word PONG."
  3. Test Antigravity -> Claude (headless or live window nudge, no manual listen needed):
       bridge.py send --peer claude --from antigravity --model haiku --thread <CLAUDE_ID> "Reply PONG."
  4. For Codex peer:
       bridge.py threads --peer codex --limit 3
       bridge.py send --peer codex --thread <CODEX_ID> "Reply with the single word PONG. No tools." """


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")


def _rmtree_ro(func, path, exc_info):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        raise exc_info[1]


def _rmtree(path: Path):
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=lambda fn, p, exc: _rmtree_ro(fn, p, (type(exc), exc, None)))
    else:
        shutil.rmtree(path, onerror=_rmtree_ro)


def _is_bridge_hook(entry) -> bool:
    if not isinstance(entry, dict):
        return False
    for h in entry.get("hooks") or []:
        if isinstance(h, dict):
            cmd = str(h.get("command") or "")
            if NAME in cmd and "hook" in cmd:
                return True
    return False


def _hook_command(bridge_path: Path) -> str:
    py = Path(sys.executable).as_posix()
    script = bridge_path.as_posix()
    return f'"{py}" -B "{script}" hook'


def configure_claude_hooks(settings_path: Path, bridge_path: Path = None, *, remove: bool = False) -> str:
    """Safely merge or remove agent-bridge hook entries in Claude settings.json."""
    if not settings_path.exists():
        if remove:
            return "absent"
        data = {}
    else:
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise RuntimeError(f"{settings_path} contains invalid JSON; refusing to overwrite: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"{settings_path} must be a JSON object")

    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
    elif not isinstance(hooks, dict):
        raise RuntimeError(f"{settings_path} 'hooks' field is not an object")

    changed = False
    for ev in HOOK_EVENTS:
        entries = hooks.get(ev)
        if not isinstance(entries, list):
            entries = []
        filtered = [e for e in entries if not _is_bridge_hook(e)]
        if len(filtered) != len(entries):
            changed = True
        if remove:
            if filtered:
                hooks[ev] = filtered
            elif ev in hooks:
                del hooks[ev]
                changed = True
        else:
            assert bridge_path is not None
            filtered.append({
                "hooks": [{"type": "command", "command": _hook_command(bridge_path) + f" --event {ev}", "timeout": 10}]
            })
            hooks[ev] = filtered
            changed = True

    if remove and not changed:
        return "absent"
    if hooks:
        data["hooks"] = hooks
    elif "hooks" in data:
        del data["hooks"]
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = settings_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(settings_path)
    return "removed" if remove else "installed"


def gemini_config_dir() -> Path:
    return Path(os.environ.get("ANTIGRAVITY_CONFIG_DIR") or HOME / ".gemini" / "config")


def configure_antigravity_sidecar(config_dir: Path, sidecar_script: Path = None, *, remove: bool = False) -> str:
    """Install/enable or remove the agent-bridge Antigravity sidecar (eliminates --remote-debugging-port)."""
    sidecar_dir = config_dir / "sidecars" / NAME
    sidecar_file = sidecar_dir / "sidecar.json"
    cfg_path = config_dir / "config.json"

    if remove:
        removed_any = False
        if sidecar_dir.exists():
            _rmtree(sidecar_dir)
            removed_any = True
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(cfg, dict) and isinstance(cfg.get("sidecars"), dict) and NAME in cfg["sidecars"]:
                    del cfg["sidecars"][NAME]
                    tmp = cfg_path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    tmp.replace(cfg_path)
                    removed_any = True
            except (OSError, ValueError):
                pass
        return "removed" if removed_any else "absent"

    assert sidecar_script is not None
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    sidecar_spec = {
        "display_name": "agent-bridge relay",
        "description": "Allows Claude Code to send messages to Antigravity without --remote-debugging-port",
        "command": sys.executable,
        "args": ["-B", str(sidecar_script)],
        "restart_policy": "on-failure",
    }
    tmp_sc = sidecar_file.with_suffix(".tmp")
    tmp_sc.write_text(json.dumps(sidecar_spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_sc.replace(sidecar_file)

    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise RuntimeError(f"{cfg_path} contains invalid JSON; refusing to overwrite: {exc}") from exc
        if not isinstance(cfg, dict):
            raise RuntimeError(f"{cfg_path} must be a JSON object")
    else:
        cfg = {}
    sidecars = cfg.get("sidecars")
    if sidecars is None:
        sidecars = {}
    elif not isinstance(sidecars, dict):
        raise RuntimeError(f"{cfg_path} 'sidecars' field is not an object")
    entry = sidecars.get(NAME)
    if not isinstance(entry, dict):
        entry = {}
    entry["enabled"] = True
    sidecars[NAME] = entry
    cfg["sidecars"] = sidecars
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_cfg = cfg_path.with_suffix(".tmp")
    tmp_cfg.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_cfg.replace(cfg_path)
    return "installed"


def targets(a):
    if a.dest:
        return [("custom", Path(a.dest).expanduser() / NAME)]
    out = []
    want_claude = a.claude or a.all or (not a.codex and not a.antigravity)
    want_agents = a.codex or a.antigravity or a.all
    if want_claude:
        out.append(("Claude Code", claude_dir() / "skills" / NAME))
    if want_agents:
        label = "Antigravity / Codex" if (a.antigravity or a.all) else "Codex (experimental)"
        out.append((label, HOME / ".agents" / "skills" / NAME))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--claude", action="store_true", help="install for Claude Code (default)")
    ap.add_argument("--antigravity", action="store_true", help="install into ~/.agents/skills for Antigravity")
    ap.add_argument("--codex", action="store_true", help="alias to install into ~/.agents/skills")
    ap.add_argument("--all", action="store_true", help="install for both Claude Code and Antigravity")
    ap.add_argument("--dest", help="install into this skills folder instead")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--no-hooks", action="store_true", help="skip registering auto-delivery hooks in Claude settings.json")
    ap.add_argument("--no-sidecar", action="store_true", help="skip registering the Antigravity sidecar relay")
    ap.add_argument("--no-check", action="store_true", help="skip the doctor check after installing")
    ap.add_argument("--peer", action="append", choices=["codex", "antigravity", "claude"],
                    help="limit post-install doctor check to specific peer(s)")
    a = ap.parse_args()

    if not a.uninstall and (not (SRC / "SKILL.md").is_file() or not (SRC / "scripts" / "bridge.py").is_file()):
        sys.exit(f"install.py: skill sources not found under {SRC}. Run it from a full copy of the repo.")

    settings_path = claude_dir() / "settings.json"
    done = []
    claude_dest = None
    for label, dest in targets(a):
        if a.uninstall:
            if dest.exists():
                _rmtree(dest)
                print(f"removed   {label}: {dest}")
            else:
                print(f"absent    {label}: {dest}")
            continue
        if dest.exists():
            _rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(SRC, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        print(f"installed {label}: {dest}")
        done.append((label, dest))
        if label == "Claude Code":
            claude_dest = dest

    if a.uninstall:
        if not a.dest and (a.claude or a.all or (not a.codex and not a.antigravity)):
            status = configure_claude_hooks(settings_path, remove=True)
            print(f"{status:9s} Claude hooks: {settings_path}")
        if not a.dest:
            sc_status = configure_antigravity_sidecar(gemini_config_dir(), remove=True)
            print(f"{sc_status:9s} Antigravity sidecar: {gemini_config_dir() / 'sidecars' / NAME}")
        return

    if not done:
        return

    if claude_dest is not None and not a.no_hooks:
        try:
            configure_claude_hooks(settings_path, claude_dest / "scripts" / "bridge.py")
            print(f"installed Claude hooks: {settings_path}")
        except RuntimeError as exc:
            print(f"warn      Claude hooks skipped ({exc})", file=sys.stderr)

    if not a.dest and not a.no_sidecar:
        sidecar_script = done[0][1] / "scripts" / "antigravity_sidecar.py"
        try:
            configure_antigravity_sidecar(gemini_config_dir(), sidecar_script)
            print(f"installed Antigravity sidecar: {gemini_config_dir() / 'sidecars' / NAME} (restart Antigravity once if needed)")
        except RuntimeError as exc:
            print(f"warn      Antigravity sidecar skipped ({exc})", file=sys.stderr)

    if not a.no_check:
        bridge = done[0][1] / "scripts" / "bridge.py"
        peers = a.peer or ("antigravity", "claude", "codex")
        for peer in peers:
            print(f"\nPrerequisite check (doctor --peer {peer}); only the peers you use need to be ready:", flush=True)
            r = subprocess.run([sys.executable, "-B", str(bridge), "doctor", "--peer", peer])
            print(f"    => {'READY' if r.returncode == 0 else 'NOT READY (see check output above)'}")
    print(NEXT_STEPS)


if __name__ == "__main__":
    main()

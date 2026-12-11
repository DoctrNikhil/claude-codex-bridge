#!/usr/bin/env python3
"""Antigravity sidecar relay for agent-bridge (zero-debug-port sending).

Launched automatically by Antigravity via ~/.gemini/config/sidecars/agent-bridge/sidecar.json.
Antigravity injects ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN into this sidecar's
environment, enabling `language_server agentapi` (`new-conversation` and `send-message --as-user`)
without requiring `--remote-debugging-port=0` on the Electron app.

Security:
- Listens strictly on 127.0.0.1:<ephemeral_port>.
- Requires a per-instance random bearer token written to ~/.agent-bridge/antigravity-relay.json.
- Never persists ANTIGRAVITY_CSRF_TOKEN or ANTIGRAVITY_LS_ADDRESS to disk.
"""
import argparse
import atexit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def bridge_home() -> Path:
    return Path(os.environ.get("AGENT_BRIDGE_HOME") or Path.home() / ".agent-bridge")


def relay_file_path() -> Path:
    return bridge_home() / "antigravity-relay.json"


def find_language_server(explicit: str = None):
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    env_bin = os.environ.get("ANTIGRAVITY_LANGUAGE_SERVER")
    if env_bin:
        candidates.append(Path(env_bin))
    w = shutil.which("language_server")
    if w:
        candidates.append(Path(w))
    home = Path.home()
    if os.name == "nt":
        la = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
        pf = Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
        candidates += [
            la / "Programs" / "antigravity" / "resources" / "bin" / "language_server.exe",
            la / "Programs" / "Antigravity" / "resources" / "bin" / "language_server.exe",
            pf / "Antigravity" / "resources" / "bin" / "language_server.exe",
        ]
    elif sys.platform == "darwin":
        candidates += [
            Path("/Applications/Antigravity.app/Contents/Resources/bin/language_server"),
            home / "Applications" / "Antigravity.app" / "Contents" / "Resources" / "bin" / "language_server",
        ]
    else:
        candidates += [
            Path("/opt/antigravity/resources/bin/language_server"),
            Path("/usr/local/lib/antigravity/resources/bin/language_server"),
            home / ".local" / "share" / "antigravity" / "resources" / "bin" / "language_server",
        ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def _parse_agentapi_json(stdout: str):
    raw = (stdout or "").strip()
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {"raw": obj}
    except ValueError:
        return {"raw_text": raw}


def run_agentapi(ls_bin: str, thread: str, prompt: str, *, model: str = None, title: str = None, timeout: float = 30.0):
    """Invoke `language_server agentapi` inside the sidecar's Antigravity-managed environment."""
    if not ls_bin or not Path(ls_bin).is_file():
        raise RuntimeError("Antigravity language_server binary not found")
    if not os.environ.get("ANTIGRAVITY_LS_ADDRESS") or not os.environ.get("ANTIGRAVITY_CSRF_TOKEN"):
        raise RuntimeError("ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN missing; must run as an Antigravity sidecar")
    if not prompt or not prompt.strip() or "\x00" in prompt:
        raise ValueError("Prompt must be nonempty and contain no NUL characters")

    if thread == "new":
        cmd = [ls_bin, "agentapi", "new-conversation"]
        if model:
            cmd.append(f"--model={model}")
        if title:
            cmd.append(f"--title={title}")
        cmd.append(prompt)
    else:
        if not UUID_RE.fullmatch(str(thread)):
            raise ValueError("thread must be 'new' or a conversation UUID")
        cmd = [ls_bin, "agentapi", "send-message", "--as-user"]
        if model:
            cmd.append(f"--model={model}")
        if title:
            cmd.append(f"--title={title}")
        cmd.extend([thread, prompt])

    r = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    parsed = _parse_agentapi_json(r.stdout)
    err = parsed.get("error") if isinstance(parsed, dict) else None
    if r.returncode != 0 or err:
        detail = str(err or r.stderr or r.stdout or f"exit {r.returncode}").strip()
        raise RuntimeError(detail)

    cid = thread
    if thread == "new":
        cid = ((parsed.get("response") or {}).get("newConversation") or {}).get("conversationId")
        if not cid or not UUID_RE.fullmatch(str(cid)):
            raise RuntimeError(f"Unexpected new-conversation response: {parsed}")
    return {"ok": True, "conversation_id": cid, "route": "sidecar-agentapi", "response": parsed.get("response")}


def write_relay_info(path: Path, port: int, token: str, ls_bin: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": os.getpid(),
        "port": int(port),
        "token": token,
        "agentapi": ls_bin,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    tmp.replace(path)


def remove_relay_info(path: Path, pid: int):
    try:
        if not path.is_file():
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        if int(data.get("pid", -1)) == int(pid):
            path.unlink()
    except (OSError, ValueError, TypeError):
        pass


class RelayServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, token: str, ls_bin: str):
        self.token = token
        self.ls_bin = ls_bin
        self.send_lock = threading.Lock()
        super().__init__(server_address, RelayHandler)


class RelayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        return

    def _authorized(self) -> bool:
        auth = self.headers.get("Authorization") or ""
        if not auth.startswith("Bearer "):
            return False
        got = auth[7:].strip()
        return hmac.compare_digest(got, self.server.token)

    def _reply(self, code: int, body: dict):
        self.close_connection = True
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path != "/health":
            self._reply(404, {"ok": False, "error": "not found"})
            return
        if not self._authorized():
            self._reply(401, {"ok": False, "error": "unauthorized"})
            return
        self._reply(200, {
            "ok": True,
            "pid": os.getpid(),
            "has_ls": bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS")),
            "has_csrf": bool(os.environ.get("ANTIGRAVITY_CSRF_TOKEN")),
            "agentapi": bool(self.server.ls_bin and Path(self.server.ls_bin).is_file()),
        })

    def do_POST(self):
        if self.path != "/send":
            self._reply(404, {"ok": False, "error": "not found"})
            return
        if not self._authorized():
            self._reply(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            n = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._reply(400, {"ok": False, "error": "invalid content-length"})
            return
        if n <= 0 or n > 2 * 1024 * 1024:
            self._reply(400, {"ok": False, "error": "invalid body size"})
            return
        try:
            req = json.loads(self.rfile.read(n).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._reply(400, {"ok": False, "error": "invalid JSON"})
            return
        if not isinstance(req, dict):
            self._reply(400, {"ok": False, "error": "JSON body must be an object"})
            return
        thread = str(req.get("thread") or "")
        prompt = req.get("prompt")
        model = req.get("model")
        title = req.get("title")
        if not isinstance(prompt, str):
            self._reply(400, {"ok": False, "error": "prompt must be a string"})
            return
        try:
            with self.server.send_lock:
                res = run_agentapi(
                    self.server.ls_bin, thread, prompt,
                    model=str(model) if model else None,
                    title=str(title) if title else None,
                )
            self._reply(200, res)
        except ValueError as exc:
            self._reply(400, {"ok": False, "error": str(exc)})
        except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
            self._reply(502, {"ok": False, "error": str(exc)})


def serve(ls_bin: str = None, relay_path: Path = None):
    ls_bin = find_language_server(ls_bin)
    if not ls_bin:
        raise RuntimeError("Could not locate Antigravity language_server binary")
    relay_path = relay_path or relay_file_path()
    token = secrets.token_urlsafe(32)
    srv = RelayServer(("127.0.0.1", 0), token, ls_bin)
    port = srv.server_address[1]
    write_relay_info(relay_path, port, token, ls_bin)
    mypid = os.getpid()
    atexit.register(remove_relay_info, relay_path, mypid)

    def _stop(*_):
        threading.Thread(target=srv.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):
            pass

    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        remove_relay_info(relay_path, mypid)
        srv.server_close()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--language-server", help="explicit path to Antigravity language_server binary")
    ap.add_argument("--relay-file", type=Path, help="override antigravity-relay.json path")
    a = ap.parse_args()
    serve(ls_bin=a.language_server, relay_path=a.relay_file)


if __name__ == "__main__":
    main()

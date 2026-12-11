#!/usr/bin/env python3
"""Antigravity peer for agent-bridge: localhost chat UI and read-only SQLite."""
from contextlib import closing
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from cdp import BridgeError, CDP, get_json, local_url

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def emit(value, stream=None):
    value = dict(value, peer="antigravity")
    if "conversation_id" in value:
        value["thread"] = value["conversation_id"]
    if value.get("event") == "sent":
        value.setdefault("sent", True)
        value.setdefault("via", value.get("route", "cdp-ui"))
    elif value.get("event") == "turn_complete" and "text" in value:
        value.setdefault("sent", True)
        value.setdefault("via", value.get("route", "cdp-ui"))
        value["reply"] = value["text"]
    print(json.dumps(value, ensure_ascii=False), file=stream or sys.stdout, flush=True)


def relay_path() -> Path:
    return Path(os.environ.get("AGENT_BRIDGE_HOME") or Path.home() / ".agent-bridge") / "antigravity-relay.json"


def _relay_request(method: str, url: str, token: str, payload=None, timeout: float = 5.0):
    local_url(url, ("http",))

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise BridgeError("Unexpected redirect from localhost sidecar endpoint")

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def discover_sidecar(path: Path = None, timeout: float = 2.0):
    rf = path or relay_path()
    if not rf.is_file():
        return None
    try:
        info = json.loads(rf.read_text(encoding="utf-8"))
        port = int(info.get("port", 0))
        token = str(info.get("token") or "")
        if not (1 <= port <= 65535) or not token:
            return None
        health = _relay_request("GET", f"http://127.0.0.1:{port}/health", token, timeout=timeout)
    except (OSError, ValueError, TypeError, BridgeError):
        return None
    if not (isinstance(health, dict) and health.get("ok") and health.get("has_ls") and health.get("has_csrf") and health.get("agentapi")):
        return None
    return {"port": port, "token": token, "pid": health.get("pid")}


def sidecar_send(relay: dict, ident: str, text: str, model: str = None, timeout: float = 30.0) -> str:
    payload = {"thread": ident, "prompt": text}
    if model:
        payload["model"] = model
    try:
        res = _relay_request(
            "POST", f"http://127.0.0.1:{relay['port']}/send",
            relay["token"], payload=payload, timeout=timeout,
        )
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        try:
            err = json.loads(body).get("error", body)
        except ValueError:
            err = body
        raise BridgeError(f"Antigravity sidecar send failed: {err}") from exc
    except (OSError, ValueError) as exc:
        raise BridgeError(f"Antigravity sidecar send failed: {exc}") from exc
    if not isinstance(res, dict) or not res.get("ok") or not res.get("conversation_id"):
        raise BridgeError(f"Unexpected sidecar response: {res}")
    return res["conversation_id"]


def readonly(path):
    if not path.is_file():
        raise BridgeError(f"Conversation database not found: {path}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _run_ro(path, fn, attempts=4):
    for attempt in range(attempts):
        try:
            with closing(readonly(path)) as conn:
                return fn(conn)
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if attempt + 1 < attempts and ("locked" in msg or "busy" in msg):
                time.sleep(0.05 * (attempt + 1))
                continue
            raise


def varint(blob, pos):
    value = shift = 0
    while pos < len(blob) and shift < 70:
        byte = blob[pos]
        pos += 1
        value |= (byte & 127) << shift
        if not byte & 128:
            return value, pos
        shift += 7
    raise BridgeError("Invalid protobuf varint in conversation database")


def fields(blob):
    """Parse wire fields without generated protobuf classes or third-party packages."""
    pos = 0
    while pos < len(blob):
        tag, pos = varint(blob, pos)
        number, wire = tag >> 3, tag & 7
        if not number:
            raise BridgeError("Invalid protobuf field in conversation database")
        if wire == 0:
            value, pos = varint(blob, pos)
        elif wire in (1, 2, 5):
            if wire == 2:
                size, pos = varint(blob, pos)
            else:
                size = 8 if wire == 1 else 4
            if pos + size > len(blob):
                raise BridgeError("Truncated protobuf field in conversation database")
            value = blob[pos:pos + size]
            pos += size
        else:
            raise BridgeError(f"Unsupported protobuf wire type: {wire}")
        yield number, value


def timestamp(metadata):
    try:
        outer = dict(fields(metadata))
        raw = outer.get(1)
        if not isinstance(raw, bytes):
            return None
        stamp = dict(fields(raw))
        seconds = stamp.get(1, 0) + stamp.get(2, 0) / 1e9
        return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).isoformat()
    except (KeyError, TypeError, ValueError, OverflowError, BridgeError):
        return None


def _decode_field_text(blob, key):
    parts = [v.decode("utf-8", errors="replace") for k, v in fields(blob) if k == key and isinstance(v, bytes)]
    return "\n".join(p for p in parts if p) if len(parts) > 1 else (parts[0] if parts else "")


class Store:
    def __init__(self, root):
        self.root = Path(root)

    def summaries(self):
        return _run_ro(
            self.root / "conversation_summaries.db",
            lambda conn: [dict(r) for r in conn.execute(
                "SELECT conversation_id,title,preview,step_count,last_modified_time,"
                "status,not_fully_idle,killed,workspace_uris FROM conversation_summaries "
                "ORDER BY last_modified_time DESC")])

    def resolve(self, name):
        rows = self.summaries()
        if name == "latest":
            if not rows:
                raise BridgeError("No conversations found. Use send --thread new PROMPT")
            return rows[0]["conversation_id"]
        if not re.fullmatch(r"[0-9a-f-]{4,36}", name):
            raise BridgeError("--thread must be a UUID, unique UUID prefix, latest, or new (send only)")
        hits = {r["conversation_id"] for r in rows if r["conversation_id"].startswith(name)}
        if UUID.fullmatch(name) and (self.root / "conversations" / f"{name}.db").is_file():
            hits.add(name)
        if len(hits) != 1:
            raise BridgeError(f"Conversation prefix matched {len(hits)} conversations; use list and an explicit ID")
        return hits.pop()

    def summary(self, ident):
        return _run_ro(
            self.root / "conversation_summaries.db",
            lambda conn: (lambda row: dict(row) if row else None)(conn.execute(
                "SELECT conversation_id,title,preview,step_count,last_modified_time,"
                "status,not_fully_idle,killed,workspace_uris FROM conversation_summaries "
                "WHERE conversation_id=?", (ident,)).fetchone()))

    def idle(self, ident):
        row = self.summary(ident)
        return bool(row and row["status"] == "CASCADE_RUN_STATUS_IDLE" and not row["not_fully_idle"])

    def path(self, ident):
        if not UUID.fullmatch(ident):
            raise BridgeError("Invalid conversation ID")
        return self.root / "conversations" / (ident + ".db")

    def max_index(self, ident):
        row = _run_ro(self.path(ident), lambda conn: conn.execute("SELECT MAX(idx) FROM steps").fetchone())
        return row[0] if row and row[0] is not None else -1

    def messages(self, ident, after=-1):
        rows = _run_ro(
            self.path(ident),
            lambda conn: conn.execute(
                "SELECT idx,step_type,status,metadata,step_payload,step_format "
                "FROM steps WHERE step_type IN (14,15) AND idx>? ORDER BY idx", (after,)).fetchall())
        out = []
        for row in rows:
            if row["step_format"] != 0:
                raise BridgeError(f"Unsupported step format {row['step_format']}; bridge needs updating")
            user = row["step_type"] == 14
            outer_key = 19 if user else 20
            text_key = 2 if user else 1
            chunks = []
            for k, body_blob in fields(row["step_payload"] or b""):
                if k == outer_key and isinstance(body_blob, bytes):
                    part = _decode_field_text(body_blob, text_key)
                    if part:
                        chunks.append(part)
            text = "\n".join(chunks)
            # Assistant field 3 is reasoning; only field 1 is the visible reply.
            if text:
                out.append({"event": "message", "conversation_id": ident, "index": row["idx"],
                            "role": "user" if user else "assistant", "text": text,
                            "complete": row["status"] == 3, "ts": timestamp(row["metadata"] or b"")})
        return out


def discover(profile, port=None):
    if port is None:
        try:
            port = int((Path(profile) / "DevToolsActivePort").read_text().splitlines()[0])
        except (OSError, ValueError, IndexError):
            raise BridgeError("No usable DevToolsActivePort. Start Antigravity with --remote-debugging-port=0, or pass --port")
    if not 1 <= port <= 65535:
        raise BridgeError("Invalid debugging port")
    try:
        targets = get_json(f"http://127.0.0.1:{port}/json/list")
    except (OSError, ValueError) as exc:
        raise BridgeError("Antigravity debugging endpoint is unavailable. Open Antigravity with --remote-debugging-port=0") from exc
    pages = [t for t in targets if t.get("type") == "page" and
             "Antigravity" in t.get("title", "") and
             urllib.parse.urlsplit(t.get("url", "")).hostname in ("127.0.0.1", "localhost", "::1")]
    return port, pages


class SendLock:
    """OS lock shared by send processes; released even if a process crashes."""
    def __init__(self, profile):
        key = hashlib.sha256(str(Path(profile).resolve()).casefold().encode()).hexdigest()[:20]
        self.path = Path(tempfile.gettempdir()) / ("antigravity-bridge-" + key + ".lock")

    def __enter__(self):
        self.file = self.path.open("a+b")
        self.file.seek(0, 2)
        if self.file.tell() == 0:
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise BridgeError("Another bridge send is using this Antigravity profile; retry after it finishes submitting")
        return self

    def __exit__(self, *args):
        try:
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        finally:
            self.file.close()


def _pick_page(pages, target=None, ident=None, workspace_uris=None):
    if target:
        pages = [t for t in pages if t["id"] == target]
    if len(pages) > 1 and ident and ident != "new":
        by_url = [t for t in pages if ("/c/" + ident) in (t.get("url") or "")]
        if len(by_url) == 1:
            return by_url[0]
    if len(pages) > 1 and workspace_uris:
        names = []
        for raw in re.split(r"[\s,;]+", str(workspace_uris)):
            if not raw:
                continue
            p = urllib.parse.urlsplit(raw).path.rstrip("/")
            base = Path(urllib.parse.unquote(p)).name
            if base:
                names.append(base.casefold())
        if names:
            by_ws = [t for t in pages if any(n in t.get("title", "").casefold() for n in names)]
            if len(by_ws) == 1:
                return by_ws[0]
    if len(pages) != 1:
        raise BridgeError(f"Found {len(pages)} Antigravity chat pages. Use --target with a page ID from doctor")
    return pages[0]


_PICK_JS = (
    "const pick=s=>[...document.querySelectorAll(s)].find(e=>e.getBoundingClientRect().width>0)"
    "||document.querySelector(s);"
)
_NEW_CHAT_SEL = '[data-testid="new-conversation-button"],button[aria-label="New Conversation"],a[aria-label="New Conversation"]'
_SEND_BTN_SEL = 'button[aria-label="Send message"],[data-testid="input-send-button"]'
_STOP_BTN_SEL = '[data-tooltip-id="input-send-button-cancel-tooltip"],[data-testid="input-cancel-button"]'


class App:
    def __init__(self, profile, port=None, target=None, ident=None, workspace_uris=None):
        self.port, pages = discover(profile, port)
        self.target = _pick_page(pages, target=target, ident=ident, workspace_uris=workspace_uris)
        self.cdp = CDP(self.target["webSocketDebuggerUrl"])

    def close(self):
        self.cdp.close()

    def state(self):
        return self.cdp.evaluate(f"""(()=>{{
          {_PICK_JS}
          const e=pick('[contenteditable="true"][aria-label="Message input"]');
          const b=pick('{_SEND_BTN_SEL}');
          const s=pick('{_STOP_BTN_SEL}');
          return {{url:location.href,title:document.title,input:!!e,
            draft:e?(e.innerText||'').replace(/\\r\\n/g,'\\n'):'',
            send:!!b&&!b.disabled,stop:!!s}};
        }})()""")

    def prepare(self, ident, deadline):
        # Lexical's UI update callbacks stall when an Electron window is hidden.
        # This emulates page focus only for this debugging connection; no OS focus stealing.
        self.cdp.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
        state = self.state()
        if state["draft"].strip():
            raise BridgeError("The visible chat has an unsent draft; it was left untouched")
        parsed = urllib.parse.urlsplit(state["url"])
        prev_path = parsed.path.rstrip("/")
        if ident == "new":
            clicked = self.cdp.evaluate(f"""(()=>{{{_PICK_JS}const b=pick('{_NEW_CHAT_SEL}');if(!b)return false;b.click();return true}})()""")
            if not clicked:
                raise BridgeError("New Conversation button not found; app UI may have changed")
        elif prev_path != "/c/" + ident:
            url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "/c/" + ident, parsed.query, ""))
            self.cdp.call("Page.navigate", {"url": url})
        while time.monotonic() < deadline:
            state = self.state()
            path = urllib.parse.urlsplit(state["url"]).path.rstrip("/")
            new_ready = ident == "new" and (not re.search(r"/c/[0-9a-f-]{36}$", path) or path != prev_path)
            if state["input"] and (new_ready or path == "/c/" + ident):
                if state["draft"].strip():
                    raise BridgeError("Target chat contains an unsent draft; it was left untouched")
                if state["stop"]:
                    raise BridgeError("Target chat is generating a response; wait until it is idle")
                return
            time.sleep(0.2)
        raise BridgeError("Timed out opening target chat; no prompt was sent")

    def submit(self, text):
        # Navigation recreates the renderer document; reapply focus after it.
        self.cdp.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
        state = self.state()
        if state["draft"].strip() or not state["input"] or state["stop"]:
            raise BridgeError("Chat is not ready or has an unsent draft; no prompt was sent")
        focused = self.cdp.evaluate(f"""(()=>{{{_PICK_JS}const e=pick('[contenteditable="true"][aria-label="Message input"]');if(!e)return false;e.focus();return true}})()""")
        if not focused:
            raise BridgeError("Message input disappeared before typing; no prompt was sent")
        self.cdp.call("Input.insertText", {"text": text})
        # Wake Lexical change listeners in hidden windows with both an input event and key cycle.
        self.cdp.evaluate(f"""(()=>{{{_PICK_JS}const e=pick('[contenteditable="true"][aria-label="Message input"]');if(e)e.dispatchEvent(new Event('input',{{bubbles:true}}))}})()""")
        self.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "End", "code": "End", "windowsVirtualKeyCode": 35})
        self.cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "End", "code": "End", "windowsVirtualKeyCode": 35})
        for _ in range(80):
            state = self.state()
            if state["send"] and state["draft"].strip():
                break
            time.sleep(0.1)
        state = self.state()
        draft_s, text_s = state["draft"].strip(), text.strip()
        same_norm = " ".join(draft_s.split()) == " ".join(text_s.split())
        if draft_s != text_s and not (state["send"] and same_norm):
            raise BridgeError("Inserted prompt does not match the draft. Draft left in place; no prompt was sent")
        clicked = self.cdp.evaluate(f"""(()=>{{{_PICK_JS}const b=pick('{_SEND_BTN_SEL}');if(!b||b.disabled)return false;b.click();return true}})()""")
        if not clicked:
            raise BridgeError("Send button unavailable. Draft left in place; no prompt was sent")

    def conversation_id(self):
        path = urllib.parse.urlsplit(self.state()["url"]).path
        match = re.fullmatch(r"/c/([0-9a-f-]{36})/?", path)
        return match.group(1) if match and UUID.fullmatch(match.group(1)) else None


def _find_committed_new_chat(store, text, existing_ids):
    want = " ".join(text.split())
    for row in store.summaries()[:5]:
        cid = row["conversation_id"]
        if cid in existing_ids or not store.path(cid).is_file():
            continue
        matches = [m for m in store.messages(cid, -1)
                   if m["role"] == "user" and (m["text"].strip() == text.strip() or " ".join(m["text"].split()) == want)]
        if matches:
            return cid, matches[-1]
    return None, None


def _poll_turn(store, ident, after, deadline, poll, *, stream_all=False, only=None,
               include_bridge=False, max_chars=0, until_reply=True, route="cdp-ui"):
    seen = {}
    last_complete = None
    idle_since = None
    last_index = None
    saw_busy = False
    while time.monotonic() < deadline:
        messages = store.messages(ident, after)
        for message in messages:
            key = message["index"]
            signature = (hashlib.sha256(message["text"].encode()).hexdigest(), message["complete"])
            if signature == seen.get(key):
                continue
            seen[key] = signature
            if message["role"] == "assistant" and message["complete"]:
                last_complete = message
            if not stream_all and not (message["role"] == "assistant" and message["complete"]):
                continue
            if (not only or only == message["role"]) and not (
                    message["role"] == "user" and message["text"].startswith("[agent-bridge]")
                    and not include_bridge):
                emit(clipped(message, max_chars))
        index = store.max_index(ident)
        if index > after:
            saw_busy = True
        idle = store.idle(ident)
        if not idle:
            saw_busy = True
        if until_reply and idle and (last_complete is not None or saw_busy):
            if idle_since is None or last_index != index:
                idle_since = time.monotonic()
            debounce = 0.5 if last_complete is not None else 1.5
            if time.monotonic() - idle_since >= debounce:
                if last_complete is not None:
                    emit({"event": "turn_complete", "conversation_id": ident, "route": route,
                          "index": last_complete["index"], "text": last_complete["text"]})
                    return True
                emit({"event": "turn_complete", "conversation_id": ident, "route": route,
                      "index": index, "text": "",
                      "note": "turn returned to idle without a visible assistant reply"})
                return True
        else:
            idle_since = None
        last_index = index
        time.sleep(poll)
    return False


def wait_reply(store, ident, after, deadline, poll, route="cdp-ui"):
    if not _poll_turn(store, ident, after, deadline, poll, stream_all=False, until_reply=True, route=route):
        raise BridgeError(f"Timed out waiting for reply. Prompt was submitted to {ident}; use read/listen, do not resend automatically")


def send(args, store):
    with SendLock(args.profile_dir):
        ident, index, deadline, route = send_locked(args, store)
    if args.wait:
        wait_reply(store, ident, index, deadline, args.poll, route=route)


def _confirm_user_message(store, ident, baseline, text, deadline, poll, route):
    want = " ".join(text.split())
    while time.monotonic() < deadline:
        if ident != "new" and store.path(ident).is_file():
            matches = [m for m in store.messages(ident, baseline)
                       if m["role"] == "user" and (m["text"].strip() == text.strip() or " ".join(m["text"].split()) == want)]
            if matches:
                user = matches[-1]
                emit({"event": "sent", "conversation_id": ident, "index": user["index"],
                      "route": route, "confirmed": True})
                return user
        time.sleep(poll)
    return None


def send_locked(args, store):
    text = sys.stdin.read() if args.message == "-" else args.message
    if not text or not text.strip():
        raise BridgeError("Prompt must not be empty")
    if "\x00" in text:
        raise BridgeError("Prompt must not contain NUL characters")
    ident = "new" if args.thread == "new" else store.resolve(args.thread)
    summary = None if ident == "new" else store.summary(ident)
    if ident != "new" and not store.idle(ident):
        raise BridgeError("Target conversation is busy or has unknown status; no prompt was sent")
    existing_ids = {r["conversation_id"] for r in store.summaries()[:10]} if ident == "new" else set()
    baseline = -1 if ident == "new" else store.max_index(ident)
    deadline = time.monotonic() + args.timeout

    via = getattr(args, "via", "auto")
    port = getattr(args, "port", None)
    target = getattr(args, "target", None)
    model = getattr(args, "model", None)
    use_cdp_only = bool(port or target or via == "cdp")
    relay = None if use_cdp_only else discover_sidecar()
    if via == "sidecar" and not relay:
        raise BridgeError("Antigravity sidecar relay is not running. Run `install.py --all` and restart Antigravity once.")

    if relay is not None:
        cid = sidecar_send(relay, ident, text, model=model, timeout=min(30.0, args.timeout))
        user = _confirm_user_message(store, cid, baseline, text, deadline, args.poll, "sidecar-agentapi")
        if user is None:
            emit({"event": "submission_uncertain", "conversation_id": cid,
                  "detail": "Sidecar send succeeded, but database confirmation timed out; check read/listen before retrying"}, sys.stderr)
            raise BridgeError("Sidecar submitted prompt, but database confirmation timed out")
        return cid, user["index"], deadline, "sidecar-agentapi"

    if model:
        raise BridgeError("--model is only supported via the Antigravity sidecar (not CDP UI)")

    app = App(args.profile_dir, port, target, ident=ident,
              workspace_uris=(summary or {}).get("workspace_uris"))
    submitted = False
    try:
        app.prepare(ident, min(deadline, time.monotonic() + 20))
        app.submit(text)
        submitted = True
        want = " ".join(text.split())
        # Confirm the actual committed user message instead of assuming a click succeeded.
        while time.monotonic() < deadline:
            if ident == "new":
                ident = app.conversation_id() or "new"
            if ident == "new":
                found_cid, found_msg = _find_committed_new_chat(store, text, existing_ids)
                if found_cid:
                    ident = found_cid
                    emit({"event": "sent", "conversation_id": ident, "index": found_msg["index"],
                          "route": "cdp-ui", "confirmed": True})
                    user = found_msg
                    break
            if ident != "new" and store.path(ident).is_file():
                matches = [m for m in store.messages(ident, baseline)
                           if m["role"] == "user" and (m["text"].strip() == text.strip() or " ".join(m["text"].split()) == want)]
                if matches:
                    user = matches[-1]
                    emit({"event": "sent", "conversation_id": ident, "index": user["index"],
                          "route": "cdp-ui", "confirmed": True})
                    break
            time.sleep(args.poll)
        else:
            raise BridgeError("Send was clicked, but database confirmation timed out; check the app before retrying")
    except Exception:
        if submitted:
            emit({"event": "submission_uncertain", "conversation_id": ident,
                  "detail": "Send was clicked. Check read/listen or the app before retrying"}, sys.stderr)
        raise
    finally:
        app.close()
    return ident, user["index"], deadline, "cdp-ui"


def listen(args, store):
    ident = store.resolve(args.thread)
    baseline = args.after if args.after is not None else (-1 if args.from_start else store.max_index(ident))
    deadline = time.monotonic() + args.timeout if args.timeout else float("inf")
    emit({"event": "listening", "conversation_id": ident, "after": baseline})
    completed = _poll_turn(
        store, ident, baseline, deadline, args.poll,
        stream_all=True, only=args.only, include_bridge=args.include_bridge,
        max_chars=args.max_chars, until_reply=args.until_reply)
    if completed:
        return
    emit({"event": "timeout", "conversation_id": ident})
    if args.until_reply:
        raise BridgeError("No completed reply before listen timeout")


def doctor(args, store):
    checks = []

    def add(name, ok, detail="", fix="", level="required"):
        checks.append({"check": name, "ok": bool(ok), "level": level, "detail": detail,
                       **({"fix": fix} if (fix and not ok) else {})})

    report = {"event": "doctor", "route": "cdp-ui+sqlite", "data_dir": str(store.root),
              "profile_dir": str(args.profile_dir), "python": sys.version.split()[0],
              "credentials_accessed": False, "ready": False,
              "native_cli": "sidecar agentapi (no CSRF extraction; managed by Antigravity)"}
    add("python >= 3.8", sys.version_info >= (3, 8), sys.version.split()[0])
    try:
        rows = store.summaries()
        report["conversation_count"] = len(rows)
        if rows:
            report["readable_messages_in_latest"] = len(store.messages(rows[0]["conversation_id"]))
        report["database_ready"] = True
        add("conversation database readable", True, f"{len(rows)} conversations under {store.root}")
        if args.thread:
            ident = store.resolve(args.thread)
            report["thread"] = ident
            report["thread_messages"] = len(store.messages(ident))
            add("thread exists", True, ident)
    except (OSError, sqlite3.Error, BridgeError) as exc:
        report["database_error"] = str(exc)
        add("conversation database readable", False, str(exc),
            f"Start Antigravity once or set --data-dir / ANTIGRAVITY_DATA_DIR (expected {store.root}).")

    sidecar = discover_sidecar()
    report["sidecar_ready"] = bool(sidecar)
    if sidecar:
        report["sidecar_port"] = sidecar["port"]
        report["sidecar_pid"] = sidecar.get("pid")
    add("Antigravity sidecar relay (no --remote-debugging-port needed)", bool(sidecar),
        f"port {sidecar['port']} (pid {sidecar.get('pid')})" if sidecar else "not running",
        "Run `install.py --all` once and restart Antigravity normally so the sidecar launches automatically.",
        level="optional")

    app = None
    try:
        port, pages = discover(args.profile_dir, args.port)
        report["pages"] = [{"id": t["id"], "title": t["title"]} for t in pages]
        app = App(args.profile_dir, args.port, args.target)
        input_ok = bool(app.state()["input"])
        report.update({"debug_port": app.port, "page_id": app.target["id"], "page_title": app.target["title"],
                       "input_available": input_ok, "ui_ready": True})
        add("Antigravity UI debugging endpoint (fallback)", input_ok,
            f"port {app.port}, page {app.target['id']} ({app.target['title']})",
            "Open a chat view in Antigravity so the message input is visible.",
            level="optional" if sidecar else "required")
    except (OSError, ValueError, BridgeError) as exc:
        report["ui_error"] = str(exc)
        add("Antigravity UI debugging endpoint (fallback)", False, str(exc),
            "Not needed when sidecar is active; otherwise relaunch Antigravity with --remote-debugging-port=0.",
            level="optional" if sidecar else "required")
    finally:
        if app:
            app.close()
    report["checks"] = checks
    ui_ok = bool(report.get("ui_ready") and report.get("input_available"))
    if sidecar and ui_ok:
        report["route"] = "sidecar+cdp+sqlite"
    elif sidecar:
        report["route"] = "sidecar-agentapi+sqlite"
    else:
        report["route"] = "cdp-ui+sqlite"
    report["ready"] = bool(report.get("database_ready") and not report.get("database_error") and (sidecar or ui_ok))
    report["ok"] = report["ready"]
    report["summary"] = "READY" if report["ready"] else "NOT READY"
    emit(report)
    for c in checks:
        mark = "OK  " if c["ok"] else ("FAIL" if c["level"] == "required" else "warn")
        line = f"  [{mark}] {c['check']}: {c['detail']}"
        if "fix" in c:
            line += "\n         fix: " + c["fix"]
        print(line, file=sys.stderr)
    return 0 if report["ready"] else 1


def clipped(message, limit):
    if limit and len(message.get("text", "")) > limit:
        return dict(message, text=message["text"][:limit] + "... [use read for full text]")
    return message


def default_profile():
    if sys.platform == "win32":
        return Path.home() / "AppData" / "Roaming" / "Antigravity"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Antigravity"
    return Path.home() / ".config" / "Antigravity"


def dispatch(args):
    """Adapt the shared CLI without changing the Codex/experimental Claude paths."""
    args.data_dir = args.data_dir or Path(os.environ.get("ANTIGRAVITY_DATA_DIR") or Path.home() / ".gemini" / "antigravity")
    if not args.profile_dir:
        env_profile = os.environ.get("ANTIGRAVITY_PROFILE_DIR")
        args.profile_dir = Path(env_profile) if env_profile else default_profile()
    store = Store(args.data_dir)
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8-sig")
    try:
        if args.port is None and os.environ.get("ANTIGRAVITY_PORT"):
            args.port = int(os.environ["ANTIGRAVITY_PORT"])
        if getattr(args, "interval", 1) <= 0 or not getattr(args, "interval", 1) < float("inf"):
            raise BridgeError("--interval must be finite and positive")
        if getattr(args, "timeout", 0) < 0:
            raise BridgeError("--timeout must be nonnegative")
        if getattr(args, "max_chars", 0) < 0:
            raise BridgeError("--max-chars must be nonnegative")
        args.poll = getattr(args, "interval", 0.5)
        if args.cmd == "doctor":
            return doctor(args, store)
        if args.cmd == "threads":
            if args.limit < 0:
                raise BridgeError("--limit must be nonnegative")
            for row in store.summaries()[:args.limit]:
                emit({"event": "conversation", **row})
        elif args.cmd == "read":
            if args.last < 0:
                raise BridgeError("--last must be nonnegative")
            ident = store.resolve(args.thread)
            messages = store.messages(ident, args.after if args.after is not None else -1)
            if not args.all:
                messages = [m for m in messages if m["complete"]]
            if args.only:
                messages = [m for m in messages if m["role"] == args.only]
            for message in messages[-args.last:] if args.last else []:
                emit(clipped(message, args.max_chars))
        elif args.cmd == "send":
            if args.via not in ("auto", "sidecar", "cdp") or args.extra or getattr(args, "window", None):
                raise BridgeError("Antigravity supports --via auto|sidecar|cdp; --extra/--window are unsupported")
            if args.timeout <= 0:
                raise BridgeError("--timeout must be positive for send")
            args.message = sys.stdin.read() if args.message == "-" else args.message
            if not args.message.strip() or "\x00" in args.message:
                raise BridgeError("Prompt must be nonempty and contain no NUL characters")
            if args.dry_run:
                ident = "new" if args.thread == "new" else store.resolve(args.thread)
                relay = None if (args.port or args.target or args.via == "cdp") else discover_sidecar()
                emit({"dry_run": True, "thread": ident,
                      "via": "sidecar-agentapi" if relay else "cdp-ui",
                      "message_chars": len(args.message)})
            else:
                args.wait = not args.no_wait
                send(args, store)
        elif args.cmd == "listen":
            listen(args, store)
        else:
            raise BridgeError("Antigravity supports doctor, threads, send, read, and listen")
        return 0
    except (OSError, ValueError, sqlite3.Error, BridgeError) as exc:
        emit({"event": "error", "error": str(exc)}, sys.stderr)
        return 2
    except KeyboardInterrupt:
        emit({"event": "interrupted"}, sys.stderr)
        return 130

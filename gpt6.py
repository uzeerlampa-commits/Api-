# Requires: pip install flask requests
import json
import os
import random
import sqlite3
import threading
import uuid

import requests
from flask import Flask, request, jsonify, send_file

# ---------------- Config ----------------
BASE    = "https://android.chat.openai.com"
COUNTRY = "IN"
TZ      = "Asia/Kolkata"
TZ_OFF  = -360
DB      = "cgpt.db"

BUILD      = "gpt.py 2026-11-20.11"                       # bump on every change
PARTS_PATH = "/message/content/parts/0"
RAW_LOG    = os.getenv("SSE_RAW_LOG", "sse_last.log")     # raw stream, written when parsing fails
DUMP_ALL   = os.getenv("SSE_DUMP_ALL", "")                # 1 = dump the raw stream of every request


def uuid4() -> str:
    return str(uuid.uuid4())


def new_dev() -> str:
    return f"{random.randint(1, 9)}{''.join(str(random.randint(0, 9)) for _ in range(19))}"


# The device id is the identity the server files conversations under. It must stay
# the same for every request, or a follow-up turn looks like a different account
# and the server answers "conversation not found".
DEVICE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "device.id")


def load_device() -> str:
    d = (os.getenv("DEVICE_ID") or "").strip()
    if d:
        return d
    try:
        with open(DEVICE_FILE, encoding="utf-8") as f:
            d = f.read().strip()
        if d:
            return d
    except FileNotFoundError:
        pass
    d = new_dev()
    try:
        with open(DEVICE_FILE, "w", encoding="utf-8") as f:
            f.write(d + "\n")
    except OSError as e:
        print(f"[dev] could not persist device id: {e}")
    return d


DEVICE = load_device()

# Optional bearer token. Set CHATGPT_TOKEN (or OPENAI_AUTH) if your setup has one;
# endpoints that refuse anonymous calls (file finalize, for example) need it.
AUTH = (os.getenv("CHATGPT_TOKEN") or os.getenv("OPENAI_AUTH") or "").strip()


def H(dev: str) -> dict:
    h = {
        "User-Agent": "ChatGPT/1.2027.000 (Android 12; SM-F741N; build 2700000)",
        "oai-package-name": "com.DS",
        "oai-client-type": "android",
        "oai-device-id": dev,
        "accept-language": "en-US,en;q=0.9",
        "x-device-tier": "mid",
        "accept": "application/json",
        "chatgpt-account-id": dev,
        "chatgpt-residency-region": "no_constraint",
        "x-storefront-country-code": COUNTRY,
    }
    if AUTH:
        h["Authorization"] = AUTH if AUTH.lower().startswith("bearer ") else f"Bearer {AUTH}"
    return h


# ---------------- OpenAI helpers ----------------
def get_conduit(dev: str, cid: str | None = None, pid: str | None = None,
                model: str = "auto", system_hints: list | None = None) -> str:
    p = {
        "action": "next",
        "messages": [],
        "model": model,
        "history_and_training_disabled": False,
        "force_use_sse": False,
        "supported_encodings": ["v1"],
        "supports_buffering": True,
        "timezone": TZ,
        "timezone_offset_min": TZ_OFF,
        "system_hints": system_hints or [],
        "is_onboarding_conversation": False,
    }
    if cid:
        p["conversation_id"] = cid
    if pid:
        p["parent_message_id"] = pid

    h = H(dev)
    h.update({
        "x-oai-convo-session-id": uuid4(),
        "x-oai-turn-trace-id": uuid4(),
        "x-openai-target-path": "/backend-api/f/conversation/prepare",
        "content-type": "application/json",
    })
    r = requests.post(f"{BASE}/backend-api/f/conversation/prepare", headers=h, json=p, timeout=30)
    r.raise_for_status()
    return r.json()["conduit_token"]


def get_sentinel(dev: str) -> str:
    h = H(dev)
    h.update({
        "x-openai-target-path": "/backend-api/sentinel/chat-requirements",
        "content-type": "application/json",
    })
    r = requests.post(f"{BASE}/backend-api/sentinel/chat-requirements", headers=h, json={}, timeout=30)
    r.raise_for_status()
    return r.json()["token"]


# ---------------- Request messages ----------------
# Accepted input shape (one dict per turn):
#   {"role": "user"|"assistant"|"system"|"tool", "name": optional (tool name),
#    "recipient": optional (assistant -> tool name),
#    "content": "text"  OR  [ {"type":"text","text":"..."} ]}
def backend_message(m: dict) -> dict:
    role = (m.get("role") or "user").lower()
    name = m.get("name")

    if role in ("system", "developer"):
        author = {"role": "system"}
    elif role == "assistant":
        author = {"role": "assistant"}
    elif role == "tool":
        author = {"role": "tool"}
        if name:
            author["name"] = name
    else:
        author = {"role": "user"}

    content = m.get("content")
    parts: list = []

    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        texts = [item if isinstance(item, str) else item.get("text")
                 for item in content if isinstance(item, (str, dict))]
        texts = [t for t in texts if isinstance(t, str)]
        if texts:
            parts = ["\n".join(texts)]
    elif content is not None:
        parts = [str(content)]

    if not parts:
        parts = [""]

    return {
        "id": m.get("id") or uuid4(),
        "author": author,
        "content": {
            "content_type": "text",
            "parts": parts,
        },
        "status": "finished_successfully",
        "recipient": m.get("recipient") or "all",
        "metadata": {"is_visually_hidden_from_conversation": False},
    }


def normalize_messages(messages=None, message=None) -> list[dict]:
    if message:
        return [{"role": "user", "content": message}]
    if isinstance(messages, str):
        return [{"role": "user", "content": messages}]
    if isinstance(messages, list) and messages:
        for m in messages:
            if not isinstance(m, dict) or not m.get("role"):
                raise ValueError("each message needs a role")
        return messages
    raise ValueError("messages or message is required")


# ---------------- SSE parsing ----------------
# A turn can arrive in any of these shapes:
#   1) {"v": {"message": {...}}}                       full message snapshot
#   2) {"p": "/message/content/parts/0",
#       "o": "append", "v": "chunk"}                   plain text delta at top level
#   3) {"o": "patch", "v": [ ...ops... ]}              nested patch list
# Text is tracked as snapshot + delta, so a late full snapshot replaces the text
# instead of duplicating or truncating it.

MODEL_KEYS = {"resolved_model_slug": 3, "model_slug": 2, "default_model_slug": 1}
ASSET_PREFIXES = ("file-service://", "sediment://")
JUNK_TOOL_NAMES = {"all", "assistant", "user", "system", "tool", "model", ""}


def _scan_model(obj, st: dict) -> None:
    """Pick up a model slug from anywhere inside an event."""
    if isinstance(obj, dict):
        for k, pri in MODEL_KEYS.items():
            v = obj.get(k)
            if isinstance(v, str) and v and pri >= st.get("model_pri", 0):
                st["model"], st["model_pri"] = v, pri
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _scan_model(v, st)
    elif isinstance(obj, list):
        for v in obj:
            _scan_model(v, st)


def _scan_assets(obj, st: dict) -> None:
    """Collect file pointers produced by tools (images, attachments, code output)."""
    if isinstance(obj, str):
        if obj.startswith(ASSET_PREFIXES):
            st["assets"].add(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _scan_assets(v, st)
    elif isinstance(obj, list):
        for v in obj:
            _scan_assets(v, st)


def _record_tool(m: dict, recipient: str | None, name: str | None, st: dict,
                 is_result: bool = False) -> None:
    """Keep a tool call (assistant -> tool) or its result (tool -> all)."""
    content = m.get("content") or {}
    ctype = content.get("content_type")
    parts = content.get("parts") or []

    first = parts[0] if parts and isinstance(parts[0], (str, dict)) else None
    if ctype == "code":
        args = content.get("text") or first      # code lives in "text", sometimes in parts
    else:
        args = first

    tool_name = (name or recipient or "tool").strip()
    meta = m.get("metadata") or {}
    result = meta.get("aggregate_result")
    has_data = bool(args) or bool(result)

    # Internal plumbing messages (recipient/name "all", "assistant", "user", ...)
    # carry no tool payload. Recording them produced empty cards, so skip them.
    if not has_data and (is_result or tool_name.lower() in JUNK_TOOL_NAMES):
        return

    if is_result:
        # Attach the output to the call it belongs to (dalle.text2im -> dalle).
        for call in reversed(list(st["tool_calls"].values())):
            if call["result"] is not None:
                continue
            if tool_name.startswith(call["name"]) or call["name"].startswith(tool_name):
                call["result"] = result
                call["output"] = args
                call["status"] = m.get("status")
                _scan_assets(call, st)
                return

    call = {
        "name": tool_name,
        "content_type": ctype,
        "arguments": args,
        "output": None,
        "status": m.get("status"),
        "result": meta.get("aggregate_result"),
    }
    key = m.get("id") or f"{call['name']}-{len(st['tool_calls'])}"
    st["tool_calls"][key] = call          # same id twice: keep the fuller copy
    _scan_assets(call, st)


def _is_complete(m: dict) -> bool:
    """A message that will not be extended any more."""
    meta = m.get("metadata") or {}
    if meta.get("is_complete") is True or m.get("end_turn") is True:
        return True
    return (m.get("status") or "") == "finished_successfully"


def _assistant_snapshot(m: dict, st: dict) -> None:
    """Full message snapshot: reset the text to the snapshot content."""
    if not isinstance(m, dict):
        return
    _scan_model(m, st)

    author = m.get("author") or {}
    role = author.get("role")
    recip = m.get("recipient") or "all"

    if role == "system":
        return
    if role == "tool":
        _record_tool(m, recip, author.get("name"), st, is_result=True)
        st["text_open"] = False          # tool output is not the answer text
        return
    if role != "assistant":
        return
    if recip not in ("all", ""):
        _record_tool(m, recip, author.get("name"), st, is_result=False)
        st["text_open"] = False
        return

    st["text_open"] = True
    if m.get("id"):
        st["pid"] = m["id"]
    parts = (m.get("content") or {}).get("parts") or []
    if parts and isinstance(parts[0], str):
        st["snap"] = parts[0]
        st["delta"] = ""                 # the snapshot already contains the text
        # A finished snapshot is the whole answer. Anything that streams after it
        # belongs to another (widget, hidden, tool) message and must not be glued
        # onto the reply.
        st["sealed"] = bool(parts[0]) and _is_complete(m)
    else:
        st["sealed"] = False
    _scan_assets(m, st)


def _apply_op(op: dict, st: dict) -> None:
    if not isinstance(op, dict):
        return
    p = op.get("p") or ""
    o = op.get("o")
    v = op.get("v")

    if isinstance(v, dict):
        if "message" in v:
            _assistant_snapshot(v["message"], st)
        if v.get("conversation_id"):
            st["cid"] = v["conversation_id"]
        return

    if isinstance(v, list):
        _apply_ops(v, st)                # nested patch list
        return

    if not isinstance(v, str):
        return

    if p == PARTS_PATH or p == "":
        if o in ("append", "add"):
            if st["text_open"] and not st["sealed"]:
                st["delta"] += v
        elif o in ("replace", "patch"):
            if st["text_open"]:
                st["snap"], st["delta"] = v, ""
                st["sealed"] = bool(v)
        return

    if p == "/message/id" and o in ("replace", "add", "patch"):
        st["pid"] = v
    elif p.endswith("model_slug"):
        _scan_model({p.rsplit("/", 1)[-1]: v}, st)
    elif p == "/conversation_id":
        st["cid"] = v


def _apply_ops(ops, st: dict) -> None:
    for op in ops:
        _apply_op(op, st)


def _feed(d, st: dict) -> None:
    """Apply one parsed SSE data object to the state, whatever its shape."""
    if isinstance(d, list):
        _apply_ops(d, st)
        _scan_model(d, st)
        return
    if not isinstance(d, dict):
        return

    _scan_model(d, st)

    if d.get("error"):
        st["errors"].append(str(d["error"]))

    if d.get("conversation_id"):
        st["cid"] = d["conversation_id"]

    v = d.get("v")
    if isinstance(v, dict) and "message" in v:
        _assistant_snapshot(v["message"], st)
    if isinstance(d.get("message"), dict):
        _assistant_snapshot(d["message"], st)

    if d.get("o") or d.get("p"):
        _apply_op(d, st)                 # top-level append / replace / patch
    elif isinstance(v, list):
        _apply_ops(v, st)                # ops list without a wrapper


def _dump(raw_lines: list, why: str) -> None:
    try:
        with open(RAW_LOG, "w", encoding="utf-8") as f:
            f.write(f"# {why}\n")
            f.write("\n".join(raw_lines))
        print(f"[sse] raw stream saved -> {RAW_LOG} ({why})")
    except Exception as e:
        print(f"[sse] could not save raw stream: {e}")


def _fresh_state(cid: str | None, pid: str | None) -> dict:
    return {"snap": "", "delta": "", "cid": cid, "pid": pid, "model": None,
            "model_pri": 0, "errors": [], "tool_calls": {}, "assets": set(),
            "text_open": True, "sealed": False}


def _is_gone(e: Exception) -> bool:
    """True when the server says the conversation or message we referenced is gone."""
    r = getattr(e, "response", None)
    if r is None or getattr(r, "status_code", 0) not in (400, 404, 409):
        return False
    t = (getattr(r, "text", "") or "").lower()
    return "not_found" in t or "not found" in t or "no longer exists" in t


def chat(messages=None, message=None, cid: str | None = None, pid: str | None = None,
         model: str = "auto", system_hints: list | None = None) -> dict:
    msgs = [backend_message(m) for m in normalize_messages(messages, message)]

    dev = DEVICE                      # stable identity, see load_device()
    warnings: list[str] = []
    reset_history = False

    conduit = get_conduit(dev, cid, pid, model, system_hints)
    sentinel = get_sentinel(dev)

    payload = {
        "action": "next",
        "messages": msgs,
        "model": model or "auto",
        "history_and_training_disabled": False,
        "force_use_sse": True,
        "supported_encodings": ["v1"],
        "supports_buffering": True,
        "timezone": TZ,
        "timezone_offset_min": TZ_OFF,
        "system_hints": system_hints or [],
        "is_onboarding_conversation": False,
        "stream": True,
    }
    if cid:
        payload["conversation_id"] = cid
    if pid:
        payload["parent_message_id"] = pid

    sp = json.dumps({"bot_token": {"chat_requirement_token": sentinel}}, separators=(",", ":"))

    r = None
    for attempt in (1, 2):
        h = H(dev)
        h.update({
            "accept": "text/event-stream,application/json",
            "cache-control": "no-cache",
            "content-type": "application/json",
            "x-conduit-token": conduit,
            "x-sentinel-payload": sp,
            "x-oai-convo-session-id": uuid4(),
            "x-oai-turn-trace-id": uuid4(),
            "oai-echo-logs": "1,521,0,608,1,5123",
            "x-openai-target-path": "/backend-api/f/conversation",
        })
        r = requests.post(
            f"{BASE}/backend-api/f/conversation",
            headers=h, json=payload, stream=True, timeout=120,
        )
        try:
            r.raise_for_status()
            break
        except requests.HTTPError as e:
            # A dead conversation id (server restarted, conversation deleted, ids
            # from another device) must not poison the session: start over once.
            if attempt == 1 and (cid or pid) and _is_gone(e):
                print(f"[chat] stored conversation rejected, starting a new one: "
                      f"{(getattr(r, 'text', '') or '')[:200]}")
                warnings.append("the stored conversation no longer exists on the server; "
                                "started a new conversation")
                reset_history = True
                cid = pid = None
                payload.pop("conversation_id", None)
                payload.pop("parent_message_id", None)
                conduit = get_conduit(dev, None, None, model, system_hints)
                continue
            raise

    st = _fresh_state(cid, pid)
    raw_lines: list[str] = []
    ctype = (r.headers.get("content-type") or "").lower()

    def result(**kw) -> dict:
        out = {
            "response": kw.get("text", ""),
            "model": st["model"] or "unknown",
            "conversation_id": st["cid"],
            "parent_message_id": st["pid"],
            "device": dev,
            "tool_calls": list(st["tool_calls"].values()),
            "assets": sorted(st["assets"]),
            "warnings": warnings,
            "reset_history": reset_history,
            "error": kw.get("error") or ("; ".join(st["errors"]) or None),
        }
        return out

    # The server occasionally answers with a plain JSON body instead of SSE.
    if "event-stream" not in ctype:
        body = r.text
        raw_lines.append(body)
        try:
            j = r.json()
        except Exception:
            j = None
        if isinstance(j, dict):
            _feed(j, st)
        if not (st["snap"] or st["delta"]):
            _dump(raw_lines, f"non-SSE content-type: {ctype}")
            return result(text="", error=f"unexpected content-type: {ctype}")
    else:
        for line in r.iter_lines(decode_unicode=True):
            if not line:
                continue
            if DUMP_ALL:
                raw_lines.append(line)
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if raw in ("", "[DONE]"):
                continue
            try:
                d = json.loads(raw)
            except Exception:
                st["errors"].append(f"bad json: {raw[:120]}")
                continue
            _feed(d, st)

    # The model is sometimes only reported in a response header.
    if not st["model"]:
        for hk in ("x-model-slug", "openai-model", "x-oai-model"):
            hv = r.headers.get(hk)
            if hv:
                st["model"] = hv
                break

    text = (st["snap"] + st["delta"]).strip()

    if DUMP_ALL or not text or not st["model"] or st["errors"]:
        if DUMP_ALL:
            why = "dump_all"
        elif not text:
            why = "empty response"
        elif not st["model"]:
            why = "model slug not found in stream"
        else:
            why = "stream errors"
        _dump(raw_lines, why)

    return result(text=text)


# ---------------- SQLite session store ----------------
class Store:
    def __init__(self, path: str):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS s(sid TEXT PRIMARY KEY, cid TEXT, pid TEXT)"
        )
        self.db.commit()

    def get(self, sid: str):
        with self.lock:
            r = self.db.execute("SELECT cid, pid FROM s WHERE sid=?", (sid,)).fetchone()
        return (r[0], r[1]) if r else (None, None)

    def save(self, sid: str, cid: str, pid: str):
        with self.lock:
            self.db.execute(
                "INSERT INTO s(sid, cid, pid) VALUES(?, ?, ?) "
                "ON CONFLICT(sid) DO UPDATE SET cid=excluded.cid, pid=excluded.pid",
                (sid, cid, pid),
            )
            self.db.commit()

    def delete(self, sid: str):
        with self.lock:
            self.db.execute("DELETE FROM s WHERE sid=?", (sid,))
            self.db.commit()


store = Store(DB)


# ---------------- Flask app ----------------
app = Flask(__name__)

# Pretty-printed JSON responses
app.json.indent = 2
app.json.sort_keys = False
app.json.ensure_ascii = False       # keep unicode readable


@app.errorhandler(requests.RequestException)
def upstream_error(e):
    r = getattr(e, "response", None)
    body = {"error": str(e)}
    if r is not None:
        body["status"] = r.status_code
        body["upstream"] = (r.text or "")[:500]
    return jsonify(body), 502


@app.errorhandler(ValueError)
def bad_request(e):
    return jsonify({"error": str(e)}), 400


def _reply(out: dict, sid: str):
    body = {
        "model": out["model"],
        "response": out["response"],
        "session_id": sid,
        "conversation_id": out["conversation_id"],
        "parent_message_id": out["parent_message_id"],
    }
    if out.get("tool_calls"):
        body["tool_calls"] = out["tool_calls"]
    if out.get("assets"):
        body["assets"] = out["assets"]
    if out.get("warnings"):
        body["warnings"] = out["warnings"]
    if out.get("reset_history"):
        body["reset_history"] = True
    # Surface the real reason instead of an empty or truncated reply
    if out.get("error"):
        body["error"] = out["error"]
    # A tool-only turn (image generation, code run) can legitimately have no text
    ok = out["response"] or out.get("tool_calls") or out.get("assets")
    return jsonify(body), (200 if ok else 502)


def _run(sid: str, **kw):
    cid, pid = store.get(sid) if sid else (None, None)
    out = chat(cid=cid, pid=pid, **kw)
    if out.get("reset_history"):
        store.delete(sid)          # the old ids are dead, do not reuse them
    # Persist the ids for the next turn of the session
    if out["conversation_id"] and out["parent_message_id"]:
        store.save(sid, out["conversation_id"], out["parent_message_id"])
    return out


UI_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")


@app.get("/")
def root():
    """Web UI. index.html must sit next to this file."""
    if os.path.exists(UI_FILE):
        return send_file(UI_FILE)
    return jsonify({"build": BUILD, "ui": "index.html not found next to gpt.py"}), 404


@app.get("/info")
def info():
    return jsonify({
        "build": BUILD,
        "endpoints": {
            "GET /": "web UI (index.html)",
            "GET /info": "this listing",
            "GET /chat": "?message=hi&session_id=...",
            "POST /chat": '{"session_id":"...","messages":[{"role":"user","content":"hi"}]}',
            "POST /reset": '{"session_id":"..."}',
        },
    })


@app.get("/chat")
def chat_get():
    message = (request.args.get("message") or "").strip()
    if not message:
        return jsonify({"error": "message is required"}), 400

    sid = request.args.get("session_id") or uuid4()
    out = _run(sid, message=message)
    return _reply(out, sid)


@app.post("/chat")
def chat_post():
    body = request.get_json(silent=True) or {}
    sid = body.get("session_id") or uuid4()

    out = _run(
        sid,
        messages=body.get("messages"),
        message=body.get("message"),
        model=body.get("model") or "auto",
        system_hints=body.get("system_hints") or [],
    )
    return _reply(out, sid)


@app.post("/reset")
def reset():
    body = request.get_json(silent=True) or {}
    sid = body.get("session_id")
    if not sid:
        return jsonify({"error": "session_id required"}), 400
    store.delete(sid)
    return jsonify({"reset": True, "session_id": sid})


if __name__ == "__main__":
    print(f"[build] {BUILD}")
    app.run(host="0.0.0.0", port=8001)

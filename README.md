# gpt.py — local HTTP wrapper for the ChatGPT mobile backend

A small Flask service that turns one HTTP call into a chat turn: it prepares a
conduit token, fetches a sentinel token, posts the turn, and parses the SSE
stream back into plain JSON. Sessions, message history and tool output are
handled for you.

Build stamp: `gpt.py 2026-11-20.11` — the running server prints it on startup and
`GET /` returns it as `build`. Check that first whenever something looks stale.

---

## 1. Install and run

```bash
pip install flask requests
python gpt.py
```

Keep `gpt.py` and `index.html` in the **same folder** — the server serves that
page at `/`. The server listens on `http://0.0.0.0:8000`; open
<http://127.0.0.1:8000/> in a browser for the chat UI. A SQLite file `cgpt.db` is
created next to the script to store session state.

Environment variables (all optional):

| Variable | Default | Meaning |
|---|---|---|
| `SSE_RAW_LOG` | `sse_last.log` | Where the raw stream is written when a reply cannot be parsed |
| `SSE_DUMP_ALL` | unset | `1` = dump the raw stream of **every** request to that file |
| `DEVICE_ID` | from `device.id` | Device id sent as `oai-device-id` / `chatgpt-account-id`. Generated once and written to `device.id` next to the script |
| `CHATGPT_TOKEN` | unset | Bearer token added as `Authorization`. Also read from `OPENAI_AUTH` |

**`device.id` matters.** The server files conversations under the device id, so
it has to stay the same between turns. Delete `device.id` only if you want to
look like a brand-new install (it also orphans your existing conversations).

---

## 2. Endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | Web chat UI (`index.html`) |
| `GET` | `/info` | Endpoint list + build stamp as JSON |
| `GET` | `/chat?message=...&session_id=...` | One-line chat, keeps no history unless you pass `session_id` |
| `POST` | `/chat` | Chat with full message history and model choice |
| `POST` | `/reset` | Forget a session's conversation ids |

---

## 3. Web UI

Open <http://127.0.0.1:8000/> — that is `index.html`, served by the same Flask
app, so no CORS and no second server. The whole interface is in English and laid
out like ChatGPT: sidebar on the left, one centered thread, composer at the
bottom.

- **Sidebar** — every chat you start is listed under **Recent**, newest first,
  with the first message as its title. Chats and their messages live in
  `localStorage`, so they survive a refresh; click one to reopen it, hover and
  press `×` to delete it (that also calls `/reset` for its session). **New chat**
  starts a fresh thread.
- **Chat** — Enter sends, Shift+Enter adds a line. Your messages are right-aligned
  bubbles; replies are plain full-width text with a small avatar, and hovering a
  reply shows **Copy** for the whole answer.
- **Markdown** — headings `#`–`######`, **bold**, *italic*, ~~strike~~, inline
  `code`, links, bare URLs autolinked, bullet and numbered lists (nested, plus
  `- [x]` task lists), block quotes `>` (nested too), pipe tables, horizontal
  rules `---`, and fenced code blocks with a language label and their own
  **Copy** button. Widget markup the model streams into its text (`<box>`,
  `<button>`, ...) is stripped, words kept; tags inside code and code blocks are
  left alone.
- **Tool calls** — every tool the server ran appears as a collapsible card under
  the reply, with its input and output. Generated files show as `file-service://`
  chips.
- **Warnings and errors** — a stale conversation shows an amber note (the turn is
  retried automatically), and failures show a red card with the HTTP status and
  the readable upstream message, never swallowed.
- **Mobile** — the sidebar becomes a drawer behind the ☰ button, the scrim or
  `Esc` closes it, and the layout is tuned for a 360 px screen.
- The header pill shows the model the backend reported; the sidebar footer shows
  the build stamp from `/info`.

---`, and
  fenced code blocks with a language label and a **Copy** button. Widget markup
  that the model streams into its text (`<box>`, `<button>`, ...) is stripped,
  words kept; tags inside code blocks and inline code are left alone.
- **Tool calls** — every tool the server ran appears as a collapsible card under
  the reply, with its input and output. Generated files show as `file-service://`
  chips.
- **Sessions** — the `session_id` is kept in `localStorage`, so a refresh
  continues the same conversation. **New** clears it and calls `/reset`.
- **Errors** — shown as a red card with the HTTP status and the upstream body,
  never swallowed.
- The top-right pill shows the model the backend reported, and the header shows
  the build stamp from `/info`.

---

## 4. Quick start

### Simplest call

```bash
curl "http://127.0.0.1:8000/chat?message=made%20simple%20javascript"
```

```json
{
  "model": "gpt-6",
  "response": "Sure! Here is a simple JavaScript example:\n\n...",
  "session_id": "1d9c6188-5fd5-464e-a22a-7e9812fb0f4b",
  "conversation_id": "68f...",
  "parent_message_id": "9a1..."
}
```

Save the returned `session_id` and pass it on the next call — the service then
remembers `conversation_id` and `parent_message_id` for you.

```bash
curl "http://127.0.0.1:8000/chat?message=now%20in%20python&session_id=1d9c6188-5fd5-464e-a22a-7e9812fb0f4b"
```

### Same thing in Python

```python
import requests

BASE = "http://127.0.0.1:8000"
sid = None

def ask(text):
    global sid
    r = requests.get(f"{BASE}/chat", params={"message": text, "session_id": sid or ""})
    data = r.json()
    sid = data.get("session_id", sid)
    if r.status_code != 200:
        raise RuntimeError(data)
    return data["response"]

print(ask("made simple javascript"))
print(ask("now explain it to a beginner"))
```

---

## 5. Full history with `POST /chat`

```bash
curl -X POST http://127.0.0.1:8000/chat \
  -H "Content-Type: application/json" \
  -d '{
    "messages": [
      {"role": "system", "content": "Answer in short, plain English."},
      {"role": "user", "content": "hi"},
      {"role": "assistant", "content": "Hello! How can I help?"},
      {"role": "user", "content": "made simple javascript"}
    ]
  }'
```

Request fields (all optional except a message):

| Field | Type | Notes |
|---|---|---|
| `messages` | array | OpenAI-style list, see the message format below |
| `message` | string | Shorthand for a single user message |
| `session_id` | string | Continue an existing conversation |
| `model` | string | Default `auto` — the server picks the model |
| `system_hints` | array | Passed straight through, e.g. `["search"]` for web search |

**Important:** with a `session_id` that already has history, send **only the new
messages**. The backend appends to the stored conversation; re-sending the whole
history duplicates it. Without a `session_id`, send the whole history and it
starts a fresh conversation.

### Message format

```json
{"role": "user", "content": "plain text"}
```

`content` can also be a parts list, which is joined with newlines:

```json
{"role": "user", "content": [{"type": "text", "text": "line one"},
                             {"type": "text", "text": "line two"}]}
```

Roles understood: `user`, `assistant`, `system` (or `developer`), `tool`.
For `tool` messages set `"name": "python"` (or the tool name). For an assistant
message that is a tool call, set `"recipient": "python"`.

---

## 6. Tool calls and generated files

When the server runs a tool (python, browsing, image generation), the reply
carries what ran and what came back:

```json
{
  "model": "gpt-6",
  "response": "2 + 2 is 4. Here is your cube: ...",
  "tool_calls": [
    {
      "name": "python",
      "content_type": "code",
      "arguments": "print(2+2)",
      "output": "4",
      "status": "finished_successfully",
      "result": {"code": "print(2+2)", "messages": ["4"]}
    },
    {
      "name": "dalle",
      "content_type": "text",
      "arguments": "a red cube on a white background",
      "output": {"content_type": "image_asset_pointer", "asset_pointer": "file-service://file-IMG"},
      "status": "finished_successfully",
      "result": null
    }
  ],
  "assets": ["file-service://file-IMG"]
}
```

`tool_calls` and `assets` appear only when there is something to report. Empty
internal messages (the server's own `recipient: "all"` / `"assistant"` plumbing)
are skipped, so you do not get blank cards.
`assets` holds file pointers produced during the turn (generated images and
files). To continue a conversation with a tool result you supply yourself:

```json
{"messages": [
  {"role": "assistant", "recipient": "python", "content": "print(1)"},
  {"role": "tool", "name": "python", "content": "1"},
  {"role": "user", "content": "thanks, and in JavaScript?"}
]}
```

**Not supported:** official-style custom function calling. This backend has no
`tools` field and no client round-trip — the server runs its own tools. You can
read what it ran, you cannot hand it your own functions.

**Not supported: uploading your own files or images.** That feature was removed
on request — this API's file upload finalize call is refused, so attachments
could never be sent reliably. Chat, history, tool output and sessions all work;
`POST /upload` no longer exists, and the UI has no paperclip.

---

## 7. Reset a session

```bash
curl -X POST http://127.0.0.1:8000/reset \
  -H "Content-Type: application/json" \
  -d '{"session_id": "1d9c6188-5fd5-464e-a22a-7e9812fb0f4b"}'
```

---

## 8. Responses and errors

Successful reply: HTTP `200` with `model`, `response`, `session_id`,
`conversation_id`, `parent_message_id`, plus `tool_calls` / `assets` / `warnings`
when present. `reset_history: true` means the stored conversation was rejected by
the server and this reply started a fresh one (see section 10).

| Status | Meaning | Body |
|---|---|---|
| `400` | Missing message, or a message without `role`, or an image part with no pointer/URL | `{"error": "..."}` |
| `502` | Upstream rejected the call | `{"error": "...", "status": 401, "upstream": "..."}` |
| `502` | Turn produced no text and no tool output | normal body plus `error` |

A `502` with an `upstream` body is the server's own message — read it, it usually
says exactly what is wrong (auth, rate limit, retired model). Errors are never
swallowed: nothing is hidden in an empty `catch`.

---

## 9. When the reply comes back truncated or empty

The stream is written to `SSE_RAW_LOG` (default `sse_last.log`) whenever parsing
fails, the text is empty, the model slug is missing, or the stream reported an
error. To capture everything:

```bash
SSE_DUMP_ALL=1 python gpt.py
```

Send one request, then read `sse_last.log` — it holds the exact event shapes the
server used. That file is what to look at (or share) when a turn misbehaves.

---

## 10. Garbled replies and two errors you will hit

### Reply looks like `...hosting."}}>Find my best hosting</button></box>`

Two things were happening, both fixed:

- The server keeps streaming **after** the finished answer — widget, hidden and
  tool messages — and those chunks were being glued onto the reply. Now a
  finished answer snapshot *seals* the text: later chunks are ignored, and the
  answer is exactly what the server finished with. A snapshot that is still
  streaming (`status: "in_progress"`) keeps accepting chunks as before.
- The same messages were also being recorded as tool calls, which produced the
  blank `TOOL all`, `TOOL assistant`, `TOOL web.run` cards. Entries with no
  input and no result are dropped now.

The `<box>` / `<button>` tags themselves are the model's canvas widget. The UI
drops the tags and keeps the words, so you read "Find my best hosting" instead of
raw markup. The API still returns the text as the server sent it.

### `502 — Conversation not found`

```
{"detail":{"message":"Conversation not found"},"can_retry":false}
```

The `conversation_id` you sent does not exist for the device id being used. Two
causes, both handled now:

- **Device id changed between turns.** Fixed: the id is generated once, stored in
  `device.id`, and reused for every request. Do not pass a random `DEVICE_ID`.
- **The conversation is genuinely gone** (deleted, or the account changed). The
  wrapper retries the turn once without `conversation_id` / `parent_message_id`,
  clears the stored ids, and answers normally with
  `"reset_history": true` and a `warnings` line. The UI shows it as an amber note.
  You lose that conversation's server-side history, but the session keeps working.

---

## 11. Caveats

- This talks to `android.chat.openai.com`, a **private mobile API**, not a public
  one. It is against OpenAI's terms of service, it can change or stop without
  notice, and accounts can be flagged. Do not build anything you depend on
  without the official API and a key.
- By default this file sends **no `Authorization` header** — only device and
  package headers. If the upstream answers `401` on a specific call, set
  `CHATGPT_TOKEN` so every request carries a bearer token.
- The response is returned after the turn finishes. There is no token-by-token
  streaming to your client yet.
- `parent_message_id` is taken from the last assistant message of the turn; if
  the server sends an extra hidden assistant message, the next turn may need a
  different parent id. Check `conversation_id` / `parent_message_id` in the reply
  if a follow-up looks disconnected.

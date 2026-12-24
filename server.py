#!/usr/bin/env python3
"""
Anam + Sprinklr relay server (Python standard library only, no installs).

What it does
  1. POST /sprinklr/webhook   Sprinklr Message webhook lands here. Brand/bot replies
                              are pulled out and pushed to every open demo page.
  2. GET  /events             Server-Sent Events stream the demo page listens on.
  3. POST /api/anam-token     Mints a fresh Anam session token with the API key kept
                              on the server, so nobody pastes tokens or keys in the page.
  4. GET  /                   Serves the demo page (index.html next to this file).
  5. POST /api/test-reply     Simulates a bot reply: {"text": "..."}.
  6. GET  /debug/webhooks     Last 20 raw webhook payloads, to check field names.

Run
  export ANAM_API_KEY=...            # required for /api/anam-token
  export WEBHOOK_SECRET=some-long-random-string   # recommended
  python3 server.py                  # listens on http://localhost:8000

Then expose it publicly (for example `ngrok http 8000` or
`cloudflared tunnel --url http://localhost:8000`) and point the Sprinklr
Message webhook at:  https://<public-host>/sprinklr/webhook?secret=<WEBHOOK_SECRET>
"""

import json
import os
import queue
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# ---------------------------------------------------------------- settings
PORT = int(os.environ.get("PORT", "8000"))
HOST = os.environ.get("HOST", "0.0.0.0")
ANAM_API_KEY = os.environ.get("ANAM_API_KEY", "")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
# Optional: only relay messages whose payload mentions this live chat account/app id.
SPRINKLR_ACCOUNT_FILTER = os.environ.get("SPRINKLR_ACCOUNT_FILTER", "")
# Optional: dotted path to the reply text if auto-detection picks the wrong field,
# e.g. "payload.content.text". Check /debug/webhooks to find it.
TEXT_PATH = os.environ.get("TEXT_PATH", "")
# Optional: dotted path + value that marks a brand/bot message, e.g. "payload.brandPost=true".
BRAND_RULE = os.environ.get("BRAND_RULE", "")

PERSONA_CONFIG = {
    "name": "Cara",
    "avatarId": os.environ.get("ANAM_AVATAR_ID", "071b0286-4cce-4808-bee2-e642f1062de3"),
    "avatarModel": os.environ.get("ANAM_AVATAR_MODEL", "cara-4.1-express"),
    "voiceId": os.environ.get("ANAM_VOICE_ID", "de23e340-1416-4dd8-977d-065a7ca11697"),
    # CUSTOMER_CLIENT_V1 = Anam's own LLM is off; the avatar only says what we send.
    "llmId": "CUSTOMER_CLIENT_V1",
    "systemPrompt": "You are a helpful AI assistant.",
}

HERE = Path(__file__).resolve().parent
PAGE = HERE / "index.html"

# ---------------------------------------------------------------- state
subscribers: "set[queue.Queue]" = set()
subs_lock = threading.Lock()
recent_webhooks: deque = deque(maxlen=20)
recent_texts: dict = {}  # text -> time, drops duplicate deliveries / retries
recent_lock = threading.Lock()


def broadcast(event: str, data: dict) -> int:
    msg = f"event: {event}\ndata: {json.dumps(data)}\n\n"
    with subs_lock:
        targets = list(subscribers)
    for q in targets:
        q.put(msg)
    return len(targets)


# ---------------------------------------------------------------- payload parsing
def get_path(obj, path):
    for part in path.split("."):
        if isinstance(obj, list):
            try:
                obj = obj[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(obj, dict):
            obj = obj.get(part)
        else:
            return None
    return obj


TEXT_KEYS = ("text", "message", "body", "content")
USER_HINTS = ("user", "customer", "visitor", "fan", "inbound", "received")
BRAND_HINTS = ("brand", "bot", "agent", "outbound", "sent")


def _looks_brand(node: dict):
    """Return True (brand/bot), False (customer) or None (unknown) for one message object."""
    if BRAND_RULE:
        path, _, want = BRAND_RULE.partition("=")
        val = get_path(node, path)
        if val is not None:
            return str(val).lower() == want.lower()
    for key in ("brandPost", "isBrandPost", "fromBrand", "isBot", "sentByBrand"):
        if isinstance(node.get(key), bool):
            return node[key]
    for key in ("isSentByUser", "sentByUser", "fromCustomer", "isCustomer"):
        if isinstance(node.get(key), bool):
            return not node[key]
    for key in ("senderType", "sender_type", "role", "direction", "authorType", "messageType"):
        val = str(node.get(key, "")).lower()
        if val:
            if any(h in val for h in BRAND_HINTS):
                return True
            if any(h in val for h in USER_HINTS):
                return False
    for key in ("sender", "author", "from", "senderProfile"):
        sub = node.get(key)
        if isinstance(sub, dict):
            got = _looks_brand(sub)
            if got is not None:
                return got
    return None


def _text_of(node: dict):
    for key in TEXT_KEYS:
        val = node.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            inner = _text_of(val)
            if inner:
                return inner
    return None


def extract_replies(payload):
    """Find brand/bot message texts anywhere in a webhook payload."""
    if TEXT_PATH:
        txt = get_path(payload, TEXT_PATH)
        root_brand = _looks_brand(payload) if isinstance(payload, dict) else None
        return [txt.strip()] if isinstance(txt, str) and txt.strip() and root_brand is not False else []

    found = []

    def walk(node, depth=0, inherited=None):
        if depth > 10:
            return
        if isinstance(node, list):
            for item in node:
                walk(item, depth + 1, inherited)
            return
        if not isinstance(node, dict):
            return
        brand = _looks_brand(node)
        if brand is None:
            brand = inherited
        txt = _text_of(node)
        if txt and brand is True:
            found.append(txt)
            return
        for val in node.values():
            if isinstance(val, (dict, list)):
                walk(val, depth + 1, brand)

    walk(payload)
    # keep order, drop repeats inside one payload
    return list(dict.fromkeys(found))


def is_duplicate(text: str) -> bool:
    now = time.time()
    with recent_lock:
        for t, ts in list(recent_texts.items()):
            if now - ts > 20:
                del recent_texts[t]
        if text in recent_texts:
            return True
        recent_texts[text] = now
        return False


# ---------------------------------------------------------------- Anam token
def mint_anam_token():
    if not ANAM_API_KEY:
        raise RuntimeError("ANAM_API_KEY is not set on the server.")
    req = urllib.request.Request(
        "https://api.anam.ai/v1/auth/session-token",
        data=json.dumps({"personaConfig": PERSONA_CONFIG}).encode(),
        headers={"Authorization": f"Bearer {ANAM_API_KEY}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Anam returned {e.code}: {e.read().decode()[:300]}") from None
    token = body.get("sessionToken")
    if not token:
        raise RuntimeError("Anam response had no sessionToken.")
    return token


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "AnamSprinklrRelay/1.0"

    def log_message(self, fmt, *args):
        print(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}")

    def _send(self, code, body=b"", ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, indent=1).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {"_raw": raw.decode("utf-8", "replace")}

    def _secret_ok(self, qs):
        if not WEBHOOK_SECRET:
            return True
        given = (qs.get("secret") or [""])[0] or self.headers.get("X-Webhook-Secret", "")
        return given == WEBHOOK_SECRET

    # ----- GET
    def do_GET(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)

        if url.path in ("/", "/index.html"):
            if not PAGE.exists():
                return self._send(404, "index.html not found next to server.py", "text/plain")
            return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")

        if url.path == "/events":
            return self._sse()

        if url.path == "/sprinklr/webhook":
            # Some webhook setups verify the URL with a GET; echo any challenge back.
            challenge = (qs.get("challenge") or qs.get("hub.challenge") or [""])[0]
            return self._send(200, challenge or "ok", "text/plain")

        if url.path == "/debug/webhooks":
            if not self._secret_ok(qs):
                return self._send(403, {"error": "bad secret"})
            return self._send(200, list(recent_webhooks))

        if url.path == "/health":
            with subs_lock:
                n = len(subscribers)
            return self._send(200, {"ok": True, "pages_listening": n, "anam_key_set": bool(ANAM_API_KEY)})

        return self._send(404, {"error": "not found"})

    def _sse(self):
        q: queue.Queue = queue.Queue()
        with subs_lock:
            subscribers.add(q)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            self.wfile.write(b"event: hello\ndata: {}\n\n")
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                    self.wfile.write(msg.encode())
                except queue.Empty:
                    self.wfile.write(b": keep-alive\n\n")  # stops tunnels closing idle streams
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with subs_lock:
                subscribers.discard(q)

    # ----- POST
    def do_POST(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)

        if url.path == "/sprinklr/webhook":
            if not self._secret_ok(qs):
                return self._send(403, {"error": "bad secret"})
            payload = self._json_body()
            recent_webhooks.append({"received": time.strftime("%H:%M:%S"), "payload": payload})
            if SPRINKLR_ACCOUNT_FILTER and SPRINKLR_ACCOUNT_FILTER not in json.dumps(payload):
                return self._send(200, {"relayed": 0, "reason": "account filter"})
            relayed = 0
            for text in extract_replies(payload):
                if not is_duplicate(text):
                    broadcast("reply", {"text": text, "source": "sprinklr-webhook"})
                    relayed += 1
            print(f"  webhook: relayed {relayed} reply(s)")
            # Always 200 quickly so Sprinklr doesn't retry.
            return self._send(200, {"relayed": relayed})

        if url.path == "/api/anam-token":
            try:
                return self._send(200, {"sessionToken": mint_anam_token()})
            except Exception as e:  # noqa: BLE001
                return self._send(502, {"error": str(e)})

        if url.path == "/api/test-reply":
            text = str(self._json_body().get("text", "")).strip() or "This is a test reply from the relay server."
            n = broadcast("reply", {"text": text, "source": "test"})
            return self._send(200, {"sent_to_pages": n})

        return self._send(404, {"error": "not found"})


def main():
    if not ANAM_API_KEY:
        print("Warning: ANAM_API_KEY not set. /api/anam-token will fail; you can still paste a token in the page.")
    if not WEBHOOK_SECRET:
        print("Warning: WEBHOOK_SECRET not set. Anyone who finds the webhook URL can make the avatar talk.")
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    print(f"Relay running on http://localhost:{PORT}  (webhook: /sprinklr/webhook, stream: /events)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()

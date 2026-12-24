# Anam + Sprinklr relay

Brizzy's replies reach the Anam avatar automatically:

```
Customer speaks → Anam → page → Sprinklr chat (MSG_PUBLISH)
Brizzy replies  → Sprinklr Message webhook → server.py → page (live stream) → Anam speaks
```

Python 3.8+ only. Nothing to install.

## 1. Run the server

macOS / Linux:
```bash
export ANAM_API_KEY="8db293c863f221634ae6c281501fd9e3df735734843476d1dd2be5d64c361eba"
export WEBHOOK_SECRET="any-long-random-string"
python3 server.py
```
Windows (PowerShell):
```powershell
$env:ANAM_API_KEY="your-new-anam-key"; $env:WEBHOOK_SECRET="any-long-random-string"; python server.py
```
Open http://localhost:8000. The server creates Anam session tokens itself, so Postman is no longer needed and the key stays on the server.

## 2. Make it reachable from Sprinklr

Sprinklr has to be able to reach the server, so open a public tunnel:
```bash
ngrok http 8000            # or: cloudflared tunnel --url http://localhost:8000
```
Open the demo from the **https tunnel URL**, not localhost. Check that the live chat app's allowed domains include that host.

## 3. Add the Sprinklr webhook

Settings → API / Webhooks → Add Webhook:
- Entity: **Message** (message created / outbound)
- URL: `https://<tunnel-host>/sprinklr/webhook?secret=<WEBHOOK_SECRET>`
- Limit it to the live chat account for app `6b0295849bce9002756c3cc0_app_2621842`, if the form allows it.

## 4. Test

1. Click **Test relay** on the page. Anam should say the test line, which proves server → page → Anam works.
2. Send a chat message and wait for Brizzy to answer. Then open
   `https://<tunnel-host>/debug/webhooks?secret=<WEBHOOK_SECRET>` to see the raw payloads Sprinklr sent.

## If replies don't come through

The server detects bot/brand messages from common fields (`brandPost`, `isSentByUser`, `senderType`, …) and finds text in `text` / `message` / `content` / `body`. If Sprinklr's payload uses different names, read the field names from `/debug/webhooks` and set:

| Variable | Example | Purpose |
|---|---|---|
| `TEXT_PATH` | `payload.content.text` | Exact path to the reply text |
| `BRAND_RULE` | `payload.brandPost=true` | Field and value that mark a bot/brand message |
| `SPRINKLR_ACCOUNT_FILTER` | `2621842` | Only relay payloads that contain this ID |
| `PORT` | `8000` | Listening port |
| `ANAM_AVATAR_ID`, `ANAM_VOICE_ID`, `ANAM_AVATAR_MODEL` | | Change the persona |

## Notes
- Every page that has the demo open receives every reply. That's fine for a one-person demo. For several people at once, route by conversation ID.
- The customer's own message is never spoken back, even if the webhook reports it too.
- The page still works with an `ANAM_AI_REPLY` bot event and with manual paste.
- Revoke the Anam API key that was shared earlier and use a new one.

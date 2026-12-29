# Soketi Connection Guide

How this API connects to Soketi, and how to reuse the same server from another app.

## Overview

Soketi is an open-source **Pusher-compatible** realtime server hosted behind a DigitalOcean load balancer at **`stream.4geeks.ai`**.

This API uses the Python `pusher` package pointed at our Soketi host (not Pusher Cloud).

| Transport | Purpose |
|-----------|---------|
| **Django Channels** (`/ws/notification`) | In-app notifications |
| **Soketi** (Pusher protocol) | Survey events to users |

**Client:** `breathecode/feedback/services/pusher_service.py`  
**Settings:** `SOKETI_*` in `breathecode/settings.py`  
**Connectivity check:** `test_pusher_connection.py`

## Environment variables

| Variable | Role | Notes |
|----------|------|-------|
| `SOKETI_APP_ID` | App id on the Soketi server | Required |
| `SOKETI_KEY` | Public key | Frontend + backend |
| `SOKETI_SECRET` | Secret | **Server-side only** |
| `SOKETI_HOST` | Hostname | Default: `stream.4geeks.ai` |
| `SOKETI_PORT` | Port | Usually `443` |

Copy the same `SOKETI_*` values from Heroku / your secrets store into the other app.

## Channel & event convention (surveys)

- **Channel:** `public-user-{user_id}`
- **Event:** `survey`
- **Payload:**

```json
{
  "survey_response_id": 123,
  "questions": [],
  "trigger_context": {}
}
```

Channels are **public**, so no private-channel auth endpoint is required for this use case.

## Connect from another app

Use the **same** `app_id`, `key`, `secret`, and host to share the same Soketi app.

### Backend (Python) — publish

```python
import os
import pusher

client = pusher.Pusher(
    app_id=os.environ["SOKETI_APP_ID"],
    key=os.environ["SOKETI_KEY"],
    secret=os.environ["SOKETI_SECRET"],
    ssl=True,
    host=os.environ.get("SOKETI_HOST", "stream.4geeks.ai"),
    port=int(os.environ.get("SOKETI_PORT", "443")),
)

client.trigger("public-user-123", "my-event", {"hello": "world"})
```

### Frontend (`pusher-js`) — subscribe

```js
import Pusher from "pusher-js";

const pusher = new Pusher(process.env.NEXT_PUBLIC_SOKETI_KEY, {
  wsHost: "stream.4geeks.ai",
  wsPort: 443,
  wssPort: 443,
  forceTLS: true,
  enabledTransports: ["ws", "wss"],
  disableStats: true,
  cluster: "", // required by the lib; unused with custom host
});

const channel = pusher.subscribe(`public-user-${userId}`);
channel.bind("survey", (data) => {
  // handle survey payload
});
```

Frontend only needs the **key** + host. Never expose `SOKETI_SECRET` in the browser.

## Notes

1. Same app credentials share the same channel namespace (e.g. `public-user-42`).
2. To only receive survey events: subscribe to `public-user-{userId}` and bind `survey`.
3. For new event types, choose your own event name (and optionally channel convention).
4. Test connectivity from this repo: `poetry run python test_pusher_connection.py`

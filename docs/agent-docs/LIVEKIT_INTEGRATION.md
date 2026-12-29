# LiveKit Integration — 4Geeks / BreatheCode API

Technical deep-dive of how LiveKit powers online event livestreams in the BreatheCode platform (4Geeks). Written for engineering reference and as a portfolio artifact demonstrating hands-on LiveKit platform knowledge.

---

## 1. Executive summary

4Geeks runs a multi-academy education platform. Online workshops and community events need reliable realtime A/V rooms without locking every academy into a single SaaS vendor.

We integrated **LiveKit** as a first-class **meeting / livestream provider** for the Events domain, alongside Daily.co and optional custom/`live_stream_url` flows. Academies can choose LiveKit as their default provider; staff can also request LiveKit per event via `meeting_provider=livekit`.

What we built on top of LiveKit:

| Capability | How we use LiveKit |
|---|---|
| Room provisioning | Room Service `CreateRoom` over Twirp/HTTP |
| Credential health checks | Room Service `ListRooms` with a short-lived admin JWT |
| Participant join | Server-minted access tokens (HS256 JWT + `video` grants) |
| Client connection | WebSocket `LIVEKIT_URL` / per-academy `livekit_url` handed to the Meet UI |
| Meet frontend | `LIVEKIT_MEET_URL` room URLs (`…/rooms/event-{id}`) with token + `serverUrl` query params |
| Multi-tenancy | Global env defaults **or** per-academy LiveKit credentials on `AcademyEventSettings` |
| Async room create | Celery task so HTTP event-create stays non-blocking after URL assignment |

**Core product mapping:** one online `Event` → one LiveKit room named `event-{id}` → attendees join through authenticated API flows that mint scoped tokens.

---

## 2. Why LiveKit (product & architecture rationale)

LiveKit fits this product for several reasons that matter in a multi-tenant education API:

1. **Open SFU model** — LiveKit is a Selective Forwarding Unit architecture. We treat rooms as first-class server objects we can pre-create, size (`max_participants`), and time out (`empty_timeout`), rather than only minting opaque third-party URLs.
2. **Explicit auth surface** — Access is gated by short-lived JWTs signed with the API secret, with fine-grained `video` grants (`roomJoin`, `canPublish`, `canSubscribe`, room name). That maps cleanly onto our existing Django auth + event entitlement checks.
3. **Self-host / BYO server friendly** — Credentials and URLs are configurable globally *or* per academy, so an academy can point at its own LiveKit deployment without code forks.
4. **Clear split of concerns** — HTTP Room Service API for control plane; WebSocket URL for media plane; Meet URL for the human UI. Our client encodes that split explicitly.
5. **Vendor portability** — Events already supported Daily.co. Adding LiveKit as a peer provider (`AcademyEventSettings.default_meeting_provider`) keeps conference generation pluggable instead of hard-coding one vendor.

We did **not** pull in the official Python server SDK for the first cut. The admin client speaks LiveKit’s **Twirp JSON** Room Service endpoints directly and mints tokens with PyJWT — useful familiarity with the wire protocol LiveKit SDKs wrap.

---

## 3. LiveKit platform concepts we actually use

### 3.1 Rooms

A LiveKit **room** is the media session container. We:

- Name rooms deterministically: `event-{event.id}` via `build_room_name(event)`.
- Pre-create rooms so limits exist before the first participant connects.
- Set `empty_timeout=900` (15 minutes) — room can close after sitting empty.
- Set `max_participants=300` — aligned with workshop / community livestream scale.

### 3.2 Participants & identity

Participant **identity** is the platform username (`str(user.username)`). Display **name** is `first + last`, falling back to email. That identity is the JWT `sub` claim and is returned from the token API so clients can correlate UI state with the LiveKit participant.

### 3.3 Access tokens (Video grants)

We mint LiveKit access tokens as HS256 JWTs:

| Claim | Role |
|---|---|
| `iss` | LiveKit API key |
| `sub` | Participant identity |
| `name` | Display name in the room |
| `nbf` / `exp` | Clock-skew buffer (−5s) and short TTL (**20 minutes** for join tokens; **1 minute** for credential probes) |
| `video.room` | Exact room name allowed |
| `video.roomJoin` | Permission to join |
| `video.canPublish` / `canSubscribe` | A/V publish & subscribe |

Signing key material is the LiveKit **API secret**. Tokens are never long-lived session cookies; clients must re-request as needed.

Admin / service calls use either:

- **HTTP Basic** `base64(api_key:api_secret)` for `CreateRoom`, or
- A **Bearer** JWT with `video.roomList: true` for `ListRooms` credential validation.

### 3.4 Control plane vs media plane vs Meet UI

LiveKit deployments expose multiple URLs; our config models that faithfully:

| Config | Purpose |
|---|---|
| `LIVEKIT_HTTP_URL` / `livekit_http_url` | Room Service Twirp base (API → LiveKit server) |
| `LIVEKIT_URL` / `livekit_url` | Client WebSocket / WebRTC signaling URL (`serverUrl` in token responses) |
| `LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET` (or academy fields) | Keypair for Twirp auth + token signing |
| `LIVEKIT_MEET_URL` | Hosted Meet (or compatible) frontend base → `/{meet}/rooms/{room}` |

This separation is intentional: the Django API talks HTTP Twirp to provision; browsers connect to the LiveKit server URL with a token; humans land on a Meet-style UI that consumes that token.

### 3.5 Twirp Room Service

Implemented endpoints:

```text
POST {http_url}/twirp/livekit.RoomService/CreateRoom
POST {http_url}/twirp/livekit.RoomService/ListRooms
```

`CreateRoom` payload:

```json
{
  "name": "event-123",
  "empty_timeout": 900,
  "max_participants": 300
}
```

Callers treat create as **best-effort idempotent**: if the room already exists and LiveKit returns an error, `ensure_livekit_room_for_event` swallows it and still returns the Meet URL. That matches realtime systems where “ensure exists” is safer than failing a workshop because the room was pre-warmed twice.

---

## 4. System architecture

```text
┌──────────────────┐     create_meet=true      ┌────────────────────────────┐
│ Staff / Admin UI │  meeting_provider=livekit │  BreatheCode Django API    │
│ (academy staff)  │ ─────────────────────────►│  Events views + serializers│
└──────────────────┘                           └─────────────┬──────────────┘
                                                             │
                     ┌───────────────────────────────────────┼────────────────┐
                     │                                       │                │
                     ▼                                       ▼                ▼
           ┌─────────────────┐                   ┌──────────────────┐  ┌──────────────┐
           │ Assign          │                   │ validate_creds   │  │ Celery task  │
           │ live_stream_url │                   │ ListRooms JWT    │  │ CreateRoom   │
           │ Meet/rooms/…    │                   └─────────┬────────┘  └──────┬───────┘
           └─────────────────┘                             │                  │
                                                           ▼                  ▼
                                                    ┌─────────────────────────────┐
                                                    │ LiveKit Server (SFU)        │
                                                    │ Room Service + Signaling    │
                                                    └──────────────▲──────────────┘
                                                                   │ WebRTC / WS
┌──────────────────┐   check-in / token API   ┌───────────────────┴──────────────┐
│ Learner / Host   │ ────────────────────────►│ Token mint (HS256 video grants)  │
│ browser          │ ◄── token + serverUrl ───│ Redirect → Meet URL?token&…      │
└────────┬─────────┘                          └──────────────────────────────────┘
         │
         ▼
┌──────────────────┐
│ LiveKit Meet UI  │  connects with token → LiveKit room event-{id}
└──────────────────┘
```

**Provider selection order** when `create_meet=true` and no explicit `live_stream_url`:

1. Request `meeting_provider` (`daily` | `livekit`)
2. Else `AcademyEventSettings.default_meeting_provider`
3. Else `DEFAULT_MEETING_PROVIDER` env (defaults to `daily`)

LiveKit is therefore both a **platform default option** and a **per-event override**.

---

## 5. Multi-tenant configuration

### 5.1 Model: `AcademyEventSettings`

Each academy may store:

- `default_meeting_provider` — `daily` | `livekit`
- `livekit_http_url` — Twirp/HTTP base
- `livekit_api_key` / `livekit_api_secret` — auth & signing
- `livekit_url` — client media/signaling URL

Validation rule: **all-or-nothing**. If any LiveKit field is set, all four must be set. That prevents half-configured academies from minting tokens against the wrong server.

### 5.2 Client resolution: `LiveKitAdmin`

`breathecode/services/livekit/client.py` resolves credentials in this order:

1. Explicit constructor args
2. Else academy’s `AcademyEventSettings` (when `academy=` is passed)
3. Else process environment (`LIVEKIT_HTTP_URL`, `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`)

Missing required values raise configuration errors early (fail closed).

### 5.3 Why this matters

Education customers sometimes want:

- Shared 4Geeks-hosted LiveKit (env defaults), or
- Academy-owned / region-specific LiveKit (per-tenant settings)

The same Events code path supports both without branching the product UX.

---

## 6. Lifecycle: create → open → join → (optional) record

### 6.1 Event create / update (staff)

On `POST/PUT` academy event with `online_event` + `create_meet`:

**LiveKit path**

1. Require `LIVEKIT_MEET_URL`.
2. Persist `live_stream_url = {LIVEKIT_MEET_URL}/rooms/event-{id}` immediately so the event is joinable in product data even before the SFU room object exists.
3. `LiveKitAdmin(academy=…).validate_credentials()` — short `ListRooms` probe with `roomList` grant.
4. Enqueue `create_livekit_room_for_event.delay(event.id)` (Celery).

**Why assign the URL before CreateRoom?**  
The Meet URL is deterministic from room name. Learners and calendar copy need a stable link. Room object creation is an SFU-side concern we can finish asynchronously; token minting still needs a live server, which the credential probe guards.

### 6.2 Celery: `create_livekit_room_for_event`

- Loads the event by id (one instance per task — Celery hygiene).
- Skips non-online events.
- Calls `ensure_livekit_room_for_event` → `CreateRoom`.
- If `live_stream_url` is still empty, persists the Meet URL.

### 6.3 Room open window (token API)

`POST /v1/events/event/<event_id>/livekit/token` (authenticated):

- Rejects joins earlier than **10 minutes before** `event.starting_at` (`room-closed`).
- Mints a 20-minute access token for `event-{id}` with publish + subscribe.
- Returns JSON: `serverUrl`, `token`, `identity`, `room`, `participantName`.

This is the API-first join path for clients that embed LiveKit (or Meet) themselves.

### 6.4 Hash-based / check-in join redirect

When an attendee completes event check-in and `live_stream_url` looks like LiveKit (`livekit` / `live-kit` in the URL):

1. Mint the same style of access token.
2. Redirect to  
   `{live_stream_url}?token=…&serverUrl=…&participantName=…`

So the Meet UI receives everything needed to connect without a second round-trip if the redirect target understands those query params.

### 6.5 Recordings

Recording URLs today are **product-managed** (`Event.recording_url` + staff publish + attendee email notification). We do not yet drive LiveKit **Egress** from this API. That is a natural extension: room-composite or track egress → storage → set `recording_url` automatically (see §10).

---

## 7. API & code map

| Piece | Location |
|---|---|
| LiveKit admin client | `breathecode/services/livekit/client.py` |
| Package export | `breathecode/services/livekit/__init__.py` |
| Room ensure + naming | `breathecode/events/actions.py` (`build_room_name`, `ensure_livekit_room_for_event`) |
| Async CreateRoom | `breathecode/events/tasks.py` (`create_livekit_room_for_event`) |
| Event create/update provider branch | `breathecode/events/views.py` (academy event CUD) |
| Check-in join redirect + JWT | `breathecode/events/views.py` (join / live stream path) |
| Dedicated token endpoint | `LiveKitTokenView` → `POST …/event/<id>/livekit/token` |
| URL route | `breathecode/events/urls.py` |
| Tenant settings model | `AcademyEventSettings` in `breathecode/events/models.py` |
| Admin | `AcademyEventSettingsAdmin` |
| Engineering overview | `memory-bank/engineering.md` § Conference call generation |

### Token endpoint contract

```http
POST /v1/events/event/{event_id}/livekit/token
Authorization: <platform auth>
```

```json
{
  "serverUrl": "wss://…",
  "token": "<jwt>",
  "identity": "jane.doe",
  "room": "event-123",
  "participantName": "Jane Doe"
}
```

### Staff automation flags

```json
{
  "online_event": true,
  "create_meet": true,
  "meeting_provider": "livekit"
}
```

---

## 8. Security & access control (how LiveKit auth meets our auth)

LiveKit tokens are **capability tokens**, not our platform login. We layer them:

1. **Platform authentication** — token view requires `IsAuthenticated`; join/check-in paths enforce event access / plan rules upstream.
2. **Time-boxing** — room opens 10 minutes before start; token `exp` is ~20 minutes.
3. **Room scoping** — grant includes exact `video.room` name; no wildcard join across events.
4. **Secret handling** — API secret signs tokens server-side only; clients receive opaque JWTs + `serverUrl`.
5. **Tenant isolation** — academy-scoped credentials mean Academy A’s secret cannot mint valid tokens for Academy B’s LiveKit deployment when each uses its own keypair.
6. **Config integrity** — all-or-nothing LiveKit fields on `AcademyEventSettings` reduce misconfiguration risk.

Grants currently give attendees **publish + subscribe**. Host-only publish, muted-by-default viewers, or hidden participants would be grant/policy refinements on the same token pipeline.

---

## 9. Comparison with Daily.co in the same codebase

| Concern | Daily.co path | LiveKit path |
|---|---|---|
| Room create | Sync `DailyClient.create_room` in the request | Credential check in request + async `CreateRoom` |
| URL shape | Vendor-hosted `daily.co` room URL | `{LIVEKIT_MEET_URL}/rooms/event-{id}` |
| Join UX | Server-rendered `daily.html` with room URL + userName | Redirect/query token + `serverUrl`, or JSON token API |
| Auth model | Daily room/token model | LiveKit JWT video grants |
| Expiry | Room `exp` tied to event end + margin | `empty_timeout` on room + short JWT TTL |
| Tenant keys | `daily_api_key` on settings | Four LiveKit fields (HTTP, WS, key, secret) |

Supporting both providers forced a clean abstraction: **events own `live_stream_url`; providers own how that URL and join credentials are produced.**

---

## 10. What we understand about the broader LiveKit platform (roadmap-aware)

Implemented today: **Rooms + Access Tokens + Room Service (Create/List) + Meet URL join**.

LiveKit capabilities we are positioned to adopt next, mapped to real product needs:

| LiveKit area | Relevance to 4Geeks Events |
|---|---|
| **Egress** (room composite / track) | Auto-produce workshop recordings → `recording_url` + existing attendee notification pipeline |
| **Ingress** | Bring RTMP/WHIP encoders into a room for hybrid “studio + livestream” workshops |
| **Webhooks** | Room started/finished, participant joined/left → attendance analytics, auto `EventCheckin`, abuse detection |
| **Room agents / Agents framework** | Moderators, transcription, language coaching bots inside class rooms |
| **SIP** | Dial-in for low-bandwidth students |
| **Telephony / dispatch** | Mentor on-call or event “green room” flows |
| **Simulcast / adaptive streaming** | Better experience for global student bandwidth variance (client SDK concern; server already SFU) |
| **Egress to GCS** | Aligns with our existing Google Cloud Storage usage elsewhere in the API |

Documenting these is deliberate: the current integration is a solid **control-plane + join** foundation, not a dead-end wrapper around a single Meet link.

---

## 11. Design decisions & trade-offs

1. **Deterministic room names (`event-{id}`)** — Simple ops and Meet URLs; avoids storing a separate LiveKit room SID for the happy path. Trade-off: renames/migrations of event ids are not room-portable (ids are stable PK).
2. **Twirp HTTP + PyJWT instead of official SDK** — Fewer dependencies, explicit protocol understanding; trade-off: we reimplement only the RPCs we need and must track LiveKit API evolution manually.
3. **Async CreateRoom after URL assign** — Faster staff UX; rare race if someone joins before CreateRoom completes (Meet may connect into an auto-created room depending on server defaults — we still prefer explicit CreateRoom for `max_participants` / timeout).
4. **Swallow CreateRoom conflicts** — Idempotent “ensure” semantics for retries and double-submit; trade-off: non-conflict errors can be masked in `ensure_livekit_room_for_event` (logged at task layer when the task itself fails).
5. **Broad publish grants for attendees** — Matches interactive workshops; for webinar-style events we would tighten grants (`canPublish: false` for viewers, host identity flags).
6. **Sync HTTP from some view paths** — Engineering docs note LiveKit/Daily still use sync HTTP in places; Celery already absorbs CreateRoom. Credential validation remains inline to fail event create early.

---

## 12. Resume bullets (ready to paste)

Use or adapt:

- Integrated **LiveKit** as a multi-tenant livestream/meeting provider for an education platform’s Events API, alongside Daily.co, with per-academy credential isolation.
- Built a Python **LiveKit Room Service client** over Twirp (`CreateRoom`, `ListRooms`), including credential validation via short-lived admin JWTs with `roomList` grants.
- Designed **access-token minting** (HS256, scoped `video` grants: `roomJoin` / `canPublish` / `canSubscribe`) for authenticated join and a dedicated `POST …/livekit/token` API.
- Implemented **async room provisioning** with Celery, deterministic room naming (`event-{id}`), `empty_timeout` / `max_participants` policy, and Meet-frontend URL composition.
- Modeled **control plane vs media plane vs Meet UI** configuration (`HTTP URL`, WebSocket `serverUrl`, API key/secret, Meet base URL) with all-or-nothing tenant validation.
- Delivered staff UX for provider selection (`create_meet` + `meeting_provider=livekit` / academy defaults) without hard-coding a single video vendor into the product.

---

## 13. Cover letter talking points

**Opening hook**  
“At 4Geeks I integrated LiveKit into our production Django API so academies can run online workshops on LiveKit rooms we provision, authorize, and join through our own Events domain — not as a pasted third-party link, but as a first-class provider next to Daily.co.”

**Show you understand the product**  
“We treat LiveKit as an SFU control plane: Room Service for lifecycle, JWT video grants for least-privilege join, and a separate signaling URL for clients. That separation is how we keep multi-tenant academies safe when some use shared infra and others bring their own LiveKit deployment.”

**Show production judgment**  
“Room creation is asynchronous after we assign a deterministic Meet URL, credentials are validated before we promise a LiveKit event to staff, and tokens are short-lived and room-scoped. Interactive workshops currently allow publish+subscribe; webinar-style grant tightening and Egress-backed recording are the obvious next steps on the same foundation.”

**Why LiveKit the company**  
“I want to go deeper on the platform I’ve already wired into real student-facing sessions — Egress, webhooks, Agents, and the quality/reliability problems that show up when education traffic is global and bursty around class start times.”

---

## 14. Quick glossary (interview-ready)

| Term | Plain meaning in our integration |
|---|---|
| SFU | Server forwards selected media streams; clients still encode/decode locally |
| Room | Named LiveKit session for one event |
| Access token | Signed JWT authorizing a participant for specific room actions |
| Video grant | Claims under `video` controlling join/publish/subscribe/list |
| Room Service | Twirp API for creating/listing/managing rooms |
| Twirp | Protobuf/JSON RPC style LiveKit uses for server APIs |
| `empty_timeout` | Seconds a room may remain empty before teardown |
| `serverUrl` | Client endpoint for LiveKit signaling (WebSocket) |
| Meet URL | Browser UI that consumes token + serverUrl to join |
| Egress | Server-side recording/streaming out of a room (future) |
| Ingress | Bringing external media into a room (future) |

---

## 15. Environment checklist

| Variable / field | Required for | Notes |
|---|---|---|
| `LIVEKIT_HTTP_URL` | API → Room Service | Or academy `livekit_http_url` |
| `LIVEKIT_URL` | Client `serverUrl` | Or academy `livekit_url` |
| `LIVEKIT_API_KEY` | Auth + JWT `iss` | Or academy `livekit_api_key` |
| `LIVEKIT_API_SECRET` | Twirp Basic / JWT sign | Or academy `livekit_api_secret` |
| `LIVEKIT_MEET_URL` | Staff `create_meet` LiveKit path | Base for `/rooms/event-{id}` |
| `DEFAULT_MEETING_PROVIDER` | Fallback when unset | Often `daily`; set `livekit` to prefer LiveKit |

---

## 16. Source of truth

Primary implementation files:

- `breathecode/services/livekit/client.py`
- `breathecode/events/actions.py` (`ensure_livekit_room_for_event`)
- `breathecode/events/tasks.py` (`create_livekit_room_for_event`)
- `breathecode/events/views.py` (`LiveKitTokenView`, create/join flows)
- `breathecode/events/models.py` (`AcademyEventSettings`)
- `breathecode/events/urls.py`
- `memory-bank/engineering.md` (conference generation section)

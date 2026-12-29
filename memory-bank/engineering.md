# BreatheCode API v2 Engineering Architecture

API v2 is the central core of our distributed learning platform. That is why it has a hook protocol that any app (n8n, Zapier, etc.) can subscribe to for notifications (§7b), Soketi over the Pusher protocol for real-time events (§7a), Celery on RabbitMQ with Redis for background work (§2, §12), and Django signals so its own apps can react to each other (§4).

Technical reference for the major engineering challenges solved across the multi-app platform. Each section follows **Problem → Design → Trade-offs → Code references**. How-to runbooks live elsewhere; this document explains *why* the architecture looks the way it does.

Related docs: [Infrastructure studies](../docs/infrastructure/studies/django-workers.md), [Workers](../docs/workers.md), [Supervisors](../docs/advanced/supervisor.md), [Hooks](../docs/agent-docs/HOOKS_MANAGEMENT.md), [Security](../docs/security/introduction.md), [Testing](../docs/testing/running-tests.md), [Monitoring](../docs/apps/monitoring/introduction.md).

## System overview

```mermaid
flowchart LR
    Client[Client Apps] -->|"HTTP/ASGI"| Uvicorn["Gunicorn + UvicornWorker"]
    Client -->|"WebSocket"| Channels["Channels ProtocolTypeRouter"]
    Client -->|"Pusher protocol"| SoketiLB["Soketi behind DO LB"]
    Uvicorn -->|"Transaction Pool"| PgBouncer["PgBouncer + Postgres"]
    Uvicorn -->|"Cache / Locks / RateLimit"| Redis["Redis Cluster mTLS"]
    Uvicorn -->|"Async Tasks"| RabbitMQ["RabbitMQ / Celery"]
    Uvicorn -->|"sync parameterized reads"| BigQuery
    Channels --> Redis
    RabbitMQ --> Workers["Celery Prefork Workers"]
    Workers -->|"Zstd Sharded Buffers"| Redis
    Workers -->|"Micro-batch + Schema Evolution"| BigQuery["BigQuery activity_partitioned"]
    Workers -->|"Circuit-broken I/O"| GCS["Google Cloud Storage"]
    Workers -->|"Survey push"| SoketiLB
    Workers -->|"REST Hooks"| Automation["n8n / Zapier / Make"]
    Workers -->|"APM / Logs"| Observability["New Relic + Coralogix + Flower"]
    Supervisors["supervisor / issue"] --> Workers
```

---

## 1. Runtime topology, async migration & empirical benchmarks

### Problem

A sync Django/WSGI stack starved under slow upstream I/O (CRM, Meet, Stripe) and contended Postgres connections on Heroku. Worker choice and HTTP client choice had to be proven under load, not assumed.

### Design

- **ASGI web process**: Gunicorn with `--preload`, `uvicorn_worker.UvicornWorker`, jittered recycling (`--max-requests`, `--max-requests-jitter`) in `scripts/dyno/web.sh`, wrapped by PgBouncer (`bin/start-pgbouncer`) and New Relic.
- **PgBouncer transaction pooling**: `DISABLE_SERVER_SIDE_CURSORS = True` in `breathecode/settings.py`.
- **Postgres access patterns**:
  - `dj_database_url` with `conn_max_age=600` on psycopg 3 (`psycopg[binary,pool]`), behind PgBouncer in transaction mode.
  - ORM-first; query shaping lives in the ORM (§3).
  - Raw `connection.cursor()` is reserved for bulk GC commands (`marketing_garbage_collect`, `assignments_garbage_collect`, `clear_task_manager_queue`, `clear_learnpack_telemetry_queue`), data migrations (`admissions` 0014, `payments` 0021) and `load_dev_fixtures`.
  - One Postgres-only ORM escape hatch: `.extra()` with `metrics->>'total_issued'` in `breathecode/certificate/views.py`.
- **Adaptive middleware** (`breathecode/middlewares.py`): `@sync_and_async_middleware` powers `CompressResponseMiddleware` (negotiates `zstd` / `br` / `deflate` / `gzip`) and `detect_pagination_issues_middleware` (records unpaginated GETs into `monitoring.NoPagination`).
- **Empirical selection**: Local `wrk` benches under `benchmarks/django-workers/` and `benchmarks/http/` showed Uvicorn + `aiohttp` beating Gevent/Hypercorn/HTTPX for long upstream waits without event-loop starvation. Conclusions: [django-workers study](../docs/infrastructure/studies/django-workers.md), [http-clients study](../docs/infrastructure/studies/http-clients.md), [journal](../docs/infrastructure/journal.md).

### Trade-offs

| Choice | Cost |
|--------|------|
| Few Uvicorn workers + high connections | Lower RAM; needs careful blocking-call discipline |
| PgBouncer transaction mode | No server-side cursors; some ORM patterns forbidden |
| `conn_max_age=600` behind transaction pooling | Persistent Django connections to PgBouncer, not to Postgres; session state (SET, advisory locks, temp tables) must not be relied on |
| ADRF dual sync/async views | Every method on an async view class must be async-compatible |

### Code references

- `scripts/dyno/web.sh`, `breathecode/asgi.py`, `breathecode/middlewares.py`
- Studies: [`docs/infrastructure/studies/`](../docs/infrastructure/studies/django-workers.md)

---

## 2. Redis architecture & distributed coordination

### Problem

Cache, Channels, rate limits, financial locks, and Celery coordination all need a shared, failure-tolerant store across dynos.

### Design

- **Connection hardening** (`breathecode/setup.py`, `settings.py` (`breathecode/settings.py`)): `REDIS_COM_URL` / `REDIS_URL`, SSL/mTLS where required, high `CONNECTION_POOL_KWARGS` max connections (~500), `DJANGO_REDIS_IGNORE_EXCEPTIONS = True` so Redis outages fail open for cache reads.
- **Test isolation**: `CustomMemCache` / in-memory backends under test settings so xdist workers do not share Redis state.
- **Roles of Redis**:
  - Django cache + pre-compressed response payloads
  - Channels `RedisPubSubChannelLayer`
  - Ephemeral job state (bulk student upload, bulk event check-in)
  - Locks, dyno slots, rate-limit counters → full inventory in [§16](#rate-limiting-locks-tokens)

### Trade-offs

Fail-open cache/rate-limit protects availability but can briefly overserve. Lock TTLs must outlive critical sections or holders can lose the lock mid-flight.

### Code references

- `breathecode/utils/redis.py`, `breathecode/utils/locking.py`, `breathecode/celery.py`

---

## 3. Cache management, serialization & query optimization

### Problem

Multi-tenant list endpoints and nested serializers caused N+1 queries and stale CDN/API caches when related models changed.

### Design

**Relational-graph invalidation** (`breathecode/utils/cache.py`):

- `CacheMeta` introspects ORM descriptors (`ForwardOneToOne`, `ReverseOneToOne`, `ForwardManyToOne`, `ReverseManyToOne`, `ManyToMany`) and synthesizes `DepCache` edges.
- Model `post_save` / `post_delete` → commons receivers → `clean_cache` / deduplicated `clean_task` (`breathecode/commons/`).

```mermaid
flowchart LR
    ModelWrite[Model save/delete] --> Signals[post_save / post_delete]
    Signals --> CleanCache[clean_cache]
    CleanCache --> DepGraph[CacheMeta dependency graph]
    DepGraph --> Purge[Purge related cache keys]
    Purge --> QueuedClean[clean_task dedupe]
```

**Pre-compression & versioning**:

- Write-once JSON plus `zstd`/`br`/`deflate`/`gzip` variants in `cache_extension.py` (`breathecode/utils/api_view_extensions/extensions/cache_extension.py`), protected by `@circuit` fail-open.
- Generational keys (e.g. `SKILLS_GENERATION_KEY`), syllabus `hashed_json()`, event-driven workshop status invalidation.

**Serialization & ORM**:

- Auto-eager `serpy.Serializer` wrapper (`breathecode/utils/serpy/serializer.py`)
- `@cache`-compiled `LookupExtension`
- `Exists(OuterRef)` rewrites, telemetry prefetch helpers, opt-in heavy payment fields (`completion=false`, `include_billing`)
- Chunked SQL GC commands for large tables

### Trade-offs

Graph invalidation can over-invalidate; pre-compressed variants burn Redis memory for hot keys; serpy is maintenance-mode — new GET endpoints prefer Capy serializers.

---

## 4. Signals & event-driven cross-app architecture

### Problem

Tight cross-app imports created circular dependencies and ran side effects inside open DB transactions.

### Design

- **`Emisor`** (`task_manager.django.dispatch.Emisor`) across payments, admissions, and many other apps: receivers schedule work with `.delay` / `.adelay` instead of synchronous heavy work.
- **`transaction.on_commit`** gates in payments receivers/views so tasks only fire after commit.
- **`send_robust`** isolates receiver failures.
- ORM save/delete still bridges into cache invalidation (§3).

### Trade-offs

Eventual consistency: callers must not assume side effects finished. Debugging requires TaskManager / Flower, not stack traces in the request.

### Code references

- `breathecode/payments/signals.py`, `breathecode/payments/receivers.py`, [signals quickstart](../docs/signals/quickstart.md)

---

## 5. BigQuery: telemetry ingest, analytics reads & schema evolution

### Problem

Per-event BigQuery inserts from web/worker processes would melt quotas and amplify schema drift. At the same time, staff dashboards and commission/churn calculations need to read that telemetry with strict tenant isolation.

### Design

#### Write path

```mermaid
flowchart LR
    AddActivity[add_activity] --> Buffer["Redis zstd buffer per worker PID"]
    Buffer --> Upload["upload_activities limit_per_dyno 2"]
    Upload --> BulkInsert[table.bulk_insert]
    BulkInsert --> Partitioned[activity_partitioned]
```

- Buffer in Redis with zstd; flush via Celery `@limit_per_dyno(2)` (`breathecode/activity/tasks.py`).
- Partitioned table model + `BigQuerySet` DSL; recursive nested `STRUCT` schema merge in `breathecode/services/google_cloud/big_query.py`.
- Sampling-window dedupe and Redis backup keys for durability across retries.
- `upload_activities` computes `schema_difference` → `merge_schema` → `update_schema`, then `bulk_insert`. `add_activity` infers `meta` field types (`int` → `INT64`, ISO strings → `TIMESTAMP`, ...).

#### Read paths

| Caller | Location | Query style |
|--------|----------|-------------|
| Activity APIs (`V2MeActivityView`, `V2AcademyActivityView`, `V3AcademyActivityView`) | `breathecode/activity/views.py` | Hand-written SQL; every value bound via `ScalarQueryParameter` |
| Activity report (`/v2/activity/report`) | `V2AcademyActivityReportView` → `BigQuerySet` | Query builder; see rules below |
| Usage commissions | `breathecode/commission/actions.py` | f-string SQL over trusted internal values only (constants, int ids, datetimes) |
| Churn report | `breathecode/monitoring/reports/churn/actions.py` | Batched CTEs (`UNNEST(@user_ids)`, `SAFE_DIVIDE`) |

#### Maintenance path

- `update_nps_answered_academy` backfills `meta.academy` with parameterized `UPDATE`s that rebuild the `meta` STRUCT from the live table schema.

#### `BigQuerySet` rules

- Values are always bound parameters (`@x__<column>`); a column filtered twice (e.g. `__gte` + `__lte`) gets a suffixed name (`@x__timestamp_2`).
- Identifiers (`select`, `group_by`, `order_by`, filter keys, aggregation attributes) must match `IDENTIFIER_PATTERN` (plain or dotted names); `limit` must be a positive int. Invalid input raises `ValueError` before any query is sent; the report view turns it into a translated 400.
- `scope_academy()` appends `(meta.academy = @scope_academy OR meta.academy IS NULL)`. The report endpoint always applies it, matching `V3AcademyActivityView` semantics (own academy plus academy-less rows such as user-level activity).
- Golden tests (`breathecode/services/google_cloud/tests/tests_big_query_set_golden.py`) freeze the exact SQL and params for the queries real clients send.

### Trade-offs

| Choice | Cost |
|--------|------|
| Micro-batching | Latency before analytics visibility |
| Automatic schema evolution | Can grow wide STRUCTs if producers are sloppy |
| Academy-less rows visible to every academy | Needed so user-level activity shows on student pages; such rows must not carry academy-private data |
| **Known debt:** BigQuery reads in sync DRF views | Each call blocks a Uvicorn worker, which conflicts with the async-for-BigQuery rule. Planned fix: ADRF async views with the client call offloaded to a thread |

---

## 6. Multi-academy reporting & batch orchestration

### Problem

Cross-academy analytics (churn, acquisition) are too heavy for request/response and must be cancellable and progress-visible.

### Design

- `BaseReport` + `ReportGenerationJob` parent/child fan-out; children sync progress upward; `select_for_update()` cooperative cancellation (`breathecode/monitoring/tasks.py`).
- `REPORT_API_REGISTRY` drives discoverable report APIs (`api_registry.py` (`breathecode/monitoring/reports/api_registry.py`)).
- Churn: batched BigQuery CTEs (`UNNEST`, `ROW_NUMBER()`, `SAFE_DIVIDE`). Acquisition: cross-academy identity dedup.

### Trade-offs

Parent/child jobs add operational complexity; BigQuery cost must be watched for wide date ranges.

### Code references

- `breathecode/monitoring/reports/`, skill docs for new report types under `.cursor/skills/`

---

## 7. Real-time dual transport, Soketi & REST Hooks

### 7a. Channels vs Soketi

### Problem

In-app notifications and live survey UX needed realtime fan-out without coupling both to one transport.

### Design

| Transport | Stack | Purpose |
|-----------|-------|---------|
| **Django Channels** | ASGI `ProtocolTypeRouter`, Redis channel layer, `/ws/notification` | Per-user/academy notification groups via `Notification.aemit` |
| **Soketi** | Open-source Pusher protocol behind a DigitalOcean load balancer (`stream.4geeks.ai`) | Survey events to `public-user-{user_id}` |

Channels paths: `breathecode/asgi.py`, `breathecode/websocket/`, `breathecode/notify/models.py`.

Soketi client: `breathecode/feedback/services/pusher_service.py`; env `SOKETI_*` in settings. Connectivity: `test_pusher_connection.py` (`test_pusher_connection.py`).

**Ops note:** DigitalOcean LB hosting for Soketi is separate from the DigitalOcean **VPS provisioning** SDK under `breathecode/services/digitalocean/`.

### 7b. REST Hooks → n8n / Zapier / Make

### Problem

Academies need outbound webhooks into automation platforms without custom per-integration code.

### Design

```mermaid
flowchart LR
    ModelChange[Model change / Emisor] --> AutoHooks[auto_register_hooks]
    AutoHooks --> HookMgr[HookManagerClass]
    HookMgr --> CeleryHook["Celery async_deliver_hook"]
    CeleryHook -->|"POST JSON"| N8n[n8n]
    CeleryHook --> Zapier[Zapier]
    CeleryHook --> Other[Other automation URLs]
    CeleryHook -->|"obfuscated samples"| HookSample[Hook.sample_data]
```

- SSOT: `HOOK_EVENTS_METADATA` (`breathecode/notify/utils/hook_events.py`) → `settings.HOOK_EVENTS`
- Auto receivers: `auto_register_hooks.py` (`breathecode/notify/utils/auto_register_hooks.py`)
- Delivery: `HookManagerClass` (`breathecode/notify/utils/hook_manager.py`) → `async_deliver_hook` (410 deletes hook; obfuscated samples)
- Subscribe: `/v1/notify/hook/event`, `hook/me/subscribe`, `hook/academy/subscribe`

Operator guide: [HOOKS_MANAGEMENT.md](../docs/agent-docs/HOOKS_MANAGEMENT.md).

### 7c. HTTP streaming & chunked uploads

- ASGI `StreamingHttpResponse` + GCS `Echo` streaming for large downloads (`breathecode/monitoring/views.py`, `breathecode/services/google_cloud/file.py`).
- Resumable chunked uploads (`ChunkedUploadMixin`) with per-chunk validation, MD5 assembly, async GCS cleanup, Notification-backed processing (`breathecode/media/utils.py`).

### Trade-offs

Two realtime stacks to operate. Hooks are at-least-once HTTP POSTs — consumers must be idempotent. Chunked uploads trade complexity for memory safety.

---

## 8. GraphQL query optimization

### Problem

Admissions GraphQL clients requested nested `timeslots` and optional geo distance without wanting full-table cost on every query.

### Design

Hybrid approach in `breathecode/schema.py` / `breathecode/admissions/schema.py`:

- `graphene-django-optimizer` for nested relations
- Custom AST selection-set inspection (`fields_requested` + `optimize_queryset`) to wire `select_related` / `prefetch_related` / conditional haversine only when requested

### Trade-offs

Custom AST logic is powerful but must stay in sync with schema field names.

---

## 9. Native platform integrations

### Problem

Academies need first-party connectors (CRM, payments, video, cloud, messaging) with academy-scoped credentials and reliable webhook ingest.

### Design

Inbound webhooks typically: sync verify/persist → Celery process. Outbound: service clients under `breathecode/services/` or app-local modules.

| Domain | Platforms |
|--------|-----------|
| Payments | Stripe (`payments/services/stripe.py`, `/v1/monitoring/stripe/webhook`) |
| CRM / marketing | ActiveCampaign, Brevo, Facebook Graph, CDP (`cdp.4geeks.us`), Google Ads export |
| Messaging | Slack, Twilio SMS, Mailgun, FCM, Discord |
| Events / video booking | Eventbrite, Luma, Calendly, Daily.co, LiveKit |
| Google | OAuth, Meet Spaces (async), Calendar, GCS, BigQuery, Datastore/NDB, Cloud Functions, reCAPTCHA Enterprise |
| Dev / learning | GitHub, LearnPack, Rigobot via `linked-services`, OpenAI (Slack), LiteLLM |
| Infra / browsers | Hostinger VPS, DigitalOcean droplets, Cloudflare Browser Run + Turnstile |
| Observability | New Relic, Coralogix, Caxton webhooks, Zyte spiders |
| Outbound automation | Notify REST Hooks (§7b) |
| Inactive / legacy | LaunchDarkly (commented; Capy Core flags), Screenshot Machine → CF Browser Run |

OAuth credential models: `CredentialsGithub`, `CredentialsSlack`, `CredentialsGoogle`, `CredentialsDiscord`, `CredentialsFacebook`.

```mermaid
flowchart TB
    subgraph inbound [Inbound webhooks]
        StripeWH[Stripe]
        ACWH[ActiveCampaign]
        EBWH[Eventbrite / Luma]
        CalWH[Calendly]
        LPWH[LearnPack]
    end
    subgraph outbound [Outbound SDKs]
        SlackOut[Slack / Twilio / Mailgun]
        GoogleOut[GCS / BQ / Meet / Calendar]
        VideoOut[Daily / LiveKit]
        ProvOut[Hostinger / DO / LiteLLM]
    end
    subgraph oauth [OAuth stores]
        Creds[Credentials* models]
    end
    inbound --> CeleryProc[Celery processors]
    outbound --> ExtAPIs[External APIs]
    oauth --> outbound
```

### Trade-offs

Per-academy credential fan-out increases ops surface. Sync HTTP in views is discouraged for slow vendors — prefer async views + Celery.

---

## 10. Conference call generation

### Problem

Mentorship and events need meeting URLs from multiple providers without hard-coding a single vendor.

### Design

```mermaid
flowchart TB
    Mentorship[Mentorship session create] -->|GOOGLE_MEET| MeetSpaces[Google Meet Spaces API]
    Mentorship -->|DAILY| DailyRoom[Daily.co room]
    Mentorship -->|Calendly webhook| CalendlyURL[External join_url]
    EventCreate[Event create_meet] -->|daily| DailyEvent[Daily room]
    EventCreate -->|livekit| LiveKitRoom[LiveKit CreateRoom + JWT]
    EventCreate -->|calendar| GCalMeet[Calendar Hangouts Meet]
    MeetSpaces --> SessionURL[MentorshipSession.online_meeting_url]
    DailyRoom --> SessionURL
    CalendlyURL --> SessionURL
    DailyEvent --> EventURL[Event.live_stream_url]
    LiveKitRoom --> EventURL
    GCalMeet --> EventURL
```

- **Mentorship Meet Spaces**: `create_room_on_google_meet` → async `GoogleMeet.create_space` (`breathecode/services/google_meet/google_meet.py`) using academy `google_cloud_owner`; webhook subscribe via `GoogleApps` (`breathecode/services/google_apps/google_apps.py`).
- **Mentorship Daily**: `DailyClient.create_room` when `video_provider == DAILY`.
- **Events**: Daily or LiveKit (`event-{id}` + JWT token view); optional Calendar Hangouts Meet via `insert_event_with_conference`.
- **Calendly**: copies external `join_url` only.
- **Cohorts**: staff-set `Cohort.online_meeting_url` → `LiveClass.remote_meeting_url` (no auto-create).

Provider selection: `MentorshipService.video_provider`, `AcademyEventSettings.default_meeting_provider`, `DEFAULT_MEETING_PROVIDER`.

### Trade-offs

Two Google Meet mechanisms (Spaces vs Hangouts). Missing academy Google owner aborts Meet creation for that academy only. LiveKit/Daily use sync HTTP in views.

---

## 11. Calendar synchronizations

### Problem

Keep Google Calendar, Calendly bookings, and student-facing iCal feeds consistent with BreatheCode events/sessions.

### Design

- **Google Calendar write path**: owner OAuth → insert/update + attendees; store `Event.calendar_event_id`. One-way (no Calendar push channel).
- **Attendee supervisor**: `breathecode/events/supervisors.py` reconciles check-ins → Calendar attendees on a short delta.
- **Meet lifecycle webhooks**: Pub/Sub → HMAC `GOOGLE_WEBHOOK_SECRET` → `/v1/auth/google/webhook` → session start/end and join/leave (credential fan-out across academy owners).
- **Calendly**: org subscribe `invitee.created` / `canceled` → Celery → `MentorshipSession`.
- **iCal feeds**: `/v1/events/ical/cohorts`, `/ical/events`, `/ical/student/<id|me>` — LOCATION = meeting URL; multi-academy query params.

### Trade-offs

One-way Calendar sync can drift if users edit Google directly. Meet webhook fan-out is expensive/fragile. Timeslot recurrence/timezone encoding remains a known complexity area.

---

## 12. Supervisors, task logs & self-healing ops

### Problem

Payment delivery, seat topology, surveys, and LLM entitlements can drift after partial failures; humans cannot babysit every queue.

### Design

- Framework: `@supervisor` / `@issue` (`breathecode/utils/decorators/supervisor.py`); models `Supervisor` / `SupervisorIssue`; runner command + Celery tasks in `breathecode/monitoring/`.
- Coverage:
  - **Payments**: consumption sessions, pending bags, Stripe checkout errors, plan-financing drift, deprovision, billing-team seats/strategy/flags
  - **Feedback**: mentorship sessions missing surveys
  - **Events**: calendar attendee sync
  - **Provisioning**: LLM users without budget
  - **Registry**: asset integrity (detect-only)
- **TaskManager**: `celery-task-manager` plugin; `check_task_status` (`breathecode/monitoring/management/commands/check_task_status.py`), `clear_task_manager_queue` (`breathecode/monitoring/management/commands/clear_task_manager_queue.py`).
- Celery tuning: `task_acks_late`, `task_reject_on_worker_lost`, `--prefetch-multiplier=1`, multi-tier `TaskPriority` (`breathecode/celery.py`, `scripts/dyno/celeryworker.sh`).

Deep dive: [supervisor.md](../docs/advanced/supervisor.md), [workers.md](../docs/workers.md), [check_task_status](../docs/troubleshooting/check_task_status.md). Financial locks and `@consume` leases: [§16](#rate-limiting-locks-tokens).

### Trade-offs

Supervisors must be idempotent; aggressive deltas load the DB. Detect-only supervisors still need human follow-up.

---

## 13. Multi-platform observability stack

### Problem

Need APM, log shipping, queue visibility, and first-party synthetic checks without a single-vendor lock-in.

### Design

| Layer | Tool | Wiring |
|-------|------|--------|
| APM | New Relic | `wsgi.py` (`breathecode/wsgi.py`), `newrelic-admin` in dyno scripts, change-tracking workflow |
| Logs | Coralogix | Logging handler when `CORALOGIX_*` set in settings |
| Queues | Flower | `flowerworker` Procfile + `scripts/dyno/flower.sh` |
| Synthetics | Monitoring app | `Application` / `Endpoint` ping tasks; 18+ `breathecode/monitoring/scripts/` |
| Analytics reports | First-party | Acquisition / churn report generators |
| Pipeline hooks | Caxton | `/v1/monitoring/caxton/webhook` |
| Feature flags | Capy Core | LaunchDarkly client present but inactive |

See [apps/monitoring](../docs/apps/monitoring/introduction.md).

### Trade-offs

Multiple vendors to configure/secrets-rotate. Coveralls/Codecov historically present but coverage fail-under is not enforced in CI (§15).

---

## 14. Localhost stress tests & slow-query detection

### Problem

Need to find slow endpoints and worker regressions before production, and catch accidental unpaginated list APIs.

### Design

- **`wrk` benches** (no Locust): `benchmarks/http/`, `benchmarks/django-workers/` → studies under [`docs/infrastructure/studies/`](../docs/infrastructure/studies/django-workers.md).
- **pytest `--durations=1`**: every parallel/CI wrapper surfaces slowest tests (`scripts/parallel_test.py`, `parallel_coverage_ci.py` (`scripts/parallel_coverage_ci.py`)).
- **Pagination detector**: middleware → `monitoring.NoPagination` admin.
- **SQL Explorer**: `/explorer/` with `EXPLORER_SQL_BLACKLIST`; staff-gated and mounted in every environment (`breathecode/urls.py`), not only localhost.
- Production SQL timing: New Relic APM (no dedicated in-repo slow-SQL scripts).

### Trade-offs

wrk studies are manual/local, not CI gates. SQLite test DB (§15) will not catch Postgres-specific query plans.

---

## 15. Continuous integration, seeders, mocks & parallel testing

### Problem

A large Django suite must stay fast, deterministic, and safe from real HTTP, while localhost still needs realistic seed data.

### Design

#### CI pipeline

Single fat workflow `.github/workflows/checks.yml`: Poetry 3.13 venv cache on `poetry.lock` → soft-fail flake8 slices + hard-fail migrations/deps → soft-fail pre-commit → hard-fail `poetry run test:ci` → mkdocs deploy / Docker Hub on selected branches. Companion New Relic change-tracking workflow.

```mermaid
flowchart TB
    cache[cache poetry venv] --> migrations[migrations check]
    cache --> deps[dependencies freshness]
    cache --> flakeF[flake8 F soft]
    cache --> flakeN[flake8 N soft]
    cache --> flakeB[flake8 B soft]
    migrations --> linter[pre-commit soft]
    migrations --> tests["tests pytest-xdist -n auto"]
    tests --> dockerhub[Docker Hub push]
    linter --> pages[mkdocs gh-deploy]
```

#### Parallel testing

- `pytest-xdist -n auto` inside one job (no Actions matrix shards).
- Scripts: `test:parallel` (`--nomigrations`), `test:ci` (XML coverage, prints `RANDOM_SEED` for flake replay).
- **SQLite `:memory:` per worker** via `test_settings` + root `conftest.py` (`conftest.py`) — natural isolation.
- Autouse isolation: signals off, hooks noop, Celery `.delay` shim, cache clear, `patch_request`.

#### Seeders (dev ≠ test)

- Dev: `load_dev_fixtures` (`breathecode/admissions/management/commands/load_dev_fixtures.py`) + per-app `fixtures/dev_data.json` + `seed_*` commands.
- Tests: capy-core `database` fixture for new work; legacy mixer/`bc.database` still present (deprecated for new tests).
- Cypress mixer API gated by `ALLOW_UNSAFE_CYPRESS_APP`.

#### Mocks

Shared `breathecode/tests/mocks/` (requests, celery, GCS, Eventbrite, Luma, Mailgun, Slack, …) plus app-local packs. BigQuery is mocked by patching `BigQuery.client` and asserting the exact SQL and bound parameters; with `ENV=test` the client targets a local emulator endpoint instead of GCP. Modern style: `monkeypatch` + staging `http` fixture. No freezegun/responses/respx.

How-to: [running-tests.md](../docs/testing/running-tests.md), [mocks](../docs/testing/mocks/using-mocks.md).

### Trade-offs

| Choice | Cost |
|--------|------|
| xdist in one job | Simpler than matrix; limited by runner CPUs |
| SQLite tests | Fast; not Postgres-parity |
| Soft-fail lint | Noise can hide style debt |
| Coverage XML without fail-under | Visibility without gate |

---

## 16. Rate limiting, Redis locks / leases & multi-token security

<a id="rate-limiting-locks-tokens"></a>

### 16a. Fixed-window rate limiting

### Problem

Auth and marketing endpoints are abused by credential stuffing and spam without a global WAF dependency.

### Design

`breathecode/utils/decorators/rate_limit.py`:

- Redis/Django-cache fixed windows; keys `ratelimit:{scope}:{key}:{sha256(value)[:16]}`
- Rates like `10/h`, `5/15m`; fail-open; kill switches `RATE_LIMIT_ENABLED`, `RATE_LIMIT_DISABLED_SCOPES`
- `@rate_limit` keys: `ip`, `user`, `body:`, `query:`, `kwarg:`, callable; stackable; `silent=True`
- Login: `login_protection.py` (`breathecode/authenticate/utils/login_protection.py`) failure-only IP+email + optional Turnstile
- Call sites: subscribe / password-reset / pick-password; marketing lead reports
- Secondary: a few payments views use DRF `UserRateThrottle` / `AnonRateThrottle` (no global DEFAULT_THROTTLE)

### 16b. Redis locks, dyno slots & consumption leases (“traffic light”)

### Problem

Concurrent checkout, recharge, and heavy worker tasks must not double-charge or stampede shared resources.

### Design

No Redlock product — redis-py `Lock` with TTL as lease. Practical traffic-light: **acquire → green run / red retry**.

```mermaid
flowchart LR
    TaskOrRequest[Task or request] --> TryLock{Redis Lock acquire}
    TryLock -->|"acquired green"| CriticalSection[Run critical section]
    TryLock -->|"LockError red"| RetryOr408[RetryTask or HTTP 408]
    CriticalSection --> Release[Release / TTL lease expiry]
```

| Pattern | Keys / API | Semantics |
|---------|------------|-----------|
| Blocking financial locks | `lock:bag:user-{email}`, `lock:subscription:{id}`, `lock:plan_financing:{id}` | ~30s timeout/blocking; LockError → 408 |
| Non-blocking recharge | `process_auto_recharge:{Class}:{id}` | `blocking_timeout=0` → `RetryTask`; TTL 300 |
| Dyno slot semaphore | `lock:task:dyno-slot:{task}:{dyno}:{slot}` via `@limit_per_dyno` | Non-blocking; exhausted → `RetryTask`; TTL ~600 |
| Worker index lease | `lock:workers` | Short lock while assigning Celery worker PID |
| Other | `lock:session:{id}:answer`, `lock:activity:worker-{n}`, `cache:descriptor:{key}` | Feedback / activity / cache clean |
| Consumable session lease | `@consume` + `ConsumptionSession` | Time-boxed claim of a paid service before discount |

Helpers: `breathecode/utils/redis.py`, `breathecode/utils/decorators/task.py`, `breathecode/utils/decorators/consume.py`. Adjacent: Stripe checkout idempotency, service deprovisioner registry.

### 16c. Typed tokens & authentication

### Problem

Sessions, magic links, academy automation, and first-party apps need different lifetimes and revocation rules.

### Design

Default API auth: `ExpiringTokenAuthentication` (`breathecode/authenticate/authentication.py`) — opaque Bearer/`Token` header.

`authenticate.Token` types (`models.py` (`breathecode/authenticate/models.py`)):

| Type | Lifetime / behavior |
|------|---------------------|
| `login` | ~7 days |
| `temporal` | ~24 hours |
| `short` | ~15 minutes |
| `one_time` | No expiry; destroyed on use |
| `permanent` | No expiry — academy tokens on synthetic user `username=academy.slug` |

Mint via temporal/academy token views; academy create signal auto-mints academy token; `revoke_user_sessions` for login/temporal/short. Main API is **not** user-JWT login — JWTs are for Linked Services and niche cases (e.g. LiveKit join).

Docs: [authentication-class](../docs/security/authentication-class.md).

### 16d. Authorization & multi-tenant scopes

- `@capable_of` / async variants: academy from URL / `Academy` header / query → `ProfileAcademy` + role capabilities (`capable_of.py` (`breathecode/utils/decorators/capable_of.py`)).
- `@has_permission` for Django-permission endpoints.
- Linked Services: JWT HS256/HS512/EdDSA + `@scope([...])`; `App` / `FirstPartyCredentials` / agreements / first-party webhooks.
- Flow: authenticate → `@capable_of` → view. Capability catalog: [capabilities.md](../docs/security/capabilities.md), [schema-link](../docs/security/schema-link.md).

### 16e. Webhook verification, redirects & PII

- Stripe `construct_event` (per-academy or global secret); Luma HMAC; Coinbase signature header; Google webhook HMAC; Caxton shared secret; Linked Services app webhooks.
- Redirect allowlist helper `redirects.py` (`breathecode/authenticate/utils/redirects.py`) — intended first-party/academy allowlist; **current temporary Codespaces bypass** (`return True` at top) is known debt.
- REST Hook sample obfuscation (`obfuscation.py` (`breathecode/notify/utils/obfuscation.py`)); CSRF middleware with GraphQL `csrf_exempt` exception.

### Trade-offs

| Choice | Cost |
|--------|------|
| Fixed-window rate limits | Burst at window edges; hashed keys hard to inspect |
| Lock TTL as lease | Crash-safe, but TTL too short → lost lock |
| Opaque typed tokens | Simple clients; Linked Services need separate JWT path |
| Soft redirect bypass | Convenience vs open-redirect risk until removed |

---

## Libraries extracted from this platform

Operational complexity that outgrew the monolith was extracted into first-party packages used here and elsewhere:

- [capy-core](https://breatheco-de.github.io/capy-core/) — exceptions, i18n, fixtures, feature flags
- [celery-task-manager](https://breatheco-de.github.io/celery-task-manager-django-plugin/) — TaskManager, Emisor, Abort/Retry
- [linked-services](https://breatheco-de.github.io/linked-services-django-plugin/) — first-party JWT apps and scopes

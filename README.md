# Incident Replay

Controlled Flagsmith incident replay and human-approved remediation for Toggle Wars (Tracks 2 & 3).

**Live Public Demo (Self-Hosted Flagsmith `v2.295.2` + PostgreSQL + Google ADK + Vue 3 Studio):**
* **App URL:** https://nitheshcodes-flagsmith-incident-replay.hf.space
* **Hugging Face Space:** https://huggingface.co/spaces/nitheshcodes/flagsmith-incident-replay

When an invoice CSV import fails—or returns `200 OK` while silently dropping a record—Incident Replay isolates the exact Flagsmith flag or 2-flag interaction using the official Flagsmith SDK, asks for explicit human approval before touching Flagsmith, applies the change via the Flagsmith Management API, and verifies recovery on the live `/import` endpoint.

## 5-Minute Quickstart (Self-Hosted Flagsmith)

### 1. Install dependencies & start Flagsmith `2.295.2`

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then install dependencies and start the local Flagsmith stack on `http://127.0.0.1:18720`:

```sh
uv sync --all-groups
docker compose up -d --wait flagsmith
```

*(If your Mac uses a named Colima profile such as `togglewars`, prefix Docker commands with `DOCKER_CONTEXT=colima-togglewars`.)*

### 2. Bootstrap demo flags & local keys

Creates the `"Incident Replay Demo"` org/project/environment (`fast_parser`, `dedupe_checker`, `innocent_banner`), a local dashboard login (`demo@incidentreplay.local` / `ToggleWars2026!`), and writes gitignored connection keys to `.flagsmith.local.json`:

```sh
uv run python -m incident_replay.flagsmith_client bootstrap
```

### 3. Start the FastAPI + Vue 3 Dashboard

```sh
uv run uvicorn incident_replay.app:app --host 127.0.0.1 --port 18721
```

Open **`http://127.0.0.1:18721/`** in your browser to use the Vue 3 interactive console (live Flagsmith switches, 1-click demo arming, CSV upload, 2×2 replay matrix, `--order-check`, Google ADK `require_confirmation=True` approval gate with automatic `429` rate-limit fallback, and batch readback), or follow the CLI commands below.

*(If connecting to a remote self-hosted Flagsmith container without `docker exec`, run `uv run python -m incident_replay.flagsmith_client bootstrap-http --flagsmith-url <URL>` or set `FLAGSMITH_AUTO_BOOTSTRAP=true`.)*

### 4. Reproduce an incident & isolate it

In a second terminal, turn both release flags off in the demo environment before saving the baseline. This also resets the starting point for a second rehearsal. Then enable both and upload the CSV.

```sh
uv run python -m incident_replay.flagsmith_client set-flag fast_parser off
uv run python -m incident_replay.flagsmith_client set-flag dedupe_checker off
curl -s -X POST http://127.0.0.1:18721/snapshot-baseline
uv run python -m incident_replay.flagsmith_client set-flag fast_parser on
uv run python -m incident_replay.flagsmith_client set-flag dedupe_checker on
curl -s -F "batch_id=batch-101" -F "incident_id=inc-live-101" -F "file=@fixtures/interaction.csv" http://127.0.0.1:18721/import
```

Even though `/import` returns `200 OK`, `reconcile.missing_ids` reports `["INV-1"]`. The upload saves the evidence as `captures/inc-live-101/` and records `batch-101` as the batch to repair. Reusing the incident ID replaces that local capture.

Run the deterministic Track 3 replay report (no LLM key needed):

```sh
uv run python -m incident_replay.replay inc-live-101
```

### 5. Human-approved Flagsmith remediation (Track 2)

With `GEMINI_API_KEY` set in `.env`, run the Google ADK agent (`FunctionTool(require_confirmation=True)`):

```sh
uv run python -m incident_replay.agent inc-live-101 --live
```

Or run the exact same safety-checked tool boundaries without a Gemini key:

```sh
uv run python -m incident_replay.agent inc-live-101 --live --offline-agent
```

Both single-flag changes recover this batch. In the Gemini flow, read the proposed flag and value before typing `y` to approve it. In the offline flow, to keep deduplication enabled, enter the number beside `{'fast_parser': False}`. After approval the agent applies that change through the Flagsmith Management API, checks the value the app actually served, and reads back `GET /batches/batch-101`. A recovered batch contains `INV-1`, `INV-2`, and `INV-3`. For a legacy capture without its original batch ID, pass `--batch-id batch-101` if that was the affected batch.

### 6. Discover order-sensitive loss without a manifest (`--order-check`)

Upload any valid distinct-ID CSV without a manifest using `capture=true` (even when `POST /import` returns `200 OK`), then run the paired row-order experiment (`--order-check`) without an LLM key:

```sh
uv run python -m incident_replay.flagsmith_client set-flag fast_parser on
uv run python -m incident_replay.flagsmith_client set-flag dedupe_checker on
curl -s -F "batch_id=batch-unseen" -F "incident_id=inc-live-unseen" -F "capture=true" -F "file=@fixtures/interaction.csv" http://127.0.0.1:18721/import
uv run python -m incident_replay.replay inc-live-unseen --order-check
```

`replay --order-check` moves the last complete CSV record to the front (preserving quoted newlines and any UTF-8 BOM), verifies re-encoding stability, prints the distinct IDs found only in each order, and tests all four Flagsmith SDK combinations. To remediate using the same shared check and verify stored invoices against the independent CSV reader:

```sh
uv run python -m incident_replay.agent inc-live-unseen --live --order-check --offline-agent
```

*(Omit `--offline-agent` to use the live Google ADK agent when `GEMINI_API_KEY` is configured in `.env`. Empty, single-row, repeated-ID, and malformed CSVs are rejected by `--order-check`; malformed inputs remain on the standard `replay` error-diagnosis path.)*

### 7. Try a second fixture (`bom_single_parser.csv`)

Reset both flags `on`, upload `fixtures/bom_single_parser.csv` with its manifest, and replay with the same adapter:

```sh
uv run python -m incident_replay.flagsmith_client set-flag fast_parser on
uv run python -m incident_replay.flagsmith_client set-flag dedupe_checker on
curl -s -F "batch_id=batch-bom" -F "incident_id=inc-live-bom" -F "manifest_json=$(cat fixtures/bom_single_parser.manifest.json)" -F "file=@fixtures/bom_single_parser.csv" http://127.0.0.1:18721/import
uv run python -m incident_replay.replay inc-live-bom
```

## Architecture & Flagsmith Integration

* **[src/incident_replay/importer.py](src/incident_replay/importer.py):** Core CSV invoice importer controlled by `fast_parser` and `dedupe_checker`.
* **[src/incident_replay/reconcile.py](src/incident_replay/reconcile.py):** Manifest reconciliation detecting missing, extra, duplicated, and mismatched invoice records.
* **[src/incident_replay/replay.py](src/incident_replay/replay.py):** Offline `Flagsmith` SDK evaluator, snapshot diff discovery (`environment-document/`), isolated 2×2 replay, DoE Main/Interaction effect scoring, and pluggable `INCIDENT_REPLAY_ADAPTER=module:callable` hook for reusing on your own Python function.
* **[src/incident_replay/flagsmith_client.py](src/incident_replay/flagsmith_client.py):** Self-hosted Flagsmith HTTP client (`environment-document/` + Management API `PATCH`), `LiveFlagsmithTarget`, Docker `bootstrap`, and REST `bootstrap-http`.
* **[src/incident_replay/app.py](src/incident_replay/app.py):** FastAPI service evaluating live Flagsmith flags per request with idempotent batch storage, web HITL agent endpoints, and compiled Vue 3 UI serving (`src/incident_replay/static/`).
* **[src/incident_replay/agent.py](src/incident_replay/agent.py):** Google ADK remediation agent (`require_confirmation=True`), web `AgentSessionManager`, and deterministic fallback (including automatic `429` rate-limit fallback on Turn 1 & Turn 2) enforcing diagnosis freshness before any Flagsmith write.
* **[frontend/](frontend/) & [Dockerfile](Dockerfile):** Vue 3 + Vite + Tailwind CSS v4 dashboard source and container build for deploying `incident-replay` alongside self-hosted Flagsmith (plus [Dockerfile.space](Dockerfile.space) + [deploy/start_space.sh](deploy/start_space.sh) for single-container free Hugging Face Docker Spaces).

### Reusing on your own Python importer

Point `INCIDENT_REPLAY_ADAPTER` at any `module:callable` accepting `(raw_csv: bytes, flags: dict[str, bool]) -> list[dict[str, object]]`:

```sh
INCIDENT_REPLAY_ADAPTER="your_pkg.importer:run" uv run uvicorn incident_replay.app:app --host 127.0.0.1 --port 18721
```

### Hosting the interactive demo

Each running instance shares one Flagsmith environment, batch store and set of approval sessions. Give each independent demo its own instance and Flagsmith environment. Use a private Space or an authenticated gateway for write access. The public repository and recorded demo can be shared independently.

* **Single-container free deploy (Hugging Face Docker Space, 16 GB RAM, no card):** Copy `Dockerfile.space` as the Space's `Dockerfile` (exposes port `7860`, boots Postgres 15 + self-hosted Flagsmith `2.295.2` + `bootstrap-http` + FastAPI/Vue UI automatically) and add `GEMINI_API_KEY` as a Space Secret.
* **Multi-service deploy (Railway / Render / Fly.io):** Deploy `postgres:15-alpine`, `flagsmith/flagsmith:2.295.2` (`DJANGO_ALLOWED_HOSTS=*`), and [Dockerfile](Dockerfile) with `FLAGSMITH_URL`, `FLAGSMITH_AUTO_BOOTSTRAP=true`, and `GEMINI_API_KEY`.

## Verification

In a local offline replay of 50,000 distinct invoices (1.86 MB of CSV, including quoted newlines), both failing orders saved 49,999 invoices. Only the original order retained `DEMO-050000`. Only the reordered input retained `DEMO-000001`. All three other flag configurations saved all 50,000 in both orders. One CLI run took 2.60 s including startup and printed a 1,179-byte report. Upload, Gemini, and live recovery were outside that measurement.

### Timing the Track 2 workflow

Start the clock with the incident ID and both release flags on. For the manual run, try the four flag settings on isolated test batches using the two CSV orders, choose a repair, retry the original input, and read back the original batch. Stop when its IDs and amounts match the input. Restore the same starting state for the assisted run, start from the incident ID again, and include the approval and final readback in the time. Record elapsed time and operator actions for each run.

On the two-invoice demo, the scripted manual sequence took 2.469 s, the deterministic assistant took 1.152 s, and the Gemini workflow took 9.870 s. The scripted sequence excludes human investigation and typing time. A timed human run is still needed to quantify operator time saved.

### Run the test suite

```sh
uv run pytest -v
```

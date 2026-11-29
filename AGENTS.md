# Toggle Wars project handoff

Nithesh plans one solo Toggle Wars entry for Tracks 2 and 3. Track 2 calls for a useful agent workflow with human approval and measurable time saved. Track 3 calls for reusable tooling around self-hosted Flagsmith. Friends may have five minutes to try it. Plan the build and demo so he can do both himself. [Scorecard](https://www.wemakedevs.org/hackathons/flagsmith) · [Rules](https://www.wemakedevs.org/hackathons/flagsmith/rules)

## Where to resume

The November 29 build completed **Stages 1–3, 3a, and 3b** (`24` passing tests in `uv run --frozen pytest -v` and verified live runs against `missing-case-demo-flagsmith-1` + `uvicorn` on `127.0.0.1:18721`). The repository is local on `master` with no commits yet. Proceed directly to **Stage 4** (manual vs. assisted timing run, clean-checkout README check, 2–3 minute demo recording, GitHub publish, and submission) in the [build order](INCIDENT_REPLAY_PLAN.md#build-order-and-decision-points).

See [INCIDENT_REPLAY_PLAN.md](INCIDENT_REPLAY_PLAN.md) for the design, demo, scope, and acceptance criteria. Nithesh has `.env` configured with a free-tier `GEMINI_API_KEY`, and `.flagsmith.local.json` (gitignored) wired to the running local Flagsmith `2.295.2` container (`missing-case-demo-flagsmith-1` on `127.0.0.1:18720` via `colima-togglewars`).

## Workspace structure

| Path | Role |
|---|---|
| [compose.yaml](compose.yaml) | Self-hosted Flagsmith `2.295.2` + Postgres on `127.0.0.1:18720`. |
| [pyproject.toml](pyproject.toml) | `uv` project configuration (`src/` layout, `flagsmith==6.7.0`, `google-adk`, `pytest` dev group; the locked environment also supplies the app and HTTP dependencies). |
| [src/incident_replay/importer.py](src/incident_replay/importer.py) | Step 1.1 CSV invoice importer (`parse_rows`, `import_invoices`) driven by `(fast_parser, dedupe_checker)`. |
| [src/incident_replay/reconcile.py](src/incident_replay/reconcile.py) | Step 1.2 manifest reconciliation (`manifest_from_records`, `reconcile`) catching missing, extra, duplicate, and value-mismatched IDs. |
| [src/incident_replay/replay.py](src/incident_replay/replay.py) | Step 1.3 Flagsmith SDK offline evaluator, snapshot diff discovery, isolated capture & 2×2 replay adapter, factorial effect scoring, and CLI report. |
| [src/incident_replay/agent.py](src/incident_replay/agent.py) | Stage 2/3 Google ADK remediation agent (`RemediationController`, `LocalSnapshotTarget`, `FunctionTool(..., require_confirmation=True)`, `--live` & `--offline-agent` CLI). |
| [src/incident_replay/flagsmith_client.py](src/incident_replay/flagsmith_client.py) | Stage 3 self-hosted Flagsmith HTTP client (`environment-document/` + Management API `PATCH`), `LiveFlagsmithTarget`, and container bootstrap CLI. |
| [src/incident_replay/app.py](src/incident_replay/app.py) | Stage 3 FastAPI `/import`, `/batches/{batch_id}`, and `/snapshot-baseline` service wired to live Flagsmith SDK with idempotent batch storage. |
| [fixtures/](fixtures/) | Verified CSV fixtures and expected manifests (`interaction`, `bom_single_parser`, `malformed`). |
| `captures/` | Local incident captures and Flagsmith snapshots (gitignored). |
| [tests/test_stage1.py](tests/test_stage1.py) | Automated Stage 1 verification suite (6 passing tests). |
| [tests/test_stage2.py](tests/test_stage2.py) | Automated Stage 2 safety-guard and ADK confirmation wiring tests (4 passing tests). |
| [tests/test_stage3.py](tests/test_stage3.py) | Automated Stage 3 & 3a FastAPI `/import`, provenance, snapshot-disagreement, `batch_id` guard, and storage-readback tests (6 passing tests). |
| [tests/test_stage3b.py](tests/test_stage3b.py) | Automated Stage 3b `--order-check`, independent CSV reader, healthy/duplicate/malformed eligibility, missing-baseline/attribution-limit, and shared agent tests (6 passing tests). |
| [Dockerfile](Dockerfile) | Container build for FastAPI + compiled Vue 3 dashboard (`src/incident_replay/static/`). |
| [frontend/](frontend/) | Vue 3 + Vite dashboard source compiled into `src/incident_replay/static/`. |
| [tests/test_web_api.py](tests/test_web_api.py) | Automated Web UI/API, HITL approval, Turn-1/Turn-2 `429` fallback, and custom adapter tests (4 passing tests). |
| [README.md](README.md) | 5-minute quickstart, `--order-check` workflow, and architecture documentation for self-hosted Flagsmith. |

## Verification status

- **Stage 1–3b automated suite verified (`uv run --frozen pytest -v` — 24 passed in 1.08s):**
  - Stage 1 (7 tests): `reconcile`, `inc-101` interaction + silent loss of `INV-1`, `inc-102` single-parser BOM fault, `inc-103` malformed control refusal, insufficient-evidence guards, and `already_passing` zero-proposal check on healthy captures.
  - Stage 2 (5 tests): diagnosis gate, proposal whitelist, drift blocking, malformed refusal, `already_passing` refusal, legacy live `--batch-id` CLI block, recovery verification, and `FunctionTool` confirmation flag.
  - Stage 3 & 3a (6 tests): FastAPI `/import` silent-loss capture (`expected_source="baseline_env"`, no `manifest.json`), idempotent retry, `bom_single_parser.csv` second fixture, `document_fingerprint` timestamp invariance, actual HTTP outcome preservation on snapshot disagreement, `"unknown"` provenance on legacy manifests, legacy missing-`batch_id` & conflicting-`batch_id` guards, and `get_batch` readback check.
  - Stage 3b (6 tests): unseen distinct-ID (`N7`, `Q9`) order-check discovery + independent CSV reader recovery, healthy control zero-proposal check, repeated-ID/single-row/empty/malformed ineligibility, missing-baseline local observation, `>2`-flag attribution limit, BOM preservation, auto-order-check when `expected_source="none"`, and CLI execution without a model key.
- **Stage 2 live Google ADK verified (`gemini-3-flash-preview` via `.env` `GEMINI_API_KEY`):** verified **Decline** (`confirmed=False`) and **Approve + Resume** (`confirmed=True`) flows cleanly; keep consecutive live Gemini sessions ~60s apart due to 5-RPM free-tier limit (or use `--offline-agent` fallback).
- **Stage 3a & 3b live Flagsmith `2.295.2` + `uvicorn` FastAPI verified:**
  - **Stage 3a:** Uploaded `fixtures/interaction.csv` without a manifest (`batch_id=batch-101`, `incident_id=inc-live-3a`), confirmed `expected_source="baseline_env"`, `reconcile.missing_ids=["INV-1"]`, and recorded `"batch_id": "batch-101"` without `manifest.json`. Verified legacy `inc-live-101` without `--batch-id` and conflicting `--batch-id wrong-batch` both exit `2` before touching Flagsmith. Approved `fast_parser=False` on `inc-live-3a` and confirmed `GET /batches/batch-101` restored all 3 records (`['INV-1', 'INV-2', 'INV-3']`). Confirmed healthy capture `inc-live-healthy` reports `already_passing` with zero proposals.
  - **Stage 3b:** Uploaded unseen multiline CSV (`N7`, `Q9`) without a manifest (`capture=true`, `batch_id=batch-unseen`, `incident_id=inc-live-unseen`). Verified `replay inc-live-unseen --order-check` outputs `Only in original: ['Q9']`, `Only in reordered: ['N7']`, and all 4 Flagsmith combinations. Verified `agent inc-live-unseen --live --order-check --offline-agent` repairs Flagsmith and confirms `GET /batches/batch-unseen` (`count: 2`, `['N7', 'Q9']`). Confirmed healthy control `inc-live-unseen-ok` (`already_passing`), repeated-ID skip (`inc-live-dup` -> `duplicate_ids`), and malformed refusal (`inc-live-mal` -> `malformed_csv` on `--order-check`, `no_rollback_supported` on standard `replay`).

## November 29 status and Stage 4 next work

**Staged pre-commit verification.** All 32 tests passed in a clean export of the Git index. The frozen Python install and clean frontend build succeeded, and the bundled static assets matched the rebuild byte for byte. Chrome exercised the staged app against a disposable self-hosted Flagsmith and Postgres stack. Switching between `inc-live-101` and `inc-unseen-demo` showed the corresponding batch in both directions. Declining preserved the incomplete batch. Approving restored `N7` and `Q9` with their expected amounts in `batch-unseen` while `batch-101` retained its own records. A legacy incident displayed “Batch ID unavailable” and malformed input produced no rollback. No browser page errors occurred.

The baseline endpoint writes to the configured capture directory. The app validates incident names and bundle locations before processing imports. The hosted demo uses a shared batch store and Flagsmith environment per instance. The README describes restricted operator access and a separate instance per independent demo. Public hosting and live Gemini approval were outside this staged rehearsal.

**Pre-commit check with the Vue dashboard.** A fresh copy of the 38 Git candidate files installed with the frozen Python lockfile. All 31 tests passed. `npm ci` and `npm run build` reproduced the bundled static assets. A separate self-hosted Flagsmith and Postgres stack passed bootstrap, HTTP capture, replay, original-batch recovery and idempotent retry. On this Mac Compose was available as a standalone binary. None of the candidate files contained the actual local Gemini or Flagsmith keys.

In desktop Chrome the Judge Sandbox saved only `Q9`, the order check isolated the interaction, decline preserved the incomplete batch, and approval restored `N7` and `Q9`. The malformed control offered no change. Live Gemini reached confirmation on the decline run. Gemini returned a quota error on a subsequent approval run, which recovered through the deterministic fallback. Record the engine actually used.

**Latest rehearsal.** All 27 tests passed with `uv run --frozen pytest -q -p no:cacheprovider`. The original local `inc-live-101` predates recorded batch IDs. In a temporary copy, reusing that ID through `POST /import` wrote the new batch ID, removed the previous manifest, and allowed replay and recovery for two fresh invoices. README step 4 now resets both demo flags before saving the baseline. The direct HTTP health check on port 18721 succeeded after starting the app. A live Gemini session on a synthetic local target reached human confirmation and honored decline. The public GitHub repository was reachable but empty at this check. The timed human run, demo video and submission remain outstanding.

**Pre-submission fixes verified.** `uv run --frozen pytest -q -p no:cacheprovider` passed all 26 tests. Both replay modes attach the fingerprint of the snapshot actually tested. The agent compares it with the target before offering a change and rechecks at approval. A fresh diagnosis invalidates previous proposals. The stale-capture regression covers a matching target, drift, and restoration of the target after refusal. A read-only diagnosis of `inc-live-unseen` against the running Flagsmith returned `environment_changed_since_capture` with zero proposals.

The updated offline `replay --order-check` CLI printed 1,179 bytes for the 50,000-invoice CSV, down from 7,500,851 bytes for the same input. One run took 2.596 s including CLI startup. All four settings were evaluated and the two differing IDs were visible. The [README](README.md#verification) records the result and the manual timing procedure. The approval instructions now identify the rollback by flag name.

- **Stage 3a and 3b core flows verified.** The [implementation decisions](INCIDENT_REPLAY_PLAN.md#stage-3-implementation-decisions) were exercised locally and on the live demo.
- **Stage 4 automated checks & clean checkout verified:**
  - **Timed benchmark (`N7`/`Q9` unseen CSV, same start & `GET /batches/{batch_id}` finish):**
    - Scripted manual floor (0s human think/typing time; 4 live Flagsmith patches + 8 live `/import` HTTP calls + fix + retry + readback): **`2.469s`** (`8` HTTP replays, `batch_count: 2`, `['N7', 'Q9']`).
    - Assisted deterministic (`agent --live --order-check --offline-agent`): **`1.152s`** total (`0.0054s` replay diagnosis across 13 isolated in-process imports, 1 Flagsmith patch, 1 retry, 1 readback).
    - Assisted live Google ADK (`agent --live --order-check` with `gemini-3-flash-preview`, interactive `y` approval): **`9.870s`** total (`batch_count: 2`, `['N7', 'Q9']`).
  - **Clean checkout without a model key (`env -u GEMINI_API_KEY`):** verified `uv sync --frozen --all-groups` (`61` packages), `uv run --frozen pytest -v` (`24 passed in 3.10s`), and offline `--order-check` + `RemediationController` recovery on unseen IDs (`X1`, `X2`).
- **Stage 4 Web UI, 429 resilience, and deployment prep verified (`uv run --frozen pytest -v` — 31 passed):**
  - Added Vue 3 + Vite dashboard (`frontend/` compiled to `src/incident_replay/static/`) served at `/` with live Flagsmith toggles, 1-click demo arming, CSV upload, 2×2 replay matrix, DoE bars, `--order-check`, human option selector + Approve/Decline gate, and batch readback.
  - Added `AgentSessionManager` in `src/incident_replay/agent.py` with Turn-1 & Turn-2 `429` fallback, `InProcessLiveTarget` & `/api/...` routes in `src/incident_replay/app.py`, `bootstrap_via_http` & `ensure_flagsmith_config` in `src/incident_replay/flagsmith_client.py`, `INCIDENT_REPLAY_ADAPTER` hook in `src/incident_replay/replay.py`, explicit runtime deps in `pyproject.toml`, parameterized hosts in `compose.yaml`, and `Dockerfile`.
  - Browser QA verified live end-to-end flow on `http://127.0.0.1:18721/` with live Flagsmith (`127.0.0.1:18720`) and live Google ADK (`require_confirmation=True`) from arming -> silent loss -> 2×2 replay -> ADK pause -> human approval -> verified 3/3 batch recovery (0 console/HTTP errors).
- **Stage 4 GitHub push & Hugging Face Space deployment verified (`https://nitheshcodes-flagsmith-incident-replay.hf.space`):**
  - Pushed 5 stage-aligned commits to `NITHESH2303/flagsmith-incident-replay` (`master`) and passed `32` tests in `uv run --frozen pytest -q -p no:cacheprovider`.
  - Deployed to Hugging Face Spaces (`nitheshcodes/flagsmith-incident-replay`, `zero-a10g`) running PostgreSQL + self-hosted Flagsmith `v2.295.2` (`bootstrap_via_http`) + `gradio.Server` hosting the FastAPI + Tailwind Vue 3 UI.
  - Verified live public Space end-to-end in desktop browser: 0 console errors, 0 failed HTTP requests, Two-Flag Interaction (`inc-live-101`) live Google ADK Turn-1 pause -> Approve -> Turn-2 fallback recovery (`batch-101`, `3` rows restored), and Judge Sandbox (`inc-unseen-demo`) `--order-check` metamorphic diff (`Q9` vs `N7`).
- **Remaining Stage 4 deliverables (by November 29, 2026 at 8 PM IST):** run an interactive human manual timing pass for your Track 2 comparison, record the 2–3 minute demo video, and submit both Tracks 2 and 3. [Event schedule](https://www.wemakedevs.org/hackathons/flagsmith/schedule)

## Handoffs between agents

Read this handoff and the user's latest request, then inspect the relevant files before editing. If several agents are involved, give each a distinct piece of work and preserve concurrent edits.

- Update [the build plan](INCIDENT_REPLAY_PLAN.md) when a product decision changes what to build or how to judge success.
- Update this handoff when work is verified, a blocker appears, or the next step changes. Point to the relevant plan stage and record the command or artifact that supports the status.
- Keep runnable setup instructions in the [README](README.md). Routine handoff updates need only touch this file.

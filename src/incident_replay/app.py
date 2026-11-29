from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from flagsmith import Flagsmith
from pydantic import BaseModel

from incident_replay.agent import AgentSessionManager, EnvTarget
from incident_replay.flagsmith_client import FlagsmithLiveClient, ensure_flagsmith_config
from incident_replay.reconcile import manifest_from_records, reconcile
from incident_replay.replay import (
    CAPTURES_DIR,
    InvalidCapturePath,
    capture_bundle_dir,
    capture_incident,
    discover_changed_flags,
    document_fingerprint,
    evaluate_flags,
    inspect_distinct_csv,
    replay_incident,
    run_import,
)

BASELINE_SNAPSHOT_NAME = "baseline_env.json"
DEFAULT_FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures"
STATIC_DIR = Path(__file__).resolve().parent / "static"


class FlagSetRequest(BaseModel):
    flag_name: str
    enabled: bool


class DemoSetupRequest(BaseModel):
    fast_parser: bool = True
    dedupe_checker: bool = True
    innocent_banner: bool = True


class ReplayRequest(BaseModel):
    order_check: bool | None = None


class AgentStartRequest(BaseModel):
    batch_id: str | None = None
    order_check: bool | None = None
    prefer_adk: bool = True


class AgentDecideRequest(BaseModel):
    approved: bool
    flag_name: str | None = None
    new_value: bool | None = None


def create_app(
    captures_dir: Path = CAPTURES_DIR,
    doc_fetcher: Callable[[], dict[str, object]] | None = None,
    flag_evaluator: Callable[[str, dict[str, object]], dict[str, bool]] | None = None,
    flag_setter: Callable[[str, bool], dict[str, bool]] | None = None,
    target_factory: Callable[[str | None], EnvTarget] | None = None,
    fixtures_dir: Path = DEFAULT_FIXTURES_DIR,
) -> FastAPI:
    """Build the FastAPI target app wired to self-hosted Flagsmith and idempotent storage."""
    load_dotenv()
    app = FastAPI(title="Incident Replay Invoice Importer", version="0.1.0")
    batches: dict[str, dict[str, dict[str, object]]] = {}
    session_manager = AgentSessionManager(captures_dir=captures_dir)

    @app.exception_handler(InvalidCapturePath)
    async def invalid_capture_path(_request: Request, exc: InvalidCapturePath) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    def baseline_file() -> Path:
        path = captures_dir / BASELINE_SNAPSHOT_NAME
        if path.is_symlink():
            raise InvalidCapturePath("The baseline must be stored in the capture directory.")
        return path

    def _get_doc_and_flags(identity: str, traits: dict[str, object] | None = None) -> tuple[dict[str, object], dict[str, bool]]:
        if doc_fetcher is not None and flag_evaluator is not None:
            doc = doc_fetcher()
            return doc, flag_evaluator(identity, traits or {})

        cfg = ensure_flagsmith_config()
        client = FlagsmithLiveClient(cfg)
        doc = client.fetch_document()
        sdk = Flagsmith(environment_key=cfg.server_key, api_url=f"{cfg.flagsmith_url}/api/v1/")
        identity_flags = sdk.get_identity_flags(identity, traits or {})
        names = sorted(s["feature"]["name"] for s in doc.get("feature_states", []))
        return doc, {name: identity_flags.is_feature_enabled(name) for name in names}

    def _set_flag_state(flag_name: str, enabled: bool) -> dict[str, bool]:
        if flag_setter is not None:
            return flag_setter(flag_name, enabled)
        cfg = ensure_flagsmith_config()
        client = FlagsmithLiveClient(cfg)
        client.set_flag_enabled(flag_name, enabled)
        _, flags = _get_doc_and_flags("demo-user")
        return flags

    def _process_import(
        raw_csv: bytes,
        *,
        batch_id: str,
        identity: str,
        traits: dict[str, object] | None = None,
        incident_id: str | None = None,
        manifest_json: str | None = None,
        capture: str = "auto",
    ) -> dict[str, object]:
        if incident_id:
            capture_bundle_dir(captures_dir, incident_id)
        baseline_path = baseline_file()
        current_doc, consumed_flags = _get_doc_and_flags(identity, traits)
        outcome = run_import(raw_csv, consumed_flags)

        if outcome["status"] == "ok":
            # Replace batch state idempotently so retries never duplicate invoices.
            batches[batch_id] = {
                str(rec["invoice_id"]): rec for rec in outcome["records"]
            }

        baseline_doc = json.loads(baseline_path.read_text()) if baseline_path.exists() else current_doc

        expected: dict[str, float] | None = None
        expected_source = "none"
        if manifest_json:
            expected = {str(k): float(v) for k, v in json.loads(manifest_json).items()}
            expected_source = "caller_manifest"
        elif baseline_path.exists():
            base_flags = evaluate_flags(baseline_doc, identity=identity, traits=traits or {})
            base_run = run_import(raw_csv, base_flags)
            if base_run["status"] == "ok":
                try:
                    expected = manifest_from_records(base_run["records"])
                    expected_source = "baseline_env"
                except ValueError:
                    expected = None
                    expected_source = "none"

        rec = (
            reconcile(outcome["records"], expected)
            if expected is not None and outcome["status"] == "ok"
            else None
        )

        failed = outcome["status"] != "ok" or bool(rec is not None and not rec["matched"])
        should_capture = capture == "true" or (capture == "auto" and failed)

        captured_id: str | None = None
        if should_capture:
            captured_id = incident_id or f"inc-{uuid4().hex[:8]}"
            capture_incident(
                incident_id=captured_id,
                raw_csv=raw_csv,
                baseline_doc=baseline_doc,
                current_doc=current_doc,
                expected=expected,
                identity=identity,
                traits=traits,
                captures_dir=captures_dir,
                batch_id=batch_id,
                expected_source=expected_source,
                write_manifest=bool(manifest_json),
                consumed_flags=consumed_flags,
                outcome=outcome,
                reconcile_result=rec,
            )

        return {
            "batch_id": batch_id,
            "incident_id": captured_id,
            "expected_source": expected_source,
            "consumed_flags": consumed_flags,
            "status": outcome["status"],
            "error": outcome["error"],
            "records": outcome["records"],
            "reconcile": rec,
        }

    class _InProcessLiveTarget:
        """Executes live Flagsmith reads/writes over HTTP and retries directly against the live store."""

        requires_batch_id = True

        def __init__(self, batch_id: str | None = None) -> None:
            self.batch_id = batch_id

        def fingerprint(self) -> str:
            doc, _ = _get_doc_and_flags("demo-user")
            return document_fingerprint(doc)

        def active_flags(
            self, identity: str = "demo-user", traits: dict[str, object] | None = None
        ) -> dict[str, bool]:
            _, flags = _get_doc_and_flags(identity, traits)
            return flags

        def set_flag(self, flag_name: str, enabled: bool) -> dict[str, bool]:
            return _set_flag_state(flag_name, enabled)

        def get_batch(self, batch_id: str) -> dict[str, object]:
            stored = list(batches.get(batch_id, {}).values())
            return {"batch_id": batch_id, "count": len(stored), "records": stored}

        def run_live_import(
            self,
            raw_csv: bytes,
            identity: str = "demo-user",
            traits: dict[str, object] | None = None,
            batch_id: str | None = None,
        ) -> dict[str, object]:
            resolved_batch_id = batch_id or self.batch_id or "default"
            body = _process_import(
                raw_csv,
                batch_id=resolved_batch_id,
                identity=identity,
                traits=traits,
                capture="false",
            )
            return {
                "batch_id": body["batch_id"],
                "consumed_flags": body["consumed_flags"],
                "status": body["status"],
                "error": body["error"],
                "records": body["records"],
            }

    @app.get("/health")
    def health() -> dict[str, object]:
        _, flags = _get_doc_and_flags("healthcheck")
        return {"status": "ok", "flags": flags}

    @app.get("/batches/{batch_id}")
    def get_batch(batch_id: str) -> dict[str, object]:
        stored = list(batches.get(batch_id, {}).values())
        return {"batch_id": batch_id, "count": len(stored), "records": stored}

    @app.post("/snapshot-baseline")
    def snapshot_baseline() -> dict[str, object]:
        doc, flags = _get_doc_and_flags("demo-user")
        out_path = baseline_file()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(doc, indent=2) + "\n")
        return {"saved": str(out_path), "flags": flags}

    @app.post("/import")
    async def import_csv(
        file: UploadFile = File(...),
        batch_id: str = Form("default"),
        identity: str = Form("demo-user"),
        incident_id: str | None = Form(None),
        manifest_json: str | None = Form(None),
        capture: str = Form("auto"),
    ) -> dict[str, object]:
        raw_csv = await file.read()
        return _process_import(
            raw_csv,
            batch_id=batch_id,
            identity=identity,
            incident_id=incident_id,
            manifest_json=manifest_json,
            capture=capture,
        )

    @app.get("/api/overview")
    def api_overview() -> dict[str, object]:
        flagsmith_connected = True
        flagsmith_error: str | None = None
        flags: dict[str, bool] = {}
        flagsmith_url = os.environ.get("FLAGSMITH_PUBLIC_URL") or os.environ.get("FLAGSMITH_URL") or "http://127.0.0.1:18720"
        try:
            if doc_fetcher is None:
                cfg = ensure_flagsmith_config()
                flagsmith_url = os.environ.get("FLAGSMITH_PUBLIC_URL") or cfg.flagsmith_url
            _, flags = _get_doc_and_flags("demo-user")
        except Exception as err:
            flagsmith_connected = False
            flagsmith_error = f"{type(err).__name__}: {err}"

        baseline_path = baseline_file()
        baseline_flags: dict[str, bool] | None = None
        if baseline_path.exists():
            try:
                baseline_flags = evaluate_flags(json.loads(baseline_path.read_text()), identity="demo-user")
            except Exception:
                baseline_flags = None

        incidents: list[dict[str, object]] = []
        if captures_dir.exists():
            bundle_dirs = [
                d for d in captures_dir.iterdir()
                if d.is_dir() and not d.is_symlink() and not (d / "incident.json").is_symlink() and (d / "incident.json").is_file()
            ]
            bundle_dirs.sort(key=lambda d: (d / "incident.json").stat().st_mtime, reverse=True)
            for bundle_dir in bundle_dirs[:25]:
                try:
                    inc = json.loads((bundle_dir / "incident.json").read_text())
                    incidents.append({
                        "incident_id": inc["incident_id"],
                        "batch_id": inc.get("batch_id"),
                        "status": inc.get("status"),
                        "error": inc.get("error"),
                        "expected_source": inc.get("expected_source"),
                        "captured_flags": inc.get("captured_flags", {}),
                        "record_count": len(inc.get("records", [])),
                        "reconcile": inc.get("reconcile"),
                        "has_manifest": (bundle_dir / "manifest.json").exists(),
                    })
                except Exception:
                    continue

        batch_views = {
            bid: {
                "batch_id": bid,
                "count": len(rec_map),
                "invoice_ids": list(rec_map.keys()),
                "records": list(rec_map.values()),
            }
            for bid, rec_map in batches.items()
        }

        return {
            "flagsmith_connected": flagsmith_connected,
            "flagsmith_error": flagsmith_error,
            "flagsmith_url": flagsmith_url,
            "flags": flags,
            "baseline_exists": baseline_path.exists(),
            "baseline_flags": baseline_flags,
            "gemini_configured": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
            "incidents": incidents,
            "batches": batch_views,
        }

    @app.post("/api/flags/set")
    def api_set_flag(req: FlagSetRequest) -> dict[str, object]:
        try:
            flags = _set_flag_state(req.flag_name, req.enabled)
            return {"flag_name": req.flag_name, "enabled": req.enabled, "flags": flags}
        except Exception as err:
            raise HTTPException(status_code=400, detail=str(err)) from err

    @app.post("/api/demo/setup")
    def api_demo_setup(req: DemoSetupRequest | None = None) -> dict[str, object]:
        body = req or DemoSetupRequest()
        try:
            _set_flag_state("fast_parser", False)
            _set_flag_state("dedupe_checker", False)
            _set_flag_state("innocent_banner", True)
            snap = snapshot_baseline()
            _set_flag_state("fast_parser", body.fast_parser)
            _set_flag_state("dedupe_checker", body.dedupe_checker)
            flags = _set_flag_state("innocent_banner", body.innocent_banner)
            return {
                "baseline_flags": snap["flags"],
                "active_flags": flags,
                "saved": snap["saved"],
            }
        except Exception as err:
            raise HTTPException(status_code=500, detail=str(err)) from err

    @app.get("/api/fixtures")
    def api_fixtures() -> dict[str, object]:
        items: list[dict[str, object]] = []
        if fixtures_dir.exists():
            for csv_path in sorted(fixtures_dir.glob("*.csv")):
                stem = csv_path.stem
                manifest_path = fixtures_dir / f"{stem}.manifest.json"
                manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else None
                items.append({
                    "name": stem,
                    "filename": csv_path.name,
                    "csv_text": csv_path.read_text(encoding="utf-8-sig"),
                    "has_bom": csv_path.read_bytes().startswith(b"\xef\xbb\xbf"),
                    "manifest": manifest,
                })
        return {"fixtures": items}

    @app.get("/api/incidents/{incident_id}")
    def api_get_incident(incident_id: str) -> dict[str, object]:
        bundle_dir = capture_bundle_dir(captures_dir, incident_id)
        incident_path = bundle_dir / "incident.json"
        if not incident_path.exists():
            raise HTTPException(status_code=404, detail=f"Incident {incident_id!r} not found")
        incident = json.loads(incident_path.read_text())
        payload_path = bundle_dir / "payload.csv"
        baseline_path = bundle_dir / "baseline_env.json"
        current_path = bundle_dir / "current_env.json"
        changed_flags: list[str] = []
        baseline_flags: dict[str, bool] = {}
        current_flags: dict[str, bool] = {}
        if baseline_path.exists() and current_path.exists():
            base_doc = json.loads(baseline_path.read_text())
            curr_doc = json.loads(current_path.read_text())
            identity = str(incident.get("identity", "demo-user"))
            traits = incident.get("traits", {})
            baseline_flags = evaluate_flags(base_doc, identity=identity, traits=traits)
            current_flags = evaluate_flags(curr_doc, identity=identity, traits=traits)
            changed_flags = discover_changed_flags(base_doc, curr_doc, identity=identity, traits=traits)

        return {
            "incident": incident,
            "csv_preview": payload_path.read_bytes().decode("utf-8", errors="replace") if payload_path.exists() else "",
            "changed_flags": changed_flags,
            "baseline_flags": baseline_flags,
            "current_flags": current_flags,
            "has_manifest": (bundle_dir / "manifest.json").exists(),
        }

    @app.post("/api/incidents/{incident_id}/replay")
    def api_replay_incident(incident_id: str, req: ReplayRequest | None = None) -> dict[str, object]:
        bundle_dir = capture_bundle_dir(captures_dir, incident_id)
        incident_path = bundle_dir / "incident.json"
        if not incident_path.exists():
            raise HTTPException(status_code=404, detail=f"Incident {incident_id!r} not found")
        body = req or ReplayRequest()
        use_oc = body.order_check
        if use_oc is None:
            incident = json.loads(incident_path.read_text())
            payload_path = bundle_dir / "payload.csv"
            use_oc = (
                not (bundle_dir / "manifest.json").exists()
                and incident.get("expected_source") == "none"
                and incident.get("status") == "ok"
                and payload_path.exists()
                and bool(inspect_distinct_csv(payload_path.read_bytes())["eligible"])
            )
        return replay_incident(incident_id, captures_dir=captures_dir, order_check=bool(use_oc))

    @app.post("/api/incidents/{incident_id}/agent/start")
    async def api_agent_start(incident_id: str, req: AgentStartRequest | None = None) -> dict[str, object]:
        capture_bundle_dir(captures_dir, incident_id)
        body = req or AgentStartRequest()
        target = (
            target_factory(body.batch_id)
            if target_factory is not None
            else _InProcessLiveTarget(batch_id=body.batch_id)
        )
        res = await session_manager.start_session(
            incident_id,
            target=target,
            batch_id=body.batch_id,
            order_check=body.order_check,
            prefer_adk=body.prefer_adk,
        )
        if res.get("status") == "error":
            raise HTTPException(status_code=400, detail=str(res.get("error")))
        return res

    @app.post("/api/agent/{session_id}/decide")
    async def api_agent_decide(session_id: str, req: AgentDecideRequest) -> dict[str, object]:
        res = await session_manager.decide_session(
            session_id,
            approved=req.approved,
            flag_name=req.flag_name,
            new_value=req.new_value,
        )
        if res.get("status") == "error":
            raise HTTPException(status_code=400, detail=str(res.get("error")))
        return res

    if (STATIC_DIR / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=str(STATIC_DIR / "assets")), name="assets")

    @app.get("/")
    def root_index():
        index_file = STATIC_DIR / "index.html"
        if index_file.exists():
            return FileResponse(str(index_file))
        return {"service": "incident-replay", "status": "ok", "docs": "/docs"}

    return app


app = create_app()

import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient

from incident_replay.agent import AgentSessionManager, LocalSnapshotTarget
from incident_replay.app import create_app
from incident_replay.replay import (
    capture_incident,
    evaluate_flags,
    make_environment_document,
    run_import,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _make_wired_client(tmp_path: Path, initial_flags: dict[str, bool] | None = None):
    state = {
        "doc": make_environment_document(
            initial_flags or {"fast_parser": True, "dedupe_checker": True, "innocent_banner": True}
        )
    }
    target = LocalSnapshotTarget(state["doc"])

    def doc_fetcher():
        return target.document

    def flag_evaluator(identity: str, traits: dict[str, object]):
        return evaluate_flags(target.document, identity=identity, traits=traits)

    def flag_setter(flag_name: str, enabled: bool):
        return target.set_flag(flag_name, enabled)

    def target_factory(batch_id: str | None):
        return target

    app = create_app(
        captures_dir=tmp_path,
        doc_fetcher=doc_fetcher,
        flag_evaluator=flag_evaluator,
        flag_setter=flag_setter,
        target_factory=target_factory,
    )
    return TestClient(app), target


def test_web_api_serves_ui_and_full_hitl_recovery_flow(tmp_path: Path):
    client, target = _make_wired_client(tmp_path)

    # Setup demo arms baseline (OFF/OFF) and enables both flags (ON/ON).
    setup_resp = client.post("/api/demo/setup", json={"fast_parser": True, "dedupe_checker": True})
    assert setup_resp.status_code == 200
    assert setup_resp.json()["baseline_flags"]["fast_parser"] is False
    assert setup_resp.json()["active_flags"]["fast_parser"] is True

    # Import interaction.csv with manifest -> silent loss of INV-1.
    csv_bytes = (FIXTURES / "interaction.csv").read_bytes()
    manifest_text = (FIXTURES / "interaction.manifest.json").read_text()
    imp = client.post(
        "/import",
        data={
            "batch_id": "batch-web-1",
            "incident_id": "inc-web-1",
            "manifest_json": manifest_text,
        },
        files={"file": ("interaction.csv", csv_bytes, "text/csv")},
    )
    assert imp.status_code == 200
    assert imp.json()["reconcile"]["missing_ids"] == ["INV-1"]

    # Deterministic replay endpoint returns 4 trials + 2 minimal proposals.
    rep = client.post("/api/incidents/inc-web-1/replay", json={})
    assert rep.status_code == 200
    assert rep.json()["diagnosis"] == "flag_interaction"
    assert len(rep.json()["proposals"]) == 2

    # Start agent in deterministic mode -> pauses awaiting approval.
    started = client.post(
        "/api/incidents/inc-web-1/agent/start",
        json={"prefer_adk": False},
    )
    assert started.status_code == 200
    sdata = started.json()
    assert sdata["status"] == "awaiting_approval"
    assert sdata["mode"] == "deterministic"
    session_id = sdata["session_id"]

    # Decline leaves Flagsmith untouched.
    declined = client.post(
        f"/api/agent/{session_id}/decide",
        json={"approved": False},
    )
    assert declined.status_code == 200
    assert declined.json()["status"] == "declined"
    assert target.active_flags()["fast_parser"] is True
    assert target.active_flags()["dedupe_checker"] is True

    # Start again and approve Option 2 (dedupe_checker=False).
    started2 = client.post(
        "/api/incidents/inc-web-1/agent/start",
        json={"prefer_adk": False},
    )
    assert started2.status_code == 200
    session_id2 = started2.json()["session_id"]

    approved = client.post(
        f"/api/agent/{session_id2}/decide",
        json={"approved": True, "flag_name": "dedupe_checker", "new_value": False},
    )
    assert approved.status_code == 200
    adata = approved.json()
    assert adata["status"] == "recovered"
    assert adata["applied"]["changed"] == {"dedupe_checker": False}
    assert adata["retry"]["recovered"] is True
    assert [r["invoice_id"] for r in adata["retry"]["records"]] == ["INV-1", "INV-2", "INV-3"]

    # Overview lists incident and fixtures API exposes built-in fixtures.
    ov = client.get("/api/overview")
    assert ov.status_code == 200
    assert any(i["incident_id"] == "inc-web-1" for i in ov.json()["incidents"])
    fx = client.get("/api/fixtures")
    assert fx.status_code == 200
    assert any(f["name"] == "interaction" for f in fx.json()["fixtures"])

    # Root serves built Vue SPA if static/index.html is present.
    root = client.get("/")
    assert root.status_code == 200


def test_capture_names_and_baseline_location_are_validated_before_import(tmp_path: Path):
    client, _ = _make_wired_client(tmp_path)
    snapshot = client.post("/snapshot-baseline", params={"path": "alternate.json"})
    assert snapshot.status_code == 200
    assert Path(snapshot.json()["saved"]) == tmp_path / "baseline_env.json"
    assert set(tmp_path.iterdir()) == {tmp_path / "baseline_env.json"}

    response = client.post(
        "/import",
        data={"batch_id": "batch-new", "incident_id": "baseline_env.json", "capture": "true"},
        files={"file": ("invoices.csv", (FIXTURES / "interaction.csv").read_bytes())},
    )
    assert response.status_code == 422
    assert client.get("/batches/batch-new").json()["count"] == 0


def test_agent_session_manager_falls_back_gracefully_on_rate_limit(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-for-test")
    csv_bytes = (FIXTURES / "bom_single_parser.csv").read_bytes()
    expected = json.loads((FIXTURES / "bom_single_parser.manifest.json").read_text())
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current = make_environment_document({"fast_parser": True, "dedupe_checker": True})
    capture_incident("inc-429", csv_bytes, baseline, current, expected=expected, captures_dir=tmp_path)

    target = LocalSnapshotTarget(current)
    mgr = AgentSessionManager(captures_dir=tmp_path)

    async def boom_turn(*args, **kwargs):
        raise RuntimeError("429 RESOURCE_EXHAUSTED: free tier RPM exceeded")

    started = asyncio.run(
        mgr.start_session("inc-429", target=target, prefer_adk=True, adk_turn_fn=boom_turn)
    )
    assert started["status"] == "awaiting_approval"
    assert started["mode"] == "deterministic_fallback"
    assert "429 RESOURCE_EXHAUSTED" in started["fallback_reason"]
    assert started["pending_action"] == {"flag_name": "fast_parser", "new_value": False}

    # Approving still executes safely through RemediationController.
    decided = asyncio.run(mgr.decide_session(started["session_id"], approved=True))
    assert decided["status"] == "recovered"
    assert decided["retry"]["recovered"] is True
    assert target.active_flags()["fast_parser"] is False


def test_agent_session_manager_turn2_adk_429_fallback(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-for-test")
    csv_bytes = (FIXTURES / "bom_single_parser.csv").read_bytes()
    expected = json.loads((FIXTURES / "bom_single_parser.manifest.json").read_text())
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current = make_environment_document({"fast_parser": True, "dedupe_checker": True})
    capture_incident("inc-turn2-429", csv_bytes, baseline, current, expected=expected, captures_dir=tmp_path)

    target = LocalSnapshotTarget(current)
    mgr = AgentSessionManager(captures_dir=tmp_path)

    class FakeFC:
        def __init__(self):
            self.id = "conf-123"
            self.args = {
                "originalFunctionCall": {
                    "name": "apply_flag_rollback",
                    "args": {"incident_id": "inc-turn2-429", "flag_name": "fast_parser", "new_value": False},
                }
            }

    call_count = {"n": 0}

    async def fake_adk_turn(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return {"text": "Found fast_parser fault.", "confirmation_call": FakeFC()}
        raise RuntimeError("429 RESOURCE_EXHAUSTED on resume")

    started = asyncio.run(
        mgr.start_session("inc-turn2-429", target=target, prefer_adk=True, adk_turn_fn=fake_adk_turn)
    )
    assert started["mode"] == "adk_live"
    assert started["status"] == "awaiting_approval"

    decided = asyncio.run(mgr.decide_session(started["session_id"], approved=True))
    assert decided["status"] == "recovered"
    assert decided["mode"] == "deterministic_fallback"
    assert "Turn-2 ADK resume fallback" in decided["fallback_reason"]
    assert target.active_flags()["fast_parser"] is False


def test_custom_adapter_hook_via_env_var(monkeypatch):
    def custom_adapter(raw_csv: bytes, flags: dict[str, bool]) -> list[dict[str, object]]:
        return [{"invoice_id": "CUSTOM-1", "amount": 99.0, "description": str(flags.get("fast_parser"))}]

    import sys
    import types

    mod = types.ModuleType("_test_custom_adapter_mod")
    mod.parse = custom_adapter
    sys.modules["_test_custom_adapter_mod"] = mod
    try:
        monkeypatch.setenv("INCIDENT_REPLAY_ADAPTER", "_test_custom_adapter_mod:parse")
        res = run_import(b"ignored", {"fast_parser": True})
        assert res["status"] == "ok"
        assert res["records"][0]["invoice_id"] == "CUSTOM-1"
    finally:
        sys.modules.pop("_test_custom_adapter_mod", None)

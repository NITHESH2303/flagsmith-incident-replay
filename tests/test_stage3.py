import json
from pathlib import Path

from fastapi.testclient import TestClient

from incident_replay.agent import LocalSnapshotTarget, RemediationController, run_offline_agent
from incident_replay.app import create_app
from incident_replay.flagsmith_client import document_fingerprint
from incident_replay.replay import (
    capture_incident,
    evaluate_flags,
    make_environment_document,
    override_document,
    replay_incident,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def test_recapture_replaces_legacy_manifest_with_current_batch_evidence(tmp_path: Path):
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current = override_document(baseline, {"fast_parser": True, "dedupe_checker": True})
    bundle = tmp_path / "inc-live-101"
    bundle.mkdir()
    (bundle / "incident.json").write_text('{"incident_id":"inc-live-101"}')
    (bundle / "manifest.json").write_text('{"OLD-ID":10}')
    (tmp_path / "baseline_env.json").write_text(json.dumps(baseline))
    client = TestClient(create_app(
        captures_dir=tmp_path,
        doc_fetcher=lambda: current,
        flag_evaluator=lambda identity, traits: evaluate_flags(current, identity, traits),
    ))
    result = client.post(
        "/import",
        data={"incident_id": "inc-live-101", "batch_id": "batch-101"},
        files={"file": ("new.csv", b"invoice_id,amount,description\nA,2,one\nB,5,two\n")},
    )
    assert result.status_code == 200
    assert result.json()["incident_id"] == "inc-live-101"
    assert json.loads((bundle / "incident.json").read_text())["batch_id"] == "batch-101"
    assert not (bundle / "manifest.json").exists()
    for order_check in (False, True):
        report = replay_incident("inc-live-101", captures_dir=tmp_path, order_check=order_check)
        assert report["diagnosis"] == "flag_interaction"
        assert len(report["proposals"]) == 2


def test_fastapi_import_captures_silent_loss_and_retries_idempotently(tmp_path: Path):
    state = {
        "doc": make_environment_document(
            {"fast_parser": False, "dedupe_checker": False, "innocent_banner": True}
        )
    }
    app = create_app(
        captures_dir=tmp_path,
        doc_fetcher=lambda: state["doc"],
        flag_evaluator=lambda identity, traits: evaluate_flags(state["doc"], identity=identity, traits=traits),
    )
    client = TestClient(app)

    # 1) Save clean baseline snapshot and verify baseline import.
    snap = client.post("/snapshot-baseline")
    assert snap.status_code == 200
    csv_bytes = (FIXTURES / "interaction.csv").read_bytes()
    ok_resp = client.post(
        "/import",
        data={"batch_id": "batch-101"},
        files={"file": ("interaction.csv", csv_bytes, "text/csv")},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["incident_id"] is None
    assert [r["invoice_id"] for r in ok_resp.json()["records"]] == ["INV-1", "INV-2", "INV-3"]

    # 2) Toggle both flags ON -> endpoint still returns 200 OK but captures silent loss.
    state["doc"] = override_document(state["doc"], {"fast_parser": True, "dedupe_checker": True})
    broken_resp = client.post(
        "/import",
        data={"batch_id": "batch-101", "incident_id": "inc-http-101"},
        files={"file": ("interaction.csv", csv_bytes, "text/csv")},
    )
    assert broken_resp.status_code == 200
    broken = broken_resp.json()
    assert broken["incident_id"] == "inc-http-101"
    assert broken["expected_source"] == "baseline_env"
    assert broken["reconcile"]["missing_ids"] == ["INV-1"]
    assert client.get("/batches/batch-101").json()["count"] == 2
    saved_incident = json.loads((tmp_path / "inc-http-101" / "incident.json").read_text())
    assert saved_incident["batch_id"] == "batch-101"
    assert saved_incident["expected_source"] == "baseline_env"
    assert not (tmp_path / "inc-http-101" / "manifest.json").exists()

    # 3) Diagnose, decline leaves state untouched, approve updates state, retry is idempotent (count == 3).
    target = LocalSnapshotTarget(state["doc"])
    ctrl = RemediationController(target=target, captures_dir=tmp_path)

    declined = run_offline_agent(ctrl, "inc-http-101", choice_fn=lambda _: None)
    assert declined["applied"]["declined"] is True
    assert target.active_flags()["fast_parser"] is True

    approved = run_offline_agent(ctrl, "inc-http-101", choice_fn=lambda _: ("fast_parser", False))
    assert approved["applied"]["applied"] is True
    assert approved["retry"]["recovered"] is True

    # Retry against the FastAPI endpoint directly for batch-101 (must stay 3 records, no duplicates).
    state["doc"] = target.document
    healed = client.post(
        "/import",
        data={"batch_id": "batch-101"},
        files={"file": ("interaction.csv", csv_bytes, "text/csv")},
    )
    assert healed.status_code == 200
    assert healed.json()["incident_id"] is None
    batch_state = client.get("/batches/batch-101").json()
    assert batch_state["count"] == 3
    assert [r["invoice_id"] for r in batch_state["records"]] == ["INV-1", "INV-2", "INV-3"]


def test_second_fixture_bom_single_parser_via_fastapi_and_offline_agent(tmp_path: Path):
    state = {
        "doc": make_environment_document({"fast_parser": False, "dedupe_checker": False})
    }
    app = create_app(
        captures_dir=tmp_path,
        doc_fetcher=lambda: state["doc"],
        flag_evaluator=lambda identity, traits: evaluate_flags(state["doc"], identity=identity, traits=traits),
    )
    client = TestClient(app)
    assert client.post("/snapshot-baseline").status_code == 200

    state["doc"] = override_document(state["doc"], {"fast_parser": True, "dedupe_checker": True})
    bom_bytes = (FIXTURES / "bom_single_parser.csv").read_bytes()
    manifest_text = (FIXTURES / "bom_single_parser.manifest.json").read_text()
    broken = client.post(
        "/import",
        data={"batch_id": "batch-bom", "incident_id": "inc-http-bom", "manifest_json": manifest_text},
        files={"file": ("bom.csv", bom_bytes, "text/csv")},
    ).json()
    assert broken["status"] == "error"
    assert broken["incident_id"] == "inc-http-bom"
    assert broken["expected_source"] == "caller_manifest"
    assert (tmp_path / "inc-http-bom" / "manifest.json").exists()

    target = LocalSnapshotTarget(state["doc"])
    ctrl = RemediationController(target=target, captures_dir=tmp_path)
    res = run_offline_agent(ctrl, "inc-http-bom", choice_fn=lambda _: ("fast_parser", False))
    assert res["diagnosis"]["diagnosis"] == "single_culprit"
    assert res["retry"]["recovered"] is True
    assert res["retry"]["consumed_flags"]["dedupe_checker"] is True


def test_document_fingerprint_ignores_updated_at_timestamp():
    doc_a = make_environment_document({"fast_parser": False, "dedupe_checker": True})
    doc_b = make_environment_document({"fast_parser": False, "dedupe_checker": True})
    doc_a["updated_at"] = "2026-11-29T00:00:00Z"
    doc_b["updated_at"] = "2026-11-29T01:00:00Z"
    assert document_fingerprint(doc_a) == document_fingerprint(doc_b)


def test_capture_preserves_actual_http_outcome_when_snapshot_disagrees(tmp_path: Path):
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    stale_snapshot = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    served_doc = make_environment_document({"fast_parser": True, "dedupe_checker": True})

    app = create_app(
        captures_dir=tmp_path,
        doc_fetcher=lambda: stale_snapshot,
        flag_evaluator=lambda identity, traits: evaluate_flags(served_doc, identity=identity, traits=traits),
    )
    client = TestClient(app)
    (tmp_path / "baseline_env.json").write_text(json.dumps(baseline))

    csv_bytes = (FIXTURES / "interaction.csv").read_bytes()
    resp = client.post(
        "/import",
        data={"batch_id": "batch-drift", "incident_id": "inc-drift"},
        files={"file": ("interaction.csv", csv_bytes, "text/csv")},
    ).json()

    assert resp["consumed_flags"] == {"dedupe_checker": True, "fast_parser": True}
    assert [r["invoice_id"] for r in resp["records"]] == ["INV-2", "INV-3"]
    assert resp["reconcile"]["missing_ids"] == ["INV-1"]
    saved = json.loads((tmp_path / "inc-drift" / "incident.json").read_text())
    assert saved["batch_id"] == "batch-drift"
    assert saved["captured_flags"] == {"dedupe_checker": True, "fast_parser": True}
    assert [r["invoice_id"] for r in saved["records"]] == ["INV-2", "INV-3"]

    report = replay_incident("inc-drift", captures_dir=tmp_path)
    assert report["diagnosis"] == "inconclusive"
    assert report["reason"] == "symptom_not_reproducible"


def test_legacy_manifest_without_provenance_reports_unknown(tmp_path: Path):
    csv_bytes = (FIXTURES / "interaction.csv").read_bytes()
    expected = json.loads((FIXTURES / "interaction.manifest.json").read_text())
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current = make_environment_document({"fast_parser": True, "dedupe_checker": True})

    capture_incident("inc-legacy", csv_bytes, baseline, current, expected=expected, captures_dir=tmp_path)
    inc_path = tmp_path / "inc-legacy" / "incident.json"
    legacy = json.loads(inc_path.read_text())
    legacy.pop("expected_source", None)
    legacy.pop("batch_id", None)
    inc_path.write_text(json.dumps(legacy, indent=2) + "\n")

    report = replay_incident("inc-legacy", captures_dir=tmp_path)
    assert report["expected_source"] == "unknown"
    assert report["diagnosis"] == "flag_interaction"


def test_live_recovery_requires_batch_id_for_legacy_and_rejects_conflict(tmp_path: Path):
    csv_bytes = (FIXTURES / "interaction.csv").read_bytes()
    expected = json.loads((FIXTURES / "interaction.manifest.json").read_text())
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current = make_environment_document({"fast_parser": True, "dedupe_checker": True})

    class FakeLiveTarget(LocalSnapshotTarget):
        requires_batch_id = True

        def __init__(self, doc: dict[str, object]) -> None:
            super().__init__(doc)
            self.set_flag_calls = 0

        def set_flag(self, flag_name: str, enabled: bool) -> dict[str, bool]:
            self.set_flag_calls += 1
            return super().set_flag(flag_name, enabled)

    # Legacy bundle without batch_id blocks live writes until --batch-id is supplied.
    capture_incident("inc-old", csv_bytes, baseline, current, expected=expected, captures_dir=tmp_path)
    live_target = FakeLiveTarget(current)
    live_ctrl = RemediationController(target=live_target, captures_dir=tmp_path)
    live_ctrl.diagnose_incident("inc-old")
    blocked = live_ctrl.apply_flag_rollback("inc-old", "fast_parser", False)
    assert blocked["applied"] is False
    assert "legacy bundle" in blocked["error"].lower()
    assert live_target.set_flag_calls == 0

    # New bundle with recorded batch_id rejects conflicting explicit batch_id.
    capture_incident(
        "inc-new",
        csv_bytes,
        baseline,
        current,
        expected=expected,
        captures_dir=tmp_path,
        batch_id="batch-recorded",
    )
    conflict_ctrl = RemediationController(
        target=live_target,
        captures_dir=tmp_path,
        batch_id="batch-wrong",
    )
    conflict_ctrl.diagnose_incident("inc-new")
    conflicted = conflict_ctrl.apply_flag_rollback("inc-new", "fast_parser", False)
    assert conflicted["applied"] is False
    assert "conflicts" in conflicted["error"].lower()
    assert live_target.set_flag_calls == 0

    # Recovery must check stored records from get_batch, not just POST response records.
    class StaleBatchTarget(FakeLiveTarget):
        def get_batch(self, batch_id: str) -> dict[str, object]:
            return {"batch_id": batch_id, "count": 1, "records": [{"invoice_id": "INV-2", "amount": 20.0, "description": "stale"}]}

    stale_target = StaleBatchTarget(current)
    stale_ctrl = RemediationController(target=stale_target, captures_dir=tmp_path)
    stale_ctrl.diagnose_incident("inc-new")
    assert stale_ctrl.apply_flag_rollback("inc-new", "fast_parser", False)["applied"] is True
    stale_retry = stale_ctrl.retry_import("inc-new")
    assert stale_retry["recovered"] is False
    assert stale_retry["reconcile"]["missing_ids"] == ["INV-1", "INV-3"]

    # Using matching recorded batch_id with healthy storage readback recovers batch-recorded.
    good_target = FakeLiveTarget(current)
    good_ctrl = RemediationController(target=good_target, captures_dir=tmp_path)
    good_ctrl.diagnose_incident("inc-new")
    assert good_ctrl.apply_flag_rollback("inc-new", "fast_parser", False)["applied"] is True
    good_retry = good_ctrl.retry_import("inc-new")
    assert good_retry["recovered"] is True
    assert good_retry["batch_id"] == "batch-recorded"
    assert [r["invoice_id"] for r in good_target.get_batch("batch-recorded")["records"]] == ["INV-1", "INV-2", "INV-3"]

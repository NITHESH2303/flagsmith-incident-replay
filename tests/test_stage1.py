import json
from pathlib import Path

from incident_replay.importer import import_invoices
from incident_replay.reconcile import reconcile
from incident_replay.replay import (
    capture_incident,
    discover_changed_flags,
    make_environment_document,
    replay_incident,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _load_fixture(stem: str) -> tuple[bytes, dict[str, float]]:
    csv_bytes = (FIXTURES / f"{stem}.csv").read_bytes()
    manifest_path = FIXTURES / f"{stem}.manifest.json"
    expected = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    return csv_bytes, expected


def test_reconcile_catches_missing_extra_duplicate_and_mismatch():
    expected = {"INV-1": 10.0, "INV-2": 20.0, "INV-3": 30.0}
    records = [
        {"invoice_id": "INV-2", "amount": 20.0, "description": "ok"},
        {"invoice_id": "INV-2", "amount": 25.0, "description": "dup with mismatch"},
        {"invoice_id": "INV-4", "amount": 40.0, "description": "extra"},
    ]
    result = reconcile(records, expected)
    assert result["matched"] is False
    assert result["missing_ids"] == ["INV-1", "INV-3"]
    assert result["extra_ids"] == ["INV-4"]
    assert result["duplicate_ids"] == ["INV-2"]
    assert result["value_mismatches"] == {"INV-2": {"expected": 20.0, "observed": [20.0, 25.0]}}


def test_stage1_interaction_and_silent_loss(tmp_path: Path):
    csv_bytes, expected = _load_fixture("interaction")
    baseline_doc = make_environment_document(
        {"fast_parser": False, "dedupe_checker": False, "innocent_banner": True}
    )
    current_doc = make_environment_document(
        {"fast_parser": True, "dedupe_checker": True, "innocent_banner": True}
    )

    assert discover_changed_flags(baseline_doc, current_doc) == ["dedupe_checker", "fast_parser"]

    incident = capture_incident(
        "inc-interaction",
        csv_bytes,
        baseline_doc,
        current_doc,
        expected=expected,
        captures_dir=tmp_path,
    )
    assert incident["status"] == "ok"
    assert incident["reconcile"]["missing_ids"] == ["INV-1"]

    report_1 = replay_incident("inc-interaction", captures_dir=tmp_path)
    report_2 = replay_incident("inc-interaction", captures_dir=tmp_path)
    assert report_1["diagnosis"] == "flag_interaction"
    assert report_1["changed_flags"] == ["dedupe_checker", "fast_parser"]
    assert report_1["main_effects"] == {"dedupe_checker": 0.5, "fast_parser": 0.5}
    assert report_1["interaction_effects"] == {"dedupe_checker * fast_parser": 0.5}
    assert len(report_1["proposals"]) == 2
    assert {"changes": {"fast_parser": False}, "kept_enabled": ["dedupe_checker"]} in report_1["proposals"]
    assert {"changes": {"dedupe_checker": False}, "kept_enabled": ["fast_parser"]} in report_1["proposals"]
    assert report_1["trials"] == report_2["trials"]


def test_stage1_single_parser_fault(tmp_path: Path):
    csv_bytes, expected = _load_fixture("bom_single_parser")
    baseline_doc = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current_doc = make_environment_document({"fast_parser": True, "dedupe_checker": True})

    capture_incident(
        "inc-bom",
        csv_bytes,
        baseline_doc,
        current_doc,
        expected=expected,
        captures_dir=tmp_path,
    )
    report = replay_incident("inc-bom", captures_dir=tmp_path)
    assert report["diagnosis"] == "single_culprit"
    assert report["main_effects"] == {"dedupe_checker": 0.0, "fast_parser": 1.0}
    assert report["proposals"] == [
        {"changes": {"fast_parser": False}, "kept_enabled": ["dedupe_checker"]}
    ]


def test_stage1_malformed_control_refuses_rollback(tmp_path: Path):
    csv_bytes, _ = _load_fixture("malformed")
    expected = {"INV-1": 10.0, "INV-2": 20.0}
    baseline_doc = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current_doc = make_environment_document({"fast_parser": True, "dedupe_checker": True})

    capture_incident(
        "inc-malformed",
        csv_bytes,
        baseline_doc,
        current_doc,
        expected=expected,
        captures_dir=tmp_path,
    )
    report = replay_incident("inc-malformed", captures_dir=tmp_path)
    assert report["diagnosis"] == "no_rollback_supported"
    assert report["proposals"] == []
    assert all(not trial["passed"] for trial in report["trials"])


def test_stage1_insufficient_evidence_guards(tmp_path: Path):
    # Missing snapshot returns inconclusive.
    missing_report = replay_incident("inc-does-not-exist", captures_dir=tmp_path)
    assert missing_report["diagnosis"] == "inconclusive"
    assert missing_report["proposals"] == []

    # Unreproducible symptom (tampered recorded status) returns inconclusive.
    csv_bytes, expected = _load_fixture("interaction")
    baseline_doc = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current_doc = make_environment_document({"fast_parser": True, "dedupe_checker": True})
    capture_incident(
        "inc-tampered",
        csv_bytes,
        baseline_doc,
        current_doc,
        expected=expected,
        captures_dir=tmp_path,
    )
    inc_path = tmp_path / "inc-tampered" / "incident.json"
    tampered = json.loads(inc_path.read_text())
    tampered["status"] = "error"
    inc_path.write_text(json.dumps(tampered))

    repro_report = replay_incident("inc-tampered", captures_dir=tmp_path)
    assert repro_report["diagnosis"] == "inconclusive"
    assert repro_report["reason"] == "symptom_not_reproducible"
    assert repro_report["proposals"] == []


def test_import_and_reconcile_agree_on_interaction_fixture():
    csv_bytes, expected = _load_fixture("interaction")
    clean = import_invoices(csv_bytes, fast_parser=False, dedupe_checker=True)
    broken = import_invoices(csv_bytes, fast_parser=True, dedupe_checker=True)
    assert reconcile(clean, expected)["matched"] is True
    assert reconcile(broken, expected)["missing_ids"] == ["INV-1"]


def test_healthy_capture_yields_zero_proposals(tmp_path: Path):
    csv_bytes, expected = _load_fixture("interaction")
    baseline_doc = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    healthy_changed = make_environment_document({"fast_parser": True, "dedupe_checker": False})

    capture_incident(
        "inc-healthy-changed",
        csv_bytes,
        baseline_doc,
        healthy_changed,
        expected=expected,
        captures_dir=tmp_path,
    )
    report = replay_incident("inc-healthy-changed", captures_dir=tmp_path)
    assert report["diagnosis"] == "already_passing"
    assert report["proposals"] == []

    capture_incident(
        "inc-healthy-same",
        csv_bytes,
        baseline_doc,
        baseline_doc,
        expected=expected,
        captures_dir=tmp_path,
    )
    same_report = replay_incident("inc-healthy-same", captures_dir=tmp_path)
    assert same_report["diagnosis"] == "already_passing"
    assert same_report["proposals"] == []

import json
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient

from incident_replay.agent import LocalSnapshotTarget, RemediationController, run_offline_agent
from incident_replay.app import create_app
from incident_replay.replay import (
    capture_incident,
    evaluate_flags,
    format_report,
    inspect_distinct_csv,
    make_environment_document,
    override_document,
    replay_incident,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"

UNSEEN_CSV = (
    b'invoice_id,amount,description\n'
    b'N7,15.5,"First unseen\nline break"\n'
    b'Q9,42.0,Second unseen\n'
)


def test_order_check_discovers_unseen_ids_and_recovers_via_independent_reader(tmp_path: Path):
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
    assert client.post("/snapshot-baseline").status_code == 200

    state["doc"] = override_document(state["doc"], {"fast_parser": True, "dedupe_checker": True})
    resp = client.post(
        "/import",
        data={"batch_id": "batch-unseen", "incident_id": "inc-unseen", "capture": "true"},
        files={"file": ("unseen.csv", UNSEEN_CSV, "text/csv")},
    ).json()
    assert resp["incident_id"] == "inc-unseen"
    assert [r["invoice_id"] for r in resp["records"]] == ["Q9"]
    assert not (tmp_path / "inc-unseen" / "manifest.json").exists()

    report = replay_incident("inc-unseen", captures_dir=tmp_path, order_check=True)
    assert report["order_check"] is True
    assert report["expected_source"] == "independent_csv_reader"
    assert report["captured_pair"]["original_ids"] == ["Q9"]
    assert report["captured_pair"]["reordered_ids"] == ["N7"]
    assert report["captured_pair"]["only_in_original"] == ["Q9"]
    assert report["captured_pair"]["only_in_reordered"] == ["N7"]
    assert len(report["trials"]) == 4
    assert report["diagnosis"] == "flag_interaction"
    assert len(report["proposals"]) == 2
    text = format_report(report)
    assert "Only in original: ['Q9']" in text
    assert "Only in reordered: ['N7']" in text

    # Remove baseline_env.json only after checking agent auto/shared recovery with independent reader.
    target = LocalSnapshotTarget(state["doc"])
    ctrl = RemediationController(target=target, captures_dir=tmp_path, order_check=True)
    res = run_offline_agent(ctrl, "inc-unseen", choice_fn=lambda _: ("fast_parser", False))
    assert res["diagnosis"]["diagnosis"] == "flag_interaction"
    assert res["retry"]["recovered"] is True
    assert res["retry"]["batch_id"] == "batch-unseen"
    assert [r["invoice_id"] for r in target.get_batch("batch-unseen")["records"]] == ["N7", "Q9"]


def test_order_check_healthy_control_gives_zero_proposals(tmp_path: Path):
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    healthy = make_environment_document({"fast_parser": False, "dedupe_checker": True})
    capture_incident("inc-order-ok", UNSEEN_CSV, baseline, healthy, captures_dir=tmp_path, batch_id="b-ok")

    report = replay_incident("inc-order-ok", captures_dir=tmp_path, order_check=True)
    assert report["diagnosis"] == "already_passing"
    assert report["proposals"] == []
    assert report["captured_pair"]["original_ids"] == ["N7", "Q9"]
    assert report["captured_pair"]["reordered_ids"] == ["Q9", "N7"]
    assert report["captured_pair"]["pair_matched"] is True


def test_order_check_skips_repeated_ids_single_row_empty_and_malformed(tmp_path: Path):
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current = make_environment_document({"fast_parser": True, "dedupe_checker": True})

    # Conflicting duplicate IDs must not crash /import with baseline_env.json and must be skipped by order-check.
    dup_csv = b"invoice_id,amount,description\nINV-1,10.0,First\nINV-1,25.0,Second\nINV-2,30.0,Third\n"
    state = {"doc": current}
    app = create_app(
        captures_dir=tmp_path,
        doc_fetcher=lambda: state["doc"],
        flag_evaluator=lambda identity, traits: evaluate_flags(state["doc"], identity=identity, traits=traits),
    )
    (tmp_path / "baseline_env.json").write_text(json.dumps(baseline))
    client = TestClient(app)
    dup_resp = client.post(
        "/import",
        data={"batch_id": "b-dup", "incident_id": "inc-dup", "capture": "true"},
        files={"file": ("dup.csv", dup_csv, "text/csv")},
    ).json()
    assert dup_resp["expected_source"] == "none"
    assert dup_resp["incident_id"] == "inc-dup"

    dup_report = replay_incident("inc-dup", captures_dir=tmp_path, order_check=True)
    assert dup_report["diagnosis"] == "ineligible_for_order_check"
    assert dup_report["reason"] == "duplicate_ids"
    assert dup_report["proposals"] == []

    # Single-row and empty CSVs are ineligible.
    single_csv = b"invoice_id,amount,description\nINV-1,10.0,Only row\n"
    capture_incident("inc-single", single_csv, baseline, current, captures_dir=tmp_path)
    assert replay_incident("inc-single", captures_dir=tmp_path, order_check=True)["reason"] == "single_row"

    empty_csv = b"invoice_id,amount,description\n"
    capture_incident("inc-empty", empty_csv, baseline, current, captures_dir=tmp_path)
    assert replay_incident("inc-empty", captures_dir=tmp_path, order_check=True)["reason"] == "empty_csv"

    # Malformed CSV is ineligible for order check and stays on standard error-diagnosis refusal path.
    malformed_csv = (FIXTURES / "malformed.csv").read_bytes()
    capture_incident("inc-mal", malformed_csv, baseline, current, captures_dir=tmp_path)
    mal_order = replay_incident("inc-mal", captures_dir=tmp_path, order_check=True)
    assert mal_order["diagnosis"] == "ineligible_for_order_check"
    assert mal_order["reason"] == "malformed_csv"
    mal_std = replay_incident("inc-mal", captures_dir=tmp_path, order_check=False)
    assert mal_std["diagnosis"] == "no_rollback_supported"
    assert mal_std["proposals"] == []


def test_order_check_missing_baseline_bom_preservation_and_attribution_limit(tmp_path: Path):
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current = make_environment_document({"fast_parser": True, "dedupe_checker": True})

    # Missing baseline still reports the local order observation.
    capture_incident("inc-nobase", UNSEEN_CSV, baseline, current, captures_dir=tmp_path)
    (tmp_path / "inc-nobase" / "baseline_env.json").unlink()
    nobase = replay_incident("inc-nobase", captures_dir=tmp_path, order_check=True)
    assert nobase["diagnosis"] == "inconclusive"
    assert nobase["reason"] == "missing_baseline_for_attribution"
    assert nobase["captured_pair"]["only_in_original"] == ["Q9"]
    assert nobase["captured_pair"]["only_in_reordered"] == ["N7"]

    # More than 2 changed flags reports discovery and attribution limit.
    base_3 = make_environment_document({"fast_parser": False, "dedupe_checker": False, "innocent_banner": False})
    curr_3 = make_environment_document({"fast_parser": True, "dedupe_checker": True, "innocent_banner": True})
    capture_incident("inc-3flags", UNSEEN_CSV, base_3, curr_3, captures_dir=tmp_path)
    over = replay_incident("inc-3flags", captures_dir=tmp_path, order_check=True)
    assert over["diagnosis"] == "inconclusive"
    assert over["reason"] == "attribution_limit_exceeded"
    assert len(over["changed_flags"]) == 3
    assert over["captured_pair"]["only_in_original"] == ["Q9"]

    # BOM CSV fails identically in both orders under fast_parser=True -> no order violation detected.
    bom_bytes = (FIXTURES / "bom_single_parser.csv").read_bytes()
    assert inspect_distinct_csv(bom_bytes)["has_bom"] is True
    capture_incident("inc-bom-order", bom_bytes, baseline, current, captures_dir=tmp_path)
    bom_order = replay_incident("inc-bom-order", captures_dir=tmp_path, order_check=True)
    assert bom_order["diagnosis"] == "no_order_violation_detected"
    assert bom_order["proposals"] == []


def test_agent_auto_uses_order_check_when_expected_source_is_none(tmp_path: Path):
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current = make_environment_document({"fast_parser": True, "dedupe_checker": True})
    capture_incident(
        "inc-auto-order",
        UNSEEN_CSV,
        baseline,
        current,
        expected=None,
        expected_source="none",
        write_manifest=False,
        batch_id="batch-auto",
        captures_dir=tmp_path,
    )

    target = LocalSnapshotTarget(current)
    ctrl = RemediationController(target=target, captures_dir=tmp_path)
    diag = ctrl.diagnose_incident("inc-auto-order")
    assert diag["order_check"] is True
    assert diag["diagnosis"] == "flag_interaction"
    assert diag["captured_pair"]["only_in_original"] == ["Q9"]

    assert ctrl.apply_flag_rollback("inc-auto-order", "dedupe_checker", False)["applied"] is True
    retry = ctrl.retry_import("inc-auto-order")
    assert retry["recovered"] is True
    assert [r["invoice_id"] for r in target.get_batch("batch-auto")["records"]] == ["N7", "Q9"]


def test_replay_cli_order_check_runs_without_model_key(tmp_path: Path):
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current = make_environment_document({"fast_parser": True, "dedupe_checker": True})
    capture_incident("inc-cli-order", UNSEEN_CSV, baseline, current, captures_dir=tmp_path)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "incident_replay.replay",
            "inc-cli-order",
            "--captures-dir",
            str(tmp_path),
            "--order-check",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Diagnosis: flag_interaction" in proc.stdout
    assert "Only in original: ['Q9']" in proc.stdout
    assert "Only in reordered: ['N7']" in proc.stdout


def test_large_report_shows_counts_and_changed_ids(tmp_path: Path):
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    current = override_document(baseline, {"fast_parser": True, "dedupe_checker": True})
    csv = "invoice_id,amount,description\n" + "".join(
        f"ITEM-{i:04},1,Example\n" for i in range(1000)
    )
    capture_incident("large", csv.encode(), baseline, current, captures_dir=tmp_path)
    report = replay_incident("large", captures_dir=tmp_path, order_check=True)
    output = format_report(report)
    assert "999" in output and "1000" in output
    assert "Only in original: ['ITEM-0999']" in output
    assert "Only in reordered: ['ITEM-0000']" in output
    assert "ITEM-0500" not in output
    assert len(report["captured_pair"]["original_ids"]) == 999

import asyncio
import json
from pathlib import Path

from google.adk.tools import FunctionTool

from incident_replay.agent import (
    LocalSnapshotTarget,
    RemediationController,
    build_agent,
    run_interactive_cli,
)
from incident_replay.replay import capture_incident, make_environment_document

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _seed_incident(tmp_path: Path, stem: str, incident_id: str) -> tuple[Path, dict[str, object]]:
    csv_bytes = (FIXTURES / f"{stem}.csv").read_bytes()
    manifest_path = FIXTURES / f"{stem}.manifest.json"
    expected = json.loads(manifest_path.read_text()) if manifest_path.exists() else {"INV-1": 10.0, "INV-2": 20.0}
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False, "innocent_banner": True})
    current = make_environment_document({"fast_parser": True, "dedupe_checker": True, "innocent_banner": True})
    capture_incident(incident_id, csv_bytes, baseline, current, expected=expected, captures_dir=tmp_path)
    return tmp_path, current


def test_controller_enforces_diagnosis_and_recovers_on_approval(tmp_path: Path):
    _, current_doc = _seed_incident(tmp_path, "interaction", "inc-101")
    target = LocalSnapshotTarget(current_doc)
    ctrl = RemediationController(target=target, captures_dir=tmp_path)

    # Cannot apply before diagnosis.
    early = ctrl.apply_flag_rollback("inc-101", "fast_parser", False)
    assert early["applied"] is False

    diag = ctrl.diagnose_incident("inc-101")
    assert diag["diagnosis"] == "flag_interaction"
    assert len(diag["proposals"]) == 2

    # Unverified change rejected.
    bad_prop = ctrl.apply_flag_rollback("inc-101", "innocent_banner", False)
    assert bad_prop["applied"] is False

    # Approved verified change updates Flagsmith state and recovers live import.
    applied = ctrl.apply_flag_rollback("inc-101", "fast_parser", False)
    assert applied["applied"] is True
    assert applied["active_flags"]["fast_parser"] is False
    assert applied["active_flags"]["dedupe_checker"] is True

    retried = ctrl.retry_import("inc-101")
    assert retried["recovered"] is True
    assert retried["verified_flag_served"] is True
    assert retried["reconcile"]["matched"] is True
    assert [r["invoice_id"] for r in retried["records"]] == ["INV-1", "INV-2", "INV-3"]


def test_controller_blocks_write_when_environment_drifted(tmp_path: Path):
    _, current_doc = _seed_incident(tmp_path, "bom_single_parser", "inc-102")
    target = LocalSnapshotTarget(current_doc)
    ctrl = RemediationController(target=target, captures_dir=tmp_path)

    diag = ctrl.diagnose_incident("inc-102")
    assert diag["diagnosis"] == "single_culprit"

    # Mutate environment externally after diagnosis.
    target.set_flag("innocent_banner", False)
    stale = ctrl.apply_flag_rollback("inc-102", "fast_parser", False)
    assert stale["applied"] is False
    assert "changed since diagnosis" in stale["error"].lower()


def test_controller_discards_old_proposals_when_target_already_changed(tmp_path: Path):
    _, current_doc = _seed_incident(tmp_path, "interaction", "inc-drift")
    for order_check in (False, True):
        target = LocalSnapshotTarget(current_doc)
        ctrl = RemediationController(target, tmp_path, order_check=order_check)
        target.document["updated_at"] = "new poll timestamp"
        assert ctrl.diagnose_incident("inc-drift")["proposals"]

        target.set_flag("dedupe_checker", False)
        stale = ctrl.diagnose_incident("inc-drift")
        assert stale["reason"] == "environment_changed_since_capture"
        assert stale["proposals"] == []
        # Returning to the old configuration must not resurrect the old approval.
        target.set_flag("dedupe_checker", True)
        assert not ctrl.apply_flag_rollback("inc-drift", "fast_parser", False)["applied"]
        assert target.active_flags()["fast_parser"]


def test_controller_refuses_rollback_on_malformed_control(tmp_path: Path):
    _, current_doc = _seed_incident(tmp_path, "malformed", "inc-103")
    target = LocalSnapshotTarget(current_doc)
    ctrl = RemediationController(target=target, captures_dir=tmp_path)

    diag = ctrl.diagnose_incident("inc-103")
    assert diag["diagnosis"] == "no_rollback_supported"
    blocked = ctrl.apply_flag_rollback("inc-103", "fast_parser", False)
    assert blocked["applied"] is False


def test_adk_agent_requires_confirmation_on_rollback_tool(tmp_path: Path):
    _, current_doc = _seed_incident(tmp_path, "interaction", "inc-101")
    ctrl = RemediationController(target=LocalSnapshotTarget(current_doc), captures_dir=tmp_path)
    agent = build_agent(ctrl)

    confirm_tools = [
        tool for tool in agent.tools if isinstance(tool, FunctionTool) and tool.func.__name__ == "apply_flag_rollback"
    ]
    assert len(confirm_tools) == 1
    assert confirm_tools[0]._require_confirmation is True


def test_controller_refuses_already_passing_and_cli_blocks_legacy_live_without_batch_id(tmp_path: Path):
    csv_bytes = (FIXTURES / "interaction.csv").read_bytes()
    expected = json.loads((FIXTURES / "interaction.manifest.json").read_text())
    baseline = make_environment_document({"fast_parser": False, "dedupe_checker": False})
    healthy = make_environment_document({"fast_parser": True, "dedupe_checker": False})

    capture_incident("inc-ok", csv_bytes, baseline, healthy, expected=expected, captures_dir=tmp_path)
    ctrl = RemediationController(target=LocalSnapshotTarget(healthy), captures_dir=tmp_path)
    diag = ctrl.diagnose_incident("inc-ok")
    assert diag["diagnosis"] == "already_passing"
    assert diag["proposals"] == []
    assert ctrl.apply_flag_rollback("inc-ok", "fast_parser", False)["applied"] is False

    class GuardedLiveTarget(LocalSnapshotTarget):
        requires_batch_id = True

    rc = asyncio.run(
        run_interactive_cli(
            "inc-ok",
            captures_dir=tmp_path,
            target=GuardedLiveTarget(healthy),
            offline_agent=True,
        )
    )
    assert rc == 2

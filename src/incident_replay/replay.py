from __future__ import annotations

import argparse
import codecs
from collections import Counter
from collections.abc import Callable
from copy import deepcopy
import csv
import hashlib
import importlib
import io
from itertools import combinations, product
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from flagsmith import Flagsmith

from incident_replay.importer import REQUIRED_COLUMNS, import_invoices
from incident_replay.reconcile import manifest_from_records, reconcile

CAPTURES_DIR = Path("captures")
APP_VERSION = "0.1.0"


class InvalidCapturePath(ValueError):
    """A requested capture location is outside the supported bundle layout."""


def capture_bundle_dir(captures_dir: Path, incident_id: str) -> Path:
    """Resolve a single incident name inside the server-owned capture directory."""
    if (
        incident_id in {"", ".", "..", "baseline_env.json", ".gitkeep"}
        or Path(incident_id).name != incident_id
        or "\\" in incident_id
        or "\0" in incident_id
        or len(incident_id.encode()) > 255
    ):
        raise InvalidCapturePath("Use a single directory name for the incident.")
    bundle = captures_dir / incident_id
    if bundle.is_symlink() or (bundle.exists() and not bundle.is_dir()):
        raise InvalidCapturePath("The incident name must identify a capture directory.")
    files = ("incident.json", "payload.csv", "manifest.json", "current_env.json", "baseline_env.json")
    if any((bundle / name).is_symlink() for name in files):
        raise InvalidCapturePath("Capture files must be stored directly inside their bundle.")
    return bundle


def document_fingerprint(document: dict[str, object]) -> str:
    """Identify the evaluated environment snapshot independently of its refresh timestamp."""
    policy = {key: value for key, value in document.items() if key != "updated_at"}
    canonical = json.dumps(policy, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class _SnapshotHandler:
    """Offline Flagsmith handler backed by an in-memory environment document."""

    def __init__(self, document: dict[str, object]) -> None:
        self._document = document

    def get_environment(self) -> dict[str, object]:
        return self._document


def make_environment_document(flags: dict[str, bool], name: str = "Local") -> dict[str, object]:
    """Build a Flagsmith-compatible environment document for offline evaluation."""
    feature_states = [
        {
            "feature": {"id": index, "name": flag_name, "type": "STANDARD"},
            "enabled": enabled,
            "django_id": index,
            "feature_segment": None,
            "feature_state_value": None,
            "multivariate_feature_state_values": [],
        }
        for index, (flag_name, enabled) in enumerate(sorted(flags.items()), start=1)
    ]
    return {
        "api_key": "local-offline-snapshot",
        "name": name,
        "feature_states": feature_states,
        "project": {"id": 1, "name": "Incident Replay", "segments": []},
        "identity_overrides": [],
    }


def evaluate_flags(
    document: dict[str, object],
    identity: str = "demo-user",
    traits: dict[str, object] | None = None,
) -> dict[str, bool]:
    """Evaluate all boolean flags in a Flagsmith environment document."""
    sdk = Flagsmith(offline_mode=True, offline_handler=_SnapshotHandler(document))
    identity_flags = sdk.get_identity_flags(identity, traits or {})
    names = sorted(state["feature"]["name"] for state in document.get("feature_states", []))
    return {name: identity_flags.is_feature_enabled(name) for name in names}


def override_document(document: dict[str, object], overrides: dict[str, bool]) -> dict[str, object]:
    """Return a deep copy of document with specified boolean flags updated."""
    updated = deepcopy(document)
    seen: set[str] = set()
    for state in updated.get("feature_states", []):
        flag_name = state["feature"]["name"]
        if flag_name in overrides:
            state["enabled"] = overrides[flag_name]
            seen.add(flag_name)
    missing = sorted(set(overrides) - seen)
    if missing:
        raise ValueError(f"Flags absent from environment document: {missing}")
    return updated


def discover_changed_flags(
    baseline_doc: dict[str, object],
    current_doc: dict[str, object],
    identity: str = "demo-user",
    traits: dict[str, object] | None = None,
) -> list[str]:
    """Return sorted flag names whose evaluated value differs between two snapshots."""
    before = evaluate_flags(baseline_doc, identity=identity, traits=traits)
    after = evaluate_flags(current_doc, identity=identity, traits=traits)
    all_names = sorted(set(before) | set(after))
    return [name for name in all_names if before.get(name) != after.get(name)]


ImportAdapter = Callable[[bytes, dict[str, bool]], list[dict[str, object]]]


def resolve_import_adapter(spec: str | None = None) -> ImportAdapter:
    """Resolve an import adapter callable from module:func spec or use the invoice importer."""
    resolved_spec = spec if spec is not None else os.environ.get("INCIDENT_REPLAY_ADAPTER", "").strip()
    if not resolved_spec:
        return lambda raw_csv, flags: import_invoices(
            raw_csv,
            fast_parser=bool(flags.get("fast_parser", False)),
            dedupe_checker=bool(flags.get("dedupe_checker", False)),
        )
    if ":" not in resolved_spec:
        raise ValueError("INCIDENT_REPLAY_ADAPTER must use 'module:callable' format")
    module_name, attr_name = resolved_spec.split(":", 1)
    module = importlib.import_module(module_name)
    fn = getattr(module, attr_name)
    if not callable(fn):
        raise TypeError(f"Adapter {resolved_spec!r} is not callable")
    return fn


def run_import(
    raw_csv: bytes,
    flags: dict[str, bool],
    adapter: ImportAdapter | None = None,
) -> dict[str, object]:
    """Execute the production import path under supplied Flagsmith flags (or custom adapter)."""
    try:
        fn = adapter if adapter is not None else resolve_import_adapter()
        records = fn(raw_csv, flags)
        return {"status": "ok", "error": None, "records": records}
    except Exception as err:
        return {"status": "error", "error": f"{type(err).__name__}: {err}", "records": []}


def capture_incident(
    incident_id: str,
    raw_csv: bytes,
    baseline_doc: dict[str, object],
    current_doc: dict[str, object],
    expected: dict[str, float] | None = None,
    identity: str = "demo-user",
    traits: dict[str, object] | None = None,
    captures_dir: Path = CAPTURES_DIR,
    *,
    batch_id: str | None = None,
    expected_source: str | None = None,
    write_manifest: bool = True,
    consumed_flags: dict[str, bool] | None = None,
    outcome: dict[str, object] | None = None,
    reconcile_result: dict[str, object] | None = None,
) -> dict[str, object]:
    """Run or record an import under current_doc and persist a self-contained incident bundle."""
    active_flags = (
        dict(consumed_flags)
        if consumed_flags is not None
        else evaluate_flags(current_doc, identity=identity, traits=traits)
    )
    actual_outcome = outcome if outcome is not None else run_import(raw_csv, active_flags)
    actual_reconcile = (
        reconcile_result
        if outcome is not None
        else (
            reconcile(actual_outcome["records"], expected)
            if expected is not None and actual_outcome["status"] == "ok"
            else None
        )
    )
    resolved_source = expected_source or (
        "caller_manifest" if expected is not None and write_manifest else "none"
    )

    bundle_dir = capture_bundle_dir(captures_dir, incident_id)
    bundle_dir.mkdir(parents=True, exist_ok=True)
    (bundle_dir / "payload.csv").write_bytes(raw_csv)
    (bundle_dir / "baseline_env.json").write_text(json.dumps(baseline_doc, indent=2) + "\n")
    (bundle_dir / "current_env.json").write_text(json.dumps(current_doc, indent=2) + "\n")
    manifest_path = bundle_dir / "manifest.json"
    if expected is not None and write_manifest:
        manifest_path.write_text(json.dumps(expected, indent=2) + "\n")
    else:
        manifest_path.unlink(missing_ok=True)

    incident = {
        "incident_id": incident_id,
        "batch_id": batch_id,
        "app_version": APP_VERSION,
        "identity": identity,
        "traits": traits or {},
        "expected_source": resolved_source,
        "captured_flags": active_flags,
        "status": actual_outcome["status"],
        "error": actual_outcome["error"],
        "records": actual_outcome["records"],
        "reconcile": actual_reconcile,
    }
    (bundle_dir / "incident.json").write_text(json.dumps(incident, indent=2) + "\n")
    return incident


def _execute_trial(
    raw_csv: bytes,
    doc: dict[str, object],
    expected: dict[str, float],
    identity: str,
    traits: dict[str, object],
) -> dict[str, object]:
    consumed_flags = evaluate_flags(doc, identity=identity, traits=traits)
    outcome = run_import(raw_csv, consumed_flags)
    rec = (
        reconcile(outcome["records"], expected)
        if outcome["status"] == "ok"
        else None
    )
    passed = outcome["status"] == "ok" and bool(rec and rec["matched"])
    return {
        "consumed_flags": consumed_flags,
        "status": outcome["status"],
        "error": outcome["error"],
        "records": outcome["records"],
        "reconcile": rec,
        "passed": passed,
    }


def _same_outcome(a: dict[str, object], b: dict[str, object]) -> bool:
    return (
        a["status"] == b["status"]
        and a["error"] == b["error"]
        and a["records"] == b["records"]
        and a["consumed_flags"] == b["consumed_flags"]
    )


def inspect_distinct_csv(raw_csv: bytes) -> dict[str, object]:
    """Independently validate CSV bytes and build an expected manifest for distinct rows."""
    has_bom = raw_csv.startswith(codecs.BOM_UTF8)
    try:
        text = raw_csv.decode("utf-8-sig")
    except UnicodeDecodeError as err:
        return {"eligible": False, "reason": "malformed_csv", "error": str(err), "expected": None}

    lineterminator = "\r\n" if "\r\n" in text else "\n"
    rows = list(csv.reader(io.StringIO(text, newline="")))
    if not rows:
        return {"eligible": False, "reason": "empty_csv", "expected": None}

    header = rows[0]
    data_rows = rows[1:]
    if len(set(header)) != len(header) or not REQUIRED_COLUMNS.issubset(set(header)):
        return {"eligible": False, "reason": "malformed_csv", "expected": None}
    if not data_rows:
        return {"eligible": False, "reason": "empty_csv", "expected": None}

    id_idx = header.index("invoice_id")
    amt_idx = header.index("amount")
    expected: dict[str, float] = {}
    duplicates: set[str] = set()
    for row in data_rows:
        if len(row) != len(header):
            return {"eligible": False, "reason": "malformed_csv", "expected": None}
        invoice_id = row[id_idx].strip()
        if not invoice_id:
            return {"eligible": False, "reason": "malformed_csv", "expected": None}
        try:
            amount = float(row[amt_idx])
        except ValueError:
            return {"eligible": False, "reason": "malformed_csv", "expected": None}
        if not math.isfinite(amount):
            return {"eligible": False, "reason": "malformed_csv", "expected": None}
        if invoice_id in expected:
            duplicates.add(invoice_id)
        else:
            expected[invoice_id] = amount

    if duplicates:
        return {
            "eligible": False,
            "reason": "duplicate_ids",
            "duplicate_ids": sorted(duplicates),
            "expected": None,
        }
    if len(data_rows) < 2:
        return {"eligible": False, "reason": "single_row", "expected": None}

    return {
        "eligible": True,
        "reason": None,
        "expected": expected,
        "has_bom": has_bom,
        "lineterminator": lineterminator,
        "header": header,
        "rows": data_rows,
    }


def _encode_csv_rows(
    header: list[str],
    data_rows: list[list[str]],
    *,
    has_bom: bool,
    lineterminator: str = "\n",
) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator=lineterminator)
    writer.writerow(header)
    writer.writerows(data_rows)
    encoded = buf.getvalue().encode("utf-8")
    return (codecs.BOM_UTF8 + encoded) if has_bom else encoded


def _record_multiset(records: list[dict[str, object]]) -> Counter[tuple[str, float, str]]:
    return Counter(
        (str(rec["invoice_id"]), float(rec["amount"]), str(rec["description"]))
        for rec in records
    )


def _compare_pair_outcomes(
    orig_run: dict[str, object],
    reord_run: dict[str, object],
) -> dict[str, object]:
    orig_ids = [str(r["invoice_id"]) for r in orig_run["records"]]
    reord_ids = [str(r["invoice_id"]) for r in reord_run["records"]]
    orig_counts = Counter(orig_ids)
    reord_counts = Counter(reord_ids)
    only_orig = sorted((orig_counts - reord_counts).elements())
    only_reord = sorted((reord_counts - orig_counts).elements())

    if orig_run["status"] == "ok" and reord_run["status"] == "ok":
        pair_matched = _record_multiset(orig_run["records"]) == _record_multiset(reord_run["records"])
    else:
        pair_matched = (
            orig_run["status"] == reord_run["status"]
            and orig_run["error"] == reord_run["error"]
        )

    return {
        "original_ids": orig_ids,
        "reordered_ids": reord_ids,
        "only_in_original": only_orig,
        "only_in_reordered": only_reord,
        "pair_matched": pair_matched,
    }


def _compute_effects(
    trials: list[dict[str, object]],
    candidates: list[str],
) -> tuple[dict[str, float], dict[str, float]]:
    """Compute factorial main effects and pairwise interaction effects on failure rate."""
    main_effects: dict[str, float] = {}
    for flag in candidates:
        on_fails = [0.0 if t["passed"] else 1.0 for t in trials if t["consumed_flags"][flag]]
        off_fails = [0.0 if t["passed"] else 1.0 for t in trials if not t["consumed_flags"][flag]]
        if on_fails and off_fails:
            main_effects[flag] = round(sum(on_fails) / len(on_fails) - sum(off_fails) / len(off_fails), 4)

    interaction_effects: dict[str, float] = {}
    for flag_a, flag_b in combinations(candidates, 2):
        same = [0.0 if t["passed"] else 1.0 for t in trials if t["consumed_flags"][flag_a] == t["consumed_flags"][flag_b]]
        diff = [0.0 if t["passed"] else 1.0 for t in trials if t["consumed_flags"][flag_a] != t["consumed_flags"][flag_b]]
        if same and diff:
            interaction = round(sum(same) / len(same) - sum(diff) / len(diff), 4)
            if interaction != 0.0:
                interaction_effects[f"{flag_a} * {flag_b}"] = interaction
    return main_effects, interaction_effects


def _diagnose(
    captured_flags: dict[str, bool],
    candidates: list[str],
    trials: list[dict[str, object]],
) -> tuple[str, list[dict[str, object]]]:
    passing = [t for t in trials if t["passed"]]
    if not passing:
        return "no_rollback_supported", []

    deltas: list[tuple[int, dict[str, bool]]] = []
    for trial in passing:
        change = {
            flag: trial["consumed_flags"][flag]
            for flag in candidates
            if trial["consumed_flags"][flag] != captured_flags[flag]
        }
        if not change:
            return "already_passing", []
        deltas.append((len(change), change))

    min_changes = min(dist for dist, _ in deltas)
    minimal_repairs = [
        {"changes": change, "kept_enabled": [f for f in candidates if f not in change and captured_flags[f]]}
        for dist, change in deltas
        if dist == min_changes
    ]
    if min_changes == 1 and len(minimal_repairs) == 1:
        return "single_culprit", minimal_repairs
    return "flag_interaction", minimal_repairs


def _load_expected_for_standard_replay(
    bundle_dir: Path,
    incident: dict[str, object],
    raw_csv: bytes,
    baseline_doc: dict[str, object],
    identity: str,
    traits: dict[str, object],
) -> tuple[dict[str, float], str]:
    manifest_path = bundle_dir / "manifest.json"
    if manifest_path.exists():
        return json.loads(manifest_path.read_text()), str(incident.get("expected_source") or "unknown")

    baseline_flags = evaluate_flags(baseline_doc, identity=identity, traits=traits)
    baseline_run = run_import(raw_csv, baseline_flags)
    if baseline_run["status"] != "ok":
        return {}, str(incident.get("expected_source") or "none")
    try:
        expected = manifest_from_records(baseline_run["records"])
    except ValueError:
        return {}, str(incident.get("expected_source") or "none")
    return expected, str(incident.get("expected_source") or "baseline_env")


def replay_order_check(
    incident_id: str,
    captures_dir: Path = CAPTURES_DIR,
    output_dir: Path | None = None,
) -> dict[str, object]:
    """Run a paired row-order metamorphic replay on a captured bundle without requiring a manifest."""
    bundle_dir = capture_bundle_dir(captures_dir, incident_id)
    required_files = ["incident.json", "payload.csv", "current_env.json"]
    if any(not (bundle_dir / fname).exists() for fname in required_files):
        return {
            "incident_id": incident_id,
            "order_check": True,
            "diagnosis": "inconclusive",
            "reason": "missing_capture_or_snapshot",
            "proposals": [],
            "trials": [],
        }

    incident = json.loads((bundle_dir / "incident.json").read_text())
    raw_csv = (bundle_dir / "payload.csv").read_bytes()
    current_doc = json.loads((bundle_dir / "current_env.json").read_text())
    identity = incident.get("identity", "demo-user")
    traits = incident.get("traits", {})

    eligibility = inspect_distinct_csv(raw_csv)
    if not eligibility["eligible"]:
        return {
            "incident_id": incident_id,
            "batch_id": incident.get("batch_id"),
            "order_check": True,
            "diagnosis": "ineligible_for_order_check",
            "reason": eligibility["reason"],
            "eligibility": eligibility,
            "proposals": [],
            "trials": [],
        }

    header: list[str] = eligibility["header"]
    data_rows: list[list[str]] = eligibility["rows"]
    has_bom = bool(eligibility["has_bom"])
    lineterminator = str(eligibility["lineterminator"])
    same_order_bytes = _encode_csv_rows(header, data_rows, has_bom=has_bom, lineterminator=lineterminator)
    reordered_rows = [data_rows[-1], *data_rows[:-1]]
    reordered_bytes = _encode_csv_rows(header, reordered_rows, has_bom=has_bom, lineterminator=lineterminator)

    manifest_path = bundle_dir / "manifest.json"
    if manifest_path.exists():
        expected: dict[str, float] = json.loads(manifest_path.read_text())
        expected_source = str(incident.get("expected_source") or "unknown")
    else:
        expected = eligibility["expected"]
        expected_source = "independent_csv_reader"

    current_flags = evaluate_flags(current_doc, identity=identity, traits=traits)
    orig_1 = run_import(raw_csv, current_flags)
    ctrl_1 = run_import(same_order_bytes, current_flags)
    captured_snapshot = {
        "status": incident["status"],
        "error": incident["error"],
        "records": incident["records"],
        "consumed_flags": incident["captured_flags"],
    }
    orig_with_flags = {"consumed_flags": current_flags, **orig_1}
    if not _same_outcome(orig_with_flags, captured_snapshot):
        return {
            "incident_id": incident_id,
            "batch_id": incident.get("batch_id"),
            "order_check": True,
            "expected_source": expected_source,
            "diagnosis": "inconclusive",
            "reason": "symptom_not_reproducible",
            "proposals": [],
            "trials": [],
        }

    if (
        orig_1["status"] != ctrl_1["status"]
        or orig_1["error"] != ctrl_1["error"]
        or orig_1["records"] != ctrl_1["records"]
    ):
        return {
            "incident_id": incident_id,
            "batch_id": incident.get("batch_id"),
            "order_check": True,
            "expected_source": expected_source,
            "diagnosis": "inconclusive",
            "reason": "reencoding_changed_outcome",
            "proposals": [],
            "trials": [],
        }

    reord_1 = run_import(reordered_bytes, current_flags)
    captured_pair = _compare_pair_outcomes(orig_1, reord_1)
    if captured_pair["pair_matched"]:
        orig_rec = reconcile(orig_1["records"], expected) if orig_1["status"] == "ok" else None
        if orig_1["status"] == "ok" and orig_rec and orig_rec["matched"]:
            return {
                "incident_id": incident_id,
                "batch_id": incident.get("batch_id"),
                "order_check": True,
                "expected_source": expected_source,
                "app_version": incident.get("app_version"),
                "changed_flags": [],
                "captured_status": incident["status"],
                "captured_reconcile": orig_rec,
                "captured_pair": captured_pair,
                "main_effects": {},
                "interaction_effects": {},
                "diagnosis": "already_passing",
                "proposals": [],
                "trials": [],
            }
        return {
            "incident_id": incident_id,
            "batch_id": incident.get("batch_id"),
            "order_check": True,
            "expected_source": expected_source,
            "captured_status": incident["status"],
            "captured_reconcile": orig_rec,
            "captured_pair": captured_pair,
            "diagnosis": "no_order_violation_detected",
            "reason": "order_independent_at_captured_settings",
            "proposals": [],
            "trials": [],
        }

    orig_2 = run_import(raw_csv, current_flags)
    reord_2 = run_import(reordered_bytes, current_flags)
    if (
        orig_1["status"] != orig_2["status"]
        or orig_1["error"] != orig_2["error"]
        or orig_1["records"] != orig_2["records"]
        or reord_1["status"] != reord_2["status"]
        or reord_1["error"] != reord_2["error"]
        or reord_1["records"] != reord_2["records"]
    ):
        return {
            "incident_id": incident_id,
            "batch_id": incident.get("batch_id"),
            "order_check": True,
            "expected_source": expected_source,
            "captured_pair": captured_pair,
            "diagnosis": "inconclusive",
            "reason": "order_difference_not_reproducible",
            "proposals": [],
            "trials": [],
        }

    baseline_path = bundle_dir / "baseline_env.json"
    if not baseline_path.exists():
        return {
            "incident_id": incident_id,
            "batch_id": incident.get("batch_id"),
            "order_check": True,
            "expected_source": expected_source,
            "captured_pair": captured_pair,
            "diagnosis": "inconclusive",
            "reason": "missing_baseline_for_attribution",
            "proposals": [],
            "trials": [],
        }

    baseline_doc = json.loads(baseline_path.read_text())
    candidates = discover_changed_flags(baseline_doc, current_doc, identity=identity, traits=traits)
    if not candidates:
        return {
            "incident_id": incident_id,
            "batch_id": incident.get("batch_id"),
            "order_check": True,
            "expected_source": expected_source,
            "captured_pair": captured_pair,
            "diagnosis": "inconclusive",
            "reason": "no_flag_changes_detected",
            "proposals": [],
            "trials": [],
        }
    if len(candidates) > 2:
        return {
            "incident_id": incident_id,
            "batch_id": incident.get("batch_id"),
            "order_check": True,
            "expected_source": expected_source,
            "changed_flags": candidates,
            "captured_pair": captured_pair,
            "diagnosis": "inconclusive",
            "reason": "attribution_limit_exceeded",
            "proposals": [],
            "trials": [],
        }

    trials: list[dict[str, object]] = []
    with TemporaryDirectory() as tmp_root:
        dest_root = output_dir if output_dir is not None else Path(tmp_root)
        dest_root.mkdir(parents=True, exist_ok=True)
        for index, bits in enumerate(product((False, True), repeat=len(candidates)), start=1):
            combo = dict(zip(candidates, bits))
            trial_doc = override_document(current_doc, combo)
            consumed_flags = evaluate_flags(trial_doc, identity=identity, traits=traits)
            orig_run = run_import(raw_csv, consumed_flags)
            reord_run = run_import(reordered_bytes, consumed_flags)
            pair_info = _compare_pair_outcomes(orig_run, reord_run)
            orig_rec = reconcile(orig_run["records"], expected) if orig_run["status"] == "ok" else None
            reord_rec = reconcile(reord_run["records"], expected) if reord_run["status"] == "ok" else None
            passed = (
                orig_run["status"] == "ok"
                and reord_run["status"] == "ok"
                and bool(pair_info["pair_matched"])
                and bool(orig_rec and orig_rec["matched"])
                and bool(reord_rec and reord_rec["matched"])
            )
            trial = {
                "consumed_flags": consumed_flags,
                "status": orig_run["status"],
                "error": orig_run["error"],
                "records": orig_run["records"],
                "reconcile": orig_rec,
                "reordered_reconcile": reord_rec,
                "passed": passed,
                **pair_info,
            }
            (dest_root / f"trial_{index}.json").write_text(json.dumps(trial, indent=2) + "\n")
            trials.append(trial)

    diagnosis, proposals = _diagnose(incident["captured_flags"], candidates, trials)
    main_effects, interaction_effects = _compute_effects(trials, candidates)
    return {
        "incident_id": incident_id,
        "batch_id": incident.get("batch_id"),
        "order_check": True,
        "expected_source": expected_source,
        "app_version": incident.get("app_version"),
        "changed_flags": candidates,
        "captured_status": incident["status"],
        "captured_reconcile": incident.get("reconcile"),
        "captured_pair": captured_pair,
        "main_effects": main_effects,
        "interaction_effects": interaction_effects,
        "tested_fingerprint": document_fingerprint(current_doc),
        "diagnosis": diagnosis,
        "proposals": proposals,
        "trials": trials,
    }


def replay_incident(
    incident_id: str,
    captures_dir: Path = CAPTURES_DIR,
    output_dir: Path | None = None,
    *,
    order_check: bool = False,
) -> dict[str, object]:
    """Replay a captured incident across changed Flagsmith configs in fresh isolated runs."""
    if order_check:
        return replay_order_check(incident_id, captures_dir=captures_dir, output_dir=output_dir)

    bundle_dir = capture_bundle_dir(captures_dir, incident_id)
    required_files = ["incident.json", "payload.csv", "baseline_env.json", "current_env.json"]
    if any(not (bundle_dir / fname).exists() for fname in required_files):
        return {
            "incident_id": incident_id,
            "diagnosis": "inconclusive",
            "reason": "missing_capture_or_snapshot",
            "proposals": [],
            "trials": [],
        }

    incident = json.loads((bundle_dir / "incident.json").read_text())
    raw_csv = (bundle_dir / "payload.csv").read_bytes()
    baseline_doc = json.loads((bundle_dir / "baseline_env.json").read_text())
    current_doc = json.loads((bundle_dir / "current_env.json").read_text())
    identity = incident.get("identity", "demo-user")
    traits = incident.get("traits", {})

    expected, expected_source = _load_expected_for_standard_replay(
        bundle_dir, incident, raw_csv, baseline_doc, identity, traits
    )

    # Verify deterministic reproduction in two isolated replays before testing alternatives.
    repro_1 = _execute_trial(raw_csv, current_doc, expected, identity, traits)
    repro_2 = _execute_trial(raw_csv, current_doc, expected, identity, traits)
    captured_snapshot = {
        "status": incident["status"],
        "error": incident["error"],
        "records": incident["records"],
        "consumed_flags": incident["captured_flags"],
    }
    if not (_same_outcome(repro_1, repro_2) and _same_outcome(repro_1, captured_snapshot)):
        return {
            "incident_id": incident_id,
            "diagnosis": "inconclusive",
            "reason": "symptom_not_reproducible",
            "proposals": [],
            "trials": [],
        }

    candidates = discover_changed_flags(baseline_doc, current_doc, identity=identity, traits=traits)
    if not candidates:
        if repro_1["passed"] and expected:
            return {
                "incident_id": incident_id,
                "batch_id": incident.get("batch_id"),
                "expected_source": expected_source,
                "app_version": incident.get("app_version"),
                "changed_flags": [],
                "captured_status": incident["status"],
                "captured_reconcile": incident.get("reconcile"),
                "main_effects": {},
                "interaction_effects": {},
                "diagnosis": "already_passing",
                "proposals": [],
                "trials": [repro_1],
            }
        return {
            "incident_id": incident_id,
            "diagnosis": "inconclusive",
            "reason": "no_flag_changes_detected",
            "proposals": [],
            "trials": [],
        }

    trials: list[dict[str, object]] = []
    with TemporaryDirectory() as tmp_root:
        dest_root = output_dir if output_dir is not None else Path(tmp_root)
        dest_root.mkdir(parents=True, exist_ok=True)
        for index, bits in enumerate(product((False, True), repeat=len(candidates)), start=1):
            combo = dict(zip(candidates, bits))
            trial_doc = override_document(current_doc, combo)
            trial = _execute_trial(raw_csv, trial_doc, expected, identity, traits)
            (dest_root / f"trial_{index}.json").write_text(json.dumps(trial, indent=2) + "\n")
            trials.append(trial)

    diagnosis, proposals = _diagnose(incident["captured_flags"], candidates, trials)
    main_effects, interaction_effects = _compute_effects(trials, candidates)
    return {
        "incident_id": incident_id,
        "batch_id": incident.get("batch_id"),
        "expected_source": expected_source,
        "app_version": incident.get("app_version"),
        "changed_flags": candidates,
        "captured_status": incident["status"],
        "captured_reconcile": incident.get("reconcile"),
        "main_effects": main_effects,
        "interaction_effects": interaction_effects,
        "tested_fingerprint": document_fingerprint(current_doc),
        "diagnosis": diagnosis,
        "proposals": proposals,
        "trials": trials,
    }


def format_ids(ids: list[str]) -> str:
    """Keep small examples legible and cap the number of IDs printed per list."""
    if len(ids) <= 5:
        return str(ids)
    return f"{len(ids)} IDs (first 5: {ids[:5]})"


def format_report(report: dict[str, object]) -> str:
    """Format a human-readable replay evidence table and causal diagnosis."""
    lines = [
        f"Incident: {report['incident_id']}  |  Diagnosis: {report['diagnosis']}",
    ]
    if report.get("order_check"):
        lines.append("Mode: order-check (last row moved to front)")
    if "expected_source" in report:
        lines.append(f"Comparison source: {report.get('expected_source', 'unknown')}")

    pair = report.get("captured_pair")
    if isinstance(pair, dict):
        lines.append(f"Captured original IDs:  {format_ids(pair['original_ids'])}")
        lines.append(f"Captured reordered IDs: {format_ids(pair['reordered_ids'])}")
        if pair.get("only_in_original") or pair.get("only_in_reordered"):
            lines.append(
                f"Only in original: {format_ids(pair['only_in_original'])}  |  "
                f"Only in reordered: {format_ids(pair['only_in_reordered'])}"
            )

    if "reason" in report:
        lines.append(f"Reason: {report['reason']}")
        if report.get("changed_flags"):
            lines.append(f"Changed flags discovered from Flagsmith diff: {', '.join(report['changed_flags'])}")
        return "\n".join(lines)

    candidates: list[str] = report["changed_flags"]
    if candidates:
        lines.append(f"Changed flags discovered from Flagsmith diff: {', '.join(candidates)}")
        lines.append("")
        header = "  ".join(candidates) + "  |  Result"
        lines.append(header)
        lines.append("-" * len(header) + "------------------------------")
        for trial in report["trials"]:
            flags_str = "  ".join("ON " if trial["consumed_flags"][f] else "OFF" for f in candidates)
            if report.get("order_check"):
                pair_label = f"original={len(trial['original_ids'])}, reordered={len(trial['reordered_ids'])}"
                if trial["passed"]:
                    summary = f"PASS ({pair_label})"
                elif trial["status"] == "error":
                    summary = f"ERROR ({trial['error']})"
                elif not trial["pair_matched"]:
                    summary = (
                        f"ORDER DRIFT ({pair_label}; only_orig={format_ids(trial['only_in_original'])}, "
                        f"only_reord={format_ids(trial['only_in_reordered'])})"
                    )
                else:
                    rec = trial["reconcile"] or {}
                    summary = f"CONSISTENT LOSS ({pair_label}; missing={format_ids(rec.get('missing_ids', []))})"
            elif trial["passed"]:
                summary = f"PASS ({len(trial['records'])} records match)"
            elif trial["status"] == "error":
                summary = f"ERROR ({trial['error']})"
            else:
                rec = trial["reconcile"] or {}
                summary = f"SILENT DRIFT (missing={format_ids(rec.get('missing_ids', []))}, dup={format_ids(rec.get('duplicate_ids', []))})"
            lines.append(f"{flags_str}  |  {summary}")

        lines.append("")
        lines.append(f"Main effects: {report['main_effects']}  |  Interactions: {report['interaction_effects']}")
    if report["proposals"]:
        lines.append("Verified repair options:")
        for idx, prop in enumerate(report["proposals"], start=1):
            lines.append(f"  {idx}. Set {prop['changes']} (keeps enabled: {prop['kept_enabled']})")
    elif report["diagnosis"] == "already_passing":
        lines.append("Captured configuration already passes; no rollback needed.")
    else:
        lines.append("No flag rollback supported by evidence.")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay a captured Flagsmith incident.")
    parser.add_argument("incident_id", help="Incident folder name inside captures/")
    parser.add_argument("--captures-dir", type=Path, default=CAPTURES_DIR)
    parser.add_argument(
        "--order-check",
        action="store_true",
        help="Run paired row-order metamorphic check without requiring a manifest",
    )
    args = parser.parse_args()
    report = replay_incident(
        args.incident_id,
        captures_dir=args.captures_dir,
        order_check=args.order_check,
    )
    print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

from collections import Counter, defaultdict
import math


def manifest_from_records(records: list[dict[str, object]]) -> dict[str, float]:
    """Build an expected {invoice_id: amount} manifest from a clean baseline run."""
    manifest: dict[str, float] = {}
    for record in records:
        invoice_id = str(record["invoice_id"])
        if invoice_id in manifest:
            raise ValueError(f"Duplicate invoice_id in baseline records: {invoice_id}")
        manifest[invoice_id] = float(record["amount"])
    return manifest


def reconcile(records: list[dict[str, object]], expected: dict[str, float]) -> dict[str, object]:
    """Compare imported invoice records against an expected ID-to-amount manifest."""
    counts: Counter[str] = Counter()
    amounts_by_id: dict[str, list[float]] = defaultdict(list)
    for record in records:
        invoice_id = str(record["invoice_id"])
        counts[invoice_id] += 1
        amounts_by_id[invoice_id].append(float(record["amount"]))

    missing_ids = [inv_id for inv_id in sorted(expected) if counts[inv_id] == 0]
    extra_ids = [inv_id for inv_id in sorted(counts) if inv_id not in expected]
    duplicate_ids = [inv_id for inv_id in sorted(counts) if counts[inv_id] > 1]

    value_mismatches: dict[str, dict[str, object]] = {}
    for inv_id, expected_amount in sorted(expected.items()):
        observed = amounts_by_id.get(inv_id)
        if not observed:
            continue
        if any(not math.isclose(val, expected_amount, rel_tol=1e-9, abs_tol=1e-9) for val in observed):
            value_mismatches[inv_id] = {
                "expected": expected_amount,
                "observed": observed,
            }

    matched = not (missing_ids or extra_ids or duplicate_ids or value_mismatches)
    return {
        "matched": matched,
        "missing_ids": missing_ids,
        "extra_ids": extra_ids,
        "duplicate_ids": duplicate_ids,
        "value_mismatches": value_mismatches,
    }

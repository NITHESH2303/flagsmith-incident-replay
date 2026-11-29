import csv
import io
from collections.abc import Iterator

REQUIRED_COLUMNS = {"invoice_id", "amount", "description"}


def parse_rows(text: str, fast_parser: bool) -> list[dict[str, str]] | Iterator[dict[str, str]]:
    """Parse CSV text into reusable dicts or a one-pass row iterator."""
    reader = csv.DictReader(io.StringIO(text))
    fieldnames = reader.fieldnames or []
    if not REQUIRED_COLUMNS.issubset(fieldnames):
        missing = sorted(REQUIRED_COLUMNS - set(fieldnames))
        raise ValueError(f"Missing required columns: {missing}")
    return (row for row in reader) if fast_parser else list(reader)


def import_invoices(raw_csv: bytes, fast_parser: bool, dedupe_checker: bool) -> list[dict[str, object]]:
    """Import validated invoice records from raw CSV bytes under active flag settings."""
    encoding = "utf-8" if fast_parser else "utf-8-sig"
    text = raw_csv.decode(encoding)
    rows = parse_rows(text, fast_parser)

    if dedupe_checker:
        first = next(iter(rows), None)
        if first is not None and not (first.get("invoice_id") or "").strip():
            raise ValueError("Missing invoice_id in first row")

    seen: set[str] = set()
    records: list[dict[str, object]] = []
    for row in rows:
        if None in row or any(row.get(col) is None for col in REQUIRED_COLUMNS):
            raise ValueError("Malformed CSV row")
        invoice_id = row["invoice_id"].strip()
        if not invoice_id:
            raise ValueError("Empty invoice_id")
        amount = float(row["amount"])
        if dedupe_checker:
            if invoice_id in seen:
                continue
            seen.add(invoice_id)
        records.append({
            "invoice_id": invoice_id,
            "amount": amount,
            "description": row["description"],
        })
    return records

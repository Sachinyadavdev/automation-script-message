"""CSV & Excel importer with automatic LinkedIn Connections.csv preamble detection."""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .database import Database
from .safety import normalize_linkedin_url
from .templating import normalize_key

HEADER_ALIASES: dict[str, str] = {
    "first_name": "first_name",
    "firstname": "first_name",
    "given_name": "first_name",
    "last_name": "last_name",
    "lastname": "last_name",
    "surname": "last_name",
    "family_name": "last_name",
    "full_name": "full_name",
    "name": "full_name",
    "contact_name": "full_name",
    "url": "profile_url",
    "profile_url": "profile_url",
    "linkedin_url": "profile_url",
    "linkedin": "profile_url",
    "linkedin_profile": "profile_url",
    "profile": "profile_url",
    "company": "company",
    "organization": "company",
    "employer": "company",
    "current_company": "company",
    "position": "position",
    "title": "position",
    "job_title": "position",
    "current_role": "position",
    "target_role": "target_role",
    "role": "target_role",
    "referral_role": "target_role",
    "job_role": "target_role",
    "job_link": "job_link",
    "job_url": "job_link",
    "posting_url": "job_link",
    "email": "email",
    "email_address": "email",
    "connected_on": "connected_on",
    "custom_note": "custom_note",
    "note": "custom_note",
    "personal_note": "custom_note",
    "icebreaker": "custom_note",
    "custom_message": "custom_message",
    "message": "custom_message",
    "draft_message": "custom_message",
    "personalized_message": "custom_message",
}

CANONICAL_FIELDS = {
    "first_name",
    "last_name",
    "full_name",
    "profile_url",
    "company",
    "position",
    "target_role",
    "job_link",
    "email",
    "connected_on",
    "custom_note",
    "custom_message",
}


@dataclass
class ImportSummary:
    inserted: int = 0
    updated: int = 0
    skipped_sent: int = 0
    skipped_invalid: int = 0
    skipped_duplicate_in_file: int = 0
    errors: list[str] = field(default_factory=list)
    detected_columns: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "inserted": self.inserted,
            "updated": self.updated,
            "skipped_sent": self.skipped_sent,
            "skipped_invalid": self.skipped_invalid,
            "skipped_duplicate_in_file": self.skipped_duplicate_in_file,
            "errors": self.errors[:25],
            "detected_columns": self.detected_columns,
        }


def _decode_bytes(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _strip_linkedin_notes_preamble(text: str) -> str:
    """LinkedIn's official Connections.csv begins with a 'Notes:' section before headers."""
    lines = text.splitlines()
    saw_notes = any(line.strip().lower().startswith("notes:") for line in lines[:5])
    if not saw_notes:
        return text

    for idx, line in enumerate(lines[:15]):
        stripped = line.strip()
        if not stripped:
            continue
        lower = stripped.lower()
        if lower.startswith("notes:"):
            continue
        if ("first name" in lower and "url" in lower) or ("profile_url" in lower) or ("full name" in lower and "url" in lower):
            return "\n".join(lines[idx:])
    return text


def parse_csv_text(text: str) -> tuple[list[str], list[dict[str, str]]]:
    cleaned = _strip_linkedin_notes_preamble(text)
    sample = cleaned[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel

    reader = csv.DictReader(io.StringIO(cleaned), dialect=dialect)
    headers = [h.strip() for h in (reader.fieldnames or []) if h and h.strip()]
    rows: list[dict[str, str]] = []
    for row in reader:
        cleaned_row = {
            k.strip(): (v.strip() if isinstance(v, str) else str(v or "").strip())
            for k, v in row.items()
            if k and k.strip()
        }
        if any(cleaned_row.values()):
            rows.append(cleaned_row)
    return headers, rows


def parse_xlsx_bytes(raw: bytes) -> tuple[list[str], list[dict[str, str]]]:
    try:
        import openpyxl  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError(
            "Excel (.xlsx) support requires openpyxl. Install it with: pip install openpyxl"
        ) from exc

    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    ws = wb.active
    raw_rows = list(ws.iter_rows(values_only=True))
    wb.close()

    if not raw_rows:
        return [], []

    header_idx = 0
    for idx, row in enumerate(raw_rows[:10]):
        joined = " ".join(str(c or "").lower() for c in row)
        if "url" in joined or "linkedin" in joined or "first name" in joined or "name" in joined:
            header_idx = idx
            break

    headers = [str(c or "").strip() for c in raw_rows[header_idx]]
    rows: list[dict[str, str]] = []
    for raw_row in raw_rows[header_idx + 1 :]:
        item: dict[str, str] = {}
        for col_idx, header in enumerate(headers):
            if not header:
                continue
            val = raw_row[col_idx] if col_idx < len(raw_row) else ""
            item[header] = "" if val is None else str(val).strip()
        if any(item.values()):
            rows.append(item)
    return [h for h in headers if h], rows


def map_row_to_contact(row: dict[str, str]) -> dict[str, Any]:
    mapped: dict[str, Any] = {field: "" for field in CANONICAL_FIELDS}
    extra: dict[str, str] = {}

    for raw_key, raw_val in row.items():
        norm_key = normalize_key(raw_key)
        canonical = HEADER_ALIASES.get(norm_key)
        if canonical:
            # Do not overwrite an already-populated canonical field with blank
            if raw_val or not mapped[canonical]:
                mapped[canonical] = raw_val
        else:
            if raw_val:
                extra[norm_key] = raw_val

    mapped["profile_url"] = normalize_linkedin_url(mapped["profile_url"])
    if not mapped["full_name"]:
        mapped["full_name"] = f"{mapped['first_name']} {mapped['last_name']}".strip()
    if not mapped["first_name"] and mapped["full_name"]:
        mapped["first_name"] = mapped["full_name"].split()[0]
    mapped["extra_json"] = json.dumps(extra, ensure_ascii=False)
    return mapped


def import_rows(
    db: Database,
    headers: list[str],
    rows: list[dict[str, str]],
    overwrite_sent: bool = False,
) -> ImportSummary:
    summary = ImportSummary(detected_columns=[normalize_key(h) for h in headers])
    seen_urls: set[str] = set()

    for line_no, row in enumerate(rows, start=2):
        try:
            contact_data = map_row_to_contact(row)
        except ValueError as exc:
            summary.skipped_invalid += 1
            summary.errors.append(f"Row {line_no}: {exc}")
            continue

        url = contact_data["profile_url"]
        if url in seen_urls:
            summary.skipped_duplicate_in_file += 1
            continue
        seen_urls.add(url)

        outcome, _ = db.upsert_contact(contact_data, overwrite_sent=overwrite_sent)
        if outcome == "inserted":
            summary.inserted += 1
        elif outcome == "updated":
            summary.updated += 1
        elif outcome == "skipped_sent":
            summary.skipped_sent += 1

    db.log_event(
        mode="import",
        status="ok",
        details=(
            f"Imported {summary.inserted} new, updated {summary.updated}, "
            f"skipped {summary.skipped_sent} already sent, {summary.skipped_invalid} invalid."
        ),
    )
    return summary


def import_file(db: Database, file_path: Path | str, overwrite_sent: bool = False) -> ImportSummary:
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {path}")

    raw = path.read_bytes()
    return import_bytes(db, path.name, raw, overwrite_sent=overwrite_sent)


def import_bytes(
    db: Database,
    filename: str,
    raw: bytes,
    overwrite_sent: bool = False,
) -> ImportSummary:
    suffix = Path(filename).suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        headers, rows = parse_xlsx_bytes(raw)
    else:
        headers, rows = parse_csv_text(_decode_bytes(raw))
    return import_rows(db, headers, rows, overwrite_sent=overwrite_sent)

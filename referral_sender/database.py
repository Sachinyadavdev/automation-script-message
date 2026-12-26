"""SQLite persistence layer for contacts, templates, and send audit logs."""

from __future__ import annotations

import csv
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VALID_STATUSES = ("pending", "drafted", "sent", "skipped", "failed")
VALID_CONNECTION_STATUSES = ("pending", "sent", "accepted", "already_connected", "already_pending", "skipped", "failed")
DEFAULT_FLAGS = ("Priority", "Recruiter", "Hiring Manager", "Follow Up", "Do Not Contact")
VALID_TEMPLATE_CATEGORIES = ("referral", "recruiter", "follow_up", "cold_email", "other")
VALID_RECRUITER_STATUSES = ("new", "contacted", "replied", "interviewing", "follow_up", "offer", "closed")


def _with_success_rate(row_dict: dict[str, Any]) -> dict[str, Any]:
    sent = max(0, int(row_dict.get("sent_count") or 0))
    succ = max(0, int(row_dict.get("success_count") or 0))
    row_dict["sent_count"] = sent
    row_dict["success_count"] = succ
    row_dict["success_rate"] = round((succ / sent) * 100, 1) if sent > 0 else 0.0
    return row_dict


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    """Thread-safe SQLite store for referral outreach tracking."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self.init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS contacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_url TEXT NOT NULL UNIQUE,
                    first_name TEXT NOT NULL DEFAULT '',
                    last_name TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    company TEXT NOT NULL DEFAULT '',
                    position TEXT NOT NULL DEFAULT '',
                    target_role TEXT NOT NULL DEFAULT '',
                    job_link TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    connected_on TEXT NOT NULL DEFAULT '',
                    custom_note TEXT NOT NULL DEFAULT '',
                    custom_message TEXT NOT NULL DEFAULT '',
                    extra_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending',
                    rendered_message TEXT NOT NULL DEFAULT '',
                    message_source TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    sent_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_contacts_status ON contacts(status);
                CREATE INDEX IF NOT EXISTS idx_contacts_company ON contacts(company);

                CREATE TABLE IF NOT EXISTS templates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    body TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS send_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    contact_id INTEGER,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    message_preview TEXT NOT NULL DEFAULT '',
                    details TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (contact_id) REFERENCES contacts(id) ON DELETE SET NULL
                );

                CREATE INDEX IF NOT EXISTS idx_send_logs_created ON send_logs(created_at);

                CREATE TABLE IF NOT EXISTS connection_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_url TEXT NOT NULL UNIQUE,
                    first_name TEXT NOT NULL DEFAULT '',
                    last_name TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    company TEXT NOT NULL DEFAULT '',
                    position TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    last_error TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    sent_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_conn_req_status ON connection_requests(status);

                CREATE TABLE IF NOT EXISTS custom_flags (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS resumes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    role_type TEXT NOT NULL DEFAULT 'General',
                    version TEXT NOT NULL DEFAULT '',
                    file_path TEXT NOT NULL DEFAULT '',
                    file_name TEXT NOT NULL DEFAULT '',
                    external_url TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    sent_count INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    is_default INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS recruiters (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    full_name TEXT NOT NULL,
                    role_title TEXT NOT NULL DEFAULT '',
                    company TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL DEFAULT '',
                    linkedin_url TEXT NOT NULL DEFAULT '',
                    location TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'new',
                    template_id INTEGER,
                    resume_id INTEGER,
                    success_counted INTEGER NOT NULL DEFAULT 0,
                    last_contacted_at TEXT,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (template_id) REFERENCES templates(id) ON DELETE SET NULL,
                    FOREIGN KEY (resume_id) REFERENCES resumes(id) ON DELETE SET NULL
                );

                CREATE INDEX IF NOT EXISTS idx_recruiters_status ON recruiters(status);
                CREATE INDEX IF NOT EXISTS idx_recruiters_company ON recruiters(company);
                """
            )
            # Safe forward migration for existing databases
            existing_contact_cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(contacts)").fetchall()
            }
            for col_name, alter_sql in [
                ("is_flagged", "ALTER TABLE contacts ADD COLUMN is_flagged INTEGER NOT NULL DEFAULT 0"),
                ("flag_reason", "ALTER TABLE contacts ADD COLUMN flag_reason TEXT NOT NULL DEFAULT ''"),
                ("follow_status", "ALTER TABLE contacts ADD COLUMN follow_status TEXT NOT NULL DEFAULT 'none'"),
                ("followed_at", "ALTER TABLE contacts ADD COLUMN followed_at TEXT"),
            ]:
                if col_name not in existing_contact_cols:
                    self._conn.execute(alter_sql)

            existing_cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(connection_requests)").fetchall()
            }
            migrations = [
                ("accepted_at", "ALTER TABLE connection_requests ADD COLUMN accepted_at TEXT"),
                ("referral_status", "ALTER TABLE connection_requests ADD COLUMN referral_status TEXT NOT NULL DEFAULT 'none'"),
                ("referral_contact_id", "ALTER TABLE connection_requests ADD COLUMN referral_contact_id INTEGER"),
                ("referral_sent_at", "ALTER TABLE connection_requests ADD COLUMN referral_sent_at TEXT"),
                ("is_flagged", "ALTER TABLE connection_requests ADD COLUMN is_flagged INTEGER NOT NULL DEFAULT 0"),
                ("flag_reason", "ALTER TABLE connection_requests ADD COLUMN flag_reason TEXT NOT NULL DEFAULT ''"),
                ("follow_status", "ALTER TABLE connection_requests ADD COLUMN follow_status TEXT NOT NULL DEFAULT 'none'"),
                ("followed_at", "ALTER TABLE connection_requests ADD COLUMN followed_at TEXT"),
            ]
            for col_name, alter_sql in migrations:
                if col_name not in existing_cols:
                    self._conn.execute(alter_sql)

            existing_tpl_cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(templates)").fetchall()
            }
            for col_name, alter_sql in [
                ("category", "ALTER TABLE templates ADD COLUMN category TEXT NOT NULL DEFAULT 'referral'"),
                ("subject", "ALTER TABLE templates ADD COLUMN subject TEXT NOT NULL DEFAULT ''"),
                ("notes", "ALTER TABLE templates ADD COLUMN notes TEXT NOT NULL DEFAULT ''"),
                ("sent_count", "ALTER TABLE templates ADD COLUMN sent_count INTEGER NOT NULL DEFAULT 0"),
                ("success_count", "ALTER TABLE templates ADD COLUMN success_count INTEGER NOT NULL DEFAULT 0"),
            ]:
                if col_name not in existing_tpl_cols:
                    self._conn.execute(alter_sql)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return dict(row)

    # ------------------------------------------------------------------
    # Contacts
    # ------------------------------------------------------------------

    def upsert_contact(self, data: dict[str, Any], overwrite_sent: bool = False) -> tuple[str, int]:
        """Insert or update a contact keyed by normalized profile_url.

        Returns ("inserted" | "updated" | "skipped_sent", contact_id).
        """
        now = utc_now_iso()
        profile_url = data["profile_url"]
        first_name = str(data.get("first_name") or "").strip()
        last_name = str(data.get("last_name") or "").strip()
        full_name = str(data.get("full_name") or f"{first_name} {last_name}".strip()).strip()
        if not first_name and full_name:
            first_name = full_name.split()[0]

        extra_json = data.get("extra_json", "{}")
        if not isinstance(extra_json, str):
            extra_json = json.dumps(extra_json, ensure_ascii=False)

        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT id, status FROM contacts WHERE profile_url = ?",
                (profile_url,),
            ).fetchone()

            if existing is None:
                cur = self._conn.execute(
                    """
                    INSERT INTO contacts (
                        profile_url, first_name, last_name, full_name,
                        company, position, target_role, job_link,
                        email, connected_on, custom_note, custom_message,
                        extra_json, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        profile_url,
                        first_name,
                        last_name,
                        full_name,
                        str(data.get("company") or "").strip(),
                        str(data.get("position") or "").strip(),
                        str(data.get("target_role") or "").strip(),
                        str(data.get("job_link") or "").strip(),
                        str(data.get("email") or "").strip(),
                        str(data.get("connected_on") or "").strip(),
                        str(data.get("custom_note") or "").strip(),
                        str(data.get("custom_message") or "").strip(),
                        extra_json,
                        now,
                        now,
                    ),
                )
                return "inserted", int(cur.lastrowid)

            if existing["status"] == "sent" and not overwrite_sent:
                return "skipped_sent", int(existing["id"])

            self._conn.execute(
                """
                UPDATE contacts SET
                    first_name = ?,
                    last_name = ?,
                    full_name = ?,
                    company = ?,
                    position = ?,
                    target_role = ?,
                    job_link = ?,
                    email = ?,
                    connected_on = ?,
                    custom_note = ?,
                    custom_message = ?,
                    extra_json = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    first_name,
                    last_name,
                    full_name,
                    str(data.get("company") or "").strip(),
                    str(data.get("position") or "").strip(),
                    str(data.get("target_role") or "").strip(),
                    str(data.get("job_link") or "").strip(),
                    str(data.get("email") or "").strip(),
                    str(data.get("connected_on") or "").strip(),
                    str(data.get("custom_note") or "").strip(),
                    str(data.get("custom_message") or "").strip(),
                    extra_json,
                    now,
                    existing["id"],
                ),
            )
            return "updated", int(existing["id"])

    def list_contacts(
        self,
        status: str | None = None,
        search: str | None = None,
        limit: int = 500,
        offset: int = 0,
        flagged_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if flagged_only or status == "flagged":
            clauses.append("is_flagged = 1")
        elif status and status != "all":
            clauses.append("status = ?")
            params.append(status)

        if search and search.strip():
            pattern = f"%{search.strip()}%"
            clauses.append(
                "(full_name LIKE ? OR company LIKE ? OR position LIKE ? OR target_role LIKE ? OR profile_url LIKE ? OR flag_reason LIKE ?)"
            )
            params.extend([pattern, pattern, pattern, pattern, pattern, pattern])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM contacts
            {where_sql}
            ORDER BY
                is_flagged DESC,
                CASE status
                    WHEN 'pending' THEN 0
                    WHEN 'failed' THEN 1
                    WHEN 'drafted' THEN 2
                    WHEN 'skipped' THEN 3
                    WHEN 'sent' THEN 4
                    ELSE 5
                END,
                id ASC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def count_contacts(
        self,
        status: str | None = None,
        search: str | None = None,
        flagged_only: bool = False,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []

        if flagged_only or status == "flagged":
            clauses.append("is_flagged = 1")
        elif status and status != "all":
            clauses.append("status = ?")
            params.append(status)

        if search and search.strip():
            pattern = f"%{search.strip()}%"
            clauses.append(
                "(full_name LIKE ? OR company LIKE ? OR position LIKE ? OR target_role LIKE ? OR profile_url LIKE ? OR flag_reason LIKE ?)"
            )
            params.extend([pattern, pattern, pattern, pattern, pattern, pattern])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM contacts {where_sql}", params).fetchone()
        return int(row["cnt"]) if row else 0

    def get_contact(self, contact_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
        return self._row_to_dict(row)

    def has_contact_url(self, profile_url: str) -> bool:
        row = self._conn.execute("SELECT 1 FROM contacts WHERE profile_url = ? LIMIT 1", (profile_url,)).fetchone()
        return row is not None

    def update_contact(self, contact_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "first_name",
            "last_name",
            "full_name",
            "company",
            "position",
            "target_role",
            "job_link",
            "email",
            "connected_on",
            "custom_note",
            "custom_message",
            "status",
            "rendered_message",
            "message_source",
            "last_error",
            "sent_at",
            "profile_url",
            "is_flagged",
            "flag_reason",
            "follow_status",
            "followed_at",
            "extra_json",
        }
        filtered = {k: v for k, v in updates.items() if k in allowed}
        if not filtered:
            return self.get_contact(contact_id)

        if "status" in filtered and filtered["status"] not in VALID_STATUSES:
            raise ValueError(f"Invalid status '{filtered['status']}'.")

        if "first_name" in filtered or "last_name" in filtered:
            current = self.get_contact(contact_id)
            if current and "full_name" not in filtered:
                fn = str(filtered.get("first_name", current["first_name"])).strip()
                ln = str(filtered.get("last_name", current["last_name"])).strip()
                filtered["full_name"] = f"{fn} {ln}".strip()

        filtered["updated_at"] = utc_now_iso()
        set_clause = ", ".join(f"{k} = ?" for k in filtered)
        values = list(filtered.values()) + [contact_id]

        with self._lock, self._conn:
            self._conn.execute(f"UPDATE contacts SET {set_clause} WHERE id = ?", values)
        return self.get_contact(contact_id)

    def record_send_outcome(
        self,
        contact_id: int,
        status: str,
        mode: str,
        rendered_message: str = "",
        message_source: str = "",
        details: str = "",
    ) -> dict[str, Any] | None:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status '{status}'.")
        now = utc_now_iso()
        sent_at = now if status == "sent" else None
        last_error = details if status == "failed" else ""

        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE contacts SET
                    status = ?,
                    rendered_message = ?,
                    message_source = ?,
                    last_error = ?,
                    attempts = attempts + 1,
                    sent_at = COALESCE(?, sent_at),
                    updated_at = ?
                WHERE id = ?
                """,
                (status, rendered_message, message_source, last_error, sent_at, now, contact_id),
            )
            self._conn.execute(
                """
                INSERT INTO send_logs (contact_id, mode, status, message_preview, details, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (contact_id, mode, status, rendered_message[:280], details, now),
            )
        return self.get_contact(contact_id)

    def delete_contact(self, contact_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM contacts WHERE id = ?", (contact_id,))
            return cur.rowcount > 0

    def reset_statuses(self, from_status: str = "failed") -> int:
        now = utc_now_iso()
        with self._lock, self._conn:
            if from_status == "all_non_sent":
                cur = self._conn.execute(
                    "UPDATE contacts SET status = 'pending', last_error = '', updated_at = ? WHERE status != 'sent'",
                    (now,),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE contacts SET status = 'pending', last_error = '', updated_at = ? WHERE status = ?",
                    (now, from_status),
                )
            return cur.rowcount

    # ------------------------------------------------------------------
    # Templates
    # ------------------------------------------------------------------

    def save_template(
        self,
        name: str,
        body: str,
        make_active: bool = True,
        category: str = "referral",
        subject: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        clean_name = (name or "Default Referral Template").strip()
        clean_cat = (category or "referral").strip().lower()
        if clean_cat not in VALID_TEMPLATE_CATEGORIES:
            clean_cat = "other"
        now = utc_now_iso()
        with self._lock, self._conn:
            if make_active:
                self._conn.execute("UPDATE templates SET is_active = 0")

            existing = self._conn.execute(
                "SELECT id, is_active FROM templates WHERE name = ?",
                (clean_name,),
            ).fetchone()
            if existing:
                active_val = 1 if make_active else int(existing["is_active"])
                self._conn.execute(
                    """
                    UPDATE templates
                    SET body = ?, category = ?, subject = ?, notes = ?, is_active = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (body, clean_cat, str(subject or "").strip(), str(notes or "").strip(), active_val, now, existing["id"]),
                )
                tpl_id = existing["id"]
            else:
                cur = self._conn.execute(
                    """
                    INSERT INTO templates (
                        name, body, category, subject, notes, is_active, sent_count, success_count, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                    """,
                    (clean_name, body, clean_cat, str(subject or "").strip(), str(notes or "").strip(), 1 if make_active else 0, now, now),
                )
                tpl_id = cur.lastrowid

            row = self._conn.execute("SELECT * FROM templates WHERE id = ?", (tpl_id,)).fetchone()
            return _with_success_rate(dict(row))

    def get_template(self, tpl_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM templates WHERE id = ?", (tpl_id,)).fetchone()
        return _with_success_rate(dict(row)) if row else None

    def update_template(self, tpl_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.get_template(tpl_id)
        if existing is None:
            return None
        allowed = {"name", "body", "category", "subject", "notes", "sent_count", "success_count", "is_active"}
        filtered = {k: v for k, v in updates.items() if k in allowed}
        if "name" in filtered:
            cleaned = str(filtered["name"] or "").strip()
            if not cleaned:
                raise ValueError("Template name cannot be empty.")
            filtered["name"] = cleaned
        if "category" in filtered:
            cat = str(filtered["category"] or "referral").strip().lower()
            filtered["category"] = cat if cat in VALID_TEMPLATE_CATEGORIES else "other"
        if "sent_count" in filtered:
            filtered["sent_count"] = max(0, int(filtered["sent_count"] or 0))
        if "success_count" in filtered:
            filtered["success_count"] = max(0, int(filtered["success_count"] or 0))
        if not filtered:
            return existing

        filtered["updated_at"] = utc_now_iso()
        with self._lock, self._conn:
            if filtered.get("is_active"):
                self._conn.execute("UPDATE templates SET is_active = 0")
                filtered["is_active"] = 1
            elif "is_active" in filtered:
                filtered["is_active"] = 0
            set_clause = ", ".join(f"{k} = ?" for k in filtered)
            values = list(filtered.values()) + [tpl_id]
            try:
                self._conn.execute(f"UPDATE templates SET {set_clause} WHERE id = ?", values)
            except sqlite3.IntegrityError as exc:
                raise ValueError("Another template with that name already exists.") from exc
        return self.get_template(tpl_id)

    def mark_template_outcome(self, tpl_id: int, outcome: str) -> dict[str, Any] | None:
        existing = self.get_template(tpl_id)
        if existing is None:
            return None
        now = utc_now_iso()
        with self._lock, self._conn:
            if outcome == "sent":
                self._conn.execute(
                    "UPDATE templates SET sent_count = sent_count + 1, updated_at = ? WHERE id = ?",
                    (now, tpl_id),
                )
            elif outcome == "success":
                # If user marks a success when sent_count <= success_count, bump sent_count too so rate stays <= 100%
                self._conn.execute(
                    """
                    UPDATE templates SET
                        success_count = success_count + 1,
                        sent_count = CASE WHEN sent_count < success_count + 1 THEN success_count + 1 ELSE sent_count END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, tpl_id),
                )
            elif outcome == "activate":
                self._conn.execute("UPDATE templates SET is_active = 0")
                self._conn.execute(
                    "UPDATE templates SET is_active = 1, updated_at = ? WHERE id = ?",
                    (now, tpl_id),
                )
            elif outcome == "reset_stats":
                self._conn.execute(
                    "UPDATE templates SET sent_count = 0, success_count = 0, updated_at = ? WHERE id = ?",
                    (now, tpl_id),
                )
            else:
                raise ValueError(f"Unknown template outcome '{outcome}'.")
        return self.get_template(tpl_id)

    def delete_template(self, tpl_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM templates WHERE id = ?", (tpl_id,))
            return cur.rowcount > 0

    def get_active_template(self) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM templates WHERE is_active = 1 ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
        if row is None:
            row = self._conn.execute(
                "SELECT * FROM templates ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        return _with_success_rate(dict(row)) if row else None

    def list_templates(self, category: str | None = None) -> list[dict[str, Any]]:
        if category and category != "all":
            rows = self._conn.execute(
                "SELECT * FROM templates WHERE category = ? ORDER BY is_active DESC, updated_at DESC",
                (category,),
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM templates ORDER BY is_active DESC, updated_at DESC").fetchall()
        return [_with_success_rate(dict(r)) for r in rows]

    # ------------------------------------------------------------------
    # Resume Variants & Success Rate
    # ------------------------------------------------------------------

    def create_resume(self, data: dict[str, Any]) -> dict[str, Any]:
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("Resume name is required.")
        is_default = 1 if data.get("is_default") else 0
        now = utc_now_iso()
        with self._lock, self._conn:
            if is_default:
                self._conn.execute("UPDATE resumes SET is_default = 0")
            cur = self._conn.execute(
                """
                INSERT INTO resumes (
                    name, role_type, version, file_path, file_name, external_url,
                    notes, sent_count, success_count, is_default, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    str(data.get("role_type") or "General").strip() or "General",
                    str(data.get("version") or "").strip(),
                    str(data.get("file_path") or "").strip(),
                    str(data.get("file_name") or "").strip(),
                    str(data.get("external_url") or "").strip(),
                    str(data.get("notes") or "").strip(),
                    max(0, int(data.get("sent_count") or 0)),
                    max(0, int(data.get("success_count") or 0)),
                    is_default,
                    now,
                    now,
                ),
            )
            rid = int(cur.lastrowid)
        return self.get_resume(rid)  # type: ignore[return-value]

    def get_resume(self, resume_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM resumes WHERE id = ?", (resume_id,)).fetchone()
        return _with_success_rate(dict(row)) if row else None

    def list_resumes(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM resumes ORDER BY is_default DESC, updated_at DESC, id DESC"
        ).fetchall()
        return [_with_success_rate(dict(r)) for r in rows]

    def update_resume(self, resume_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.get_resume(resume_id)
        if existing is None:
            return None
        allowed = {
            "name",
            "role_type",
            "version",
            "file_path",
            "file_name",
            "external_url",
            "notes",
            "sent_count",
            "success_count",
            "is_default",
        }
        filtered = {k: v for k, v in updates.items() if k in allowed}
        if "name" in filtered:
            cleaned = str(filtered["name"] or "").strip()
            if not cleaned:
                raise ValueError("Resume name is required.")
            filtered["name"] = cleaned
        if "sent_count" in filtered:
            filtered["sent_count"] = max(0, int(filtered["sent_count"] or 0))
        if "success_count" in filtered:
            filtered["success_count"] = max(0, int(filtered["success_count"] or 0))
        if not filtered:
            return existing
        filtered["updated_at"] = utc_now_iso()
        with self._lock, self._conn:
            if filtered.get("is_default"):
                self._conn.execute("UPDATE resumes SET is_default = 0")
                filtered["is_default"] = 1
            elif "is_default" in filtered:
                filtered["is_default"] = 0
            set_clause = ", ".join(f"{k} = ?" for k in filtered)
            values = list(filtered.values()) + [resume_id]
            self._conn.execute(f"UPDATE resumes SET {set_clause} WHERE id = ?", values)
        return self.get_resume(resume_id)

    def mark_resume_outcome(self, resume_id: int, outcome: str) -> dict[str, Any] | None:
        existing = self.get_resume(resume_id)
        if existing is None:
            return None
        now = utc_now_iso()
        with self._lock, self._conn:
            if outcome == "sent":
                self._conn.execute(
                    "UPDATE resumes SET sent_count = sent_count + 1, updated_at = ? WHERE id = ?",
                    (now, resume_id),
                )
            elif outcome == "success":
                self._conn.execute(
                    """
                    UPDATE resumes SET
                        success_count = success_count + 1,
                        sent_count = CASE WHEN sent_count < success_count + 1 THEN success_count + 1 ELSE sent_count END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, resume_id),
                )
            elif outcome == "set_default":
                self._conn.execute("UPDATE resumes SET is_default = 0")
                self._conn.execute(
                    "UPDATE resumes SET is_default = 1, updated_at = ? WHERE id = ?",
                    (now, resume_id),
                )
            elif outcome == "reset_stats":
                self._conn.execute(
                    "UPDATE resumes SET sent_count = 0, success_count = 0, updated_at = ? WHERE id = ?",
                    (now, resume_id),
                )
            else:
                raise ValueError(f"Unknown resume outcome '{outcome}'.")
        return self.get_resume(resume_id)

    def delete_resume(self, resume_id: int) -> dict[str, Any] | None:
        existing = self.get_resume(resume_id)
        if existing is None:
            return None
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM resumes WHERE id = ?", (resume_id,))
        return existing

    def resolve_default_resume(self, default_resume_id: int | None = None) -> dict[str, Any] | None:
        """Return the configured default resume, falling back to the one marked is_default=1."""
        if default_resume_id:
            found = self.get_resume(int(default_resume_id))
            if found is not None:
                return found
        for r in self.list_resumes():
            if r.get("is_default"):
                return r
        return None

    def resolve_resume_file_path(self, resume: dict[str, Any] | None) -> Path | None:
        """Return the validated local disk Path for an uploaded resume file, if present."""
        if not resume or not resume.get("file_path"):
            return None
        resumes_dir = (self.db_path.parent / "resumes").resolve()
        candidate = (resumes_dir / Path(str(resume["file_path"])).name).resolve()
        if not str(candidate).startswith(str(resumes_dir)):
            return None
        return candidate if candidate.is_file() else None

    # ------------------------------------------------------------------
    # HR & Recruiters Directory
    # ------------------------------------------------------------------

    def create_recruiter(self, data: dict[str, Any]) -> dict[str, Any]:
        full_name = str(data.get("full_name") or "").strip()
        if not full_name:
            raise ValueError("Recruiter / HR name is required.")
        status = str(data.get("status") or "new").strip().lower()
        if status not in VALID_RECRUITER_STATUSES:
            status = "new"
        now = utc_now_iso()
        tpl_id = int(data["template_id"]) if data.get("template_id") not in (None, "", 0, "0") else None
        res_id = int(data["resume_id"]) if data.get("resume_id") not in (None, "", 0, "0") else None
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO recruiters (
                    full_name, role_title, company, email, phone, linkedin_url, location,
                    status, template_id, resume_id, success_counted, last_contacted_at, notes,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    full_name,
                    str(data.get("role_title") or "").strip(),
                    str(data.get("company") or "").strip(),
                    str(data.get("email") or "").strip(),
                    str(data.get("phone") or "").strip(),
                    str(data.get("linkedin_url") or "").strip(),
                    str(data.get("location") or "").strip(),
                    status,
                    tpl_id,
                    res_id,
                    data.get("last_contacted_at") or None,
                    str(data.get("notes") or "").strip(),
                    now,
                    now,
                ),
            )
            rid = int(cur.lastrowid)
        return self.get_recruiter(rid)  # type: ignore[return-value]

    def get_recruiter(self, recruiter_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT r.*, t.name AS template_name, rs.name AS resume_name
            FROM recruiters r
            LEFT JOIN templates t ON t.id = r.template_id
            LEFT JOIN resumes rs ON rs.id = r.resume_id
            WHERE r.id = ?
            """,
            (recruiter_id,),
        ).fetchone()
        return self._row_to_dict(row)

    def list_recruiters(self, status: str | None = None, search: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("r.status = ?")
            params.append(status)
        if search and search.strip():
            pattern = f"%{search.strip()}%"
            clauses.append(
                "(r.full_name LIKE ? OR r.company LIKE ? OR r.role_title LIKE ? OR r.email LIKE ? OR r.phone LIKE ? OR r.location LIKE ? OR r.notes LIKE ?)"
            )
            params.extend([pattern] * 7)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"""
            SELECT r.*, t.name AS template_name, rs.name AS resume_name
            FROM recruiters r
            LEFT JOIN templates t ON t.id = r.template_id
            LEFT JOIN resumes rs ON rs.id = r.resume_id
            {where_sql}
            ORDER BY r.updated_at DESC, r.id DESC
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def get_recruiter_stats(self) -> dict[str, int]:
        counts = {s: 0 for s in VALID_RECRUITER_STATUSES}
        for r in self._conn.execute("SELECT status, COUNT(*) AS cnt FROM recruiters GROUP BY status").fetchall():
            counts[r["status"]] = int(r["cnt"])
        return {"total": sum(counts.values()), **counts}

    def update_recruiter(self, recruiter_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.get_recruiter(recruiter_id)
        if existing is None:
            return None
        allowed = {
            "full_name",
            "role_title",
            "company",
            "email",
            "phone",
            "linkedin_url",
            "location",
            "status",
            "template_id",
            "resume_id",
            "last_contacted_at",
            "notes",
        }
        filtered = {k: v for k, v in updates.items() if k in allowed}
        if "full_name" in filtered:
            cleaned = str(filtered["full_name"] or "").strip()
            if not cleaned:
                raise ValueError("Recruiter / HR name is required.")
            filtered["full_name"] = cleaned
        if "status" in filtered:
            st = str(filtered["status"] or "new").strip().lower()
            if st not in VALID_RECRUITER_STATUSES:
                raise ValueError(f"Invalid recruiter status '{st}'.")
            filtered["status"] = st
        for fk in ("template_id", "resume_id"):
            if fk in filtered:
                val = filtered[fk]
                filtered[fk] = int(val) if val not in (None, "", 0, "0") else None
        if not filtered:
            return existing
        filtered["updated_at"] = utc_now_iso()
        set_clause = ", ".join(f"{k} = ?" for k in filtered)
        values = list(filtered.values()) + [recruiter_id]
        with self._lock, self._conn:
            self._conn.execute(f"UPDATE recruiters SET {set_clause} WHERE id = ?", values)
        return self.get_recruiter(recruiter_id)

    def record_recruiter_send(
        self,
        recruiter_id: int,
        template_id: int | None = None,
        resume_id: int | None = None,
        rendered_message: str = "",
        channel: str = "clipboard",
    ) -> dict[str, Any] | None:
        rec = self.get_recruiter(recruiter_id)
        if rec is None:
            return None
        now = utc_now_iso()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE recruiters SET
                    status = CASE WHEN status = 'new' THEN 'contacted' ELSE status END,
                    template_id = COALESCE(?, template_id),
                    resume_id = COALESCE(?, resume_id),
                    last_contacted_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (template_id, resume_id, now, now, recruiter_id),
            )
            if template_id is not None:
                self._conn.execute(
                    "UPDATE templates SET sent_count = sent_count + 1, updated_at = ? WHERE id = ?",
                    (now, template_id),
                )
            if resume_id is not None:
                self._conn.execute(
                    "UPDATE resumes SET sent_count = sent_count + 1, updated_at = ? WHERE id = ?",
                    (now, resume_id),
                )
            self._conn.execute(
                """
                INSERT INTO send_logs (contact_id, mode, status, message_preview, details, created_at)
                VALUES (NULL, 'recruiter', 'sent', ?, ?, ?)
                """,
                (
                    rendered_message[:280],
                    f"Sent to {rec['full_name']} ({rec.get('company') or 'no company'}) via {channel}.",
                    now,
                ),
            )
        return self.get_recruiter(recruiter_id)

    def record_recruiter_success(self, recruiter_id: int, new_status: str = "replied") -> dict[str, Any] | None:
        rec = self.get_recruiter(recruiter_id)
        if rec is None:
            return None
        st = new_status if new_status in VALID_RECRUITER_STATUSES else "replied"
        now = utc_now_iso()
        already_counted = bool(rec.get("success_counted"))
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE recruiters SET status = ?, success_counted = 1, updated_at = ? WHERE id = ?",
                (st, now, recruiter_id),
            )
            if not already_counted:
                if rec.get("template_id"):
                    self._conn.execute(
                        """
                        UPDATE templates SET
                            success_count = success_count + 1,
                            sent_count = CASE WHEN sent_count < success_count + 1 THEN success_count + 1 ELSE sent_count END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, rec["template_id"]),
                    )
                if rec.get("resume_id"):
                    self._conn.execute(
                        """
                        UPDATE resumes SET
                            success_count = success_count + 1,
                            sent_count = CASE WHEN sent_count < success_count + 1 THEN success_count + 1 ELSE sent_count END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, rec["resume_id"]),
                    )
            self._conn.execute(
                """
                INSERT INTO send_logs (contact_id, mode, status, message_preview, details, created_at)
                VALUES (NULL, 'recruiter', ?, ?, ?, ?)
                """,
                (
                    "accepted",
                    rec["full_name"][:280],
                    f"Marked {rec['full_name']} as {st}" + (" (success rate updated)." if not already_counted else " (already counted)."),
                    now,
                ),
            )
        return self.get_recruiter(recruiter_id)

    def delete_recruiter(self, recruiter_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM recruiters WHERE id = ?", (recruiter_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Logs & Stats
    # ------------------------------------------------------------------

    def log_event(
        self,
        mode: str,
        status: str,
        details: str = "",
        contact_id: int | None = None,
        message_preview: str = "",
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO send_logs (contact_id, mode, status, message_preview, details, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (contact_id, mode, status, message_preview[:280], details, utc_now_iso()),
            )

    def list_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT l.*, c.full_name, c.company, c.profile_url
            FROM send_logs l
            LEFT JOIN contacts c ON c.id = l.contact_id
            ORDER BY l.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_sent_today(self) -> int:
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM contacts WHERE status = 'sent' AND sent_at LIKE ?",
            (f"{today_prefix}%",),
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_stats(self) -> dict[str, Any]:
        counts = {s: 0 for s in VALID_STATUSES}
        rows = self._conn.execute("SELECT status, COUNT(*) AS cnt FROM contacts GROUP BY status").fetchall()
        total = 0
        for r in rows:
            counts[r["status"]] = int(r["cnt"])
            total += int(r["cnt"])
        flagged = self._conn.execute("SELECT COUNT(*) AS c FROM contacts WHERE is_flagged = 1").fetchone()["c"]
        followed = self._conn.execute(
            "SELECT COUNT(*) AS c FROM contacts WHERE follow_status IN ('followed', 'already_following')"
        ).fetchone()["c"]
        return {
            "total": total,
            **counts,
            "flagged": int(flagged),
            "followed": int(followed),
            "sent_today": self.count_sent_today(),
        }

    def set_flag_by_url(self, profile_url: str, is_flagged: bool, flag_reason: str = "") -> int:
        now = utc_now_iso()
        flag_val = 1 if is_flagged else 0
        reason = str(flag_reason or "").strip() if is_flagged else ""
        with self._lock, self._conn:
            c1 = self._conn.execute(
                "UPDATE contacts SET is_flagged = ?, flag_reason = ?, updated_at = ? WHERE profile_url = ?",
                (flag_val, reason, now, profile_url),
            )
            c2 = self._conn.execute(
                "UPDATE connection_requests SET is_flagged = ?, flag_reason = ?, updated_at = ? WHERE profile_url = ?",
                (flag_val, reason, now, profile_url),
            )
        return c1.rowcount + c2.rowcount

    def list_custom_flags(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT id, name, created_at FROM custom_flags ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

    def add_custom_flag(self, name: str) -> tuple[str, dict[str, Any]]:
        cleaned = " ".join(str(name or "").split()).strip()
        if not cleaned:
            raise ValueError("Flag name cannot be empty.")
        if len(cleaned) > 60:
            raise ValueError("Custom flag name must be 60 characters or fewer.")

        for default_name in DEFAULT_FLAGS:
            if default_name.lower() == cleaned.lower():
                return "exists", {"id": None, "name": default_name, "is_default": True}

        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT id, name, created_at FROM custom_flags WHERE name = ? COLLATE NOCASE",
                (cleaned,),
            ).fetchone()
            if existing is not None:
                return "exists", dict(existing)

            now = utc_now_iso()
            cur = self._conn.execute(
                "INSERT INTO custom_flags (name, created_at) VALUES (?, ?)",
                (cleaned, now),
            )
            return "created", {"id": int(cur.lastrowid), "name": cleaned, "created_at": now}

    def delete_custom_flag(self, flag_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM custom_flags WHERE id = ?", (flag_id,))
            return cur.rowcount > 0

    def set_follow_by_url(self, profile_url: str, follow_status: str, followed_at: str | None = None) -> int:
        now = utc_now_iso()
        ts = followed_at if followed_at is not None else (now if follow_status in ("followed", "already_following") else None)
        with self._lock, self._conn:
            c1 = self._conn.execute(
                "UPDATE contacts SET follow_status = ?, followed_at = COALESCE(?, followed_at), updated_at = ? WHERE profile_url = ?",
                (follow_status, ts, now, profile_url),
            )
            c2 = self._conn.execute(
                "UPDATE connection_requests SET follow_status = ?, followed_at = COALESCE(?, followed_at), updated_at = ? WHERE profile_url = ?",
                (follow_status, ts, now, profile_url),
            )
        return c1.rowcount + c2.rowcount

    def export_contacts_csv(self, output_path: Path | str) -> Path:
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = self.list_contacts(limit=100000)
        columns = [
            "id",
            "full_name",
            "first_name",
            "last_name",
            "company",
            "position",
            "target_role",
            "job_link",
            "profile_url",
            "email",
            "status",
            "is_flagged",
            "flag_reason",
            "follow_status",
            "message_source",
            "attempts",
            "sent_at",
            "last_error",
            "rendered_message",
        ]
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        return path

    # ------------------------------------------------------------------
    # Connection Requests
    # ------------------------------------------------------------------

    def upsert_connection_request(self, data: dict[str, Any], overwrite_sent: bool = False) -> tuple[str, int]:
        """Insert or update a target LinkedIn connection request keyed by profile_url."""
        now = utc_now_iso()
        profile_url = data["profile_url"]
        first_name = str(data.get("first_name") or "").strip()
        last_name = str(data.get("last_name") or "").strip()
        full_name = str(data.get("full_name") or f"{first_name} {last_name}".strip()).strip()
        if not first_name and full_name:
            first_name = full_name.split()[0]

        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT id, status FROM connection_requests WHERE profile_url = ?",
                (profile_url,),
            ).fetchone()

            if existing is None:
                cur = self._conn.execute(
                    """
                    INSERT INTO connection_requests (
                        profile_url, first_name, last_name, full_name,
                        company, position, note, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        profile_url,
                        first_name,
                        last_name,
                        full_name,
                        str(data.get("company") or "").strip(),
                        str(data.get("position") or "").strip(),
                        str(data.get("note") or data.get("custom_note") or "").strip(),
                        now,
                        now,
                    ),
                )
                return "inserted", int(cur.lastrowid)

            if existing["status"] in ("sent", "already_connected", "already_pending") and not overwrite_sent:
                return "skipped_sent", int(existing["id"])

            self._conn.execute(
                """
                UPDATE connection_requests SET
                    first_name = COALESCE(NULLIF(?, ''), first_name),
                    last_name = COALESCE(NULLIF(?, ''), last_name),
                    full_name = COALESCE(NULLIF(?, ''), full_name),
                    company = COALESCE(NULLIF(?, ''), company),
                    position = COALESCE(NULLIF(?, ''), position),
                    note = COALESCE(NULLIF(?, ''), note),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    first_name,
                    last_name,
                    full_name,
                    str(data.get("company") or "").strip(),
                    str(data.get("position") or "").strip(),
                    str(data.get("note") or data.get("custom_note") or "").strip(),
                    now,
                    existing["id"],
                ),
            )
            return "updated", int(existing["id"])

    def list_connection_requests(
        self,
        status: str | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
        flagged_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if flagged_only:
            clauses.append("is_flagged = 1")

        if status and status != "all":
            if status == "flagged":
                clauses.append("is_flagged = 1")
            elif status == "followed":
                clauses.append("follow_status IN ('followed', 'already_following')")
            elif status == "referral_sent":
                clauses.append("referral_status = 'sent'")
            elif status == "referral_queued":
                clauses.append("referral_status = 'queued'")
            elif status == "ready_for_referral":
                clauses.append("status = 'accepted' AND referral_status = 'none'")
            elif status == "failed_or_skipped":
                clauses.append("status IN ('failed', 'skipped')")
            else:
                clauses.append("status = ?")
                params.append(status)

        if search and search.strip():
            pattern = f"%{search.strip()}%"
            clauses.append("(full_name LIKE ? OR company LIKE ? OR position LIKE ? OR profile_url LIKE ? OR flag_reason LIKE ?)")
            params.extend([pattern, pattern, pattern, pattern, pattern])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM connection_requests
            {where_sql}
            ORDER BY
                is_flagged DESC,
                CASE status
                    WHEN 'accepted' THEN 0
                    WHEN 'pending' THEN 1
                    WHEN 'failed' THEN 2
                    WHEN 'sent' THEN 3
                    WHEN 'already_pending' THEN 4
                    WHEN 'skipped' THEN 5
                    WHEN 'already_connected' THEN 6
                    ELSE 7
                END,
                id ASC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def count_connection_requests(
        self,
        status: str | None = None,
        search: str | None = None,
        flagged_only: bool = False,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []

        if flagged_only:
            clauses.append("is_flagged = 1")

        if status and status != "all":
            if status == "flagged":
                clauses.append("is_flagged = 1")
            elif status == "followed":
                clauses.append("follow_status IN ('followed', 'already_following')")
            elif status == "referral_sent":
                clauses.append("referral_status = 'sent'")
            elif status == "referral_queued":
                clauses.append("referral_status = 'queued'")
            elif status == "ready_for_referral":
                clauses.append("status = 'accepted' AND referral_status = 'none'")
            elif status == "failed_or_skipped":
                clauses.append("status IN ('failed', 'skipped')")
            else:
                clauses.append("status = ?")
                params.append(status)

        if search and search.strip():
            pattern = f"%{search.strip()}%"
            clauses.append("(full_name LIKE ? OR company LIKE ? OR position LIKE ? OR profile_url LIKE ? OR flag_reason LIKE ?)")
            params.extend([pattern, pattern, pattern, pattern, pattern])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM connection_requests {where_sql}", params).fetchone()
        return int(row["cnt"]) if row else 0

    def get_connection_request(self, req_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM connection_requests WHERE id = ?", (req_id,)).fetchone()
        return self._row_to_dict(row)

    def update_connection_request(self, req_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "first_name",
            "last_name",
            "full_name",
            "company",
            "position",
            "note",
            "status",
            "last_error",
            "sent_at",
            "accepted_at",
            "referral_status",
            "referral_contact_id",
            "referral_sent_at",
            "profile_url",
            "is_flagged",
            "flag_reason",
            "follow_status",
            "followed_at",
        }
        filtered = {k: v for k, v in updates.items() if k in allowed}
        if not filtered:
            return self.get_connection_request(req_id)

        if "status" in filtered and filtered["status"] not in VALID_CONNECTION_STATUSES:
            raise ValueError(f"Invalid connection request status '{filtered['status']}'.")

        now = utc_now_iso()
        if "status" in filtered and filtered["status"] == "sent" and "sent_at" not in filtered:
            filtered["sent_at"] = now
        if "status" in filtered and filtered["status"] == "accepted" and "accepted_at" not in filtered:
            filtered["accepted_at"] = now

        filtered["updated_at"] = now
        set_clause = ", ".join(f"{k} = ?" for k in filtered)
        values = list(filtered.values()) + [req_id]

        with self._lock, self._conn:
            self._conn.execute(f"UPDATE connection_requests SET {set_clause} WHERE id = ?", values)
        return self.get_connection_request(req_id)

    def record_connection_outcome(
        self,
        req_id: int,
        status: str,
        note: str = "",
        details: str = "",
        detected_name: str = "",
    ) -> dict[str, Any] | None:
        if status not in VALID_CONNECTION_STATUSES:
            raise ValueError(f"Invalid connection request status '{status}'.")
        now = utc_now_iso()
        sent_at = now if status == "sent" else None
        accepted_at = now if status == "accepted" else None
        last_error = details if status == "failed" else ""

        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT full_name, first_name, last_name FROM connection_requests WHERE id = ?",
                (req_id,),
            ).fetchone()
            if existing is None:
                return None

            full_name = existing["full_name"]
            first_name = existing["first_name"]
            last_name = existing["last_name"]
            if detected_name and not full_name:
                full_name = detected_name.strip()
                parts = full_name.split()
                first_name = parts[0] if parts else ""
                last_name = " ".join(parts[1:]) if len(parts) > 1 else ""

            self._conn.execute(
                """
                UPDATE connection_requests SET
                    full_name = ?,
                    first_name = ?,
                    last_name = ?,
                    status = ?,
                    note = COALESCE(NULLIF(?, ''), note),
                    last_error = ?,
                    attempts = attempts + 1,
                    sent_at = COALESCE(?, sent_at),
                    accepted_at = COALESCE(?, accepted_at),
                    updated_at = ?
                WHERE id = ?
                """,
                (full_name, first_name, last_name, status, note, last_error, sent_at, accepted_at, now, req_id),
            )
            self._conn.execute(
                """
                INSERT INTO send_logs (contact_id, mode, status, message_preview, details, created_at)
                VALUES (NULL, 'connect', ?, ?, ?, ?)
                """,
                (status, (f"{full_name}: {note}" if note else full_name)[:280], details, now),
            )
        return self.get_connection_request(req_id)

    def delete_connection_request(self, req_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM connection_requests WHERE id = ?", (req_id,))
            return cur.rowcount > 0

    def reset_connection_statuses(self, from_status: str = "failed") -> int:
        now = utc_now_iso()
        with self._lock, self._conn:
            if from_status == "all_non_sent":
                cur = self._conn.execute(
                    "UPDATE connection_requests SET status = 'pending', last_error = '', updated_at = ? "
                    "WHERE status NOT IN ('sent', 'accepted', 'already_connected', 'already_pending')",
                    (now,),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE connection_requests SET status = 'pending', last_error = '', updated_at = ? "
                    "WHERE status = ?",
                    (now, from_status),
                )
            return cur.rowcount

    def count_connections_sent_today(self) -> int:
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM connection_requests WHERE sent_at LIKE ?",
            (f"{today_prefix}%",),
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def sync_connection_analytics(self, detect_accepted_from_contacts: bool = False) -> dict[str, int]:
        """Keep connection_requests referral status synced with the contacts Outreach Queue."""
        now = utc_now_iso()
        accepted_detected = 0
        referrals_synced = 0

        with self._lock, self._conn:
            if detect_accepted_from_contacts:
                rows = self._conn.execute(
                    """
                    SELECT cr.id
                    FROM connection_requests cr
                    INNER JOIN contacts c ON c.profile_url = cr.profile_url
                    WHERE cr.status IN ('sent', 'already_pending')
                    """
                ).fetchall()
                for row in rows:
                    self._conn.execute(
                        """
                        UPDATE connection_requests SET
                            status = 'accepted',
                            accepted_at = COALESCE(accepted_at, ?),
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, now, row["id"]),
                    )
                    accepted_detected += 1

            ref_rows = self._conn.execute(
                """
                SELECT cr.id, c.id AS contact_id, c.sent_at AS contact_sent_at
                FROM connection_requests cr
                INNER JOIN contacts c ON (c.id = cr.referral_contact_id OR c.profile_url = cr.profile_url)
                WHERE c.status = 'sent' AND cr.referral_status != 'sent'
                """
            ).fetchall()
            for row in ref_rows:
                self._conn.execute(
                    """
                    UPDATE connection_requests SET
                        referral_status = 'sent',
                        referral_contact_id = ?,
                        referral_sent_at = COALESCE(?, ?),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (row["contact_id"], row["contact_sent_at"], now, now, row["id"]),
                )
                referrals_synced += 1

        return {"accepted_detected": accepted_detected, "referrals_synced": referrals_synced}

    def queue_connection_for_referral(self, req_id: int) -> dict[str, Any]:
        """Add a new connection into the Outreach Queue (contacts) and link it for separate analytics."""
        req = self.get_connection_request(req_id)
        if req is None:
            raise ValueError("Connection request not found.")

        outcome, contact_id = self.upsert_contact(
            {
                "profile_url": req["profile_url"],
                "first_name": req["first_name"],
                "last_name": req["last_name"],
                "full_name": req["full_name"],
                "company": req["company"],
                "position": req["position"],
                "extra_json": json.dumps({"source": "new_connection"}, ensure_ascii=False),
            },
            overwrite_sent=False,
        )
        contact = self.get_contact(contact_id)
        ref_status = "sent" if (contact and contact["status"] == "sent") else "queued"
        ref_sent_at = contact["sent_at"] if (contact and ref_status == "sent") else None
        now = utc_now_iso()
        new_status = "accepted" if req["status"] in ("sent", "already_pending") else req["status"]

        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE connection_requests SET
                    status = ?,
                    accepted_at = CASE WHEN ? = 'accepted' THEN COALESCE(accepted_at, ?) ELSE accepted_at END,
                    referral_status = ?,
                    referral_contact_id = ?,
                    referral_sent_at = COALESCE(?, referral_sent_at),
                    updated_at = ?
                WHERE id = ?
                """,
                (new_status, new_status, now, ref_status, contact_id, ref_sent_at, now, req_id),
            )
        return {
            "request": self.get_connection_request(req_id),
            "contact_outcome": outcome,
            "contact_id": contact_id,
        }

    def queue_accepted_for_referral(self) -> int:
        """Queue every accepted new connection that has not yet been queued for a referral DM."""
        rows = self._conn.execute(
            "SELECT id FROM connection_requests WHERE status = 'accepted' AND referral_status = 'none' ORDER BY id ASC"
        ).fetchall()
        for row in rows:
            self.queue_connection_for_referral(int(row["id"]))
        return len(rows)

    def get_connection_stats(self) -> dict[str, Any]:
        counts = {s: 0 for s in VALID_CONNECTION_STATUSES}
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM connection_requests GROUP BY status"
        ).fetchall()
        total = 0
        for r in rows:
            counts[r["status"]] = int(r["cnt"])
            total += int(r["cnt"])
        total_conn_flagged = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM connection_requests WHERE is_flagged = 1"
        ).fetchone()["cnt"]
        total_conn_followed = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM connection_requests WHERE follow_status IN ('followed', 'already_following')"
        ).fetchone()["cnt"]
        return {
            "total": total,
            **counts,
            "flagged": int(total_conn_flagged),
            "followed": int(total_conn_followed),
            "sent_today": self.count_connections_sent_today(),
        }

    def get_connection_analytics(self, daily_limit: int = 15, days: int = 7) -> dict[str, Any]:
        """Return separate analytics specifically for newly discovered/invited connections."""
        from datetime import timedelta

        self.sync_connection_analytics(detect_accepted_from_contacts=False)
        stats = self.get_connection_stats()

        ref_rows = self._conn.execute(
            "SELECT referral_status, COUNT(*) AS cnt FROM connection_requests GROUP BY referral_status"
        ).fetchall()
        ref_counts = {"none": 0, "queued": 0, "sent": 0}
        for r in ref_rows:
            ref_counts[r["referral_status"]] = int(r["cnt"])

        total_invited = stats["sent"] + stats["accepted"]
        ready_row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM connection_requests WHERE status = 'accepted' AND referral_status = 'none'"
        ).fetchone()
        ready_for_referral = int(ready_row["cnt"]) if ready_row else 0

        acceptance_rate = round((stats["accepted"] / total_invited) * 100, 1) if total_invited > 0 else 0.0
        referral_rate = round((ref_counts["sent"] / stats["accepted"]) * 100, 1) if stats["accepted"] > 0 else 0.0
        quota_pct = round(min(100.0, (stats["sent_today"] / daily_limit) * 100), 1) if daily_limit > 0 else 0.0

        today = datetime.now(timezone.utc).date()
        day_buckets: dict[str, dict[str, Any]] = {}
        for offset in range(days - 1, -1, -1):
            d = today - timedelta(days=offset)
            key = d.strftime("%Y-%m-%d")
            day_buckets[key] = {
                "date": key,
                "label": d.strftime("%b %d"),
                "invites_sent": 0,
                "accepted": 0,
                "referrals_sent": 0,
            }

        for r in self._conn.execute("SELECT sent_at FROM connection_requests WHERE sent_at IS NOT NULL").fetchall():
            key = str(r["sent_at"])[:10]
            if key in day_buckets:
                day_buckets[key]["invites_sent"] += 1

        for r in self._conn.execute("SELECT accepted_at FROM connection_requests WHERE accepted_at IS NOT NULL").fetchall():
            key = str(r["accepted_at"])[:10]
            if key in day_buckets:
                day_buckets[key]["accepted"] += 1

        for r in self._conn.execute(
            "SELECT referral_sent_at FROM connection_requests WHERE referral_sent_at IS NOT NULL"
        ).fetchall():
            key = str(r["referral_sent_at"])[:10]
            if key in day_buckets:
                day_buckets[key]["referrals_sent"] += 1

        return {
            **stats,
            "total_invited": total_invited,
            "referral_queued": ref_counts["queued"],
            "referral_sent": ref_counts["sent"],
            "ready_for_referral": ready_for_referral,
            "failed_or_skipped": stats["failed"] + stats["skipped"],
            "acceptance_rate": acceptance_rate,
            "referral_rate": referral_rate,
            "daily_limit": daily_limit,
            "quota_pct": quota_pct,
            "daily_series": list(day_buckets.values()),
        }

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
VALID_CONNECTION_STATUSES = ("pending", "sent", "already_connected", "already_pending", "skipped", "failed")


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
                """
            )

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
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)

        if search and search.strip():
            pattern = f"%{search.strip()}%"
            clauses.append(
                "(full_name LIKE ? OR company LIKE ? OR position LIKE ? OR target_role LIKE ? OR profile_url LIKE ?)"
            )
            params.extend([pattern, pattern, pattern, pattern, pattern])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM contacts
            {where_sql}
            ORDER BY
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

    def count_contacts(self, status: str | None = None, search: str | None = None) -> int:
        clauses: list[str] = []
        params: list[Any] = []

        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)

        if search and search.strip():
            pattern = f"%{search.strip()}%"
            clauses.append(
                "(full_name LIKE ? OR company LIKE ? OR position LIKE ? OR target_role LIKE ? OR profile_url LIKE ?)"
            )
            params.extend([pattern, pattern, pattern, pattern, pattern])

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

    def save_template(self, name: str, body: str, make_active: bool = True) -> dict[str, Any]:
        clean_name = (name or "Default Referral Template").strip()
        now = utc_now_iso()
        with self._lock, self._conn:
            if make_active:
                self._conn.execute("UPDATE templates SET is_active = 0")

            existing = self._conn.execute(
                "SELECT id FROM templates WHERE name = ?",
                (clean_name,),
            ).fetchone()
            if existing:
                self._conn.execute(
                    "UPDATE templates SET body = ?, is_active = ?, updated_at = ? WHERE id = ?",
                    (body, 1 if make_active else 0, now, existing["id"]),
                )
                tpl_id = existing["id"]
            else:
                cur = self._conn.execute(
                    "INSERT INTO templates (name, body, is_active, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (clean_name, body, 1 if make_active else 0, now, now),
                )
                tpl_id = cur.lastrowid

            row = self._conn.execute("SELECT * FROM templates WHERE id = ?", (tpl_id,)).fetchone()
            return dict(row)

    def get_active_template(self) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM templates WHERE is_active = 1 ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
        if row is None:
            row = self._conn.execute(
                "SELECT * FROM templates ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        return self._row_to_dict(row)

    def list_templates(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM templates ORDER BY is_active DESC, updated_at DESC").fetchall()
        return [dict(r) for r in rows]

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
        return {
            "total": total,
            **counts,
            "sent_today": self.count_sent_today(),
        }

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
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)

        if search and search.strip():
            pattern = f"%{search.strip()}%"
            clauses.append("(full_name LIKE ? OR company LIKE ? OR position LIKE ? OR profile_url LIKE ?)")
            params.extend([pattern, pattern, pattern, pattern])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM connection_requests
            {where_sql}
            ORDER BY
                CASE status
                    WHEN 'pending' THEN 0
                    WHEN 'failed' THEN 1
                    WHEN 'already_pending' THEN 2
                    WHEN 'skipped' THEN 3
                    WHEN 'already_connected' THEN 4
                    WHEN 'sent' THEN 5
                    ELSE 6
                END,
                id ASC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def count_connection_requests(self, status: str | None = None, search: str | None = None) -> int:
        clauses: list[str] = []
        params: list[Any] = []

        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)

        if search and search.strip():
            pattern = f"%{search.strip()}%"
            clauses.append("(full_name LIKE ? OR company LIKE ? OR position LIKE ? OR profile_url LIKE ?)")
            params.extend([pattern, pattern, pattern, pattern])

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
            "profile_url",
        }
        filtered = {k: v for k, v in updates.items() if k in allowed}
        if not filtered:
            return self.get_connection_request(req_id)

        if "status" in filtered and filtered["status"] not in VALID_CONNECTION_STATUSES:
            raise ValueError(f"Invalid connection request status '{filtered['status']}'.")

        if "status" in filtered and filtered["status"] == "sent" and "sent_at" not in filtered:
            filtered["sent_at"] = utc_now_iso()

        filtered["updated_at"] = utc_now_iso()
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
                    updated_at = ?
                WHERE id = ?
                """,
                (full_name, first_name, last_name, status, note, last_error, sent_at, now, req_id),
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
                    "WHERE status NOT IN ('sent', 'already_connected', 'already_pending')",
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
            "SELECT COUNT(*) AS cnt FROM connection_requests WHERE status = 'sent' AND sent_at LIKE ?",
            (f"{today_prefix}%",),
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_connection_stats(self) -> dict[str, Any]:
        counts = {s: 0 for s in VALID_CONNECTION_STATUSES}
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM connection_requests GROUP BY status"
        ).fetchall()
        total = 0
        for r in rows:
            counts[r["status"]] = int(r["cnt"])
            total += int(r["cnt"])
        return {
            "total": total,
            **counts,
            "sent_today": self.count_connections_sent_today(),
        }

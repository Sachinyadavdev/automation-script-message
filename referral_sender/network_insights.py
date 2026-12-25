"""Isolated module for LinkedIn profile stats, followers, connections, and contact details.

Stores all data in its own SQLite database (default: data/network_insights.db)
so it never modifies or interferes with the referral messaging or connection-request tables.
"""

from __future__ import annotations

import csv
import io
import json
import random
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from .config import AppConfig
from .importer import parse_csv_text, parse_xlsx_bytes
from .safety import normalize_linkedin_url
from .senders.playwright_sender import (
    AUTH_GATE_MARKERS,
    _AuthGateError,
    _import_sync_playwright,
    _launch_browser_context,
)

PROFILE_ME_URL = "https://www.linkedin.com/in/me/"
CONNECTIONS_LIST_URL = "https://www.linkedin.com/mynetwork/invite-connect/connections/"
FOLLOWERS_URLS = [
    "https://www.linkedin.com/mynetwork/network-manager/people-follow/followers/",
    "https://www.linkedin.com/feed/followers/",
]

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# Horizontal whitespace only (never match across newlines like "901\n31\n30" post counts!)
PHONE_RE = re.compile(r"(?:\+?\d[\d \t\-().]{6,}\d)")
COUNT_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*([kKmM])?\+?\s*(followers?|connections?)")
PLAIN_NUM_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*([kKmM])?")
_ACTION_NOISE = {
    "message",
    "connect",
    "follow",
    "following",
    "pending",
    "more",
    "remove connection",
    "contact info",
    "add profile section",
    "open to",
    "enhance profile",
    "resources",
    "verify now",
    "show all",
}


def _is_noise_line(line: str) -> bool:
    s = (line or "").strip()
    if not s:
        return True
    low = s.lower()
    if low in _ACTION_NOISE:
        return True
    if low in (
        "he/him",
        "she/her",
        "they/them",
        "1st",
        "2nd",
        "3rd",
        "3rd+",
        "·",
        "•",
        "verified",
        "active now",
        "open to work",
        "hiring",
        "premium",
        "linkedin member",
    ):
        return True
    if low.startswith("status is "):
        return True
    if low.startswith("profile photo") or low.endswith("profile picture") or low.endswith("profile photo"):
        return True
    if low.startswith("last active") or low.startswith("active "):
        return True
    if re.match(r"^\d+[smhdwy]\s*ago$", low):
        return True
    if re.match(r"^[·•]\s*(1st|2nd|3rd\+?|he/him|she/her|they/them)$", low):
        return True
    if low.startswith("mutual connection") or "mutual connection" in low:
        return True
    if re.match(r"^\d[\d,]*\+?\s*(followers?|connections?)$", low):
        return True
    return False


def _extract_headline_from_lines(lines: list[str], full_name: str = "") -> str:
    norm_name = full_name.strip().lower()
    seen_name = not norm_name
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        if not seen_name and norm_name in s.lower():
            seen_name = True
            continue
        if not seen_name:
            continue
        if _is_noise_line(s):
            continue
        if "contact info" in s.lower():
            continue
        return s
    return ""


def _extract_location_from_lines(lines: list[str]) -> str:
    """Extract location line near 'Contact info' or follower/connection counts."""
    for idx, raw in enumerate(lines):
        if "contact info" in raw.lower():
            # Same line: "Bengaluru, Karnataka, India · Contact info"
            before = re.sub(r"[·•|]?\s*contact info.*$", "", raw, flags=re.IGNORECASE).strip()
            if before and not _is_noise_line(before) and len(before) < 80:
                return before
            # Previous non-noise line
            for back in range(idx - 1, max(-1, idx - 4), -1):
                prev = lines[back].strip()
                if prev and not _is_noise_line(prev) and len(prev) < 80:
                    return prev
    # Fallback: line containing a comma-separated geographic pattern (e.g. "City, State, India")
    for raw in lines[:20]:
        s = raw.strip()
        if _is_noise_line(s) or len(s) > 70 or len(s) < 5:
            continue
        if re.search(r",\s*[A-Za-z][A-Za-z\s]+(?:,\s*[A-Za-z\s]+)?$", s) and not any(
            tok in s.lower() for tok in ("|", "engineer", "developer", "manager", "founder", "ceo", "director")
        ):
            return s
    return ""


def _looks_like_job_title(text: str) -> bool:
    low = (text or "").strip().lower()
    title_words = (
        "founder",
        "co-founder",
        "ceo",
        "cto",
        "cfo",
        "coo",
        "chief ",
        "manager",
        "director",
        "engineer",
        "developer",
        "architect",
        "analyst",
        "consultant",
        "associate",
        "president",
        "lead",
        "head of",
        "specialist",
        "intern",
    )
    return any(low == w or (len(low) < 40 and w in low and " at " not in low and "@" not in low) for w in title_words)


def _extract_company_from_designation(designation: str) -> str:
    """Best-effort company extraction from headlines like 'Founder at Acme | ...' or 'SWE @ Google'."""
    if not designation:
        return ""
    segments = re.split(r"\s*(?:\|\||\|)\s*", designation.strip())
    for seg in segments[:2]:
        m = re.search(r"(?:\bat\b|@)\s*([A-Za-z0-9][A-Za-z0-9&.,'’\-() ]{1,55})", seg, flags=re.IGNORECASE)
        if m:
            comp = re.split(r"\s*[•·,;]\s*", m.group(1))[0].strip(" -|.,")
            if comp and comp.lower() not in ("scale", "home", "work", "risk", "heart", "large") and len(comp) >= 2:
                return comp
    return ""


def _unwrap_linkedin_redirect(href: str) -> str:
    if not href:
        return ""
    if "linkedin.com/redir/" in href.lower():
        qs = parse_qs(urlparse(href).query)
        target = qs.get("url", [""])[0]
        if target:
            return unquote(target).strip()
    return href.strip()


def _parse_person_card(link_texts: list[str], card_text: str) -> dict[str, str]:
    """Extract clean name, designation, and connected_on from grouped card texts."""
    full_name = ""
    designation = ""
    connected_on = ""

    # 1) Try explicit link texts / aria-labels first
    for txt in link_texts:
        for line in str(txt).splitlines():
            cand = line.strip()
            cand = re.sub(r"^View\s+(.+?)['’]s\s+profile.*$", r"\1", cand, flags=re.IGNORECASE).strip()
            cand = re.split(r"\s*[•·|]\s*", cand, maxsplit=1)[0].strip()
            if cand and not _is_noise_line(cand) and not cand.lower().startswith("connected "):
                full_name = cand
                break
        if full_name:
            break

    # 2) Parse card lines for name (fallback), designation, and connected date
    card_lines = [ln.strip() for ln in (card_text or "").splitlines() if ln.strip()]
    for line in card_lines:
        low = line.lower()
        if low.startswith("connected "):
            if not connected_on:
                connected_on = re.sub(r"^Connected\s+(?:on\s+)?", "", line, flags=re.IGNORECASE).strip()
            continue
        if _is_noise_line(line):
            continue
        cleaned = re.split(r"\s*[•·]\s*(?:1st|2nd|3rd\+?)", line)[0].strip()
        if not full_name:
            full_name = cleaned
            continue
        if full_name and cleaned.lower() == full_name.lower():
            continue
        if not designation:
            designation = line

    return {
        "full_name": full_name,
        "designation": designation,
        "connected_on": connected_on,
    }


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_human_count(text: str) -> int | None:
    """Parse strings like '5,168 Connections', '12.4K followers', or '500+' into an int."""
    if not text:
        return None
    m = COUNT_RE.search(text)
    if m:
        num_str, suffix, _ = m.groups()
    else:
        m2 = PLAIN_NUM_RE.search(text)
        if not m2:
            return None
        num_str, suffix = m2.groups()
    try:
        value = float(num_str.replace(",", ""))
    except ValueError:
        return None
    if suffix:
        if suffix.lower() == "k":
            value *= 1000
        elif suffix.lower() == "m":
            value *= 1_000_000
    return int(round(value))


def parse_contact_info_text(raw_text: str, allow_regex_fallback: bool = True) -> dict[str, Any]:
    """Parse LinkedIn's Contact Info overlay text into structured contact fields."""
    result: dict[str, Any] = {
        "email": "",
        "phone": "",
        "website": "",
        "address": "",
        "birthday": "",
        "twitter": "",
        "connected_on": "",
        "other_info": {},
    }
    if not raw_text:
        return result

    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    label_map = {
        "email": "email",
        "email address": "email",
        "phone": "phone",
        "phone number": "phone",
        "mobile": "phone",
        "website": "website",
        "websites": "website",
        "address": "address",
        "birthday": "birthday",
        "twitter": "twitter",
        "x": "twitter",
        "connected": "connected_on",
        "connected on": "connected_on",
    }

    i = 0
    while i < len(lines):
        low = lines[i].lower().rstrip(":")
        if low in label_map and i + 1 < len(lines):
            field = label_map[low]
            value = lines[i + 1].strip()
            if value and value.lower().rstrip(":") not in label_map and value.lower() not in ("contact info", "close"):
                if not result[field]:
                    result[field] = value
                elif field == "website" and value not in result[field]:
                    result[field] = f"{result[field]}, {value}"
                i += 2
                continue
        i += 1

    # Fallback regex extraction only when text came from the real Contact Info modal
    if allow_regex_fallback:
        if not result["email"]:
            m_email = EMAIL_RE.search(raw_text)
            if m_email:
                result["email"] = m_email.group(0)
        if not result["phone"]:
            for m_phone in PHONE_RE.finditer(raw_text):
                cand = m_phone.group(0).strip()
                if "\n" in cand or "\r" in cand:
                    continue
                digits = re.sub(r"\D", "", cand)
                if 7 <= len(digits) <= 15:
                    result["phone"] = cand
                    break

    if result["phone"]:
        result["phone"] = " ".join(result["phone"].split())

    return result


class NetworkInsightsDB:
    """Thread-safe isolated SQLite database for followers, connections, and contact details."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self.init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS profile_snapshot (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    full_name TEXT NOT NULL DEFAULT '',
                    headline TEXT NOT NULL DEFAULT '',
                    profile_url TEXT NOT NULL DEFAULT '',
                    followers_count INTEGER,
                    connections_count INTEGER,
                    followers_text TEXT NOT NULL DEFAULT '',
                    connections_text TEXT NOT NULL DEFAULT '',
                    synced_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS network_people (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_url TEXT NOT NULL,
                    relation_type TEXT NOT NULL,
                    full_name TEXT NOT NULL DEFAULT '',
                    first_name TEXT NOT NULL DEFAULT '',
                    last_name TEXT NOT NULL DEFAULT '',
                    designation TEXT NOT NULL DEFAULT '',
                    company TEXT NOT NULL DEFAULT '',
                    location TEXT NOT NULL DEFAULT '',
                    connected_on TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL DEFAULT '',
                    website TEXT NOT NULL DEFAULT '',
                    address TEXT NOT NULL DEFAULT '',
                    birthday TEXT NOT NULL DEFAULT '',
                    twitter TEXT NOT NULL DEFAULT '',
                    other_info_json TEXT NOT NULL DEFAULT '{}',
                    contact_info_loaded INTEGER NOT NULL DEFAULT 0,
                    contact_info_error TEXT NOT NULL DEFAULT '',
                    last_synced_at TEXT NOT NULL,
                    UNIQUE(profile_url, relation_type)
                );

                CREATE INDEX IF NOT EXISTS idx_net_people_rel ON network_people(relation_type);
                CREATE INDEX IF NOT EXISTS idx_net_people_email ON network_people(email);
                CREATE INDEX IF NOT EXISTS idx_net_people_phone ON network_people(phone);
                """
            )
            existing_cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(network_people)").fetchall()
            }
            for col_name, alter_sql in [
                ("is_flagged", "ALTER TABLE network_people ADD COLUMN is_flagged INTEGER NOT NULL DEFAULT 0"),
                ("flag_reason", "ALTER TABLE network_people ADD COLUMN flag_reason TEXT NOT NULL DEFAULT ''"),
                ("follow_status", "ALTER TABLE network_people ADD COLUMN follow_status TEXT NOT NULL DEFAULT 'none'"),
                ("followed_at", "ALTER TABLE network_people ADD COLUMN followed_at TEXT"),
            ]:
                if col_name not in existing_cols:
                    self._conn.execute(alter_sql)

    def get_snapshot(self) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM profile_snapshot WHERE id = 1").fetchone()
        return dict(row) if row else None

    def save_snapshot(self, data: dict[str, Any]) -> dict[str, Any]:
        existing = self.get_snapshot() or {}
        merged = {
            "full_name": str(data.get("full_name") or existing.get("full_name") or "").strip(),
            "headline": str(data.get("headline") or existing.get("headline") or "").strip(),
            "profile_url": str(data.get("profile_url") or existing.get("profile_url") or "").strip(),
            "followers_count": (
                data["followers_count"]
                if data.get("followers_count") is not None
                else existing.get("followers_count")
            ),
            "connections_count": (
                data["connections_count"]
                if data.get("connections_count") is not None
                else existing.get("connections_count")
            ),
            "followers_text": str(data.get("followers_text") or existing.get("followers_text") or "").strip(),
            "connections_text": str(data.get("connections_text") or existing.get("connections_text") or "").strip(),
            "synced_at": utc_now_iso(),
        }
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO profile_snapshot (
                    id, full_name, headline, profile_url,
                    followers_count, connections_count,
                    followers_text, connections_text, synced_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    full_name = excluded.full_name,
                    headline = excluded.headline,
                    profile_url = excluded.profile_url,
                    followers_count = excluded.followers_count,
                    connections_count = excluded.connections_count,
                    followers_text = excluded.followers_text,
                    connections_text = excluded.connections_text,
                    synced_at = excluded.synced_at
                """,
                (
                    merged["full_name"],
                    merged["headline"],
                    merged["profile_url"],
                    merged["followers_count"],
                    merged["connections_count"],
                    merged["followers_text"],
                    merged["connections_text"],
                    merged["synced_at"],
                ),
            )
        return merged

    def upsert_person(self, data: dict[str, Any]) -> tuple[str, int]:
        relation = str(data.get("relation_type") or "connection").strip().lower()
        if relation not in ("connection", "follower"):
            relation = "connection"

        url = data["profile_url"]
        full_name = str(data.get("full_name") or "").strip()
        first_name = str(data.get("first_name") or "").strip()
        last_name = str(data.get("last_name") or "").strip()
        if not full_name:
            full_name = f"{first_name} {last_name}".strip()
        if full_name and not first_name:
            parts = full_name.split()
            first_name = parts[0]
            last_name = " ".join(parts[1:]) if len(parts) > 1 else last_name

        other_json = data.get("other_info_json")
        if other_json is None:
            other_json = json.dumps(data.get("other_info") or {}, ensure_ascii=False)
        elif not isinstance(other_json, str):
            other_json = json.dumps(other_json, ensure_ascii=False)

        now = utc_now_iso()
        loaded = 1 if data.get("contact_info_loaded") else 0

        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT id FROM network_people WHERE profile_url = ? AND relation_type = ?",
                (url, relation),
            ).fetchone()

            if existing is None:
                cur = self._conn.execute(
                    """
                    INSERT INTO network_people (
                        profile_url, relation_type, full_name, first_name, last_name,
                        designation, company, location, connected_on,
                        email, phone, website, address, birthday, twitter,
                        other_info_json, contact_info_loaded, contact_info_error, last_synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        url,
                        relation,
                        full_name,
                        first_name,
                        last_name,
                        str(data.get("designation") or "").strip(),
                        str(data.get("company") or "").strip(),
                        str(data.get("location") or "").strip(),
                        str(data.get("connected_on") or "").strip(),
                        str(data.get("email") or "").strip(),
                        str(data.get("phone") or "").strip(),
                        str(data.get("website") or "").strip(),
                        str(data.get("address") or "").strip(),
                        str(data.get("birthday") or "").strip(),
                        str(data.get("twitter") or "").strip(),
                        other_json,
                        loaded,
                        str(data.get("contact_info_error") or "").strip(),
                        now,
                    ),
                )
                return "inserted", int(cur.lastrowid)

            self._conn.execute(
                """
                UPDATE network_people SET
                    full_name = COALESCE(NULLIF(?, ''), full_name),
                    first_name = COALESCE(NULLIF(?, ''), first_name),
                    last_name = COALESCE(NULLIF(?, ''), last_name),
                    designation = COALESCE(NULLIF(?, ''), designation),
                    company = COALESCE(NULLIF(?, ''), company),
                    location = COALESCE(NULLIF(?, ''), location),
                    connected_on = COALESCE(NULLIF(?, ''), connected_on),
                    email = COALESCE(NULLIF(?, ''), email),
                    phone = COALESCE(NULLIF(?, ''), phone),
                    website = COALESCE(NULLIF(?, ''), website),
                    address = COALESCE(NULLIF(?, ''), address),
                    birthday = COALESCE(NULLIF(?, ''), birthday),
                    twitter = COALESCE(NULLIF(?, ''), twitter),
                    other_info_json = CASE WHEN ? != '{}' THEN ? ELSE other_info_json END,
                    contact_info_loaded = CASE WHEN ? = 1 THEN 1 ELSE contact_info_loaded END,
                    contact_info_error = CASE WHEN ? = 1 OR ? != '' THEN ? ELSE contact_info_error END,
                    last_synced_at = ?
                WHERE id = ?
                """,
                (
                    full_name,
                    first_name,
                    last_name,
                    str(data.get("designation") or "").strip(),
                    str(data.get("company") or "").strip(),
                    str(data.get("location") or "").strip(),
                    str(data.get("connected_on") or "").strip(),
                    str(data.get("email") or "").strip(),
                    str(data.get("phone") or "").strip(),
                    str(data.get("website") or "").strip(),
                    str(data.get("address") or "").strip(),
                    str(data.get("birthday") or "").strip(),
                    str(data.get("twitter") or "").strip(),
                    other_json,
                    other_json,
                    loaded,
                    loaded,
                    str(data.get("contact_info_error") or "").strip(),
                    str(data.get("contact_info_error") or "").strip(),
                    now,
                    existing["id"],
                ),
            )
            return "updated", int(existing["id"])

    def _build_filter_clause(
        self,
        relation: str = "all",
        search: str = "",
        has_email: bool = False,
        has_phone: bool = False,
        flagged_only: bool = False,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if relation in ("connection", "follower"):
            clauses.append("relation_type = ?")
            params.append(relation)
        if has_email:
            clauses.append("email != ''")
        if has_phone:
            clauses.append("phone != ''")
        if flagged_only:
            clauses.append("is_flagged = 1")
        if search and search.strip():
            pat = f"%{search.strip()}%"
            clauses.append(
                "(full_name LIKE ? OR designation LIKE ? OR company LIKE ? "
                "OR location LIKE ? OR email LIKE ? OR phone LIKE ? OR profile_url LIKE ? OR flag_reason LIKE ?)"
            )
            params.extend([pat, pat, pat, pat, pat, pat, pat, pat])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    def list_people(
        self,
        relation: str = "all",
        search: str = "",
        has_email: bool = False,
        has_phone: bool = False,
        limit: int = 50,
        offset: int = 0,
        flagged_only: bool = False,
    ) -> list[dict[str, Any]]:
        where_sql, params = self._build_filter_clause(relation, search, has_email, has_phone, flagged_only)
        sql = f"""
            SELECT * FROM network_people
            {where_sql}
            ORDER BY
                is_flagged DESC,
                CASE WHEN email != '' OR phone != '' THEN 0 ELSE 1 END,
                id ASC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def count_people(
        self,
        relation: str = "all",
        search: str = "",
        has_email: bool = False,
        has_phone: bool = False,
        flagged_only: bool = False,
    ) -> int:
        where_sql, params = self._build_filter_clause(relation, search, has_email, has_phone, flagged_only)
        row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM network_people {where_sql}", params).fetchone()
        return int(row["cnt"]) if row else 0

    def list_people_needing_enrichment(self, relation: str = "all", limit: int = 25) -> list[dict[str, Any]]:
        params: list[Any] = []
        where_parts = ["contact_info_loaded = 0"]
        if relation in ("connection", "follower"):
            where_parts.append("relation_type = ?")
            params.append(relation)
        params.append(max(1, min(500, int(limit))))
        sql = f"SELECT * FROM network_people WHERE {' AND '.join(where_parts)} ORDER BY id ASC LIMIT ?"
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_person(self, person_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM network_people WHERE id = ?", (person_id,)).fetchone()
        return dict(row) if row else None

    def set_flag_by_url(self, profile_url: str, is_flagged: bool, flag_reason: str = "") -> int:
        flag_val = 1 if is_flagged else 0
        reason = str(flag_reason or "").strip() if is_flagged else ""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE network_people SET is_flagged = ?, flag_reason = ?, last_synced_at = ? WHERE profile_url = ?",
                (flag_val, reason, utc_now_iso(), profile_url),
            )
        return cur.rowcount

    def set_follow_by_url(self, profile_url: str, follow_status: str, followed_at: str | None = None) -> int:
        now = utc_now_iso()
        ts = followed_at if followed_at is not None else (now if follow_status in ("followed", "already_following") else None)
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE network_people SET follow_status = ?, followed_at = COALESCE(?, followed_at), last_synced_at = ? WHERE profile_url = ?",
                (follow_status, ts, now, profile_url),
            )
        return cur.rowcount

    def delete_person(self, person_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM network_people WHERE id = ?", (person_id,))
            return cur.rowcount > 0

    def clear_all(self, relation: str = "all") -> int:
        """Delete stored insights records without touching data/referrals.db."""
        with self._lock, self._conn:
            if relation in ("connection", "follower"):
                cur = self._conn.execute("DELETE FROM network_people WHERE relation_type = ?", (relation,))
                return cur.rowcount
            cur = self._conn.execute("DELETE FROM network_people")
            self._conn.execute("DELETE FROM profile_snapshot")
            return cur.rowcount

    def get_stats(self) -> dict[str, Any]:
        conn_cnt = self._conn.execute(
            "SELECT COUNT(*) AS c FROM network_people WHERE relation_type = 'connection'"
        ).fetchone()["c"]
        foll_cnt = self._conn.execute(
            "SELECT COUNT(*) AS c FROM network_people WHERE relation_type = 'follower'"
        ).fetchone()["c"]
        uniq_cnt = self._conn.execute("SELECT COUNT(DISTINCT profile_url) AS c FROM network_people").fetchone()["c"]
        email_cnt = self._conn.execute("SELECT COUNT(*) AS c FROM network_people WHERE email != ''").fetchone()["c"]
        phone_cnt = self._conn.execute("SELECT COUNT(*) AS c FROM network_people WHERE phone != ''").fetchone()["c"]
        desig_cnt = self._conn.execute(
            "SELECT COUNT(*) AS c FROM network_people WHERE designation != ''"
        ).fetchone()["c"]
        enriched_cnt = self._conn.execute(
            "SELECT COUNT(*) AS c FROM network_people WHERE contact_info_loaded = 1"
        ).fetchone()["c"]
        flagged_cnt = self._conn.execute(
            "SELECT COUNT(DISTINCT profile_url) AS c FROM network_people WHERE is_flagged = 1"
        ).fetchone()["c"]
        followed_cnt = self._conn.execute(
            "SELECT COUNT(DISTINCT profile_url) AS c FROM network_people WHERE follow_status IN ('followed', 'already_following')"
        ).fetchone()["c"]
        return {
            "loaded_connections": int(conn_cnt),
            "loaded_followers": int(foll_cnt),
            "unique_people": int(uniq_cnt),
            "with_email": int(email_cnt),
            "with_phone": int(phone_cnt),
            "with_designation": int(desig_cnt),
            "contact_info_loaded": int(enriched_cnt),
            "flagged": int(flagged_cnt),
            "followed": int(followed_cnt),
            "snapshot": self.get_snapshot(),
        }

    def import_bytes(self, filename: str, raw: bytes, relation_type: str = "connection") -> dict[str, Any]:
        suffix = Path(filename).suffix.lower()
        if suffix in (".xlsx", ".xlsm"):
            _, rows = parse_xlsx_bytes(raw)
        else:
            _, rows = parse_csv_text(raw.decode("utf-8-sig", errors="replace"))

        inserted = 0
        updated = 0
        skipped_invalid = 0
        for row in rows:
            norm = {re.sub(r"[^a-z0-9]+", "_", k.strip().lower()).strip("_"): (v or "").strip() for k, v in row.items()}
            raw_url = norm.get("url") or norm.get("profile_url") or norm.get("linkedin_url") or ""
            try:
                url = normalize_linkedin_url(raw_url)
            except ValueError:
                skipped_invalid += 1
                continue

            outcome, _ = self.upsert_person(
                {
                    "profile_url": url,
                    "relation_type": relation_type,
                    "first_name": norm.get("first_name", ""),
                    "last_name": norm.get("last_name", ""),
                    "full_name": norm.get("full_name") or norm.get("name") or "",
                    "designation": norm.get("position") or norm.get("designation") or norm.get("headline") or "",
                    "company": norm.get("company") or norm.get("organization") or "",
                    "location": norm.get("location", ""),
                    "connected_on": norm.get("connected_on", ""),
                    "email": norm.get("email") or norm.get("email_address") or "",
                    "phone": norm.get("phone") or norm.get("phone_number") or "",
                    "website": norm.get("website", ""),
                    "address": norm.get("address", ""),
                    "birthday": norm.get("birthday", ""),
                    "twitter": norm.get("twitter", ""),
                }
            )
            if outcome == "inserted":
                inserted += 1
            else:
                updated += 1

        return {"inserted": inserted, "updated": updated, "skipped_invalid": skipped_invalid}

    def export_csv_bytes(self, relation: str = "all") -> bytes:
        rows = self.list_people(relation=relation, limit=100000, offset=0)
        columns = [
            "id",
            "relation_type",
            "full_name",
            "first_name",
            "last_name",
            "designation",
            "company",
            "location",
            "email",
            "phone",
            "website",
            "address",
            "birthday",
            "twitter",
            "connected_on",
            "profile_url",
            "is_flagged",
            "flag_reason",
            "follow_status",
            "followed_at",
            "contact_info_loaded",
            "last_synced_at",
        ]
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return buf.getvalue().encode("utf-8-sig")


class NetworkInsightsScraper:
    """Standalone Playwright scraper for profile stats, connections, followers, and contact info."""

    def __init__(self, profile_dir: Path | str, headless: bool = False) -> None:
        self.profile_dir = Path(profile_dir)
        self.headless = headless
        self._pw = None
        self._context = None
        self._page = None

    def start(self) -> None:
        sync_playwright = _import_sync_playwright()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        try:
            self._context = _launch_browser_context(self._pw, self.profile_dir, headless=self.headless)
            self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
            self._page.set_default_timeout(15000)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        try:
            if self._context is not None:
                self._context.close()
        finally:
            self._context = None
            self._page = None
            if self._pw is not None:
                self._pw.stop()
                self._pw = None

    def _check_auth_gate(self) -> None:
        assert self._page is not None
        url = (self._page.url or "").lower()
        if any(marker in url for marker in AUTH_GATE_MARKERS):
            raise _AuthGateError(
                "LinkedIn requires login or manual verification. Run `python cli.py login` first and retry."
            )

    def fetch_profile_stats(self) -> dict[str, Any]:
        assert self._page is not None
        self._page.goto(PROFILE_ME_URL, wait_until="domcontentloaded", timeout=45000)
        try:
            self._page.locator("main").first.wait_for(state="visible", timeout=8000)
        except Exception:
            pass
        time.sleep(random.uniform(1.0, 1.8))
        self._check_auth_gate()

        profile_url = self._page.url or ""
        info = self._page.evaluate(
            """() => {
                const main = document.querySelector('main') || document.body;
                const h1 = main.querySelector('h1');
                const h2 = main.querySelector('h2');
                const titleName = (document.title || '').replace(/\\s*\\|\\s*LinkedIn.*$/i, '').replace(/^\\(\\d+\\)\\s*/, '').trim();
                const topCard = main.querySelector('section') || main;
                const topLines = (topCard.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                const headlineEl = main.querySelector('div.text-body-medium');
                const bodyText = (main.innerText || '').slice(0, 10000);
                return {
                    full_name: (h1 ? h1.innerText : (h2 ? h2.innerText : titleName)).trim() || titleName,
                    headline: headlineEl ? (headlineEl.innerText || '').trim() : '',
                    topLines: topLines.slice(0, 20),
                    bodyText,
                };
            }"""
        )

        full_name = str(info.get("full_name") or "").strip()
        headline = str(info.get("headline") or "").strip()
        if not headline and info.get("topLines"):
            headline = _extract_headline_from_lines(info["topLines"], full_name)

        followers_count = None
        followers_text = ""
        connections_count = None
        connections_text = ""

        combined_text = "\n".join(info.get("topLines") or []) + "\n" + str(info.get("bodyText") or "")
        for line in combined_text.splitlines():
            low = line.lower().strip()
            if "follower" in low and followers_count is None:
                parsed = parse_human_count(line)
                if parsed is not None:
                    followers_count = parsed
                    followers_text = line.strip()
            if "connection" in low and connections_count is None and "mutual" not in low:
                parsed = parse_human_count(line)
                if parsed is not None:
                    connections_count = parsed
                    connections_text = line.strip()

        # Also check exact total connections count on /mynetwork/invite-connect/connections/
        try:
            self._page.goto(CONNECTIONS_LIST_URL, wait_until="domcontentloaded", timeout=45000)
            time.sleep(random.uniform(1.2, 2.0))
            self._check_auth_gate()
            conn_text = self._page.evaluate(
                """() => {
                    const main = document.querySelector('main') || document.body;
                    return (main.innerText || '').slice(0, 2000);
                }"""
            )
            for line in (conn_text or "").splitlines():
                stripped = line.strip()
                if re.match(r"^\d[\d,]*\+?\s+connections?$", stripped, re.IGNORECASE):
                    exact_conn = parse_human_count(stripped)
                    if exact_conn is not None:
                        connections_count = exact_conn
                        connections_text = stripped
                        break
        except Exception:
            pass

        return {
            "full_name": full_name,
            "headline": headline,
            "profile_url": profile_url,
            "followers_count": followers_count,
            "connections_count": connections_count,
            "followers_text": followers_text,
            "connections_text": connections_text,
        }

    def _scrape_people_list(
        self,
        url: str,
        relation_type: str,
        max_items: int,
        max_scrolls: int,
        stop_event: threading.Event | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[list[dict[str, str]], int | None]:
        assert self._page is not None
        self._page.goto(url, wait_until="domcontentloaded", timeout=45000)
        time.sleep(random.uniform(1.2, 2.2))
        self._check_auth_gate()

        header_count = None
        try:
            hdr_text = self._page.evaluate(
                """() => {
                    const el = document.querySelector('main h1, header.mn-connections__header, main h2');
                    return el ? (el.innerText || '').trim() : '';
                }"""
            )
            if relation_type == "connection" and "connection" in (hdr_text or "").lower():
                header_count = parse_human_count(hdr_text)
            elif relation_type == "follower" and "follower" in (hdr_text or "").lower():
                header_count = parse_human_count(hdr_text)
        except Exception:
            pass

        found: dict[str, dict[str, str]] = {}
        stale_rounds = 0

        for scroll_idx in range(1, max_scrolls + 1):
            if stop_event is not None and stop_event.is_set():
                break

            before = len(found)
            items = self._page.evaluate(
                """() => {
                    const root = document.querySelector('main') || document.body;
                    const links = Array.from(root.querySelectorAll("a[href*='/in/']"));
                    const bySlug = new Map();

                    const slugOf = (href) => {
                        try {
                            const u = new URL(href, location.origin);
                            const m = u.pathname.match(/^\\/in\\/([^/]+)/i);
                            return m ? m[1].toLowerCase() : '';
                        } catch (e) {
                            return '';
                        }
                    };

                    for (const a of links) {
                        if (a.closest('nav') || a.closest('header') || a.closest('footer') || a.closest('aside')) continue;
                        const href = a.getAttribute('href') || '';
                        const slug = slugOf(href);
                        if (!slug) continue;

                        if (!bySlug.has(slug)) {
                            bySlug.set(slug, { href, texts: [], cardTexts: [] });
                        }
                        const entry = bySlug.get(slug);
                        const txt = (a.innerText || '').trim();
                        if (txt) entry.texts.push(txt);
                        const aria = (a.getAttribute('aria-label') || '').trim();
                        if (aria) entry.texts.push(aria);

                        // Walk up to the smallest container that belongs only to this ONE profile slug
                        let el = a;
                        let bestCard = null;
                        for (let depth = 0; depth < 7; depth++) {
                            const parent = el.parentElement;
                            if (!parent || parent === root || parent === document.body) break;
                            const innerSlugs = new Set(
                                Array.from(parent.querySelectorAll("a[href*='/in/']"))
                                    .map(x => slugOf(x.getAttribute('href') || ''))
                                    .filter(Boolean)
                            );
                            if (innerSlugs.size > 1) break;
                            const pt = (parent.innerText || '').trim();
                            if (pt.length > 0 && pt.length <= 600) {
                                bestCard = pt;
                            }
                            el = parent;
                        }
                        if (bestCard) entry.cardTexts.push(bestCard);
                    }

                    return Array.from(bySlug.values());
                }"""
            )

            for item in items or []:
                href = str(item.get("href") or "")
                if href.startswith("/"):
                    href = f"https://www.linkedin.com{href}"
                try:
                    norm_url = normalize_linkedin_url(href)
                except ValueError:
                    continue
                if "/in/" not in norm_url:
                    continue

                card_text = max((str(t) for t in (item.get("cardTexts") or [])), key=len, default="")
                parsed_card = _parse_person_card(item.get("texts") or [], card_text)

                existing_item = found.get(norm_url)
                if existing_item is None:
                    if len(found) >= max_items:
                        continue
                    found[norm_url] = {
                        "profile_url": norm_url,
                        "relation_type": relation_type,
                        "full_name": parsed_card["full_name"],
                        "designation": parsed_card["designation"],
                        "connected_on": parsed_card["connected_on"],
                    }
                else:
                    # Enrich previously seen blank entries if scrolling populated text
                    if not existing_item["full_name"] and parsed_card["full_name"]:
                        existing_item["full_name"] = parsed_card["full_name"]
                    if not existing_item["designation"] and parsed_card["designation"]:
                        existing_item["designation"] = parsed_card["designation"]
                    if not existing_item["connected_on"] and parsed_card["connected_on"]:
                        existing_item["connected_on"] = parsed_card["connected_on"]

            if on_progress is not None:
                on_progress({"scroll": scroll_idx, "max_scrolls": max_scrolls, "found": len(found)})

            if len(found) >= max_items:
                break

            if len(found) == before:
                stale_rounds += 1
                if stale_rounds >= 5:
                    break
            else:
                stale_rounds = 0

            # Scroll both the window and any nested scrollable container (LinkedIn 2026 uses inner scroll panes)
            self._page.evaluate(
                """() => {
                    window.scrollTo(0, document.body.scrollHeight);
                    const main = document.querySelector('main');
                    if (main) main.scrollTop = main.scrollHeight;
                    const candidates = document.querySelectorAll('div[style*="overflow"], div.scaffold-layout__main, div.scaffold-finite-scroll__content');
                    for (const el of candidates) {
                        if (el.scrollHeight > el.clientHeight + 50) {
                            el.scrollTop = el.scrollHeight;
                        }
                    }
                }"""
            )
            time.sleep(random.uniform(1.0, 1.8))
            try:
                more = self._page.locator("button:has-text('Show more results'), button:has-text('Load more')").first
                if more.is_visible(timeout=500):
                    more.click(timeout=2000)
                    time.sleep(random.uniform(1.0, 1.6))
            except Exception:
                pass

        return list(found.values()), header_count

    def scrape_connections(
        self,
        max_items: int = 500,
        max_scrolls: int = 40,
        stop_event: threading.Event | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[list[dict[str, str]], int | None]:
        return self._scrape_people_list(CONNECTIONS_LIST_URL, "connection", max_items, max_scrolls, stop_event, on_progress)

    def scrape_followers(
        self,
        max_items: int = 500,
        max_scrolls: int = 40,
        stop_event: threading.Event | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[list[dict[str, str]], int | None]:
        for url in FOLLOWERS_URLS:
            rows, count = self._scrape_people_list(url, "follower", max_items, max_scrolls, stop_event, on_progress)
            if rows or count is not None:
                return rows, count
        return [], None

    def fetch_person_contact_info(self, person: dict[str, Any]) -> dict[str, Any]:
        """Visit a profile + its Contact Info overlay to collect email, phone, designation, location, etc."""
        assert self._page is not None
        profile_url = person["profile_url"].rstrip("/") + "/"
        data: dict[str, Any] = {
            "profile_url": profile_url,
            "relation_type": person["relation_type"],
            "contact_info_loaded": 1,
            "contact_info_error": "",
        }

        # 1) Profile page for name, designation/headline, location, company (resilient to 2026 SDUI)
        self._page.goto(profile_url, wait_until="domcontentloaded", timeout=45000)
        try:
            self._page.locator("main").first.wait_for(state="visible", timeout=7000)
        except Exception:
            pass
        time.sleep(random.uniform(0.6, 1.1))
        self._check_auth_gate()

        profile_meta = self._page.evaluate(
            """() => {
                const main = document.querySelector('main') || document.body;
                const h1 = main.querySelector('h1');
                const h2 = main.querySelector('h2');
                const titleName = (document.title || '').replace(/\\s*\\|\\s*LinkedIn.*$/i, '').replace(/^\\(\\d+\\)\\s*/, '').trim();
                const headline = main.querySelector('div.text-body-medium');
                const loc = main.querySelector('span.text-body-small.inline.t-black--light.break-words');
                const companyBtn = main.querySelector("button[aria-label^='Current company:']");
                let domCompany = companyBtn ? (companyBtn.innerText || '').trim() : '';

                // Fallback: look for company link inside top profile area (not inside aside / ads)
                if (!domCompany) {
                    const compLinks = Array.from(main.querySelectorAll("a[href*='/company/']"));
                    for (const a of compLinks) {
                        if (a.closest('aside')) continue;
                        const t = (a.innerText || '').split('\\n').map(x => x.trim()).filter(Boolean)[0] || '';
                        if (t && t.length >= 2 && t.length <= 70 && !/^\\d+$/.test(t) && !t.toLowerCase().includes('followers')) {
                            domCompany = t;
                            break;
                        }
                    }
                }

                // Read full top of <main> (not just first <section>, which may miss Contact info in 2026 SDUI)
                const mainLines = (main.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean).slice(0, 45);
                return {
                    full_name: (h1 ? h1.innerText : (h2 ? h2.innerText : titleName)).trim() || titleName,
                    designation: headline ? (headline.innerText || '').trim() : '',
                    location: loc ? (loc.innerText || '').trim() : '',
                    company: domCompany,
                    topLines: mainLines,
                };
            }"""
        )
        if profile_meta:
            name_val = str(profile_meta.get("full_name") or "").strip()
            top_lines = profile_meta.get("topLines") or []
            designation_val = str(profile_meta.get("designation") or "").strip() or _extract_headline_from_lines(top_lines, name_val)
            loc_val = str(profile_meta.get("location") or "").strip() or _extract_location_from_lines(top_lines)
            dom_comp = str(profile_meta.get("company") or "").strip()
            if not dom_comp or len(dom_comp) > 80 or "\n" in dom_comp or _looks_like_job_title(dom_comp):
                comp = _extract_company_from_designation(designation_val or person.get("designation", "")) or (
                    dom_comp if (dom_comp and not _looks_like_job_title(dom_comp) and len(dom_comp) <= 80) else ""
                )
            else:
                comp = dom_comp

            data["full_name"] = name_val
            data["designation"] = designation_val
            data["location"] = loc_val
            data["company"] = comp

        def _poll_contact_modal(timeout_s: float) -> dict[str, Any]:
            result = {"found": False, "text": "", "mailto": [], "tel": [], "extLinks": []}
            header_seen_at: float | None = None
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                self._check_auth_gate()
                result = self._page.evaluate(
                    """() => {
                        const candidates = Array.from(document.querySelectorAll(
                            "div.artdeco-modal, div[role='dialog'], div[data-test-modal-container], dialog, section.pv-contact-info"
                        ));
                        for (const el of candidates) {
                            if (el.closest('.msg-overlay-container') || el.classList.contains('msg-overlay-conversation-bubble')) {
                                continue;
                            }
                            const style = window.getComputedStyle(el);
                            if (style.display === 'none' || style.visibility === 'hidden') continue;
                            const t = (el.innerText || '').trim();
                            const low = t.toLowerCase();
                            if (!t) continue;
                            const isContactModal = (
                                low.includes('contact info')
                                || el.classList.contains('pv-contact-info')
                                || Boolean(el.querySelector('section.pv-contact-info, section.pv-contact-info__contact-type'))
                            );
                            if (!isContactModal) continue;

                            const mailto = Array.from(el.querySelectorAll("a[href^='mailto:']"))
                                .map(a => (a.getAttribute('href') || '').replace(/^mailto:/i, '').split('?')[0].trim())
                                .filter(Boolean);
                            const tel = Array.from(el.querySelectorAll("a[href^='tel:']"))
                                .map(a => (a.getAttribute('href') || '').replace(/^tel:/i, '').trim())
                                .filter(Boolean);
                            const extLinks = Array.from(el.querySelectorAll("a[href^='http']"))
                                .map(a => (a.getAttribute('href') || '').trim())
                                .filter(h => h && (!h.toLowerCase().includes('linkedin.com/') || h.toLowerCase().includes('linkedin.com/redir/')));
                            const hasRealData = (
                                mailto.length > 0
                                || tel.length > 0
                                || low.includes('email')
                                || low.includes('phone')
                                || low.includes('website')
                                || low.includes('birthday')
                                || low.includes('address')
                            );
                            return { found: true, hasRealData, text: t, mailto, tel, extLinks };
                        }
                        return { found: false, hasRealData: false, text: '', mailto: [], tel: [], extLinks: [] };
                    }"""
                )
                if result and result.get("found"):
                    # Wait briefly after the Contact Info header appears so async Email/Phone fields finish hydrating
                    if result.get("hasRealData"):
                        return result
                    if header_seen_at is None:
                        header_seen_at = time.monotonic()
                    elif time.monotonic() - header_seen_at >= 1.5:
                        return result
                time.sleep(0.3)
            return result

        # 2) Open Contact Info overlay: click "Contact info" -> fallback direct URL -> 1 clean reload retry
        clicked_overlay = False
        try:
            ci_link = self._page.locator("main a[href*='overlay/contact-info'], main a:has-text('Contact info'), main button:has-text('Contact info')").first
            if ci_link.is_visible(timeout=1800):
                ci_link.click(timeout=3000)
                clicked_overlay = True
        except Exception:
            clicked_overlay = False

        overlay_data = _poll_contact_modal(3.2) if clicked_overlay else {"found": False}
        contact_url = profile_url + "overlay/contact-info/"
        if not overlay_data.get("found"):
            self._page.goto(contact_url, wait_until="domcontentloaded", timeout=45000)
            overlay_data = _poll_contact_modal(6.0)
        if not overlay_data.get("found"):
            # Final automatic retry with full page load wait for slow LinkedIn responses
            time.sleep(1.0)
            self._page.goto(contact_url, wait_until="load", timeout=45000)
            overlay_data = _poll_contact_modal(7.5)

        if overlay_data and overlay_data.get("found"):
            parsed = parse_contact_info_text(overlay_data.get("text") or "", allow_regex_fallback=True)
            if overlay_data.get("mailto"):
                parsed["email"] = overlay_data["mailto"][0]
            if overlay_data.get("tel"):
                parsed["phone"] = overlay_data["tel"][0]
            if not parsed.get("website") and overlay_data.get("extLinks"):
                unwrapped = [_unwrap_linkedin_redirect(u) for u in overlay_data["extLinks"]]
                unwrapped = [u for u in unwrapped if u and "linkedin.com/" not in u.lower()]
                if unwrapped:
                    parsed["website"] = ", ".join(dict.fromkeys(unwrapped[:3]))
            data.update(parsed)
        else:
            # Leave contact_info_loaded=0 so transient failures are retried automatically next run
            data["contact_info_loaded"] = 0
            data["contact_info_error"] = "Contact Info modal did not load (will retry automatically)."
        return data

    def follow_profile(self, profile_url: str, expected_name: str = "") -> dict[str, Any]:
        """Follow a LinkedIn profile strictly inside <main> (never clicks sidebar Follow buttons)."""
        assert self._page is not None
        url = normalize_linkedin_url(profile_url)
        self._page.goto(url, wait_until="domcontentloaded", timeout=45000)
        try:
            self._page.locator("main").first.wait_for(state="visible", timeout=7000)
        except Exception:
            pass
        time.sleep(random.uniform(0.6, 1.2))
        self._check_auth_gate()

        # Helper to exclude <aside> and "More profiles for you" / "People also viewed" cards
        def _is_main_top_action(loc) -> bool:
            try:
                return bool(
                    loc.evaluate(
                        """el => {
                            if (el.closest('aside')) return false;
                            const sec = el.closest('section');
                            if (sec) {
                                const h = sec.querySelector('h2, h3');
                                const ht = h ? (h.innerText || '').toLowerCase() : '';
                                if (ht.includes('more profiles') || ht.includes('people also viewed') || ht.includes('people you may know')) {
                                    return false;
                                }
                            }
                            return true;
                        }"""
                    )
                )
            except Exception:
                return False

        # 1) Check if already following
        for sel in (
            "main button[aria-label^='Unfollow' i]",
            "main button:has-text('Following')",
            "main [role='button']:has-text('Following')",
        ):
            group = self._page.locator(sel)
            try:
                for idx in range(min(group.count(), 4)):
                    loc = group.nth(idx)
                    if not loc.is_visible(timeout=150) or not _is_main_top_action(loc):
                        continue
                    txt = (loc.inner_text(timeout=150) or "").strip().lower()
                    aria = (loc.get_attribute("aria-label") or "").strip().lower()
                    if txt == "following" or aria.startswith("unfollow"):
                        return {"status": "already_following", "details": "Already following on LinkedIn.", "profile_url": url}
            except Exception:
                continue

        # 2) Direct Follow button in <main> top card
        first_token = (expected_name or "").strip().split()[0].lower() if expected_name else ""

        def _matches_target_aria(aria: str) -> bool:
            if not aria or not first_token or len(first_token) < 2:
                return True
            low = aria.lower()
            if not low.startswith("follow"):
                return True
            return first_token in low

        follow_btn = None
        for sel in (
            "main section button[aria-label^='Follow ' i]",
            "main section button:has-text('Follow')",
            "main button[aria-label^='Follow ' i]",
            "main button:has-text('Follow')",
        ):
            group = self._page.locator(sel)
            try:
                for idx in range(min(group.count(), 6)):
                    loc = group.nth(idx)
                    if not loc.is_visible(timeout=150) or not _is_main_top_action(loc):
                        continue
                    txt = (loc.inner_text(timeout=150) or "").strip().lower()
                    aria = (loc.get_attribute("aria-label") or "").strip()
                    if txt == "following":
                        return {"status": "already_following", "details": "Already following on LinkedIn.", "profile_url": url}
                    if (txt == "follow" or aria.lower().startswith("follow ")) and _matches_target_aria(aria):
                        follow_btn = loc
                        break
            except Exception:
                continue
            if follow_btn is not None:
                break

        # 3) Fallback: open "More" dropdown inside <main> top card and look for Follow / Unfollow
        if follow_btn is None:
            more_btn = None
            for sel in ("main button[aria-label='More actions']", "main button[aria-label='More']", "main button:has-text('More')"):
                group = self._page.locator(sel)
                try:
                    for idx in range(min(group.count(), 4)):
                        loc = group.nth(idx)
                        if loc.is_visible(timeout=150) and _is_main_top_action(loc):
                            txt = (loc.inner_text(timeout=150) or "").strip().lower()
                            aria = (loc.get_attribute("aria-label") or "").strip().lower()
                            if txt == "more" or aria in ("more", "more actions"):
                                more_btn = loc
                                break
                except Exception:
                    continue
                if more_btn is not None:
                    break

            if more_btn is not None:
                more_btn.click(timeout=2500)
                time.sleep(0.4)
                for sel in (
                    "div.artdeco-dropdown__content--is-open :text-is('Unfollow')",
                    "div[role='menu'] :text-is('Unfollow')",
                    "div.artdeco-dropdown__content--is-open :text-is('Following')",
                    "div[role='menu'] :text-is('Following')",
                ):
                    loc = self._page.locator(sel).first
                    try:
                        if loc.is_visible(timeout=250):
                            self._page.keyboard.press("Escape")
                            return {"status": "already_following", "details": "Already following on LinkedIn.", "profile_url": url}
                    except Exception:
                        continue
                for sel in (
                    "div.artdeco-dropdown__content--is-open [role='button']:has-text('Follow')",
                    "div.artdeco-dropdown__content--is-open li:has-text('Follow')",
                    "div[role='menu'] [role='menuitem']:has-text('Follow')",
                    "div[role='menu'] button:has-text('Follow')",
                ):
                    loc = self._page.locator(sel).first
                    try:
                        if loc.is_visible(timeout=300):
                            txt = (loc.inner_text(timeout=200) or "").strip().lower()
                            if "unfollow" not in txt and "following" not in txt:
                                follow_btn = loc
                                break
                    except Exception:
                        continue

        if follow_btn is None:
            return {"status": "failed", "details": "Follow button not found on profile.", "profile_url": url}

        follow_btn.click(timeout=3000)
        time.sleep(random.uniform(0.6, 1.1))
        return {"status": "followed", "details": "Followed profile on LinkedIn.", "profile_url": url}


class NetworkInsightsController:
    """Isolated background job controller for Network Insights actions."""

    def __init__(
        self,
        insights_db: NetworkInsightsDB,
        config: AppConfig,
        is_other_runner_busy: Callable[[], bool] | None = None,
        on_profile_updated: Callable[[str], None] | None = None,
        on_follow_updated: Callable[[str, str], None] | None = None,
    ) -> None:
        self.db = insights_db
        self.config = config
        self._on_profile_updated = on_profile_updated
        self._on_follow_updated = on_follow_updated
        self._is_other_runner_busy = is_other_runner_busy or (lambda: False)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self.running = False
        self.action = ""
        self.message = ""
        self.progress = 0
        self.total = 0
        self.last_error = ""
        self.last_summary: dict[str, Any] | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "action": self.action,
                "message": self.message,
                "progress": self.progress,
                "total": self.total,
                "last_error": self.last_error,
                "last_summary": self.last_summary,
            }

    def stop(self) -> None:
        self._stop_event.set()

    def _begin(self, action: str, total: int, message: str) -> None:
        if self._is_other_runner_busy():
            raise RuntimeError("Another Playwright batch is currently running. Stop it first before syncing Network Insights.")
        with self._lock:
            if self.running:
                raise RuntimeError(f"Network Insights job '{self.action}' is already running.")
            self._stop_event.clear()
            self.running = True
            self.action = action
            self.progress = 0
            self.total = total
            self.message = message
            self.last_error = ""
            self.last_summary = None

    def start_sync_stats(self) -> dict[str, Any]:
        self._begin("sync_stats", 1, "Reading followers & connections count from your LinkedIn profile…")

        def _worker() -> None:
            scraper = NetworkInsightsScraper(self.config.resolve_path(self.config.profile_dir), headless=self.config.headless)
            try:
                scraper.start()
                snap = scraper.fetch_profile_stats()
                saved = self.db.save_snapshot(snap)
                with self._lock:
                    self.progress = 1
                    self.last_summary = saved
                    self.message = "Profile counts synced."
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
            finally:
                scraper.close()
                with self._lock:
                    self.running = False

        threading.Thread(target=_worker, daemon=True).start()
        return self.status()

    def start_load_list(self, relation_type: str, max_items: int = 500, max_scrolls: int = 40) -> dict[str, Any]:
        label = "connections" if relation_type == "connection" else "followers"
        self._begin(f"load_{label}", max_items, f"Loading {label} from LinkedIn…")

        def _worker() -> None:
            scraper = NetworkInsightsScraper(self.config.resolve_path(self.config.profile_dir), headless=self.config.headless)
            try:
                scraper.start()

                def _on_prog(ev: dict[str, Any]) -> None:
                    with self._lock:
                        self.progress = ev["found"]
                        self.message = f"Scroll {ev['scroll']}/{ev['max_scrolls']}: found {ev['found']} {label}…"

                if relation_type == "connection":
                    rows, hdr_count = scraper.scrape_connections(max_items, max_scrolls, self._stop_event, _on_prog)
                else:
                    rows, hdr_count = scraper.scrape_followers(max_items, max_scrolls, self._stop_event, _on_prog)

                inserted = 0
                updated = 0
                for row in rows:
                    outcome, _ = self.db.upsert_person(row)
                    if outcome == "inserted":
                        inserted += 1
                    else:
                        updated += 1

                if hdr_count is not None:
                    if relation_type == "connection":
                        self.db.save_snapshot({"connections_count": hdr_count})
                    else:
                        self.db.save_snapshot({"followers_count": hdr_count})

                with self._lock:
                    self.last_summary = {"loaded": len(rows), "inserted": inserted, "updated": updated}
                    self.message = f"Loaded {len(rows)} {label} ({inserted} new, {updated} updated)."
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
            finally:
                scraper.close()
                with self._lock:
                    self.running = False

        threading.Thread(target=_worker, daemon=True).start()
        return self.status()

    def start_enrich_contacts(self, relation: str = "connection", limit: int = 25) -> dict[str, Any]:
        targets = self.db.list_people_needing_enrichment(relation=relation, limit=limit)
        if not targets:
            raise RuntimeError("No unchecked profiles remaining for contact-info loading.")
        self._begin("enrich_contacts", len(targets), f"Fetching contact details for {len(targets)} profile(s)…")

        def _worker() -> None:
            scraper = NetworkInsightsScraper(self.config.resolve_path(self.config.profile_dir), headless=self.config.headless)
            enriched = 0
            with_email = 0
            with_phone = 0
            failed = 0
            try:
                scraper.start()
                for idx, person in enumerate(targets, start=1):
                    if self._stop_event.is_set():
                        break
                    with self._lock:
                        self.message = f"Checking {idx}/{len(targets)}: {person.get('full_name') or person['profile_url']}"
                    try:
                        info = scraper.fetch_person_contact_info(person)
                        self.db.upsert_person(info)
                        if self._on_profile_updated is not None:
                            self._on_profile_updated(person["profile_url"])
                        enriched += 1
                        if info.get("email"):
                            with_email += 1
                        if info.get("phone"):
                            with_phone += 1
                    except _AuthGateError as exc:
                        with self._lock:
                            self.last_error = str(exc)
                        break
                    except Exception as exc:
                        failed += 1
                        self.db.upsert_person(
                            {
                                "profile_url": person["profile_url"],
                                "relation_type": person["relation_type"],
                                "contact_info_loaded": 1,
                                "contact_info_error": str(exc)[:200],
                            }
                        )
                    with self._lock:
                        self.progress = idx
                    if idx < len(targets) and not self._stop_event.is_set():
                        time.sleep(random.uniform(1.5, 3.0))

                with self._lock:
                    self.last_summary = {
                        "checked": enriched,
                        "with_email": with_email,
                        "with_phone": with_phone,
                        "failed": failed,
                    }
                    self.message = (
                        f"Checked {enriched} profile(s): {with_email} email(s), {with_phone} phone(s), {failed} error(s)."
                    )
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
            finally:
                scraper.close()
                with self._lock:
                    self.running = False

        threading.Thread(target=_worker, daemon=True).start()
        return self.status()

    def fetch_single_person(self, person_id: int) -> dict[str, Any]:
        """Synchronously fetch full profile + Contact Info overlay for a single record."""
        person = self.db.get_person(person_id)
        if person is None:
            raise ValueError("Record not found.")
        if self._is_other_runner_busy():
            raise RuntimeError("Another Playwright batch is currently running. Stop it first.")
        with self._lock:
            if self.running:
                raise RuntimeError("A Network Insights sync is already running.")
            self.running = True
            self.action = "enrich_single"
            self.progress = 0
            self.total = 1
            self.message = f"Fetching contact details for {person.get('full_name') or person['profile_url']}…"
            self.last_error = ""

        scraper = NetworkInsightsScraper(self.config.resolve_path(self.config.profile_dir), headless=self.config.headless)
        try:
            scraper.start()
            info = scraper.fetch_person_contact_info(person)
            self.db.upsert_person(info)
            if self._on_profile_updated is not None:
                self._on_profile_updated(person["profile_url"])
            updated = self.db.get_person(person_id)
            with self._lock:
                self.progress = 1
                self.message = f"Updated {updated.get('full_name') if updated else 'profile'}."
            return updated or person
        except Exception as exc:
            self.db.upsert_person(
                {
                    "profile_url": person["profile_url"],
                    "relation_type": person["relation_type"],
                    "contact_info_loaded": 1,
                    "contact_info_error": str(exc)[:200],
                }
            )
            with self._lock:
                self.last_error = str(exc)
            raise
        finally:
            scraper.close()
            with self._lock:
                self.running = False

    def follow_single_profile(self, profile_url: str, full_name: str = "") -> dict[str, Any]:
        """Follow a single LinkedIn profile and propagate follow_status across databases."""
        url = normalize_linkedin_url(profile_url)
        if self._is_other_runner_busy():
            raise RuntimeError("Another Playwright batch is currently running. Stop it first.")
        with self._lock:
            if self.running:
                raise RuntimeError("Another Network Insights action is already running.")
            self.running = True
            self.action = "follow_single"
            self.progress = 0
            self.total = 1
            self.message = f"Following {full_name or url}…"
            self.last_error = ""

        scraper = NetworkInsightsScraper(self.config.resolve_path(self.config.profile_dir), headless=self.config.headless)
        try:
            scraper.start()
            res = scraper.follow_profile(url, expected_name=full_name)
            st = res["status"]
            self.db.set_follow_by_url(url, st)
            if self._on_follow_updated is not None:
                self._on_follow_updated(url, st)
            with self._lock:
                self.progress = 1
                self.message = res["details"]
            return res
        except Exception as exc:
            with self._lock:
                self.last_error = str(exc)
            raise
        finally:
            scraper.close()
            with self._lock:
                self.running = False

    def start_batch_follow(self, targets: list[dict[str, str]]) -> dict[str, Any]:
        """Follow a list of profiles in the background with short randomized delays."""
        clean_targets = []
        seen = set()
        for t in targets:
            try:
                u = normalize_linkedin_url(t.get("profile_url"))
            except ValueError:
                continue
            if u not in seen:
                seen.add(u)
                clean_targets.append({"profile_url": u, "full_name": str(t.get("full_name") or "").strip()})
        if not clean_targets:
            raise ValueError("No valid unfollowed profiles to follow.")

        self._begin("batch_follow", len(clean_targets), f"Following {len(clean_targets)} profile(s)…")

        def _worker() -> None:
            scraper = NetworkInsightsScraper(self.config.resolve_path(self.config.profile_dir), headless=self.config.headless)
            followed = 0
            already = 0
            failed = 0
            try:
                scraper.start()
                for idx, tgt in enumerate(clean_targets, start=1):
                    if self._stop_event.is_set():
                        break
                    with self._lock:
                        self.message = f"Following {idx}/{len(clean_targets)}: {tgt['full_name'] or tgt['profile_url']}"
                    try:
                        res = scraper.follow_profile(tgt["profile_url"], expected_name=tgt["full_name"])
                        st = res["status"]
                        self.db.set_follow_by_url(tgt["profile_url"], st)
                        if self._on_follow_updated is not None:
                            self._on_follow_updated(tgt["profile_url"], st)
                        if st == "followed":
                            followed += 1
                        elif st == "already_following":
                            already += 1
                        else:
                            failed += 1
                    except _AuthGateError as exc:
                        with self._lock:
                            self.last_error = str(exc)
                        break
                    except Exception:
                        failed += 1
                        self.db.set_follow_by_url(tgt["profile_url"], "failed")
                        if self._on_follow_updated is not None:
                            self._on_follow_updated(tgt["profile_url"], "failed")
                    with self._lock:
                        self.progress = idx
                    if idx < len(clean_targets) and not self._stop_event.is_set():
                        time.sleep(random.uniform(4.0, 9.0))

                with self._lock:
                    self.last_summary = {"followed": followed, "already_following": already, "failed": failed}
                    self.message = f"Follow complete: {followed} followed, {already} already following, {failed} failed."
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
            finally:
                scraper.close()
                with self._lock:
                    self.running = False

        threading.Thread(target=_worker, daemon=True).start()
        return self.status()

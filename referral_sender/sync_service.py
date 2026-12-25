"""Bidirectional non-destructive sync between Network Contacts and Outreach/Requests DBs."""

from __future__ import annotations

import json
from typing import Any

from .database import Database, utc_now_iso
from .network_insights import NetworkInsightsDB

EXTRA_KEYS_FROM_NETWORK = ("location", "phone", "website", "address", "birthday", "twitter")


def _load_extra_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def sync_single_profile(db: Database, insights_db: NetworkInsightsDB, profile_url: str) -> dict[str, int]:
    """Sync one profile's enriched details, flags, and follow status across both databases."""
    return sync_databases(
        db,
        insights_db,
        include_new_to_outreach=False,
        include_outreach_to_network=False,
        only_url=profile_url,
    )


def sync_databases(
    db: Database,
    insights_db: NetworkInsightsDB,
    include_new_to_outreach: bool = False,
    include_outreach_to_network: bool = True,
    only_url: str | None = None,
) -> dict[str, Any]:
    """Synchronize profile info, contact details, flags, and follow state across both SQLite DBs.

    Guarantees:
    - Never overwrites non-empty fields with empty strings.
    - Never resets/overwrites 'sent' message status.
    - Merges location/phone/website/etc. into contacts.extra_json so they work as message placeholders.
    """
    now = utc_now_iso()
    summary: dict[str, Any] = {
        "outreach_updated": 0,
        "outreach_added": 0,
        "network_updated": 0,
        "network_added": 0,
        "requests_updated": 0,
        "accepted_detected": 0,
        "referrals_synced": 0,
        "flags_mirrored": 0,
        "follows_mirrored": 0,
    }

    # 1) Load snapshots by normalized profile_url
    where_url = "WHERE profile_url = ?" if only_url else ""
    url_params = (only_url,) if only_url else ()

    net_rows = insights_db._conn.execute(
        f"SELECT * FROM network_people {where_url} ORDER BY CASE relation_type WHEN 'connection' THEN 0 ELSE 1 END, id ASC",
        url_params,
    ).fetchall()
    net_by_url: dict[str, dict[str, Any]] = {}
    for row in net_rows:
        d = dict(row)
        u = d["profile_url"]
        if u not in net_by_url:
            net_by_url[u] = d
        else:
            # Merge richer fields across connection/follower duplicate of same person
            base = net_by_url[u]
            for k in ("full_name", "first_name", "last_name", "designation", "company", "location", "connected_on", "email", "phone", "website", "address", "birthday", "twitter", "flag_reason"):
                if not base.get(k) and d.get(k):
                    base[k] = d[k]
            if d.get("is_flagged") and not base.get("is_flagged"):
                base["is_flagged"] = 1
            if d.get("follow_status") in ("followed", "already_following") and base.get("follow_status") not in ("followed", "already_following"):
                base["follow_status"] = d["follow_status"]
                base["followed_at"] = d.get("followed_at")

    contact_rows = db._conn.execute(f"SELECT * FROM contacts {where_url}", url_params).fetchall()
    contacts_by_url: dict[str, dict[str, Any]] = {r["profile_url"]: dict(r) for r in contact_rows}

    req_rows = db._conn.execute(f"SELECT * FROM connection_requests {where_url}", url_params).fetchall()
    reqs_by_url: dict[str, dict[str, Any]] = {r["profile_url"]: dict(r) for r in req_rows}

    all_urls = set(net_by_url) | set(contacts_by_url) | set(reqs_by_url)

    for url in all_urls:
        net = net_by_url.get(url)
        ct = contacts_by_url.get(url)
        rq = reqs_by_url.get(url)

        # Resolve shared flag & follow state across all three records
        any_flagged = bool(
            (net and net.get("is_flagged"))
            or (ct and ct.get("is_flagged"))
            or (rq and rq.get("is_flagged"))
        )
        shared_reason = (
            (ct and ct.get("flag_reason"))
            or (rq and rq.get("flag_reason"))
            or (net and net.get("flag_reason"))
            or ""
        ) if any_flagged else ""

        shared_follow = "none"
        shared_followed_at = None
        for rec in (net, ct, rq):
            if rec and rec.get("follow_status") in ("followed", "already_following"):
                shared_follow = rec["follow_status"]
                shared_followed_at = rec.get("followed_at") or shared_followed_at
                break

        # 2) Enrich existing Outreach contact from Network Contacts
        if ct and net:
            extra = _load_extra_dict(ct.get("extra_json"))
            extra_changed = False
            for ek in EXTRA_KEYS_FROM_NETWORK:
                nv = str(net.get(ek) or "").strip()
                if nv and extra.get(ek) != nv:
                    extra[ek] = nv
                    extra_changed = True

            updates: dict[str, Any] = {}
            for src_key, dst_key in (
                ("full_name", "full_name"),
                ("first_name", "first_name"),
                ("last_name", "last_name"),
                ("company", "company"),
                ("designation", "position"),
                ("email", "email"),
                ("connected_on", "connected_on"),
            ):
                nv = str(net.get(src_key) or "").strip()
                if nv and not str(ct.get(dst_key) or "").strip():
                    updates[dst_key] = nv

            if extra_changed:
                updates["extra_json"] = json.dumps(extra, ensure_ascii=False)
            if any_flagged and (not ct.get("is_flagged") or (shared_reason and not ct.get("flag_reason"))):
                updates["is_flagged"] = 1
                updates["flag_reason"] = shared_reason
                summary["flags_mirrored"] += 1
            if shared_follow != "none" and ct.get("follow_status") != shared_follow:
                updates["follow_status"] = shared_follow
                updates["followed_at"] = shared_followed_at or now
                summary["follows_mirrored"] += 1

            if updates:
                db.update_contact(ct["id"], updates)
                summary["outreach_updated"] += 1
                ct.update(updates)

        elif net and not ct and include_new_to_outreach and net.get("relation_type") == "connection":
            extra = {"source": "network_sync"}
            for ek in EXTRA_KEYS_FROM_NETWORK:
                nv = str(net.get(ek) or "").strip()
                if nv:
                    extra[ek] = nv
            outcome, cid = db.upsert_contact(
                {
                    "profile_url": url,
                    "first_name": net.get("first_name", ""),
                    "last_name": net.get("last_name", ""),
                    "full_name": net.get("full_name", ""),
                    "company": net.get("company", ""),
                    "position": net.get("designation", ""),
                    "email": net.get("email", ""),
                    "connected_on": net.get("connected_on", ""),
                    "extra_json": json.dumps(extra, ensure_ascii=False),
                },
                overwrite_sent=False,
            )
            if outcome == "inserted":
                summary["outreach_added"] += 1
            if any_flagged or shared_follow != "none":
                db.update_contact(
                    cid,
                    {
                        "is_flagged": 1 if any_flagged else 0,
                        "flag_reason": shared_reason,
                        "follow_status": shared_follow,
                        "followed_at": shared_followed_at or (now if shared_follow != "none" else None),
                    },
                )
            ct = db.get_contact(cid)

        # 3) Enrich / add Network Contacts from Outreach Queue
        if ct and net:
            extra = _load_extra_dict(ct.get("extra_json"))
            needs_net_update = False
            patch: dict[str, Any] = {
                "profile_url": url,
                "relation_type": net["relation_type"],
            }
            for src_key, dst_key in (
                ("full_name", "full_name"),
                ("first_name", "first_name"),
                ("last_name", "last_name"),
                ("company", "company"),
                ("position", "designation"),
                ("email", "email"),
                ("connected_on", "connected_on"),
            ):
                cv = str(ct.get(src_key) or "").strip()
                if cv and not str(net.get(dst_key) or "").strip():
                    patch[dst_key] = cv
                    needs_net_update = True
            for ek in EXTRA_KEYS_FROM_NETWORK:
                ev = str(extra.get(ek) or "").strip()
                if ev and not str(net.get(ek) or "").strip():
                    patch[ek] = ev
                    needs_net_update = True
            if needs_net_update:
                insights_db.upsert_person(patch)
                summary["network_updated"] += 1
            if any_flagged and (not net.get("is_flagged") or (shared_reason and not net.get("flag_reason"))):
                insights_db.set_flag_by_url(url, True, shared_reason)
                summary["flags_mirrored"] += 1
            if shared_follow != "none" and net.get("follow_status") != shared_follow:
                insights_db.set_follow_by_url(url, shared_follow, shared_followed_at or now)
                summary["follows_mirrored"] += 1

        elif ct and not net and include_outreach_to_network:
            extra = _load_extra_dict(ct.get("extra_json"))
            outcome, _ = insights_db.upsert_person(
                {
                    "profile_url": url,
                    "relation_type": "connection",
                    "first_name": ct.get("first_name", ""),
                    "last_name": ct.get("last_name", ""),
                    "full_name": ct.get("full_name", ""),
                    "designation": ct.get("position", ""),
                    "company": ct.get("company", ""),
                    "location": extra.get("location", ""),
                    "connected_on": ct.get("connected_on", ""),
                    "email": ct.get("email", ""),
                    "phone": extra.get("phone", ""),
                    "website": extra.get("website", ""),
                }
            )
            if outcome == "inserted":
                summary["network_added"] += 1
            if any_flagged:
                insights_db.set_flag_by_url(url, True, shared_reason)
            if shared_follow != "none":
                insights_db.set_follow_by_url(url, shared_follow, shared_followed_at or now)

        # 4) Sync Connection Requests record (info, accepted detection, flags, follow)
        if rq:
            rq_updates: dict[str, Any] = {}
            donor = net or ct
            if donor:
                for dst_key, src_opts in (
                    ("full_name", ("full_name",)),
                    ("first_name", ("first_name",)),
                    ("last_name", ("last_name",)),
                    ("company", ("company",)),
                    ("position", ("designation", "position")),
                ):
                    if not str(rq.get(dst_key) or "").strip():
                        for sk in src_opts:
                            val = str((net or {}).get(sk) or (ct or {}).get(sk) or "").strip()
                            if val:
                                rq_updates[dst_key] = val
                                break

            is_now_connection = bool(
                ct is not None or (net is not None and net.get("relation_type") == "connection")
            )
            if rq.get("status") in ("sent", "already_pending") and is_now_connection:
                rq_updates["status"] = "accepted"
                rq_updates["accepted_at"] = rq.get("accepted_at") or now
                summary["accepted_detected"] += 1

            if any_flagged and (not rq.get("is_flagged") or (shared_reason and not rq.get("flag_reason"))):
                rq_updates["is_flagged"] = 1
                rq_updates["flag_reason"] = shared_reason
                summary["flags_mirrored"] += 1
            if shared_follow != "none" and rq.get("follow_status") != shared_follow:
                rq_updates["follow_status"] = shared_follow
                rq_updates["followed_at"] = shared_followed_at or now
                summary["follows_mirrored"] += 1

            if rq_updates:
                db.update_connection_request(rq["id"], rq_updates)
                summary["requests_updated"] += 1

    # Sync referral DM statuses into connection_requests
    if not only_url:
        ref_sync = db.sync_connection_analytics(detect_accepted_from_contacts=False)
        summary["referrals_synced"] = ref_sync.get("referrals_synced", 0)

    return summary

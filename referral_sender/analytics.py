"""Centralized analytics and strategic insights across all referral & network databases."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import AppConfig
from .database import Database
from .network_insights import NetworkInsightsDB


def _top_performer(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick highest-converting item among items with sent_count > 0 (tie-break by volume)."""
    eligible = [x for x in items if int(x.get("sent_count") or 0) > 0]
    if not eligible:
        return None
    best = max(eligible, key=lambda x: (float(x.get("success_rate") or 0.0), int(x.get("sent_count") or 0)))
    return {
        "id": best["id"],
        "name": best["name"],
        "sent_count": int(best.get("sent_count") or 0),
        "success_count": int(best.get("success_count") or 0),
        "success_rate": float(best.get("success_rate") or 0.0),
    }


def _pct(num: int | float, denom: int | float) -> float:
    return round((num / denom) * 100, 1) if denom > 0 else 0.0


def build_dashboard_analytics(
    db: Database,
    insights_db: NetworkInsightsDB,
    config: AppConfig,
    days: int = 14,
) -> dict[str, Any]:
    """Compute unified metrics, leaderboards, overlap health, and strategy insights."""
    outreach_stats = db.get_stats()
    conn_analytics = db.get_connection_analytics(daily_limit=config.connection_daily_limit, days=days)
    net_stats = insights_db.get_stats()
    rec_stats = db.get_recruiter_stats()

    templates = db.list_templates()
    templates_sorted = sorted(
        templates,
        key=lambda t: (float(t.get("success_rate") or 0.0), int(t.get("sent_count") or 0), int(t.get("is_active") or 0)),
        reverse=True,
    )
    resumes = db.list_resumes()
    resumes_sorted = sorted(
        resumes,
        key=lambda r: (float(r.get("success_rate") or 0.0), int(r.get("sent_count") or 0), int(r.get("is_default") or 0)),
        reverse=True,
    )

    best_template = _top_performer(templates_sorted)
    best_resume = _top_performer(resumes_sorted)

    # Deduplicated cross-DB profile sets (overlap, flags, top companies)
    ct_rows = db._conn.execute(
        "SELECT profile_url, company, status, is_flagged, flag_reason, follow_status, sent_at FROM contacts"
    ).fetchall()
    rq_rows = db._conn.execute(
        "SELECT profile_url, company, status, is_flagged, flag_reason, follow_status, sent_at, accepted_at FROM connection_requests"
    ).fetchall()
    np_rows = insights_db._conn.execute(
        "SELECT profile_url, relation_type, company, email, phone, is_flagged, flag_reason, follow_status, contact_info_loaded FROM network_people"
    ).fetchall()

    outreach_urls = {r["profile_url"] for r in ct_rows}
    net_conn_urls = {r["profile_url"] for r in np_rows if r["relation_type"] == "connection"}
    in_both = len(outreach_urls & net_conn_urls)
    only_outreach = len(outreach_urls - net_conn_urls)
    only_network = len(net_conn_urls - outreach_urls)

    # Deduplicated flag breakdown across all 3 tables
    flagged_by_url: dict[str, str] = {}
    followed_urls: set[str] = set()
    company_people: dict[str, set[str]] = defaultdict(set)
    company_sent: dict[str, set[str]] = defaultdict(set)
    company_display: dict[str, str] = {}

    def _register_company(raw_name: str, url: str, sent: bool = False) -> None:
        cleaned = " ".join(str(raw_name or "").split()).strip()
        if not cleaned or len(cleaned) < 2:
            return
        key = cleaned.lower()
        if key not in company_display:
            company_display[key] = cleaned
        company_people[key].add(url)
        if sent:
            company_sent[key].add(url)

    for r in ct_rows:
        u = r["profile_url"]
        if r["is_flagged"]:
            flagged_by_url[u] = (r["flag_reason"] or "").strip() or "Unlabeled"
        if r["follow_status"] in ("followed", "already_following"):
            followed_urls.add(u)
        _register_company(r["company"], u, sent=(r["status"] == "sent"))

    for r in rq_rows:
        u = r["profile_url"]
        if r["is_flagged"] and (u not in flagged_by_url or flagged_by_url[u] == "Unlabeled"):
            flagged_by_url[u] = (r["flag_reason"] or "").strip() or flagged_by_url.get(u, "Unlabeled")
        if r["follow_status"] in ("followed", "already_following"):
            followed_urls.add(u)
        _register_company(r["company"], u, sent=False)

    for r in np_rows:
        u = r["profile_url"]
        if r["is_flagged"] and (u not in flagged_by_url or flagged_by_url[u] == "Unlabeled"):
            flagged_by_url[u] = (r["flag_reason"] or "").strip() or flagged_by_url.get(u, "Unlabeled")
        if r["follow_status"] in ("followed", "already_following"):
            followed_urls.add(u)
        _register_company(r["company"], u, sent=False)

    flag_counter = Counter(flagged_by_url.values())
    flag_breakdown = [
        {"reason": reason, "count": count}
        for reason, count in flag_counter.most_common(12)
    ]

    top_companies = []
    for key, urls in sorted(company_people.items(), key=lambda kv: (-len(kv[1]), -len(company_sent[kv[0]]), kv[0]))[:10]:
        total_co = len(urls)
        sent_co = len(company_sent[key])
        top_companies.append(
            {
                "company": company_display[key],
                "contacts": total_co,
                "referrals_sent": sent_co,
                "coverage_pct": _pct(sent_co, total_co),
            }
        )

    # Combined multi-channel daily activity series (UTC)
    today = datetime.now(timezone.utc).date()
    day_buckets: dict[str, dict[str, Any]] = {}
    for offset in range(days - 1, -1, -1):
        d = today - timedelta(days=offset)
        key = d.strftime("%Y-%m-%d")
        day_buckets[key] = {
            "date": key,
            "label": d.strftime("%b %d"),
            "referrals_sent": 0,
            "invites_sent": 0,
            "accepted": 0,
            "recruiter_sent": 0,
        }

    for r in ct_rows:
        if r["sent_at"]:
            k = str(r["sent_at"])[:10]
            if k in day_buckets:
                day_buckets[k]["referrals_sent"] += 1

    for r in rq_rows:
        if r["sent_at"]:
            k = str(r["sent_at"])[:10]
            if k in day_buckets:
                day_buckets[k]["invites_sent"] += 1
        if r["accepted_at"]:
            k = str(r["accepted_at"])[:10]
            if k in day_buckets:
                day_buckets[k]["accepted"] += 1

    rec_log_rows = db._conn.execute(
        "SELECT created_at FROM send_logs WHERE mode = 'recruiter' AND status = 'sent'"
    ).fetchall()
    for r in rec_log_rows:
        k = str(r["created_at"])[:10]
        if k in day_buckets:
            day_buckets[k]["recruiter_sent"] += 1

    daily_series = list(day_buckets.values())
    for row in daily_series:
        row["total_actions"] = row["referrals_sent"] + row["invites_sent"] + row["recruiter_sent"]

    # Recruiter response metrics
    rec_contacted_plus = (
        rec_stats["contacted"]
        + rec_stats["follow_up"]
        + rec_stats["replied"]
        + rec_stats["interviewing"]
        + rec_stats["offer"]
    )
    rec_positive = rec_stats["replied"] + rec_stats["interviewing"] + rec_stats["offer"]
    rec_response_rate = _pct(rec_positive, rec_contacted_plus)

    # Profile snapshot totals
    snap = net_stats.get("snapshot") or {}
    followers_total = snap.get("followers_count") if snap.get("followers_count") is not None else net_stats["loaded_followers"]
    connections_total = snap.get("connections_count") if snap.get("connections_count") is not None else net_stats["loaded_connections"]

    # Overall quotas
    ref_limit = config.daily_limit
    conn_limit = config.connection_daily_limit
    ref_remaining = max(0, ref_limit - outreach_stats["sent_today"]) if ref_limit > 0 else None
    conn_remaining = max(0, conn_limit - conn_analytics["sent_today"]) if conn_limit > 0 else None

    # Auto-generated strategic recommendations from live data
    insights: list[dict[str, str]] = []

    if conn_analytics["ready_for_referral"] > 0:
        insights.append(
            {
                "priority": "high",
                "title": f"{conn_analytics['ready_for_referral']} accepted connection(s) ready for referral DMs",
                "detail": "Queue them in Connection Requests so you message warm new connections right away.",
                "action_label": "Go to Connection Requests",
                "action_tab": "connect",
            }
        )

    if only_outreach > 0:
        insights.append(
            {
                "priority": "medium",
                "title": f"{only_outreach:,} Outreach contact(s) not synced to My Network & Contacts",
                "detail": "Click Sync Data to unify your imported CSV with Network Contacts for enrichment and unified filtering.",
                "action_label": "Sync Data Now",
                "action_type": "sync",
            }
        )

    if outreach_stats["failed"] > 0 or conn_analytics["failed"] > 0:
        insights.append(
            {
                "priority": "high",
                "title": f"{outreach_stats['failed']} failed DM(s) & {conn_analytics['failed']} failed invite(s)",
                "detail": "Review error notes and reset failed items to recover missed opportunities.",
                "action_label": "Review Queue",
                "action_tab": "queue" if outreach_stats["failed"] > 0 else "connect",
            }
        )

    pending_followups = rec_stats["contacted"] + rec_stats["follow_up"]
    if pending_followups > 0:
        insights.append(
            {
                "priority": "medium",
                "title": f"{pending_followups} recruiter(s) awaiting reply or follow-up",
                "detail": "Send a concise follow-up template to recruiters who haven't replied yet.",
                "action_label": "Open Recruiters",
                "action_tab": "library",
            }
        )

    if best_template and best_template["sent_count"] >= 3:
        insights.append(
            {
                "priority": "positive",
                "title": f"Top template: {best_template['name']} ({best_template['success_rate']}%)",
                "detail": f"{best_template['success_count']} success out of {best_template['sent_count']} sends — double down on this messaging style.",
                "action_label": "Open Templates",
                "action_tab": "draft",
            }
        )

    if best_resume and best_resume["sent_count"] >= 3:
        insights.append(
            {
                "priority": "positive",
                "title": f"Top resume: {best_resume['name']} ({best_resume['success_rate']}%)",
                "detail": f"{best_resume['success_count']} shortlist/reply out of {best_resume['sent_count']} sends — consider setting this as your default.",
                "action_label": "Open Resumes",
                "action_tab": "library",
            }
        )

    if net_stats["with_email"] > 0:
        insights.append(
            {
                "priority": "info",
                "title": f"{net_stats['with_email']} contact email(s) unlocked",
                "detail": "Pair these with your highest-converting resume & email draft for direct HR/referral outreach.",
                "action_label": "View Network Emails",
                "action_tab": "network",
            }
        )

    if not resumes or rec_stats["total"] == 0:
        insights.append(
            {
                "priority": "info",
                "title": "Finish setting up resume & recruiter tracking",
                "detail": "Add your resume variants and HR contacts in Resumes & Recruiters so success rates track automatically.",
                "action_label": "Set Up Library",
                "action_tab": "library",
            }
        )

    if ref_remaining is not None and ref_remaining > 0 and outreach_stats["pending"] > 0:
        insights.append(
            {
                "priority": "info",
                "title": f"{ref_remaining} referral DM quota slot(s) remaining today",
                "detail": f"{outreach_stats['pending']:,} pending contact(s) are queued and ready when you are.",
                "action_label": "Open Outreach Queue",
                "action_tab": "queue",
            }
        )

    if not insights:
        insights.append(
            {
                "priority": "positive",
                "title": "Everything is synced and on track",
                "detail": "Keep logging replies and recruiter outcomes to sharpen your template and resume conversion stats.",
                "action_label": "View Activity Log",
                "action_tab": "logs",
            }
        )

    # Unified pipeline funnel
    funnel = [
        {"label": "Total Unique Connections", "count": len(outreach_urls | net_conn_urls), "pct": 100.0, "color": "fill-blue"},
        {"label": "Contact Info Checked", "count": net_stats["contact_info_loaded"], "pct": _pct(net_stats["contact_info_loaded"], max(1, net_stats["unique_people"])), "color": "fill-teal"},
        {"label": "Unique Flagged Leads", "count": len(flagged_by_url), "pct": _pct(len(flagged_by_url), max(1, len(outreach_urls | net_conn_urls))), "color": "fill-amber"},
        {"label": "Referral DMs Sent", "count": outreach_stats["sent"], "pct": _pct(outreach_stats["sent"], max(1, outreach_stats["total"])), "color": "fill-green"},
        {"label": "New Invites Accepted", "count": conn_analytics["accepted"], "pct": conn_analytics["acceptance_rate"], "color": "fill-green"},
        {"label": "Recruiters Replied / Active", "count": rec_positive, "pct": rec_response_rate, "color": "fill-blue"},
    ]

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "kpis": {
            "outreach_sent": outreach_stats["sent"],
            "outreach_total": outreach_stats["total"],
            "outreach_pending": outreach_stats["pending"],
            "outreach_failed": outreach_stats["failed"],
            "outreach_sent_today": outreach_stats["sent_today"],
            "outreach_daily_limit": ref_limit,
            "outreach_remaining_today": ref_remaining,
            "invites_sent": conn_analytics["total_invited"],
            "invites_accepted": conn_analytics["accepted"],
            "acceptance_rate": conn_analytics["acceptance_rate"],
            "invites_sent_today": conn_analytics["sent_today"],
            "invites_daily_limit": conn_limit,
            "invites_remaining_today": conn_remaining,
            "ready_for_referral": conn_analytics["ready_for_referral"],
            "followers_total": followers_total,
            "connections_total": connections_total,
            "loaded_connections": net_stats["loaded_connections"],
            "loaded_followers": net_stats["loaded_followers"],
            "with_email": net_stats["with_email"],
            "with_phone": net_stats["with_phone"],
            "contact_info_loaded": net_stats["contact_info_loaded"],
            "recruiters_total": rec_stats["total"],
            "recruiters_contacted_plus": rec_contacted_plus,
            "recruiters_positive": rec_positive,
            "recruiter_response_rate": rec_response_rate,
            "unique_flagged": len(flagged_by_url),
            "unique_followed": len(followed_urls),
            "best_template": best_template,
            "best_resume": best_resume,
        },
        "sync_health": {
            "outreach_count": len(outreach_urls),
            "network_connections_count": len(net_conn_urls),
            "in_both": in_both,
            "only_in_outreach": only_outreach,
            "only_in_network": only_network,
            "last_network_sync": snap.get("synced_at") or "",
            "profile_name": snap.get("full_name") or "",
        },
        "funnel": funnel,
        "daily_series": daily_series,
        "template_leaderboard": templates_sorted[:10],
        "resume_leaderboard": resumes_sorted[:10],
        "recruiter_stats": rec_stats,
        "flag_breakdown": flag_breakdown,
        "top_companies": top_companies,
        "insights": insights,
    }

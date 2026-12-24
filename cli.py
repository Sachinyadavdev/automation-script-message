"""Command-line interface for LinkedIn Job Referral Outreach."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from referral_sender.config import VALID_MODES, load_config, save_config
from referral_sender.database import Database
from referral_sender.importer import import_file
from referral_sender.runner import OutreachRunner
from referral_sender.senders.playwright_sender import open_login_session
from referral_sender.templating import extract_placeholders, resolve_message_for_contact


def _cli_confirm(contact: dict, message: str) -> str:
    print("\n" + "=" * 68)
    print(f"To:      {contact['full_name']}  ({contact['position']} @ {contact['company']})")
    print(f"Profile: {contact['profile_url']}")
    print("-" * 68)
    print(message)
    print("=" * 68)
    while True:
        choice = input("Action? [y] Send/Mark Sent  [d] Draft  [s] Skip  [q] Quit > ").strip().lower()
        if choice in ("y", "yes", "sent", "s_end"):
            return "send"
        if choice in ("d", "draft"):
            return "draft"
        if choice in ("s", "skip", ""):
            return "skip"
        if choice in ("q", "quit"):
            return "quit"
        print("Please enter y, d, s, or q.")


def _cli_event(event: dict) -> None:
    etype = event.get("type")
    if etype == "start":
        print(f"Starting batch in '{event['mode']}' mode ({event['total']} contacts)...")
    elif etype == "contact_result":
        tag = event["status"].upper()
        print(f"[{tag:7s}] {event['name']} ({event['source']}) — {event['details']}")
    elif etype == "delay":
        print(f"Waiting {event['seconds']}s before next contact...")
    elif etype in ("limit", "error"):
        print(f"[STOP] {event['message']}")
    elif etype == "done":
        s = event["summary"]
        print(
            f"\nDone ({s['mode']}): processed={s['processed']} sent={s['sent']} "
            f"drafted={s['drafted']} previewed={s['previewed']} "
            f"skipped={s['skipped']} failed={s['failed']}"
        )
        if s.get("stopped_reason"):
            print(f"Reason: {s['stopped_reason']}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli.py",
        description="Send personalized job referral messages to your LinkedIn connections.",
    )
    parser.add_argument("--config", help="Path to config JSON file (default: config.json)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Initialize config.json and SQLite database")

    p_import = sub.add_parser("import", help="Import contacts from CSV or XLSX")
    p_import.add_argument("file", help="Path to LinkedIn Connections.csv or custom CSV/XLSX")
    p_import.add_argument("--overwrite-sent", action="store_true", help="Update rows even if already sent")

    p_tpl = sub.add_parser("template", help="View or update the personalized message draft")
    p_tpl.add_argument("--file", help="Load template text from a .txt file")
    p_tpl.add_argument("--name", default="Default Referral Draft", help="Template name")

    p_preview = sub.add_parser("preview", help="Preview rendered personalized messages")
    p_preview.add_argument("--limit", type=int, default=5, help="Number of contacts to preview")

    p_run = sub.add_parser("run", help="Run outreach batch")
    p_run.add_argument("--mode", choices=VALID_MODES, help="Override configured mode")
    p_run.add_argument("--limit", type=int, help="Max contacts to process in this run")
    p_run.add_argument("--daily-limit", type=int, help="Override daily send cap")
    p_run.add_argument("--draft-only", action="store_true", help="Type into composer without sending")
    p_run.add_argument("--auto-send", action="store_true", help="Skip per-message confirmation prompt")
    p_run.add_argument("--headless", action="store_true", help="Run Playwright headless")

    sub.add_parser("status", help="Show campaign summary stats")

    p_reset = sub.add_parser("reset", help="Reset contact statuses back to pending")
    p_reset.add_argument("--from-status", default="failed", choices=["failed", "skipped", "drafted", "all_non_sent"])

    p_export = sub.add_parser("export", help="Export outreach tracking report to CSV")
    p_export.add_argument("output", nargs="?", default="data/referral_report.csv", help="Output CSV path")

    sub.add_parser("login", help="Open Chromium window to log into LinkedIn once and save session")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    config = load_config(args.config)
    db = Database(config.resolve_path(config.db_path))

    try:
        if args.command == "init":
            cfg_path = save_config(config, args.config)
            print(f"Initialized config at {cfg_path}")
            print(f"Initialized database at {config.resolve_path(config.db_path)}")
            return 0

        if args.command == "import":
            summary = import_file(db, args.file, overwrite_sent=args.overwrite_sent)
            print(
                f"Imported {summary.inserted} new, updated {summary.updated}, "
                f"skipped {summary.skipped_sent} already sent, "
                f"{summary.skipped_duplicate_in_file} duplicates, {summary.skipped_invalid} invalid."
            )
            for err in summary.errors[:10]:
                print(f"  - {err}")
            return 0

        if args.command == "template":
            if args.file:
                body = Path(args.file).read_text(encoding="utf-8")
                tpl = db.save_template(args.name, body, make_active=True)
                print(f"Saved active template '{tpl['name']}'.")
                print(f"Detected placeholders: {', '.join(extract_placeholders(body)) or '(none)'}")
            else:
                tpl = db.get_active_template()
                if not tpl:
                    print("No template saved yet. Use: python cli.py template --file samples/referral_message.txt")
                else:
                    print(f"Active template: {tpl['name']}\n")
                    print(tpl["body"])
            return 0

        if args.command == "preview":
            tpl = db.get_active_template()
            tpl_body = tpl["body"] if tpl else ""
            contacts = db.list_contacts(status="pending", limit=args.limit)
            if not contacts:
                print("No pending contacts found. Import contacts first with `python cli.py import <file>`.")
                return 0
            for c in contacts:
                res = resolve_message_for_contact(c, tpl_body, prefer_custom_message=config.prefer_custom_message)
                print("=" * 68)
                print(f"{c['full_name']} | {c['company']} | source={res.source}")
                print(f"URL: {c['profile_url']}")
                if res.missing_keys:
                    print(f"WARNING missing fields: {', '.join(res.missing_keys)}")
                print("-" * 68)
                print(res.text)
            print("=" * 68)
            return 0

        if args.command == "run":
            if args.mode:
                config.mode = args.mode
            if args.daily_limit is not None:
                config.daily_limit = args.daily_limit
            if args.draft_only:
                config.draft_only = True
            if args.auto_send:
                config.confirm_before_send = False
            if args.headless:
                config.headless = True
            config.__post_init__()

            runner = OutreachRunner(
                db=db,
                config=config,
                confirm_callback=_cli_confirm,
                event_callback=_cli_event,
            )
            summary = runner.run(limit=args.limit)
            return 1 if summary.failed and not (summary.sent or summary.previewed or summary.drafted) else 0

        if args.command == "status":
            stats = db.get_stats()
            print(
                f"Total: {stats['total']} | Pending: {stats['pending']} | "
                f"Drafted: {stats['drafted']} | Sent: {stats['sent']} | "
                f"Skipped: {stats['skipped']} | Failed: {stats['failed']} | "
                f"Sent today (UTC): {stats['sent_today']}/{config.daily_limit or 'unlimited'}"
            )
            return 0

        if args.command == "reset":
            count = db.reset_statuses(args.from_status)
            print(f"Reset {count} contact(s) back to 'pending'.")
            return 0

        if args.command == "export":
            out = db.export_contacts_csv(args.output)
            print(f"Exported report to {out}")
            return 0

        if args.command == "login":
            open_login_session(config.resolve_path(config.profile_dir))
            print("Saved LinkedIn browser session.")
            return 0

        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())

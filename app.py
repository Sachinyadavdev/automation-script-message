"""Launch the local LinkedIn Referral Outreach web dashboard."""

from __future__ import annotations

import argparse

from referral_sender.config import load_config
from referral_sender.web import run_web_app


def main() -> None:
    parser = argparse.ArgumentParser(description="LinkedIn Job Referral Outreach Web Dashboard")
    parser.add_argument("--host", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, help="Bind port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not automatically open the browser")
    args = parser.parse_args()

    config = load_config()
    if args.host:
        config.host = args.host
    if args.port:
        config.port = args.port

    run_web_app(config, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()

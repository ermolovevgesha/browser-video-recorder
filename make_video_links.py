from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import sys

from dotenv import load_dotenv

from storage.companies import get_companies_for_video_links, set_company_link_token
from storage.connection import init_db


def compute_link_token(company_id: int, secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        str(company_id).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def generate_video_links(
    company_name: str | None = None,
    base_url: str | None = None,
    force: bool = False,
    secret: str | None = None,
) -> list[str]:
    resolved_secret = secret if secret is not None else os.environ.get("VIDEO_LINK_SECRET", "")
    if not resolved_secret:
        raise ValueError("VIDEO_LINK_SECRET environment variable is required")

    resolved_base_url = (
        base_url
        or os.environ.get("VIDEO_BASE_URL")
        or "http://localhost:8000"
    ).rstrip("/")

    companies = get_companies_for_video_links(company_name=company_name, force=force)
    links: list[str] = []
    for company in companies:
        token = compute_link_token(int(company["id"]), resolved_secret)
        set_company_link_token(int(company["id"]), token)
        links.append(f"{resolved_base_url}/watch?id={token}")
    return links


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--company", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--force", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = build_parser().parse_args(argv)
    if not os.environ.get("VIDEO_LINK_SECRET"):
        print("VIDEO_LINK_SECRET environment variable is required", file=sys.stderr)
        return 1

    init_db()
    links = generate_video_links(
        company_name=args.company,
        base_url=args.base_url,
        force=args.force,
    )
    for link in links:
        print(link)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

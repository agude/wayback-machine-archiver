import argparse
import json
import logging
import os
import random
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import __version__
from .cli import create_parser
from .clients import SPN2Client
from .sitemaps import process_sitemaps, sitemap_is_local
from .workflow import _NOOP_CALLBACK, ArchiveResult, run_archive_workflow

_DEFAULT_RETRY_COUNT = 5

USER_AGENT = (
    f"wayback-machine-archiver/{__version__} (+https://github.com/agude/wayback-machine-archiver)"
)


def _create_session_with_retries(
    backoff_factor: float = 1,
    total_retries: int = _DEFAULT_RETRY_COUNT,
) -> requests.Session:
    """Create a requests session with retry logic for transient errors."""
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    retries = Retry(
        total=total_retries,
        backoff_factor=backoff_factor,
        # 429 is deliberately absent. Retrying it here turned every rate-limited
        # submission into six POST /save requests, and that volume got the host
        # flagged as abusive bot traffic. The workflow re-queues instead.
        status_forcelist=[500, 502, 503, 504, 520],
        allowed_methods=["HEAD", "GET", "POST", "PUT", "DELETE", "OPTIONS", "TRACE"],
    )
    # Mount to both protocols to ensure retry logic applies regardless of target scheme
    session.mount("https://", HTTPAdapter(max_retries=retries))
    session.mount("http://", HTTPAdapter(max_retries=retries))
    return session


def _create_spn2_session() -> requests.Session:
    """Create the SPN2 session: status polls retry, capture submissions never do.

    The workflow owns submission attempts and their rate-limit pauses. urllib3
    retries a 429 that carries Retry-After even when 429 is absent from
    status_forcelist, and every retried POST /save can start another capture.
    """
    session = _create_session_with_retries()
    status_adapter = session.get_adapter(SPN2Client.STATUS_URL)
    # Requests picks the longest matching prefix, and SAVE_URL is a prefix of
    # STATUS_URL, so the status endpoint needs its own mount to keep retrying.
    session.mount(SPN2Client.STATUS_URL, status_adapter)
    session.mount(SPN2Client.SAVE_URL, HTTPAdapter(max_retries=0))
    return session


def _is_valid_url(url: str) -> bool:
    """Check if a URL has a valid structure for archiving."""
    try:
        parsed = urlparse(url)
        # Must have http or https scheme and a network location (domain)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except ValueError:
        return False


def _load_credentials() -> tuple[str, str]:
    """Load and validate API credentials from environment."""
    access_key = os.getenv("INTERNET_ARCHIVE_ACCESS_KEY")
    secret_key = os.getenv("INTERNET_ARCHIVE_SECRET_KEY")

    if not (access_key and secret_key):
        logging.error(
            "Authentication required. Please provide your Internet Archive S3-style keys."
        )
        logging.error("You can get your keys from: https://archive.org/account/s3.php")
        logging.error("Then, create a .env file or set the environment variables:")
        logging.error("INTERNET_ARCHIVE_ACCESS_KEY and INTERNET_ARCHIVE_SECRET_KEY")
        sys.exit(1)

    return access_key, secret_key


_MIN_RATE_LIMIT_SEC = 9


def _enforce_rate_limit(rate_limit: int) -> int:
    """Enforce minimum rate limit for authenticated API users."""
    if rate_limit < _MIN_RATE_LIMIT_SEC:
        logging.warning(
            "Provided rate limit of %d seconds is below the API minimum of %d for "
            "authenticated users. Overriding to %d seconds.",
            rate_limit,
            _MIN_RATE_LIMIT_SEC,
            _MIN_RATE_LIMIT_SEC,
        )
        return _MIN_RATE_LIMIT_SEC
    return rate_limit


def _build_api_params(args: argparse.Namespace) -> dict[str, str | int]:
    """Build API parameters dictionary from CLI args."""
    api_params: dict[str, str | int] = {}
    if args.capture_all:
        api_params["capture_all"] = "1"
    if args.capture_outlinks:
        api_params["capture_outlinks"] = "1"
    if args.capture_screenshot:
        api_params["capture_screenshot"] = "1"
    if args.delay_wb_availability:
        api_params["delay_wb_availability"] = "1"
    if args.force_get:
        api_params["force_get"] = "1"
    if args.skip_first_archive:
        api_params["skip_first_archive"] = "1"
    if args.email_result:
        api_params["email_result"] = "1"
    if args.if_not_archived_within:
        api_params["if_not_archived_within"] = args.if_not_archived_within
    if args.js_behavior_timeout is not None:
        api_params["js_behavior_timeout"] = args.js_behavior_timeout
    if args.capture_cookie:
        api_params["capture_cookie"] = args.capture_cookie
    if args.use_user_agent:
        api_params["use_user_agent"] = args.use_user_agent
    return api_params


class GatheredUrls(NamedTuple):
    """URLs from every source, and how many requested sources failed."""

    urls: set[str]
    failed_sources: int


def _gather_urls(args: argparse.Namespace) -> GatheredUrls:
    """Collect URLs from all sources (CLI, sitemaps, file)."""
    urls: set[str] = set()
    failed_sources = 0
    logging.info("Gathering URLs to archive...")

    if args.urls:
        logging.info("Found %d URLs from command-line arguments.", len(args.urls))
        urls.update(args.urls)

    if args.sitemaps:
        session = _create_session_with_retries()
        logging.info("Processing %d sitemap(s)...", len(args.sitemaps))
        sitemap_scan = process_sitemaps(args.sitemaps, session)
        logging.info("Found %d URLs from sitemaps.", len(sitemap_scan.urls))
        urls.update(sitemap_scan.urls)
        failed_sources += sitemap_scan.failed_sources
        if args.archive_sitemap:
            remote_sitemaps = {s for s in args.sitemaps if not sitemap_is_local(s)}
            urls.update(remote_sitemaps)

    if args.file:
        try:
            urls_from_file = _read_url_file(args.file)
        except (OSError, UnicodeDecodeError) as e:
            failed_sources += 1
            logging.error("Could not read URL file '%s': %s. Skipping.", args.file, e)
        else:
            logging.info("Found %d URLs from file: %s", len(urls_from_file), args.file)
            urls.update(urls_from_file)

    return GatheredUrls(urls, failed_sources)


def _read_url_file(path: str) -> set[str]:
    """Read one URL per line, ignoring blank lines."""
    with Path(path).open(encoding="utf-8") as f:
        return {line.strip() for line in f if line.strip()}


def _filter_valid_urls(urls: set[str]) -> set[str]:
    """Filter out invalid URLs and log warnings for them."""
    invalid_urls = {url for url in urls if not _is_valid_url(url)}
    if invalid_urls:
        for url in invalid_urls:
            logging.warning(
                "Skipping invalid URL '%s': must have http:// or https:// scheme.",
                url,
            )
    return urls - invalid_urls


def _write_json_result(result: ArchiveResult) -> None:
    record = {
        "url": result.url,
        "job_id": result.job_id,
        "status": result.status,
        "archive_url": result.archive_url,
        "error_code": result.error_code,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def main() -> None:
    """Main entry point for the archiver script."""
    parser = create_parser()
    args = parser.parse_args()

    if args.log_file:
        # Printed, not logged: logging is about to write to that file.
        print(
            "warning: --log-to-file is deprecated and will be removed in 6.0.0; "
            "append stderr to the file instead: archiver ... 2>> FILE",
            file=sys.stderr,
        )
    logging.basicConfig(
        level=args.log_level,
        filename=args.log_file,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )
    # Explicit path: implicit discovery starts from the calling module, not the
    # working directory the README documents. Environment values still win.
    load_dotenv(Path.cwd() / ".env")

    access_key, secret_key = _load_credentials()
    rate_limit = _enforce_rate_limit(args.rate_limit_in_sec)
    api_params = _build_api_params(args)

    if api_params:
        # Names only: values such as --capture-cookie are secrets.
        logging.info("Using SPN2 API options: %s", ", ".join(sorted(api_params)))

    gathered = _gather_urls(args)
    if gathered.failed_sources:
        logging.error(
            "%d input source(s) failed. Archiving the URLs that were found, then exiting with status 1.",
            gathered.failed_sources,
        )
    urls_to_archive = _filter_valid_urls(gathered.urls)

    # Sorted for reproducible runs; --random-order shuffles this sequence.
    urls_to_process = sorted(urls_to_archive)
    if not urls_to_process:
        logging.warning("No unique URLs found to archive. Exiting.")
        if gathered.failed_sources:
            sys.exit(1)
        return

    logging.info("Found a total of %d unique URLs to archive.", len(urls_to_process))
    if args.random_order:
        logging.info("Randomizing the order of URLs.")
        random.shuffle(urls_to_process)

    logging.info("SPN2 credentials found. Using authenticated API workflow.")
    client_session = _create_spn2_session()
    client = SPN2Client(session=client_session, access_key=access_key, secret_key=secret_key)
    on_result = _write_json_result if args.json_output else _NOOP_CALLBACK
    try:
        _, failure_count = run_archive_workflow(
            client, urls_to_process, rate_limit, api_params, on_result=on_result
        )
    except BrokenPipeError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
        sys.exit(1)

    if failure_count > 0 or gathered.failed_sources > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()

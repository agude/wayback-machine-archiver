import argparse
import logging

from . import __version__
from .sitemaps import LOCAL_PREFIX

# SPN2's documented range for js_behavior_timeout, in seconds.
JS_TIMEOUT_MIN = 0
JS_TIMEOUT_MAX = 30


def _js_timeout(value: str) -> int:
    """argparse type for --js-behavior-timeout: an integer in SPN2's range."""
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"must be an integer, got {value!r}") from None
    if not JS_TIMEOUT_MIN <= seconds <= JS_TIMEOUT_MAX:
        raise argparse.ArgumentTypeError(
            f"must be between {JS_TIMEOUT_MIN} and {JS_TIMEOUT_MAX} seconds, got {seconds}"
        )
    return seconds


def _non_empty(value: str) -> str:
    """argparse type that rejects an empty or whitespace-only value."""
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    return value


def create_parser() -> argparse.ArgumentParser:
    """Creates and returns the argparse parser."""
    parser = argparse.ArgumentParser(
        prog="archiver",
        description="A script to backup a web pages with Internet Archive",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "urls",
        nargs="*",
        default=[],
        help="Specifies the URLs of the pages to archive.",
    )
    parser.add_argument(
        "--file",
        help="Specifies the path to a file containing URLs to save, one per line.",
        required=False,
    )
    parser.add_argument(
        "--sitemaps",
        nargs="+",
        default=[],
        help=f"Specifies one or more URIs to sitemaps listing pages to archive. Local paths must be prefixed with '{LOCAL_PREFIX}'.",
        required=False,
    )
    parser.add_argument(
        "--log",
        help="Sets the logging level. Defaults to WARNING (case-insensitive).",
        dest="log_level",
        default=logging.WARNING,
        type=str.upper,
        choices=[
            "DEBUG",
            "INFO",
            "WARNING",
            "ERROR",
            "CRITICAL",
        ],
    )
    parser.add_argument(
        "--log-to-file",
        help="Deprecated; removed in 6.0.0. Append stderr to the file instead: 2>> FILE.",
        dest="log_file",
        default=None,
    )
    parser.add_argument(
        "--archive-sitemap-also",
        help="Submits the URL of the sitemap itself to be archived.",
        dest="archive_sitemap",
        default=False,
        action="store_true",
    )
    parser.add_argument(
        "--rate-limit-wait",
        help="Specifies the number of seconds to wait between submissions. A minimum of 9 seconds is enforced to stay within the API's 7 captures/minute limit. Defaults to 15.",
        dest="rate_limit_in_sec",
        default=15,
        type=int,
    )
    parser.add_argument(
        "--random-order",
        help="Randomizes the order of pages before archiving. By default, pages are archived in sorted order.",
        dest="random_order",
        default=False,
        action="store_true",
    )

    # --- SPN2 API Options ---
    api_group = parser.add_argument_group(
        "SPN2 API Options", "Control the behavior of the Internet Archive capture API."
    )
    api_group.add_argument(
        "--capture-all",
        action="store_true",
        help="Captures a web page even if it returns an error (e.g., 404, 500).",
    )
    api_group.add_argument(
        "--capture-outlinks",
        action="store_true",
        help="Captures web page outlinks automatically. Note: this can significantly increase the total number of captures and runtime.",
    )
    api_group.add_argument(
        "--capture-screenshot",
        action="store_true",
        help="Captures a full page screenshot.",
    )
    api_group.add_argument(
        "--delay-wb-availability",
        action="store_true",
        help="Reduces load on Internet Archive systems by making the capture publicly available after ~12 hours instead of immediately.",
    )
    api_group.add_argument(
        "--force-get",
        action="store_true",
        help="Bypasses the headless browser check, which can speed up captures for non-HTML content (e.g., PDFs, images).",
    )
    api_group.add_argument(
        "--skip-first-archive",
        action="store_true",
        help="Speeds up captures by skipping the check for whether this is the first time a URL has been archived.",
    )
    api_group.add_argument(
        "--email-result",
        action="store_true",
        help="Sends an email report of the captured URLs to the user's registered email.",
    )
    api_group.add_argument(
        "--if-not-archived-within",
        type=_non_empty,
        metavar="<timedelta>",
        help="Captures only if the latest capture is older than <timedelta> (e.g., '3d 5h').",
    )
    api_group.add_argument(
        "--js-behavior-timeout",
        type=_js_timeout,
        metavar="<seconds>",
        help="Runs JS code for <N> seconds after page load to trigger dynamic content. Defaults to 5, max is 30. Use 0 to disable for static pages.",
    )
    api_group.add_argument(
        "--capture-cookie",
        type=_non_empty,
        metavar="<cookie>",
        help="Uses an extra HTTP Cookie value when capturing the target page.",
    )
    api_group.add_argument(
        "--user-agent",
        type=_non_empty,
        metavar="<string>",
        dest="use_user_agent",
        help="Uses a custom HTTP User-Agent value when capturing the target page.",
    )

    output_group = parser.add_argument_group(
        "Output Options", "Control the format and destination of results."
    )
    output_group.add_argument(
        "--json",
        action="store_true",
        default=False,
        dest="json_output",
        help="Emits one JSONL line to stdout per URL result. Logs are written to stderr and can be suppressed with --log WARNING. Pipe to a file for persistence: archiver --json ... > results.jsonl",
    )

    return parser

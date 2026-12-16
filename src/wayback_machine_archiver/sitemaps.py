import logging
import re
from collections import deque
from pathlib import Path
from typing import NamedTuple
from xml.etree.ElementTree import Element, ParseError

import defusedxml.ElementTree as ET
import requests
from defusedxml import DefusedXmlException

from . import REQUEST_TIMEOUT

LOCAL_PREFIX = "file://"
MAX_SITEMAP_INDEX_DEPTH = 5
SITEMAP_ROOT_TAGS = frozenset({"urlset", "sitemapindex"})

__all__ = ["LOCAL_PREFIX", "SitemapScan", "process_sitemaps", "sitemap_is_local"]


class NotASitemapError(ValueError):
    """Well-formed XML whose root element is not urlset or sitemapindex."""


class SitemapScan(NamedTuple):
    """Page URLs found, and how many sitemaps could not be read or parsed."""

    urls: set[str]
    failed_sources: int


def get_namespace(element: Element) -> str:
    """Extract the namespace from an XML element."""
    match = re.match(r"\{.*\}", element.tag)
    return match.group(0) if match else ""


def download_remote_sitemap(sitemap_url: str, session: requests.Session) -> bytes:
    """Download a remote sitemap file."""
    logging.debug("Downloading: %s", sitemap_url)
    r = session.get(sitemap_url, timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    return r.content


def load_local_sitemap(sitemap_filepath: str) -> bytes:
    """Load a local sitemap file."""
    logging.debug("Loading local sitemap: %s", sitemap_filepath)
    sitemap_filepath = sitemap_filepath.removeprefix(LOCAL_PREFIX)
    return Path(sitemap_filepath).read_bytes()


def sitemap_is_local(sitemap_url: str) -> bool:
    """Check if a sitemap URI is local."""
    return sitemap_url.startswith(LOCAL_PREFIX)


def extract_urls_from_sitemap(sitemap_bytes: bytes) -> tuple[set[str], set[str]]:
    """Parse XML sitemap bytes and extract page URLs and child sitemap URLs.

    Returns (page_urls, child_sitemap_urls). For a regular urlset sitemap,
    child_sitemap_urls is empty. For a sitemapindex, page_urls is empty.
    Raises ParseError for malformed XML or an unusable encoding declaration,
    DefusedXmlException for forbidden XML features such as entities, and
    NotASitemapError for any other root element, such as an HTML error page
    served in place of the sitemap. The root may carry any namespace.
    """
    try:
        root = ET.fromstring(sitemap_bytes)
    except DefusedXmlException:
        raise
    except (LookupError, ValueError) as e:
        # expat raises these for an unknown or multi-byte encoding declaration.
        raise ParseError(f"unusable XML encoding: {e}") from e
    namespace = get_namespace(root)
    root_tag = root.tag.removeprefix(namespace)
    if root_tag not in SITEMAP_ROOT_TAGS:
        raise NotASitemapError(f"root element is <{root_tag}>, not <urlset> or <sitemapindex>")
    loc_nodes = root.findall(f".//{namespace}loc")
    urls = set()
    for node in loc_nodes:
        if node.text:
            url = node.text.strip()
            if url:
                urls.add(url)

    if root_tag == "sitemapindex":
        return set(), urls
    return urls, set()


def _fetch_sitemap_bytes(sitemap_url: str, session: requests.Session) -> bytes:
    """Fetch sitemap bytes from a local or remote source."""
    if sitemap_is_local(sitemap_url):
        logging.debug("The sitemap '%s' is local.", sitemap_url)
        return load_local_sitemap(sitemap_url)
    logging.debug("The sitemap '%s' is remote.", sitemap_url)
    return download_remote_sitemap(sitemap_url, session)


def _allowed_children(parent_url: str, child_urls: set[str]) -> set[str]:
    """Drop local children named by a remote parent.

    A remote index is untrusted input; letting it name a file:// child would
    let any web server choose which local files the archiver reads.
    """
    if sitemap_is_local(parent_url):
        return child_urls
    rejected = {url for url in child_urls if sitemap_is_local(url)}
    for url in sorted(rejected):
        logging.warning(
            "Remote sitemap index '%s' names local sitemap '%s'. Skipping it.",
            parent_url,
            url,
        )
    return child_urls - rejected


def process_sitemaps(
    sitemap_urls: list[str],
    session: requests.Session,
) -> SitemapScan:
    """
    Given a list of sitemap URLs, downloads/loads them and returns all unique page URLs found.
    Recurses into sitemap index files up to MAX_SITEMAP_INDEX_DEPTH levels.
    Local roots are allowed; only a local index may name a local child.
    A sitemap that fails is logged and counted; its siblings are still processed.
    """
    all_urls: set[str] = set()
    failed_sources = 0
    visited: set[str] = set()
    queue: deque[tuple[str, int]] = deque((url, 0) for url in sitemap_urls)

    while queue:
        sitemap_url, depth = queue.popleft()
        if sitemap_url in visited:
            continue
        visited.add(sitemap_url)

        try:
            sitemap_xml = _fetch_sitemap_bytes(sitemap_url, session)
            page_urls, child_sitemaps = extract_urls_from_sitemap(sitemap_xml)
            all_urls.update(page_urls)
            child_sitemaps = _allowed_children(sitemap_url, child_sitemaps)

            if child_sitemaps:
                if depth >= MAX_SITEMAP_INDEX_DEPTH:
                    logging.warning(
                        "Sitemap index recursion depth limit (%d) reached at '%s'. Skipping child sitemaps.",
                        MAX_SITEMAP_INDEX_DEPTH,
                        sitemap_url,
                    )
                else:
                    logging.info(
                        "Found sitemap index '%s' with %d child sitemaps.",
                        sitemap_url,
                        len(child_sitemaps),
                    )
                    queue.extend((url, depth + 1) for url in child_sitemaps)
        except ParseError:
            failed_sources += 1
            logging.error(
                "Failed to parse sitemap from '%s'. The content is not valid XML. Please ensure the URL points directly to a sitemap.xml file. Skipping this sitemap.",
                sitemap_url,
            )
        except NotASitemapError as e:
            failed_sources += 1
            logging.error("Rejected '%s': it is not a sitemap (%s). Skipping.", sitemap_url, e)
        except DefusedXmlException as e:
            failed_sources += 1
            logging.error(
                "Rejected sitemap '%s': it uses a forbidden XML feature (%s). Skipping.",
                sitemap_url,
                e,
            )
        except (requests.exceptions.RequestException, OSError) as e:
            failed_sources += 1
            logging.error(
                "An error occurred while processing sitemap '%s': %s. Skipping.",
                sitemap_url,
                e,
            )
    return SitemapScan(all_urls, failed_sources)

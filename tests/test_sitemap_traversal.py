"""Sitemap traversal: downloading, recursing into indexes, and handling failures."""

import logging
from unittest import mock
from unittest.mock import patch

import pytest
import requests

from wayback_machine_archiver import REQUEST_TIMEOUT, sitemaps
from wayback_machine_archiver.sitemaps import (
    LOCAL_PREFIX,
    SitemapScan,
    download_remote_sitemap,
    process_sitemaps,
)

# Test data
VALID_SITEMAP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
    <url><loc>https://example.com/page1</loc></url>
    <url><loc>https://example.com/page2</loc></url>
</urlset>
"""

INVALID_XML = "not valid xml at all <><><>"


@pytest.fixture
def session():
    """Create a requests session for testing."""
    return requests.Session()


def test_process_sitemaps_with_remote_sitemap(requests_mock, session):
    """Verify that process_sitemaps downloads and parses remote sitemaps."""
    url = "https://example.com/sitemap.xml"
    requests_mock.get(url, content=VALID_SITEMAP_XML.encode("UTF-8"))

    result = process_sitemaps([url], session).urls

    assert result == {"https://example.com/page1", "https://example.com/page2"}


def test_process_sitemaps_with_local_sitemap(session, tmp_path):
    """Verify that process_sitemaps loads and parses local sitemaps."""
    file = tmp_path / "sitemap.xml"
    file.write_bytes(VALID_SITEMAP_XML.encode("UTF-8"))
    local_path = f"{LOCAL_PREFIX}{file}"

    result = process_sitemaps([local_path], session).urls

    assert result == {"https://example.com/page1", "https://example.com/page2"}


def test_process_sitemaps_combines_multiple_sources(requests_mock, session, tmp_path):
    """Verify that URLs from multiple sitemaps are combined into one set."""
    # Set up remote sitemap
    remote_url = "https://example.com/sitemap.xml"
    requests_mock.get(remote_url, content=VALID_SITEMAP_XML.encode("UTF-8"))

    # Set up local sitemap with different URLs
    local_sitemap = """<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
        <url><loc>https://other.com/page3</loc></url>
    </urlset>
    """
    file = tmp_path / "sitemap.xml"
    file.write_bytes(local_sitemap.encode("UTF-8"))
    local_path = f"{LOCAL_PREFIX}{file}"

    result = process_sitemaps([remote_url, local_path], session).urls

    assert result == {
        "https://example.com/page1",
        "https://example.com/page2",
        "https://other.com/page3",
    }


def test_process_sitemaps_handles_xml_parse_error(requests_mock, session, caplog):
    """Verify that XML parse errors are caught, logged, and processing continues."""
    url = "https://example.com/bad-sitemap.xml"
    requests_mock.get(url, content=INVALID_XML.encode("UTF-8"))

    with caplog.at_level(logging.ERROR):
        result = process_sitemaps([url], session)

    assert result == SitemapScan(set(), 1)
    assert "not valid XML" in caplog.text


def test_process_sitemaps_handles_network_error(requests_mock, session, caplog):
    """Verify that network errors are caught, logged, and processing continues."""
    good_url = "https://example.com/sitemap.xml"
    bad_url = "https://bad.com/sitemap.xml"

    requests_mock.get(good_url, content=VALID_SITEMAP_XML.encode("UTF-8"))
    requests_mock.get(bad_url, status_code=500)

    with caplog.at_level(logging.ERROR):
        result = process_sitemaps([bad_url, good_url], session)

    # Should still get URLs from the good sitemap
    assert result == SitemapScan({"https://example.com/page1", "https://example.com/page2"}, 1)
    assert "An error occurred" in caplog.text


def test_process_sitemaps_empty_list(session):
    """Verify that an empty sitemap list returns an empty set."""
    result = process_sitemaps([], session).urls

    assert result == set()


def test_process_sitemaps_recurses_into_sitemap_index(requests_mock, session):
    """Verify that a sitemap index is recursed to fetch child sitemaps."""
    index_url = "https://example.com/sitemap_index.xml"
    child_url = "https://example.com/sitemap1.xml"

    index_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
        <sitemap><loc>{child_url}</loc></sitemap>
    </sitemapindex>
    """
    child_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
        <url><loc>https://example.com/deep-page</loc></url>
    </urlset>
    """

    requests_mock.get(index_url, content=index_xml.encode("UTF-8"))
    requests_mock.get(child_url, content=child_xml.encode("UTF-8"))

    result = process_sitemaps([index_url], session).urls

    assert result == {"https://example.com/deep-page"}
    assert requests_mock.call_count == 2


def test_process_sitemaps_respects_depth_limit(requests_mock, session, caplog):
    """Verify that sitemap index recursion stops at the depth limit."""
    from wayback_machine_archiver.sitemaps import MAX_SITEMAP_INDEX_DEPTH

    urls = [f"https://example.com/sitemap_level{i}.xml" for i in range(MAX_SITEMAP_INDEX_DEPTH + 2)]

    for i in range(MAX_SITEMAP_INDEX_DEPTH + 1):
        child = urls[i + 1]
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
            <sitemap><loc>{child}</loc></sitemap>
        </sitemapindex>
        """
        requests_mock.get(urls[i], content=xml.encode("UTF-8"))

    with caplog.at_level(logging.WARNING):
        result = process_sitemaps([urls[0]], session).urls

    assert result == set()
    assert "depth limit" in caplog.text


def test_process_sitemaps_fetches_cyclic_index_once(requests_mock, session):
    url = "https://example.com/sitemap.xml"
    requests_mock.get(
        url,
        text=f"<sitemapindex><sitemap><loc>{url}</loc></sitemap></sitemapindex>",
    )

    assert process_sitemaps([url], session).urls == set()
    assert requests_mock.call_count == 1


def _index_xml(*children: str) -> bytes:
    entries = "".join(f"<sitemap><loc>{child}</loc></sitemap>" for child in children)
    return (
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{entries}</sitemapindex>"
    ).encode()


def _urlset_xml(*pages: str) -> bytes:
    entries = "".join(f"<url><loc>{page}</loc></url>" for page in pages)
    return (
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>'
    ).encode()


@pytest.fixture
def secret_sitemap(tmp_path):
    """A readable local sitemap whose page must never be reached from a remote index."""
    path = tmp_path / "secret.xml"
    path.write_bytes(_urlset_xml("https://example.com/from-local-file"))
    return f"{LOCAL_PREFIX}{path}"


def test_remote_index_cannot_select_local_child(requests_mock, session, secret_sitemap):
    index_url = "https://example.com/index.xml"
    sibling_url = "https://example.com/sibling.xml"
    requests_mock.get(index_url, content=_index_xml(secret_sitemap, sibling_url))
    requests_mock.get(sibling_url, content=_urlset_xml("https://example.com/good"))
    with patch.object(
        sitemaps, "load_local_sitemap", wraps=sitemaps.load_local_sitemap
    ) as local_read:
        result = process_sitemaps([index_url], session).urls

    assert result == {"https://example.com/good"}
    local_read.assert_not_called()


def test_remote_index_reached_from_local_root_cannot_select_local_child(
    requests_mock, session, secret_sitemap, tmp_path
):
    remote_index = "https://example.com/index.xml"
    root = tmp_path / "root.xml"
    root.write_bytes(_index_xml(remote_index))
    requests_mock.get(remote_index, content=_index_xml(secret_sitemap))

    result = process_sitemaps([f"{LOCAL_PREFIX}{root}"], session).urls

    assert result == set()


def test_rejected_local_child_does_not_block_explicit_root(requests_mock, session, secret_sitemap):
    """Compatibility: a remote index naming a local root must not mark that root visited."""
    index_url = "https://example.com/index.xml"
    requests_mock.get(index_url, content=_index_xml(secret_sitemap))

    result = process_sitemaps([index_url, secret_sitemap], session).urls

    assert result == {"https://example.com/from-local-file"}


def test_local_index_may_select_local_child(session, secret_sitemap, tmp_path):
    root = tmp_path / "root.xml"
    root.write_bytes(_index_xml(secret_sitemap))

    result = process_sitemaps([f"{LOCAL_PREFIX}{root}"], session).urls

    assert result == {"https://example.com/from-local-file"}


# --- download_remote_sitemap ---


def test_download_remote_sitemap(requests_mock, session):
    url = "https://example.com/sitemap.xml"
    requests_mock.get(url, content=VALID_SITEMAP_XML.encode("UTF-8"))

    assert download_remote_sitemap(url, session) == VALID_SITEMAP_XML.encode("UTF-8")


def test_download_remote_sitemap_with_status_error(requests_mock, session):
    url = "https://example.com/sitemap.xml"
    requests_mock.get(url, content=VALID_SITEMAP_XML.encode("UTF-8"), status_code=404)

    with pytest.raises(requests.exceptions.HTTPError):
        download_remote_sitemap(url, session)


def test_download_remote_sitemap_sets_a_request_timeout():
    """Without a timeout, an unresponsive sitemap host blocks the run forever."""
    session = mock.Mock()
    session.get.return_value.content = b"<urlset/>"

    download_remote_sitemap("https://example.com/sitemap.xml", session)

    session.get.assert_called_once_with("https://example.com/sitemap.xml", timeout=REQUEST_TIMEOUT)


@pytest.mark.parametrize(
    "declaration",
    ['<?xml version="1.0" encoding="no-such-codec"?>', '<?xml version="1.0" encoding="UTF-32"?>'],
    ids=["unknown-encoding", "utf32-on-ascii"],
)
def test_undecodable_sitemap_counts_as_a_failed_source(requests_mock, session, declaration):
    bad_url = "https://example.com/bad.xml"
    good_url = "https://example.com/good.xml"
    requests_mock.get(bad_url, content=(declaration + "<urlset/>").encode())
    requests_mock.get(good_url, content=_urlset_xml("https://example.com/good"))

    result = process_sitemaps([bad_url, good_url], session)

    assert result == SitemapScan({"https://example.com/good"}, 1)

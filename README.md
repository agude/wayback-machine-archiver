# Wayback Machine Archiver

Wayback Machine Archiver (Archiver for short) is a command-line utility
written in Python to back up web pages using the [Internet Archive][ia].

[ia]: https://archive.org/

## Installation

Install Archiver with your preferred Python package manager:

```bash
pip install wayback-machine-archiver
```

Or, if you use [uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io/):

```bash
uv tool install wayback-machine-archiver
pipx install wayback-machine-archiver
```

This will give you access to the script simply by calling:

```bash
archiver --help
```

You can also install it directly from a local clone of this repository:

```bash
git clone https://github.com/agude/wayback-machine-archiver.git
cd wayback-machine-archiver
pip install .
```

All dependencies are handled automatically. Archiver supports Python 3.10+.

## Usage

The archiver is simple to use from the command line.

### Command-Line Examples

**Archive a single page:**
```bash
archiver https://alexgude.com
```

**Archive all pages from a sitemap:**
```bash
archiver --sitemaps https://alexgude.com/sitemap.xml
```

**Archive from a local sitemap file:**
(Note the `file://` prefix is required)
```bash
archiver --sitemaps file://sitemap.xml
```

**Archive from a text file of URLs:**
(The file should contain one URL per line)
```bash
archiver --file urls.txt
```

**Combine multiple sources:**
```bash
archiver https://radiokeysmusic.com --sitemaps https://charles.uno/sitemap.xml
```

**Use advanced API options:**
(Capture a screenshot and skip if archived in the last 10 days)
```bash
archiver https://alexgude.com --capture-screenshot --if-not-archived-within 10d
```

**Archive the sitemap URL itself:**
```bash
archiver --sitemaps https://alexgude.com/sitemaps.xml --archive-sitemap-also
```

**Save the logs to a file:**
(Logs go to standard error; `--log` sets the level. `2>>` appends to the
file, as `--log-to-file` did; `2>` replaces it on every run.)
```bash
archiver --log INFO --sitemaps https://alexgude.com/sitemap.xml 2>> archiver.log
```

## Authentication (Required)

As of version 3.0.0, this tool requires authentication with the Internet
Archive's SPN2 API. This change was made to ensure all archiving jobs are
reliable and their final success or failure status can be confirmed. The
previous, less reliable method for unauthenticated users has been removed.

If you run the script without credentials, it will exit with an error message.

**To set up authentication:**

1.  Get your S3-style API keys from your Internet Archive account settings:
    [https://archive.org/account/s3.php](https://archive.org/account/s3.php)

2.  Create a `.env` file in the directory where you run the `archiver`
    command. Add your keys to it:
    ```
    INTERNET_ARCHIVE_ACCESS_KEY="YOUR_ACCESS_KEY_HERE"
    INTERNET_ARCHIVE_SECRET_KEY="YOUR_SECRET_KEY_HERE"
    ```

The script will automatically detect this file (or the equivalent environment
variables) and use the authenticated API.

## Order

The archiver removes duplicate URLs and submits the rest in sorted order, so
repeated runs over the same input submit URLs in the same sequence. Pass
`--random-order` to shuffle them instead.

## Rate Limiting

When SPN2 answers a submission with HTTP 429, the archiver stops submitting
for the time the `Retry-After` header requests, or 60 seconds if the header
is absent or shorter. The wait has no upper limit. Jobs already submitted
keep being checked during the wait, and the rate-limited URL is submitted
again afterward. A 429 counts as one of the URL's three submission attempts;
a URL that fails all three is reported as `submit_failed`.

## Exit Status

The archiver exits with status 0 when every requested source was read and
every URL was archived, including a run whose sitemaps are valid but empty.

It exits with status 1 when any URL fails to archive or any requested input
source fails: a missing `--file`, a sitemap that cannot be downloaded, read,
or parsed, or an XML document whose root is not `<urlset>` or
`<sitemapindex>`, such as an HTML error page served in place of the sitemap.
A failed source does not stop the run. The archiver still
archives the URLs from the sources that worked, then exits with status 1.
Source errors go to the log, never to `--json` output.

## JSON Output

Pass `--json` to write one JSON object per URL to standard output. Logs go to
standard error, so redirect standard output to keep the results:

```bash
archiver --json https://example.com/page https://example.com/missing > results.jsonl
```

Each line records one URL's final result:

```json
{"url": "https://example.com/missing", "job_id": "spn2-b", "status": "failed", "archive_url": null, "error_code": "error:not-found", "recorded_at": "2026-12-16T02:47:09.103484+00:00"}
{"url": "https://example.com/page", "job_id": "spn2-a", "status": "success", "archive_url": "https://web.archive.org/web/20261215093000/https://example.com/page", "error_code": null, "recorded_at": "2026-12-16T02:47:09.104577+00:00"}
```

- `status` is `success` or `failed`.
- `error_code` holds the SPN2 code (such as `error:not-found`) or one of the
  archiver's own: `submit_failed`, `timeout`, or `poll_failure`.
- A URL without an `http://` or `https://` scheme is skipped with a warning
  and produces no record.
- If SPN2 reports only an earlier capture of the page and no new result
  arrives within an hour, the record is a success whose `archive_url` points
  to that earlier capture. If SPN2 reports success without a capture time,
  `archive_url` omits the timestamp and resolves to the newest capture.

## Help

Run `archiver --help` for every flag, including the SPN2 capture options.

## Setting Up a `Sitemap.xml` for Github Pages

It is easy to automatically generate a sitemap for a Github Pages Jekyll site.
Simply use [jekyll/jekyll-sitemap][jsm].

Setup instructions can be found on the above site; they require changing just
a single line of your site's `_config.yml`.

[jsm]: https://github.com/jekyll/jekyll-sitemap

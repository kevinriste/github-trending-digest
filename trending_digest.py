#!/usr/bin/env python3
"""Daily GitHub Trending + Hacker News digest with Postgres persistence."""

import argparse
import calendar
import hashlib
import html
import json
import logging
import os
import re
import smtplib
import subprocess
import tempfile
import time
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import psycopg
import requests
import trafilatura
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup
from markitdown import MarkItDown
from psycopg.rows import dict_row
from youtube_transcript_api import YouTubeTranscriptApi

import hn_comment_camps
import hn_take
import openai_text
import rising

from morning_edition import RISING_START, generate_morning_edition, parse_bullets
from editions import EDITIONS, cross_edition_links, write_dates_manifest

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

GITHUB_TRENDING_BASE_URL = "https://github.com/trending?since={period}"
GITHUB_PERIODS = ("daily", "weekly", "monthly")
GITHUB_FETCH_LIMITS = {"daily": 10, "weekly": 25, "monthly": 100}
HN_TOPSTORIES_URL = "https://hacker-news.firebaseio.com/v0/topstories.json"
HN_ITEM_URL_TEMPLATE = "https://hacker-news.firebaseio.com/v0/item/{item_id}.json"
HN_DISCUSSION_URL_TEMPLATE = "https://news.ycombinator.com/item?id={item_id}"

DOCS_DIR = Path(__file__).parent / "docs"
HN_DOCS_DIR = DOCS_DIR / "hn"
INDEX_FILE = DOCS_DIR / "index.html"
HN_INDEX_FILE = HN_DOCS_DIR / "index.html"
PAGES_DATA_FILE = DOCS_DIR / "pages.json"
HN_PAGES_DATA_FILE = HN_DOCS_DIR / "pages.json"
STYLE_FILE = DOCS_DIR / "style.css"
GITHUB_PAGES_URL = "https://www.kevinriste.com/github-trending-digest/"

SUMMARY_MODEL = openai_text.SUMMARY_MODEL
GH_SUMMARY_PROMPT_VERSION = "gh_v3"
HN_SUMMARY_PROMPT_VERSION = "hn_v4"
HN_COMMENT_ANALYSIS_PROMPT_VERSION = "hn_comments_v3"
COMMENT_MODEL = os.environ.get("COMMENT_BRIEFING_MODEL", "gpt-5-mini")
SUMMARY_REFRESH_DAYS = 60
RUN_LOCK_KEY = 348_112_907
READ_DAYS_KEY_GH = "gtd:read_days:gh:v1"
READ_DAYS_KEY_HN = "gtd:read_days:hn:v1"

LOCAL_FETCHER_URL = os.getenv("LOCAL_FETCHER_URL", "http://localhost:3001/fetch")
NYTIMES_FETCHER_URL = os.getenv("NYTIMES_FETCHER_URL", "http://localhost:3002/fetch")

DEFAULT_DATABASE_URL = "postgresql://trending_digest:trending_digest@localhost:5433/trending_digest"

gmail_user = os.getenv("GMAIL_PODCAST_ACCOUNT")
gmail_password = os.getenv("GMAIL_PODCAST_ACCOUNT_APP_PASSWORD")
email_to_address = os.getenv("DIGEST_EMAIL_TO", "kevinbobriste@gmail.com")


def parse_args() -> argparse.Namespace:
    """Parse command-line flags."""
    parser = argparse.ArgumentParser(description="Generate GitHub Trending and Hacker News digests.")
    parser.add_argument(
        "--regenerate-only",
        action="store_true",
        help="Regenerate pages from DB content only (no scrape, push, or email).",
    )
    parser.add_argument(
        "--scrape-only",
        action="store_true",
        help="Scrape GitHub trending and store snapshots only (no digest, no LLM, no push).",
    )
    return parser.parse_args()


def get_int_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        logging.warning("Invalid integer for %s=%s, using default=%d", name, value, default)
        return default


GH_DAILY_RENDER_LIMIT = get_int_env("GH_DAILY_RENDER_LIMIT", 0)  # 0 means all fetched
HN_DAILY_RENDER_LIMIT = get_int_env("HN_DAILY_RENDER_LIMIT", 10)
HN_MAX_ITEMS = get_int_env("HN_MAX_ITEMS", 0)  # 0 means all IDs from API
HN_FETCH_WORKERS = max(1, get_int_env("HN_FETCH_WORKERS", 20))
HN_COMMENT_TRAVERSAL_MAX_NODES = get_int_env("HN_COMMENT_TRAVERSAL_MAX_NODES", 300)
HN_COMMENT_TRAVERSAL_MAX_DEPTH = get_int_env("HN_COMMENT_TRAVERSAL_MAX_DEPTH", 6)
HN_COMMENT_MIN_TEXT_LEN = get_int_env("HN_COMMENT_MIN_TEXT_LEN", 40)
HN_COMMENT_ANALYSIS_MAX_CHARS = get_int_env("HN_COMMENT_ANALYSIS_MAX_CHARS", 48000)
HN_COMMENT_ANALYSIS_MAX_CAMPS = get_int_env("HN_COMMENT_ANALYSIS_MAX_CAMPS", 6)
HN_COMMENT_ANALYSIS_MAX_QUOTES = get_int_env("HN_COMMENT_ANALYSIS_MAX_QUOTES", 3)
HN_ARTICLE_CONTENT_MAX_CHARS = get_int_env("HN_ARTICLE_CONTENT_MAX_CHARS", 25000)

PDF_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024  # 50MB


@dataclass
class FetchedContent:
    """Result from a content fetcher — text for DB caching, optional file to attach to the summary call."""
    text: str
    file_path: str = ""


def retry_fetch(fn, max_attempts=3, base_delay=1.0):
    """Retry a callable with exponential backoff. Returns the result or re-raises the last exception."""
    last_exc = None
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt < max_attempts - 1:
                delay = base_delay * (2 ** attempt)
                logging.warning("Retry %d/%d after %.1fs: %s", attempt + 1, max_attempts, delay, exc)
                time.sleep(delay)
    raise last_exc  # type: ignore[misc]


_github_token: str | None = None
_git_sha: str | None = None


def get_git_sha() -> str:
    """Get current git SHA for cache busting, cached for the process lifetime."""
    global _git_sha
    if _git_sha is None:
        try:
            # Try to get SHA from git
            repo_dir = Path(__file__).parent
            result = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, timeout=5,
                cwd=repo_dir
            )
            if result.returncode == 0:
                _git_sha = result.stdout.strip()
            else:
                # Fallback to GITHUB_SHA env var
                _git_sha = os.getenv("GITHUB_SHA", datetime.now().strftime("%Y%m%d%H%M"))[:7]
        except Exception:
            _git_sha = os.getenv("GITHUB_SHA", datetime.now().strftime("%Y%m%d%H%M"))[:7]
    return _git_sha


def get_github_token() -> str:
    """Get GitHub API token via gh CLI, cached for the process lifetime."""
    global _github_token
    if _github_token is None:
        result = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            raise RuntimeError(f"gh auth token failed: {result.stderr.strip()}")
        _github_token = result.stdout.strip()
    return _github_token


def github_api_get(endpoint: str) -> dict | None:
    """GET from GitHub REST API with auth and retry."""
    token = get_github_token()
    def _do():
        resp = requests.get(
            f"https://api.github.com{endpoint}",
            headers={"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"},
            timeout=30,
        )
        if resp.status_code == 404:
            return None
        if resp.status_code in (429, 403):
            retry_after = resp.headers.get("Retry-After", "60")
            logging.warning("GitHub rate limited on %s, Retry-After: %s", endpoint, retry_after)
            raise requests.HTTPError(f"Rate limited: {resp.status_code}", response=resp)
        resp.raise_for_status()
        return resp.json()
    return retry_fetch(_do)


def github_graphql(query: str) -> dict:
    """Execute a GitHub GraphQL query with auth and retry."""
    token = get_github_token()
    def _do():
        resp = requests.post(
            "https://api.github.com/graphql",
            headers={"Authorization": f"bearer {token}"},
            json={"query": query},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        if "errors" in data:
            raise RuntimeError(f"GraphQL errors: {data['errors']}")
        return data
    return retry_fetch(_do)


def fetch_pdf_content(url: str) -> FetchedContent:
    """Download a PDF and extract text via markitdown. Returns text + temp file path."""
    try:
        resp = retry_fetch(lambda: requests.get(url, timeout=60, stream=True))
        content_length = int(resp.headers.get("Content-Length", 0))
        if content_length > PDF_MAX_DOWNLOAD_BYTES:
            logging.warning("PDF too large (%d bytes), skipping: %s", content_length, url)
            return FetchedContent(text="")

        pdf_bytes = resp.content
        if len(pdf_bytes) > PDF_MAX_DOWNLOAD_BYTES:
            logging.warning("PDF too large (%d bytes), skipping: %s", len(pdf_bytes), url)
            return FetchedContent(text="")

        tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
        tmp.write(pdf_bytes)
        tmp.close()

        text = ""
        try:
            md = MarkItDown()
            result = md.convert(tmp.name)
            text = result.text_content or ""
            if len(text) > HN_ARTICLE_CONTENT_MAX_CHARS:
                text = text[:HN_ARTICLE_CONTENT_MAX_CHARS] + "..."
            logging.info("Extracted %d chars from PDF via markitdown: %s", len(text), url)
        except Exception as exc:
            logging.warning("markitdown extraction failed for %s: %s", url, exc)

        return FetchedContent(text=text, file_path=tmp.name)
    except Exception as exc:
        logging.warning("PDF fetch failed for %s: %s", url, exc)
        return FetchedContent(text="")


def extract_youtube_id(url: str) -> str:
    """Extract video ID from a YouTube URL. Returns empty string if not a video page."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.").removeprefix("m.")

    if host == "youtu.be":
        video_id = parsed.path.lstrip("/").split("/")[0]
        return video_id if video_id else ""

    if host in ("youtube.com", "music.youtube.com"):
        path = parsed.path
        # /watch?v=ID
        v = parse_qs(parsed.query).get("v")
        if v:
            return v[0]
        # /shorts/ID, /embed/ID, /v/ID, /live/ID
        for prefix in ("/shorts/", "/embed/", "/v/", "/live/"):
            if path.startswith(prefix):
                segment = path[len(prefix):].split("/")[0].split("?")[0]
                if segment:
                    return segment
        return ""

    return ""


def fetch_youtube_transcript(url: str) -> FetchedContent:
    """Fetch transcript for a YouTube video via youtube-transcript-api."""
    video_id = extract_youtube_id(url)
    if not video_id:
        logging.info("Not a YouTube video URL, skipping transcript: %s", url)
        return FetchedContent(text="")

    api = YouTubeTranscriptApi()
    try:
        transcript = api.fetch(video_id, languages=["en"])
    except Exception:
        try:
            transcript = api.fetch(video_id)
        except Exception as exc:
            logging.warning("YouTube transcript unavailable for %s: %s", url, exc)
            return FetchedContent(text="")

    text = " ".join(entry.text for entry in transcript)
    if len(text) > HN_ARTICLE_CONTENT_MAX_CHARS:
        text = text[:HN_ARTICLE_CONTENT_MAX_CHARS] + "..."
    logging.info("Fetched YouTube transcript (%d chars) for %s", len(text), url)
    return FetchedContent(text=text)


def fetch_github_content(url: str) -> FetchedContent:
    """Fetch content from GitHub URLs via REST API / GraphQL."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    segments = [s for s in path.split("/") if s]

    try:
        if host == "gist.github.com" and len(segments) >= 2:
            return _fetch_github_gist(segments[-1])

        if host == "raw.githubusercontent.com":
            return _fetch_raw_github(url)

        if host != "github.com":
            return FetchedContent(text="")

        if len(segments) < 2:
            return FetchedContent(text="")

        owner, repo = segments[0], segments[1]

        if len(segments) >= 4 and segments[2] == "issues" and segments[3].isdigit():
            return _fetch_github_issue(owner, repo, segments[3])

        if len(segments) >= 4 and segments[2] == "pull" and segments[3].isdigit():
            return _fetch_github_pr(owner, repo, segments[3])

        if len(segments) >= 4 and segments[2] == "discussions" and segments[3].isdigit():
            return _fetch_github_discussion(owner, repo, int(segments[3]))

        if len(segments) >= 4 and segments[2] == "commit":
            return _fetch_github_commit(owner, repo, segments[3])

        if len(segments) >= 5 and segments[2] == "releases" and segments[3] == "tag":
            return _fetch_github_release(owner, repo, "/".join(segments[4:]))

        if len(segments) == 3 and segments[2] == "releases":
            return _fetch_github_latest_release(owner, repo)

        if len(segments) >= 5 and segments[2] == "security" and segments[3] == "advisories":
            return _fetch_github_advisory(owner, repo, segments[4])

        if len(segments) >= 5 and segments[2] == "blob":
            ref = segments[3]
            file_path = "/".join(segments[4:])
            if file_path.lower().endswith(".pdf"):
                raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{file_path}"
                return fetch_pdf_content(raw_url)
            return _fetch_github_file(owner, repo, file_path, ref)

        if len(segments) >= 5 and segments[2] == "tree":
            ref = segments[3]
            dir_path = "/".join(segments[4:])
            return _fetch_github_directory_readme(owner, repo, dir_path, ref)

        if len(segments) == 2:
            return _fetch_github_readme(owner, repo)

        return FetchedContent(text="")

    except Exception as exc:
        logging.warning("GitHub fetch failed for %s: %s", url, exc)
        return FetchedContent(text="")


def _fetch_github_readme(owner: str, repo: str) -> FetchedContent:
    import base64
    data = github_api_get(f"/repos/{owner}/{repo}/readme")
    if not data:
        return FetchedContent(text="")
    content = base64.b64decode(data.get("content", "")).decode("utf-8", errors="replace")
    if len(content) > HN_ARTICLE_CONTENT_MAX_CHARS:
        content = content[:HN_ARTICLE_CONTENT_MAX_CHARS] + "..."
    logging.info("Fetched GitHub README for %s/%s (%d chars)", owner, repo, len(content))
    return FetchedContent(text=content)


def _fetch_github_issue(owner: str, repo: str, number: str) -> FetchedContent:
    data = github_api_get(f"/repos/{owner}/{repo}/issues/{number}")
    if not data:
        return FetchedContent(text="")
    text = f"Issue: {data.get('title', '')}\n\n{data.get('body', '') or ''}"
    logging.info("Fetched GitHub issue %s/%s#%s (%d chars)", owner, repo, number, len(text))
    return FetchedContent(text=text[:HN_ARTICLE_CONTENT_MAX_CHARS])


def _fetch_github_pr(owner: str, repo: str, number: str) -> FetchedContent:
    data = github_api_get(f"/repos/{owner}/{repo}/pulls/{number}")
    if not data:
        return FetchedContent(text="")
    text = f"Pull Request: {data.get('title', '')}\n\n{data.get('body', '') or ''}"
    logging.info("Fetched GitHub PR %s/%s#%s (%d chars)", owner, repo, number, len(text))
    return FetchedContent(text=text[:HN_ARTICLE_CONTENT_MAX_CHARS])


def _fetch_github_discussion(owner: str, repo: str, number: int) -> FetchedContent:
    query = """
    query {
      repository(owner: "%s", name: "%s") {
        discussion(number: %d) {
          title
          body
        }
      }
    }
    """ % (owner, repo, number)
    data = github_graphql(query)
    disc = data.get("data", {}).get("repository", {}).get("discussion")
    if not disc:
        return FetchedContent(text="")
    text = f"Discussion: {disc.get('title', '')}\n\n{disc.get('body', '') or ''}"
    logging.info("Fetched GitHub discussion %s/%s#%d (%d chars)", owner, repo, number, len(text))
    return FetchedContent(text=text[:HN_ARTICLE_CONTENT_MAX_CHARS])


def _fetch_github_commit(owner: str, repo: str, sha: str) -> FetchedContent:
    data = github_api_get(f"/repos/{owner}/{repo}/commits/{sha}")
    if not data:
        return FetchedContent(text="")
    commit = data.get("commit", {})
    message = commit.get("message", "")
    files = [f.get("filename", "") for f in data.get("files", [])]
    stats = data.get("stats", {})
    text = f"Commit: {message}\n\nFiles changed: {', '.join(files[:20])}\nStats: +{stats.get('additions', 0)} -{stats.get('deletions', 0)}"
    logging.info("Fetched GitHub commit %s/%s@%s (%d chars)", owner, repo, sha[:8], len(text))
    return FetchedContent(text=text[:HN_ARTICLE_CONTENT_MAX_CHARS])


def _fetch_github_release(owner: str, repo: str, tag: str) -> FetchedContent:
    data = github_api_get(f"/repos/{owner}/{repo}/releases/tags/{tag}")
    if not data:
        return FetchedContent(text="")
    text = f"Release: {data.get('name', '') or tag}\n\n{data.get('body', '') or ''}"
    logging.info("Fetched GitHub release %s/%s@%s (%d chars)", owner, repo, tag, len(text))
    return FetchedContent(text=text[:HN_ARTICLE_CONTENT_MAX_CHARS])


def _fetch_github_latest_release(owner: str, repo: str) -> FetchedContent:
    data = github_api_get(f"/repos/{owner}/{repo}/releases/latest")
    if not data:
        return FetchedContent(text="")
    text = f"Release: {data.get('name', '') or data.get('tag_name', '')}\n\n{data.get('body', '') or ''}"
    logging.info("Fetched GitHub latest release for %s/%s (%d chars)", owner, repo, len(text))
    return FetchedContent(text=text[:HN_ARTICLE_CONTENT_MAX_CHARS])


def _fetch_github_advisory(owner: str, repo: str, advisory_id: str) -> FetchedContent:
    data = github_api_get(f"/repos/{owner}/{repo}/security-advisories/{advisory_id}")
    if not data:
        return FetchedContent(text="")
    severity = data.get("severity", "unknown")
    text = f"Security Advisory ({severity}): {data.get('summary', '')}\n\n{data.get('description', '') or ''}"
    logging.info("Fetched GitHub advisory %s/%s/%s (%d chars)", owner, repo, advisory_id, len(text))
    return FetchedContent(text=text[:HN_ARTICLE_CONTENT_MAX_CHARS])


def _fetch_github_file(owner: str, repo: str, file_path: str, ref: str) -> FetchedContent:
    import base64
    data = github_api_get(f"/repos/{owner}/{repo}/contents/{file_path}?ref={ref}")
    if not data or not isinstance(data, dict):
        return FetchedContent(text="")
    content = base64.b64decode(data.get("content", "")).decode("utf-8", errors="replace")
    if len(content) > HN_ARTICLE_CONTENT_MAX_CHARS:
        content = content[:HN_ARTICLE_CONTENT_MAX_CHARS] + "..."
    logging.info("Fetched GitHub file %s/%s/%s (%d chars)", owner, repo, file_path, len(content))
    return FetchedContent(text=content)


def _fetch_github_directory_readme(owner: str, repo: str, dir_path: str, ref: str) -> FetchedContent:
    import base64
    data = github_api_get(f"/repos/{owner}/{repo}/readme/{dir_path}?ref={ref}")
    if data and isinstance(data, dict) and data.get("content"):
        content = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
        if len(content) > HN_ARTICLE_CONTENT_MAX_CHARS:
            content = content[:HN_ARTICLE_CONTENT_MAX_CHARS] + "..."
        logging.info("Fetched GitHub directory README for %s/%s/%s (%d chars)", owner, repo, dir_path, len(content))
        return FetchedContent(text=content)
    listing = github_api_get(f"/repos/{owner}/{repo}/contents/{dir_path}?ref={ref}")
    if listing and isinstance(listing, list):
        files = [f"{item['name']} ({item['type']}, {item.get('size', 0)}B)" for item in listing[:50]]
        text = f"Directory listing for {dir_path}:\n" + "\n".join(files)
        return FetchedContent(text=text[:HN_ARTICLE_CONTENT_MAX_CHARS])
    return FetchedContent(text="")


def _fetch_raw_github(url: str) -> FetchedContent:
    """Fetch raw.githubusercontent.com content, routing PDFs to the PDF fetcher."""
    parsed = urlparse(url)
    if parsed.path.lower().endswith(".pdf"):
        return fetch_pdf_content(url)
    try:
        resp = retry_fetch(lambda: requests.get(url, timeout=30))
        text = resp.text
        if len(text) > HN_ARTICLE_CONTENT_MAX_CHARS:
            text = text[:HN_ARTICLE_CONTENT_MAX_CHARS] + "..."
        logging.info("Fetched raw GitHub content for %s (%d chars)", url, len(text))
        return FetchedContent(text=text)
    except Exception as exc:
        logging.warning("Raw GitHub fetch failed for %s: %s", url, exc)
        return FetchedContent(text="")


def _fetch_github_gist(gist_id: str) -> FetchedContent:
    data = github_api_get(f"/gists/{gist_id}")
    if not data:
        return FetchedContent(text="")
    files = data.get("files", {})
    parts = []
    for name, info in files.items():
        content = info.get("content", "")
        parts.append(f"--- {name} ---\n{content}")
    text = "\n\n".join(parts)
    if len(text) > HN_ARTICLE_CONTENT_MAX_CHARS:
        text = text[:HN_ARTICLE_CONTENT_MAX_CHARS] + "..."
    logging.info("Fetched GitHub gist %s (%d chars)", gist_id, len(text))
    return FetchedContent(text=text)


def normalize_text(value: str) -> str:
    """Normalize whitespace in text."""
    if not value:
        return ""
    return " ".join(value.split())


def format_date_display(day: date) -> str:
    """Format a date for page titles."""
    return day.strftime("%B %d, %Y")


def extract_domain(url: str) -> str:
    """Extract hostname domain from URL."""
    if not url:
        return ""
    parsed = urlparse(url)
    host = parsed.netloc.lower().strip()
    if host.startswith("www."):
        host = host[4:]
    return host


def summary_is_fresh(generated_at: datetime, target_day: date) -> bool:
    """Return True if summary age is under the refresh threshold."""
    age_days = (target_day - generated_at.date()).days
    return age_days < SUMMARY_REFRESH_DAYS




def get_db_connection() -> psycopg.Connection:
    """Connect to Postgres."""
    database_url = os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL)
    conn = psycopg.connect(database_url)
    conn.autocommit = True
    return conn


def init_db(conn: psycopg.Connection) -> None:
    """Create schema if needed."""
    statements = [
        """
        CREATE TABLE IF NOT EXISTS app_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS gh_repos (
            id BIGSERIAL PRIMARY KEY,
            full_name TEXT NOT NULL UNIQUE,
            url TEXT NOT NULL,
            description TEXT,
            language TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS gh_runs (
            id BIGSERIAL PRIMARY KEY,
            run_date DATE NOT NULL,
            period TEXT NOT NULL CHECK (period IN ('daily', 'weekly', 'monthly', 'slow_burner')),
            source TEXT NOT NULL DEFAULT 'live',
            fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            repo_count INTEGER NOT NULL DEFAULT 0,
            response_html TEXT,
            UNIQUE (run_date, period)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS gh_entries (
            id BIGSERIAL PRIMARY KEY,
            run_id BIGINT NOT NULL REFERENCES gh_runs(id) ON DELETE CASCADE,
            repo_id BIGINT NOT NULL REFERENCES gh_repos(id) ON DELETE CASCADE,
            rank INTEGER NOT NULL,
            stars_text TEXT,
            period_stars_text TEXT,
            description TEXT,
            language TEXT,
            UNIQUE (run_id, repo_id),
            UNIQUE (run_id, rank)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS gh_summaries (
            id BIGSERIAL PRIMARY KEY,
            repo_id BIGINT NOT NULL REFERENCES gh_repos(id) ON DELETE CASCADE,
            model TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            summary_text TEXT NOT NULL,
            readme_hash TEXT,
            generated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS hn_items (
            id BIGINT PRIMARY KEY,
            title TEXT NOT NULL,
            url TEXT,
            author TEXT,
            score INTEGER,
            comment_count INTEGER,
            item_time TIMESTAMPTZ,
            text TEXT,
            item_type TEXT,
            article_content TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS hn_runs (
            id BIGSERIAL PRIMARY KEY,
            run_date DATE NOT NULL,
            feed TEXT NOT NULL DEFAULT 'topstories',
            source TEXT NOT NULL DEFAULT 'live',
            fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            item_count INTEGER NOT NULL DEFAULT 0,
            UNIQUE (run_date, feed)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS hn_entries (
            id BIGSERIAL PRIMARY KEY,
            run_id BIGINT NOT NULL REFERENCES hn_runs(id) ON DELETE CASCADE,
            item_id BIGINT NOT NULL REFERENCES hn_items(id) ON DELETE CASCADE,
            rank INTEGER NOT NULL,
            UNIQUE (run_id, item_id),
            UNIQUE (run_id, rank)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS hn_summaries (
            id BIGSERIAL PRIMARY KEY,
            item_id BIGINT NOT NULL REFERENCES hn_items(id) ON DELETE CASCADE,
            model TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            summary_text TEXT NOT NULL,
            generated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS hn_comment_analyses (
            id BIGSERIAL PRIMARY KEY,
            item_id BIGINT NOT NULL REFERENCES hn_items(id) ON DELETE CASCADE,
            model TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            sample_size INTEGER NOT NULL,
            sampled_comments INTEGER NOT NULL,
            total_comments INTEGER NOT NULL,
            analysis_text TEXT NOT NULL,
            generated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS hn_takes (
            id                BIGSERIAL PRIMARY KEY,
            run_date          DATE NOT NULL,
            model             TEXT NOT NULL,
            prompt_version    TEXT NOT NULL,
            take_md           TEXT NOT NULL,
            context_input     TEXT,
            reasoning_summary TEXT,
            used_stories      TEXT,
            generated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        ALTER TABLE hn_takes ADD COLUMN IF NOT EXISTS context_input TEXT
        """,
        """
        ALTER TABLE hn_takes ADD COLUMN IF NOT EXISTS reasoning_summary TEXT
        """,
        """
        ALTER TABLE hn_takes ADD COLUMN IF NOT EXISTS used_stories TEXT
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS hn_takes_day_ver
            ON hn_takes (run_date, model, prompt_version)
        """,
        """
        CREATE TABLE IF NOT EXISTS gh_trending_snapshots (
            id BIGSERIAL PRIMARY KEY,
            scraped_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            period TEXT NOT NULL CHECK (period IN ('daily', 'weekly', 'monthly')),
            rank INTEGER NOT NULL,
            repo_name TEXT NOT NULL,
            url TEXT NOT NULL,
            description TEXT,
            language TEXT,
            stars_text TEXT,
            period_stars_text TEXT
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_gh_trending_snapshots_scraped
            ON gh_trending_snapshots(scraped_at)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_gh_entries_repo_id ON gh_entries(repo_id)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_gh_runs_period_date ON gh_runs(period, run_date)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_gh_summaries_repo_generated ON gh_summaries(repo_id, generated_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_hn_entries_item_id ON hn_entries(item_id)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_hn_runs_feed_date ON hn_runs(feed, run_date)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_hn_summaries_item_generated ON hn_summaries(item_id, generated_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_hn_comment_analyses_item_generated
            ON hn_comment_analyses(item_id, generated_at DESC)
        """,
        """
        ALTER TABLE hn_items ADD COLUMN IF NOT EXISTS article_content TEXT
        """,
        """
        ALTER TABLE hn_comment_analyses ADD COLUMN IF NOT EXISTS outline TEXT
        """,
    ]

    with conn.cursor() as cur:
        for statement in statements:
            cur.execute(statement)
    rising.init_tables(conn)


def get_app_meta(conn: psycopg.Connection, key: str) -> str | None:
    """Read metadata value by key."""
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM app_meta WHERE key = %s", (key,))
        row = cur.fetchone()
    if not row:
        return None
    return row[0]


def set_app_meta(conn: psycopg.Connection, key: str, value: str) -> None:
    """Upsert metadata value."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO app_meta (key, value)
            VALUES (%s, %s)
            ON CONFLICT (key)
            DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """,
            (key, value),
        )


def acquire_run_lock(conn: psycopg.Connection) -> bool:
    """Prevent overlapping runs."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (RUN_LOCK_KEY,))
        locked = bool(cur.fetchone()[0])

    if not locked:
        logging.warning("Another digest run is already active. Exiting.")
    return locked


def release_run_lock(conn: psycopg.Connection) -> None:
    """Release advisory lock."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_unlock(%s)", (RUN_LOCK_KEY,))


def scrape_trending_repos(period: str) -> list[dict]:
    """Scrape GitHub Trending repositories for a period."""
    if period not in GITHUB_PERIODS:
        raise ValueError(f"Unsupported GitHub period: {period}")

    logging.info("Fetching GitHub trending page (%s)", period)
    headers = {"User-Agent": "Mozilla/5.0 (compatible; TrendingDigest/2.0)"}
    response = requests.get(GITHUB_TRENDING_BASE_URL.format(period=period), headers=headers, timeout=30)
    response.raise_for_status()

    raw_html = response.text
    soup = BeautifulSoup(raw_html, "html.parser")
    repos = []
    limit = GITHUB_FETCH_LIMITS.get(period, 10)

    for rank, article in enumerate(soup.select("article.Box-row")[:limit], start=1):
        repo_link = article.select_one("h2 a")
        if not repo_link:
            continue

        repo_path = normalize_text(repo_link.get("href", "")).strip("/")
        if not repo_path:
            continue

        description_elem = article.select_one("p")
        language_elem = article.select_one("[itemprop='programmingLanguage']")
        stars_elem = article.select_one("a[href$='/stargazers']")
        period_stars_elem = article.select_one("span.d-inline-block.float-sm-right")

        description = normalize_text(description_elem.get_text(" ", strip=True)) if description_elem else "No description"
        language = normalize_text(language_elem.get_text(" ", strip=True)) if language_elem else "Unknown"
        stars = normalize_text(stars_elem.get_text(" ", strip=True)) if stars_elem else "N/A"
        period_stars = normalize_text(period_stars_elem.get_text(" ", strip=True)) if period_stars_elem else ""

        repos.append(
            {
                "rank": rank,
                "name": repo_path,
                "url": f"https://github.com/{repo_path}",
                "description": description,
                "language": language,
                "stars": stars,
                "period_stars": period_stars,
            }
        )

    if not soup.select_one("footer"):
        logging.warning("GitHub %s page appears truncated (no footer found)", period)

    logging.info("GitHub %s scrape returned %d repositories", period, len(repos))
    return repos, raw_html


def clean_readme_content(readme_text: str) -> str:
    """Strip common non-text README content before summarization."""
    lines = readme_text.split("\n")
    cleaned_lines = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("!["):
            continue
        if "shields.io" in stripped or "badge" in stripped.lower():
            continue
        if stripped.startswith("<") and ">" in stripped:
            continue
        if re.match(r"^\[.*\]\(https?://.*\)$", stripped):
            continue
        if re.match(r"^[-=_]{3,}$", stripped):
            continue
        if re.match(r"^\|[-:| ]+\|$", stripped):
            continue

        stripped = re.sub(r"!\[.*?\]\(.*?\)", "", stripped)
        stripped = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", stripped)
        stripped = re.sub(r"<[^>]+>", "", stripped)
        stripped = re.sub(r"\*\*([^*]+)\*\*", r"\1", stripped)
        stripped = re.sub(r"\*([^*]+)\*", r"\1", stripped)
        stripped = re.sub(r"__([^_]+)__", r"\1", stripped)
        stripped = re.sub(r"_([^_]+)_", r"\1", stripped)
        stripped = re.sub(r"`([^`]+)`", r"\1", stripped)

        stripped = normalize_text(stripped)
        if stripped and len(stripped) > 2:
            cleaned_lines.append(stripped)

    return "\n".join(cleaned_lines)


def fetch_readme(repo_path: str) -> str:
    """Fetch README content for a repository from likely default branches."""
    readme_urls = [
        f"https://raw.githubusercontent.com/{repo_path}/main/README.md",
        f"https://raw.githubusercontent.com/{repo_path}/master/README.md",
        f"https://raw.githubusercontent.com/{repo_path}/main/readme.md",
        f"https://raw.githubusercontent.com/{repo_path}/master/readme.md",
        f"https://raw.githubusercontent.com/{repo_path}/main/README.rst",
        f"https://raw.githubusercontent.com/{repo_path}/master/README.rst",
    ]

    for url in readme_urls:
        try:
            response = requests.get(url, timeout=12)
            if response.status_code == 200:
                return response.text
        except requests.RequestException:
            continue
    return ""


def generate_gh_summary(repo_name: str, description: str, readme_content: str) -> str:
    """Generate two-paragraph repository summary."""
    cleaned_readme = clean_readme_content(readme_content)
    if len(cleaned_readme) > 8000:
        cleaned_readme = cleaned_readme[:8000] + "..."

    prompt = f"""Analyze this GitHub repository and provide a two-paragraph summary.

Repository: {repo_name}
Description: {description}

README content:
{cleaned_readme}

Write exactly two paragraphs:
1. First paragraph: Explain what this project does, key features, and how it works technically.
2. Second paragraph: Explain who would benefit from this project and why it is trending.

Keep each paragraph concise (5-6 sentences). Use a professional, informative tone."""

    try:
        return openai_text.generate(prompt)
    except Exception as exc:
        logging.exception("GitHub summary generation failed for %s: %s", repo_name, exc)
        return ""


def classify_url(url: str) -> str:
    """Classify a URL into a content type for fetcher dispatch."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()

    if path.endswith(".pdf"):
        return "pdf"
    if "arxiv.org" in host:
        if "/abs/" in parsed.path or "/pdf/" in parsed.path:
            return "pdf"
    if host in ("raw.githubusercontent.com",):
        return "github"
    if host.removeprefix("www.").removeprefix("m.").removeprefix("music.") in ("youtube.com", "youtu.be"):
        return "youtube"
    if host in ("github.com", "gist.github.com"):
        return "github"
    return "html"


def _rewrite_arxiv_to_pdf(url: str) -> str:
    """Convert arxiv abstract URL to PDF URL."""
    return url.replace("/abs/", "/pdf/")


def fetch_article_content(url: str) -> FetchedContent:
    """Fetch article content, dispatching to specialized fetchers by URL type.

    Routes PDFs, YouTube, GitHub, and arxiv URLs to dedicated fetchers.
    Falls back to the existing Puppeteer + trafilatura pipeline for HTML.
    """
    if not url:
        return FetchedContent(text="")

    url_type = classify_url(url)

    if url_type == "pdf":
        if "arxiv.org/abs/" in url:
            url = _rewrite_arxiv_to_pdf(url)
        return fetch_pdf_content(url)

    if url_type == "youtube":
        return fetch_youtube_transcript(url)

    if url_type == "github":
        return fetch_github_content(url)

    # HTML path — existing Puppeteer + trafilatura pipeline
    return _fetch_html_content(url)


def _fetch_html_content(url: str) -> FetchedContent:
    """Fetch HTML article content via Puppeteer + trafilatura (original pipeline)."""
    html_content: str | None = None

    parsed = urlparse(url)
    is_nytimes = parsed.hostname and parsed.hostname.endswith("nytimes.com")
    fetcher_url = NYTIMES_FETCHER_URL if is_nytimes else LOCAL_FETCHER_URL

    try:
        resp = requests.get(fetcher_url, params={"url": url}, timeout=90)
        resp.raise_for_status()
        html_content = resp.text
        logging.info("Fetched article HTML via %s fetcher for %s (%d bytes)",
                     "nytimes" if is_nytimes else "local", url, len(html_content))
    except Exception as exc:
        logging.warning("Local fetcher unavailable for %s: %s — falling back to trafilatura", url, exc)

    if not html_content:
        try:
            html_content = trafilatura.fetch_url(url)
            if html_content:
                logging.info("Fetched article HTML via trafilatura for %s (%d bytes)", url, len(html_content))
        except Exception as exc:
            logging.warning("trafilatura fetch failed for %s: %s", url, exc)

    if not html_content:
        return FetchedContent(text="")

    metadata = trafilatura.bare_extraction(html_content, with_metadata=True)
    body_text = trafilatura.extract(html_content, include_comments=False, favor_recall=True) or ""

    article_title = ""
    if metadata:
        meta_dict = metadata if isinstance(metadata, dict) else metadata.as_dict()
        article_title = meta_dict.get("title") or ""

    if article_title and body_text:
        content = f"{article_title}.\n\n{body_text}"
    elif body_text:
        content = body_text
    else:
        content = article_title

    if len(content) > HN_ARTICLE_CONTENT_MAX_CHARS:
        content = content[:HN_ARTICLE_CONTENT_MAX_CHARS] + "..."

    return FetchedContent(text=content)


def generate_hn_summary(item: dict, file_path: str = "") -> str:
    """Generate two-paragraph story summary for Hacker News item."""
    raw_text = item.get("text") or ""
    cleaned_text = normalize_text(BeautifulSoup(raw_text, "html.parser").get_text(" ", strip=True)) if raw_text else ""
    if len(cleaned_text) > 5000:
        cleaned_text = cleaned_text[:5000] + "..."

    article_content = item.get("article_content") or ""
    has_any_content = bool(cleaned_text or article_content)

    title = item.get("title", "")
    url = item.get("url", "")
    author = item.get("author", "")
    score = item.get("score", 0)
    comments = item.get("comment_count", 0)

    prompt = f"""Summarize this Hacker News story in exactly one concise paragraph.

Title: {title}
Source URL: {url or 'N/A'}
Author: {author}
Points: {score}
Comments: {comments}
Story self-text (if available):
{cleaned_text or 'N/A'}
Article content (fetched from source URL):
{article_content or 'Could not fetch article content.'}

Write exactly one paragraph explaining what the story is about, the key technical/business context, and why it is important.
{"NOTE: Article content could not be fetched. Start your summary with 'Could not fetch article content.' then do your best based on the title and URL alone." if not has_any_content else ""}
Keep the paragraph concise (4-5 sentences) and avoid hype."""

    try:
        # A fetched PDF/image goes along as a file part for direct analysis.
        try:
            return openai_text.generate(prompt, file_path=file_path or None)
        except Exception as exc:
            if not file_path:
                raise
            logging.warning("Summary with attached file failed for item %s: %s — using text only", item.get("item_id"), exc)
            return openai_text.generate(prompt)
    except Exception as exc:
        logging.exception("Hacker News summary generation failed for item %s: %s", item.get("item_id"), exc)
        return ""


def store_gh_period_run(conn: psycopg.Connection, run_day: date, period: str, repos: list[dict], source: str = "live", response_html: str | None = None) -> int:
    """Upsert one GitHub period run and replace its entries."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO gh_runs (run_date, period, source, repo_count, response_html)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (run_date, period)
            DO UPDATE SET source = EXCLUDED.source, fetched_at = NOW(), repo_count = EXCLUDED.repo_count, response_html = EXCLUDED.response_html
            RETURNING id
            """,
            (run_day, period, source, len(repos), response_html),
        )
        run_id = cur.fetchone()[0]

        cur.execute("DELETE FROM gh_entries WHERE run_id = %s", (run_id,))

        for fallback_rank, repo in enumerate(repos, start=1):
            rank = int(repo.get("rank") or fallback_rank)
            name = normalize_text(repo.get("name") or "")
            if not name:
                continue

            url = normalize_text(repo.get("url") or f"https://github.com/{name}")
            description = normalize_text(repo.get("description") or "No description")
            language = normalize_text(repo.get("language") or "Unknown")
            stars = normalize_text(repo.get("stars") or "N/A")
            period_stars = normalize_text(repo.get("period_stars") or "")

            cur.execute(
                """
                INSERT INTO gh_repos (full_name, url, description, language)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (full_name)
                DO UPDATE SET
                    url = EXCLUDED.url,
                    description = CASE
                        WHEN EXCLUDED.description <> 'No description' THEN EXCLUDED.description
                        ELSE gh_repos.description
                    END,
                    language = CASE
                        WHEN EXCLUDED.language <> 'Unknown' THEN EXCLUDED.language
                        ELSE gh_repos.language
                    END,
                    updated_at = NOW()
                RETURNING id
                """,
                (name, url, description, language),
            )
            repo_id = cur.fetchone()[0]
            repo["repo_id"] = repo_id

            cur.execute(
                """
                INSERT INTO gh_entries
                    (run_id, repo_id, rank, stars_text, period_stars_text, description, language)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (run_id, repo_id, rank, stars, period_stars, description, language),
            )

    logging.info("Stored GitHub %s run for %s with %d repos", period, run_day.isoformat(), len(repos))
    return run_id


def store_gh_snapshot(conn: psycopg.Connection, period: str, repos: list[dict]) -> int:
    """Store a timestamped snapshot of GitHub trending repos (no upsert, always inserts)."""
    now = datetime.now(timezone.utc)
    count = 0
    with conn.cursor() as cur:
        for repo in repos:
            cur.execute(
                """
                INSERT INTO gh_trending_snapshots
                    (scraped_at, period, rank, repo_name, url, description, language, stars_text, period_stars_text)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    now,
                    period,
                    int(repo.get("rank") or 0),
                    normalize_text(repo.get("name") or ""),
                    normalize_text(repo.get("url") or ""),
                    normalize_text(repo.get("description") or ""),
                    normalize_text(repo.get("language") or ""),
                    normalize_text(repo.get("stars") or ""),
                    normalize_text(repo.get("period_stars") or ""),
                ),
            )
            count += 1
    logging.info("Snapshot: stored %d GitHub %s repos at %s", count, period, now.isoformat())
    return count


def store_hn_run(conn: psycopg.Connection, run_day: date, items: list[dict], source: str = "live") -> int:
    """Upsert one Hacker News run and replace its entries."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO hn_runs (run_date, feed, source, item_count)
            VALUES (%s, 'topstories', %s, %s)
            ON CONFLICT (run_date, feed)
            DO UPDATE SET source = EXCLUDED.source, fetched_at = NOW(), item_count = EXCLUDED.item_count
            RETURNING id
            """,
            (run_day, source, len(items)),
        )
        run_id = cur.fetchone()[0]

        cur.execute("DELETE FROM hn_entries WHERE run_id = %s", (run_id,))

        for fallback_rank, item in enumerate(items, start=1):
            rank = int(item.get("rank") or fallback_rank)
            item_id = int(item.get("item_id"))
            item_time_unix = item.get("item_time")
            item_time = (
                datetime.fromtimestamp(item_time_unix, tz=timezone.utc)
                if isinstance(item_time_unix, (int, float)) and item_time_unix > 0
                else None
            )

            cur.execute(
                """
                INSERT INTO hn_items
                    (id, title, url, author, score, comment_count, item_time, text, item_type)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (id)
                DO UPDATE SET
                    title = EXCLUDED.title,
                    url = EXCLUDED.url,
                    author = EXCLUDED.author,
                    score = EXCLUDED.score,
                    comment_count = EXCLUDED.comment_count,
                    item_time = EXCLUDED.item_time,
                    text = EXCLUDED.text,
                    item_type = EXCLUDED.item_type,
                    updated_at = NOW()
                """,
                (
                    item_id,
                    normalize_text(item.get("title") or "Untitled"),
                    normalize_text(item.get("url") or ""),
                    normalize_text(item.get("author") or "unknown"),
                    int(item.get("score") or 0),
                    int(item.get("comment_count") or 0),
                    item_time,
                    item.get("text") or "",
                    normalize_text(item.get("item_type") or "story"),
                ),
            )

            cur.execute(
                """
                INSERT INTO hn_entries (run_id, item_id, rank)
                VALUES (%s, %s, %s)
                """,
                (run_id, item_id, rank),
            )

    logging.info("Stored Hacker News run for %s with %d stories", run_day.isoformat(), len(items))
    return run_id


def get_latest_gh_summary(conn: psycopg.Connection, repo_id: int) -> dict | None:
    """Fetch latest GitHub summary for a repo (from any prompt version)."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT summary_text, generated_at
            FROM gh_summaries
            WHERE repo_id = %s
            ORDER BY generated_at DESC
            LIMIT 1
            """,
            (repo_id,),
        )
        return cur.fetchone()


def cache_gh_summary(
    conn: psycopg.Connection,
    repo_id: int,
    summary_text: str,
    readme_hash: str,
    generated_at: datetime | None = None,
) -> None:
    """Insert GitHub summary row."""
    stamp = generated_at or datetime.now(tz=timezone.utc)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO gh_summaries (repo_id, model, prompt_version, summary_text, readme_hash, generated_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (repo_id, SUMMARY_MODEL, GH_SUMMARY_PROMPT_VERSION, summary_text, readme_hash, stamp),
        )


def cache_gh_summary_if_missing(conn: psycopg.Connection, repo_id: int, summary_text: str, summary_day: date) -> None:
    """Insert one backfilled summary per repo/day if absent."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT 1
            FROM gh_summaries
            WHERE repo_id = %s
              AND model = %s
              AND prompt_version = %s
              AND DATE(generated_at) = %s
            LIMIT 1
            """,
            (repo_id, SUMMARY_MODEL, GH_SUMMARY_PROMPT_VERSION, summary_day),
        )
        if cur.fetchone():
            return

    stamp = datetime.combine(summary_day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=12)
    cache_gh_summary(conn, repo_id, summary_text, readme_hash="", generated_at=stamp)


def get_or_generate_gh_summary(conn: psycopg.Connection, repo: dict, run_day: date) -> str:
    """Return cached GitHub summary or generate a fresh one."""
    repo_id = int(repo["repo_id"])
    latest = get_latest_gh_summary(conn, repo_id)
    if latest and summary_is_fresh(latest["generated_at"], run_day):
        return latest["summary_text"]

    readme = fetch_readme(repo["name"])
    summary = generate_gh_summary(repo["name"], repo["description"], readme)
    if summary:
        readme_hash = hashlib.sha256(readme.encode("utf-8", errors="ignore")).hexdigest() if readme else ""
        cache_gh_summary(conn, repo_id, summary, readme_hash)
        return summary

    if latest:
        return latest["summary_text"]
    return ""


def get_latest_hn_summary(conn: psycopg.Connection, item_id: int) -> dict | None:
    """Fetch latest Hacker News summary for an item (from any prompt version)."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT summary_text, generated_at
            FROM hn_summaries
            WHERE item_id = %s
            ORDER BY generated_at DESC
            LIMIT 1
            """,
            (item_id,),
        )
        return cur.fetchone()


def cache_hn_summary(conn: psycopg.Connection, item_id: int, summary_text: str) -> None:
    """Insert Hacker News summary row."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO hn_summaries (item_id, model, prompt_version, summary_text, generated_at)
            VALUES (%s, %s, %s, %s, NOW())
            """,
            (item_id, SUMMARY_MODEL, HN_SUMMARY_PROMPT_VERSION, summary_text),
        )


def ensure_article_content(conn: psycopg.Connection, item: dict) -> str:
    """Fetch and cache article content if not already present.

    Returns a temp file path if the fetcher produced one (e.g. PDFs to attach to the summary call),
    or empty string otherwise. Caller is responsible for deleting the temp file.
    """
    url = item.get("url") or ""
    if not url or item.get("article_content"):
        return ""

    item_id = int(item["item_id"])

    # Check DB first
    with conn.cursor() as cur:
        cur.execute("SELECT article_content FROM hn_items WHERE id = %s", (item_id,))
        row = cur.fetchone()
        if row and row[0]:
            item["article_content"] = row[0]
            return ""

    fetched = fetch_article_content(url)
    if fetched.text:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE hn_items SET article_content = %s WHERE id = %s",
                (fetched.text, item_id),
            )
        item["article_content"] = fetched.text
        logging.info("Cached article content for item %s (%d chars)", item_id, len(fetched.text))

    return fetched.file_path


def get_or_generate_hn_summary(conn: psycopg.Connection, item: dict, run_day: date) -> str:
    """Return cached Hacker News summary or generate a fresh one."""
    item_id = int(item["item_id"])
    latest = get_latest_hn_summary(conn, item_id)
    if latest and summary_is_fresh(latest["generated_at"], run_day):
        return latest["summary_text"]

    file_path = ensure_article_content(conn, item)

    try:
        summary = generate_hn_summary(item, file_path=file_path)
        if summary:
            cache_hn_summary(conn, item_id, summary)
            return summary
    finally:
        if file_path:
            try:
                os.unlink(file_path)
            except OSError:
                pass

    if latest:
        return latest["summary_text"]
    return ""


def get_latest_hn_comment_analysis(conn: psycopg.Connection, item_id: int) -> dict | None:
    """Fetch latest comment analysis for a Hacker News item (from any prompt version)."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT analysis_text, sampled_comments, total_comments, generated_at
            FROM hn_comment_analyses
            WHERE item_id = %s
              AND model = %s
              AND prompt_version = %s
            ORDER BY generated_at DESC
            LIMIT 1
            """,
            (item_id, COMMENT_MODEL, HN_COMMENT_ANALYSIS_PROMPT_VERSION),
        )
        return cur.fetchone()


def cache_hn_comment_analysis(
    conn: psycopg.Connection,
    item_id: int,
    analysis_text: str,
    sampled_comments: int,
    total_comments: int,
    sample_size: int,
    outline: str,
) -> None:
    """Insert Hacker News comment analysis row.

    ``outline`` is the exact indented thread text sent to the model, persisted so
    a quote can later be diffed against its input for auditability.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO hn_comment_analyses
                (item_id, model, prompt_version, sample_size, sampled_comments, total_comments, analysis_text, outline, generated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
            """,
            (
                item_id,
                COMMENT_MODEL,
                HN_COMMENT_ANALYSIS_PROMPT_VERSION,
                sample_size,
                sampled_comments,
                total_comments,
                analysis_text,
                outline,
            ),
        )


def get_or_generate_hn_comment_analysis(conn: psycopg.Connection, item: dict, run_day: date) -> dict | None:
    """Return cached comment analysis or generate a fresh one for an HN item."""
    item_id = int(item["item_id"])
    latest = get_latest_hn_comment_analysis(conn, item_id)
    if latest and summary_is_fresh(latest["generated_at"], run_day):
        return {
            "analysis_text": latest["analysis_text"],
            "sampled_comments": int(latest["sampled_comments"]),
            "total_comments": int(latest["total_comments"]),
        }

    total_comments, comments = build_hn_comment_outline(item_id, int(item.get("comment_count") or 0))
    if not comments:
        return None

    outline = hn_comment_camps.render_outline(comments)
    analysis_text = hn_comment_camps.build_camps_analysis(
        title=str(item.get("title", "")),
        summary=str(item.get("summary", "")),
        outline=outline,
        max_camps=HN_COMMENT_ANALYSIS_MAX_CAMPS,
        max_quotes=HN_COMMENT_ANALYSIS_MAX_QUOTES,
    )
    if not analysis_text:
        if latest:
            return {
                "analysis_text": latest["analysis_text"],
                "sampled_comments": int(latest["sampled_comments"]),
                "total_comments": int(latest["total_comments"]),
            }
        return None

    cache_hn_comment_analysis(
        conn=conn,
        item_id=item_id,
        analysis_text=analysis_text,
        sampled_comments=len(comments),
        total_comments=total_comments,
        sample_size=len(comments),
        outline=outline,
    )
    return {
        "analysis_text": analysis_text,
        "sampled_comments": len(comments),
        "total_comments": total_comments,
    }


def get_gh_history_stats(conn: psycopg.Connection, repo_id: int, up_to_day: date) -> tuple[date | None, int, bool]:
    """Get earliest appearance, consecutive daily streak, and seen-before flag."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT gr.run_date
            FROM gh_entries ge
            JOIN gh_runs gr ON ge.run_id = gr.id
            WHERE ge.repo_id = %s
              AND gr.period = 'daily'
              AND gr.run_date <= %s
            ORDER BY gr.run_date
            """,
            (repo_id, up_to_day),
        )
        rows = cur.fetchall()

    if not rows:
        return None, 0, False

    dates = [row["run_date"] for row in rows]
    earliest = dates[0]
    seen_before = any(day < up_to_day for day in dates)

    if not seen_before:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT 1 FROM gh_entries ge
                JOIN gh_runs gr ON ge.run_id = gr.id
                WHERE ge.repo_id = %s AND gr.period = 'slow_burner'
                LIMIT 1
                """,
                (repo_id,),
            )
            seen_before = cur.fetchone() is not None

    streak = 0
    day_cursor = up_to_day
    date_set = set(dates)
    while day_cursor in date_set:
        streak += 1
        day_cursor -= timedelta(days=1)

    return earliest, streak, seen_before


def get_hn_history_stats(conn: psycopg.Connection, item_id: int, up_to_day: date) -> tuple[date | None, int, bool]:
    """Get earliest appearance, consecutive daily streak, and seen-before flag for HN item."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT hr.run_date
            FROM hn_entries he
            JOIN hn_runs hr ON he.run_id = hr.id
            WHERE he.item_id = %s
              AND hr.feed = 'topstories'
              AND hr.run_date <= %s
            ORDER BY hr.run_date
            """,
            (item_id, up_to_day),
        )
        rows = cur.fetchall()

    if not rows:
        return None, 0, False

    dates = [row["run_date"] for row in rows]
    earliest = dates[0]
    seen_before = any(day < up_to_day for day in dates)

    streak = 0
    day_cursor = up_to_day
    date_set = set(dates)
    while day_cursor in date_set:
        streak += 1
        day_cursor -= timedelta(days=1)

    return earliest, streak, seen_before


def list_gh_daily_entries(conn: psycopg.Connection, run_day: date) -> list[dict]:
    """List GitHub daily entries for one day."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT
                ge.rank,
                ge.repo_id,
                r.full_name AS name,
                r.url,
                COALESCE(ge.description, r.description, 'No description') AS description,
                COALESCE(ge.language, r.language, 'Unknown') AS language,
                COALESCE(ge.stars_text, 'N/A') AS stars,
                COALESCE(ge.period_stars_text, '') AS period_stars
            FROM gh_entries ge
            JOIN gh_runs gr ON ge.run_id = gr.id
            JOIN gh_repos r ON ge.repo_id = r.id
            WHERE gr.run_date = %s AND gr.period = 'daily'
            ORDER BY ge.rank
            """,
            (run_day,),
        )
        rows = [dict(row) for row in cur.fetchall()]

    if GH_DAILY_RENDER_LIMIT > 0:
        return rows[:GH_DAILY_RENDER_LIMIT]
    return rows


def list_hn_daily_entries(conn: psycopg.Connection, run_day: date) -> list[dict]:
    """List Hacker News daily entries for one day."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT
                he.rank,
                hi.id AS item_id,
                hi.title,
                hi.url,
                hi.author,
                hi.score,
                hi.comment_count,
                hi.item_time,
                hi.text,
                hi.article_content
            FROM hn_entries he
            JOIN hn_runs hr ON he.run_id = hr.id
            JOIN hn_items hi ON he.item_id = hi.id
            WHERE hr.run_date = %s AND hr.feed = 'topstories'
            ORDER BY he.rank
            """,
            (run_day,),
        )
        rows = [dict(row) for row in cur.fetchall()]

    if HN_DAILY_RENDER_LIMIT > 0:
        return rows[:HN_DAILY_RENDER_LIMIT]
    return rows


def list_gh_daily_dates(conn: psycopg.Connection) -> list[date]:
    """List all GitHub daily run dates."""
    with conn.cursor() as cur:
        cur.execute("SELECT run_date FROM gh_runs WHERE period = 'daily' ORDER BY run_date DESC")
        return [row[0] for row in cur.fetchall()]


def list_gh_slow_burners(conn: psycopg.Connection, run_day: date) -> list[dict]:
    """Find repos trending in weekly/monthly but not in today's daily top.

    Returns repos sorted by total appearances across weekly+monthly, excluding
    any repo that appears in today's daily results.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            WITH already_surfaced AS (
                SELECT DISTINCT ge.repo_id
                FROM gh_entries ge
                JOIN gh_runs gr ON ge.run_id = gr.id
                WHERE gr.period IN ('daily', 'slow_burner')
            ),
            wm_repos AS (
                SELECT
                    r.id AS repo_id,
                    r.full_name AS name,
                    r.url,
                    COALESCE(r.description, 'No description') AS description,
                    COALESCE(r.language, 'Unknown') AS language,
                    COUNT(DISTINCT CASE WHEN gr.period = 'weekly' THEN gr.run_date END) AS weekly_days,
                    COUNT(DISTINCT CASE WHEN gr.period = 'monthly' THEN gr.run_date END) AS monthly_days,
                    MAX(ge.stars_text) AS stars,
                    MAX(ge.period_stars_text) AS period_stars
                FROM gh_entries ge
                JOIN gh_runs gr ON ge.run_id = gr.id
                JOIN gh_repos r ON ge.repo_id = r.id
                WHERE gr.period IN ('weekly', 'monthly')
                  AND ge.repo_id NOT IN (SELECT repo_id FROM already_surfaced)
                GROUP BY r.id, r.full_name, r.url, r.description, r.language
            )
            SELECT * FROM wm_repos
            ORDER BY (weekly_days + monthly_days) DESC
            """,
        )
        return [dict(row) for row in cur.fetchall()]



def list_hn_daily_dates(conn: psycopg.Connection) -> list[date]:
    """List all Hacker News run dates."""
    with conn.cursor() as cur:
        cur.execute("SELECT run_date FROM hn_runs WHERE feed = 'topstories' ORDER BY run_date DESC")
        return [row[0] for row in cur.fetchall()]


def generate_summary_html(summary_text: str) -> str:
    """Render summary text as HTML paragraphs."""
    if not summary_text:
        return "<p><em>Summary not available.</em></p>"

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", summary_text) if p.strip()]
    if not paragraphs:
        return "<p><em>Summary not available.</em></p>"

    return "\n".join(f"<p>{html.escape(paragraph)}</p>" for paragraph in paragraphs)


def generate_bullet_paragraph_html(text: str) -> str:
    """Render bullet-like text as analysis paragraphs."""
    if not text:
        return "<p><em>Comment analysis not available.</em></p>"

    bullets: list[str] = []
    for raw_line in text.splitlines():
        line = normalize_text(raw_line)
        if not line:
            continue
        if line.startswith(("-", "*", "•")):
            # parse_bullets strips the glyph plus any leaked "Bullet N:" label.
            stripped = parse_bullets(line)
            cleaned = normalize_text(stripped[0]) if stripped else ""
            if cleaned:
                bullets.append(cleaned)

    if not bullets:
        fallback = [normalize_text(line) for line in text.splitlines() if normalize_text(line)]
        bullets = fallback[:4]

    if not bullets:
        return "<p><em>Comment analysis not available.</em></p>"

    return "\n".join(f"<p>{html.escape(bullet)}</p>" for bullet in bullets)


def render_comment_analysis_html(raw: str) -> str:
    """Render stored HN comment analysis: camps HTML for v3 JSON, else legacy bullets.

    Returns:
        Inner HTML for the Comment Analysis card body.
    """
    parsed = hn_comment_camps.parse_comment_analysis(raw)
    if parsed is not None:
        return hn_comment_camps.render_camps_html(parsed)
    return generate_bullet_paragraph_html(raw)


def render_hn_take_html(take_md: str | None, sources: list[dict] | None = None) -> str:
    """Render the daily HN Take column as a collapsible-open block.

    Section titles are '# '-prefixed (the synthesis prompt's convention); all
    other non-blank lines become paragraphs. ``sources`` is an optional list of
    {title, url} for stories the Take reliably drew on; when present they are
    listed as links below the prose. Returns '' for falsy input so the page
    renders unchanged.
    """
    text = (take_md or "").strip()
    if not text:
        return ""
    parts = []
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("# "):
            parts.append(f'<h3 class="take-head">{html.escape(line[2:].strip())}</h3>')
        else:
            parts.append(f"<p>{html.escape(line)}</p>")
    if sources:
        links = "".join(
            f'<li><a href="{html.escape(s["url"], quote=True)}" target="_blank" '
            f'rel="noopener noreferrer">{html.escape(s["title"])}</a></li>'
            for s in sources
        )
        parts.append(f'<div class="take-sources"><span>Sources</span><ul>{links}</ul></div>')
    return ('<section class="the-take"><details open>'
            f'<summary>The HN Take</summary>{"".join(parts)}</details></section>')


def generate_month_calendar(year: int, month: int, pages_set: set[str], link_prefix: str = "") -> str:
    """Generate one month of calendar HTML."""
    cal = calendar.Calendar(firstweekday=6)
    month_name = calendar.month_name[month]

    weeks_html = ""
    for week in cal.monthdayscalendar(year, month):
        days_html = ""
        for day in week:
            if day == 0:
                days_html += '<td class="empty"></td>'
                continue

            date_str = f"{year}-{month:02d}-{day:02d}"
            if date_str in pages_set:
                days_html += (
                    f'<td class="has-page" data-date="{date_str}"><a class="day-link" href="{link_prefix}{date_str}/" '
                    f'data-date="{date_str}">{day}</a></td>'
                )
            else:
                days_html += f'<td class="no-page">{day}</td>'

        weeks_html += f"<tr>{days_html}</tr>\n"

    return f"""
        <div class="month-calendar">
            <h3>{month_name} {year}</h3>
            <table>
                <thead>
                    <tr>
                        <th>Sun</th><th>Mon</th><th>Tue</th><th>Wed</th><th>Thu</th><th>Fri</th><th>Sat</th>
                    </tr>
                </thead>
                <tbody>
{weeks_html}
                </tbody>
            </table>
        </div>
"""


def build_calendar_html(page_dates: list[date], link_prefix: str = "") -> str:
    """Build full calendar markup from most recent month to oldest month."""
    today = date.today()
    pages_set = {day.isoformat() for day in page_dates}

    if page_dates:
        min_day = min(page_dates)
        max_day = max(max(page_dates), today)
    else:
        min_day = today
        max_day = today

    calendar_html = ""
    current = date(max_day.year, max_day.month, 1)
    end = date(min_day.year, min_day.month, 1)

    while current >= end:
        calendar_html += generate_month_calendar(current.year, current.month, pages_set, link_prefix=link_prefix)
        if current.month == 1:
            current = date(current.year - 1, 12, 1)
        else:
            current = date(current.year, current.month - 1, 1)

    return calendar_html


def generate_read_days_script(storage_key: str) -> str:
    """Generate JS to color calendar days already read in this browser."""
    return f"""
<script>
(() => {{
    const storageKey = {json.dumps(storage_key)};
    let stored = [];
    try {{
        stored = JSON.parse(localStorage.getItem(storageKey) || "[]");
        if (!Array.isArray(stored)) {{
            stored = [];
        }}
    }} catch (_err) {{
        stored = [];
    }}

    const readDays = new Set(stored);
    document.querySelectorAll("td.has-page[data-date]").forEach((cell) => {{
        if (readDays.has(cell.dataset.date)) {{
            cell.classList.add("read-day");
        }}
    }});
}})();
</script>
"""


def generate_gh_daily_script(day_str: str) -> str:
    """Generate JS for GH daily page behavior (mark read + collapse query)."""
    return f"""
<script>
(() => {{
    const readKey = {json.dumps(READ_DAYS_KEY_GH)};
    const dayStr = {json.dumps(day_str)};

    let stored = [];
    try {{
        stored = JSON.parse(localStorage.getItem(readKey) || "[]");
        if (!Array.isArray(stored)) {{
            stored = [];
        }}
    }} catch (_err) {{
        stored = [];
    }}

    if (!stored.includes(dayStr)) {{
        stored.push(dayStr);
        stored.sort();
        localStorage.setItem(readKey, JSON.stringify(stored));
    }}

    const collapseParam = new URLSearchParams(window.location.search).get("collapse_seen");
    const collapseSeen = collapseParam === "0" ? false : true;

    function setCollapsed(repoEl, collapsed) {{
        repoEl.classList.toggle("collapsed", collapsed);
        const button = repoEl.querySelector(".repo-toggle");
        if (button) {{
            button.textContent = collapsed ? "Show details" : "Hide details";
            button.setAttribute("aria-expanded", String(!collapsed));
        }}
    }}

    const repos = Array.from(document.querySelectorAll("section.repo[data-seen-before]"));

    repos.forEach((repoEl) => {{
        const toggle = repoEl.querySelector(".repo-toggle");
        if (!toggle) {{
            return;
        }}

        toggle.addEventListener("click", () => {{
            setCollapsed(repoEl, !repoEl.classList.contains("collapsed"));
        }});
    }});

    const collapseBtn = document.getElementById("collapse-seen-btn");
    const expandBtn = document.getElementById("expand-all-btn");

    if (collapseBtn) {{
        collapseBtn.addEventListener("click", () => {{
            repos.forEach((repoEl) => {{
                if (repoEl.dataset.seenBefore === "1") {{
                    setCollapsed(repoEl, true);
                }}
            }});
        }});
    }}

    if (expandBtn) {{
        expandBtn.addEventListener("click", () => {{
            repos.forEach((repoEl) => setCollapsed(repoEl, false));
        }});
    }}

    if (collapseSeen) {{
        repos.forEach((repoEl) => {{
            if (repoEl.dataset.seenBefore === "1") {{
                setCollapsed(repoEl, true);
            }}
        }});
    }}

    // Discuss with AI button
    const toast = document.createElement("div");
    toast.className = "discuss-toast";
    document.body.appendChild(toast);

    function showToast(msg) {{
        toast.textContent = msg;
        toast.classList.add("show");
        setTimeout(() => toast.classList.remove("show"), 2500);
    }}

    function buildGHMarkdown(card) {{
        const title = card.dataset.shareTitle || "";
        const url = card.dataset.shareUrl || "";
        const desc = card.querySelector(".description");
        const meta = card.querySelector(".meta");
        const analysis = card.querySelector(".ai-summary");
        let md = "# " + title + "\\n";
        md += "Source: " + url;
        if (meta) md += " | " + meta.textContent.trim();
        md += "\\n";
        if (desc) md += "\\n" + desc.textContent.trim() + "\\n";
        if (analysis) md += "\\n## Analysis\\n" + analysis.textContent.replace("Analysis", "").trim() + "\\n";
        return md;
    }}

    document.querySelectorAll(".discuss-btn").forEach((btn) => {{
        btn.addEventListener("click", () => {{
            const card = btn.closest("section.repo");
            if (!card) return;
            const md = buildGHMarkdown(card);
            const text = "I'd like to discuss this repo with you. Here's a summary:\\n\\n" + md;
            const title = "Discuss: " + (card.dataset.shareTitle || "");
            if (navigator.share) {{
                navigator.share({{ title: title, text: text }}).catch(() => {{}});
            }} else {{
                navigator.clipboard.writeText(text).then(
                    () => showToast("Copied to clipboard \\u2014 paste into your AI chat"),
                    () => showToast("Failed to copy")
                );
            }}
        }});
    }});
}})();
</script>
"""


def generate_hn_daily_script(day_str: str) -> str:
    """Generate JS for HN daily page behavior (mark read + collapse query)."""
    return f"""
<script>
(() => {{
    const readKey = {json.dumps(READ_DAYS_KEY_HN)};
    const dayStr = {json.dumps(day_str)};

    let stored = [];
    try {{
        stored = JSON.parse(localStorage.getItem(readKey) || "[]");
        if (!Array.isArray(stored)) {{
            stored = [];
        }}
    }} catch (_err) {{
        stored = [];
    }}

    if (!stored.includes(dayStr)) {{
        stored.push(dayStr);
        stored.sort();
        localStorage.setItem(readKey, JSON.stringify(stored));
    }}

    const collapseParam = new URLSearchParams(window.location.search).get("collapse_seen");
    const collapseSeen = collapseParam === "0" ? false : true;

    function setCollapsed(repoEl, collapsed) {{
        repoEl.classList.toggle("collapsed", collapsed);
        const button = repoEl.querySelector(".repo-toggle");
        if (button) {{
            button.textContent = collapsed ? "Show details" : "Hide details";
            button.setAttribute("aria-expanded", String(!collapsed));
        }}
    }}

    const repos = Array.from(document.querySelectorAll("section.repo[data-seen-before]"));

    repos.forEach((repoEl) => {{
        const toggle = repoEl.querySelector(".repo-toggle");
        if (!toggle) {{
            return;
        }}

        toggle.addEventListener("click", () => {{
            setCollapsed(repoEl, !repoEl.classList.contains("collapsed"));
        }});
    }});

    const collapseBtn = document.getElementById("collapse-seen-btn");
    const expandBtn = document.getElementById("expand-all-btn");

    if (collapseBtn) {{
        collapseBtn.addEventListener("click", () => {{
            repos.forEach((repoEl) => {{
                if (repoEl.dataset.seenBefore === "1") {{
                    setCollapsed(repoEl, true);
                }}
            }});
        }});
    }}

    if (expandBtn) {{
        expandBtn.addEventListener("click", () => {{
            repos.forEach((repoEl) => setCollapsed(repoEl, false));
        }});
    }}

    if (collapseSeen) {{
        repos.forEach((repoEl) => {{
            if (repoEl.dataset.seenBefore === "1") {{
                setCollapsed(repoEl, true);
            }}
        }});
    }}

    // Discuss with AI button
    const toast = document.createElement("div");
    toast.className = "discuss-toast";
    document.body.appendChild(toast);

    function showToast(msg) {{
        toast.textContent = msg;
        toast.classList.add("show");
        setTimeout(() => toast.classList.remove("show"), 2500);
    }}

    function buildHNMarkdown(card) {{
        const title = card.dataset.shareTitle || "";
        const url = card.dataset.shareUrl || "";
        const points = card.dataset.sharePoints || "0";
        const comments = card.dataset.shareComments || "0";
        const summaries = card.querySelectorAll(".ai-summary");
        let md = "# " + title + "\\n";
        md += "Source: " + url + " | " + points + " points | " + comments + " comments\\n";
        summaries.forEach((s) => {{
            const heading = s.querySelector("h4");
            const label = heading ? heading.textContent.trim() : "Analysis";
            const content = Array.from(s.querySelectorAll("p"))
                .map((p) => p.textContent.trim())
                .join("\\n");
            md += "\\n## " + label + "\\n" + content + "\\n";
        }});
        return md;
    }}

    document.querySelectorAll(".discuss-btn").forEach((btn) => {{
        btn.addEventListener("click", () => {{
            const card = btn.closest("section.repo");
            if (!card) return;
            const md = buildHNMarkdown(card);
            const text = "I'd like to discuss this article with you. Here's a summary:\\n\\n" + md;
            const title = "Discuss: " + (card.dataset.shareTitle || "");
            if (navigator.share) {{
                navigator.share({{ title: title, text: text }}).catch(() => {{}});
            }} else {{
                navigator.clipboard.writeText(text).then(
                    () => showToast("Copied to clipboard \\u2014 paste into your AI chat"),
                    () => showToast("Failed to copy")
                );
            }}
        }});
    }});
}})();
</script>
"""


def _generate_gh_repo_cards(repos: list[dict], extra_css_class: str = "", show_rank: bool = False) -> str:
    """Generate HTML cards for a list of GitHub repos with summaries and history."""
    cards = ""
    for repo in repos:
        summary_html = generate_summary_html(repo.get("summary", ""))

        history_parts = []
        if repo.get("earliest_seen"):
            history_parts.append(f"First seen: {format_date_display(repo['earliest_seen'])}")
        if repo.get("streak_days"):
            history_parts.append(f"Streak: {repo['streak_days']}d")
        if repo.get("weekly_days"):
            history_parts.append(f"{repo['weekly_days']}d on weekly")
        if repo.get("monthly_days"):
            history_parts.append(f"{repo['monthly_days']}d on monthly")
        history_line = " | ".join(history_parts) if history_parts else "History unavailable"

        seen_badge = '<span class="seen-badge">Not new today</span>' if repo.get("seen_before") else ""
        css_classes = " ".join(filter(None, ["repo", extra_css_class]))
        rank_prefix = f"{repo['rank']}. " if show_rank and repo.get("rank") else ""

        cards += f"""
            <section class="{css_classes}" data-seen-before="{1 if repo.get('seen_before') else 0}"
                     data-share-title="{html.escape(repo['name'], quote=True)}"
                     data-share-url="{html.escape(repo['url'], quote=True)}">
                <div class="repo-header-row">
                    <h3>{rank_prefix}<a href="{repo['url']}" target="_blank" rel="noopener noreferrer">{html.escape(repo['name'])}</a> {seen_badge}</h3>
                    <div class="header-buttons">
                        <button type="button" class="discuss-btn" aria-label="Discuss with AI" title="Discuss with AI">&#x1F4AC;</button>
                        <button type="button" class="repo-toggle" aria-expanded="true">Hide details</button>
                    </div>
                </div>
                <div class="repo-body">
                    <p class="description">{html.escape(repo['description'])}</p>
                    <p class="meta">
                        <span class="language">{html.escape(repo['language'])}</span> |
                        <span class="stars">{html.escape(repo.get('stars') or 'N/A')}</span>
                        {f'| <span class="today">{html.escape(repo["period_stars"])}</span>' if repo.get('period_stars') else ''}
                    </p>
                    <p class="history">{html.escape(history_line)}</p>
                    <div class="ai-summary">
                        <h4>Analysis</h4>
                        {summary_html}
                    </div>
                </div>
            </section>
"""
    return cards


def generate_gh_daily_page(
    repos: list[dict],
    day: date,
    known_dates: dict[str, set[str]],
    slow_burners: list[dict] | None = None,
) -> str:
    """Generate GitHub daily digest page HTML."""
    date_str = day.isoformat()
    date_display = format_date_display(day)
    cross_html = "\n            ".join(
        f'<a href="{href}">{label}</a>'
        for href, label in cross_edition_links("gh", date_str, known_dates)
    )
    repo_cards = ""
    if not repos:
        repo_cards = '<p class="empty-state">No GitHub repositories available for this day.</p>'
    else:
        repo_cards = _generate_gh_repo_cards(repos, show_rank=True)

    slow_burner_section = ""
    if slow_burners:
        burner_cards = _generate_gh_repo_cards(slow_burners, extra_css_class="slow-burner")
        slow_burner_section = f"""
        <article class="slow-burners-section">
            <h2 class="section-heading">Slow Burners</h2>
            <p class="seen-help">Repos trending on weekly/monthly lists that have never appeared in the daily top 10.</p>
            <div class="repos">
{burner_cards}
            </div>
        </article>
"""

    v = get_git_sha()
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>GitHub Trending - {date_display}</title>
    <link rel="stylesheet" href="../style.css?v={v}">
</head>
<body data-gtd-edition="gh" data-gtd-date="{date_str}">
    <header>
        <h1>GitHub Trending Digest - {date_display}</h1>
        <nav>
            <a href="../">&larr; {EDITIONS["gh"].calendar_label}</a>
            {cross_html}
        </nav>
    </header>
    <main>
{slow_burner_section}
        <h2 class="section-heading">Today's Daily Trending</h2>
        <div class="repo-controls">
            <button id="collapse-seen-btn" type="button">Collapse Repos Not New Today</button>
            <button id="expand-all-btn" type="button">Expand All</button>
        </div>
        <p class="seen-help">Repos marked "Not new today" appeared on one or more previous daily pages.</p>
        <article>
            <div class="repos">
{repo_cards}
            </div>
        </article>
    </main>
    <footer>
        <p>Generated automatically. Data from <a href="https://github.com/trending">GitHub Trending</a>.</p>
    </footer>
{generate_gh_daily_script(date_str)}
<script src="../preference.js?v={v}" defer></script>
</body>
</html>
"""


def generate_hn_daily_page(items: list[dict], day: date, known_dates: dict[str, set[str]], take_md: str | None = None) -> str:
    """Generate Hacker News daily digest page HTML."""
    date_str = day.isoformat()
    date_display = format_date_display(day)
    take_sources = hn_take.confident_sources(take_md, items) if take_md else []
    take_html = render_hn_take_html(take_md, take_sources)
    take_block = f"\n        {take_html}" if take_html else ""
    cross_html = "\n            ".join(
        f'<a href="{href}">{label}</a>'
        for href, label in cross_edition_links("hn", date_str, known_dates)
    )

    story_cards = ""
    if not items:
        story_cards = '<p class="empty-state">No Hacker News stories available for this day.</p>'

    for item in items:
        summary_html = generate_summary_html(item.get("summary", ""))
        comment_analysis_html = ""
        if item.get("comment_analysis"):
            comment_analysis_html = f"""
                <div class="ai-summary">
                    <h4>Comment Analysis</h4>
                    {render_comment_analysis_html(item["comment_analysis"])}
                </div>
"""
        history_line = (
            f"First seen: {format_date_display(item['earliest_seen'])} | "
            f"Consecutive daily streak: {item['streak_days']} day{'s' if item['streak_days'] != 1 else ''}"
            if item.get("earliest_seen")
            else "History unavailable"
        )

        title_url = item.get("url") or item.get("discussion_url")
        domain = extract_domain(item.get("url") or "") or "news.ycombinator.com"
        seen_badge = '<span class="seen-badge">Not new today</span>' if item.get("seen_before") else ""

        story_cards += f"""
            <section class="repo" data-seen-before="{1 if item.get('seen_before') else 0}"
                     data-share-title="{html.escape(item['title'], quote=True)}"
                     data-share-url="{html.escape(item.get('url') or item.get('discussion_url', ''), quote=True)}"
                     data-share-points="{item.get('score', 0)}"
                     data-share-comments="{item.get('comment_count', 0)}">
                <div class="repo-header-row">
                    <h3>{item['rank']}. <a href="{html.escape(title_url)}" target="_blank" rel="noopener noreferrer">{html.escape(item['title'])}</a> {seen_badge}</h3>
                    <div class="header-buttons">
                        <button type="button" class="discuss-btn" aria-label="Discuss with AI" title="Discuss with AI">&#x1F4AC;</button>
                        <button type="button" class="repo-toggle" aria-expanded="true">Hide details</button>
                    </div>
                </div>
                <div class="repo-body">
                    <p class="meta">
                        <span class="language">{html.escape(domain)}</span> |
                        <span>{html.escape(item.get('author', 'unknown'))}</span> |
                        <span>{item.get('score', 0)} points</span> |
                        <span>{item.get('comment_count', 0)} comments</span> |
                        <a href="{html.escape(item['discussion_url'])}" target="_blank" rel="noopener noreferrer">discussion</a>
                    </p>
                    <p class="history">{html.escape(history_line)}</p>
                    <div class="ai-summary">
                        <h4>Analysis</h4>
                        {summary_html}
                    </div>
                    {comment_analysis_html}
                </div>
            </section>
"""

    v = get_git_sha()
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Hacker News Digest - {date_display}</title>
    <link rel="stylesheet" href="../../style.css?v={v}">
</head>
<body data-gtd-edition="hn" data-gtd-date="{date_str}">
    <header>
        <h1>Hacker News Digest - {date_display}</h1>
        <nav>
            <a href="../">&larr; {EDITIONS["hn"].calendar_label}</a>
            {cross_html}
        </nav>
    </header>
    <main>{take_block}
        <div class="repo-controls">
            <button id="collapse-seen-btn" type="button">Collapse Stories Not New Today</button>
            <button id="expand-all-btn" type="button">Expand All</button>
        </div>
        <p class="seen-help">Stories marked "Not new today" appeared on one or more previous daily pages.</p>
        <article>
            <div class="repos">
{story_cards}
            </div>
        </article>
    </main>
    <footer>
        <p>Generated automatically. Data from <a href="https://news.ycombinator.com/">Hacker News</a>.</p>
    </footer>
{generate_hn_daily_script(date_str)}
<script src="../../preference.js?v={v}" defer></script>
</body>
</html>
"""


def generate_gh_index_page(gh_dates: list[date], hn_dates: list[date]) -> str:
    """Generate GitHub calendar index page."""
    calendar_html = build_calendar_html(gh_dates)
    today = date.today().isoformat()
    cross_html = "\n            ".join(
        f'<a href="{href}">{label}</a>' for href, label in cross_edition_links("gh")
    )

    v = get_git_sha()
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>GitHub Trending Digest - {today}</title>
    <link rel="stylesheet" href="style.css?v={v}">
</head>
<body>
    <header>
        <h1>GitHub Trending Digest</h1>
        <p class="subtitle">Daily GitHub trending repositories with AI analysis</p>
        <nav>
            {cross_html}
        </nav>
    </header>
    <main>
        <div class="calendar-container">
{calendar_html}
        </div>
    </main>
    <footer>
        <p>
            Generated automatically. Data from <a href="https://github.com/trending">GitHub Trending</a>.
            GitHub days tracked: {len(gh_dates)}.
        </p>
    </footer>
{generate_read_days_script(READ_DAYS_KEY_GH)}
<script src="preference.js?v={v}" defer></script>
</body>
</html>
"""


def generate_hn_index_page(hn_dates: list[date], gh_dates: list[date]) -> str:
    """Generate Hacker News calendar index page."""
    calendar_html = build_calendar_html(hn_dates)
    today = date.today().isoformat()
    cross_html = "\n            ".join(
        f'<a href="{href}">{label}</a>' for href, label in cross_edition_links("hn")
    )

    v = get_git_sha()
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Hacker News Digest - {today}</title>
    <link rel="stylesheet" href="../style.css?v={v}">
</head>
<body>
    <header>
        <h1>Hacker News Digest</h1>
        <p class="subtitle">Daily Hacker News top stories with AI analysis</p>
        <nav>
            {cross_html}
        </nav>
    </header>
    <main>
        <div class="calendar-container">
{calendar_html}
        </div>
    </main>
    <footer>
        <p>
            Generated automatically. Data from <a href="https://news.ycombinator.com/">Hacker News</a>.
            Hacker News days tracked: {len(hn_dates)}.
        </p>
    </footer>
{generate_read_days_script(READ_DAYS_KEY_HN)}
<script src="../preference.js?v={v}" defer></script>
</body>
</html>
"""


def generate_css() -> str:
    """Generate shared stylesheet."""
    return """:root {
    --bg-color: #0d1117;
    --card-bg: #161b22;
    --text-color: #c9d1d9;
    --link-color: #58a6ff;
    --border-color: #30363d;
    --accent-color: #238636;
    --highlight-bg: #1f6feb;
    --read-bg: #2d7d46;
}
* {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
}
body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif;
    background-color: var(--bg-color);
    color: var(--text-color);
    line-height: 1.6;
    padding: 2rem;
    max-width: 980px;
    margin: 0 auto;
}
h1 {
    color: #f0f6fc;
    margin-bottom: 0.5rem;
    font-size: 2rem;
}
.subtitle {
    color: #8b949e;
    margin-bottom: 0.8rem;
}
nav {
    margin-bottom: 1.6rem;
    display: flex;
    gap: 1rem;
    flex-wrap: wrap;
}
nav a {
    color: var(--link-color);
    text-decoration: none;
}
nav a:hover {
    text-decoration: underline;
}
.the-take {
    margin: 0 0 1.75rem;
}
.the-take details {
    border: 1px solid #30363d;
    border-radius: 8px;
    padding: 0 1.25rem 0.5rem;
    background: #0d1117;
}
.the-take summary {
    cursor: pointer;
    font-weight: 700;
    letter-spacing: 0.16em;
    text-transform: uppercase;
    font-size: 0.85rem;
    padding: 0.9rem 0;
    color: #e3b341;
}
.the-take .take-head {
    margin: 1.1rem 0 0.4rem;
    font-size: 1.2rem;
}
.the-take p {
    line-height: 1.7;
    margin: 0 0 0.9rem;
    max-width: 46rem;
}
.take-sources {
    margin-top: 1rem;
    padding-top: 0.75rem;
    border-top: 1px solid var(--border-color);
    font-size: 0.85rem;
}
.take-sources > span {
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--muted-color, #8b949e);
}
.take-sources ul {
    margin: 0.4rem 0 0;
    padding-left: 1.1rem;
}
.take-sources li {
    margin: 0.2rem 0;
}
.repo-controls {
    display: flex;
    gap: 0.75rem;
    margin-bottom: 1rem;
}
.seen-help {
    color: #8b949e;
    font-size: 0.8rem;
    margin: -0.35rem 0 1rem;
}
.repo-controls button,
.repo-toggle {
    background-color: #21262d;
    color: #c9d1d9;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 0.35rem 0.6rem;
    font-size: 0.8rem;
    cursor: pointer;
}
.repo-controls button:hover,
.repo-toggle:hover {
    background-color: #30363d;
}
.repo {
    background-color: var(--card-bg);
    border: 1px solid var(--border-color);
    border-radius: 6px;
    padding: 1.25rem;
    margin-bottom: 1.25rem;
}
.repo-header-row {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 0.75rem;
}
.repo h3 {
    font-size: 1.1rem;
    margin-bottom: 0.5rem;
}
.repo h3 a {
    color: var(--link-color);
    text-decoration: none;
}
.repo h3 a:hover {
    text-decoration: underline;
}
.seen-badge {
    display: inline-block;
    border: 1px solid var(--border-color);
    color: #8b949e;
    font-size: 0.72rem;
    border-radius: 12px;
    padding: 0.05rem 0.45rem;
    vertical-align: middle;
}
.description {
    color: #8b949e;
    margin-bottom: 0.5rem;
}
.meta {
    font-size: 0.85rem;
    color: #8b949e;
    margin-bottom: 0.5rem;
}
.meta a {
    color: var(--link-color);
    text-decoration: none;
}
.meta a:hover {
    text-decoration: underline;
}
.language {
    color: var(--accent-color);
}
.history {
    font-size: 0.82rem;
    color: #7d8590;
    margin-bottom: 0.9rem;
}
.repo.collapsed .repo-body {
    display: none;
}
.ai-summary {
    margin-top: 1rem;
    padding-top: 1rem;
    border-top: 1px solid var(--border-color);
}
.ai-summary h4 {
    color: #f0f6fc;
    font-size: 0.95rem;
    margin-bottom: 0.75rem;
}
.ai-summary p {
    color: var(--text-color);
    margin-bottom: 0.75rem;
    font-size: 0.9rem;
}
.ai-summary p:last-child {
    margin-bottom: 0;
}
body[data-gtd-edition="world"] h2, body[data-gtd-edition="science"] h2 {
    color: #f0f6fc;
    margin: 1.75rem 0 1rem;
}
.world-summary p {
    margin: 0 0 0.85rem;
}
.world-why, .world-misses {
    margin-top: 0.9rem;
    border-top: 1px solid var(--border-color);
    padding-top: 0.7rem;
}
.world-why summary, .world-misses summary {
    color: var(--link-color);
    cursor: pointer;
    font-weight: 600;
}
.world-why p, .world-misses li {
    margin: 0.5rem 0 0;
}
.world-misses ul {
    padding-left: 1.4rem;
}
.world-sources {
    color: #8b949e;
    font-size: 0.85rem;
    margin-top: 0.9rem;
}
.world-sources a {
    color: var(--link-color);
}
.camps-framing {
    color: var(--text-color);
    font-size: 0.9rem;
    margin-bottom: 1rem;
}
.camp {
    border-left: 2px solid var(--border-color);
    padding-left: 0.9rem;
    margin: 0 0 1rem;
}
.camp:last-child {
    margin-bottom: 0;
}
.camp-label {
    color: #f0f6fc;
    font-size: 0.9rem;
    margin-bottom: 0.5rem;
}
.camp blockquote {
    margin: 0 0 0.5rem 1rem;
    color: var(--text-color);
    font-size: 0.88rem;
    font-style: italic;
    opacity: 0.92;
}
.camp blockquote:last-child {
    margin-bottom: 0;
}
.camp blockquote cite {
    display: block;
    margin-top: 0.15rem;
    font-size: 0.8rem;
    font-style: normal;
    color: var(--link-color);
    opacity: 0.85;
}
.camp blockquote cite::before {
    content: "\\2014\\00a0";
}
.empty-state {
    color: #8b949e;
    font-style: italic;
    margin: 1rem 0 2rem;
}
footer {
    margin-top: 2rem;
    color: #8b949e;
    font-size: 0.85rem;
}
footer a {
    color: var(--link-color);
}
.calendar-container {
    display: flex;
    flex-wrap: wrap;
    gap: 2rem;
    justify-content: center;
}
.month-calendar {
    background-color: var(--card-bg);
    border: 1px solid var(--border-color);
    border-radius: 6px;
    padding: 1rem;
    min-width: 280px;
}
.month-calendar h3 {
    color: #f0f6fc;
    text-align: center;
    margin-bottom: 1rem;
    font-size: 1.1rem;
}
.month-calendar table {
    width: 100%;
    border-collapse: collapse;
}
.month-calendar th {
    color: #8b949e;
    font-size: 0.75rem;
    font-weight: normal;
    padding: 0.5rem 0;
    text-align: center;
}
.month-calendar td {
    text-align: center;
    padding: 0.5rem;
    font-size: 0.9rem;
}
.month-calendar td.empty {
    background: transparent;
}
.month-calendar td.no-page {
    color: #484f58;
}
.month-calendar td.has-page {
    background-color: var(--highlight-bg);
    border-radius: 4px;
    padding: 0;
    overflow: hidden;
}
.month-calendar td.has-page.read-day {
    background-color: var(--read-bg);
}
.month-calendar td.has-page a {
    color: #fff;
    text-decoration: none;
    display: block;
    font-weight: 500;
    padding: 0.5rem;
    width: 100%;
    height: 100%;
    box-sizing: border-box;
}
.month-calendar td.has-page:hover {
    background-color: #388bfd;
}
.month-calendar td.has-page.read-day:hover {
    background-color: #3f9f5c;
}
.slow-burners-section {
    margin-bottom: 2rem;
    padding-bottom: 1.5rem;
    border-bottom: 2px solid var(--border-color);
}
.section-heading {
    color: #f0f6fc;
    font-size: 1.4rem;
    margin-bottom: 0.4rem;
}
.slow-burner {
    border-left: 3px solid #d29922;
}
.header-buttons {
    display: flex;
    gap: 0.5rem;
    align-items: flex-start;
    flex-shrink: 0;
}
.discuss-btn {
    background: none;
    border: 1px solid var(--border-color);
    border-radius: 6px;
    padding: 0.25rem 0.45rem;
    font-size: 0.85rem;
    cursor: pointer;
    line-height: 1;
    opacity: 0.5;
    transition: opacity 0.15s;
}
.discuss-btn:hover {
    opacity: 1;
    background-color: #21262d;
}
.discuss-toast {
    position: fixed;
    bottom: 2rem;
    left: 50%;
    transform: translateX(-50%);
    background-color: #238636;
    color: #fff;
    padding: 0.75rem 1.5rem;
    border-radius: 8px;
    font-size: 0.9rem;
    z-index: 1000;
    opacity: 0;
    transition: opacity 0.3s;
    pointer-events: none;
}
.discuss-toast.show {
    opacity: 1;
}
@media (max-width: 700px) {
    body {
        padding: 1rem;
    }
    .repo-header-row {
        flex-direction: column;
        align-items: stretch;
    }
    .repo-toggle {
        width: fit-content;
    }
    .repo-controls {
        flex-wrap: wrap;
    }
}
"""


def write_text(path: Path, content: str) -> None:
    """Write file with parent directory creation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def save_pages_json(path: Path, pages: list[date]) -> None:
    """Save a pages.json file from date list."""
    payload = {"pages": [day.isoformat() for day in sorted(pages, reverse=True)]}
    write_text(path, json.dumps(payload, indent=2) + "\n")




def save_files(
    run_day: date,
    gh_daily_html: str,
    gh_index_html: str,
    hn_daily_html: str,
    hn_index_html: str,
    css: str,
    gh_dates: list[date],
    hn_dates: list[date],
) -> None:
    """Write all generated pages and metadata files."""
    gh_daily_file = DOCS_DIR / run_day.isoformat() / "classic.html"
    hn_daily_file = HN_DOCS_DIR / run_day.isoformat() / "classic.html"

    write_text(gh_daily_file, gh_daily_html)
    write_text(INDEX_FILE, gh_index_html)
    write_text(hn_daily_file, hn_daily_html)
    write_text(HN_INDEX_FILE, hn_index_html)
    write_text(STYLE_FILE, css)

    save_pages_json(PAGES_DATA_FILE, gh_dates)
    save_pages_json(HN_PAGES_DATA_FILE, hn_dates)

    logging.info("Saved GitHub daily page to %s", gh_daily_file)
    logging.info("Saved Hacker News daily page to %s", hn_daily_file)
    logging.info("Saved GitHub index to %s", INDEX_FILE)
    logging.info("Saved Hacker News index to %s", HN_INDEX_FILE)
    logging.info("Saved stylesheet to %s", STYLE_FILE)


def regenerate_gh_daily_pages(conn: psycopg.Connection, gh_dates: list[date], known_dates: dict[str, set[str]]) -> None:
    """Regenerate all GitHub daily pages from stored data."""
    if not gh_dates:
        return

    for render_day in sorted(gh_dates):
        gh_rows = build_gh_view_rows(conn, render_day, allow_summary_generation=False)
        rising_view = rising.rising_rows(conn, render_day, allow_summary_generation=False) if render_day >= RISING_START else []
        slow_burners = build_gh_slow_burner_rows(conn, render_day, allow_summary_generation=False)
        gh_daily_html = generate_gh_daily_page(gh_rows, render_day, known_dates, slow_burners=slow_burners)
        gh_daily_file = DOCS_DIR / render_day.isoformat() / "classic.html"
        write_text(gh_daily_file, gh_daily_html)
        try:
            generate_morning_edition(render_day, gh_rows, source="gh", force_regenerate=False,
                                     rising_rows=rising_view, conn=conn)
        except Exception as exc:
            logging.exception("Open Source Edition render failed for %s: %s", render_day, exc)

    logging.info("Regenerated %d GitHub daily pages", len(gh_dates))


def regenerate_hn_daily_pages(conn: psycopg.Connection, hn_dates: list[date], known_dates: dict[str, set[str]]) -> None:
    """Regenerate all Hacker News daily pages from stored data."""
    if not hn_dates:
        return

    for render_day in sorted(hn_dates):
        hn_rows = build_hn_view_rows(conn, render_day, allow_summary_generation=False)
        hn_daily_html = generate_hn_daily_page(hn_rows, render_day, known_dates, take_md=None)
        hn_daily_file = HN_DOCS_DIR / render_day.isoformat() / "classic.html"
        write_text(hn_daily_file, hn_daily_html)
        try:
            generate_morning_edition(render_day, hn_rows, source="hn", force_regenerate=False)
        except Exception as exc:
            logging.exception("Morning Edition render failed for %s: %s", render_day, exc)

    logging.info("Regenerated %d Hacker News daily pages", len(hn_dates))


def git_commit_and_push() -> bool:
    """Commit and push docs changes if any."""
    repo_dir = Path(__file__).parent

    subprocess.run(["git", "add", "docs/"], cwd=repo_dir, check=True)

    diff_check = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=repo_dir, check=False)
    if diff_check.returncode == 0:
        logging.info("No generated docs changes to commit")
        return False

    today_str = datetime.now().strftime("%Y-%m-%d")
    subprocess.run(["git", "commit", "-m", f"Update digests for {today_str}"], cwd=repo_dir, check=True)
    # Rebase on remote before pushing so we stay in sync with sibling workflows
    # (e.g. cache-bust action commits to docs/). Prefer our freshly regenerated
    # docs on conflict — any downstream rewrites will be reapplied by their workflows.
    subprocess.run(
        ["git", "pull", "--rebase", "--autostash", "-X", "theirs"],
        cwd=repo_dir,
        check=True,
    )
    subprocess.run(["git", "push"], cwd=repo_dir, check=True)
    logging.info("Pushed generated docs changes")
    return True


def send_email(to_address: str, subject: str, body: str) -> None:
    """Send email using Gmail SMTP."""
    if not gmail_user or not gmail_password:
        logging.error("Gmail credentials not set in environment variables")
        return

    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = to_address

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(gmail_user, gmail_password)
        server.sendmail(gmail_user, to_address, msg.as_string())

    logging.info("Email sent successfully to %s", to_address)


def notify_gotify(title: str, message: str, priority: int = 7) -> None:
    """Best-effort Gotify push for run-time problems. No-op if unconfigured; never raises."""
    server = os.getenv("GOTIFY_SERVER")
    token = os.getenv("GOTIFY_TOKEN")
    if not server or not token:
        logging.warning("Gotify not configured; skipping notification: %s", title)
        return
    try:
        requests.post(
            f"{server}/message",
            params={"token": token},
            json={"title": title, "message": message, "priority": priority},
            timeout=10,
        )
        logging.info("Gotify notification sent: %s", title)
    except Exception as exc:
        logging.warning("Gotify notification failed (%s): %s", title, exc)


def wait_for_page_live(url: str, max_attempts: int = 30, delay: int = 10) -> bool:
    """Wait for URL to return HTTP 200."""
    logging.info("Waiting for page to be live: %s", url)

    for attempt in range(max_attempts):
        try:
            response = requests.head(url, timeout=10, allow_redirects=True)
            if response.status_code == 405:
                response = requests.get(url, timeout=10, allow_redirects=True)

            if response.status_code == 200:
                logging.info("Page %s is live after %d attempts", url, attempt + 1)
                return True
        except requests.RequestException as exc:
            logging.debug("Attempt %d failed for %s: %s", attempt + 1, url, exc)

        if attempt < max_attempts - 1:
            time.sleep(delay)

    logging.error("Page did not become live: %s", url)
    return False


def wait_for_pages_live(urls: list[str]) -> bool:
    """Wait for all provided URLs to become live."""
    for url in urls:
        if not wait_for_page_live(url):
            return False
    return True


def fetch_hn_item(item_id: int) -> dict | None:
    """Fetch one Hacker News item payload."""
    try:
        response = requests.get(HN_ITEM_URL_TEMPLATE.format(item_id=item_id), timeout=20)
        response.raise_for_status()
    except requests.RequestException:
        return None

    try:
        payload = response.json()
    except ValueError:
        return None

    if not isinstance(payload, dict):
        return None
    return payload


def fetch_hn_item_cached(item_id: int, cache: dict[int, dict | None], session: requests.Session) -> dict | None:
    """Fetch one Hacker News item with in-memory request cache."""
    if item_id in cache:
        return cache[item_id]

    try:
        response = session.get(HN_ITEM_URL_TEMPLATE.format(item_id=item_id), timeout=20)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        payload = None

    if payload is not None and not isinstance(payload, dict):
        payload = None

    cache[item_id] = payload
    return payload


def clean_hn_comment_text(raw_text: str) -> str:
    """Normalize Hacker News comment HTML into plain text."""
    if not raw_text:
        return ""
    return normalize_text(BeautifulSoup(raw_text, "html.parser").get_text(" ", strip=True))


def _fetch_hn_comment_tree(item_id: int) -> tuple[int, list[int], dict[int, dict]]:
    """Fetch a bounded HN comment tree, breadth-first with parallel level fetches.

    Traversal is capped at HN_COMMENT_TRAVERSAL_MAX_NODES comments and
    HN_COMMENT_TRAVERSAL_MAX_DEPTH depth. Dead/deleted/non-comment items are
    dropped. Every retained node keeps its parent link and reply list so callers
    can compute engagement (subtree size) and reconstruct contiguous threads.

    Returns:
        (total_comments, top_kids, nodes) where nodes maps comment_id to a dict
        with by, text, depth, root_pos (1-based top-thread rank), kids, parent.
    """
    session = requests.Session()
    # Size the connection pool to the worker count so parallel level fetches reuse connections.
    adapter = HTTPAdapter(pool_connections=HN_FETCH_WORKERS, pool_maxsize=HN_FETCH_WORKERS)
    session.mount("https://", adapter)
    item_cache: dict[int, dict | None] = {}

    story = fetch_hn_item_cached(item_id, item_cache, session)
    if not story:
        return 0, [], {}

    total_comments = int(story.get("descendants") or 0)
    top_kids = [int(kid) for kid in (story.get("kids") or [])]

    nodes: dict[int, dict] = {}
    # frontier entries: (comment_id, depth, root_pos, parent_id)
    frontier = [(kid, 1, idx + 1, item_id) for idx, kid in enumerate(top_kids)]
    while frontier and len(nodes) < HN_COMMENT_TRAVERSAL_MAX_NODES:
        with ThreadPoolExecutor(max_workers=HN_FETCH_WORKERS) as executor:
            fetched = list(
                executor.map(
                    lambda job: (job, fetch_hn_item_cached(job[0], item_cache, session)),
                    frontier,
                )
            )
        next_frontier: list[tuple[int, int, int, int]] = []
        for (comment_id, depth, root_pos, parent_id), comment in fetched:
            if not comment or comment.get("type") != "comment":
                continue
            if comment.get("dead") or comment.get("deleted"):
                continue
            kids = [int(k) for k in (comment.get("kids") or [])]
            nodes[comment_id] = {
                "by": normalize_text(comment.get("by") or "unknown"),
                "text": clean_hn_comment_text(comment.get("text") or ""),
                "depth": depth,
                "root_pos": root_pos,
                "kids": kids,
                "parent": parent_id,
            }
            if depth < HN_COMMENT_TRAVERSAL_MAX_DEPTH:
                next_frontier.extend((k, depth + 1, root_pos, comment_id) for k in kids)
        frontier = next_frontier

    return total_comments, top_kids, nodes


def _hn_subtree_size(nodes: dict[int, dict], comment_id: int) -> int:
    """Count fetched descendants under a comment (an engagement proxy).

    Returns:
        The number of descendant comments present in ``nodes``.
    """
    count = 0
    stack = list(nodes[comment_id]["kids"])
    while stack:
        kid = stack.pop()
        node = nodes.get(kid)
        if node is None:
            continue
        count += 1
        stack.extend(node["kids"])
    return count


def build_hn_comment_outline(item_id: int, total_hint: int) -> tuple[int, list[dict]]:
    """Select the highest-signal comments and render them as a contiguous outline.

    Comments are ranked by engagement (fetched subtree size and direct reply
    count, with a bonus for shallower comments), and the top ones are kept within
    HN_COMMENT_ANALYSIS_MAX_CHARS. Each kept comment pulls in its ancestor chain
    so who-replied-to-whom stays intact; the result is grouped by top thread and
    ordered parent-before-children for indented rendering.

    This favours the comments people actually engaged with (where camps form and
    clash) over either a deep dive on the first few threads or a flat sweep of
    top-level comments only.

    Returns:
        (total_comments, comments) where each comment dict has depth (1-based),
        by, and text.
    """
    total_comments, top_kids, nodes = _fetch_hn_comment_tree(item_id)
    if not nodes:
        return total_comments or total_hint, []

    def line_cost(node: dict) -> int:
        return len(node["text"]) + len(node["by"]) + 4 * node["depth"] + 3

    depth_bonus = {1: 1.5, 2: 1.0, 3: 0.6}
    ranked: list[tuple[float, int]] = []
    for comment_id, node in nodes.items():
        if len(node["text"]) < HN_COMMENT_MIN_TEXT_LEN:
            continue
        signal = (
            _hn_subtree_size(nodes, comment_id)
            + len(node["kids"]) * 1.5
            + depth_bonus.get(node["depth"], 0.3) * 3
            + min(len(node["text"]), 600) / 300
        )
        ranked.append((signal, comment_id))
    ranked.sort(key=lambda row: (row[0], -row[1]), reverse=True)

    def ancestors(comment_id: int) -> list[int]:
        chain: list[int] = []
        parent = nodes[comment_id]["parent"]
        while parent in nodes:
            chain.append(parent)
            parent = nodes[parent]["parent"]
        return chain

    chosen: set[int] = set()
    char_total = 0
    for _, comment_id in ranked:
        if comment_id in chosen:
            continue
        # Include ancestors (even if short) so the reply chain stays contiguous.
        needed = [a for a in ancestors(comment_id) if a not in chosen] + [comment_id]
        add_cost = sum(line_cost(nodes[c]) for c in needed)
        if char_total + add_cost > HN_COMMENT_ANALYSIS_MAX_CHARS and chosen:
            continue
        char_total += add_cost
        chosen.update(needed)
        if len(chosen) >= HN_COMMENT_TRAVERSAL_MAX_NODES:
            break

    # Render order: group by top thread, then a stable pre-order walk within each thread.
    order_index: dict[int, int] = {}
    counter = 0
    for kid in top_kids:
        stack = [kid]
        while stack:
            comment_id = stack.pop()
            if comment_id not in nodes:
                continue
            if comment_id in chosen and comment_id not in order_index:
                order_index[comment_id] = counter
                counter += 1
            for child in reversed(nodes[comment_id]["kids"]):
                stack.append(child)

    ordered = sorted(chosen, key=lambda c: order_index.get(c, counter))
    comments = [
        {"depth": nodes[c]["depth"], "by": nodes[c]["by"], "text": nodes[c]["text"]}
        for c in ordered
    ]
    return total_comments, comments


def scrape_hn_topstories() -> list[dict]:
    """Fetch Hacker News top stories using official API."""
    logging.info("Fetching Hacker News top stories")
    response = requests.get(HN_TOPSTORIES_URL, timeout=30)
    response.raise_for_status()
    story_ids = response.json()

    if not isinstance(story_ids, list):
        raise ValueError("Unexpected topstories response format")

    if HN_MAX_ITEMS > 0:
        story_ids = story_ids[:HN_MAX_ITEMS]

    fetched: dict[int, dict] = {}

    with ThreadPoolExecutor(max_workers=HN_FETCH_WORKERS) as executor:
        futures = {
            executor.submit(fetch_hn_item, int(item_id)): (rank, int(item_id))
            for rank, item_id in enumerate(story_ids, start=1)
        }

        for future in as_completed(futures):
            rank, item_id = futures[future]
            item = future.result()
            if not item:
                continue
            if item.get("type") != "story":
                continue
            title = normalize_text(item.get("title") or "")
            if not title:
                continue

            fetched[rank] = {
                "rank": rank,
                "item_id": item_id,
                "title": title,
                "url": normalize_text(item.get("url") or ""),
                "author": normalize_text(item.get("by") or "unknown"),
                "score": int(item.get("score") or 0),
                "comment_count": int(item.get("descendants") or 0),
                "item_time": item.get("time"),
                "text": item.get("text") or "",
                "item_type": item.get("type") or "story",
                "discussion_url": HN_DISCUSSION_URL_TEMPLATE.format(item_id=item_id),
            }

    stories = [fetched[rank] for rank in sorted(fetched)]
    logging.info("Hacker News scrape returned %d stories", len(stories))
    return stories


def parse_gh_daily_html(path: Path) -> list[dict]:
    """Parse an existing generated GitHub daily page for backfill."""
    soup = BeautifulSoup(path.read_text(encoding="utf-8"), "html.parser")
    repos: list[dict] = []

    for section in soup.select("section.repo"):
        heading = section.select_one("h3")
        link = heading.select_one("a") if heading else None
        if not heading or not link:
            continue

        heading_text = normalize_text(heading.get_text(" ", strip=True))
        rank_match = re.match(r"^(\d+)\.", heading_text)
        rank = int(rank_match.group(1)) if rank_match else len(repos) + 1

        repo_name = normalize_text(link.get_text(" ", strip=True))
        repo_url = normalize_text(link.get("href", ""))

        description_elem = section.select_one("p.description")
        description = normalize_text(description_elem.get_text(" ", strip=True)) if description_elem else "No description"

        language_elem = section.select_one("span.language")
        stars_elem = section.select_one("span.stars")
        period_stars_elem = section.select_one("span.today")

        language = normalize_text(language_elem.get_text(" ", strip=True)) if language_elem else "Unknown"
        stars = normalize_text(stars_elem.get_text(" ", strip=True)) if stars_elem else "N/A"
        period_stars = normalize_text(period_stars_elem.get_text(" ", strip=True)) if period_stars_elem else ""

        summary_parts = []
        for paragraph in section.select("div.ai-summary p"):
            text = normalize_text(paragraph.get_text(" ", strip=True))
            if text:
                summary_parts.append(text)

        repos.append(
            {
                "rank": rank,
                "name": repo_name,
                "url": repo_url or f"https://github.com/{repo_name}",
                "description": description,
                "language": language,
                "stars": stars,
                "period_stars": period_stars,
                "summary": "\n\n".join(summary_parts),
            }
        )

    repos.sort(key=lambda repo: repo["rank"])
    return repos


def backfill_existing_gh_pages(conn: psycopg.Connection) -> None:
    """Import historical docs/YYYY-MM-DD pages into Postgres once."""
    if get_app_meta(conn, "gh_backfill_completed") == "1":
        return

    if not DOCS_DIR.exists():
        set_app_meta(conn, "gh_backfill_completed", "1")
        return

    logging.info("Backfilling existing GitHub daily pages into database")
    date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    imported_count = 0

    for child in sorted(DOCS_DIR.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or not date_pattern.match(child.name):
            continue

        index_file = child / "index.html"
        if not index_file.exists():
            continue

        try:
            run_day = datetime.strptime(child.name, "%Y-%m-%d").date()
        except ValueError:
            continue

        repos = parse_gh_daily_html(index_file)
        if not repos:
            continue

        store_gh_period_run(conn, run_day, "daily", repos, source="backfill")

        for repo in repos:
            if repo.get("summary") and repo.get("repo_id"):
                cache_gh_summary_if_missing(conn, int(repo["repo_id"]), repo["summary"], run_day)

        imported_count += 1

    set_app_meta(conn, "gh_backfill_completed", "1")
    logging.info("Backfill complete. Imported %d historical daily pages", imported_count)


def build_gh_view_rows(
    conn: psycopg.Connection,
    run_day: date,
    allow_summary_generation: bool = True,
) -> list[dict]:
    """Load GitHub rows for rendering and enrich with history and summaries."""
    rows = list_gh_daily_entries(conn, run_day)
    for row in rows:
        row["source"] = "trending"
        earliest_seen, streak_days, seen_before = get_gh_history_stats(conn, int(row["repo_id"]), run_day)
        row["earliest_seen"] = earliest_seen
        row["streak_days"] = streak_days
        row["seen_before"] = seen_before
        if allow_summary_generation:
            row["summary"] = get_or_generate_gh_summary(conn, row, run_day)
        else:
            latest = get_latest_gh_summary(conn, int(row["repo_id"]))
            row["summary"] = latest["summary_text"] if latest else ""
    return rows


def _enrich_gh_rows_with_history_and_summary(
    conn: psycopg.Connection,
    rows: list[dict],
    run_day: date,
    allow_summary_generation: bool = True,
) -> list[dict]:
    """Add history stats and summaries to a list of gh repo rows (in-place)."""
    for row in rows:
        earliest_seen, streak_days, seen_before = get_gh_history_stats(conn, int(row["repo_id"]), run_day)
        row["earliest_seen"] = earliest_seen
        row["streak_days"] = streak_days
        row["seen_before"] = seen_before
        if allow_summary_generation:
            row["summary"] = get_or_generate_gh_summary(conn, row, run_day)
        else:
            latest = get_latest_gh_summary(conn, int(row["repo_id"]))
            row["summary"] = latest["summary_text"] if latest else ""
    return rows


def record_gh_slow_burners(conn: psycopg.Connection, run_day: date, rows: list[dict]) -> None:
    """Record surfaced slow burners so they are not shown again."""
    if not rows:
        return
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO gh_runs (run_date, period, source, repo_count)
            VALUES (%s, 'slow_burner', 'derived', %s)
            ON CONFLICT (run_date, period)
            DO UPDATE SET repo_count = EXCLUDED.repo_count, fetched_at = NOW()
            RETURNING id
            """,
            (run_day, len(rows)),
        )
        run_id = cur.fetchone()[0]
        cur.execute("DELETE FROM gh_entries WHERE run_id = %s", (run_id,))
        for rank, row in enumerate(rows, start=1):
            cur.execute(
                """
                INSERT INTO gh_entries (run_id, repo_id, rank)
                VALUES (%s, %s, %s)
                """,
                (run_id, int(row["repo_id"]), rank),
            )
    conn.commit()


def build_gh_slow_burner_rows(
    conn: psycopg.Connection,
    run_day: date,
    allow_summary_generation: bool = True,
) -> list[dict]:
    """Load slow burner rows and enrich with history and summaries."""
    rows = list_gh_slow_burners(conn, run_day)
    enriched = _enrich_gh_rows_with_history_and_summary(conn, rows, run_day, allow_summary_generation)
    record_gh_slow_burners(conn, run_day, enriched)
    return enriched


def build_hn_view_rows(
    conn: psycopg.Connection,
    run_day: date,
    allow_summary_generation: bool = True,
) -> list[dict]:
    """Load Hacker News rows for rendering and enrich with history + summaries."""
    rows = list_hn_daily_entries(conn, run_day)
    for row in rows:
        earliest_seen, streak_days, seen_before = get_hn_history_stats(conn, int(row["item_id"]), run_day)
        row["earliest_seen"] = earliest_seen
        row["streak_days"] = streak_days
        row["seen_before"] = seen_before
        row["discussion_url"] = HN_DISCUSSION_URL_TEMPLATE.format(item_id=row["item_id"])
        if allow_summary_generation:
            row["summary"] = get_or_generate_hn_summary(conn, row, run_day)
            comment_analysis = get_or_generate_hn_comment_analysis(conn, row, run_day)
        else:
            latest_summary = get_latest_hn_summary(conn, int(row["item_id"]))
            row["summary"] = latest_summary["summary_text"] if latest_summary else ""
            latest_comment_analysis = get_latest_hn_comment_analysis(conn, int(row["item_id"]))
            comment_analysis = (
                {
                    "analysis_text": latest_comment_analysis["analysis_text"],
                    "sampled_comments": int(latest_comment_analysis["sampled_comments"]),
                    "total_comments": int(latest_comment_analysis["total_comments"]),
                }
                if latest_comment_analysis
                else None
            )
        row["comment_analysis"] = comment_analysis["analysis_text"] if comment_analysis else ""
        row["comment_analysis_sampled_comments"] = comment_analysis["sampled_comments"] if comment_analysis else 0
        row["comment_analysis_total_comments"] = comment_analysis["total_comments"] if comment_analysis else 0
    return rows


def maybe_render_ai_edition(known_dates=None):
    """Render the ai-newsletter sidecar's edition if it isn't published yet.

    Runs before GH/HN page generation so those pages (and dates.json) see the
    AI edition on disk and emit same-day AI links. Returns the AI day when a
    new edition was rendered this run, else None. Never sinks the daily run.
    """
    from ai_edition import DEFAULT_SIDECAR, build_pages, load_sidecar  # deferred: ai_edition imports this module

    try:
        if not DEFAULT_SIDECAR.exists():
            logging.info("No ai-newsletter sidecar at %s; skipping AI edition", DEFAULT_SIDECAR)
            return None
        day, _items, _synthesis = load_sidecar(DEFAULT_SIDECAR)
        if (EDITIONS["ai"].output_dir / day.isoformat()).is_dir():
            logging.info("AI edition for %s already published; skipping", day)
            return None
        day, count = build_pages(DEFAULT_SIDECAR, known_dates=known_dates)
        logging.info("AI edition: rendered %d stories for %s", count, day)
        return day if count else None
    except Exception as exc:
        logging.exception("AI edition pickup failed: %s", exc)
        notify_gotify("AI edition pickup failed", str(exc))
        return None


def maybe_render_world_edition(known_dates=None, edition="world"):
    """Pick up an unpublished World News or Science & Nature sidecar without sinking the daily run."""
    from world_edition import build_pages, load_sidecar, sidecar_path

    name = EDITIONS[edition].name
    try:
        sidecar = sidecar_path(edition)
        if not sidecar.exists():
            logging.info("No sidecar at %s; skipping %s edition", sidecar, name)
            return None
        day, _data = load_sidecar(sidecar)
        if (EDITIONS[edition].output_dir / day.isoformat()).is_dir():
            logging.info("%s edition for %s already published; skipping", name, day)
            return None
        day, count = build_pages(sidecar, known_dates=known_dates, edition=edition)
        logging.info("%s edition: rendered %d stories for %s", name, count, day)
        return day if count else None
    except Exception as exc:
        logging.exception("%s edition pickup failed: %s", name, exc)
        notify_gotify(f"{name} edition pickup failed", str(exc))
        return None


def maybe_render_pool_edition(conn, run_day, known_dates=None):
    """Build the Second Chance edition when it is due, without sinking the daily run."""
    try:
        import pool_edition

        if not pool_edition.is_due(run_day):
            logging.info("Second Chance edition not due; skipping")
            return None
        edition = pool_edition.build_edition(run_day, pool_edition.recent_hn_ids(conn, run_day))
        pool_edition.publish(edition, known_dates)
        logging.info("Second Chance edition: rendered %d stories for %s", len(edition["stories"]), run_day)
        return run_day
    except Exception as exc:
        logging.exception("Second Chance edition failed: %s", exc)
        notify_gotify("Second Chance edition failed", str(exc))
        return None


def main() -> None:
    """Main entry point."""
    args = parse_args()
    run_day = date.today()

    try:
        conn = get_db_connection()
    except Exception as exc:
        logging.exception("Database connection failed: %s", exc)
        return

    lock_acquired = False
    try:
        init_db(conn)

        if args.scrape_only:
            total = 0
            for period in GITHUB_PERIODS:
                try:
                    repos, _raw_html = scrape_trending_repos(period)
                except Exception as exc:
                    logging.exception("GitHub scrape failed for %s: %s", period, exc)
                    repos = []
                total += store_gh_snapshot(conn, period, repos)
            logging.info("Scrape-only complete: %d total repos stored", total)
            return

        lock_acquired = acquire_run_lock(conn)
        if not lock_acquired:
            return

        backfill_existing_gh_pages(conn)

        if args.regenerate_only:
            gh_dates = list_gh_daily_dates(conn)
            hn_dates = list_hn_daily_dates(conn)
            gh_dates_set = {day.isoformat() for day in gh_dates}
            hn_dates_set = {day.isoformat() for day in hn_dates}
            known_dates = {"gh": gh_dates_set, "hn": hn_dates_set}

            regenerate_gh_daily_pages(conn, gh_dates, known_dates)
            regenerate_hn_daily_pages(conn, hn_dates, known_dates)

            write_text(INDEX_FILE, generate_gh_index_page(gh_dates, hn_dates))
            write_text(HN_INDEX_FILE, generate_hn_index_page(hn_dates, gh_dates))
            write_text(STYLE_FILE, generate_css())
            save_pages_json(PAGES_DATA_FILE, gh_dates)
            save_pages_json(HN_PAGES_DATA_FILE, hn_dates)

            logging.info(
                "Regenerate-only mode complete. Rebuilt GitHub days=%d, Hacker News days=%d",
                len(gh_dates),
                len(hn_dates),
            )
            return

        gh_scrape_results: dict[str, list[dict]] = {}
        for period in GITHUB_PERIODS:
            try:
                repos, raw_html = scrape_trending_repos(period)
            except Exception as exc:
                logging.exception("GitHub scrape failed for %s: %s", period, exc)
                repos, raw_html = [], None

            store_gh_period_run(conn, run_day, period, repos, source="live", response_html=raw_html)
            store_gh_snapshot(conn, period, repos)
            gh_scrape_results[period] = repos

        if not gh_scrape_results.get("daily"):
            logging.error("Daily GitHub scrape returned no repos; skipping generation")
            return

        try:
            hn_items = scrape_hn_topstories()
        except Exception as exc:
            logging.exception("Hacker News scrape failed: %s", exc)
            hn_items = []

        store_hn_run(conn, run_day, hn_items, source="live")

        gh_rows = build_gh_view_rows(conn, run_day)
        rising_view = []
        if run_day >= RISING_START:
            try:
                rising.collect_snapshot(conn, run_day)
                rising.collect_actors(conn, run_day)
                rising_view = rising.rising_rows(conn, run_day)
            except Exception as exc:
                logging.exception("Rising collection failed for %s: %s", run_day, exc)
                notify_gotify("GitHub Trending Digest: Rising degraded", str(exc))
        hn_rows = build_hn_view_rows(conn, run_day)

        if hn_comment_camps.API_ERRORS:
            notify_gotify(
                "GitHub Trending Digest: HN comment analysis degraded",
                f"{len(hn_comment_camps.API_ERRORS)} OpenAI request(s) failed for {run_day}; "
                f"reader-reaction camps were skipped (cached analysis used where available). "
                f"Run completed and published normally.\n\n"
                f"First error: {hn_comment_camps.API_ERRORS[0]}",
            )

        gh_dates = list_gh_daily_dates(conn)
        hn_dates = list_hn_daily_dates(conn)
        gh_dates_set = {day.isoformat() for day in gh_dates}
        hn_dates_set = {day.isoformat() for day in hn_dates}
        known_dates = {"gh": gh_dates_set, "hn": hn_dates_set}

        ai_day = maybe_render_ai_edition(known_dates)
        world_day = maybe_render_world_edition(known_dates)
        science_day = maybe_render_world_edition(known_dates, "science")
        pool_day = maybe_render_pool_edition(conn, run_day, known_dates)

        slow_burners = build_gh_slow_burner_rows(conn, run_day)
        gh_daily_html = generate_gh_daily_page(gh_rows, run_day, known_dates, slow_burners=slow_burners)

        gh_index_html = generate_gh_index_page(gh_dates, hn_dates)

        take_md = None
        if hn_take.enabled():
            try:
                take_md = hn_take.get_or_generate(conn, hn_rows, run_day)
            except Exception as exc:  # defensive: the column must never sink the run
                logging.exception("HN Take generation failed for %s: %s", run_day, exc)
        if hn_take.API_ERRORS:
            notify_gotify(
                "GitHub Trending Digest: HN Take degraded",
                f"{len(hn_take.API_ERRORS)} OpenAI request(s) failed for {run_day}; "
                f"The HN Take was skipped (page published without the column). "
                f"Run completed and published normally.\n\n"
                f"First error: {hn_take.API_ERRORS[0]}",
            )
        hn_daily_html = generate_hn_daily_page(hn_rows, run_day, known_dates, take_md=take_md)
        hn_index_html = generate_hn_index_page(hn_dates, gh_dates)
        css = generate_css()

        save_files(run_day, gh_daily_html, gh_index_html, hn_daily_html, hn_index_html, css, gh_dates, hn_dates)
        write_dates_manifest({"gh": gh_dates_set, "hn": hn_dates_set})

        try:
            generate_morning_edition(run_day, gh_rows, source="gh", force_regenerate=True,
                                     rising_rows=rising_view, conn=conn)
        except Exception as exc:
            logging.exception("Open Source Edition generation failed for %s: %s", run_day, exc)
            notify_gotify(
                "GitHub Trending Digest: GitHub edition degraded",
                f"Open Source Edition generation failed for {run_day}; "
                f"published the classic-view fallback instead.\n\n{exc}",
            )

        try:
            hn_take_sources = hn_take.confident_sources(take_md, hn_rows) if take_md else []
            hn_take_html = render_hn_take_html(take_md, hn_take_sources)
            generate_morning_edition(run_day, hn_rows, source="hn", force_regenerate=True,
                                     take_html=hn_take_html)
        except Exception as exc:
            logging.exception("Morning Edition generation failed for %s: %s", run_day, exc)
            notify_gotify(
                "GitHub Trending Digest: HN edition degraded",
                f"Morning Edition generation failed for {run_day}; "
                f"published the classic-view fallback instead.\n\n{exc}",
            )

        changed = git_commit_and_push()

        gh_page_url = f"{GITHUB_PAGES_URL}{run_day.isoformat()}/"
        hn_page_url = f"{GITHUB_PAGES_URL}hn/{run_day.isoformat()}/"
        email_sections = [
            f"GitHub Trending Digest:\n{gh_page_url}",
            f"Hacker News Digest:\n{hn_page_url}",
        ]
        live_urls = [gh_page_url, hn_page_url]
        if ai_day:
            ai_page_url = f"{GITHUB_PAGES_URL}ai/{ai_day.isoformat()}/"
            email_sections.append(f"AI Edition:\n{ai_page_url}")
            live_urls.append(ai_page_url)
        if world_day:
            world_page_url = f"{GITHUB_PAGES_URL}world/{world_day.isoformat()}/"
            email_sections.append(f"World News Brief:\n{world_page_url}")
            live_urls.append(world_page_url)
        if science_day:
            science_page_url = f"{GITHUB_PAGES_URL}science/{science_day.isoformat()}/"
            email_sections.append(f"Science & Nature:\n{science_page_url}")
            live_urls.append(science_page_url)
        if pool_day:
            pool_page_url = f"{GITHUB_PAGES_URL}pool/{pool_day.isoformat()}/"
            email_sections.append(f"Second Chance:\n{pool_page_url}")
            live_urls.append(pool_page_url)

        if changed:
            if wait_for_pages_live(live_urls):
                send_email(
                    to_address=email_to_address,
                    subject="links",
                    body="\n\n".join(email_sections),
                )
            else:
                logging.error("Skipping email because one or more pages did not go live")
                notify_gotify(
                    "GitHub Trending Digest: pages did not go live",
                    "One or more published pages did not return HTTP 200:\n"
                    + "\n".join(live_urls),
                )
        else:
            logging.info("Skipping email because there were no docs changes to publish")

        logging.info("Done. GitHub page: %s", gh_page_url)
        logging.info("Done. Hacker News page: %s", hn_page_url)
    finally:
        try:
            if lock_acquired:
                release_run_lock(conn)
        finally:
            conn.close()


if __name__ == "__main__":
    main()

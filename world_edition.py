"""Render a world-news JSON sidecar as a single-page digest: World News, or Science & Nature with edition="science"."""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
from datetime import date, datetime, timezone
from pathlib import Path

from editions import EDITIONS, cross_edition_links, published_dates, write_dates_manifest
from trending_digest import (
    GITHUB_PAGES_URL, build_calendar_html, email_to_address,
    generate_read_days_script, get_git_sha, git_commit_and_push,
    notify_gotify, send_email, wait_for_pages_live, write_text,
)

DEFAULT_SIDECAR = Path("/home/flog99/dev/world-news/site/editions/latest.json")
SCIENCE_SIDECAR = Path("/home/flog99/dev/world-news/site/science/latest.json")
TITLES = {"world": "World News Brief", "science": "Science & Nature"}  # page titles; editions.py has the link labels
log = logging.getLogger(__name__)


def sidecar_path(edition: str = "world") -> Path:
    if edition == "science":
        return Path(os.environ.get("SCIENCE_SIDECAR", SCIENCE_SIDECAR))
    return Path(os.environ.get("WORLD_SIDECAR", DEFAULT_SIDECAR))


def load_sidecar(path: Path) -> tuple[date, dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    day = date.fromisoformat(data["edition_date"])
    if not isinstance(data.get("stories"), list):
        raise ValueError("world sidecar requires a stories list")
    return day, data


def _paragraphs(value: str) -> str:
    return "".join(
        f"<p>{html.escape(part.strip())}</p>"
        for part in (value or "").split("\n\n") if part.strip()
    )


def _sources(items: list[dict]) -> str:
    links = []
    for source in items or []:
        if not isinstance(source, dict):
            continue
        name = html.escape(str(source.get("name") or "Source"))
        url = str(source.get("url") or "")
        if url.startswith(("https://", "http://")):
            links.append(f'<a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{name}</a>')
        else:
            links.append(name)
    return ", ".join(links)


def _story_card(story: dict, fallback_rank: int) -> str:
    rank = html.escape(str(story.get("rank") or fallback_rank))
    headline = html.escape(str(story.get("headline") or "(untitled)"))
    region = html.escape(str(story.get("region") or ""))
    outlets = ", ".join(html.escape(str(name)) for name in story.get("outlets", []))
    meta = " · ".join(part for part in (region, outlets) if part)
    summary = _paragraphs(story.get("summary") or "")
    why = _paragraphs(story.get("why") or "")
    why_html = f'<details class="world-why"><summary>Why it\'s here</summary>{why}</details>' if why else ""
    sources = _sources(story.get("sources", []))
    sources_html = f'<p class="world-sources">Sources: {sources}</p>' if sources else ""
    return f'''<section class="repo">
        <h3>{rank}. {headline}</h3>
        <p class="meta">{meta}</p>
        <div class="world-summary">{summary}</div>
        {why_html}
        {sources_html}
    </section>'''


def _brief_card(brief: dict) -> str:
    headline = html.escape(str(brief.get("headline") or "(untitled)"))
    region = html.escape(str(brief.get("region") or ""))
    sources = _sources(brief.get("sources", []))
    sources_html = f'<p class="world-sources">Sources: {sources}</p>' if sources else ""
    return f'''<section class="repo">
        <h3>{headline}</h3>
        <p class="meta">{region}</p>
        <div class="world-summary">{_paragraphs(brief.get("summary") or "")}</div>
        {sources_html}
    </section>'''


def _window_line(data: dict) -> str:
    def fmt(value):
        if not value:
            return ""
        try:
            instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return instant.astimezone(timezone.utc).strftime("%b %-d, %Y %H:%M UTC")
        except ValueError:
            return str(value)
    start, end = fmt(data.get("window_start")), fmt(data.get("window_end"))
    return html.escape(f"Coverage window: {start} – {end}") if start and end else ""


def generate_world_page(day: date, data: dict, known_dates=None, edition: str = "world") -> str:
    title, name = html.escape(TITLES[edition]), html.escape(EDITIONS[edition].name)
    date_str = day.isoformat()
    display = day.strftime("%B %-d, %Y")
    links = "\n".join(f'<a href="{html.escape(href, quote=True)}">{html.escape(label)}</a>'
                      for href, label in cross_edition_links(edition, date_str, known_dates))
    cards = "\n".join(_story_card(s, i) for i, s in enumerate(data["stories"], 1))
    if not cards:
        cards = f'<p class="empty-state">No {name} stories for this day.</p>'
    briefs = data.get("briefs") or []
    briefs_html = ""
    if briefs:
        brief_cards = "\n".join(_brief_card(b) for b in briefs)
        briefs_html = f'<h2>Also happening</h2><div class="repos">{brief_cards}</div>'
    watchlist = data.get("watchlist") or []
    watch_html = ""
    if watchlist:
        watch_cards = "\n".join(_story_card({"rank": i, "headline": s.get("topic"),
            "region": f"On watch since {s.get('since', '')}", "summary": s.get("summary"),
            "sources": s.get("sources", [])}, i) for i, s in enumerate(watchlist, 1))
        watch_html = f'<h2>Watchlist</h2><div class="repos">{watch_cards}</div>'
    misses = data.get("near_misses") or []
    misses_html = ""
    if misses:
        lis = "".join(f'<li><strong>{html.escape(str(s.get("headline") or ""))}</strong> — '
                      f'{html.escape(str(s.get("reason") or ""))}</li>' for s in misses)
        misses_html = f'<details class="world-misses"><summary>Also considered</summary><ul>{lis}</ul></details>'
    window = _window_line(data)
    window_html = f'<p class="subtitle">{window}</p>' if window else ""
    v = get_git_sha()
    return f'''<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title} - {display}</title><link rel="stylesheet" href="../../style.css?v={v}"></head>
<body data-gtd-edition="{edition}" data-gtd-date="{date_str}">
<header><h1>{title} - {display}</h1>{window_html}
<nav><a href="../">&larr; {name} Calendar</a>{links}</nav></header>
<main><article><div class="repos">{cards}</div>{briefs_html}{watch_html}{misses_html}</article></main>
<footer><p>{title}</p></footer>
<script>(() => {{ try {{ const k = {json.dumps(EDITIONS[edition].read_key)}; const d = JSON.parse(localStorage.getItem(k) || "[]"); const days = new Set(Array.isArray(d) ? d : []); days.add({json.dumps(date_str)}); localStorage.setItem(k, JSON.stringify([...days])); }} catch (_) {{}} }})();</script>
<script src="../../preference.js?v={v}" defer></script></body></html>'''


def generate_world_index_page(days: list[date], edition: str = "world") -> str:
    v, name = get_git_sha(), html.escape(EDITIONS[edition].name)
    links = "\n".join(f'<a href="{html.escape(href, quote=True)}">{html.escape(label)}</a>'
                      for href, label in cross_edition_links(edition))
    return f'''<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{name} Calendar</title><link rel="stylesheet" href="../style.css?v={v}"></head>
<body data-gtd-edition="{edition}"><header><h1>{name} Calendar</h1><nav>{links}</nav></header>
<main><div class="calendar-container">{build_calendar_html(days)}</div></main>
<footer><p>{name} days tracked: {len(days)}.</p></footer>
{generate_read_days_script(EDITIONS[edition].read_key)}<script src="../preference.js?v={v}" defer></script></body></html>'''


def build_pages(sidecar: Path, known_dates=None, edition: str = "world") -> tuple[date, int]:
    day, data = load_sidecar(sidecar)
    if not data["stories"]:
        log.warning("sidecar %s has no stories; nothing to render", sidecar)
        return day, 0
    output_dir = EDITIONS[edition].output_dir
    page_dir = output_dir / day.isoformat()
    page_dir.mkdir(parents=True, exist_ok=True)
    write_text(page_dir / "index.html", generate_world_page(day, data, known_dates, edition))
    days = sorted(date.fromisoformat(d) for d in published_dates(edition))
    write_text(output_dir / "index.html", generate_world_index_page(days, edition))
    write_dates_manifest(known_dates)
    return day, len(data["stories"])


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Render a world-news sidecar.")
    ap.add_argument("--edition", choices=list(TITLES), default="world")
    ap.add_argument("--sidecar", type=Path, help="default: the edition's latest.json")
    ap.add_argument("--no-publish", action="store_true")
    args = ap.parse_args()
    sidecar, title = args.sidecar or sidecar_path(args.edition), TITLES[args.edition]
    if not sidecar.exists():
        ap.error(f"sidecar not found: {sidecar}")
    day, count = build_pages(sidecar, edition=args.edition)
    log.info("%s: rendered %d stories for %s", title, count, day)
    if not count or args.no_publish:
        return
    if not git_commit_and_push():
        return
    url = f"{GITHUB_PAGES_URL}{args.edition}/{day.isoformat()}/"
    if wait_for_pages_live([url]):
        send_email(to_address=email_to_address, subject="links", body=f"{title}:\n{url}")
    else:
        notify_gotify(f"{title} page did not go live", url)


if __name__ == "__main__":
    main()

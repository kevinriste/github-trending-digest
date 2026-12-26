import json
from datetime import date
from pathlib import Path

import editions
import world_edition
from trending_digest import maybe_render_world_edition


FIXTURE = Path(__file__).parent / "fixtures" / "world-sidecar-2026-11-29.json"


def test_loader_reads_prototype_derived_fixture():
    day, data = world_edition.load_sidecar(FIXTURE)
    assert day == date(2026, 11, 29)
    assert len(data["stories"]) == 10
    assert data["stories"][0]["sources"][0]["name"] == "BBC"


def test_page_structure_empty_optional_blocks_and_escaping():
    day, data = world_edition.load_sidecar(FIXTURE)
    data["stories"][0]["headline"] = '<script>alert("x")</script>'
    data["stories"][0]["sources"] = [{"name": "A&B", "url": 'https://example.com/?a=1&b="2"'}]
    page = world_edition.generate_world_page(day, data, {"gh": set(), "hn": set(), "ai": set(), "world": set()})
    assert page.count("<article>") == 1
    assert page.count('<section class="repo">') == 10
    assert "World News Brief - November 29, 2026</h1>" in page
    assert "<script>alert" not in page
    assert "&lt;script&gt;alert" in page
    assert "A&amp;B" in page
    assert "&amp;b=&quot;2&quot;" in page
    assert "Watchlist</h2>" not in page
    assert "Also considered" not in page


def test_optional_sections_render():
    day, data = world_edition.load_sidecar(FIXTURE)
    data["watchlist"] = [{"topic": "North Korea", "since": "2026-10-30", "summary": "First\n\nSecond", "sources": []}]
    data["near_misses"] = [{"headline": "Other", "reason": "Small impact"}]
    page = world_edition.generate_world_page(day, data)
    assert "Watchlist</h2>" in page
    assert "Also considered" in page
    assert "Small impact" in page
    assert page.count('<section class="repo">') == 11


def test_briefs_render_after_stories():
    day, data = world_edition.load_sidecar(FIXTURE)
    assert "Also happening" not in world_edition.generate_world_page(day, data)
    data["briefs"] = [{"headline": "A <b>government</b> fell", "region": "Nepal", "grim": False, "summary": "It fell.",
                       "sources": [{"name": "BBC", "url": "https://example.com/n"}]}]
    page = world_edition.generate_world_page(day, data)
    assert page.index("10. ") < page.index("<h2>Also happening</h2>") < page.index("It fell.")
    assert "A &lt;b&gt;government" in page
    assert page.count('<section class="repo">') == 11


def test_build_pages_and_pickup_skips_existing(tmp_path, monkeypatch):
    monkeypatch.setattr(editions, "DOCS_DIR", tmp_path)
    monkeypatch.setattr(world_edition, "DEFAULT_SIDECAR", FIXTURE)
    day = maybe_render_world_edition({"gh": set(), "hn": set(), "ai": set()})
    assert day == date(2026, 11, 29)
    assert (tmp_path / "world" / "2026-11-29" / "index.html").exists()
    assert "2026-11-29" in (tmp_path / "world" / "index.html").read_text()
    assert json.loads((tmp_path / "dates.json").read_text())["world"] == ["2026-11-29"]
    assert maybe_render_world_edition() is None


def test_pickup_missing_sidecar(tmp_path, monkeypatch):
    monkeypatch.setattr(world_edition, "DEFAULT_SIDECAR", tmp_path / "missing.json")
    assert maybe_render_world_edition() is None


def test_science_edition_uses_its_own_names_folder_and_sidecar(tmp_path, monkeypatch):
    sidecar = tmp_path / "latest.json"
    sidecar.write_text(FIXTURE.read_text())
    monkeypatch.setattr(editions, "DOCS_DIR", tmp_path / "docs")
    monkeypatch.setattr(world_edition, "SCIENCE_SIDECAR", sidecar)
    monkeypatch.delenv("SCIENCE_SIDECAR", raising=False)
    assert maybe_render_world_edition({"gh": set(), "hn": set(), "ai": set()}, "science") == date(2026, 11, 29)
    page = (tmp_path / "docs" / "science" / "2026-11-29" / "index.html").read_text()
    calendar = (tmp_path / "docs" / "science" / "index.html").read_text()
    assert "<h1>Science &amp; Nature - November 29, 2026</h1>" in page and 'data-gtd-edition="science"' in page
    assert "gtd:read_days:science:v1" in page and "World News" not in page
    assert "<h1>Science &amp; Nature Calendar</h1>" in calendar and "gtd:read_days:science:v1" in calendar
    assert json.loads((tmp_path / "docs" / "dates.json").read_text())["science"] == ["2026-11-29"]
    assert not (tmp_path / "docs" / "world").exists()
    assert maybe_render_world_edition(edition="science") is None  # already published

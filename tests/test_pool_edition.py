import json
from datetime import date

import pytest

import editions
import pool_edition as pe
import trending_digest

DAY = date(2026, 12, 25)
PAGE = '''<table>
<tr class="athing submission" id="11"><td><span class="titleline"><a href="https://www.a.test/x">Snails &amp; ladders</a></span></td></tr>
<tr><td><span class="score">42 points</span> <a href="item?id=11">9&nbsp;comments</a></td></tr>
<tr class="spacer"></tr>
<tr class="athing submission" id="12"><td><span class="titleline"><a href="item?id=12">Ask HN: Stairs?</a></span></td></tr>
<tr><td><span class="score">1 point</span> <a href="item?id=12">discuss</a></td></tr>
</table><a class="morelink" href="pool?next=12&amp;n=31">More</a>'''


def _edition(n=5):
    return {"edition_date": DAY.isoformat(), "generated_at": "2026-12-25T12:00:00+00:00",
            "stories": [{"rank": i, "id": i, "headline": f"Story <{i}>", "kind": "history", "summary": "One.\n\nTwo.",
                         "why": "Because.", "site": "a.test", "sources": [{"name": "a.test", "url": "https://a.test/x"}]}
                        for i in range(1, n + 1)],
            "near_misses": [{"id": 99, "headline": "Left <b>over", "reason": "Slight.", "url": "https://b.test/"}],
            "stats": {"pool": 120, "model": "m"}}


@pytest.fixture
def docs(tmp_path, monkeypatch):
    monkeypatch.setattr(editions, "DOCS_DIR", tmp_path / "docs")
    (tmp_path / "docs").mkdir()
    return tmp_path / "docs"


def test_parse_pool():
    items, more = pe.parse_pool(PAGE)
    assert items[0] == {"id": 11, "title": "Snails & ladders", "url": "https://www.a.test/x", "site": "a.test", "score": 42, "comments": 9}
    assert items[1]["url"] == "https://news.ycombinator.com/item?id=12" and items[1]["comments"] == 0
    assert more == "https://news.ycombinator.com/pool?next=12&n=31"


def _pick(i, kind="history", grim=False):
    return {"id": i, "headline": f"H{i}", "kind": kind, "grim": grim}


def test_take_ranked_drops_grim_and_caps_kinds():
    ranked = [_pick(0, grim=True), _pick(1, "software"), _pick(2, "software"), _pick(3, "software"), _pick(3), _pick(99),
              {"id": 4, "headline": "unlabelled", "kind": "history"}] + [_pick(i) for i in range(5, 13)]
    chosen, rest = pe.take_ranked(ranked, 20)
    assert [p["id"] for p in chosen] == [1, 2, 5, 6, 7, 8, 9, 10]
    assert [p["id"] for p in rest] == [3, 11, 12]


def test_take_ranked_exceeds_cap_only_to_reach_minimum():
    chosen, _ = pe.take_ranked([_pick(i, "software") for i in range(7)], 20)
    assert len(chosen) == pe.MIN_STORIES


def test_podcast_script_has_metadata_and_no_links_in_body():
    header, body = pe.render_podcast(_edition()).split("\n\n", 1)
    assert header.startswith("META_FROM: Second Chance")
    assert "META_SOURCE_URL: https://www.kevinriste.com/github-trending-digest/pool/2026-12-25/" in header
    assert "https://" not in body and body.count("Story <") == 5


def test_publish_writes_page_sidecar_calendar_and_script(docs, tmp_path):
    intake = tmp_path / "intake"
    intake.mkdir()
    pe.publish(_edition(), intake=intake)
    page = (docs / "pool/2026-12-25/index.html").read_text()
    assert page.count("<article>") == 1 and page.count('<section class="repo">') == 5
    assert "Story &lt;1&gt;" in page and "Left &lt;b&gt;over" in page
    assert "2026-12-25" in (docs / "pool/index.html").read_text()
    assert json.loads((docs / "dates.json").read_text())["pool"] == ["2026-12-25"]
    assert len(list(intake.glob("*.txt"))) == 1 and not list(intake.glob("*.tmp"))
    assert pe.past_editions()[0]["stories"][0]["id"] == 1


def test_due_every_three_days(docs):
    assert pe.is_due(DAY)
    (docs / "pool/2026-12-25").mkdir(parents=True)
    assert not pe.is_due(date(2026, 12, 27))
    assert pe.is_due(date(2026, 12, 28))


def test_build_skips_used_stories_and_survives_one_failure(docs, monkeypatch):
    pool = [{"id": i, "title": f"T{i}", "url": f"https://a.test/{i}", "site": "a.test", "score": 1, "comments": 0} for i in range(12)]
    offered = []
    monkeypatch.setattr(pe, "past_editions", lambda: [{"stories": [{"id": 0, "headline": "Old"}], "near_misses": [{"id": 1}]}])
    monkeypatch.setattr(pe, "fetch_pool", lambda: pool)
    monkeypatch.setattr(pe, "world_editions", lambda: [{"stories": [{"headline": "World ran it", "sources": [
        {"name": "a", "url": "http://www.a.test/11/?utm_source=openai"}]}], "briefs": []}])

    def choose(items, past):
        offered.extend(x["id"] for x in items)
        assert "World ran it" in [s["headline"] for s in pe.published_stories(past)]
        return [{**_pick(x["id"]), "item": x} for x in items[:6]], []

    def write(pick, day):
        if pick["id"] == 3:
            raise RuntimeError("boom")
        return {"id": pick["id"], "headline": pick["headline"]}

    monkeypatch.setattr(pe, "choose", choose)
    monkeypatch.setattr(pe, "write_story", write)
    edition = pe.build_edition(DAY, {2})
    assert offered == list(range(3, 11))  # 0-2 used here before, 11 used by World News
    assert [(s["rank"], s["id"]) for s in edition["stories"]] == [(1, 4), (2, 5), (3, 6), (4, 7), (5, 8)]


def test_url_key_keeps_meaningful_queries():
    assert pe.url_key("https://www.a.test/x/?utm_source=q") == pe.url_key("http://a.test/x")
    assert pe.url_key("https://y.test/watch?v=1") != pe.url_key("https://y.test/watch?v=2")


def test_choose_shows_published_headlines_to_both_prompts(monkeypatch):
    prompts = []

    def ask(prompt, key):
        prompts.append(prompt)
        return [0] if key == "ids" else [_pick(0)]

    monkeypatch.setattr(pe, "ask_json", ask)
    monkeypatch.setattr(pe, "extract", lambda item: "text")
    monkeypatch.setattr(pe, "thread", lambda item: ("", []))
    items = [{"id": 5, "title": "T", "url": "https://a.test/5", "site": "a.test", "score": 1, "comments": 0}]
    pe.choose(items, [{"stories": [{"headline": "Snails, from World News"}]}])
    assert len(prompts) == 2 and all("Snails, from World News" in p for p in prompts)


def test_failure_never_sinks_the_daily_run(docs, monkeypatch):
    sent = []
    monkeypatch.setattr(pe, "recent_hn_ids", lambda conn, day: set())
    monkeypatch.setattr(pe, "build_edition", lambda *a: (_ for _ in ()).throw(ValueError("empty pool")))
    monkeypatch.setattr(trending_digest, "notify_gotify", lambda *a: sent.append(a))
    assert trending_digest.maybe_render_pool_edition(None, DAY) is None
    assert sent == [("Second Chance edition failed", "empty pool")]
    assert not (docs / "pool").exists()


def test_science_stories_count_as_published(tmp_path, monkeypatch):
    for name in ("world", "science"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "2026-12-12.json").write_text(json.dumps({"stories": [{"headline": name}]}))
        (tmp_path / name / "latest.json").write_text("{}")
    monkeypatch.setattr(pe, "WORLD_EDITIONS", tmp_path / "world")
    monkeypatch.setattr(pe, "SCIENCE_EDITIONS", tmp_path / "science")
    assert [s["headline"] for s in pe.published_stories(pe.world_editions())] == ["world", "science"]

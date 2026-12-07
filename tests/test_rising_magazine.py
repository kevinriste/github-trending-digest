from datetime import date, datetime, timedelta, timezone
import hashlib

import morning_edition as magazine
import rising

DAY = date(2026, 12, 8)


class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows = []
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def execute(self, query, params=None):
        self.conn.queries.append((query, params))
        if 'FROM gh_featured' in query:
            self.rows = self.conn.featured
        elif "gr.period='daily'" in query:
            self.rows = self.conn.history
        elif 'FROM gh_rising_actors' in query:
            self.rows = self.conn.actors
        else:
            self.rows = []
    def fetchall(self): return self.rows


class Conn:
    def __init__(self, featured=(), history=(), actors=()):
        self.queries = []
        self.featured = featured
        self.history = history
        self.actors = actors
    def cursor(self, **kwargs): return Cursor(self)


def repo(name, source='trending', gain=100, suspicious=False):
    return {'name': name, 'url': 'https://github.com/' + name, 'stars': '1,000',
            'period_stars': f'+{gain} today', 'gain_7d': gain * 7,
            'source': source, 'age_days': 12, 'suspicious': suspicious,
            'bad_share': .625, 'deleted_share': .25, 'farm_n': 40}


def test_search_windows_split_and_paginate(monkeypatch):
    calls = []
    def fake_search(query, page=1):
        calls.append((query, page))
        if query.startswith('created:2026-10-09..2026-10-15'):
            return {'total_count': 1001, 'items': []}
        return {'total_count': 1, 'items': [{'full_name': 'o/r', 'created_at': '2026-11-01T00:00:00Z',
            'stargazers_count': 400, 'forks_count': 3, 'open_issues_count': 1}]}
    monkeypatch.setattr(rising, '_search', fake_search)
    conn = Conn()
    count = rising.collect_snapshot(conn, DAY)
    assert count == 10
    assert any('2026-10-09..2026-10-12' in q for q, _ in calls)
    assert any('2026-10-13..2026-10-15' in q for q, _ in calls)
    assert not any(page > 1 for _, page in calls)


def test_gain_uses_nearest_week_then_day_then_age():
    current = {'stars': 1000, 'created_at': DAY-timedelta(days=20)}
    assert rising._gain(current, [{'snap_date': DAY-timedelta(days=8), 'stars': 700}], DAY) == (300, False)
    assert rising._gain(current, [{'snap_date': DAY-timedelta(days=1), 'stars': 900}], DAY) == (700, True)
    assert rising._gain(current, [], DAY) == (350, True)


def test_farm_thresholds_and_unknown():
    now = datetime.now(timezone.utc)
    established = {'exists': True, 'created_at': date(2020,1,1), 'followers': 5,
                   'public_repos': 5, 'fetched_at': now}
    deleted = dict(established, exists=False)
    young = dict(established, created_at=date.today())
    conn = Conn(actors=[dict(established, actor=f'a{i}') for i in range(14)])
    assert rising.farm_score(conn, 'o/r')['suspicious'] is False
    conn.actors = [dict(deleted, actor=f'd{i}') for i in range(4)] + [dict(established, actor=f'e{i}') for i in range(11)]
    score = rising.farm_score(conn, 'o/r')
    assert score['suspicious'] and score['deleted_share'] >= .25
    conn.actors = [dict(young, actor=f'y{i}') for i in range(8)] + [dict(established, actor=f'e{i}') for i in range(7)]
    assert rising.farm_score(conn, 'o/r')['suspicious']


def test_repeat_suspicious_and_duplicate_selection():
    prior = DAY-timedelta(days=3)
    conn = Conn(featured=[{'full_name': 'old/repo', 'first_day': prior}])
    trending = [repo('old/repo', gain=500), repo('same/repo', gain=300), repo('fresh/repo', gain=200)]
    rising_rows = [repo('same/repo', 'rising', gain=600), repo('farm/repo', 'rising', gain=400, suspicious=True)]
    spreads, fold = magazine.select_gh_magazine(conn, DAY, trending, rising_rows)
    assert [r['name'] for r in spreads] == ['same/repo', 'fresh/repo']
    assert spreads[0]['source'] == 'trending' and spreads[0]['gain_7d'] == 4200
    assert [r['name'] for r in fold] == ['old/repo', 'farm/repo']
    assert fold[0]['first_featured'] == prior


def test_magazine_markup_and_dynamic_count():
    items = [dict(repo('fresh/repo'), _rising_magazine=True)]
    fold = [dict(repo('farm/repo', 'rising', suspicious=True), first_featured=DAY-timedelta(days=2))]
    assignment = [{'archetype_id': 'stat-hero', 'kicker': 'New', 'headline': 'Fresh',
                   'lede': 'A new project', 'big_figure': '1k'}]
    html = magazine.generate_morning_edition_html(magazine.CONFIGS['gh'], DAY, items, assignment, fold_items=fold)
    assert 'One story, before your coffee.' in html
    assert 'href="#story-1"' in html
    assert 'https://github.com/fresh/repo' in html and '>fresh/repo</a>' in html
    assert 'Still on the charts · 1 repos' in html
    assert 'first featured <a href="../2026-12-06/">Dec 6</a>' in html
    assert '⚠ suspicious stars: 62% of 40 sampled stargazers' in html
    assert html.count('class="dossier-entry"') == 1
    empty = magazine.generate_morning_edition_html(magazine.CONFIGS['gh'], DAY, [], [], fold_items=[])
    assert 'Zero stories, before your coffee.' in empty
    assert 'class="dossier"' not in empty


def test_old_gh_and_hn_render_have_no_new_markup():
    for source, day in [('gh', magazine.RISING_START-timedelta(days=1)), ('hn', DAY)]:
        config = magazine.CONFIGS[source]
        html = magazine.generate_morning_edition_html(config, day, [], [])
        assert 'gh-contents' not in html
        assert 'still-charting' not in html
        assert config.headline in html


def test_prelaunch_gh_and_hn_are_byte_identical_to_original_renderer(monkeypatch):
    # Hashes captured from HEAD:morning_edition.py before Rising changes.
    monkeypatch.setattr(magazine, 'get_git_sha', lambda: 'fixture')
    item = {'name':'owner/repo','title':'A story','url':'https://github.com/owner/repo',
            'summary':'Analysis','stars':'1,000','period_stars':'+100 today',
            'score':100,'comment_count':50}
    assignment = [{'archetype_id':'stat-hero','kicker':'Test','headline':'A story',
                   'lede':'Description','big_figure':'1'}]
    expected = {'gh':'4adf961d1fe6cb8a0e2e1528ece1d75e09b38861396eaafd9dca9e097adf2815',
                'hn':'10e7a2274fa65c6a869e374102a56eeb7b89ec12b70326bea59b082db16f2336'}
    for source, digest in expected.items():
        html = magazine.generate_morning_edition_html(magazine.CONFIGS[source],
                    date(2026,12,6), [item], assignment)
        assert hashlib.sha256(html.encode()).hexdigest() == digest


def test_actor_lookup_treats_not_found_as_deleted(monkeypatch):
    import rising

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": {"a0": {"createdAt": "2020-01-01T00:00:00Z", "followers": {"totalCount": 3},
                                    "repositories": {"totalCount": 5}}, "a1": None},
                    "errors": [{"type": "NOT_FOUND", "path": ["a1"]}]}

    monkeypatch.setattr(rising.requests, "post", lambda *a, **k: Resp())
    monkeypatch.setattr("trending_digest.get_github_token", lambda: "x")
    data = rising._graphql_users("query { }")
    assert data["a1"] is None and data["a0"]["followers"]["totalCount"] == 3


def test_actor_lookup_raises_on_other_errors(monkeypatch):
    import pytest
    import rising

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": None, "errors": [{"type": "RATE_LIMITED"}]}

    monkeypatch.setattr(rising.requests, "post", lambda *a, **k: Resp())
    monkeypatch.setattr("trending_digest.get_github_token", lambda: "x")
    monkeypatch.setattr("trending_digest.time.sleep", lambda s: None, raising=False)
    with pytest.raises(RuntimeError):
        rising._graphql_users("query { }")

"""Young GitHub repositories ranked by recent star growth."""

import gzip
import json
import logging
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

import requests
from psycopg.rows import dict_row

API_GAP_SECONDS = 2.1
_last_search = 0.0
API_COUNTS = {"search": 0, "graphql": 0, "archive": 0}


def init_tables(conn):
    statements = [
        """CREATE TABLE IF NOT EXISTS gh_rising_snapshots (
            snap_date DATE, full_name TEXT, created_at DATE, stars INT, forks INT,
            open_issues INT, description TEXT, language TEXT,
            PRIMARY KEY(snap_date, full_name))""",
        """CREATE TABLE IF NOT EXISTS gh_rising_actors (
            full_name TEXT, actor TEXT, seen_date DATE,
            PRIMARY KEY(full_name, actor))""",
        """CREATE TABLE IF NOT EXISTS gh_actor_info (
            login TEXT PRIMARY KEY, exists BOOL, created_at DATE, followers INT,
            public_repos INT, fetched_at TIMESTAMPTZ)""",
        """CREATE TABLE IF NOT EXISTS gh_featured (
            day DATE, full_name TEXT, source TEXT,
            PRIMARY KEY(day, full_name))""",
        "CREATE INDEX IF NOT EXISTS gh_rising_actors_recent ON gh_rising_actors(full_name, seen_date DESC)",
    ]
    with conn.cursor() as cur:
        for statement in statements:
            cur.execute(statement)


def _search(query, page=1):
    global _last_search
    from trending_digest import get_github_token, retry_fetch
    elapsed = time.monotonic() - _last_search
    if _last_search and elapsed < API_GAP_SECONDS:
        time.sleep(API_GAP_SECONDS - elapsed)
    params = urlencode({"q": query, "sort": "stars", "order": "desc", "per_page": 100, "page": page})

    def fetch():
        response = requests.get(
            "https://api.github.com/search/repositories?" + params,
            headers={"Authorization": "Bearer " + get_github_token(), "Accept": "application/vnd.github+json"},
            timeout=40,
        )
        response.raise_for_status()
        return response.json()

    _last_search = time.monotonic()
    API_COUNTS["search"] += 1
    return retry_fetch(fetch)


def collect_snapshot(conn, day):
    """Search all young repos in bounded creation windows; upsert today's snapshot."""
    start = day - timedelta(days=60)
    end = day
    pending = []
    cursor = start
    while cursor <= end:
        right = min(cursor + timedelta(days=6), end)
        pending.append((cursor, right))
        cursor = right + timedelta(days=1)
    count = 0
    while pending:
        left, right = pending.pop(0)
        query = f"created:{left}..{right} stars:>=300"
        first = _search(query)
        if first.get("total_count", 0) > 1000:
            if left == right:
                raise RuntimeError(f"GitHub search exceeds 1000 results for {left}")
            midpoint = left + timedelta(days=(right - left).days // 2)
            pending[:0] = [(left, midpoint), (midpoint + timedelta(days=1), right)]
            continue
        pages = (first.get("total_count", 0) + 99) // 100
        for page, payload in [(1, first)] + [(p, None) for p in range(2, pages + 1)]:
            data = payload if payload is not None else _search(query, page)
            with conn.cursor() as cur:
                for repo in data.get("items", []):
                    cur.execute("""INSERT INTO gh_rising_snapshots
                        (snap_date, full_name, created_at, stars, forks, open_issues, description, language)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (snap_date, full_name) DO UPDATE SET
                        created_at=EXCLUDED.created_at, stars=EXCLUDED.stars,
                        forks=EXCLUDED.forks, open_issues=EXCLUDED.open_issues,
                        description=EXCLUDED.description, language=EXCLUDED.language""",
                        (day, repo["full_name"], date.fromisoformat(repo["created_at"][:10]),
                         repo["stargazers_count"], repo.get("forks_count", 0),
                         repo.get("open_issues_count", 0), repo.get("description"), repo.get("language")))
                    count += 1
    logging.info("Rising snapshot %s: %d search results, %d API calls", day, count, API_COUNTS["search"])
    return count


def collect_actors(conn, day):
    yesterday = day - timedelta(days=1)
    with conn.cursor() as cur:
        cur.execute("SELECT full_name FROM gh_rising_snapshots WHERE snap_date=%s", (day,))
        names = {row[0].lower(): row[0] for row in cur.fetchall()}
    saved = 0
    for hour in range(24):
        url = f"https://data.gharchive.org/{yesterday}-{hour}.json.gz"
        try:
            with requests.get(url, stream=True, timeout=(15, 120)) as response:
                response.raise_for_status()
                API_COUNTS["archive"] += 1
                response.raw.decode_content = False
                with gzip.GzipFile(fileobj=response.raw) as stream:
                    for line in stream:
                        if b'WatchEvent' not in line:
                            continue
                        event = json.loads(line)
                        if event.get("type") != "WatchEvent":
                            continue
                        name = names.get((event.get("repo") or {}).get("name", "").lower())
                        actor = (event.get("actor") or {}).get("login")
                        if not name or not actor:
                            continue
                        with conn.cursor() as cur:
                            cur.execute("""INSERT INTO gh_rising_actors(full_name, actor, seen_date)
                                VALUES (%s,%s,%s) ON CONFLICT (full_name,actor)
                                DO UPDATE SET seen_date=GREATEST(gh_rising_actors.seen_date,EXCLUDED.seen_date)""",
                                (name, actor, yesterday))
                        saved += 1
        except Exception as exc:
            logging.warning("GH Archive hour %s failed: %s", hour, exc)
    logging.info("Rising actors %s: %d matching events", yesterday, saved)
    return saved


def _graphql_users(query):
    """POST a GraphQL query whose NOT_FOUND errors are expected (deleted accounts map to null)."""
    from trending_digest import get_github_token, retry_fetch

    def fetch():
        response = requests.post("https://api.github.com/graphql", json={"query": query},
                                 headers={"Authorization": "Bearer " + get_github_token()}, timeout=40)
        response.raise_for_status()
        payload = response.json()
        other = [e for e in payload.get("errors") or [] if e.get("type") != "NOT_FOUND"]
        if other or payload.get("data") is None:
            raise RuntimeError(f"GraphQL errors: {other or payload.get('errors')}")
        return payload["data"]
    return retry_fetch(fetch)


def _fetch_actor_info(conn, logins):
    for offset in range(0, len(logins), 25):
        batch = logins[offset:offset + 25]
        aliases = " ".join(f'a{i}: user(login: {json.dumps(login)}) {{ createdAt followers {{ totalCount }} repositories {{ totalCount }} }}'
                           for i, login in enumerate(batch))
        API_COUNTS["graphql"] += 1
        data = _graphql_users("query { " + aliases + " }")
        with conn.cursor() as cur:
            for i, login in enumerate(batch):
                user = data.get(f"a{i}")
                cur.execute("""INSERT INTO gh_actor_info(login, exists, created_at, followers, public_repos, fetched_at)
                    VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(login) DO UPDATE SET
                    exists=EXCLUDED.exists, created_at=EXCLUDED.created_at,
                    followers=EXCLUDED.followers, public_repos=EXCLUDED.public_repos,
                    fetched_at=EXCLUDED.fetched_at""",
                    (login, user is not None, date.fromisoformat(user["createdAt"][:10]) if user else None,
                     user["followers"]["totalCount"] if user else None,
                     user["repositories"]["totalCount"] if user else None,
                     datetime.now(timezone.utc)))


def farm_score(conn, full_name, allow_network=True):
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""SELECT a.actor, i.exists, i.created_at, i.followers, i.public_repos, i.fetched_at
            FROM gh_rising_actors a LEFT JOIN gh_actor_info i ON lower(i.login)=lower(a.actor)
            WHERE lower(a.full_name)=lower(%s) ORDER BY a.seen_date DESC, a.actor LIMIT 40""", (full_name,))
        rows = cur.fetchall()
    stale = [r["actor"] for r in rows if r["fetched_at"] is None or
             r["fetched_at"] < datetime.now(timezone.utc) - timedelta(days=30)]
    if stale and allow_network:
        _fetch_actor_info(conn, stale)
        return farm_score(conn, full_name, allow_network)
    n = len(rows)
    deleted = sum(r["exists"] is False for r in rows)
    cutoff = date.today() - timedelta(days=120)
    bad = sum(bool(r["fetched_at"]) and (r["exists"] is False or
              (r["created_at"] and r["created_at"] >= cutoff) or
              ((r["followers"] or 0) == 0 and (r["public_repos"] or 0) <= 1)) for r in rows)
    deleted_share = deleted / n if n else 0
    bad_share = bad / n if n else 0
    # Small samples count only when nearly unanimous (malware lures sit at 90-100%).
    suspicious = (n >= 15 and (deleted_share >= .25 or bad_share >= .5)) or (n >= 8 and bad_share >= .8)
    return {"suspicious": suspicious,
            "deleted_share": deleted_share, "bad_share": bad_share, "farm_n": n}


def _safe_farm_score(conn, full_name, allow_network):
    try:
        return farm_score(conn, full_name, allow_network)
    except Exception as exc:  # a lookup failure must not sink the Rising list
        logging.warning("farm_score failed for %s: %s", full_name, exc)
        return {"suspicious": False, "deleted_share": 0, "bad_share": 0, "farm_n": 0}


def _gain(current, history, day):
    target = day - timedelta(days=7)
    week = [r for r in history if 5 <= (day-r["snap_date"]).days <= 9]
    if week:
        old = min(week, key=lambda r: abs((r["snap_date"]-target).days))
        return max(0, current["stars"] - old["stars"]), False
    previous = next((r for r in history if r["snap_date"] == day-timedelta(days=1)), None)
    if previous:
        return max(0, 7*(current["stars"]-previous["stars"])), True
    age = max((day-current["created_at"]).days, 1)
    return 7*current["stars"] / age, True


def rising_rows(conn, day, limit=20, allow_summary_generation=True):
    from trending_digest import get_latest_gh_summary, get_or_generate_gh_summary
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""SELECT s.*, r.id AS repo_id FROM gh_rising_snapshots s
            LEFT JOIN gh_repos r ON lower(r.full_name)=lower(s.full_name)
            WHERE s.snap_date=%s AND s.created_at BETWEEN %s AND %s""",
            (day, day-timedelta(days=60), day))
        current = [dict(r) for r in cur.fetchall()]
        names = [r["full_name"] for r in current]
        cur.execute("""SELECT snap_date, full_name, stars FROM gh_rising_snapshots
            WHERE snap_date BETWEEN %s AND %s AND full_name=ANY(%s)""",
            (day-timedelta(days=9), day-timedelta(days=1), names))
        history = {}
        for row in cur.fetchall():
            history.setdefault(row["full_name"], []).append(row)
    for row in current:
        row["gain_7d"], row["gain_estimated"] = _gain(row, history.get(row["full_name"], []), day)
    current.sort(key=lambda r: (-r["gain_7d"], r["full_name"]))
    result = []
    for row in current[:limit]:
        name = row["full_name"]
        with conn.cursor() as cur:
            # Existing gh_repos rows belong to the trending pipeline: insert only, never overwrite.
            cur.execute("""INSERT INTO gh_repos(full_name,url,description,language) VALUES (%s,%s,%s,%s)
                ON CONFLICT(full_name) DO NOTHING""",
                (name, f"https://github.com/{name}", row["description"], row["language"]))
            cur.execute("SELECT id FROM gh_repos WHERE full_name=%s", (name,))
            repo_id = cur.fetchone()[0]
        age = max((day-row["created_at"]).days, 0)
        daily = row["gain_7d"] / 7
        result.append({"name": name, "url": f"https://github.com/{name}",
            "description": row["description"] or "No description", "language": row["language"] or "Unknown",
            "stars": f'{row["stars"]:,}', "period_stars": f'+{daily:,.0f} / day (7-day avg)' + (' (est.)' if row["gain_estimated"] else ''),
            "repo_id": repo_id, "earliest_seen": None, "streak_days": 0, "seen_before": False,
            "source": "rising", "age_days": age, "gain_7d": row["gain_7d"],
            "gain_estimated": row["gain_estimated"], **_safe_farm_score(conn, name, allow_summary_generation)})
        item = result[-1]
        if allow_summary_generation:
            item["summary"] = get_or_generate_gh_summary(conn, item, day)
        else:
            latest = get_latest_gh_summary(conn, repo_id)
            item["summary"] = latest["summary_text"] if latest else ""
    return result

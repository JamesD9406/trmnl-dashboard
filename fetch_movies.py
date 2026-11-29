"""
Upcoming theatrical releases picked and ranked by movies.json, pushed as
merge_variables to a second TRMNL private plugin (the "movies" screen).

Required environment variables:
  TRMNL_MOVIES_WEBHOOK_URL  webhook URL of the movies private plugin (a
                            different plugin from the main dashboard's)
  TMDB_API_KEY              TMDB "API Read Access Token" (preferred) or v3
                            "API Key", from https://www.themoviedb.org/settings/api

Optional:
  TIMEZONE                  IANA tz name, default "Europe/London" (shared with
                            fetch_and_push.py)

  python fetch_movies.py --pin-ids
      Look up the TMDB id of every director/actor/studio in movies.json that
      doesn't have one and save it there (only TMDB_API_KEY needed). Run it
      locally after adding names, check the ids, and commit.

How it picks movies: TMDB's /discover/movie ANDs different filters together,
but we want "matches ANY preference". So it runs one discover query per
preference category (OR within a category via "|"), merges the results, then
fetches each candidate's credits/companies/regional release dates to work
out exactly which preferences it matches. A followed director only counts if
they're credited as Director, not producer. Score = sum of matched weights;
the top max_results are shown, in release-date order.

This product uses the TMDB API but is not endorsed or certified by TMDB.
"""

import json
import sys
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import requests

import fetch_and_push as app

TMDB = "https://api.themoviedb.org/3"

# movies.json "release_types" -> TMDB release type codes.
RELEASE_TYPES = {
    "premiere": [1],
    "theatrical": [2, 3],  # limited + wide
    "digital": [4],
    "physical": [5],
    "tv": [6],
}

CATEGORIES = ("directors", "actors", "studios", "genres")
DISCOVER_PARAM = {
    "directors": "with_crew",
    "actors": "with_cast",
    "studios": "with_companies",
    "genres": "with_genres",
}
# Only count an actor if billed this high; skips uncredited cameos.
MAX_CAST_ORDER = 15
# A movie counts as "popular" if it's in the top N by popularity in the window.
POPULAR_POOL = 10

TITLE_MAX = 42
REASONS_MAX = 64

DEFAULTS = {
    "region": "CA",
    "language": "en-US",
    "horizon_days": 60,
    "max_results": 5,
    "release_types": ["theatrical"],
}
DISCOVERY_DEFAULTS = {"include_popular": True, "popular_weight": 2, "max_popular_only": 1}


class TMDBUnavailable(Exception):
    """TMDB couldn't be reached / answered garbage; skip this push."""


def load_config(path="movies.json"):
    """Load and validate movies.json. Shape errors are fatal (config bugs);
    a single name that can't be found on TMDB is only skipped later."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        app.fail(f"{path} not found — see SETUP.md for how to configure movies")
    except json.JSONDecodeError as exc:
        app.fail(f"{path} is not valid JSON: {exc}")
    if not isinstance(raw, dict):
        app.fail(f"{path} must be a JSON object")

    cfg = {**DEFAULTS, **raw}
    cfg["discovery"] = {**DISCOVERY_DEFAULTS, **(raw.get("discovery") or {})}

    for rt in cfg["release_types"]:
        if rt not in RELEASE_TYPES:
            app.fail(f'{path}: unknown release type {rt!r}; use one of {", ".join(RELEASE_TYPES)}')

    prefs = raw.get("preferences") or {}
    for category in prefs:
        if category not in CATEGORIES:
            app.fail(f'{path}: unknown preference category {category!r}; use {", ".join(CATEGORIES)}')
    cfg["preferences"] = {}
    for category in CATEGORIES:
        entries = prefs.get(category) or []
        for i, entry in enumerate(entries):
            if not isinstance(entry, dict) or not entry.get("name"):
                app.fail(f'{path}: preferences.{category}[{i}] needs a "name"')
            if not isinstance(entry.get("weight", 1), (int, float)):
                app.fail(f'{path}: preferences.{category}[{i}] ({entry["name"]}): "weight" must be a number')
        cfg["preferences"][category] = [{"weight": 1, **e} for e in entries]
    return cfg


def tmdb_get(path, key, **params):
    headers = {}
    if key.startswith("eyJ"):  # v4 Read Access Token (a JWT)
        headers["Authorization"] = f"Bearer {key}"
    else:  # v3 API key
        params["api_key"] = key
    return app.get_json(f"{TMDB}{path}", params=params, headers=headers)


def genre_lookup(key):
    """{casefolded genre name: id} from TMDB's (fixed, short) genre list."""
    data = tmdb_get("/genre/movie/list", key, language="en-US")
    return {g["name"].casefold(): g["id"] for g in data["genres"]}


def resolve_ids(cfg, key, genres):
    """Fill in a TMDB id for every preference that doesn't pin one. Names that
    can't be found are warned about and dropped, not fatal."""
    resolved = {}
    for category in CATEGORIES:
        out = []
        for entry in cfg["preferences"][category]:
            name = entry["name"]
            if entry.get("id"):
                out.append({**entry, "id": int(entry["id"])})
                continue
            if category == "genres":
                gid = genres.get(name.casefold())
                if gid is None:
                    valid = ", ".join(sorted(n.title() for n in genres))
                    print(f"WARNING: unknown genre {name!r}; TMDB genres are: {valid}", file=sys.stderr)
                    continue
                out.append({**entry, "id": gid})
                continue

            path = "/search/company" if category == "studios" else "/search/person"
            results = tmdb_get(path, key, query=name).get("results", [])
            exact = [r for r in results if r.get("name", "").casefold() == name.casefold()]
            if category == "studios" and len(exact) > 1:
                # Company search isn't ranked by importance: "A24" lists a
                # one-film London company before the real A24. Prefer the
                # namesake with the most movies.
                exact.sort(key=lambda r: -tmdb_get("/discover/movie", key, with_companies=r["id"])
                           .get("total_results", 0))
            else:
                # Two people can share a name: prefer the one known for the right job.
                dept = {"directors": "Directing", "actors": "Acting"}.get(category)
                exact.sort(key=lambda r: r.get("known_for_department") != dept)
            pick = (exact or results or [None])[0]
            if pick is None:
                print(f"WARNING: no TMDB match for {category[:-1]} {name!r}; skipping", file=sys.stderr)
                continue
            print(f'Resolved {category[:-1]} {name!r} -> TMDB id {pick["id"]}'
                  f' (run "python fetch_movies.py --pin-ids" to save it to movies.json)')
            out.append({**entry, "id": pick["id"]})
        resolved[category] = out
    return resolved


def window(cfg):
    start = datetime.now(ZoneInfo(app.TIMEZONE)).date()
    return start, start + timedelta(days=int(cfg["horizon_days"]))


def release_type_codes(cfg):
    return sorted({code for rt in cfg["release_types"] for code in RELEASE_TYPES[rt]})


def discover(key, cfg, start, end, **filters):
    params = {
        "region": cfg["region"],
        "language": cfg["language"],
        "with_release_type": "|".join(str(c) for c in release_type_codes(cfg)),
        "release_date.gte": start.isoformat(),
        "release_date.lte": end.isoformat(),
        "sort_by": "popularity.desc",
        "include_adult": "false",
        **filters,
    }
    return tmdb_get("/discover/movie", key, **params).get("results", [])


def regional_release(details, region, codes, start, end):
    """Earliest release date in `region` of one of `codes` inside the window.
    Discover's region filter should guarantee one, but verify per movie."""
    for country in details.get("release_dates", {}).get("results", []):
        if country.get("iso_3166_1") != region:
            continue
        dates = sorted(
            date.fromisoformat(r["release_date"][:10])
            for r in country.get("release_dates", [])
            if r.get("type") in codes
        )
        return next((d for d in dates if start <= d <= end), None)
    return None


def score_movie(details, prefs, is_popular, discovery):
    credits = details.get("credits", {})
    pools = {
        "directors": {c["id"] for c in credits.get("crew", []) if c.get("job") == "Director"},
        "actors": {c["id"] for c in credits.get("cast", []) if c.get("order", 99) < MAX_CAST_ORDER},
        "studios": {c["id"] for c in details.get("production_companies", [])},
        "genres": {g["id"] for g in details.get("genres", [])},
    }
    matches = []  # (weight, label)
    for category in CATEGORIES:
        for p in prefs[category]:
            if p["id"] in pools[category]:
                label = f'Dir. {p["name"]}' if category == "directors" else p["name"]
                matches.append((p["weight"], label))
    preference_match = bool(matches)
    if is_popular and discovery["include_popular"]:
        matches.append((discovery["popular_weight"], "Popular"))
    matches.sort(key=lambda m: -m[0])
    return {
        "score": sum(w for w, _ in matches),
        "reasons": [label for _, label in matches],
        "popular_only": bool(matches) and not preference_match,
    }


def truncate(text, limit):
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def join_reasons(reasons, limit=REASONS_MAX):
    """Join reasons (strongest first) with " · ", dropping whole trailing
    reasons that don't fit rather than cutting one off mid-word."""
    text = ""
    for reason in reasons:
        candidate = f"{text} · {reason}" if text else reason
        if len(candidate) > limit:
            break
        text = candidate
    return text or truncate(reasons[0], limit)


def collect_movies(key, cfg):
    start, end = window(cfg)
    prefs = resolve_ids(cfg, key, genre_lookup(key))
    discovery = cfg["discovery"]

    candidates = {}
    for category in CATEGORIES:
        if prefs[category]:
            ids = "|".join(str(p["id"]) for p in prefs[category])
            for m in discover(key, cfg, start, end, **{DISCOVER_PARAM[category]: ids}):
                candidates[m["id"]] = m
    popular_ids = set()
    if discovery["include_popular"]:
        popular = discover(key, cfg, start, end)[:POPULAR_POOL]
        popular_ids = {m["id"] for m in popular}
        for m in popular:
            candidates[m["id"]] = m

    codes = release_type_codes(cfg)
    scored = []
    for movie_id in candidates:
        details = tmdb_get(
            f"/movie/{movie_id}", key,
            language=cfg["language"], append_to_response="credits,release_dates",
        )
        released = regional_release(details, cfg["region"], codes, start, end)
        if released is None:
            continue
        result = score_movie(details, prefs, movie_id in popular_ids, discovery)
        if result["score"] <= 0:
            continue  # e.g. followed "director" was only a producer
        scored.append({"title": details.get("title") or details.get("original_title", "?"),
                       "date": released, **result})

    scored.sort(key=lambda m: (-m["score"], m["date"]))
    picked, popular_only = [], 0
    for m in scored:
        if m["popular_only"]:
            if popular_only >= discovery["max_popular_only"]:
                continue
            popular_only += 1
        picked.append(m)
        if len(picked) >= cfg["max_results"]:
            break
    picked.sort(key=lambda m: (m["date"], -m["score"]))

    tz = ZoneInfo(app.TIMEZONE)
    return [
        {
            "title": truncate(m["title"], TITLE_MAX),
            "weekday": m["date"].strftime("%a"),
            "date": f'{m["date"].strftime("%b")} {m["date"].day}',
            # Local noon, so the template's Today/Tomorrow day-key maths
            # can't slip a day either side.
            "date_ts": int(datetime.combine(m["date"], time(12), tz).timestamp()),
            "reasons": join_reasons(m["reasons"]),
        }
        for m in picked
    ]


def build_movie_variables(key, cfg):
    """Every variable movies_template.html interpolates. Shared with preview.py."""
    try:
        movies = collect_movies(key, cfg)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 401:
            app.fail("TMDB rejected TMDB_API_KEY (401) — check the secret")
        raise TMDBUnavailable(exc) from exc
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        raise TMDBUnavailable(exc) from exc
    return {
        "updated_at": app.fmt_time(datetime.now(ZoneInfo(app.TIMEZONE))),
        "horizon_days": int(cfg["horizon_days"]),
        "movies": movies,
    }


def format_config(raw):
    """JSON text for movies.json in its hand-written style: indented, but each
    preference entry (and each short list like release_types) on one line."""
    inline = {}

    def compact(value):
        if isinstance(value, dict):
            body = ", ".join(f"{json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}" for k, v in value.items())
            return "{ " + body + " }"
        return json.dumps(value, ensure_ascii=False).replace('","', '", "')

    def mark(value):
        tag = f"@@inline{len(inline)}@@"
        inline[json.dumps(tag)] = compact(value)
        return tag

    def walk(value):
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, list):
            if all(not isinstance(v, (dict, list)) for v in value):
                return mark(value)
            return [mark(v) if isinstance(v, dict) else walk(v) for v in value]
        return value

    text = json.dumps(walk(raw), indent=2, ensure_ascii=False)
    for tag, replacement in inline.items():
        text = text.replace(tag, replacement)
    return text + "\n"


def pin_ids(key, path="movies.json"):
    """Look up every director/actor/studio that has no "id" yet and write the
    TMDB ids back into movies.json, so later runs skip the name search and
    can't drift to a different person who shares the name. Genres aren't
    pinned: their ids come from TMDB's fixed genre list, so there's no
    ambiguity to guard against."""
    cfg = load_config(path)
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    resolved = resolve_ids(cfg, key, genre_lookup(key))

    pinned = 0
    for category in ("directors", "actors", "studios"):
        ids = {e["name"]: e["id"] for e in resolved[category]}
        for entry in (raw.get("preferences") or {}).get(category) or []:
            if not entry.get("id") and entry["name"] in ids:
                entry["id"] = ids[entry["name"]]
                pinned += 1
    if not pinned:
        print(f"Nothing to pin — every director/actor/studio in {path} already has an id.")
        return
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(format_config(raw))
    print(f"Pinned {pinned} id(s) in {path}. Check each one is the right person/company "
          f"(https://www.themoviedb.org/person/<id> or /company/<id>), then commit.")


def main():
    args = sys.argv[1:]
    if args not in ([], ["--pin-ids"]):
        app.fail(f"unrecognised arguments {' '.join(args)!r}; the only option is --pin-ids")
    if args:
        pin_ids(app.get_env("TMDB_API_KEY"))
        return
    webhook_url = app.get_env("TRMNL_MOVIES_WEBHOOK_URL")
    if "REPLACE_WITH" in webhook_url:
        app.fail("TRMNL_MOVIES_WEBHOOK_URL is still the .env.example placeholder — "
                 "set it to your movies plugin's webhook URL (or use --pin-ids / preview.py --movies)")
    key = app.get_env("TMDB_API_KEY")
    cfg = load_config()
    try:
        merge_variables = build_movie_variables(key, cfg)
    except TMDBUnavailable as exc:
        # Same policy as the weather: keep the last good screen, try next run.
        print(f"::warning::Skipped movies push, TMDB unavailable: {exc}")
        return
    resp = app.HTTP.post(webhook_url, json={"merge_variables": merge_variables}, timeout=15)
    resp.raise_for_status()
    print("Pushed to TRMNL:", merge_variables)


if __name__ == "__main__":
    main()

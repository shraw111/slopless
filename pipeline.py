#!/usr/bin/env python3
"""signal-shorts pipeline. Reads topics.yaml and runs enabled topics only.

Deterministic steps run here. The two judgement steps (Haiku labels, Sonnet scores) are done by
Claude Code sub-agents that read the work files this script writes and write JSON back.
See CLAUDE.md for the full run order.

  python pipeline.py status
  python pipeline.py queries                  # show stored/approved queries per topic
  python pipeline.py approve-queries TOPIC    # mark a topic's queries as approved
  python pipeline.py find [--topic T]         # YouTube search + HackerTube, stats, filters
  python pipeline.py label-prep               # write Haiku batches for unlabeled videos
  python pipeline.py label-apply              # merge Haiku outputs into the cache
  python pipeline.py transcripts [--topic T] [--limit N]
  python pipeline.py heatmap [--topic T]      # YouTube "Most replayed" peaks per candidate
  python pipeline.py score-prep [--topic T] [--limit N]
  python pipeline.py score-apply
  python pipeline.py subjects-prep / subjects-apply   # Haiku merges near-identical clip subjects
  python pipeline.py reads-prep / reads-apply   # Haiku picks the paper/code a clip draws on, from the description
  python pipeline.py hn-links                 # one real HN comment per HackerTube video ("Discuss" on the card)
  python pipeline.py select [--preview]       # write clips.json + topics.json for the feed
"""
import argparse, datetime as dt, gzip, html, json, math, os, re, sys, zipfile
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent
# The pipeline's working data (YouTube metadata cache, transcripts, queries, state) lives in the PRIVATE repo
# shraw111/slopless-data, cloned next to this one, so YouTube's data is never published. Override with
# SLOPLESS_DATA=/path/to/slopless-data/data. Only clips.json and topics.json are public.
DATA = Path(os.environ.get("SLOPLESS_DATA") or ROOT.parent / "slopless-data" / "data")
if not DATA.exists() and (ROOT / "data").exists():
    DATA = ROOT / "data"   # older layout
if not DATA.exists():
    sys.exit(f"Pipeline data not found at {DATA}. Clone the private repo next to this one:\n"
             "  git clone https://github.com/shraw111/slopless-data ../slopless-data")
CACHE = DATA / "videos.json"          # every processed video id and its results
STATE = DATA / "state.json"           # per-topic progress (preview / full)
QUERIES = DATA / "queries"            # data/queries/<topic>.json
WORK = DATA / "work"                  # sub-agent inputs/outputs (labels/, score/)
TRANSCRIPTS = DATA / "transcripts"    # data/transcripts/<vid>.json.gz
HT_DIR = DATA / "hackertube"          # downloaded HackerTube export (git-ignored)
YT = "https://www.googleapis.com/youtube/v3"
NOW = dt.datetime.now(dt.timezone.utc)

STOP = set("""a an and or the of to in on for with how what why when is are be by from as at it its this that
into about your you we our can do does using use used vs versus explained intro introduction talk talks
work works working research build building product products""".split())


# ---------------------------------------------------------------- config & cache
def load_config():
    cfg = yaml.safe_load((ROOT / "topics.yaml").read_text())
    d = cfg.get("defaults", {})
    topics = []
    for t in cfg.get("topics", []):
        merged = {**d, **t}
        merged.setdefault("hn_boost", False)
        merged.setdefault("trusted_channels", [])
        topics.append(merged)
    return d, topics


def enabled_topics(only=None):
    _, topics = load_config()
    ts = [t for t in topics if t.get("enabled")]
    if only:
        ts = [t for t in ts if t["id"] == only]
        if not ts:
            sys.exit(f"topic '{only}' is not enabled in topics.yaml")
    return ts


def jload(p, default):
    p = Path(p)
    return json.loads(p.read_text()) if p.exists() else default


def jsave(p, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=1, sort_keys=True, ensure_ascii=False) + "\n")


def load_cache():
    return jload(CACHE, {})


def save_cache(c):
    jsave(CACHE, c)


# ---------------------------------------------------------------- YouTube Data API
def yt(endpoint, **params):
    # The key comes from YOUTUBE_API_KEY, or (in Claude Code cloud sessions) from a network secret that the
    # session's proxy adds as the X-Goog-Api-Key header; the placeholder below is replaced there.
    key = os.environ.get("YOUTUBE_API_KEY")
    headers = {}
    if key:
        params["key"] = key
    else:
        headers["X-Goog-Api-Key"] = "injected-by-proxy"
    r = requests.get(f"{YT}/{endpoint}", params=params, headers=headers, timeout=30)
    if r.status_code in (400, 403) and not key and "API key" in r.text:
        sys.exit("No YouTube API key: set YOUTUBE_API_KEY, or save it as this environment's network secret "
                 "for www.googleapis.com (header X-Goog-Api-Key). Never commit it.")
    if r.status_code != 200:
        sys.exit(f"YouTube API {endpoint} failed: {r.status_code} {r.text[:300]}")
    usage = jload(DATA / "usage.json", {})
    cost = 100 if endpoint == "search" else 1
    day = NOW.strftime("%Y-%m-%d")
    usage[day] = usage.get(day, 0) + cost
    jsave(DATA / "usage.json", usage)
    return r.json()


def iso_minutes(d):
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return 0
    days, h, mi, s = (int(x or 0) for x in m.groups())
    return days * 1440 + h * 60 + mi + s / 60


def months_ago(n):
    return NOW - dt.timedelta(days=int(n * 30.44))


def fetch_details(vids):
    """videos.list + channels.list for ids; returns {vid: info}."""
    out = {}
    vids = list(dict.fromkeys(vids))
    for i in range(0, len(vids), 50):
        res = yt("videos", part="snippet,contentDetails,statistics,status", id=",".join(vids[i:i + 50]),
                 maxResults=50)
        for it in res.get("items", []):
            sn, st, cd = it["snippet"], it.get("statistics", {}), it["contentDetails"]
            out[it["id"]] = {
                "vid": it["id"], "title": html.unescape(sn["title"]), "channel": sn["channelTitle"],
                "channel_id": sn["channelId"], "published": sn["publishedAt"],
                "description": sn.get("description", "")[:5000], "tags": sn.get("tags", [])[:20],
                "lang": sn.get("defaultAudioLanguage") or sn.get("defaultLanguage") or "",
                "live": sn.get("liveBroadcastContent", "none"),
                "minutes": round(iso_minutes(cd.get("duration")), 1),
                "embeddable": it.get("status", {}).get("embeddable", False),
                "views": int(st.get("viewCount", 0)),
                "likes": int(st["likeCount"]) if "likeCount" in st else None,
                "comments": int(st["commentCount"]) if "commentCount" in st else None,
            }
    chans = list({v["channel_id"] for v in out.values()})
    subs = {}
    for i in range(0, len(chans), 50):
        res = yt("channels", part="statistics", id=",".join(chans[i:i + 50]), maxResults=50)
        for it in res.get("items", []):
            s = it.get("statistics", {})
            subs[it["id"]] = None if s.get("hiddenSubscriberCount") else int(s.get("subscriberCount", 0))
    for v in out.values():
        v["subscribers"] = subs.get(v["channel_id"])
    return out


# ---------------------------------------------------------------- HackerTube
def hackertube():
    """{vid: card} for videos HN recommended, from the HackerTube data export (hackertube.org/data).

    Downloads the export zip, unzips it to data/hackertube/hackertube-data/ and applies the rules in its
    DATA.md (read it before relying on the matches): only rec/strong_rec count as recommendations
    (hn.recommenders > 0), shelf_life "news" is hidden, and duplicate uploads are deduped by normalized
    title, keeping the first (the file is sorted best-scored first). Data is ODC-By: credit HackerTube.
    """
    d = HT_DIR / "hackertube-data"
    if not (d / "videos.jsonl").exists():
        HT_DIR.mkdir(parents=True, exist_ok=True)
        meta = requests.get("https://hackertube.org/api/export", timeout=30).json()
        r = requests.get(f"https://hackertube.org/download/{meta['zip']['name']}", timeout=600)
        r.raise_for_status()
        zpath = HT_DIR / meta["zip"]["name"]
        zpath.write_bytes(r.content)
        with zipfile.ZipFile(zpath) as z:
            for n in z.namelist():  # extract only plain relative paths
                if n.startswith("hackertube-data/") and ".." not in n:
                    z.extract(n, HT_DIR)
        print(f"HackerTube export {meta.get('generated')} unzipped -> {d}; read {d / 'DATA.md'} first")
    cards, titles = {}, set()
    for line in (d / "videos.jsonl").open():
        v = json.loads(line)
        if v.get("hn", {}).get("recommenders", 0) == 0 or v.get("shelf_life") == "news":
            continue
        if v.get("content_type") in ("comedy", "music"):
            continue
        norm = re.sub(r"[^a-z0-9]+", " ", v["title"].lower()).strip()
        if norm in titles:
            continue
        titles.add(norm)
        cards[v["vid"]] = v
    return cards


def topic_keywords(t):
    if t.get("hn_keywords"):
        return [k.lower() for k in t["hn_keywords"]]
    words = re.findall(r"[a-zA-Z][a-zA-Z0-9\-]+", f"{t['name']} {t['covers']}".lower())
    kws = {w for w in words if w not in STOP and len(w) >= 2}
    kws |= {w.rstrip("s") for w in kws if len(w) > 4}
    return sorted(kws)


def hn_matches(t, cards):
    """A topic's matches in videos.jsonl: at least 2 distinct topic keywords across the title, HN summary,
    why_hn, primary topic, tags and category names. Haiku labeling then confirms or rejects each one."""
    kws = topic_keywords(t)
    pat = re.compile(r"\b(" + "|".join(map(re.escape, kws)) + r")s?\b")
    out = []
    for vid, v in cards.items():
        text = " ".join([v["title"], v.get("summary", ""), v.get("why_hn", ""), v.get("primary_topic", ""),
                         " ".join(v.get("tags", [])), " ".join(c["name"] for c in v.get("categories", []))]).lower()
        if len(set(pat.findall(text))) >= 2:
            out.append(vid)
    return out


# ---------------------------------------------------------------- 1. find + 2. filter
def cmd_queries(args):
    for t in enabled_topics(args.topic):
        q = jload(QUERIES / f"{t['id']}.json", None)
        if t.get("queries"):
            print(f"## {t['id']}: {len(t['queries'])} queries from topics.yaml (approved)")
        elif q:
            print(f"## {t['id']}: {len(q['queries'])} generated queries, approved={q['approved']}")
            for s in q["queries"]:
                print("  -", s)
        else:
            print(f"## {t['id']}: NO QUERIES. Write ~20 from 'covers' into data/queries/{t['id']}.json "
                  '({"approved": false, "queries": [...]}) and show them to the user.')


def cmd_approve(args):
    p = QUERIES / f"{args.topic}.json"
    q = jload(p, None) or sys.exit(f"no {p}")
    q["approved"] = True
    q["approved_at"] = NOW.isoformat(timespec="seconds")
    jsave(p, q)
    print(f"approved {len(q['queries'])} queries for {args.topic}")


def topic_queries(t):
    if t.get("queries"):
        return t["queries"]
    q = jload(QUERIES / f"{t['id']}.json", None)
    if not q:
        sys.exit(f"{t['id']}: no queries yet (run `pipeline.py queries`).")
    if not q.get("approved"):
        sys.exit(f"{t['id']}: queries not approved yet. Show them to the user, then `approve-queries {t['id']}`.")
    return q["queries"]


def passes(v, t, hn):
    """Return None if the video passes the config + noise filters, else the reason it was dropped."""
    if not v.get("embeddable"):
        return "not embeddable"
    if v.get("live") != "none":
        return "live/upcoming"
    if v["lang"] and not v["lang"].lower().startswith("en"):
        return "not English"
    short = bool(v.get("short"))
    if short:
        if v["minutes"] > t["shorts_max_minutes"]:
            return "not a short"
    elif v["minutes"] < t["min_minutes"]:
        return "too short"
    if dt.datetime.fromisoformat(v["published"].replace("Z", "+00:00")) < months_ago(t["max_age_months"]):
        return "too old"
    if short:
        if v["views"] < t["shorts_min_views"]:
            return "low views"
        if v["likes"] is None or not v["views"] or v["likes"] / v["views"] < t["shorts_min_like_ratio"]:
            return "weak like ratio"
        return None
    if v["views"] < (t["min_views_hn"] if hn else t["min_views"]):
        return "low views"
    if v["likes"] is not None and v["views"] and v["likes"] / v["views"] < t["min_like_ratio"]:
        return "weak like ratio"
    return None


def rank(v):
    """Pre-score ranking used to keep the top N per topic: engagement quality over raw reach."""
    views = max(v["views"], 1)
    lr = (v["likes"] or 0) / views
    cr = (v["comments"] or 0) / views
    return round(math.log10(views) + 60 * min(lr, 0.1) + 200 * min(cr, 0.01) + (1.0 if v.get("hn") else 0), 3)


def cmd_find(args):
    cache = load_cache()
    cards = None
    for t in enabled_topics(args.topic):
        shorts = bool(getattr(args, "shorts", False))
        if shorts and not t.get("shorts"):
            print(f"{t['id']}: shorts not enabled (set shorts: true in topics.yaml)")
            continue
        qfile = QUERIES / f"{t['id']}.json"
        qdata = jload(qfile, {})
        ran_key = "ran_shorts" if shorts else "ran"
        ran = set(qdata.get(ran_key, []))
        state = jload(STATE, {})
        last = state.get(t["id"], {}).get("last_refresh")
        if args.refresh:   # weekly: every approved query again, only for videos published since the last run
            queries = topic_queries(t)
            since = max(months_ago(t["max_age_months"]),
                        dt.datetime.fromisoformat(last) - dt.timedelta(days=2) if last else months_ago(t["max_age_months"]))
        else:
            queries = [q for q in topic_queries(t) if q not in ran]  # each query costs 100 units: run it once
            since = months_ago(t["max_age_months"])
        if not queries:
            print(f"{t['id']}: all queries already ran")
            continue
        after = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        found = {}
        for q in queries:
            token = None
            for _ in range(int(t.get("search_pages", 1))):
                res = yt("search", part="id", q=q, type="video", maxResults=50, order="relevance",
                         relevanceLanguage="en", videoEmbeddable="true", publishedAfter=after,
                         safeSearch="moderate", **({"videoDuration": "short"} if shorts else {}),
                         **({"pageToken": token} if token else {}))
                for it in res.get("items", []):
                    found.setdefault(it["id"]["videoId"], []).append(q)
                token = res.get("nextPageToken")
                if not token:
                    break
        hn_ids = []
        if t.get("hn_boost") and not shorts:
            cards = cards or hackertube()
            hn_ids = hn_matches(t, cards)
        if qdata:
            qdata[ran_key] = sorted(ran | set(queries))
            jsave(qfile, qdata)
        state = jload(STATE, {})
        state.setdefault(t["id"], {})["last_refresh"] = NOW.isoformat(timespec="seconds")
        jsave(STATE, state)
        # a Short an earlier long-video search dropped as "too short" gets a second look
        redo = {v for v in found if shorts and v in cache and cache[v].get("drop_reason") == "too short"}
        for v in redo:
            del cache[v]
        new = [v for v in set(found) | set(hn_ids) if v not in cache]
        details = fetch_details(new) if new else {}
        kept = dropped = 0
        reasons = {}
        for vid in set(found) | set(hn_ids):
            if vid in cache:
                c = cache[vid]
                c.setdefault("found_for", [])
                if t["id"] not in c["found_for"]:
                    c["found_for"].append(t["id"])
                continue
            v = details.get(vid)
            if not v:
                continue
            v["short"] = shorts
            if shorts:
                v["source"] = "short"   # no transcript step: the whole Short is the clip
            v["hn"] = bool(cards) and vid in cards
            if v["hn"]:
                v["hn_why"] = cards[vid].get("why_hn", "")
            v["queries"] = found.get(vid, [])
            v["found_for"] = [t["id"]]
            v["found_at"] = NOW.isoformat(timespec="seconds")
            v["via_refresh"] = bool(args.refresh)
            why = passes(v, t, v["hn"])
            v["status"] = "candidate" if why is None else "dropped"
            v["drop_reason"] = why
            v["rank"] = rank(v)
            if why:
                v.pop("description", None)
            reasons[why or "kept"] = reasons.get(why or "kept", 0) + 1
            cache[vid] = v
        save_cache(cache)
        print(f"{t['id']}: {len(queries)} queries, {len(found)} search hits, {len(hn_ids)} HackerTube matches, "
              f"{len(new)} new -> {reasons}")


# ---------------------------------------------------------------- 2b. Haiku labels
LABEL_BATCH = 40


def topics_brief():
    return [{k: t.get(k) for k in ("id", "name", "covers", "exclude")} for t in enabled_topics()]


def cmd_label_prep(args):
    cache = load_cache()
    todo = [v for v in cache.values() if v["status"] == "candidate" and "label" not in v]
    out = WORK / "labels"
    for f in list(out.glob("batch_*.in.json")) + list(out.glob("batch_*.out.json")):
        f.unlink()  # stale outputs from an earlier run must never be re-applied
    for i in range(0, len(todo), LABEL_BATCH):
        items = [{"vid": v["vid"], "title": v["title"], "channel": v["channel"], "minutes": v["minutes"],
                  "tags": v["tags"][:8], "description": v.get("description", "")[:400]}
                 for v in todo[i:i + LABEL_BATCH]]
        jsave(out / f"batch_{i // LABEL_BATCH:03d}.in.json", {"topics": topics_brief(), "videos": items})
    print(f"{len(todo)} videos to label in {math.ceil(len(todo) / LABEL_BATCH)} batches -> {out}")


def cmd_label_apply(args):
    cache = load_cache()
    ids = {t["id"] for t in enabled_topics()} | {"none"}
    n = bad = 0
    for f in sorted((WORK / "labels").glob("batch_*.out.json")):
        res = json.loads(f.read_text())
        model = res.get("model", "haiku")
        for vid, lab in res["labels"].items():
            if vid in cache and lab in ids:
                cache[vid]["label"] = {"topic": lab, "model": model, "at": NOW.isoformat(timespec="seconds")}
                n += 1
            else:
                bad += 1
    save_cache(cache)
    print(f"applied {n} labels ({bad} invalid)")
    for t in enabled_topics():
        print(f"  {t['id']}: {len(top_candidates(cache, t))} in top {t['top_n']}")


def top_candidates(cache, t):
    """The topic's top_n candidates by engagement rank, plus videos a weekly refresh found in the last 14 days,
    so new uploads always get scored even when the topic already has top_n scored ones."""
    c = sorted((v for v in cache.values() if v["status"] == "candidate" and v.get("label", {}).get("topic") == t["id"]),
               key=lambda v: -v["rank"])
    recent = (NOW - dt.timedelta(days=14)).isoformat()
    top = c[: t["top_n"]]
    ids = {v["vid"] for v in top}
    return top + [v for v in c[t["top_n"]:]
                  if v.get("via_refresh") and v.get("found_at", "") >= recent and v["vid"] not in ids]


# ---------------------------------------------------------------- 3a. transcripts / chapters
CHAPTER = re.compile(r"^\s*[\(\[]?((?:\d{1,2}:)?\d{1,2}:\d{2})[\)\]]?\s*[-–—:|]?\s*(.+)$")


def to_sec(ts):
    p = [int(x) for x in ts.split(":")]
    return p[0] * 3600 + p[1] * 60 + p[2] if len(p) == 3 else p[0] * 60 + p[1]


def chapters(desc):
    ch = [(to_sec(m.group(1)), m.group(2).strip()) for line in (desc or "").splitlines()
          if (m := CHAPTER.match(line))]
    # YouTube's rule: at least 3 chapters starting at 0:00, ascending
    if len(ch) >= 3 and ch[0][0] == 0 and all(a[0] < b[0] for a, b in zip(ch, ch[1:])):
        return ch
    return []


def fetch_transcript(vid):
    from youtube_transcript_api import YouTubeTranscriptApi
    t = YouTubeTranscriptApi().fetch(vid, languages=["en", "en-US", "en-GB"])
    return [[round(s.start, 1), s.text] for s in t.snippets]


def cmd_transcripts(args):
    cache = load_cache()
    vids = [v for t in enabled_topics(args.topic) for v in top_candidates(cache, t)
            if not v.get("short") and (v.get("source") is None or (args.retry and v.get("source") != "transcript"))][: args.limit or None]
    ok = ch = none = blocked = 0
    for v in vids:
        f = TRANSCRIPTS / f"{v['vid']}.json.gz"
        try:
            if not f.exists():
                if blocked >= 3:  # YouTube is blocking this IP; don't hammer it, use chapters
                    raise RuntimeError("IpBlocked (skipped)")
                try:
                    seg = fetch_transcript(v["vid"])
                    blocked = 0
                except Exception as e:
                    blocked += "Blocked" in type(e).__name__
                    raise
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(gzip.compress(json.dumps(seg).encode()))
            v["source"] = "transcript"
            v.pop("transcript_error", None)
            v.pop("result", None) if args.retry else None  # re-score with the real transcript
            ok += 1
        except Exception as e:  # IP block, no captions, etc.
            v["transcript_error"] = type(e).__name__
            if v.get("source") in ("chapters", "heatmap"):
                continue  # retry failed; keep the earlier fallback
            if chapters(v.get("description")):
                v["source"] = "chapters"
                ch += 1
            else:
                v["source"] = "none"
                none += 1
    save_cache(cache)
    print(f"{len(vids)} videos: {ok} transcripts, {ch} chapter fallbacks, {none} with neither")


# ---------------------------------------------------------------- 3a'. "Most replayed" heatmap
HEAT = re.compile(r'"startMillis":"(\d+)","durationMillis":"(\d+)","intensityScoreNormalized":([\d.eE-]+)')


def fetch_heatmap(vid):
    """YouTube's "Most replayed" graph from the public watch page: {"seg": seconds, "scores": [100 floats]}.
    Returns None when the video has no heatmap (too few views). Not part of the Data API."""
    r = requests.get(f"https://www.youtube.com/watch?v={vid}&hl=en", timeout=30,
                     headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US,en;q=0.8"})
    r.raise_for_status()
    s = r.text
    if "ytInitialData" not in s:
        raise RuntimeError("Blocked: watch page without player data")
    i = s.find("MARKER_TYPE_HEATMAP")
    if i < 0:
        return None
    m = HEAT.findall(s[i:i + 30000])
    if not m:
        return None
    return {"seg": round(int(m[0][1]) / 1000, 2), "scores": [round(float(c), 3) for _, _, c in m]}


def cmd_heatmap(args):
    import time
    cache = load_cache()
    vids = [v for t in enabled_topics(args.topic) for v in top_candidates(cache, t) if "heatmap" not in v]
    got = missing = blocked = 0
    for v in vids[: args.limit or None]:
        try:
            v["heatmap"] = fetch_heatmap(v["vid"])
            blocked = 0
        except Exception as e:
            blocked += 1
            print(f"  {v['vid']}: {type(e).__name__} {str(e)[:80]}")
            if blocked >= 3:
                print("  3 failures in a row: YouTube is blocking the watch page, stopping")
                break
            continue
        if v.get("heatmap"):
            got += 1
            if v.get("source") in (None, "none"):
                v["source"] = "heatmap"
        else:
            missing += 1
        time.sleep(3)  # be polite: YouTube returns 429 at ~1 req/s
    save_cache(cache)
    print(f"{len(vids)} videos: {got} with a Most-replayed heatmap, {missing} without")


def heat_peaks(v, n=8):
    """Top replayed segments as text, skipping the first minute (everyone replays the start)."""
    h = v.get("heatmap")
    if not h:
        return ""
    seg, sc = h["seg"], h["scores"]
    idx = [i for i in range(len(sc)) if i * seg >= 60]
    top = sorted(idx, key=lambda i: -sc[i])[:n]
    med = sorted(sc)[len(sc) // 2]
    lines = "\n".join(f"[{int(i * seg)}-{int((i + 1) * seg)}] replay {sc[i]:.2f}" for i in sorted(top))
    return (f"\n\nMOST REPLAYED (YouTube viewers' replay heatmap; {len(sc)} slices of {seg:.0f} s, scores 0-1, "
            f"median {med:.2f}; top {len(top)} after the first minute, in time order):\n{lines}")


# ---------------------------------------------------------------- 3b. Sonnet scoring
def max_clips(v, t):
    """How many clips one video may give: one per `minutes_per_clip` of video, at most `max_clips_per_video`.
    Without a transcript the cuts are guesses, so at most one per chapter."""
    if v.get("short"):
        return 1
    n = max(1, min(int(t["max_clips_per_video"]), int(v["minutes"] // t["minutes_per_clip"])))
    if v.get("source") == "chapters":
        n = min(n, max(1, len(chapters(v.get("description")))))
    elif v.get("source") != "transcript":
        n = 1
    return n


def result_clips(r):
    """A video's clips. Older results were a single clip stored in the result itself."""
    return r.get("clips") or [r]

def compact_transcript(seg, window=15):
    """Merge caption snippets into ~15s lines: '[754] text...'."""
    lines, cur, start = [], [], None
    for s, text in seg:
        if start is None:
            start = s
        cur.append(text.replace("\n", " "))
        if s - start >= window:
            lines.append(f"[{int(start)}] {' '.join(cur)}")
            cur, start = [], None
    if cur:
        lines.append(f"[{int(start)}] {' '.join(cur)}")
    return "\n".join(lines)


def cmd_score_prep(args):
    cache = load_cache()
    out = WORK / "score"
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.in.md"):
        f.unlink()
    total = 0
    for t in enabled_topics(args.topic):
        n = 0  # --limit applies per topic
        for v in top_candidates(cache, t):
            if args.flagged and not v.get("flags"):
                continue
            if ("result" in v and not (args.rescore or args.flagged)) or v.get("source") in (None, "none"):
                continue
            if t["require_seen_content"] and v["source"] == "heatmap":  # would not be published anyway
                continue
            if args.limit and n >= args.limit:
                break
            if v.get("short"):
                f = TRANSCRIPTS / f"{v['vid']}.json.gz"
                body = (f"THIS IS A YOUTUBE SHORT. The whole video is the clip: start_sec 0, end_sec {int(v['minutes'] * 60 + 0.99)}. "
                        f"Judge it only on what its title, description and tags promise (and the transcript, if given); "
                        f"views {v['views']}, likes {v['likes']}.\n\nTAGS: {', '.join(v.get('tags', []))}\n\nDESCRIPTION:\n"
                        + v.get("description", "")[:1500])
                if f.exists():
                    body += "\n\nTIMESTAMPED TRANSCRIPT ([seconds] text):\n" + compact_transcript(json.loads(gzip.decompress(f.read_bytes())))
            elif v["source"] == "transcript":
                seg = json.loads(gzip.decompress((TRANSCRIPTS / f"{v['vid']}.json.gz").read_bytes()))
                body = "TIMESTAMPED TRANSCRIPT ([seconds] text):\n" + compact_transcript(seg)
            elif v["source"] == "chapters":
                body = ("NO TRANSCRIPT. CHAPTERS from the description (seconds, title):\n"
                        + "\n".join(f"[{s}] {c}" for s, c in chapters(v["description"]))
                        + "\n\nDESCRIPTION:\n" + v["description"][:2500])
            else:  # heatmap only
                body = "NO TRANSCRIPT, NO CHAPTERS.\n\nDESCRIPTION:\n" + v.get("description", "")[:2500]
            body += "" if v.get("short") else heat_peaks(v)
            if v.get("flags"):
                body += ("\n\nVIEWER FLAGS (do not reuse these cuts; pick better ones, or fewer clips):\n"
                         + "\n".join(f"[{f['start']}-{f['end']}] {f['reason']}" for f in v["flags"]))
            (out / f"{v['vid']}.in.md").write_text(
                f"TOPIC id: {t['id']}\nTOPIC name: {t['name']}\nCOVERS: {t['covers']}\nEXCLUDE: {t['exclude']}\n"
                f"GOOD CLIP: {t['good_clip']}\n\nVIDEO: {v['title']}\nCHANNEL: {v['channel']}\n"
                f"LENGTH: {v['minutes']} min ({int(v['minutes'] * 60)} s)\nVIDEO ID: {v['vid']}\n"
                f"MAX CLIPS: {max_clips(v, t)}\n\n{body}\n")
            n += 1
            total += 1
    print(f"{total} videos ready to score -> {out} (prompt: prompts/score.md)")


def cmd_score_apply(args):
    cache = load_cache()
    topics = {t["id"]: t for t in enabled_topics()}
    n = bad = 0
    for f in sorted((WORK / "score").glob("*.out.json")):
        r = json.loads(f.read_text())
        vid = f.name.split(".")[0]
        v = cache.get(vid)
        if not v:
            continue
        t = topics.get(v.get("label", {}).get("topic"))
        limit = max_clips(v, t) if t else 1
        good, problems, taken = [], [], []
        for c in result_clips(r)[:limit]:
            try:
                s, e = int(c["start_sec"]), int(c["end_sec"])
                lo, hi = (5, 200) if v.get("short") else (60, 90)
                ok = (1 <= int(c["substance"]) <= 10 and lo <= e - s <= hi and s >= 0
                      and e <= v["minutes"] * 60 + 1 and len(c["hook"].split()) < 12 and c.get("why"))
                if ok and any(s < b and a < e for a, b in taken):
                    ok = False  # overlaps another clip of this video
            except (KeyError, ValueError, TypeError):
                ok = False
            if ok:
                taken.append((s, e))
                good.append({k: c[k] for k in ("start_sec", "end_sec", "hook", "why", "subject", "substance")
                             if k in c})
            else:
                problems.append(c)
        if not good or "substance" not in r:
            bad += 1
            print(f"  invalid result for {vid}: {r}")
            continue
        for c in problems:
            print(f"  {vid}: dropped one invalid clip {c}")
        res = {"substance": int(r["substance"]), "topic": r.get("topic"), "model": r.get("model"),
               "clips": sorted(good, key=lambda c: -int(c["substance"])), "at": NOW.isoformat(timespec="seconds")}
        if "result" in v:
            v.setdefault("old_results", []).append(v["result"])
        v["result"] = res
        if v.get("flags"):   # the re-cut answers them
            v.setdefault("flags_resolved", []).extend(v.pop("flags"))
        n += 1
        f.unlink()
        (WORK / "score" / f"{vid}.in.md").unlink(missing_ok=True)
    save_cache(cache)
    print(f"applied {n} scores ({bad} invalid, left in place to redo)")


# ---------------------------------------------------------------- 3b'. "Bad cut" flags from viewers
def cmd_flags_apply(args):
    """Read viewer flags ({"flags": [{"id": "<vid>-<start>", "reason": "..."}]}) from a file or stdin.
    Flagged clips stop being published at once; `score-prep --flagged` then re-cuts those videos."""
    raw = Path(args.topic).read_text() if args.topic and args.topic != "-" else sys.stdin.read()
    flags = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])["flags"]
    cache = load_cache()
    n = 0
    for fl in flags:
        vid, start = fl["id"][:11], int(fl["id"][12:] or 0)
        v = cache.get(vid)
        if not v or not v.get("result"):
            continue
        for c in result_clips(v["result"]):
            if abs(int(c["start_sec"]) - start) < 90:
                c["flagged"] = fl.get("reason", "flagged")
                v.setdefault("flags", []).append({"start": c["start_sec"], "end": c["end_sec"],
                                                  "reason": c["flagged"], "at": NOW.isoformat(timespec="seconds")})
                n += 1
    save_cache(cache)
    print(f"applied {n} of {len(flags)} flags; run `score-prep --flagged` to re-cut those videos")


# ---------------------------------------------------------------- 3c. subject groups (Haiku)
def clip_id(vid, c):
    return f"{vid}-{int(c['start_sec'])}"


def cmd_subjects_prep(args):
    """One file per topic listing eligible clips' subjects, for Haiku to merge near-identical ones."""
    cache = load_cache()
    out = WORK / "subjects"
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.out.json"):
        f.unlink()
    for t in enabled_topics(args.topic):
        items = [{"id": clip_id(v["vid"], c), "subject": c.get("subject", ""), "hook": c["hook"],
                  "channel": v["channel"]}
                 for v in cache.values() if v.get("result") and v.get("label", {}).get("topic") == t["id"]
                 for c in result_clips(v["result"]) if int(c["substance"]) + 1 >= t["min_substance_no_transcript"]]
        jsave(out / f"{t['id']}.in.json", {"topic": t["name"], "clips": items})
        print(f"{t['id']}: {len(items)} clips -> {out / (t['id'] + '.in.json')} (prompt: prompts/subjects.md)")


def cmd_subjects_apply(args):
    cache = load_cache()
    by_id = {clip_id(v["vid"], c): c for v in cache.values() if v.get("result") for c in result_clips(v["result"])}
    n = 0
    for f in (WORK / "subjects").glob("*.out.json"):
        for cid, g in json.loads(f.read_text())["groups"].items():
            if cid in by_id:
                by_id[cid]["subject_group"] = g.strip().lower()
                n += 1
    save_cache(cache)
    print(f"applied {n} subject groups")


# ---------------------------------------------------------------- 3c'. clip summaries (Haiku)
def clip_text(vid, c):
    """The words spoken during a clip, from the cached transcript."""
    f = TRANSCRIPTS / f"{vid}.json.gz"
    if not f.exists():
        return ""
    seg = json.loads(gzip.decompress(f.read_bytes()))
    s, e = int(c["start_sec"]), int(c["end_sec"])
    return " ".join(t.replace("\n", " ") for st, t in seg if s - 2 <= st < e).strip()


def cmd_summaries_prep(args):
    """Published clips that have a transcript but no summary yet -> data/work/summaries/batch_NNN.in.json."""
    cache = load_cache()
    out = WORK / "summaries"
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.json"):
        f.unlink()
    published = {k["id"] for k in json.loads((ROOT / "clips.json").read_text())}
    items = []
    for v in cache.values():
        if v.get("source") != "transcript" or not v.get("result"):
            continue
        for c in result_clips(v["result"]):
            cid = clip_id(v["vid"], c)
            if cid in published and "summary" not in c and (text := clip_text(v["vid"], c)):
                items.append({"id": cid, "title": v["title"], "channel": v["channel"], "hook": c["hook"], "text": text})
    for i in range(0, len(items), 25):
        jsave(out / f"batch_{i // 25:03d}.in.json", {"clips": items[i:i + 25]})
    print(f"{len(items)} clips to summarize in {math.ceil(len(items) / 25)} batches -> {out} (prompt: prompts/summaries.md)")


def cmd_summaries_apply(args):
    cache = load_cache()
    by_id = {clip_id(v["vid"], c): c for v in cache.values() if v.get("result") for c in result_clips(v["result"])}
    n = 0
    for f in sorted((WORK / "summaries").glob("*.out.json")):
        for cid, s in json.loads(f.read_text())["summaries"].items():
            if cid in by_id and s.get("summary"):
                by_id[cid]["summary"] = s["summary"].strip()
                by_id[cid]["points"] = [x.strip() for x in s.get("points", [])][:3]
                n += 1
    save_cache(cache)
    print(f"applied {n} summaries")


# ---------------------------------------------------------------- 3c''. recall questions (Haiku)
def cmd_context_prep(args):
    """Published clips without a `context` line -> data/work/context/batch_NNN.in.json (any source)."""
    cache = load_cache()
    out = WORK / "context"
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.json"):
        f.unlink()
    published = {k["id"] for k in json.loads((ROOT / "clips.json").read_text())}
    items = []
    for v in cache.values():
        if not v.get("result"):
            continue
        for c in result_clips(v["result"]):
            cid = clip_id(v["vid"], c)
            if cid in published and not c.get("context"):
                items.append({"id": cid, "video_title": v["title"], "channel": v["channel"],
                              "video_description": re.sub(r"https?://\S+", "", v.get("description", ""))[:500],
                              "hook": c["hook"], "why": c.get("why", ""), "summary": c.get("summary", ""),
                              "spoken": clip_text(v["vid"], c)[:1800]})
    for i in range(0, len(items), 25):
        jsave(out / f"batch_{i // 25:03d}.in.json", {"clips": items[i:i + 25]})
    print(f"{len(items)} clips need context in {math.ceil(len(items) / 25)} batches -> {out} (prompt: prompts/context.md)")


def cmd_context_apply(args):
    cache = load_cache()
    by_id = {clip_id(v["vid"], c): c for v in cache.values() if v.get("result") for c in result_clips(v["result"])}
    n = 0
    for f in sorted((WORK / "context").glob("*.out.json")):
        for cid, txt in json.loads(f.read_text())["context"].items():
            if cid in by_id and isinstance(txt, str) and 20 <= len(txt) <= 320:
                by_id[cid]["context"] = txt.strip()
                n += 1
    save_cache(cache)
    print(f"applied {n} context lines")


def cmd_quiz_prep(args):
    """Published clips with a summary but no recall question -> data/work/quiz/batch_NNN.in.json."""
    cache = load_cache()
    out = WORK / "quiz"
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.json"):
        f.unlink()
    published = {k["id"] for k in json.loads((ROOT / "clips.json").read_text())}
    items = [{"id": clip_id(v["vid"], c), "hook": c["hook"], "summary": c["summary"], "points": c.get("points", [])}
             for v in cache.values() if v.get("result") for c in result_clips(v["result"])
             if clip_id(v["vid"], c) in published and c.get("summary") and "quiz" not in c]
    for i in range(0, len(items), 40):
        jsave(out / f"batch_{i // 40:03d}.in.json", {"clips": items[i:i + 40]})
    print(f"{len(items)} clips need a recall question in {math.ceil(len(items) / 40)} batches -> {out} (prompt: prompts/quiz.md)")


def cmd_quiz_apply(args):
    cache = load_cache()
    by_id = {clip_id(v["vid"], c): c for v in cache.values() if v.get("result") for c in result_clips(v["result"])}
    n = 0
    for f in sorted((WORK / "quiz").glob("*.out.json")):
        for cid, q in json.loads(f.read_text())["quiz"].items():
            if cid in by_id and q.get("q") and q.get("a"):
                by_id[cid]["quiz"] = {"q": q["q"].strip(), "a": q["a"].strip()}
                n += 1
    save_cache(cache)
    print(f"applied {n} recall questions")


# ---------------------------------------------------------------- 3d. Read + Discuss on the card
# Links that are never "read more": social profiles, other videos, shops, sponsors, link shorteners, podcast apps.
JUNK_HOSTS = re.compile(r"(^|\.)(youtube\.com|youtu\.be|twitter\.com|x\.com|instagram\.com|facebook\.com|tiktok\.com|"
                        r"linkedin\.com|threads\.net|bsky\.app|patreon\.com|discord\.(gg|com)|spotify\.com|apple\.com|"
                        r"bit\.ly|tinyurl\.com|amzn\.to|amazon\.[a-z.]+|geni\.us|linktr\.ee|ko-fi\.com|buymeacoffee\.com|"
                        r"gumroad\.com|substack\.com/subscribe|eepurl\.com|forms\.gle|calendly\.com|t\.me|twitch\.tv)$")
URL_RE = re.compile(r"https?://[^\s<>\")\]]+")


def description_links(desc):
    """[(url, the description line it sits on)] for links that could be a source to read, in order, deduped."""
    out, seen = [], set()
    for line in (desc or "").splitlines():
        for u in URL_RE.findall(line):
            u = u.rstrip(".,;:!?'")
            host = re.sub(r"^www\.", "", u.split("/")[2].lower()) if u.count("/") >= 2 else ""
            if not host or JUNK_HOSTS.search(host) or u in seen:
                continue
            seen.add(u)
            out.append({"url": u, "line": URL_RE.sub("<link>", line).strip()[:200]})
    return out[:30]


def cmd_reads_prep(args):
    """Published clips whose video description has candidate links and that have no `reads` yet
    -> data/work/reads/batch_NNN.in.json (prompt: prompts/reads.md)."""
    cache = load_cache()
    out = WORK / "reads"
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.json"):
        f.unlink()
    published = {k["id"] for k in public_clips()}
    items = []
    for v in cache.values():
        if not v.get("result"):
            continue
        links = description_links(v.get("description"))
        for c in result_clips(v["result"]):
            cid = clip_id(v["vid"], c)
            if cid not in published or "reads" in c:
                continue
            if not links:
                c["reads"] = []   # nothing to pick from: don't ask again
                continue
            items.append({"id": cid, "video_title": v["title"], "channel": v["channel"], "hook": c["hook"],
                          "summary": c.get("summary") or c.get("why", ""), "points": c.get("points", []),
                          "subject": c.get("subject", ""), "links": links})
    save_cache(cache)
    for i in range(0, len(items), 20):
        jsave(out / f"batch_{i // 20:03d}.in.json", {"clips": items[i:i + 20]})
    print(f"{len(items)} clips to pick reads for in {math.ceil(len(items) / 20)} batches -> {out} (prompt: prompts/reads.md)")


def cmd_reads_apply(args):
    cache = load_cache()
    by_id, links_of = {}, {}
    for v in cache.values():
        if v.get("result"):
            ok = {x["url"] for x in description_links(v.get("description"))}
            for c in result_clips(v["result"]):
                by_id[clip_id(v["vid"], c)] = c
                links_of[clip_id(v["vid"], c)] = ok
    n = picked = 0
    models = set()
    for f in sorted((WORK / "reads").glob("*.out.json")):
        d = json.loads(f.read_text())
        models.add(d.get("model", "?"))
        for cid, reads in d["reads"].items():
            if cid not in by_id:
                continue
            keep = [{"url": r["url"], "label": r["label"].strip()[:70], "kind": r.get("kind", "article")}
                    for r in (reads or []) if r.get("url") in links_of[cid] and r.get("label")
                    and r.get("kind", "article") in ("paper", "code", "article", "docs")][:2]
            by_id[cid]["reads"] = keep   # a link must be copied exactly from the description
            n += 1
            picked += bool(keep)
    # arXiv links: the paper's real title from arXiv, not the description's wording, and the abstract page, not the PDF
    reads = [r for c in by_id.values() for r in c.get("reads", []) if ARXIV_ID.search(r["url"])]
    if reads:
        titles = arxiv_titles(ARXIV_ID.search(r["url"]).group(1) for r in reads)
        for r in reads:
            aid = ARXIV_ID.search(r["url"]).group(1)
            r["url"] = f"https://arxiv.org/abs/{aid}"
            if aid in titles:
                t = titles[aid]
                r["label"], r["kind"] = (t if len(t) <= 70 else t[:68].rsplit(" ", 1)[0] + "…"), "paper"
    save_cache(cache)
    print(f"applied reads to {n} clips ({picked} with at least one link); models: {', '.join(sorted(models))}")


ARXIV_ID = re.compile(r"arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5})")


def arxiv_titles(ids):
    """{arxiv id: title} from arXiv's own API, cached in data/arxiv_titles.json."""
    f = DATA / "arxiv_titles.json"
    known = jload(f, {})
    need = sorted(set(ids) - set(known))
    for i in range(0, len(need), 50):
        r = requests.get("https://export.arxiv.org/api/query",
                         params={"id_list": ",".join(need[i:i + 50]), "max_results": 50}, timeout=30)
        r.raise_for_status()
        for entry in re.findall(r"<entry>(.*?)</entry>", r.text, re.S):
            aid = re.search(r"<id>http://arxiv\.org/abs/(\d{4}\.\d{4,5})", entry)
            title = re.search(r"<title>(.*?)</title>", entry, re.S)
            if aid and title:
                known[aid.group(1)] = html.unescape(re.sub(r"\s+", " ", title.group(1)).strip())
    jsave(f, known)
    return known


STANCE_RANK = {"strong_rec": 0, "rec": 1, "reference": 2}


def cmd_hn_links(args):
    """For every cached video HackerTube matched: the best HN comment about it (strong recommendation first,
    among comments whose quote says something, newest), from mentions.jsonl. Shown on the card as "HN “quote”" linking the comment.
    HackerTube data is ODC-By: the feed credits HackerTube."""
    cache = load_cache()
    want = {vid for vid, v in cache.items() if v.get("hn")}
    if not want:
        print("no HackerTube videos in the cache")
        return
    hackertube()   # downloads and unzips the export if it isn't here yet
    best = {}
    for line in (HT_DIR / "hackertube-data" / "mentions.jsonl").open():
        m = json.loads(line)
        if m["vid"] not in want or m.get("stance") not in STANCE_RANK:
            continue
        quote = (m.get("quote") or "").strip()
        good = 45 <= len(quote) <= 220   # a quote that says something, short enough for one line
        key = (not good, STANCE_RANK[m["stance"]], not quote, -int(m["month"].replace("-", "")))
        if m["vid"] not in best or key < best[m["vid"]][0]:
            best[m["vid"]] = (key, m)
    n = 0
    for vid, (_, m) in best.items():
        quote = (m.get("quote") or "").strip()
        if len(quote) > 160:
            quote = quote[:157].rsplit(" ", 1)[0] + "…"
        cache[vid]["hn_discuss"] = {"url": m["hn_url"], "quote": quote, "month": m["month"]}
        n += 1
    save_cache(cache)
    print(f"{n} of {len(want)} HackerTube videos got an HN comment link")


# ---------------------------------------------------------------- 3e. levels, paths, debates
LEVELS = ("intro", "intermediate", "advanced")


def public_clips():
    return json.loads((ROOT / "clips.json").read_text())


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:48]


def cmd_levels_prep(args):
    """Published clips (main feed and reserve) without a level -> data/work/levels/batch_NNN.in.json."""
    out = WORK / "levels"
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.json"):
        f.unlink()
    cache = load_cache()
    pub = {k["id"]: k for k in public_clips()}
    items = []
    for v in cache.values():
        for c in result_clips(v["result"]) if v.get("result") else []:
            k = pub.get(clip_id(v["vid"], c))
            if k and "level" not in c:
                items.append({"id": k["id"], "subject": k["subject"], "hook": k["hook"],
                              "about": k.get("summary") or k["why"], "points": k.get("points", []),
                              "channel": k["channel"], "video": k["title"]})
    for i in range(0, len(items), 80):
        jsave(out / f"batch_{i // 80:03d}.in.json", {"clips": items[i:i + 80]})
    print(f"{len(items)} clips need a level in {math.ceil(len(items) / 80)} batches -> {out} (prompt: prompts/levels.md)")


def cmd_levels_apply(args):
    cache = load_cache()
    by_id = {clip_id(v["vid"], c): c for v in cache.values() if v.get("result") for c in result_clips(v["result"])}
    n = bad = 0
    for f in sorted((WORK / "levels").glob("*.out.json")):
        for cid, lv in json.loads(f.read_text())["levels"].items():
            if cid in by_id and lv in LEVELS:
                by_id[cid]["level"] = lv
                n += 1
            else:
                bad += 1
    save_cache(cache)
    print(f"applied {n} levels ({bad} invalid)")


def cmd_paths_prep(args):
    """Per topic: every published clip with its level, for the path writer -> data/work/paths/<topic>.in.json."""
    out = WORK / "paths"
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.json"):
        f.unlink()
    clips = public_clips()
    for t in enabled_topics(args.topic):
        items = [{"id": k["id"], "hook": k["hook"], "about": k.get("summary") or k["why"], "subject": k["subject"],
                  "level": k.get("level", "intermediate"), "channel": k["channel"], "video": k["title"],
                  "minutes": round((k["end"] - k["start"]) / 60, 1)} for k in clips if k["topic"] == t["id"]]
        jsave(out / f"{t['id']}.in.json", {"topic": t["name"], "covers": t["covers"], "clips": items})
        print(f"{t['id']}: {len(items)} clips -> {out / (t['id'] + '.in.json')} (prompt: prompts/paths.md)")


def cmd_paths_apply(args):
    """data/work/paths/<topic>.out.json -> paths.json (public). Unknown clip ids are dropped; paths need 3+ steps."""
    clips = {k["id"]: k for k in public_clips()}
    paths = []
    for f in sorted((WORK / "paths").glob("*.out.json")):
        tid = f.name.split(".")[0]
        for pth in json.loads(f.read_text())["paths"]:
            steps = list(dict.fromkeys(s for s in pth.get("steps", []) if s in clips and clips[s]["topic"] == tid))
            if len(steps) < 3 or not pth.get("title") or not pth.get("goal"):
                continue
            steps = steps[:10]
            paths.append({"id": f"{tid}-{slug(pth['title'])}", "topic": tid, "title": pth["title"].strip(),
                          "goal": pth["goal"].strip(), "steps": steps,
                          "minutes": round(sum(clips[s]["end"] - clips[s]["start"] for s in steps) / 60)})
    (ROOT / "paths.json").write_text(json.dumps(paths, indent=1, ensure_ascii=False) + "\n")
    print(f"wrote {len(paths)} learning paths -> paths.json")


def cmd_debates_prep(args):
    """Stage 1: every clip's position in short form, for finding real disagreements -> debates/propose.in.json."""
    out = WORK / "debates"
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.json"):
        f.unlink()
    items = [{"id": k["id"], "topic": k["topic"], "source": f"{k['channel']} · {k['title']}", "hook": k["hook"],
              "about": k.get("summary") or k["why"], "points": k.get("points", []),
              "has_transcript": k.get("source") == "transcript"} for k in public_clips()]
    jsave(out / "propose.in.json", {"clips": items})
    print(f"{len(items)} clips -> {out / 'propose.in.json'} (prompt: prompts/debates.md)")


def cmd_debates_check_prep(args):
    """Stage 2: the exact words spoken in each proposed side's clips, for a fact-check -> debates/check.in.json."""
    out = WORK / "debates"
    clips = {k["id"]: k for k in public_clips()}
    proposals = json.loads((out / "propose.out.json").read_text())["debates"]
    items = []
    for d in proposals:
        sides = []
        for s in d["sides"]:
            cl = []
            for cid in s["clips"]:
                k = clips.get(cid)
                if k:
                    cl.append({"id": cid, "channel": k["channel"], "video": k["title"],
                               "words": clip_text(k["vid"], {"start_sec": k["start"], "end_sec": k["end"]})[:2400]})
            sides.append({"label": s["label"], "stance": s["stance"], "clips": cl})
        items.append({"id": d["id"], "question": d["question"], "sides": sides})
    jsave(out / "check.in.json", {"debates": items})
    print(f"{len(items)} proposed debates -> {out / 'check.in.json'} (prompt: prompts/debates-check.md)")


def cmd_debates_apply(args):
    """Keep only debates the fact-check passed whose sides each have a clip with a transcript -> debates.json."""
    out = WORK / "debates"
    clips = {k["id"]: k for k in public_clips()}
    proposals = {d["id"]: d for d in json.loads((out / "propose.out.json").read_text())["debates"]}
    verdicts = json.loads((out / "check.out.json").read_text())["verdicts"]
    kept = []
    for did, d in proposals.items():
        v = verdicts.get(did)
        ok = v and v.get("fair") and len(v.get("sides_supported", [])) == len(d["sides"]) and all(v["sides_supported"])
        if not ok:
            print(f"  dropped {did}: {(v or {}).get('note', 'no verdict')}")
            continue
        sides = []
        for s in d["sides"]:
            ids = [c for c in dict.fromkeys(s["clips"]) if c in clips][:3]
            if not any(clips[c].get("source") == "transcript" for c in ids):
                sides = []
                break
            sides.append({"label": s["label"].strip(), "stance": s["stance"].strip(), "clips": ids})
        if len(sides) >= 2:
            topics = [clips[c]["topic"] for s in sides for c in s["clips"]]
            kept.append({"id": slug(d["question"]), "topic": max(set(topics), key=topics.count),
                         "question": d["question"].strip(), "differ": d.get("differ", "").strip(), "sides": sides})
    (ROOT / "debates.json").write_text(json.dumps(kept, indent=1, ensure_ascii=False) + "\n")
    print(f"wrote {len(kept)} debates -> debates.json")


# ---------------------------------------------------------------- 3d. select + build feed data
def cmd_select(args):
    cache = load_cache()
    state = jload(STATE, {})
    clips, topics_out = [], []
    for t in enabled_topics():
        tid = t["id"]
        st = state.setdefault(tid, {"phase": "preview"})
        trusted = {c.lower() for c in t["trusted_channels"]}
        pool = []
        for v in cache.values():
            r = v.get("result")
            if not r or r.get("topic", tid) != tid or v.get("label", {}).get("topic") != tid:
                continue
            if v.get("short") and not t.get("shorts"):
                continue
            if t["require_seen_content"] and not v.get("short") and v.get("source") not in ("transcript", "chapters"):
                continue  # Sonnet never saw what is said in this clip (heatmap only)
            boost = 1 if ((t["hn_boost"] and v.get("hn")) or v["channel"].lower() in trusted) else 0
            for c in result_clips(r)[:max_clips(v, t)]:
                if c.get("flagged"):
                    continue
                adj = min(10, int(c["substance"]) + boost)
                bar = (t["min_substance_short"] if v.get("short") else
                       t["min_substance"] if v.get("source") == "transcript" else t["min_substance_no_transcript"])
                if adj >= bar:
                    pool.append((adj, v["rank"], v, c, boost))
        pool.sort(key=lambda x: (-x[0], -x[1], x[3]["start_sec"]))
        n_short = 0
        per_chan, per_subj, chosen, picked = {}, {}, [], set()   # per_chan: channel -> set of its videos used
        limit = 10 if st["phase"] == "preview" else t["clips_per_topic"]

        def entry(adj, v, r, boost, more=False):
            subj = (r.get("subject_group") or r.get("subject") or v["vid"]).strip().lower()
            return {"id": f"{v['vid']}-{r['start_sec']}", "vid": v["vid"], "topic": tid,
                    "start": int(r["start_sec"]), "end": int(r["end_sec"]), "hook": r["hook"],
                    "why": r["why"], "substance": adj, "boosted": bool(boost), "title": v["title"],
                    "channel": v["channel"], "hn": bool(v.get("hn")), "source": v.get("source"),
                    "subject": subj,
                    **({"summary": r["summary"], "points": r.get("points", [])} if r.get("summary") else {}),
                    **({"context": r["context"]} if r.get("context") else {}),
                    **({"quiz": r["quiz"]} if r.get("quiz") else {}),
                    **({"level": r["level"]} if r.get("level") else {}),
                    **({"reads": r["reads"]} if r.get("reads") else {}),
                    **({"discuss": {k: v["hn_discuss"][k] for k in ("url", "quote")}} if v.get("hn_discuss") else {}),
                    **({"short": True} if v.get("short") else {}),
                    **({"more": True} if more else {})}

        for adj, _, v, r, boost in pool:
            vids = per_chan.setdefault(v["channel_id"], set())
            if v["vid"] not in vids and len(vids) >= t["max_videos_per_channel"]:
                continue
            subj = (r.get("subject_group") or r.get("subject") or v["vid"]).strip().lower()
            if per_subj.get(subj, 0) >= t["max_clips_per_subject"]:
                continue
            if v.get("short") and n_short >= t["max_shorts_per_topic"]:
                continue
            n_short += bool(v.get("short"))
            per_subj[subj] = per_subj.get(subj, 0) + 1
            vids.add(v["vid"])
            chosen.append(entry(adj, v, r, boost))
            picked.add(id(r))
            if len(chosen) >= limit:
                break
        # Reserve: clips that cleared the bar but were held back by the per-subject / per-channel / topic limits.
        # They stay out of the main feed (flag "more") and only appear in the deep dives: "More on this subject",
        # "Whole talk in order", search, Browse and channel pages. Not while a new topic is still in preview.
        reserve = [entry(adj, v, r, boost, more=True) for adj, _, v, r, boost in pool
                   if id(r) not in picked and not v.get("short")] if st["phase"] == "full" else []
        st["clips"] = len(chosen)
        clips += chosen + reserve
        topics_out.append({"id": tid, "name": t["name"], "clips": len(chosen)})
        print(f"{tid}: {len(pool)} clips over the bar ({t['min_substance']} with transcript, "
              f"{t['min_substance_no_transcript']} without), published {len(chosen)} + {len(reserve)} reserve "
              f"(phase={st['phase']}, limit={limit})")
    jsave(STATE, state)
    write_posts()
    (ROOT / "clips.json").write_text(json.dumps(clips, indent=1, ensure_ascii=False) + "\n")
    (ROOT / "topics.json").write_text(json.dumps(topics_out, indent=1, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- X posts (text only, hand-picked)
X_FILE = DATA / "x" / "posts.json"   # private: id -> {url, handle, author, text, topic, context, added}
X_URL = re.compile(r"https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/status(?:es)?/(\d+)")


def cmd_x_add(args):
    """x-add --topic <id> <url> [<url> ...]: read each post through X's embed service (no key) and queue it."""
    posts = jload(X_FILE, {})
    ids = {t["id"] for t in enabled_topics()}
    if not args.topic or args.topic not in ids:
        sys.exit(f"--topic must be one of {sorted(ids)}")
    for url in args.urls:
        m = X_URL.search(url)
        if not m:
            print(f"  skipped (not an X post link): {url}")
            continue
        handle, pid = m.groups()
        if pid in posts:
            print(f"  already added: {pid}")
            continue
        r = requests.get("https://publish.x.com/oembed", timeout=30, allow_redirects=True,
                         params={"url": f"https://x.com/{handle}/status/{pid}", "omit_script": 1, "dnt": "true"})
        if r.status_code != 200:
            print(f"  could not read {url}: {r.status_code} (deleted, protected, or not a post)")
            continue
        d = r.json()
        text = html.unescape(re.sub(r"<[^>]+>", "", d["html"].replace("<br>", "\n").replace("</p>", "\n"))).strip()
        text = re.sub(r"\s*(?:—|&mdash;)\s*[^\n]*\([^)]*\)\s*\w+ \d+, \d{4}\s*$", "", text).strip()
        media = bool(re.search(r"pic\.(?:x|twitter)\.com", d["html"]))
        posts[pid] = {"id": pid, "url": f"https://x.com/{handle}/status/{pid}", "handle": handle,
                      "author": d.get("author_name", handle), "text": text, "has_media": media,
                      "topic": args.topic, "added": NOW.strftime("%Y-%m-%d")}
        print(f"  added {pid} by {posts[pid]['author']}: {text[:80]!r}{' (has an image or video link)' if media else ''}")
    jsave(X_FILE, posts)


def xapi(path, **params):
    """X API v2 GET. Token from X_BEARER_TOKEN, or (cloud) a network secret the proxy adds as the Authorization header."""
    tok = os.environ.get("X_BEARER_TOKEN")
    r = requests.get(f"https://api.x.com/2/{path}", params=params, timeout=30,
                     headers={"Authorization": f"Bearer {tok or 'injected-by-proxy'}"})
    if r.status_code in (401, 403) and not tok:
        sys.exit("No X API token: set X_BEARER_TOKEN, or save it as this environment's network secret for api.x.com "
                 "(Authorization: Bearer). Never commit it.")
    if r.status_code != 200:
        sys.exit(f"X API {path} failed: {r.status_code} {r.text[:300]}")
    return r.json()


def cmd_x_find(args):
    """Weekly: recent text posts from each topic's x_accounts (topics.yaml) -> candidates in data/x/posts.json.
    Cheap filters here (no replies/reposts/media, long enough, enough likes); Sonnet judges the rest (x-prep/x-apply)."""
    posts = jload(X_FILE, {})
    users = jload(X_FILE.parent / "users.json", {})
    for t in enabled_topics(args.topic):
        handles = [h.lstrip("@") for h in t.get("x_accounts", [])]
        if not handles:
            continue
        need = [h for h in handles if h.lower() not in users]
        for i in range(0, len(need), 100):
            for u in xapi("users/by", usernames=",".join(need[i:i + 100])).get("data", []):
                users[u["username"].lower()] = {"id": u["id"], "name": u["name"], "username": u["username"]}
        jsave(X_FILE.parent / "users.json", users)
        since = (NOW - dt.timedelta(days=int(t["x_max_age_days"]))).strftime("%Y-%m-%dT%H:%M:%SZ")
        n = 0
        for h in handles:
            u = users.get(h.lower())
            if not u:
                print(f"  unknown account @{h}")
                continue
            res = xapi(f"users/{u['id']}/tweets", max_results=max(5, int(t["x_posts_per_account"])),
                       exclude="replies,retweets", start_time=since,
                       **{"tweet.fields": "created_at,public_metrics,attachments"})
            for tw in res.get("data", []):
                if tw["id"] in posts or tw.get("attachments"):
                    continue   # seen before, or has an image/video: text only
                text = html.unescape(tw["text"]).strip()
                if len(text) < int(t["x_min_chars"]) or tw["public_metrics"]["like_count"] < int(t["x_min_likes"]):
                    continue
                posts[tw["id"]] = {"id": tw["id"], "url": f"https://x.com/{u['username']}/status/{tw['id']}",
                                   "handle": u["username"], "author": u["name"], "text": text, "has_media": False,
                                   "topic": t["id"], "added": NOW.strftime("%Y-%m-%d"), "auto": True,
                                   "likes": tw["public_metrics"]["like_count"]}
                n += 1
        print(f"{t['id']}: {len(handles)} accounts, {n} new candidate posts")
    jsave(X_FILE, posts)


def cmd_x_prep(args):
    posts = jload(X_FILE, {})
    out = WORK / "x"
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.json"):
        f.unlink()
    todo = [{"id": p["id"], "author": p["author"], "handle": p["handle"], "text": p["text"][:1500],
             "topic": p["topic"], "needs_substance": bool(p.get("auto"))}
            for p in posts.values() if not p.get("context") and not p.get("rejected")]
    jsave(out / "batch_000.in.json", {"posts": todo})
    print(f"{len(todo)} posts need a context line -> {out} (prompt: prompts/x.md)")


def cmd_x_apply(args):
    posts = jload(X_FILE, {})
    topics = {t["id"]: t for t in enabled_topics()}
    n = rej = 0
    for f in sorted((WORK / "x").glob("*.out.json")):
        res = json.loads(f.read_text())
        for pid, txt in res["context"].items():
            post = posts.get(pid)
            if not post or not isinstance(txt, str) or not 20 <= len(txt) <= 320:
                continue
            if post.get("auto"):   # found by x-find: Sonnet's substance score decides; hand-added posts always stay
                sub = int(res.get("substance", {}).get(pid, 0))
                post["substance"] = sub
                if sub < int(topics[post["topic"]]["x_min_substance"]):
                    post["rejected"] = True
                    rej += 1
                    continue
            post["context"] = txt.strip()
            n += 1
    jsave(X_FILE, posts)
    print(f"applied {n} context lines, {rej} auto-found posts rejected")


def write_posts():
    """Public posts.json: link, author and OUR OWN one-line context; never the post text."""
    posts = jload(X_FILE, {})
    cfg = {t["id"]: t for t in enabled_topics()}
    live = [p for p in posts.values() if p.get("context") and not p.get("rejected")]
    for tid, t in cfg.items():   # cap on auto-found posts per topic per weekly run: best substance first
        autos = sorted((p for p in live if p["topic"] == tid and p.get("auto")),
                       key=lambda p: (-p.get("substance", 0), -p.get("likes", 0)))
        week = {}
        for p in autos:
            week[p["added"]] = week.get(p["added"], 0) + 1
            p["held"] = week[p["added"]] > int(t["x_max_per_run"])
    out = [{"id": p["id"], "url": p["url"], "handle": p["handle"], "author": p["author"], "topic": p["topic"],
            "context": p["context"], "added": p["added"]}
           for p in sorted(live, key=lambda p: (p["added"], p.get("substance", 10)), reverse=True) if not p.get("held")]
    (ROOT / "posts.json").write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    print(f"posts.json: {len(out)} X posts")


def cmd_promote(args):
    state = jload(STATE, {})
    state.setdefault(args.topic, {})["phase"] = "full"
    jsave(STATE, state)
    print(f"{args.topic}: preview approved, now targets clips_per_topic")


def cmd_status(args):
    cache = load_cache()
    state = jload(STATE, {})
    for t in enabled_topics():
        mine = [v for v in cache.values() if t["id"] in v.get("found_for", [])]
        lab = [v for v in cache.values() if v.get("label", {}).get("topic") == t["id"]]
        top = top_candidates(cache, t)
        srcs = {}
        for v in top:
            srcs[v.get("source")] = srcs.get(v.get("source"), 0) + 1
        print(f"{t['id']}: found {len(mine)}, candidates {sum(v['status'] == 'candidate' for v in mine)}, "
              f"labeled {len(lab)}, top {len(top)} (sources {srcs}), scored {sum('result' in v for v in top)}, "
              f"phase {state.get(t['id'], {}).get('phase', 'new')}, published {state.get(t['id'], {}).get('clips', 0)}")
    print("API units by day:", jload(DATA / "usage.json", {}))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in [("status", cmd_status), ("queries", cmd_queries), ("find", cmd_find),
                     ("label-prep", cmd_label_prep), ("label-apply", cmd_label_apply),
                     ("transcripts", cmd_transcripts), ("heatmap", cmd_heatmap), ("score-prep", cmd_score_prep),
                     ("score-apply", cmd_score_apply), ("subjects-prep", cmd_subjects_prep),
                     ("subjects-apply", cmd_subjects_apply), ("summaries-prep", cmd_summaries_prep),
                     ("summaries-apply", cmd_summaries_apply), ("context-prep", cmd_context_prep), ("context-apply", cmd_context_apply), ("quiz-prep", cmd_quiz_prep),
                     ("quiz-apply", cmd_quiz_apply), ("levels-prep", cmd_levels_prep),
                     ("levels-apply", cmd_levels_apply), ("paths-prep", cmd_paths_prep), ("paths-apply", cmd_paths_apply),
                     ("debates-prep", cmd_debates_prep), ("debates-check-prep", cmd_debates_check_prep),
                     ("debates-apply", cmd_debates_apply), ("reads-prep", cmd_reads_prep), ("reads-apply", cmd_reads_apply),
                     ("hn-links", cmd_hn_links), ("select", cmd_select)]:
        p = sub.add_parser(name)
        p.add_argument("--topic")
        p.add_argument("--limit", type=int, default=0)
        p.add_argument("--retry", action="store_true", help="transcripts: retry videos that fell back")
        p.add_argument("--rescore", action="store_true", help="score-prep: include already-scored videos")
        p.add_argument("--flagged", action="store_true", help="score-prep: re-cut videos viewers flagged")
        p.add_argument("--refresh", action="store_true", help="find: weekly run, new uploads since the last run")
        p.add_argument("--shorts", action="store_true", help="find: search YouTube Shorts instead (topics with shorts: true)")
        p.set_defaults(fn=fn)
    p = sub.add_parser("x-add")
    p.add_argument("--topic")
    p.add_argument("urls", nargs="+")
    p.set_defaults(fn=cmd_x_add)
    for name, fn in [("x-find", cmd_x_find), ("x-prep", cmd_x_prep), ("x-apply", cmd_x_apply)]:
        q = sub.add_parser(name)
        q.add_argument("--topic")
        q.set_defaults(fn=fn)
    for name, fn in [("approve-queries", cmd_approve), ("promote", cmd_promote), ("flags-apply", cmd_flags_apply)]:
        p = sub.add_parser(name)
        p.add_argument("topic")
        p.set_defaults(fn=fn)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

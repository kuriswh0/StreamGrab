"""Chat downloaders for Twitch VODs and YouTube live-stream replays.

Both produce a normalized list of messages:
    {"id", "t" (seconds into the video), "user", "color", "badges": [str],
     "parts": [{"text": str} | {"emote": name, "url": image_url}]}
"""
import calendar
import compat
import html
import json
import os
import re
import subprocess
import time
import urllib.parse
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor

TWITCH_GQL = "https://gql.twitch.tv/gql"
# Public client ID used by twitch.tv itself (same one TwitchDownloader / yt-dlp use).
TWITCH_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
COMMENTS_HASH = "b70a3591ff0f4e0313d126c6a1502d79a1c02baebb288227c582044aa76adf6a"


class Cancelled(Exception):
    pass


def twitch_gql(body, timeout=30):
    req = urllib.request.Request(
        TWITCH_GQL,
        data=json.dumps(body).encode(),
        headers={"Client-ID": TWITCH_CLIENT_ID, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


# After ~100 quick requests Twitch throttles for several seconds, and it does so by answering with an
# EMPTY page ("no more chat") instead of an error. A page asked for mid-VOD is never really empty (an
# offset query returns the next messages however far ahead they are), so those are retried.
EMPTY_RETRY_WAITS = (2, 3, 4, 5, 6)


def _comments_page(video_id, offset=None, cursor=None, expect_more=False):
    """One page of VOD chat. expect_more: chat continues after `offset`, so an empty page means Twitch
    is throttling; wait and ask again (up to ~20 s) instead of returning it."""
    for wait in (*EMPTY_RETRY_WAITS, None) if expect_more else (None,):
        page = _comments_page_once(video_id, offset, cursor)
        if page.get("edges") or page.get("pageInfo", {}).get("hasNextPage") or wait is None:
            return page
        threading.Event().wait(wait)
    return page


def _comments_page_once(video_id, offset=None, cursor=None):
    variables = {"videoID": str(video_id)}
    if cursor:
        variables["cursor"] = cursor
    else:
        variables["contentOffsetSeconds"] = int(offset or 0)
    body = [{
        "operationName": "VideoCommentsByOffsetOrCursor",
        "variables": variables,
        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": COMMENTS_HASH}},
    }]
    for attempt in range(5):
        try:
            data = twitch_gql(body)[0]
            if data.get("errors"):
                raise RuntimeError(data["errors"][0].get("message", "GQL error"))
            video = data["data"]["video"]
            if video is None:
                raise RuntimeError("VOD not found (deleted or sub-only?)")
            return video["comments"] or {"edges": [], "pageInfo": {"hasNextPage": False}}
        except (OSError, json.JSONDecodeError, KeyError):
            if attempt == 4:
                raise
            threading.Event().wait(1.5 * (attempt + 1))


def _twitch_msg(node):
    parts = []
    for f in node["message"]["fragments"] or []:
        emote = f.get("emote")
        if emote and emote.get("emoteID"):
            parts.append({
                "emote": f["text"],
                "url": f"https://static-cdn.jtvnw.net/emoticons/v2/{emote['emoteID']}/default/dark/1.0",
            })
        else:
            parts.append({"text": f["text"]})
    commenter = node.get("commenter") or {}
    return {
        "id": node["id"],
        "t": node["contentOffsetSeconds"],
        "user": commenter.get("displayName") or commenter.get("login") or "(deleted)",
        "color": node["message"].get("userColor") or "",
        "badges": [f"{b['setID']}/{b.get('version') or '1'}"
                   for b in node["message"].get("userBadges") or [] if b.get("setID")],
        "parts": parts,
    }


def download_twitch_chat(video_id, duration, start=0, end=None, workers=8,
                         progress=None, cancel=None):
    """Download all chat for a Twitch VOD between [start, end] seconds.

    The range is split into chunks fetched in parallel, each one paging
    forward with cursors until it reaches the next chunk's start.
    """
    end = duration if end is None else min(end, duration or end)
    start = max(0, start or 0)
    span = max(1, (end or 1) - start)
    n = int(max(1, min(workers, span // 120)))
    bounds = [start + span * i / n for i in range(n)] + [end]
    done_secs = [0] * n
    messages = {}
    lock = threading.Lock()

    # Twitch now rejects cursor paging from non-browser clients ("failed
    # integrity check"), so page by time offset instead: each request returns
    # a bucket of messages around the offset; jump to the last timestamp seen.
    def run_chunk(i):
        lo, hi = bounds[i], bounds[i + 1]
        offset = lo
        while True:
            if cancel and cancel.is_set():
                raise Cancelled()
            # Mid-VOD, an empty page means throttling (see _comments_page); near the end it's real.
            page = _comments_page(video_id, offset=offset, expect_more=offset < min(hi, (duration or hi) - 5))
            edges = page.get("edges") or []
            last_t = offset
            with lock:
                for e in edges:
                    node = e["node"]
                    t = node["contentOffsetSeconds"]
                    last_t = max(last_t, t)
                    if lo <= t and (t < hi or (i == n - 1 and t <= hi)):
                        messages[node["id"]] = _twitch_msg(node)
                done_secs[i] = min(hi, last_t) - lo
                if progress:
                    progress(sum(done_secs) / span, len(messages))
            if not edges or last_t >= hi or not page.get("pageInfo", {}).get("hasNextPage"):
                done_secs[i] = hi - lo
                return
            offset = last_t if last_t > offset else offset + 1

    with ThreadPoolExecutor(n) as pool:
        for f in [pool.submit(run_chunk, i) for i in range(n)]:
            f.result()
    out = sorted(messages.values(), key=lambda m: m["t"])
    if progress:
        progress(1.0, len(out))
    return out


def _plain(node):
    return "".join(f.get("text") or "" for f in node["message"]["fragments"] or []).strip()


def _sample(node):
    c = node.get("commenter") or {}
    return [c.get("displayName") or c.get("login") or "(deleted)", node["message"].get("userColor") or "", _plain(node)[:120]]


def twitch_activity(video_id, duration, bins=120, workers=24):
    """Rough chat activity across a Twitch VOD (messages per minute in `bins` slots).

    Fetches one comments page at the start of each slot (a page holds the next few dozen messages),
    so a busy slot's page covers only a few seconds and a quiet one covers minutes. Much cheaper than
    downloading the whole chat: `bins` requests, run in parallel. Also gives, per slot, how many
    different people were chatting (per minute, from the same page) and a few of their messages.
    """
    duration = max(1.0, float(duration or 0))
    bins = int(max(8, min(bins, duration // 15 or 8)))
    step = duration / bins

    def rate(i):
        lo = i * step
        try:
            edges = _comments_page(video_id, offset=lo, expect_more=lo < duration - 60).get("edges") or []
        except Exception:  # noqa: BLE001 - one missing slot just reads as quiet
            return 0.0, 0.0, []
        nodes = [e["node"] for e in edges if lo <= e["node"]["contentOffsetSeconds"] < lo + step]
        if not nodes:
            return 0.0, 0.0, []
        ts = [n["contentOffsetSeconds"] for n in nodes]
        # The page may stop before the slot ends; measure the rate over the stretch it covers.
        span = step if len(ts) < 20 else max(5.0, max(ts) - lo)
        people = {(n.get("commenter") or {}).get("id") or _sample(n)[0] for n in nodes}
        picks = [n for n in nodes if _plain(n)][:: max(1, len(nodes) // 3)][:3]
        return len(ts) / span * 60, len(people) / span * 60, [_sample(n) for n in picks]

    with ThreadPoolExecutor(workers) as pool:
        values = list(pool.map(rate, range(bins)))
    return {"duration": duration, "step": step, "per_minute": [round(v[0], 1) for v in values],
            "chatters": [round(v[1], 1) for v in values], "samples": [v[2] for v in values]}


def twitch_vod_extras(video_id, login=""):
    """Clips made from a VOD (with where they start in it), its categories and its muted sections.

    Twitch lists a VOD's clips 100 at a time and refuses the next page to non-browser clients, so the
    first 100 (in order through the VOD) are joined with the channel's most-watched clips of the
    period the VOD is from."""
    frag = ("slug title viewCount durationSeconds videoOffsetSeconds thumbnailURL createdAt "
            "curator { displayName } video { id }")
    r = twitch_gql({"query": '{ video(id:"%s") { createdAt lengthSeconds game { displayName } '
                             'owner { login } clips(first:100) { edges { node { %s } } } '
                             'moments(momentRequestType: VIDEO_CHAPTER_MARKERS, types: [GAME_CHANGE]) { edges { node { '
                             'positionMilliseconds durationMilliseconds details { ... on GameChangeMomentDetails { '
                             'game { displayName } } } } } } muteInfo { mutedSegmentConnection { nodes { offset duration } } } } }'
                             % (video_id, frag)})
    v = (r.get("data") or {}).get("video") or {}
    length = v.get("lengthSeconds") or 0
    clips = {e["node"]["slug"]: e["node"] for e in ((v.get("clips") or {}).get("edges") or []) if e.get("node")}
    login = (v.get("owner") or {}).get("login") or login
    if login and v.get("createdAt"):
        try:
            age = (time.time() - calendar.timegm(time.strptime(v["createdAt"][:19], "%Y-%m-%dT%H:%M:%S"))) / 86400
            period = "LAST_DAY" if age < 0.9 else "LAST_WEEK" if age < 6.5 else "LAST_MONTH" if age < 29 else "ALL_TIME"
            top = twitch_gql({"query": '{ user(login:"%s") { clips(first:100, criteria:{period:%s, sort:VIEWS_DESC}) '
                                       '{ edges { node { %s } } } } }' % (login, period, frag)})
            for e in (((top.get("data") or {}).get("user") or {}).get("clips") or {}).get("edges") or []:
                n = e.get("node") or {}
                if (n.get("video") or {}).get("id") == str(video_id):
                    clips[n["slug"]] = n
        except Exception:  # noqa: BLE001 - the VOD's own first 100 clips are still there
            pass
    clips = sorted(({"slug": c["slug"], "title": c.get("title") or "", "views": c.get("viewCount") or 0,
                     "t": c.get("videoOffsetSeconds") or 0, "length": c.get("durationSeconds") or 30,
                     "thumbnail": c.get("thumbnailURL") or "", "by": (c.get("curator") or {}).get("displayName") or "",
                     "url": f"https://clips.twitch.tv/{c['slug']}"}
                    for c in clips.values() if c.get("videoOffsetSeconds") is not None), key=lambda c: c["t"])
    cats = []
    for e in ((v.get("moments") or {}).get("edges") or []):
        n = e.get("node") or {}
        game = ((n.get("details") or {}).get("game") or {}).get("displayName")
        if game:
            a = (n.get("positionMilliseconds") or 0) / 1000
            cats.append({"name": game, "start": a, "end": a + (n.get("durationMilliseconds") or 0) / 1000})
    if not cats and (v.get("game") or {}).get("displayName"):
        cats = [{"name": v["game"]["displayName"], "start": 0, "end": length}]
    muted = []
    for m in sorted(((v.get("muteInfo") or {}).get("mutedSegmentConnection") or {}).get("nodes") or [],
                    key=lambda m: m["offset"]):
        if muted and m["offset"] <= muted[-1]["end"] + 1:
            muted[-1]["end"] = max(muted[-1]["end"], m["offset"] + m["duration"])
        else:
            muted.append({"start": m["offset"], "end": m["offset"] + m["duration"]})
    return {"clips": clips, "categories": cats, "muted": muted}


def _median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else 0


def find_spikes(video_id, act, clips, stream_title="", login="", limit=12, workers=16, refine_chat=True):
    """Moments when chat got much busier than usual, or several clips were made close together.

    Found on the activity graph. A spike with two or more clips takes its time from them; the others are
    pinned down by sampling the chat inside their slot (refine_chat; without it they sit mid-slot, which
    is instant). Labelled with the title of the most-watched renamed clip, or else what chat spammed."""
    r, step, n = act["per_minute"], act["step"], len(act["per_minute"])
    if n < 8:
        return []
    overall = _median([x for x in r if x > 0]) or 1
    per_bin = [[c for c in clips if i * step <= c["t"] < (i + 1) * step] for i in range(n)]
    avg_clips = max(0.5, len(clips) / n)
    cands = {}
    for i in range(n):
        base = max(_median(r[max(0, i - 12):i + 13]), overall * 0.5, 1)
        score = r[i] / base
        local_max = r[i] >= max(r[max(0, i - 1):i + 2])
        if local_max and score >= 2 and r[i] >= overall * 1.3:
            cands[i] = score
        if len(per_bin[i]) >= 3 and len(per_bin[i]) >= avg_clips * 3:
            cands[i] = max(cands.get(i, 0), score, 2.0)
    keep = []
    for i in sorted(cands, key=lambda i: -cands[i]):
        if all(abs(i - j) > 1 for j in keep):
            keep.append(i)
    keep = sorted(keep[:limit])

    def clips_near(t):
        return [c for c in clips if abs(c["t"] + c["length"] / 2 - t) < max(150, step)]

    def refine(i):
        lo = i * step
        best, texts = (0.0, lo + step / 2), []
        if not refine_chat or len(clips_near(lo + step / 2)) >= 2:
            return best[1], [m[2] for m in (act.get("samples") or [[]] * n)[i]]
        for k in range(3):
            off = lo + step * k / 3
            try:
                edges = _comments_page(video_id, offset=off).get("edges") or []
            except Exception:  # noqa: BLE001
                continue
            ts = [e["node"]["contentOffsetSeconds"] for e in edges if e["node"]["contentOffsetSeconds"] >= off]
            texts += [_plain(e["node"]) for e in edges]
            if len(ts) >= 5:
                rate = len(ts) / max(3.0, max(ts) - off)
                if rate > best[0]:
                    best = (rate, (off + max(ts)) / 2)
        return best[1], texts

    with ThreadPoolExecutor(workers) as pool:
        refined = list(pool.map(refine, keep))
    seen = {}
    for c in clips:
        seen[c["title"]] = seen.get(c["title"], 0) + 1
    stock = {title for title, k in seen.items() if k >= 3} | ({stream_title} if stream_title else set())
    spikes = []
    for i, (t, texts) in zip(keep, refined):
        near = clips_near(t)
        if near:  # clips start before the moment they catch; their middle is a better guess
            t = _median([c["t"] + c["length"] / 2 for c in near]) if len(near) >= 2 else t
        counts = {}
        for x in texts:
            x = " ".join(x.split())
            if 0 < len(x) <= 30:
                counts[x.lower()] = counts.get(x.lower(), (0, x))[0] + 1, x
        spam = max(counts.values(), default=(0, ""))
        # A clip keeps the stream's title unless whoever made it renamed it; only renamed ones say anything.
        # Clip bots name theirs "<channel>: Viewer signal: +833 viewers" and the like.
        top = max((c for c in near if c["title"] and c["title"] not in stock
                   and not (login and c["title"].lower().startswith(login.lower() + ":"))), key=lambda c: c["views"], default=None)
        title = top["title"] if top and top["title"] else f'Chat: "{spam[1]}" ×{spam[0]}' if spam[0] >= 3 else "Chat spike"
        why = f"Chat {cands[i]:.0f}× busier than usual" + (f" · {len(near)} clip{'s' if len(near) > 1 else ''}" if near else "")
        spikes.append({"t": round(t, 1), "title": title, "why": why, "score": round(cands[i], 1), "clips": len(near)})
    return spikes


def twitch_chat_at(video_id, t, before=20, after=40, limit=150):
    """Chat around one moment of a VOD: messages from `before` s earlier to `after` s later."""
    lo, hi, out, offset = max(0, t - before), t + after, {}, max(0, t - before)
    for _ in range(6):
        edges = _comments_page(video_id, offset=offset).get("edges") or []
        last = offset
        for e in edges:
            n = e["node"]
            last = max(last, n["contentOffsetSeconds"])
            if lo <= n["contentOffsetSeconds"] <= hi:
                user, color, text = _sample(n)
                out[n["id"]] = {"t": n["contentOffsetSeconds"], "user": user, "color": color, "text": text}
        if not edges or last >= hi or len(out) >= limit:
            break
        offset = last if last > offset else offset + 1
    return sorted(out.values(), key=lambda m: m["t"])[:limit]


# ---------------------------------------------------------------- YouTube

def _yt_runs(runs):
    parts = []
    for r in runs or []:
        if "text" in r:
            parts.append({"text": r["text"]})
        elif "emoji" in r:
            em = r["emoji"]
            thumbs = em.get("image", {}).get("thumbnails") or [{}]
            label = (em.get("shortcuts") or [em.get("emojiId", "")])[0]
            if em.get("isCustomEmoji"):
                parts.append({"emote": label, "url": thumbs[0].get("url", "")})
            else:
                parts.append({"text": em.get("emojiId", label)})
    return parts


def parse_youtube_live_chat(path, start=0, end=None):
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            replay = obj.get("replayChatItemAction", {})
            t = int(replay.get("videoOffsetTimeMsec", obj.get("videoOffsetTimeMsec", 0))) / 1000
            for action in replay.get("actions", []):
                item = action.get("addChatItemAction", {}).get("item", {})
                r = item.get("liveChatTextMessageRenderer") or item.get("liveChatPaidMessageRenderer")
                if not r:
                    continue
                if t < (start or 0) or (end is not None and t > end):
                    continue
                badges = []
                for b in r.get("authorBadges", []):
                    tip = b.get("liveChatAuthorBadgeRenderer", {}).get("tooltip", "")
                    if tip:
                        badges.append(tip.split(" ")[0].lower())
                parts = _yt_runs(r.get("message", {}).get("runs"))
                if "purchaseAmountText" in r:
                    parts.insert(0, {"text": f"[{r['purchaseAmountText'].get('simpleText', '')}] "})
                out.append({
                    "id": r.get("id", ""),
                    "t": t,
                    "user": r.get("authorName", {}).get("simpleText", "(unknown)"),
                    "color": "",
                    "badges": badges,
                    "parts": parts,
                })
    out.sort(key=lambda m: m["t"])
    return out


def download_youtube_chat(url, workdir, start=0, end=None, cancel=None, progress=None):
    tmpl = os.path.join(workdir, "%(id)s")
    proc = subprocess.Popen(
        ["yt-dlp", "--skip-download", "--write-subs", "--sub-langs", "live_chat",
         "--no-playlist", "--newline", "-o", tmpl, url],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
    )
    tail = []
    for line in proc.stdout:
        tail = (tail + [line.rstrip()])[-15:]
        if cancel and cancel.is_set():
            compat.kill_tree(proc)
            raise Cancelled()
        if progress and "[download]" in line:
            progress(None, None)
    proc.wait()
    files = [f for f in os.listdir(workdir) if f.endswith(".live_chat.json")]
    if not files:
        raise RuntimeError("No live chat replay available for this video.\n" + "\n".join(tail[-5:]))
    path = os.path.join(workdir, files[0])
    msgs = parse_youtube_live_chat(path, start, end)
    os.remove(path)
    return msgs


YT_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
         "Version/18.0 Safari/605.1.15")


def _yt_get(url, data=None, timeout=30):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": YT_UA, "Accept-Language": "en",
                                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _json_after(text, marker):
    i = text.index(marker) + len(marker)
    return json.JSONDecoder().raw_decode(text[i:].lstrip())[0]


def youtube_activity(video_id, duration, bins=120, workers=8):
    """Rough chat activity across a YouTube stream replay, like twitch_activity.

    The watch page gives a chat replay continuation; YouTube's replay endpoint then returns the next
    ~100 messages from any point in the video (currentPlayerState.playerOffsetMs), as the player does
    when you seek. One request per slot, run in parallel.
    """
    page = _yt_get(f"https://www.youtube.com/watch?v={urllib.parse.quote(video_id)}")
    init = _json_after(page, "var ytInitialData =")
    key = re.search(r'"INNERTUBE_API_KEY"\s*:\s*"([^"]+)"', page).group(1)
    ctx = _json_after(page, '"INNERTUBE_CONTEXT":')
    cont = (init["contents"]["twoColumnWatchNextResults"]["conversationBar"]["liveChatRenderer"]
            ["continuations"][0]["reloadContinuationData"]["continuation"])
    endpoint = "https://www.youtube.com/youtubei/v1/live_chat/get_live_chat_replay?key=" + key

    duration = max(1.0, float(duration or 0))
    bins = int(max(8, min(bins, duration // 15 or 8)))
    step = duration / bins

    def offsets(lo):
        body = {"context": ctx, "continuation": cont, "currentPlayerState": {"playerOffsetMs": str(int(lo * 1000))}}
        for attempt in range(3):
            try:
                d = json.loads(_yt_get(endpoint, json.dumps(body).encode()))
                break
            except Exception:  # noqa: BLE001
                if attempt == 2:
                    raise
                time.sleep(1 + attempt)
        acts = d.get("continuationContents", {}).get("liveChatContinuation", {}).get("actions") or []
        out = []
        for a in acts:
            r = a.get("replayChatItemAction") or {}
            if "videoOffsetTimeMsec" in r and any("addChatItemAction" in x for x in r.get("actions") or []):
                out.append(int(r["videoOffsetTimeMsec"]) / 1000)
        return out

    def rate(i):
        lo = i * step
        try:
            ts = [t for t in offsets(lo) if t >= lo]
        except Exception:  # noqa: BLE001 - one missing slot just reads as quiet
            return 0.0
        if not ts:
            return 0.0
        # A page reaching past the slot covers all of it; one that stops early covers only up to its last message.
        if max(ts) >= lo + step or lo + step >= duration - 1:
            return sum(1 for t in ts if t < lo + step) / step * 60
        return len(ts) / max(5.0, max(ts) - lo) * 60

    with ThreadPoolExecutor(workers) as pool:
        values = list(pool.map(rate, range(bins)))
    return {"duration": duration, "step": step, "per_minute": [round(v, 1) for v in values]}


# ---------------------------------------------------------------- writers

def fmt_ts(seconds):
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def plain_text(msg):
    return "".join(p.get("text") or p.get("emote", "") for p in msg["parts"])


def write_json(path, meta, messages):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"video": meta, "comments": messages}, fh, ensure_ascii=False)


def write_txt(path, messages, offset=0):
    with open(path, "w", encoding="utf-8") as fh:
        for m in messages:
            fh.write(f"[{fmt_ts(m['t'] - offset)}] {m['user']}: {plain_text(m)}\n")


def write_html(path, meta, messages, video_file=None, offset=0):
    """Self-contained chat replay page. If a video file sits next to it, the
    chat scrolls in sync with playback."""
    template = open(os.path.join(os.path.dirname(__file__), "static", "chat_replay.html"),
                    encoding="utf-8").read()
    payload = json.dumps({"meta": meta, "offset": offset, "messages": messages},
                         ensure_ascii=False).replace("</", "<\\/")
    page = (template
            .replace("{{TITLE}}", html.escape(meta.get("title", "Chat replay")))
            .replace("{{VIDEO}}", html.escape(urllib.parse.quote(os.path.basename(video_file))) if video_file else "")
            .replace("{{DATA}}", payload))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(page)

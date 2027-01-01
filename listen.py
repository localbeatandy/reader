#!/usr/bin/env python3
"""Listen later: move music from YouTube to a Spotify playlist.

  python listen.py --videos ID,ID,...   songs tapped in the reader: add each to Spotify's "Listen later"
                                        if it matches; otherwise add the video to YouTube's "Listen later"
  python listen.py --check              only note whether Listen later is set up (no Spotify/YouTube calls)
  python listen.py --sweep              go through YouTube's "Listen later": matched songs move to Spotify
                                        and leave the YouTube playlist; the rest stay

Needs these secrets: SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REFRESH_TOKEN,
GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN. Playlist name: LISTEN_PLAYLIST (default "Listen later").
Writes listen_status.json (a short summary the reader shows). Logs only counts, never titles: the repo is public.
"""
import base64, difflib, json, os, re, sys, time, unicodedata, urllib.parse, urllib.request, urllib.error
from pathlib import Path

PLAYLIST = os.environ.get("LISTEN_PLAYLIST", "Listen later")
STATUS = Path(__file__).parent / "listen_status.json"


# ---------------------------------------------------------------- http
def call(method, url, token=None, data=None, form=None, headers=None, tries=3):
    h = dict(headers or {})
    body = None
    if token:
        h["Authorization"] = "Bearer " + token
    if form is not None:
        body = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    elif data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    for n in range(tries):
        req = urllib.request.Request(url, data=body, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and n < tries - 1:
                time.sleep(min(int(e.headers.get("Retry-After") or 2 * (n + 1)), 30))
                continue
            raise RuntimeError(f"{method} {url.split('?')[0]} → {e.code} {e.read()[:200]!r}") from None


# ---------------------------------------------------------------- Spotify
class Spotify:
    API = "https://api.spotify.com/v1"

    def __init__(self):
        cid, sec = os.environ["SPOTIFY_CLIENT_ID"], os.environ["SPOTIFY_CLIENT_SECRET"]
        basic = base64.b64encode(f"{cid}:{sec}".encode()).decode()
        tok = call("POST", "https://accounts.spotify.com/api/token",
                   form={"grant_type": "refresh_token", "refresh_token": os.environ["SPOTIFY_REFRESH_TOKEN"]},
                   headers={"Authorization": "Basic " + basic})
        self.token = tok["access_token"]
        self.playlist = self._find_playlist()
        self.have = self._items()

    def get(self, path, **q):
        url = path if path.startswith("http") else self.API + path
        if q:
            url += "?" + urllib.parse.urlencode(q)
        return call("GET", url, self.token)

    def _find_playlist(self):
        page = self.get("/me/playlists", limit=50)
        while page:
            for p in page.get("items", []):
                if p and p.get("name", "").strip().lower() == PLAYLIST.lower():
                    return p["id"]
            page = self.get(page["next"]) if page.get("next") else None
        raise RuntimeError(f'No Spotify playlist named "{PLAYLIST}"')

    def _items(self):
        have = set()
        page = self.get(f"/playlists/{self.playlist}/items", limit=50)
        while page:
            for it in page.get("items", []):
                obj = it.get("item") or it.get("track") or {}
                if obj.get("uri"):
                    have.add(obj["uri"])
            page = self.get(page["next"]) if page.get("next") else None
        return have

    def search(self, q):
        return self.get("/search", q=q, type="track", limit=10).get("tracks", {}).get("items", [])

    def add(self, uri):
        if uri in self.have:
            return False
        call("POST", f"{self.API}/playlists/{self.playlist}/items", self.token, data={"uris": [uri]})
        self.have.add(uri)
        return True


# ---------------------------------------------------------------- YouTube
class YouTube:
    API = "https://www.googleapis.com/youtube/v3"

    def __init__(self):
        tok = call("POST", "https://oauth2.googleapis.com/token", form={
            "grant_type": "refresh_token", "refresh_token": os.environ["GOOGLE_REFRESH_TOKEN"],
            "client_id": os.environ["GOOGLE_CLIENT_ID"], "client_secret": os.environ["GOOGLE_CLIENT_SECRET"]})
        self.token = tok["access_token"]
        self.playlist = self._find_playlist()

    def get(self, path, **q):
        return call("GET", f"{self.API}/{path}?" + urllib.parse.urlencode(q), self.token)

    def _find_playlist(self):
        tok = ""
        while True:
            page = self.get("playlists", part="snippet", mine="true", maxResults=50, pageToken=tok)
            for p in page.get("items", []):
                if p["snippet"]["title"].strip().lower() == PLAYLIST.lower():
                    return p["id"]
            tok = page.get("nextPageToken")
            if not tok:
                raise RuntimeError(f'No YouTube playlist named "{PLAYLIST}"')

    def items(self):
        out, tok = [], ""
        while True:
            page = self.get("playlistItems", part="snippet", playlistId=self.playlist, maxResults=50, pageToken=tok)
            for it in page.get("items", []):
                sn = it["snippet"]
                out.append({"item_id": it["id"], "video": sn["resourceId"].get("videoId"), "title": sn.get("title", ""),
                            "channel": sn.get("videoOwnerChannelTitle", "")})
            tok = page.get("nextPageToken")
            if not tok:
                return out

    def videos(self, ids):
        out = {}
        for i in range(0, len(ids), 50):
            page = self.get("videos", part="snippet", id=",".join(ids[i:i + 50]))
            for v in page.get("items", []):
                out[v["id"]] = {"video": v["id"], "title": v["snippet"]["title"], "channel": v["snippet"]["channelTitle"]}
        return out

    def add(self, video):
        call("POST", f"{self.API}/playlistItems?part=snippet", self.token, data={"snippet": {
            "playlistId": self.playlist, "resourceId": {"kind": "youtube#video", "videoId": video}}})

    def remove(self, item_id):
        call("DELETE", f"{self.API}/playlistItems?id={urllib.parse.quote(item_id)}", self.token)


# ---------------------------------------------------------------- matching
JUNK = r"official|video|audio|lyrics?|lyric video|visuali[sz]er|hd|hq|4k|remaster(?:ed)?|mv|m/v|music video|full song|with lyrics|explicit|clean|color coded"
VERSION_WORDS = ("live", "cover", "remix", "acoustic", "karaoke", "instrumental", "sped up", "slowed", "demo", "unplugged")


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def strip_junk(s):
    s = re.sub(rf"[\(\[][^\)\]]*\b(?:{JUNK})\b[^\)\]]*[\)\]]", " ", s, flags=re.I)  # (Official Video), [Lyrics]
    s = re.sub(rf"\s*[|/]\s*(?:{JUNK}).*$", " ", s, flags=re.I)
    s = re.sub(r"#\w+", " ", s)
    return re.sub(r"\s+", " ", s).strip(" -–—|:")


def base_track(s):
    """Song name without featured artists or '- Remastered 2011' style tails (for comparing)."""
    s = re.sub(r"\s*[\(\[](?:feat|ft|with)\.?\s[^\)\]]*[\)\]]", "", s, flags=re.I)
    s = re.sub(r"\s+(?:feat|ft)\.?\s.*$", "", s, flags=re.I)
    s = re.sub(r"\s+-\s+.*(?:remaster|version|edit|mix|mono|stereo|single).*$", "", s, flags=re.I)
    s = re.sub(r"\s*[\(\[][^\)\]]*(?:remaster|version|edit|mono|stereo)[^\)\]]*[\)\]]", "", s, flags=re.I)
    return s.strip()


def clean_channel(c):
    c = re.sub(r"\s*-\s*Topic$", "", c or "")
    c = re.sub(r"VEVO$", "", c, flags=re.I)
    c = re.sub(r"\b(official|music|records|tv)\b", "", c, flags=re.I)
    return re.sub(r"\s+", " ", c).strip()


def guesses(title, channel):
    """(artist, song) pairs to try, most likely first."""
    t = strip_junk(title)
    ch = clean_channel(channel)
    out = []
    parts = re.split(r"\s+[-–—]\s+|\s+\|\s+", t, maxsplit=1)
    if len(parts) == 2:
        a, s = parts
        out += [(a, s), (s, a)]
    m = re.match(r"(.+?)\s+by\s+(.+)$", t, re.I)
    if m:
        out.append((m.group(2), m.group(1)))
    m = re.match(r'(.+?)\s*["“](.+?)["”]', t)  # Artist "Song"
    if m:
        out.append((m.group(1), m.group(2)))
    if ch:
        out.append((ch, t))
    seen, res = set(), []
    for a, s in out:
        a, s = a.strip(" \"'“”"), s.strip(" \"'“”")
        if a and s and (a, s) not in seen:
            seen.add((a, s)); res.append((a, s))
    return res


def score(cand, artist, song, title):
    name = cand.get("name", "")
    if norm(base_track(name)) == "":
        return 0
    yt_words, sp_name = norm(title), norm(name)
    # a live/cover/remix video must not match the studio song, and vice versa
    has = lambda w, text: re.search(rf"\b{w}\b", text) is not None
    for w in VERSION_WORDS:
        if has(w, yt_words) != has(w, sp_name):
            return 0
    s_ratio = difflib.SequenceMatcher(None, norm(base_track(song)), norm(base_track(name))).ratio()
    na = norm(artist)
    a_best = 0
    for ar in cand.get("artists", []):
        an = norm(ar.get("name", ""))
        if not an:
            continue
        r = 1.0 if (an in na or na in an) and min(len(an), len(na)) >= 3 else difflib.SequenceMatcher(None, an, na).ratio()
        a_best = max(a_best, r)
    if s_ratio < 0.85 or a_best < 0.8:
        return 0
    return s_ratio + a_best


def loose_score(cand, title):
    """For titles without a clear "Artist - Song": accept only if both the artist and the
    song name appear in the YouTube title (live/cover/remix rules still apply)."""
    yt = " " + norm(strip_junk(title)) + " "
    has = lambda w, text: re.search(rf"\b{w}\b", text) is not None
    for w in VERSION_WORDS:
        if has(w, norm(title)) != has(w, norm(cand.get("name", ""))):
            return 0
    song = base_track(cand.get("name", ""))
    names = {norm(song), norm(re.sub(r"^[\(\[][^\)\]]*[\)\]]\s*", "", song))}   # "(They Long to Be) Close to You" → "Close to You"
    names = {n for n in names if len(n) >= 4}
    if not any(f" {n} " in yt for n in names):
        return 0
    artists = [norm(a.get("name", "")) for a in cand.get("artists", [])]
    artists += [re.sub(r"^the ", "", a) for a in artists]
    artists = [a for a in artists if len(a) >= 3]
    t = re.sub(r"^ the ", " ", yt)
    song_at = min(yt.find(f" {n} ") for n in names if f" {n} " in yt)
    # the performer must come first ("Cyndi Lauper All Through the Night"), or the title must
    # start with the song ("Baby Please Don't Go, Van Morrison and Them"). A title that starts with
    # someone else ("Molly Tuttle … Happy Xmas … John Lennon") is a different performance.
    leads = any(t.startswith(f" {a} ") or yt.startswith(f" {a} ") for a in artists)
    song_first = song_at == 0 and any(f" {a} " in yt for a in artists)
    if not (leads or song_first):
        return 0
    return 1.5


MEDLEY = re.compile(r"→|->|\s>\s|>\s*\(|\bmedley\b|\bsegue\b", re.I)


def match(sp, video):
    if MEDLEY.search(video["title"]):
        return None                                   # several songs in one video: leave on YouTube
    best, best_score = None, 0
    for artist, song in guesses(video["title"], video["channel"]):
        s_clean = re.sub(r"\s*[\(\[]?(?:feat|ft)\.?\s.*$", "", song, flags=re.I)
        for q in (f'track:"{s_clean}" artist:"{artist}"', f"{artist} {s_clean}"):
            for cand in sp.search(q):
                sc = score(cand, artist, song, video["title"])
                if sc > best_score:
                    best, best_score = cand, sc
            if best_score >= 1.9:
                return best
    if best:
        return best
    # second try: search the whole title and check that artist and song both appear in it
    t = strip_junk(video["title"])
    for q in (t, f"{clean_channel(video['channel'])} {t}"):
        for cand in sp.search(q[:200]):
            if loose_score(cand, video["title"]):
                return cand
    return None


# ---------------------------------------------------------------- jobs
def status(**kw):
    old = {}
    if STATUS.exists():
        try:
            old = json.loads(STATUS.read_text())
        except Exception:
            pass
    old.update(kw, time=int(time.time()))
    STATUS.write_text(json.dumps(old))


def run_videos(ids):
    sp, yt = Spotify(), YouTube()
    info = yt.videos(ids)
    existing = {i["video"] for i in yt.items()}
    to_spotify = to_youtube = 0
    for vid in ids:
        v = info.get(vid)
        if not v:
            continue
        m = match(sp, v)
        if m:
            sp.add(m["uri"]); to_spotify += 1
        elif vid not in existing:
            yt.add(vid); existing.add(vid); to_youtube += 1
    print(f"Listen later: {to_spotify} to Spotify, {to_youtube} to YouTube")
    status(last_request={"spotify": to_spotify, "youtube": to_youtube})


def run_sweep():
    sp, yt = Spotify(), YouTube()
    items = yt.items()
    moved = 0
    for it in items:
        if not it["video"]:
            continue
        m = match(sp, it)
        if m:
            sp.add(m["uri"])
            yt.remove(it["item_id"])
            moved += 1
    left = len(items) - moved
    print(f"Listen later sweep: moved {moved} to Spotify, {left} left on YouTube")
    status(last_moved=moved, left_on_youtube=left)


def main():
    need = ["SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "SPOTIFY_REFRESH_TOKEN",
            "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN"]
    missing = [n for n in need if not os.environ.get(n)]
    if missing:
        print("Listen later is not set up yet (missing: " + ", ".join(missing) + ")")
        status(ready=False)
        return 0
    status(ready=True)
    args = sys.argv[1:]
    try:
        if args[:1] == ["--videos"] and len(args) > 1:
            ids = [v for v in re.split(r"[,\s]+", args[1]) if re.fullmatch(r"[A-Za-z0-9_-]{11}", v)]
            if ids:
                run_videos(ids[:50])
        elif args[:1] == ["--check"]:
            return 0                              # just records whether it's set up
        elif args[:1] == ["--sweep"]:
            run_sweep()
        else:
            print(__doc__); return 2
    except Exception as e:
        print("Listen later problem:", e)
        status(error=str(e)[:300])
        return 1
    status(error=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())

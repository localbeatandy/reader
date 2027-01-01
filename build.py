#!/usr/bin/env python3
"""Build the reader site in ./site from feeds.opml.

Sources:  RSS/Atom feeds, newsletters from a Gmail label (IMAP), and plain web pages.
History:  previously published articles are merged back in from PAGES_URL, so the
          reader keeps KEEP_DAYS of articles even after feeds drop old posts.
Privacy:  if READER_PASSWORD is set, every data file is gzipped and AES-GCM encrypted;
          the page asks for the password once per device.

Output:   site/index.json      feeds + article list (no article bodies)
          site/c/YYYY-MM-DD.json   article bodies for that (UTC) day, loaded on demand
"""
import base64
import concurrent.futures as cf
import email
import email.policy
import gzip
import hashlib
import html
import imaplib
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

import feedparser
import nh3

ROOT = Path(__file__).parent
OPML = ROOT / "feeds.opml"
OUT = ROOT / "site"
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "30"))
MAX_PER_FEED = int(os.environ.get("MAX_PER_FEED", "50"))
MAX_CONTENT = 120_000                      # chars of cleaned HTML kept per article
PAGES_URL = os.environ.get("PAGES_URL", "").rstrip("/")
PASSWORD = os.environ.get("READER_PASSWORD", "")
GMAIL_USER = os.environ.get("GMAIL_USER", "")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
GMAIL_LABEL = os.environ.get("GMAIL_LABEL", "Reader")
UA = "MyReader/1.0 (personal RSS reader; +https://localbeatandy.github.io/reader/)"
FEED_ACCEPT = "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"
ITER = 200_000

ALLOWED_TAGS = {
    "a", "abbr", "b", "blockquote", "br", "code", "del", "em", "figcaption",
    "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "img", "li", "ol",
    "p", "pre", "s", "small", "strong", "sub", "sup", "table", "tbody", "td",
    "th", "thead", "tr", "u", "ul",
}
ALLOWED_ATTRS = {"a": {"href", "title"}, "img": {"src", "alt", "title"}}


# ---------------------------------------------------------------- encryption
def _key():
    if not PASSWORD:
        return None, None
    salt = hashlib.sha256(("reader-salt:" + os.environ.get("GITHUB_REPOSITORY", "local")).encode()).digest()[:16]
    key = hashlib.pbkdf2_hmac("sha256", PASSWORD.encode(), salt, ITER, 32)
    return key, salt


KEY, SALT = _key()


def dump(obj):
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
    if not KEY:
        return raw
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    iv = os.urandom(12)
    ct = AESGCM(KEY).encrypt(iv, gzip.compress(raw, 6), None)
    b64 = lambda b: base64.b64encode(b).decode()
    return json.dumps({"v": 1, "salt": b64(SALT), "iter": ITER, "iv": b64(iv), "data": b64(ct)}).encode()


def load(raw):
    obj = json.loads(raw)
    if isinstance(obj, dict) and "data" in obj and "iv" in obj:
        if not KEY:
            raise ValueError("previous site is encrypted but READER_PASSWORD is not set")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        pt = AESGCM(KEY).decrypt(base64.b64decode(obj["iv"]), base64.b64decode(obj["data"]), None)
        return json.loads(gzip.decompress(pt))
    return obj


# ---------------------------------------------------------------- helpers
_LAZY = re.compile(r"<img\b[^>]*>", re.I)


def unlazy(markup):
    """Many sites put the real photo in data-src (loaded on scroll) and a blank in src; use the real one."""
    def fix(m):
        tag = m.group(0)
        real = re.search(r"\sdata-(?:lazy-)?(?:src|original)=[\"']?(https?://[^\"'\s>]+)", tag, re.I)
        if not real:
            return tag
        tag = re.sub(r"\ssrc=(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", tag, flags=re.I)
        return tag[:4] + f' src="{real.group(1)}"' + tag[4:]
    return _LAZY.sub(fix, markup or "")


_IMGSRC = re.compile(r"<img\b[^>]*?\ssrc=[\"']?(https?://[^\"'\s>]+)", re.I)
_NOT_PHOTO = re.compile(r"(?:pixel|spacer|blank|1x1|tracking|feedburner|gravatar|emoji|/icons?/|logo|badge|\.gif(?:\?|$))", re.I)


def lead_image(entry, content):
    """The article's main picture, the way Feedly picks it: the feed's own media image, else the first real photo."""
    cands = []
    for key in ("media_content", "media_thumbnail"):
        for m in entry.get(key) or []:
            if m.get("url") and (m.get("medium") in (None, "image") and not str(m.get("type", "")).startswith(("video", "audio"))):
                cands.append(m["url"])
    for enc in entry.get("enclosures") or []:
        if str(enc.get("type", "")).startswith("image/") and enc.get("href"):
            cands.append(enc["href"])
    if entry.get("image", {}).get("href") if isinstance(entry.get("image"), dict) else False:
        cands.append(entry["image"]["href"])
    cands += [u for u in _IMGSRC.findall(content or "") if not re.search(r"(?:width|height)=[\"']?1\b", u)]
    for u in cands:
        u = html.unescape(u).strip()
        if u.startswith(("https://", "http://")) and len(u) < 600 and not _NOT_PHOTO.search(u):
            return u.replace("http://", "https://", 1)
    return ""


def clean_html(markup):
    markup = unlazy(markup)
    markup = re.sub(r"<img[^>]*\b(?:width|height)=[\"']?1[\"'\s/>][^>]*>", "", markup or "", flags=re.I)  # tracking pixels
    out = nh3.clean(markup, tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRS,
                    url_schemes={"http", "https", "mailto"}, link_rel="noopener noreferrer")
    return out[:MAX_CONTENT]


_YT = re.compile(r"(?:youtube(?:-nocookie)?\.com/(?:embed/|shorts/|live/|watch\?(?:[^\"'<>\s]*?&(?:amp;)?)?v=)|youtu\.be/)([A-Za-z0-9_-]{11})")


def video_ids(*texts, limit=3):
    """YouTube video ids found in an article's link or body (players and plain links), in order."""
    out = []
    for t in texts:
        for vid in _YT.findall(t or ""):
            if vid not in out:
                out.append(vid)
    return out[:limit]


def text_snippet(markup, n=260):
    t = re.sub(r"<(style|script)[^>]*>.*?</\1>", " ", markup or "", flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"\s+", " ", html.unescape(t)).strip()
    return t if len(t) <= n else t[: n - 1].rsplit(" ", 1)[0] + "…"


def uid(*parts):
    return hashlib.sha1("|".join(parts).encode("utf-8", "ignore")).hexdigest()[:16]


def http_get(url, timeout=25, accept="*/*", tries=3):
    """Fetch a URL. If the site says 'too many requests', wait as long as it asks and try again."""
    for attempt in range(tries):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < tries - 1:
                ra = str(e.headers.get("Retry-After") or "")
                time.sleep(min(int(ra) if ra.isdigit() else 15 * (attempt + 1), 90))
                continue
            raise


def read_opml(path):
    """Return a list of feed dicts. kind: rss | email | page."""
    feeds = []

    def walk(node, folder):
        for o in node.findall("outline"):
            kind = (o.get("type") or "rss").lower()
            name = (o.get("title") or o.get("text") or "").strip()
            base = {"title": name, "site": (o.get("htmlUrl") or "").strip(), "folder": folder or "Uncategorized"}
            if kind == "email" and o.get("match"):
                match = o.get("match").strip().lower()
                feeds.append({**base, "kind": "email", "url": "email:" + match,
                              "match": [m.strip() for m in match.split("|") if m.strip()]})
            elif o.get("xmlUrl"):
                url = o.get("xmlUrl").strip()
                f = {**base, "kind": "page" if kind == "page" else "rss", "url": url,
                     "title": name or url}
                if kind == "page":
                    f["pattern"] = o.get("linkPattern") or "/"
                feeds.append(f)
            else:
                walk(o, name if not folder else folder)

    root = ET.parse(path).getroot()
    body = root.find("body")
    walk(body if body is not None else root, None)
    seen, unique = set(), []
    for f in feeds:
        if f["url"] not in seen:
            seen.add(f["url"])
            unique.append(f)
    return unique


# ---------------------------------------------------------------- RSS / Atom
def entry_time(e):
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        t = e.get(key)
        if t:
            return int(datetime(*t[:6], tzinfo=timezone.utc).timestamp())
    return None


def fetch_rss(feed):
    try:
        raw = http_get(feed["url"], accept=FEED_ACCEPT)
    except urllib.error.HTTPError as exc:
        return [], {403: "the site refused (HTTP 403)", 404: "feed not found (HTTP 404)",
                    429: "the site says too many requests (HTTP 429)"}.get(exc.code, f"HTTP {exc.code}")
    except Exception as exc:
        return [], f"could not reach the site ({getattr(exc, 'reason', exc)})"
    parsed = feedparser.parse(raw)
    if parsed.bozo and not parsed.entries:
        head = raw[:300].decode("utf-8", "replace").lower()
        if "<html" in head or "<!doctype html" in head:
            return [], "the address returns a web page, not a feed (the feed probably moved)"
        return [], str(parsed.get("bozo_exception", "could not parse"))
    # feedparser's cleanup removes embedded YouTube players, so read the raw bodies once more just for video ids.
    raw_bodies = []
    if re.search(rb"youtu(?:\.be|be(?:-nocookie)?\.com)", raw):
        unclean = feedparser.parse(raw, sanitize_html=False).entries
        if len(unclean) == len(parsed.entries):
            raw_bodies = [" ".join([*(c.get("value", "") for c in x.get("content", [])),
                                    x.get("summary", ""), x.get("description", "")]) for x in unclean]
    now = int(time.time())
    items = []
    for n, e in enumerate(parsed.entries[:MAX_PER_FEED]):
        link = e.get("link") or ""
        if not link.startswith(("http://", "https://")):
            link = ""
        content = (e.content[0].get("value", "") if e.get("content") else "") \
            or e.get("summary", "") or e.get("description", "")
        items.append({
            "id": uid(e.get("id") or link or e.get("title", ""), feed["url"]),
            "feed": feed["url"],
            "title": html.unescape(e.get("title") or "(untitled)").strip(),
            "link": link,
            "author": (e.get("author") or "").strip(),
            "time": min(entry_time(e) or now, now),
            "snippet": text_snippet(content),
            "content": clean_html(content),
            "videos": video_ids(link, content, raw_bodies[n] if raw_bodies else ""),
            "image": lead_image(e, unlazy(content)),
        })
    if not feed["site"] and parsed.get("feed"):
        feed["site"] = parsed.feed.get("link", "")
    return items, None


# ---------------------------------------------------------------- web pages
class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self._href, self._text = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href, self._text = dict(attrs).get("href"), []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join("".join(self._text).split())))
            self._href = None


def fetch_page(feed):
    try:
        page = http_get(feed["url"]).decode("utf-8", "replace")
    except Exception as exc:
        return [], f"{type(exc).__name__}: {exc}"
    p = _Links()
    p.feed(page)
    best = {}
    pat = feed["pattern"]
    wanted = (lambda h: re.search(pat[3:], h)) if pat.startswith("re:") else (lambda h: pat in h)
    for href, text in p.links:
        if not href or not wanted(href):
            continue
        url = urllib.parse.urljoin(feed["url"], href).rstrip("?")
        if url.startswith("http") and len(text) > len(best.get(url, "")):
            best[url] = text
    if not best:
        return [], f"no links matching {feed['pattern']!r} found"
    now = int(time.time())
    items = [{"id": uid(url), "feed": feed["url"], "title": text or url.rsplit("/", 1)[-1],
              "link": url, "author": "", "time": now, "snippet": "", "content": "",
              "videos": video_ids(url)}
             for url, text in list(best.items())[:MAX_PER_FEED] if text]
    return items, None


# ---------------------------------------------------------------- Gmail
def _view_online_link(markup):
    for m in re.finditer(r'<a\b[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>', markup or "", re.S | re.I):
        label = re.sub(r"<[^>]+>", "", m.group(2)).lower()
        if re.search(r"view (it )?(in|on) (your |a )?(web )?browser|view online|read online|web version|view this (email|post) (in|on)", label):
            return html.unescape(m.group(1))
    return _post_link(markup)


def _post_link(markup):
    """No "view online" link: find the post's own web address (Substack, beehiiv and similar use /p/<slug>)."""
    hrefs = [html.unescape(h) for h in re.findall(r'href="(https?://[^"]+)"', markup or "", re.I)]
    # Substack's "Read in app" button: open.substack.com/pub/<name>/p/<slug>
    for h in hrefs:
        m = re.match(r"https://open\.substack\.com/pub/([\w-]+)/p/([\w-]+)", h)
        if m:
            return f"https://{m.group(1)}.substack.com/p/{m.group(2)}"
    # Substack's wrapped links carry the real address inside: substack.com/redirect/2/<base64 JSON>
    found = []
    for h in hrefs:
        m = re.match(r"https://substack\.com/redirect/2/([A-Za-z0-9_-]+)", h)
        if m:
            try:
                b = m.group(1)
                real = json.loads(base64.urlsafe_b64decode(b + "=" * (-len(b) % 4))).get("e", "")
                found.append(real)
            except Exception:
                pass
        else:
            found.append(h)
    counts = {}
    for h in found:
        m = re.match(r"(https://[^/?#]+/p/[\w-]+)(?:[?#]|$)", h)
        if m and not re.search(r"/p/(?:subscribe|account|settings)\b", m.group(1)):
            counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    return max(counts, key=counts.get) if counts else ""


def fetch_gmail(email_feeds, since_days):
    if not (GMAIL_USER and GMAIL_APP_PASSWORD):
        return [], {}, None
    items, senders = [], {}
    try:
        imap = imaplib.IMAP4_SSL("imap.gmail.com")
        imap.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        typ, _ = imap.select(f'"{GMAIL_LABEL}"', readonly=True)
        if typ != "OK":
            return [], {}, f'Gmail label "{GMAIL_LABEL}" not found'
        since = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%d-%b-%Y")
        _, data = imap.search(None, f"(SINCE {since})")
        ids = data[0].split()[-500:]
        for i in range(0, len(ids), 25):
            _, resp = imap.fetch(b",".join(ids[i:i + 25]), "(BODY.PEEK[])")
            for part in resp:
                if not isinstance(part, tuple):
                    continue
                msg = email.message_from_bytes(part[1], policy=email.policy.default)
                item = email_to_item(msg, email_feeds, senders)
                if item:
                    items.append(item)
        imap.logout()
    except Exception as exc:
        return items, senders, f"Gmail: {type(exc).__name__}: {exc}"
    return items, senders, None


def email_to_item(msg, email_feeds, senders):
    sender = str(msg.get("From", ""))
    name, addr = parseaddr(sender)
    hay = sender.lower()
    feed_url = next((f["url"] for f in email_feeds if any(m in hay for m in f["match"])), None)
    if not feed_url:  # not listed in feeds.opml: give the sender its own source
        feed_url = "email:" + addr.lower()
        senders[feed_url] = name or addr
    body = msg.get_body(preferencelist=("html", "plain"))
    content = ""
    if body is not None:
        try:
            content = body.get_content()
        except Exception:
            content = ""
        if body.get_content_type() == "text/plain":
            content = "".join(f"<p>{html.escape(p)}</p>" for p in re.split(r"\n\s*\n", content) if p.strip())
    try:
        when = int(parsedate_to_datetime(msg.get("Date")).timestamp())
    except Exception:
        when = int(time.time())
    return {
        "id": uid(str(msg.get("Message-ID") or (sender + str(msg.get("Subject")) + str(when)))),
        "feed": feed_url,
        "title": " ".join(str(msg.get("Subject") or "(no subject)").split()),
        "link": _view_online_link(content),
        "author": name,
        "time": min(when, int(time.time())),
        "snippet": text_snippet(content),
        "content": clean_html(content),
        "videos": video_ids(content),
    }


# ---------------------------------------------------------------- history
def previous_site():
    """Return (items with content, built time) from the currently published site."""
    if not PAGES_URL:
        return [], 0
    try:
        index = load(http_get(f"{PAGES_URL}/index.json"))
    except Exception as exc:
        print(f"note: no previous site loaded ({exc})")
        return [], 0
    items = index.get("items", [])
    days = sorted({day_of(i["time"]) for i in items})

    def get_day(d):
        try:
            return load(http_get(f"{PAGES_URL}/c/{d}.json"))
        except Exception:
            return {}

    with cf.ThreadPoolExecutor(8) as pool:
        bodies = {}
        for part in pool.map(get_day, days):
            bodies.update(part)
    for i in items:
        i["content"] = bodies.get(i["id"], "")
    global PREV_LISTEN
    PREV_LISTEN = index.get("listen")
    return items, index.get("built", 0)


PREV_LISTEN = None  # Listen later status from the last published site (the clean-up runs once a day)


# ---------------------------------------------------------------- duplicates
_TRACKING = re.compile(r"^(utm_|mc_|fbclid|gclid|ref$|ref_|cmpid|smid|source$)", re.I)


def _norm_link(url):
    if not url or "news.google.com" in url:
        return ""  # Google News links are redirects; match those by title instead
    u = urllib.parse.urlsplit(url)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(u.query) if not _TRACKING.match(k)]
    host = u.netloc.lower().removeprefix("www.")
    return f"{host}{u.path.rstrip('/')}?{urllib.parse.urlencode(sorted(q))}".rstrip("?")


def _norm_title(item):
    t = item.get("title", "")
    if "news.google.com" in item.get("feed", "") and " - " in t:
        t = t.rsplit(" - ", 1)[0]  # Google News appends " - Publisher"
    t = re.sub(r"[^a-z0-9 ]+", " ", t.lower())
    t = " ".join(t.split())
    return t if len(t) >= 24 else ""  # short titles ("Weekly update") are too generic to match on


def dedupe(items, feed_names):
    """Fold the same story from several sources into one item (the first one seen),
    keeping the fullest text and listing the other sources in 'also'."""
    items = sorted(items, key=lambda i: i["time"])
    by_link, by_title, kept = {}, {}, []
    for i in items:
        link, title = _norm_link(i.get("link")), _norm_title(i)
        twin = by_link.get(link) if link else None
        if twin is None and title:
            cand = by_title.get(title)
            # same headline from a different source within 3 days
            if cand and cand["feed"] != i["feed"] and abs(cand["time"] - i["time"]) <= 3 * 86400:
                twin = cand
        if twin is not None and twin is not i:
            if len(i.get("content") or "") > len(twin.get("content") or ""):
                twin["content"] = i["content"]
                twin["snippet"] = twin.get("snippet") or i.get("snippet", "")
            if not twin.get("link") or "news.google.com" in twin.get("link", ""):
                if i.get("link") and "news.google.com" not in i["link"]:
                    twin["link"] = i["link"]
            name = feed_names.get(i["feed"], "")
            also = twin.setdefault("also", [])
            if name and name != feed_names.get(twin["feed"]) and name not in also:
                also.append(name)
            continue
        i.pop("also", None)
        kept.append(i)
        if link:
            by_link[link] = i
        if title:
            by_title.setdefault(title, i)
    return kept


def day_of(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- main
def main():
    if os.environ.get("GITHUB_ACTIONS") and not PASSWORD:
        sys.exit("Stopping: the READER_PASSWORD secret is not set, and publishing without it "
                 "would put your newsletters on a public page. Add it under Settings → Secrets.")
    feeds = read_opml(OPML)
    kinds = {k: sum(f["kind"] == k for f in feeds) for k in ("rss", "email", "page")}
    print(f"{len(feeds)} sources: {kinds}")
    previous, prev_built = previous_site()
    errors, fresh = {}, []

    web = [f for f in feeds if f["kind"] in ("rss", "page")]
    by_host = {}
    for f in web:  # one request at a time to each site, a few seconds apart
        by_host.setdefault(urllib.parse.urlsplit(f["url"]).hostname, []).append(f)

    def run_host(group):
        out = []
        for i, f in enumerate(group):
            if i:
                time.sleep(3)
            out.append((f, *(fetch_rss(f) if f["kind"] == "rss" else fetch_page(f))))
        return out

    with cf.ThreadPoolExecutor(max_workers=12) as pool:
        for results in pool.map(run_host, by_host.values()):
            for f, items, err in results:
                if err:
                    errors[f["url"]] = err
                    print(f"  ✗ {f['title']}: {err}")
                fresh.extend(items)
    print(f"  ✓ {len(web) - len(errors)} of {len(web)} feeds and pages fetched")

    # Only look back a couple of days in Gmail once history exists.
    since = 3 if previous and time.time() - prev_built < 3 * 86400 else KEEP_DAYS
    mail, senders, mail_err = fetch_gmail([f for f in feeds if f["kind"] == "email"], since)
    fresh.extend(mail)
    if mail_err:
        print(f"  ✗ {mail_err}")
    elif GMAIL_USER:
        print(f"  ✓ {len(mail)} newsletters from Gmail label {GMAIL_LABEL!r}")

    urls = {f["url"] for f in feeds}
    keep = lambda i: i.get("feed") in urls or str(i.get("feed", "")).startswith("email:")
    merged = {i["id"]: i for i in previous if keep(i)}
    for i in fresh:
        old = merged.get(i["id"])
        if old:
            i["time"] = old["time"]                 # stable first-seen time
            if not i["content"] and old.get("content"):
                i["content"] = old["content"]
        merged[i["id"]] = i
    cutoff = time.time() - KEEP_DAYS * 86400
    names = {f["url"]: f["title"] for f in feeds}
    for i in merged.values():
        if i["feed"].startswith("email:") and i["feed"] not in names:
            names[i["feed"]] = i.get("author") or i["feed"][6:]
    before = len(merged)
    items = dedupe([i for i in merged.values() if i["time"] >= cutoff], names)
    items.sort(key=lambda i: i["time"], reverse=True)
    print(f"  ✓ folded {before - len(items)} duplicate or expired articles")

    # Newsletters from senders not listed in feeds.opml get their own source.
    names = dict(senders)
    known_prev = {}
    for i in previous:
        if i["feed"].startswith("email:") and i["feed"] not in urls:
            known_prev[i["feed"]] = i.get("author") or i["feed"][6:]
    for url in sorted({i["feed"] for i in items if i["feed"].startswith("email:") and i["feed"] not in urls}):
        feeds.append({"title": names.get(url) or known_prev.get(url) or url[6:], "url": url,
                      "site": "", "folder": "Newsletters", "kind": "email"})
    if mail_err:
        errors["gmail"] = mail_err
    for f in feeds:
        if f["kind"] == "email":
            f["error"] = mail_err or (None if GMAIL_USER else "Gmail is not connected yet (see README)")
        else:
            f["error"] = errors.get(f["url"])
        f.pop("match", None)
        f.pop("pattern", None)

    # Write the site.
    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "c").mkdir(parents=True)
    by_day = {}
    for i in items:
        by_day.setdefault(day_of(i["time"]), {})[i["id"]] = i.pop("content", "")
        if not i.get("videos"):
            i.pop("videos", None)
        if not i.get("image"):
            i.pop("image", None)
    for d, bodies in by_day.items():
        (OUT / "c" / f"{d}.json").write_bytes(dump(bodies))
    settings = {}
    if (ROOT / "settings.json").exists():
        settings = json.loads((ROOT / "settings.json").read_text())
    index = {"built": int(time.time()), "encrypted": bool(KEY), "feeds": feeds, "items": items,
             "readBefore": settings.get("read_before")}
    # "Fetch now" in the reader: a GitHub key that can only start this workflow. It is only ever
    # published inside the encrypted index, so it is unreadable without the reader password.
    token, repo = os.environ.get("DISPATCH_TOKEN", "").strip(), os.environ.get("GITHUB_REPOSITORY", "")
    if token and KEY and repo:
        index["dispatch"] = {"token": token, "repo": repo, "workflow": "build.yml", "ref": "main"}
    listen = ROOT / "listen_status.json"
    if listen.exists():
        try:
            index["listen"] = {**(PREV_LISTEN or {}), **json.loads(listen.read_text())}
        except ValueError:
            pass
    elif PREV_LISTEN:
        index["listen"] = PREV_LISTEN
    (OUT / "index.json").write_bytes(dump(index))
    shutil.copy(ROOT / "reader.html", OUT / "index.html")
    if (ROOT / "connect.html").exists():
        shutil.copy(ROOT / "connect.html", OUT / "connect.html")
    (OUT / ".nojekyll").write_text("")
    if not KEY:
        shutil.copy(OPML, OUT / "feeds.opml")
    print(f"{len(items)} articles from {len(feeds)} sources, {len(errors)} errors"
          f"{', encrypted' if KEY else ''} → {OUT}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())

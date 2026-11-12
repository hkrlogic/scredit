#!/usr/bin/env python3
"""One-page viewer for public Reddit images.

The browser asks for the username and password in APP_USERNAME and
APP_PASSWORD. Listings are read from legacy Reddit: a subreddit, or the
posts one user has submitted. Image files are downloaded through this
server so the page can display and save them.
"""

import base64
import html
import json
import os
import re
import secrets
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "8080"))
PAGE_SIZE = "25"
MAX_LISTING_BYTES = 2_000_000
MAX_IMAGE_BYTES = 15 * 1024 * 1024
STATIC_PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html")

# Image bytes are fetched only from these hosts. That keeps a crafted
# subreddit response from turning this server into an open proxy.
ALLOWED_IMAGE_HOSTS = {
    "i.redd.it",
    "i.imgur.com",
    "preview.redd.it",
    "external-preview.redd.it",
}
DIRECT_HOSTS = {"i.redd.it", "i.imgur.com"}
REDDIT_HOSTS = {"old.reddit.com", "www.reddit.com", "reddit.com"}
IMAGE_URL = re.compile(
    r"https://(?:i\.redd\.it|i\.imgur\.com|preview\.redd\.it|external-preview\.redd\.it)/[^\s\"'<>]+",
    re.IGNORECASE,
)
SUBREDDIT_NAME = re.compile(r"[A-Za-z0-9_]{2,21}")
# Reddit usernames are 3–20 characters and may include a hyphen.
USER_NAME = re.compile(r"[A-Za-z0-9_-]{3,20}")
AFTER_TOKEN = re.compile(r"t3_[a-z0-9]+")

# One listing at a time. The page waits 30 seconds between pages and stops
# near 200 pictures. This floor only keeps two clicks from leaving together.
# Nothing here is written to disk. listing_source only remembers which public
# Reddit address answered, and it disappears when the process stops.
listing_lock = threading.Lock()
last_listing_at = 0.0
listing_source = None

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


class ListingError(Exception):
    """A message that is safe to show on the page."""


class TryNext(Exception):
    """This Reddit endpoint refused the request. Try another public one."""


class NotFound(Exception):
    """The URL returned HTTP 404."""


class RateLimit(Exception):
    """Reddit asked us to wait before the next listing request."""

    def __init__(self, seconds):
        super().__init__("rate limit")
        self.seconds = seconds


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit("Set %s before starting." % name)
    return value


USERNAME = required_env("APP_USERNAME")
PASSWORD = required_env("APP_PASSWORD")


def secrets_equal(left, right):
    left_b = left.encode("utf-8")
    right_b = right.encode("utf-8")
    if len(left_b) != len(right_b):
        return False
    return secrets.compare_digest(left_b, right_b)


def normalize_subreddit(value):
    value = (value or "").strip()
    if value.lower().startswith("r/"):
        value = value[2:]
    if not SUBREDDIT_NAME.fullmatch(value):
        raise ListingError("Use a subreddit name such as pics.")
    return value


def normalize_username(value):
    value = (value or "").strip()
    lowered = value.lower()
    if lowered.startswith("/u/"):
        value = value[3:]
    elif lowered.startswith("u/"):
        value = value[2:]
    if not USER_NAME.fullmatch(value):
        raise ListingError("Use a username such as spez.")
    return value


def subreddit_label(value):
    """A subreddit name safe to show on a picture, or empty."""
    value = (value or "").strip()
    if value.lower().startswith("r/"):
        value = value[2:]
    if not SUBREDDIT_NAME.fullmatch(value):
        return ""
    return value


def username_label(value):
    """A Reddit username safe to show on a picture, or empty.

    Deleted accounts and unexpected text are left off the page.
    """
    value = (value or "").strip()
    lowered = value.lower()
    if lowered.startswith("/u/"):
        value = value[3:]
    elif lowered.startswith("u/"):
        value = value[2:]
    if not USER_NAME.fullmatch(value):
        return ""
    return value


def subreddits_for_post(post):
    """The subreddit a picture was posted in, plus a crosspost's original one."""
    found = []

    def add(raw):
        name = subreddit_label(raw)
        if name and name not in found:
            found.append(name)

    add(post.get("subreddit"))
    for parent in post.get("crosspost_parent_list") or []:
        if isinstance(parent, dict):
            add(parent.get("subreddit"))
    return found[:6]


def attach_credit(image, author, subreddits):
    if author:
        image["author"] = author
    if subreddits:
        image["subreddits"] = subreddits
    return image


def subreddit_from_entry(entry, atom):
    """Subreddit for one feed entry. The link is more reliable than the category.

    A profile post is categorized as u/name. That is the account, not the
    subreddit, so it is not used as a label.
    """
    link = entry.find(atom + "link")
    href = link.get("href") if link is not None else ""
    match = re.search(r"/r/([A-Za-z0-9_]{2,21})(?:/|$)", href or "")
    if match:
        return match.group(1)
    category = entry.find(atom + "category")
    term = category.get("term") if category is not None else ""
    if term.lower().startswith(("u/", "u_")):
        return ""
    return subreddit_label(term)


def normalize_after(value):
    value = (value or "").strip()
    if not value:
        return ""
    if not AFTER_TOKEN.fullmatch(value):
        raise ListingError("Could not load the next page.")
    return value


def approved_image_url(raw):
    """Return a canonical https URL, or None if this server must not fetch it."""
    if not raw:
        return None
    raw = html.unescape(raw).replace("&amp;", "&").rstrip(").,")
    parts = urllib.parse.urlsplit(raw)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in ALLOWED_IMAGE_HOSTS:
        return None
    if parts.port not in (None, 443) or parts.username or parts.password:
        return None
    return urllib.parse.urlunsplit(("https", host, parts.path, parts.query, ""))


def unique_urls(urls):
    seen = set()
    chosen = []
    for url in urls:
        path = urllib.parse.urlsplit(url).path
        if path in seen:
            continue
        seen.add(path)
        chosen.append(url)
    return chosen


def file_name_for(title, url, used):
    ext = os_ext(url)
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")[:50] or "image"
    name = slug + ext
    if name not in used:
        used.add(name)
        return name
    stem = slug
    number = 2
    while True:
        candidate = "%s-%d%s" % (stem, number, ext)
        if candidate not in used:
            used.add(candidate)
            return candidate
        number += 1


def os_ext(url):
    path = urllib.parse.urlsplit(url).path.lower()
    for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
        if path.endswith(ext):
            return ext
    return ".jpg"


def safe_download_name(name):
    name = os.path.basename(name or "").strip()
    name = re.sub(r"[^A-Za-z0-9._ -]", "", name).strip(". ")
    if not name:
        name = "image.jpg"
    return name[:120]


def image_urls_from_post(post):
    found = []
    if post.get("is_gallery"):
        meta = post.get("media_metadata") or {}
        order = [
            item.get("media_id")
            for item in (post.get("gallery_data") or {}).get("items") or []
        ]
        for media_id in order or list(meta):
            source = (meta.get(media_id) or {}).get("s") or {}
            found.append(source.get("u") or source.get("gif"))

    direct = post.get("url_overridden_by_dest") or post.get("url") or ""
    found.append(direct)

    if not any(approved_image_url(url) for url in found):
        for image in (post.get("preview") or {}).get("images") or []:
            found.append((image.get("source") or {}).get("url"))

    approved = []
    for raw in found:
        url = approved_image_url(raw)
        if url:
            approved.append(url)
    direct_urls = [
        url for url in approved
        if urllib.parse.urlsplit(url).hostname in DIRECT_HOSTS
    ]
    return unique_urls(direct_urls or approved)


def images_from_json(payload):
    data = payload.get("data") or {}
    images = []
    used = set()
    for child in data.get("children") or []:
        post = child.get("data") or {}
        title = post.get("title") or "image"
        group = post.get("name") or ""
        if not AFTER_TOKEN.fullmatch(group):
            group = ""
        for url in image_urls_from_post(post):
            image = {
                "src": url,
                "title": title,
                "name": file_name_for(title, url, used),
                "group": group,
            }
            attach_credit(image, username_label(post.get("author")), subreddits_for_post(post))
            images.append(image)
    after = data.get("after") or ""
    if after and not AFTER_TOKEN.fullmatch(after):
        after = ""
    return images[:200], after


def urls_from_html(text):
    found = []
    for raw in IMAGE_URL.findall(html.unescape(text or "")):
        url = approved_image_url(raw)
        if url:
            found.append(url)
    direct = [
        url for url in found
        if urllib.parse.urlsplit(url).hostname in DIRECT_HOSTS
    ]
    return unique_urls(direct or found)


def images_from_rss(body):
    root = ElementTree.fromstring(body)
    atom = "{http://www.w3.org/2005/Atom}"
    media = "{http://search.yahoo.com/mrss/}"
    images = []
    used = set()
    last_id = ""
    for entry in root.findall(atom + "entry"):
        title = entry.findtext(atom + "title") or "image"
        entry_id = entry.findtext(atom + "id") or ""
        marker = entry_id.find("t3_")
        group = ""
        if marker >= 0:
            token = entry_id[marker:].split("?")[0]
            if AFTER_TOKEN.fullmatch(token):
                last_id = token
                group = token
        subreddit = subreddit_from_entry(entry, atom)
        author_node = entry.find(atom + "author")
        author = username_label(author_node.findtext(atom + "name") if author_node is not None else "")
        urls = urls_from_html(entry.findtext(atom + "content") or "")
        if not urls:
            for tag in ("content", "thumbnail"):
                node = entry.find(media + tag)
                url = approved_image_url(node.get("url")) if node is not None else None
                if url:
                    urls = [url]
                    break
        for url in urls:
            image = {
                "src": url,
                "title": title,
                "name": file_name_for(title, url, used),
                "group": group,
            }
            attach_credit(image, author, [subreddit] if subreddit else [])
            images.append(image)
    return images[:200], last_id


class RedditRedirect(urllib.request.HTTPRedirectHandler):
    """Follow only Reddit hosts. A login wall means this endpoint will not work."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlsplit(newurl)
        host = (parts.hostname or "").lower()
        if host not in REDDIT_HOSTS or "/login" in parts.path:
            raise TryNext("Reddit did not return the listing.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class ImageRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if approved_image_url(newurl) is None:
            raise ListingError("Could not download that image.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def read_limited(response, limit):
    chunks = []
    total = 0
    while True:
        chunk = response.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ListingError("Reddit returned too much data.")
        chunks.append(chunk)
    return b"".join(chunks)


def open_url(url, headers, redirect_handler, limit):
    request = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(redirect_handler)
    try:
        with opener.open(request, timeout=20) as response:
            content_type = response.headers.get("Content-Type", "")
            body = read_limited(response, limit)
            return response.geturl(), content_type, body
    except TryNext:
        raise
    except urllib.error.HTTPError as error:
        if error.code == 429:
            raise RateLimit(wait_seconds(error.headers))
        if error.code == 404:
            raise NotFound()
        raise TryNext("Reddit returned %s." % error.code)
    except urllib.error.URLError:
        raise ListingError("Could not reach Reddit.")


def wait_seconds(headers):
    """How long Reddit said to pause. Cap it so a click cannot hang for minutes."""
    if headers is None:
        return 5
    for key in ("x-ratelimit-reset", "Retry-After"):
        raw = headers.get(key)
        if not raw:
            continue
        try:
            seconds = float(raw)
        except ValueError:
            continue
        if seconds > 0:
            return min(seconds, 45.0)
    return 5


def listing_headers():
    headers = dict(BROWSER_HEADERS)
    headers["Accept"] = "application/json,application/atom+xml;q=0.9,*/*;q=0.8"
    return headers


def query_string(after, include_raw):
    query = {"limit": PAGE_SIZE}
    if include_raw:
        query["raw_json"] = "1"
    if after:
        query["after"] = after
    return urllib.parse.urlencode(query)


def load_json(url, missing, refused):
    try:
        final_url, content_type, body = open_url(
            url, listing_headers(), RedditRedirect(), MAX_LISTING_BYTES
        )
    except NotFound:
        raise ListingError(missing)
    if "/login" in final_url or "json" not in content_type.lower():
        raise TryNext("Reddit did not return a listing.")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise TryNext("Reddit did not return a listing.")
    if isinstance(payload, dict) and payload.get("error"):
        if payload.get("error") in (401, 403):
            raise TryNext("Reddit refused the listing.")
        raise ListingError(payload.get("message") or refused)
    return images_from_json(payload)


def load_rss(url, missing):
    headers = listing_headers()
    headers["Accept"] = "application/atom+xml,application/xml,text/xml"
    try:
        final_url, content_type, body = open_url(
            url, headers, RedditRedirect(), MAX_LISTING_BYTES
        )
    except NotFound:
        raise ListingError(missing)
    if "/login" in final_url or "xml" not in content_type.lower():
        raise TryNext("Reddit did not return a feed.")
    try:
        return images_from_rss(body)
    except ElementTree.ParseError:
        raise TryNext("Reddit did not return a feed.")


def load_respecting_limit(load):
    """Call Reddit once. If it says to wait, pause and try that same call again."""
    try:
        return load()
    except RateLimit as limited:
        time.sleep(limited.seconds + 0.5)
        try:
            return load()
        except RateLimit:
            raise ListingError("Reddit is limiting requests. Wait a minute, then try again.")


def fetch_listing(name, after, kind="subreddit"):
    """Read one page of images for a subreddit or a user's posts.

    The source that answered last is tried first, then the other public
    source. A user search reads submitted
    posts only, which is where their pictures are. The result is not stored.
    """
    global last_listing_at, listing_source
    after = normalize_after(after)
    if kind == "user":
        name = normalize_username(name)
        missing = "That user was not found."
        refused = "Reddit refused that user."
        failed = "Could not load images from that user."
        quoted = urllib.parse.quote(name)
        json_url = "https://old.reddit.com/user/%s/submitted/.json?%s"
        rss_url = "https://www.reddit.com/user/%s/submitted/.rss?%s"
    elif kind == "subreddit":
        name = normalize_subreddit(name)
        missing = "That subreddit was not found."
        refused = "Reddit refused that subreddit."
        failed = "Could not load images from that subreddit."
        quoted = urllib.parse.quote(name)
        json_url = "https://old.reddit.com/r/%s/.json?%s"
        rss_url = "https://www.reddit.com/r/%s/.rss?%s"
    else:
        raise ListingError("Search a subreddit or a user.")

    json_query = query_string(after, True)
    rss_query = query_string(after, False)
    old_json = lambda: load_json(json_url % (quoted, json_query), missing, refused)
    rss = lambda: load_rss(rss_url % (quoted, rss_query), missing)
    # The source that worked last is tried first. If that source refuses this
    # target, the other public source is still tried. A user feed and a
    # subreddit feed do not always answer on the same address.
    if listing_source == "rss":
        sources = (("rss", rss), ("old-json", old_json))
    else:
        sources = (("old-json", old_json), ("rss", rss))

    with listing_lock:
        wait = 1.1 - (time.time() - last_listing_at)
        if wait > 0:
            time.sleep(wait)
        try:
            last_error = failed
            for source_name, load in sources:
                try:
                    images, next_after = load_respecting_limit(load)
                    listing_source = source_name
                    return {"images": images, "after": next_after}
                except TryNext as error:
                    last_error = str(error)
                    continue
            raise ListingError(last_error)
        finally:
            last_listing_at = time.time()


def full_size_url(url):
    """preview.redd.it serves a small copy. The same file on i.redd.it is full size."""
    parts = urllib.parse.urlsplit(url)
    if parts.hostname not in {"preview.redd.it", "external-preview.redd.it"}:
        return None
    return urllib.parse.urlunsplit(("https", "i.redd.it", parts.path, "", ""))


def read_image(url):
    headers = dict(BROWSER_HEADERS)
    headers["Accept"] = "image/avif,image/webp,image/*,*/*;q=0.8"
    headers["Referer"] = "https://old.reddit.com/"
    try:
        final_url, content_type, body = open_url(
            url, headers, ImageRedirect(), MAX_IMAGE_BYTES
        )
    except NotFound:
        raise TryNext("missing image")
    if approved_image_url(final_url) is None:
        raise ListingError("Could not download that image.")
    mime = content_type.split(";")[0].strip().lower()
    if not mime.startswith("image/") or "svg" in mime:
        raise TryNext("not an image")
    return mime, body


def fetch_image(url):
    clean = approved_image_url(url)
    if clean is None:
        raise ListingError("That image address is not allowed.")
    candidates = []
    bigger = full_size_url(clean)
    if bigger and bigger != clean:
        candidates.append(bigger)
    candidates.append(clean)
    for candidate in candidates:
        try:
            return read_image(candidate)
        except (TryNext, RateLimit, ListingError):
            continue
    raise ListingError("Could not download that image.")


class Handler(BaseHTTPRequestHandler):
    server_version = "subreddit-images"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Path only. The Authorization header is never written here.
        path = urllib.parse.urlsplit(self.path).path
        sys.stdout.write("%s %s\n" % (self.command, path))

    def do_GET(self):
        self._sent = False
        try:
            self.handle_get()
        except (BrokenPipeError, ConnectionResetError):
            return
        except ListingError as error:
            if not self._sent:
                self.send_json(400, {"error": str(error)})
        except Exception:
            traceback.print_exc()
            if not self._sent:
                self.send_json(500, {"error": "Something went wrong. Try again."})

    def handle_get(self):
        if not self.authorized():
            self.send_unauthorized()
            return

        path = urllib.parse.urlsplit(self.path)
        if path.path in ("/", "/index.html"):
            self.send_page()
            return
        if path.path == "/api/list":
            params = urllib.parse.parse_qs(path.query)
            sub = (params.get("sub") or [""])[0].strip()
            user = (params.get("user") or [""])[0].strip()
            after = (params.get("after") or [""])[0]
            if sub and user:
                raise ListingError("Search a subreddit or a user, not both.")
            if user:
                self.send_json(200, fetch_listing(user, after, "user"))
            else:
                self.send_json(200, fetch_listing(sub, after, "subreddit"))
            return
        if path.path in ("/img", "/save"):
            params = urllib.parse.parse_qs(path.query)
            src = (params.get("src") or [""])[0]
            mime, body = fetch_image(src)
            extra = {}
            if path.path == "/save":
                name = safe_download_name((params.get("name") or [""])[0])
                extra["Content-Disposition"] = 'attachment; filename="%s"' % name
                # A generic type asks the browser to offer a save prompt
                # instead of showing the picture in the page.
                mime = "application/octet-stream"
            self.send_bytes(200, mime, body, extra)
            return
        self.send_json(404, {"error": "Not found."})

    def authorized(self):
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return False
        username, separator, password = decoded.partition(":")
        if not separator:
            return False
        return secrets_equal(username, USERNAME) and secrets_equal(password, PASSWORD)

    def send_unauthorized(self):
        body = b"Sign in required."
        self._sent = True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Reddit images"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def send_page(self):
        with open(STATIC_PAGE, "rb") as handle:
            body = handle.read()
        self.send_bytes(200, "text/html; charset=utf-8", body)

    def send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_bytes(status, "application/json; charset=utf-8", body)

    def send_bytes(self, status, content_type, body, extra=None):
        self._sent = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # The browser is told not to keep the page or the pictures.
        self.send_header("Cache-Control", "no-store")
        if extra:
            for key, value in extra.items():
                self.send_header(key, value)
        self.send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def send_security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self'; style-src 'unsafe-inline'; "
            "script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'self'",
        )


def main():
    if not os.path.isfile(STATIC_PAGE):
        sys.exit("Missing %s" % STATIC_PAGE)
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    print("Reddit images listening on %s:%s" % (HOST, PORT))
    httpd.serve_forever()


if __name__ == "__main__":
    main()

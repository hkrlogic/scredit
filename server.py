#!/usr/bin/env python3
"""One-page viewer for Reddit images.

The browser asks for the username and password in APP_USERNAME and
APP_PASSWORD. Listings are read after someone signs in to Reddit on this
page. The Reddit session stays on the server. Image files are downloaded
through this server so the page can display and save them.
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
REDDIT_HOSTS = {"old.reddit.com", "www.reddit.com", "reddit.com", "oauth.reddit.com"}
IMAGE_URL = re.compile(
    r"https://(?:i\.redd\.it|i\.imgur\.com|preview\.redd\.it|external-preview\.redd\.it)/[^\s\"'<>]+",
    re.IGNORECASE,
)
SUBREDDIT_NAME = re.compile(r"[A-Za-z0-9_]{2,21}")
# Reddit usernames are 3–20 characters and may include a hyphen.
USER_NAME = re.compile(r"[A-Za-z0-9_-]{3,20}")
AFTER_TOKEN = re.compile(r"t3_[a-z0-9]+")
# A subreddit listing page continues with the subreddit's full name, not a post id.
SUBREDDIT_FULLNAME = re.compile(r"t5_[a-z0-9]{1,16}")
MAX_SUBSCRIPTION_PAGES = 30
MAX_SUBSCRIPTION_TITLE = 140

# One listing at a time. Five seconds between Reddit calls is what keeps a
# second search from being refused. The page asks immediately; the wait is
# here. The account token stays in memory. Nothing here is written to disk.
LISTING_GAP = 5.0
listing_lock = threading.Lock()
last_listing_at = 0.0
# Stops two subscription walks at once. Image listings use listing_lock
# and can start between subscription pages.
subscription_load_lock = threading.Lock()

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


class AuthRejected(Exception):
    """Reddit refused the account token or session cookie."""


class SignedOut(ListingError):
    """The saved Reddit sign-in was rejected and has been cleared."""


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
    """Follow only Reddit hosts. A login wall means the account session was refused."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlsplit(newurl)
        host = (parts.hostname or "").lower()
        if "/login" in parts.path:
            raise AuthRejected()
        if host not in REDDIT_HOSTS:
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
        if error.code == 401:
            error.close()
            raise AuthRejected()
        if error.code == 429:
            raise RateLimit(wait_seconds(error.headers))
        if error.code == 404:
            error.close()
            raise NotFound()
        if error.code == 403:
            content_type = ""
            if error.headers is not None:
                content_type = error.headers.get("Content-Type", "")
            error.close()
            # A JSON refusal is a private or missing listing. An HTML 403 is
            # the block page Reddit shows when the sign-in is not accepted.
            if "json" not in content_type.lower():
                raise AuthRejected()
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


def load_listing_payload(url, missing, refused, headers=None):
    """The JSON object for one Reddit listing. Callers decide what to keep."""
    try:
        final_url, content_type, body = open_url(
            url, headers or listing_headers(), RedditRedirect(), MAX_LISTING_BYTES
        )
    except NotFound:
        raise ListingError(missing)
    if "/login" in final_url:
        raise AuthRejected()
    if "json" not in content_type.lower():
        raise TryNext("Reddit did not return a listing.")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise TryNext("Reddit did not return a listing.")
    if isinstance(payload, dict) and payload.get("error"):
        if payload.get("error") == 401:
            raise AuthRejected()
        if payload.get("error") == 403:
            raise ListingError(refused)
        raise ListingError(payload.get("message") or refused)
    return payload


def load_json(url, missing, refused, headers=None):
    return images_from_json(load_listing_payload(url, missing, refused, headers))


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


# A script app in the environment is optional. The page sign-in is the
# normal way in. The session cookie is a password for that Reddit account:
# it is kept on this server, sent only to Reddit, and never logged.
OAUTH_ENV = (
    "REDDIT_CLIENT_ID",
    "REDDIT_CLIENT_SECRET",
    "REDDIT_USERNAME",
    "REDDIT_PASSWORD",
)
TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
SESSION_FILE = os.path.join(DATA_DIR, "reddit-session")
# ASCII only, so a pasted cookie cannot add another header or another cookie.
SESSION_VALUE = re.compile(r"[A-Za-z0-9._~+/=,%-]{20,4096}")
# One token for the page's sign-in and sign-out posts. It is not the Reddit cookie.
APP_CSRF = secrets.token_urlsafe(32)
LOGIN_LIMIT = 8
LOGIN_WINDOW = 60.0


def env_value(name):
    return os.environ.get(name, "").strip()


def header_safe(value, label):
    """Reject values that could break out of an HTTP header."""
    if not value or any(char in value for char in "\r\n"):
        raise ListingError("%s is not usable." % label)
    return value


def normalize_session(raw):
    """The reddit_session cookie value, with a pasted name prefix removed."""
    raw = (raw or "").strip().strip('"').strip("'")
    if raw.lower().startswith("reddit_session="):
        raw = raw.split("=", 1)[1].strip()
    raw = raw.rstrip(";")
    if not SESSION_VALUE.fullmatch(raw):
        raise ListingError(
            "Paste only the reddit_session cookie value from a browser "
            "where you are signed in to Reddit."
        )
    return raw


class AccountStore:
    """The Reddit sign-in for this server.

    The cookie lives in memory and, when the disk allows it, in a private
    file so a restart keeps the sign-in. The browser never stores it.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._session = ""
        self._attempts = []
        self._load()

    def signed_in(self):
        with self._lock:
            return bool(self._session)

    def session(self):
        with self._lock:
            if not self._session:
                raise ListingError("Sign in to Reddit to load images.")
            return self._session

    def allow_attempt(self):
        """Stop a burst of sign-in posts. The cookie is not recorded here."""
        now = time.time()
        with self._lock:
            self._attempts = [stamp for stamp in self._attempts if now - stamp < LOGIN_WINDOW]
            if len(self._attempts) >= LOGIN_LIMIT:
                return False
            self._attempts.append(now)
            return True

    def sign_in(self, raw):
        value = normalize_session(raw)
        with self._lock:
            self._session = value
            saved = self._write(value)
        # A new cookie may be a different account. Drop the old name list.
        subscription_cache.clear()
        return saved

    def sign_out(self):
        with self._lock:
            self._session = ""
            self._erase()
        subscription_cache.clear()

    def _load(self):
        try:
            with open(SESSION_FILE, "r", encoding="utf-8") as handle:
                raw = handle.read()
        except OSError:
            return
        try:
            self._session = normalize_session(raw)
        except ListingError:
            self._session = ""

    def _write(self, value):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            os.chmod(DATA_DIR, 0o700)
            temporary = SESSION_FILE + ".tmp"
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(descriptor, value.encode("utf-8"))
            finally:
                os.close(descriptor)
            os.chmod(temporary, 0o600)
            os.replace(temporary, SESSION_FILE)
            return True
        except OSError:
            return False

    def _erase(self):
        try:
            os.remove(SESSION_FILE)
        except OSError:
            return


account = AccountStore()


def reddit_auth_mode():
    """Which sign-in to use: a script app, or the account signed in on the page."""
    present = [name for name in OAUTH_ENV if env_value(name)]
    if len(present) == len(OAUTH_ENV):
        return "oauth"
    if account.signed_in():
        return "session"
    if present:
        missing = [name for name in OAUTH_ENV if name not in present]
        raise ListingError(
            "The Reddit script app settings are incomplete. Also set %s, "
            "or remove them and sign in on the page."
            % ", ".join(missing)
        )
    raise ListingError("Sign in to Reddit to load images.")


def oauth_user_agent():
    """The API user agent Reddit asks apps to send. This is not a browser."""
    username = env_value("REDDIT_USERNAME")
    if not USER_NAME.fullmatch(username):
        username = "unknown"
    return "server:scredit:1.0 (by /u/%s)" % username


class RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """The token request must not follow a redirect to a login page."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ListingError("Reddit did not accept the account sign-in.")


def request_access_token():
    """Exchange the script app password for a short-lived read token.

    The password is posted only to Reddit's token address. Two-factor
    accounts should use the sign-in form on the page.
    """
    client_id = header_safe(env_value("REDDIT_CLIENT_ID"), "REDDIT_CLIENT_ID")
    client_secret = header_safe(env_value("REDDIT_CLIENT_SECRET"), "REDDIT_CLIENT_SECRET")
    username = header_safe(env_value("REDDIT_USERNAME"), "REDDIT_USERNAME")
    password = header_safe(env_value("REDDIT_PASSWORD"), "REDDIT_PASSWORD")
    basic = base64.b64encode(("%s:%s" % (client_id, client_secret)).encode("utf-8")).decode("ascii")
    form = urllib.parse.urlencode({
        "grant_type": "password",
        "username": username,
        "password": password,
        # read lists posts. mysubreddits lists this account's communities.
        # The token cannot post or vote. It is kept in memory only, so a
        # restart is what drops an older token that lacked mysubreddits.
        "scope": "read mysubreddits",
    }).encode("utf-8")
    headers = {
        "Authorization": "Basic " + basic,
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": oauth_user_agent(),
    }
    request = urllib.request.Request(TOKEN_URL, data=form, headers=headers, method="POST")
    opener = urllib.request.build_opener(RefuseRedirect())
    try:
        try:
            with opener.open(request, timeout=20) as response:
                body = read_limited(response, 400_000)
        except urllib.error.HTTPError as error:
            try:
                body = read_limited(error, 400_000)
            finally:
                error.close()
    except ListingError:
        # A block page is large, and a redirect never includes a token.
        raise ListingError("Reddit did not accept the account sign-in.")
    except urllib.error.URLError:
        raise ListingError("Could not reach Reddit to sign in.")
    return token_from_body(body)


def token_from_body(body):
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ListingError("Reddit did not accept the account sign-in.")
    if not isinstance(payload, dict):
        raise ListingError("Reddit did not accept the account sign-in.")
    token = payload.get("access_token")
    if isinstance(token, str) and token and not any(char in token for char in "\r\n "):
        try:
            lifetime = float(payload.get("expires_in") or 3600)
        except (TypeError, ValueError):
            lifetime = 3600
        return token, lifetime
    error = payload.get("error")
    if error == "invalid_grant":
        raise ListingError(
            "Reddit rejected that username or password. An account with "
            "two-factor authentication should use the sign-in form on the page."
        )
    if error == "invalid_client":
        raise ListingError("Reddit rejected the script app id or secret.")
    if error == "unauthorized_client":
        raise ListingError(
            "Only a Reddit script app can sign in with a password. Use the sign-in form on the page."
        )
    raise ListingError("Reddit did not accept the account sign-in.")


class TokenCache:
    """One OAuth token for this process. It is dropped on exit."""

    def __init__(self):
        self._lock = threading.Lock()
        self._token = ""
        self._expires_at = 0.0

    def invalidate(self):
        with self._lock:
            self._token = ""
            self._expires_at = 0.0

    def bearer(self):
        with self._lock:
            if self._token and time.time() < self._expires_at:
                return self._token
            token, lifetime = request_access_token()
            # Refresh a minute early so a listing does not start on a dead token.
            self._token = token
            self._expires_at = time.time() + max(lifetime - 60, 30)
            return self._token


token_cache = TokenCache()


def reddit_listing_headers(mode):
    """Headers for one signed-in listing request. No cookie is sent to the API."""
    if mode == "oauth":
        return {
            "User-Agent": oauth_user_agent(),
            "Accept": "application/json",
            "Authorization": "Bearer " + token_cache.bearer(),
        }
    if mode == "session":
        headers = dict(BROWSER_HEADERS)
        headers["Accept"] = "application/json"
        headers["Cookie"] = "reddit_session=" + account.session()
        return headers
    raise ListingError("Reddit account is not configured.")


def listing_url(mode, kind, quoted, after):
    query = query_string(after, True)
    if mode == "oauth" and kind == "user":
        return "https://oauth.reddit.com/user/%s/submitted?%s" % (quoted, query)
    if mode == "oauth" and kind == "subreddit":
        return "https://oauth.reddit.com/r/%s/hot?%s" % (quoted, query)
    if mode == "session" and kind == "user":
        return "https://old.reddit.com/user/%s/submitted/.json?%s" % (quoted, query)
    if mode == "session" and kind == "subreddit":
        return "https://old.reddit.com/r/%s/.json?%s" % (quoted, query)
    raise ListingError("Search a subreddit or a user.")


def signed_out_message(mode):
    if mode == "session":
        return "Reddit rejected that sign-in. Sign in again."
    return (
        "Reddit rejected the account sign-in. Check the script app "
        "username and password, then restart the app."
    )


def call_listing(load):
    """Run one Reddit listing, LISTING_GAP seconds after the previous one.

    The wait happens before the lock is taken, so an image search can start
    between subscription pages. The lock covers the call, so two listings
    are never in flight together.
    """
    global last_listing_at
    while True:
        with listing_lock:
            wait = LISTING_GAP - (time.time() - last_listing_at)
            if wait <= 0:
                try:
                    return load()
                finally:
                    last_listing_at = time.time()
        time.sleep(wait)


def fetch_listing(name, after, kind="subreddit"):
    """Read one page of images for a subreddit or a user's posts.

    The request is signed in as the configured Reddit account. A user
    search reads submitted posts only, which is where their pictures are.
    The result is not stored.
    """
    mode = reddit_auth_mode()
    after = normalize_after(after)
    if kind == "user":
        name = normalize_username(name)
        missing = "That user was not found."
        refused = "Reddit refused that user."
        failed = "Could not load images from that user."
    elif kind == "subreddit":
        name = normalize_subreddit(name)
        missing = "That subreddit was not found."
        refused = "Reddit refused that subreddit."
        failed = "Could not load images from that subreddit."
    else:
        raise ListingError("Search a subreddit or a user.")

    url = listing_url(mode, kind, urllib.parse.quote(name), after)

    def load():
        return load_json(url, missing, refused, reddit_listing_headers(mode))

    try:
        images, next_after = call_listing(lambda: load_respecting_limit(load))
    except AuthRejected:
        if mode == "oauth":
            # The hour-long token may have expired between the check and the call.
            token_cache.invalidate()
            try:
                images, next_after = call_listing(lambda: load_respecting_limit(load))
            except AuthRejected:
                raise ListingError(signed_out_message(mode))
        else:
            account.sign_out()
            raise SignedOut(signed_out_message(mode))
    except TryNext as error:
        raise ListingError(str(error) or failed)
    return {"images": images, "after": next_after}


def plain_text(value, limit):
    """One line of Reddit text, capped so a listing cannot flood the page."""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip()


def subscription_url(mode, after):
    """One page of communities the signed-in account subscribes to."""
    query = {"limit": "100", "raw_json": "1"}
    if after:
        query["after"] = after
    encoded = urllib.parse.urlencode(query)
    if mode == "oauth":
        return "https://oauth.reddit.com/subreddits/mine/subscriber?" + encoded
    return "https://old.reddit.com/subreddits/mine/subscriber.json?" + encoded


def rows_from_subscriptions(payload):
    """Subreddit names from one page of the account's subscriptions.

    Followed user profiles appear here as u_name. Those are accounts, not
    communities, so they are left out. A cursor that is not a subreddit id
    is dropped instead of being sent back to Reddit.
    """
    if not isinstance(payload, dict):
        raise ListingError("Reddit did not return subscribed subreddits.")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ListingError("Reddit did not return subscribed subreddits.")
    children = data.get("children") or []
    if not isinstance(children, list):
        raise ListingError("Reddit did not return subscribed subreddits.")
    rows = []
    for child in children:
        if not isinstance(child, dict):
            continue
        item = child.get("data")
        if not isinstance(item, dict):
            continue
        name = item.get("display_name")
        if not isinstance(name, str) or name.startswith("u_"):
            continue
        if not SUBREDDIT_NAME.fullmatch(name):
            continue
        # bool is an int in Python. A flag must not become a member count.
        subscribers = item.get("subscribers")
        if isinstance(subscribers, bool) or not isinstance(subscribers, int) or subscribers < 0:
            subscribers = None
        rows.append({
            "name": name,
            "title": plain_text(item.get("title"), MAX_SUBSCRIPTION_TITLE),
            "subscribers": subscribers,
            "over18": item.get("over18") is True,
        })
    # An empty cursor is the end of the list. A cursor that is not a
    # subreddit id is dropped, and the caller marks the list as cut off.
    raw_after = data.get("after")
    if raw_after in (None, ""):
        return rows, "", False
    if not isinstance(raw_after, str) or not SUBREDDIT_FULLNAME.fullmatch(raw_after):
        return rows, "", True
    return rows, raw_after, False


class SubscriptionCache:
    """The signed-in account's communities, kept until sign-out.

    A generation stops a walk that started before sign-out from storing
    that account's names for the next one.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._generation = 0
        self._ready = False
        self._payload = None

    def generation(self):
        with self._lock:
            return self._generation

    def get(self):
        with self._lock:
            if not self._ready:
                return None
            return self._payload

    def store(self, generation, payload):
        with self._lock:
            if generation != self._generation:
                return False
            self._payload = payload
            self._ready = True
            return True

    def clear(self):
        with self._lock:
            self._generation += 1
            self._ready = False
            self._payload = None


subscription_cache = SubscriptionCache()


def walk_subscriptions():
    """Read every subscription page. Each page is one paced listing call."""
    mode = reddit_auth_mode()
    collected = []
    seen = set()
    after = ""
    truncated = False
    auth_retried = False
    missing = "Could not load subscribed subreddits."
    refused = "Reddit refused the subscribed subreddits."

    def read_page(url):
        def load():
            return load_listing_payload(url, missing, refused, reddit_listing_headers(mode))
        return call_listing(lambda: load_respecting_limit(load))

    for _page in range(MAX_SUBSCRIPTION_PAGES):
        url = subscription_url(mode, after)
        try:
            payload = read_page(url)
        except AuthRejected:
            if mode == "oauth" and not auth_retried:
                # The hour-long token may have expired between pages.
                token_cache.invalidate()
                auth_retried = True
                try:
                    payload = read_page(url)
                except AuthRejected:
                    raise ListingError(signed_out_message(mode))
            elif mode == "oauth":
                raise ListingError(signed_out_message(mode))
            else:
                account.sign_out()
                raise SignedOut(signed_out_message(mode))
        except TryNext as error:
            detail = str(error)
            if "403" in detail:
                raise ListingError(refused)
            raise ListingError(detail or missing)
        rows, after, dropped = rows_from_subscriptions(payload)
        for row in rows:
            key = row["name"].casefold()
            if key in seen:
                continue
            seen.add(key)
            collected.append(row)
        if dropped or not after:
            truncated = dropped
            break
    else:
        # The cap was reached and Reddit still had another page.
        truncated = True

    collected.sort(key=lambda row: row["name"].casefold())
    return {"subreddits": collected, "truncated": truncated}


def fetch_subscriptions():
    """Every community the signed-in account subscribes to.

    Reddit returns at most 100 names per call. The list is remembered in
    memory until sign-out, so a reload does not walk Reddit again.
    """
    cached = subscription_cache.get()
    if cached is not None:
        return cached
    with subscription_load_lock:
        cached = subscription_cache.get()
        if cached is not None:
            return cached
        generation = subscription_cache.generation()
        payload = walk_subscriptions()
        subscription_cache.store(generation, payload)
        return payload


def full_size_url(url):
    """preview.redd.it serves a small copy. The same file on i.redd.it is full size."""
    parts = urllib.parse.urlsplit(url)
    if parts.hostname not in {"preview.redd.it", "external-preview.redd.it"}:
        return None
    return urllib.parse.urlunsplit(("https", "i.redd.it", parts.path, "", ""))


def session_cookie_for_images():
    """Send the browser session only when that is the configured sign-in."""
    try:
        if reddit_auth_mode() != "session":
            return ""
        return account.session()
    except ListingError:
        return ""


def image_headers(url):
    headers = dict(BROWSER_HEADERS)
    headers["Accept"] = "image/avif,image/webp,image/*,*/*;q=0.8"
    headers["Referer"] = "https://old.reddit.com/"
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    # The session cookie stays on Reddit's own image hosts. Imgur never gets it.
    if host.endswith(".redd.it") or host == "reddit.com" or host.endswith(".reddit.com"):
        cookie = session_cookie_for_images()
        if cookie:
            headers["Cookie"] = "reddit_session=" + cookie
    return headers


def read_image(url):
    headers = image_headers(url)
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
        except (TryNext, RateLimit, ListingError, AuthRejected):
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
        self._dispatch(self.handle_get)

    def do_POST(self):
        self._dispatch(self.handle_post)

    def _dispatch(self, handle):
        self._sent = False
        try:
            handle()
        except (BrokenPipeError, ConnectionResetError):
            return
        except SignedOut as error:
            if not self._sent:
                self.send_json(400, {"error": str(error), "signedIn": False})
        except ListingError as error:
            if not self._sent:
                self.send_json(400, {"error": str(error)})
        except AuthRejected:
            if not self._sent:
                self.send_json(400, {"error": "Reddit rejected the account sign-in."})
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
        if path.path == "/api/account":
            # The token lets the page post a sign-in. It is not the Reddit cookie.
            self.send_json(200, {"signedIn": account.signed_in(), "csrf": APP_CSRF})
            return
        if path.path == "/api/subscriptions":
            self.send_json(200, fetch_subscriptions())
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

    def handle_post(self):
        if not self.authorized():
            self.send_unauthorized()
            return
        if not self.origin_ok():
            self.send_json(400, {"error": "Reload the page and try again."})
            return
        payload = self.read_json()
        if not csrf_ok(payload.get("csrf")):
            self.send_json(400, {"error": "Reload the page and try again."})
            return
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/account/login":
            if not account.allow_attempt():
                self.send_json(429, {"error": "Too many sign-in attempts. Wait a minute."})
                return
            saved = account.sign_in(payload.get("session") or "")
            self.send_json(200, {"signedIn": True, "saved": saved})
            return
        if path == "/api/account/logout":
            account.sign_out()
            self.send_json(200, {"signedIn": False})
            return
        self.send_json(404, {"error": "Not found."})

    def origin_ok(self):
        """A sign-in post must come from this page, not another site."""
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        if not origin or not host:
            return False
        return urllib.parse.urlsplit(origin).netloc == host

    def read_json(self):
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise ListingError("Reload the page and try again.")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ListingError("Reload the page and try again.")
        if length < 2 or length > 8192:
            raise ListingError("That sign-in was not accepted.")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ListingError("That sign-in was not accepted.")
        if not isinstance(payload, dict):
            raise ListingError("That sign-in was not accepted.")
        return payload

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


def csrf_ok(token):
    if not isinstance(token, str) or len(token) != len(APP_CSRF):
        return False
    return secrets.compare_digest(token, APP_CSRF)


def auth_summary():
    """A startup line that names the sign-in method and never the secret."""
    try:
        mode = reddit_auth_mode()
    except ListingError:
        return "signed out"
    if mode == "oauth":
        return "script app"
    if mode == "session":
        return "signed in"
    return "signed out"


def main():
    if not os.path.isfile(STATIC_PAGE):
        sys.exit("Missing %s" % STATIC_PAGE)
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    print("Reddit images listening on %s:%s" % (HOST, PORT))
    print("Reddit account: %s" % auth_summary())
    httpd.serve_forever()


if __name__ == "__main__":
    main()

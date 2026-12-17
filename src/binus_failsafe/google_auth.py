"""Google OAuth for the Calendar API: desktop loopback flow with PKCE, refresh token in Windows Credential Manager.

Least privilege: only `calendar.app.created` (secondary calendars the app made, and events on them).
Nothing secret is written to the repository, the database or the logs. The refresh token and the client
id/secret live in the current user's Credential Manager (like the Telegram bot token); access tokens stay in memory.
"""
import base64
import hashlib
import json
import math
import secrets
import threading
import time
import urllib.parse
import webbrowser
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .telegram_api import credential

SCOPE = "https://www.googleapis.com/auth/calendar.app.created"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
CLIENT_TARGET = "BinusAcademicFailSafe/GoogleClient"
TOKEN_TARGET = "BinusAcademicFailSafe/GoogleRefresh"
TIMEOUT = 20


class AuthError(Exception):
    """kind: not_configured | needs_authorization | reauthorize (revoked or expired) | transient."""

    def __init__(self, kind, detail, retry_after=0):
        super().__init__(detail)
        self.kind, self.detail = kind, detail
        self.retry_after = retry_after


def retry_after_seconds(headers, now=None):
    value = (headers.get("Retry-After") or "").strip() if headers is not None else ""
    try:
        if value.isascii() and value.isdecimal():
            delay = float(value)
            return delay if math.isfinite(delay) else 0
        deadline = parsedate_to_datetime(value)
        if deadline.tzinfo is not None:
            return max(0, deadline.timestamp() - (time.time() if now is None else now))
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return 0


def http_post(url, data, timeout=TIMEOUT):
    """(status, json) for a form POST. Network failures raise AuthError('transient')."""
    request = Request(url, data=urllib.parse.urlencode(data).encode(), method="POST",
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except HTTPError as exc:
        delay = retry_after_seconds(exc.headers)
        if delay and (exc.code == 429 or exc.code >= 500):
            raise AuthError("transient", f"Google token service answered {exc.code}.", delay) from None
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except (OSError, ValueError):
            return exc.code, {}
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        raise AuthError("transient", f"Google could not be reached ({type(exc).__name__}).") from None


# ---- stored client and refresh token ---------------------------------------------------------------------

def load_client(store=credential):
    raw = store(target=CLIENT_TARGET)
    if not raw:
        raise AuthError("not_configured", "No Google OAuth client is stored. Run: binus.ps1 calendar-setup --client-file <json>")
    try:
        data = json.loads(raw)
        return data["client_id"], data.get("client_secret", "")
    except (ValueError, KeyError):
        raise AuthError("not_configured", "The stored Google OAuth client is unreadable. Run calendar-setup again.") from None


def save_client(path, store=credential):
    """Store the client id and secret from the JSON file downloaded from Google Cloud. Returns the client id."""
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    block = data.get("installed")
    if not block or not block.get("client_id"):
        raise AuthError("not_configured", "That file is not a Desktop-app OAuth client (it has no 'installed' section).")
    store(json.dumps({"client_id": block["client_id"], "client_secret": block.get("client_secret", "")}), target=CLIENT_TARGET)
    return block["client_id"]


def has_refresh_token(store=credential):
    return bool(store(target=TOKEN_TARGET))


def forget(store=credential):
    store("", target=TOKEN_TARGET)  # An empty blob reads back as "no token".


# ---- consent (one time, interactive) ---------------------------------------------------------------------

def pkce():
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class _Catcher(BaseHTTPRequestHandler):
    timeout = 10

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        expected = getattr(self.server, "state", "")
        genuine = parsed.path == "/" and secrets.compare_digest(query.get("state", ""), expected)
        if genuine:
            self.server.result = query
        body = (b"<html><body><h3>BINUS Fail-Safe</h3><p>Authorization received. You can close this tab.</p></body></html>"
                if genuine else b"Not found")
        self.send_response(200 if genuine else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def authorize(*, open_browser=True, timeout=300, post=http_post, store=credential, show=print, opener=webbrowser.open):
    """Run the consent flow once. Stores the refresh token; returns nothing secret."""
    client_id, client_secret = load_client(store)
    verifier, challenge = pkce()
    state = secrets.token_urlsafe(24)
    server = HTTPServer(("127.0.0.1", 0), _Catcher)
    server.result, server.timeout, server.state = None, 1, state
    redirect = f"http://127.0.0.1:{server.server_port}"
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
        "access_type": "offline", "prompt": "consent"})
    show("Open this address in a browser signed in to the Google account used on your phone:\n" + url)
    if open_browser:
        opener(url)
    deadline = time.monotonic() + timeout
    try:
        while server.result is None and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    result = server.result
    if not result:
        raise AuthError("needs_authorization", "No answer from Google within the time limit.")
    if result.get("state") != state:
        raise AuthError("needs_authorization", "The answer did not match this request (state check failed).")
    if "code" not in result:
        raise AuthError("needs_authorization", f"Google reported: {result.get('error', 'no code returned')}.")
    status, body = post(TOKEN_URL, {"client_id": client_id, "client_secret": client_secret, "code": result["code"],
                                    "code_verifier": verifier, "grant_type": "authorization_code",
                                    "redirect_uri": redirect})
    if status != 200 or "refresh_token" not in body:
        raise AuthError("needs_authorization", "Google did not return a refresh token (" + str(body.get("error", status)) + ").")
    if SCOPE not in body.get("scope", "").split():
        raise AuthError("needs_authorization", "Google granted a different scope than requested; nothing was stored.")
    store(body["refresh_token"], target=TOKEN_TARGET)
    return True


# ---- unattended access token -----------------------------------------------------------------------------

class Tokens:
    """Hands out access tokens, refreshing as needed. One instance per process."""

    def __init__(self, *, post=http_post, store=credential, clock=time.time):
        self.post, self.store, self.clock = post, store, clock
        self.access, self.expires = None, 0.0
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            if self.access and self.clock() < self.expires - 60:
                return self.access
            client_id, client_secret = load_client(self.store)
            refresh = self.store(target=TOKEN_TARGET)
            if not refresh:
                raise AuthError("needs_authorization", "Google Calendar is not authorized. Run: binus.ps1 calendar-authorize")
            status, body = self.post(TOKEN_URL, {"client_id": client_id, "client_secret": client_secret,
                                                 "refresh_token": refresh, "grant_type": "refresh_token"})
            if status == 200 and body.get("access_token"):
                self.access = body["access_token"]
                self.expires = self.clock() + float(body.get("expires_in", 3000))
                return self.access
            error = body.get("error", "")
            if error in ("invalid_grant", "invalid_client", "unauthorized_client") or status in (400, 401) and error:
                self.access = None
                raise AuthError("reauthorize", "Google rejected the stored authorization (" + error + "). It expired or was "
                                "revoked. Run: binus.ps1 calendar-authorize")
            raise AuthError("transient", f"Google token service answered {status}.")

"""Minimal Google Calendar v3 client (urllib) for the one calendar this application created.

Only the `calendar.app.created` scope is used. Events get deterministic ids, so a repeated insert (double tap,
crash, retry) cannot create a duplicate: the API answers 409 and the event is patched instead. A deleted event keeps
its id as `cancelled`; patching with status `confirmed` brings it back.
"""
import json
import urllib.parse
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .google_auth import AuthError, retry_after_seconds

BASE = "https://www.googleapis.com/calendar/v3"
CALENDAR_NAME = "BINUS Academic Schedule"
ZONE = "Asia/Jakarta"
TIMEOUT = 20


class ApiError(Exception):
    """kind: auth | config | transient | client | gone."""

    def __init__(self, kind, detail, status=0, retry_after=0):
        super().__init__(detail)
        self.kind, self.detail, self.status = kind, detail, status
        self.retry_after = retry_after


def http_call(method, url, token, body=None, timeout=TIMEOUT):
    data = json.dumps(body).encode() if body is not None else None
    request = Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except HTTPError as exc:
        try:
            data = json.loads(exc.read() or b"{}")
        except (OSError, ValueError):
            data = {}
        return exc.code, data, retry_after_seconds(exc.headers)
    except (URLError, TimeoutError, OSError) as exc:
        raise ApiError("transient", f"Google Calendar could not be reached ({type(exc).__name__}).") from None


def classify(status, body, retry_after=0):
    error = body.get("error", {}) if isinstance(body, dict) else {}
    if not isinstance(error, dict):
        error = {"message": str(error)}
    reasons = {entry["reason"] for field in ("errors", "details")
               if isinstance(entries := error.get(field), list)
               for entry in entries if isinstance(entry, dict) and isinstance(entry.get("reason"), str)}
    message = str(error.get("message", ""))
    if status == 401:
        return ApiError("auth", "Google rejected the access token.", status)
    if status == 403 and reasons & {"accessNotConfigured", "SERVICE_DISABLED"} or "has not been used" in message:
        return ApiError("config", "The Google Calendar API is not enabled for the Cloud project.", status)
    if status == 403 and (retry_after or reasons & {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}):
        return ApiError("transient", "Google Calendar rate limit reached; try again shortly.", status, retry_after)
    if status == 403:  # An odd refusal fails that one request; only 401 or a token error pauses everything.
        return ApiError("client", "Google Calendar refused the request (" + (message or "forbidden") + ").", status)
    if status in (408, 429) or status >= 500:
        return ApiError("transient", f"Google Calendar is busy (HTTP {status}).", status, retry_after)
    if status in (404, 410):
        return ApiError("gone", "Not found.", status)
    return ApiError("client", f"Google Calendar rejected the request (HTTP {status}): {message}"[:300], status)


class GoogleCalendar:
    def __init__(self, tokens, *, call=http_call):
        self.tokens, self.call = tokens, call

    def request(self, method, path, body=None, ok=(200, 204), params=None):
        try:
            token = self.tokens()
        except AuthError as exc:
            raise ApiError("auth" if exc.kind != "transient" else "transient", exc.detail,
                           retry_after=exc.retry_after) from None
        url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
        status, data, *delay = self.call(method, url, token, body)
        if status in ok:
            return status, data
        raise classify(status, data, delay[0] if delay else 0)

    # -- calendar -------------------------------------------------------------------------------------------

    def ensure_calendar(self, known_id):
        """Id of the dedicated calendar; reuses `known_id` if it still exists, otherwise creates it once."""
        if known_id:
            try:
                self.request("GET", f"/calendars/{urllib.parse.quote(known_id, safe='')}")
                return known_id, False
            except ApiError as exc:
                if exc.kind != "gone":
                    raise
        _, data = self.request("POST", "/calendars", {"summary": CALENDAR_NAME, "timeZone": ZONE,
                                                      "description": "Managed by BINUS Academic Fail-Safe."})
        return data["id"], True

    # -- events ---------------------------------------------------------------------------------------------

    def upsert(self, calendar, event_id, body):
        """Create the event with this id, or bring the existing (even cancelled) one to this state. Idempotent."""
        cal = urllib.parse.quote(calendar, safe="")
        full = dict(body, id=event_id, status="confirmed")
        try:
            self.request("POST", f"/calendars/{cal}/events", full)
            return "created"
        except ApiError as exc:
            if exc.status != 409:
                raise
        patch = {k: v for k, v in full.items() if k != "id"}
        self.request("PATCH", f"/calendars/{cal}/events/{event_id}", patch)
        return "updated"

    def delete(self, calendar, event_id):
        try:
            self.request("DELETE", f"/calendars/{urllib.parse.quote(calendar, safe='')}/events/{event_id}", ok=(200, 204))
            return "deleted"
        except ApiError as exc:
            if exc.kind == "gone" or exc.status == 410:
                return "absent"
            raise

    def events(self, calendar):
        """{event id: event} of the live (not cancelled) events this application manages."""
        found, token = {}, None
        while True:
            params = {"privateExtendedProperty": "binus=1", "maxResults": 250, "singleEvents": "true"}
            if token:
                params["pageToken"] = token
            _, data = self.request("GET", f"/calendars/{urllib.parse.quote(calendar, safe='')}/events", params=params)
            for item in data.get("items", []):
                if item.get("status") != "cancelled":
                    found[item["id"]] = item
            token = data.get("nextPageToken")
            if not token:
                return found

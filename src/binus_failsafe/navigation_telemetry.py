"""Bounded, redacted telemetry for browser navigation operations."""

from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import re
import time
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import uuid4

from .settings import ROOT


WIB = timezone(timedelta(hours=7), "WIB")
URL_ID = re.compile(r"^(?:[0-9a-f]{8}-[0-9a-f-]{27,}|[0-9]{3,}|[A-Za-z0-9_-]{24,})$", re.I)
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
URL_IN_TEXT = re.compile(r"https?://[^\s\"']+")
MAX_EVENTS = 200
MAX_URLS = 100
MAX_LOG_FILES = 100


def redact_url(value, identifiers=None):
    """Keep useful route shape while dropping query data and opaque path identifiers."""
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            return "<redacted-url>"
        host = parsed.hostname.lower()
        if parsed.port:
            host += ":" + str(parsed.port)
        pieces = []
        redact_next = False
        sensitive_segments = {"class", "course", "session", "classid", "sessionid",
                              "resourceid", "assessmentid", "periodid", "student"}
        for raw in parsed.path.split("/"):
            part = unquote(raw)
            if redact_next or UUID.fullmatch(part) or URL_ID.fullmatch(part):
                if identifiers is None:
                    replacement = "{id}"
                else:
                    replacement = identifiers.setdefault(part, "{id:" + str(len(identifiers) + 1) + "}")
                pieces.append(replacement)
            else:
                pieces.append(part)
            redact_next = part.casefold() in sensitive_segments
        return urlunsplit((parsed.scheme, host, "/".join(pieces), "", ""))
    except (TypeError, ValueError):
        return "<redacted-url>"


def safe_error(value):
    # An exception without a message (Interrupted(), TimeoutError()) has no first line to keep.
    lines = str(value).splitlines()
    text = (lines[0] if lines else "")[:240]
    return URL_IN_TEXT.sub(lambda match: redact_url(match.group(0)), text)


class NavigationTelemetry:
    def __init__(self, *, detail=False, log_dir=None, task="sync", clock=time.monotonic):
        self.operation_id = uuid4().hex
        self.task = task
        self.detail = bool(detail)
        self.log_dir = log_dir or ROOT / "logs"
        self.clock = clock
        self.started = clock()
        self.started_at = datetime.now(WIB)
        self.run_id = None
        self.total_navigations = 0
        self.navigation_requests = 0
        self.reload_count = 0
        self.visits = Counter()
        self.repeated = Counter()
        self.reasons = Counter()
        self.groups = Counter()
        self.elapsed_by_reason = defaultdict(float)
        self.operations_by_reason = Counter()
        self.errors = []
        self.events = []
        self.diagnostics = {}
        self.path_ids = {}
        self._active = {}
        self._attached = set()
        self._finished = False

    def set_run_id(self, run_id):
        self.run_id = run_id

    def set_diagnostics(self, diagnostics):
        self.diagnostics = diagnostics

    @staticmethod
    def group(class_code=None, component=None, session_number=None):
        return {key: value for key, value in (
            ("class_code", class_code), ("component", component), ("session_number", session_number)
        ) if value is not None}

    def attach_page(self, page):
        identity = id(page)
        if identity in self._attached:
            return
        self._attached.add(identity)
        setattr(page, "_binus_navigation_telemetry", self)

        def on_navigation(frame):
            if frame != page.main_frame:
                return
            active = self._active.get(identity, {})
            self.record_navigation(frame.url, active.get("reason", "browser-driven"),
                                   active.get("group", {}))

        def on_popup(popup):
            active = self._active.get(identity)
            self.attach_page(popup)
            if active is not None:
                self._active[id(popup)] = active

        page.on("framenavigated", on_navigation)
        page.on("popup", on_popup)

    @contextmanager
    def action(self, page, reason, group=None):
        identity = id(page)
        previous = self._active.get(identity)
        current = {"reason": reason, "group": group if group is not None else (previous or {}).get("group", {})}
        self._active[identity] = current
        started = self.clock()
        failed = False
        try:
            yield
        except Exception:
            failed = True
            raise
        finally:
            elapsed = max(0.0, self.clock() - started)
            self.elapsed_by_reason[reason] += elapsed
            self.operations_by_reason[reason] += 1
            if self.detail and len(self.events) < MAX_EVENTS:
                self.events.append({
                    "type": "operation", "reason": reason, "elapsed_ms": round(elapsed * 1000, 1),
                    "outcome": "failed" if failed else "complete", "group": current["group"],
                })
            for child_identity, active in list(self._active.items()):
                if child_identity != identity and active is current:
                    self._active.pop(child_identity, None)
            if previous is None:
                self._active.pop(identity, None)
            else:
                self._active[identity] = previous

    def record_navigation(self, url, reason, group):
        safe_url = redact_url(url, self.path_ids)
        self.total_navigations += 1
        self.reasons[reason] += 1
        self.groups[(group.get("class_code"), group.get("component"), group.get("session_number"))] += 1
        self.visits[safe_url] += 1
        if self.visits[safe_url] > 1:
            self.repeated[safe_url] += 1
        if self.detail and len(self.events) < MAX_EVENTS:
            self.events.append({"type": "navigation", "url": safe_url, "reason": reason, "group": group})

    def navigate(self, page, url, reason, *, group=None, **kwargs):
        self.navigation_requests += 1
        with self.action(page, reason, group):
            if self.detail and len(self.events) < MAX_EVENTS:
                self.events.append({"type": "request", "url": redact_url(url, self.path_ids),
                                    "reason": reason, "group": group or {}})
            return page.goto(url, **kwargs)

    def reload(self, page, reason, *, group=None, **kwargs):
        self.reload_count += 1
        with self.action(page, reason, group):
            return page.reload(**kwargs)

    def log_error(self, *, stage, scope, reason, error=None, group=None, context=None):
        if len(self.errors) >= MAX_EVENTS:
            return
        self.errors.append({
            "timestamp": datetime.now(WIB).isoformat(),
            "operation_id": self.operation_id,
            "run_id": self.run_id,
            "task": self.task,
            "stage": stage,
            "scope": safe_error(scope),
            "failure_reason": safe_error(reason),
            "error_type": type(error).__name__ if error is not None else None,
            "exception": safe_error(error) if error is not None else None,
            "group": group or {},
            "context": context or {},
        })

    def summary(self):
        ended_at = datetime.now(WIB)
        duration = max(0.0, self.clock() - self.started)
        visits = sorted(self.visits.items(), key=lambda item: (-item[1], item[0]))
        repeated = sorted(self.repeated.items(), key=lambda item: (-item[1], item[0]))
        groups = [
            {"class_code": key[0], "component": key[1], "session_number": key[2], "navigations": count}
            for key, count in sorted(self.groups.items(),
                                     key=lambda item: tuple(value or "" for value in item[0]))
        ]
        result = {
            "operation_id": self.operation_id,
            "run_id": self.run_id,
            "task": self.task,
            "started_at": self.started_at.isoformat(),
            "ended_at": ended_at.isoformat(),
            "duration_ms": round(duration * 1000, 1),
            "total_navigations": self.total_navigations,
            "navigation_requests": self.navigation_requests,
            "unique_url_count": len(self.visits),
            "unique_urls": [url for url, _ in visits[:MAX_URLS]],
            "unique_urls_truncated": len(visits) > MAX_URLS,
            "repeated_visits": [{"url": url, "repeat_count": count} for url, count in repeated[:MAX_URLS]],
            "reload_count": self.reload_count,
            "navigation_reasons": dict(sorted(self.reasons.items())),
            "operation_elapsed_ms_by_reason": {
                reason: round(elapsed * 1000, 1) for reason, elapsed in sorted(self.elapsed_by_reason.items())
            },
            "operation_counts_by_reason": dict(sorted(self.operations_by_reason.items())),
            "groups": groups,
            "errors": self.errors,
            "diagnostics": self.diagnostics,
            "detail_enabled": self.detail,
        }
        if self.detail:
            result["events"] = self.events
        return result

    def finish(self):
        if self._finished:
            return None
        self._finished = True
        if not (self.total_navigations or self.navigation_requests or self.errors or self.diagnostics):
            return None
        try:
            report = self.summary()
            filename = "navigation-telemetry-" + self.started_at.strftime("%Y%m%dT%H%M%S%f") + "-" + self.operation_id + ".json"
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with (self.log_dir / filename).open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(report, stream, ensure_ascii=True, separators=(",", ":"))
                stream.write("\n")
            files = sorted(self.log_dir.glob("navigation-telemetry-*.json"),
                           key=lambda path: path.stat().st_mtime, reverse=True)
            for path in files[MAX_LOG_FILES:]:
                path.unlink()
            return self.log_dir / filename
        except (OSError, TypeError, ValueError) as exc:
            print("Navigation telemetry could not be saved:", type(exc).__name__, flush=True)
            return None


def goto(page, url, reason, *, group=None, **kwargs):
    telemetry = _telemetry_for(page)
    if telemetry:
        return telemetry.navigate(page, url, reason, group=group, **kwargs)
    return page.goto(url, **kwargs)


def reload(page, reason, *, group=None, **kwargs):
    telemetry = _telemetry_for(page)
    if telemetry:
        return telemetry.reload(page, reason, group=group, **kwargs)
    return page.reload(**kwargs)


@contextmanager
def action(page, reason, *, telemetry=None, group=None):
    telemetry = telemetry if isinstance(telemetry, NavigationTelemetry) else _telemetry_for(page)
    if telemetry:
        with telemetry.action(page, reason, group):
            yield
    else:
        yield


def _telemetry_for(page):
    telemetry = getattr(page, "_binus_navigation_telemetry", None)
    return telemetry if isinstance(telemetry, NavigationTelemetry) else None

"""Private Telegram Bot API transport and current-user Windows credential storage."""

import ctypes
from ctypes import wintypes
from getpass import getpass
import http.client
import json
import re
import secrets
import socket
import ssl
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from .materials import NoRedirect


class TelegramError(Exception):
    pass


class Rejected(TelegramError):
    """A known pre-delivery failure or an explicit Bot API rejection."""
    description = ""
    retry_after = 0


class TelegramAuthError(Rejected):
    """Telegram rejected the stored bot authorization."""


def response_error(method, status, failure):
    if status == 401 or (status == 403 and method == "getUpdates"):
        return TelegramAuthError
    return Rejected if 400 <= status < 500 and failure.get("ok") is False else TelegramError


TARGET = "BinusAcademicFailSafe/Telegram"


class Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.c_void_p),
        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
    ]


def credential(token=None, *, target=TARGET):
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    if token is not None:
        blob = ctypes.create_string_buffer(token.encode("utf-8"))
        record = Credential(Type=1, TargetName=target, CredentialBlobSize=len(blob.raw)-1,
                            CredentialBlob=ctypes.addressof(blob), Persist=2, UserName=target.rsplit("/",1)[-1])
        if not api.CredWriteW(ctypes.byref(record), 0):
            raise TelegramError("Windows could not save the bot credential.")
        return
    result = ctypes.POINTER(Credential)()
    if not api.CredReadW(ctypes.c_wchar_p(target), 1, 0, ctypes.byref(result)):
        if ctypes.get_last_error() == 1168:
            return None
        raise TelegramError("Windows could not read the bot credential.")
    try:
        return ctypes.string_at(result.contents.CredentialBlob, result.contents.CredentialBlobSize).decode()
    finally:
        api.CredFree(result)


class Bot:
    def __init__(self, token):
        if not isinstance(token, str) or not re.fullmatch(r"[1-9]\d{3,19}:[A-Za-z0-9_-]{25,100}", token):
            raise TelegramAuthError("A valid Telegram bot token is required.")
        self._base = "https://api.telegram.org/bot" + token + "/"
        self.id = int(token.split(":", 1)[0])
        self.opener = build_opener(NoRedirect())
        self.keepalive = False  # The listener reuses one TLS connection; it saves about 400 ms per call.
        self._connection = None

    def call(self, method, _timeout=12, **fields):
        return self.request(method, json.dumps(fields).encode(), "application/json", _timeout)

    def _persistent(self, method, body_bytes, content_type, timeout):
        """One call over the reused connection. A stale connection is replaced and the call retried once."""
        for attempt in (0, 1):
            reused = self._connection is not None
            try:
                if self._connection is None:
                    self._connection = http.client.HTTPSConnection("api.telegram.org", timeout=timeout)
                self._connection.timeout = timeout
                if self._connection.sock:
                    self._connection.sock.settimeout(timeout)
                self._connection.request("POST", self._base_path + method, body=body_bytes,
                                         headers={"Content-Type": content_type})
                response = self._connection.getresponse()
                raw = response.read(4_000_001)
                return response.status, raw
            except (socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError):
                self.close()
                raise Rejected(f"Could not connect to Telegram for {method}.") from None
            except (OSError, http.client.HTTPException):
                self.close()
                if not (reused and attempt == 0):
                    raise TelegramError(f"Telegram {method} could not be confirmed.") from None

    def close(self):
        if self._connection is not None:
            try:
                self._connection.close()
            finally:
                self._connection = None

    @property
    def _base_path(self):
        return self._base.split("api.telegram.org", 1)[1]

    def request(self, method, body_bytes, content_type, timeout=12):
        if self.keepalive:
            status, raw = self._persistent(method, body_bytes, content_type, timeout)
            if len(raw) > 4_000_000:
                raise TelegramError(f"Telegram {method} response exceeded its limit.")
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
            if status >= 400:
                failure = body if isinstance(body, dict) else {}
                error = response_error(method, status, failure)
                problem = error(f"Telegram rejected {method} (HTTP {status}).")
                if isinstance(problem, Rejected):
                    problem.description = str(failure.get("description", ""))[:200]
                    hint = (failure.get("parameters") or {}).get("retry_after") if isinstance(failure.get("parameters"), dict) else 0
                    problem.retry_after = hint if type(hint) is int and 0 < hint <= 3600 else 0
                raise problem
            return self._result(method, body)
        req = Request(self._base + method, data=body_bytes, headers={"Content-Type": content_type})
        try:
            with self.opener.open(req, timeout=timeout) as response:
                raw = response.read(4_000_001)
                if len(raw) > 4_000_000:
                    raise TelegramError(f"Telegram {method} response exceeded its limit.")
                body = json.loads(raw)
        except HTTPError as exc:
            try:
                failure = json.loads(exc.read(8192))
            except (ValueError, OSError):
                failure = {}
            finally:
                exc.close()
            failure = failure if isinstance(failure, dict) else {}
            error = response_error(method, exc.code, failure)
            problem = error(f"Telegram rejected {method} (HTTP {exc.code}).")
            if isinstance(problem, Rejected):
                problem.description = str(failure.get("description", ""))[:200]
                hint = (failure.get("parameters") or {}).get("retry_after") if isinstance(failure.get("parameters"), dict) else 0
                problem.retry_after = hint if type(hint) is int and 0 < hint <= 3600 else 0
            raise problem from None
        except URLError as exc:
            if isinstance(exc.reason, (socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError)):
                raise Rejected(f"Could not connect to Telegram for {method}.") from None
            raise TelegramError(f"Telegram {method} could not be confirmed.") from None
        except (OSError, ValueError):
            raise TelegramError(f"Telegram {method} could not be confirmed.") from None
        return self._result(method, body)

    @staticmethod
    def _result(method, body):
        if not isinstance(body,dict) or type(body.get("ok")) is not bool:
            raise TelegramError(f"Telegram {method} could not be confirmed.")
        if body["ok"] is False:
            code = body.get("error_code")
            raise response_error(method, code if type(code) is int else 400, body)(f"Telegram rejected {method}.")
        if "result" not in body:
            raise TelegramError(f"Telegram {method} receipt is missing.")
        return body["result"]

    def updates(self, offset, wait=0):
        # Long polling: Telegram holds the request open up to `wait` seconds. The socket allows a margin.
        return self.call("getUpdates", _timeout=wait + 15 if wait else 12, offset=offset, timeout=wait, limit=50,
                         allowed_updates=["message", "callback_query"])


def private_owner(sender, chat):
    uid = sender.get("id")
    return uid if (type(uid) is int and uid > 0 and not sender.get("is_bot") and
                   chat.get("type") == "private" and chat.get("id") == uid) else None


def pair(db):
    if not sys.stdin.isatty():
        raise TelegramError("Run telegram-setup in an interactive PowerShell window.")
    token = getpass("BotFather token (hidden): ").strip()
    bot = Bot(token)
    me = bot.call("getMe")
    if me["id"] != bot.id or not me.get("is_bot") or bot.call("getWebhookInfo").get("url"):
        raise TelegramError("Use a dedicated Telegram bot with polling enabled.")
    prior = db.execute("SELECT * FROM telegram_account WHERE id=1").fetchone()
    if prior and prior["bot"] != bot.id:
        raise TelegramError("This database is paired to a different bot.")
    if prior:
        credential(token)
        bot.call("sendMessage", chat_id=prior["owner"], text="Your BINUS bot connection has been verified.")
        return
    challenge = secrets.token_urlsafe(20)
    print(f"Open this private link in your own Telegram account and press Start within three minutes.\n"
          f"https://t.me/{me['username']}?start={challenge}", flush=True)
    offset = 0
    until = time.monotonic() + 180
    while time.monotonic() < until:
        for update in bot.updates(offset):
            offset = update["update_id"] + 1
            msg = update.get("message", {})
            owner = private_owner(msg.get("from", {}), msg.get("chat", {}))
            if not owner or msg.get("text") != "/start " + challenge:
                continue
            credential(token)
            with db:
                baseline = db.execute("SELECT coalesce(max(seq),0) FROM assignment_history").fetchone()[0]
                db.execute("INSERT INTO telegram_account(id,owner,bot,offset,history_seq) VALUES(1,?,?,?,?)",
                           (owner, bot.id, offset, baseline))
                db.execute("INSERT INTO telegram_updates VALUES(?,?)", (update["update_id"], int(time.time())))
            bot.call("sendMessage", chat_id=owner, text="Your private BINUS deadline bot is connected.")
            return
        time.sleep(2)
    raise TelegramError("Pairing expired. Run telegram-setup again for a new private link.")

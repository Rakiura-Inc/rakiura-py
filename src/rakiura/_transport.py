"""One HTTP request to Rakiura: JSON in, JSON out, redirects never followed.

``requests`` is used when it is installed, otherwise ``urllib``; neither is
required. Every failure becomes a :class:`RakiuraError` with a one-line message.
"""

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ._config import API_PREFIX, DOWNLOAD_TIMEOUT_SECONDS, HTTP_TIMEOUT_SECONDS, UPLOAD_TIMEOUT_SECONDS, USER_AGENT
from ._session import RakiuraError, session

Payload = dict[str, Any]

FIRST_REDIRECT_STATUS = 300
FIRST_ERROR_STATUS = 400

BASE_HEADERS = {"Accept": "application/json", "User-Agent": USER_AGENT}
# A download is a file, or a JSON error when Rakiura says no.
DOWNLOAD_HEADERS = {"Accept": "application/octet-stream, application/json", "User-Agent": USER_AGENT}
# Never sent to an upload address, whatever the server's reply asks for.
NEVER_UPLOADED_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Hand a 3xx back to the caller instead of following it (urllib then raises HTTPError with it)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _send_with_requests(
    requests: Any, method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float
):
    # An explicit (no-op) auth stops requests from replacing the key's
    # Authorization header with a ~/.netrc entry; proxies still apply.
    resp = requests.request(
        method,
        url,
        headers=headers,
        data=data,
        timeout=timeout,
        allow_redirects=False,
        auth=lambda r: r,
    )
    return resp.status_code, resp.text


def _send_with_urllib(method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float):
    opener = urllib.request.build_opener(_NoRedirect())
    # The caller only ever passes an address url_allowed() accepted: https, or http to this computer
    # (an upload address: https only).
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310 - see above
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as http_err:
        return http_err.code, http_err.read().decode("utf-8", "replace")


def _send(
    method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float = HTTP_TIMEOUT_SECONDS
) -> tuple[int, str]:
    """One request, redirects NOT followed (a 3xx comes back as its status)."""
    try:
        import requests  # optional, and looked up on each call
    except ImportError:
        return _send_with_urllib(method, url, headers, data, timeout)
    return _send_with_requests(requests, method, url, headers, data, timeout)


@dataclass(frozen=True)
class Download:
    """A reply kept as bytes: a file, or the JSON error Rakiura sent instead."""

    status: int
    data: bytes
    headers: dict[str, str]  # names lower-cased


def _lower_cased(headers: Any) -> dict[str, str]:
    """Reply headers as a plain dict with lower-case names (requests' and urllib's are both case-blind)."""
    return {name.lower(): value for name, value in (headers or {}).items()}


def _fetch_with_requests(requests: Any, url: str, headers: dict[str, str], timeout: float) -> Download:
    # The same no-op auth as _send_with_requests: the key's header is never replaced from ~/.netrc.
    resp = requests.request("GET", url, headers=headers, timeout=timeout, allow_redirects=False, auth=lambda r: r)
    return Download(resp.status_code, resp.content, _lower_cased(resp.headers))


def _fetch_with_urllib(url: str, headers: dict[str, str], timeout: float) -> Download:
    opener = urllib.request.build_opener(_NoRedirect())
    # The caller only ever passes this session's Rakiura address, which url_allowed() accepted.
    req = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310 - see above
    try:
        with opener.open(req, timeout=timeout) as resp:
            return Download(resp.status, resp.read(), _lower_cased(resp.headers))
    except urllib.error.HTTPError as http_err:
        return Download(http_err.code, http_err.read(), _lower_cased(http_err.headers))


def _fetch(url: str, headers: dict[str, str], timeout: float = DOWNLOAD_TIMEOUT_SECONDS) -> Download:
    """One GET whose reply is kept as bytes, redirects NOT followed (a 3xx comes back as its status)."""
    try:
        import requests  # optional, and looked up on each call
    except ImportError:
        return _fetch_with_urllib(url, headers, timeout)
    return _fetch_with_requests(requests, url, headers, timeout)


def error_message(payload: Payload, status: int) -> str:
    """The server's own message, or the bare HTTP status."""
    err = payload.get("error")
    return (err.get("message") if isinstance(err, dict) else None) or f"HTTP {status}"


def error_code(payload: Payload) -> str | None:
    err = payload.get("error")
    return err.get("code") if isinstance(err, dict) else None


def exchange(method: str, url: str, headers: dict[str, str], body: Payload | None) -> tuple[int, Payload]:
    """Send ``body`` as JSON; return the status and the JSON object that came back."""
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers = {**headers, "Content-Type": "application/json"}
    try:
        status, text = _send(method, url, headers, data)
    except Exception as exc:  # offline, DNS, refused, timeout: one line, no traceback
        msg = (
            f"rakiura: could not reach {session.url} ({exc.__class__.__name__}). "
            "Your work is fine; tick the box on the step page instead."
        )
        raise RakiuraError(msg) from exc
    if FIRST_REDIRECT_STATUS <= status < FIRST_ERROR_STATUS:
        msg = (
            f"rakiura: {session.url} answered with a redirect, so nothing was sent on. "
            "Check the address you gave rakiura.login()."
        )
        raise RakiuraError(msg, status=status)
    try:
        payload = json.loads(text) if text else {}
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        msg = f"rakiura: unexpected reply from {session.url} (HTTP {status})."
        raise RakiuraError(msg, status=status)
    return status, payload


def public_post_raw(url: str, path: str, body: Payload) -> tuple[int, Payload]:
    """A POST with no key (the sign-in endpoints), whatever the status."""
    return exchange("POST", f"{url}{API_PREFIX}{path}", BASE_HEADERS, body)


def public_post(url: str, path: str, body: Payload) -> Payload:
    """A POST with no key that must succeed."""
    status, payload = public_post_raw(url, path, body)
    if status >= FIRST_ERROR_STATUS or not payload.get("ok"):
        msg = f"rakiura: {error_message(payload, status)}"
        raise RakiuraError(msg, error_code(payload), status=status)
    return payload


def put_upload(url: str, headers: dict[str, str], data: bytes) -> int:
    """PUT ``data`` to a storage upload address the server signed; return the HTTP status.

    This is not a Rakiura call: the address is not the Rakiura one, so no key,
    no cookie and no Rakiura headers go with it, only the ``headers`` the
    server signed for it. https only, redirects never followed. Raises
    RakiuraError when the address is not https or the upload cannot be sent;
    the message never names the address, because it carries a token.
    """
    parts = urlsplit(url) if isinstance(url, str) else None
    if parts is None or parts.scheme != "https" or not parts.hostname:
        msg = "rakiura: Rakiura gave an upload address that is not https, so nothing was sent."
        raise RakiuraError(msg, "upload_not_https")
    send_headers = {"User-Agent": USER_AGENT}
    send_headers.update({
        name: value
        for name, value in headers.items()
        if isinstance(name, str) and isinstance(value, str) and name.lower() not in NEVER_UPLOADED_HEADERS
    })
    try:
        status, _text = _send("PUT", url, send_headers, data, timeout=UPLOAD_TIMEOUT_SECONDS)
    except Exception as exc:  # offline, DNS, refused, timeout: one line, no traceback, no address
        msg = f"rakiura: the notebook upload did not go through ({exc.__class__.__name__})."
        raise RakiuraError(msg) from exc
    return status


def keyed_request(method: str, path: str, body: Payload | None) -> tuple[int, Payload]:
    """A request to this session's Rakiura carrying this session's key."""
    headers = {**BASE_HEADERS, "Authorization": f"Bearer {session.key}"}
    return exchange(method, f"{session.url}{API_PREFIX}{path}", headers, body)


def keyed_download(path: str) -> Download:
    """A file from this session's Rakiura, fetched with this session's key; whatever the status.

    Raises RakiuraError (code ``unreachable``) when Rakiura cannot be reached at all.
    """
    headers = {**DOWNLOAD_HEADERS, "Authorization": f"Bearer {session.key}"}
    try:
        return _fetch(f"{session.url}{API_PREFIX}{path}", headers)
    except Exception as exc:  # offline, DNS, refused, timeout: one line, no traceback
        msg = f"rakiura: could not reach {session.url} ({exc.__class__.__name__})."
        raise RakiuraError(msg, "unreachable") from exc

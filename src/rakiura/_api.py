"""Calls to the notebook API with the session's key, connecting first when there is none yet."""

from http import HTTPStatus

from ._credentials import forget_saved_key
from ._login import SAVED_SOURCES, login
from ._session import RakiuraError, session
from ._transport import FIRST_ERROR_STATUS, Download, Payload, error_code, error_message, keyed_download, keyed_request

REVOKED = "this connection was revoked or has expired. Run rakiura.login() to connect again."


def call(method: str, path: str, body: Payload | None = None) -> Payload:
    """The reply to one API call, or a RakiuraError with the line to print.

    A 401 means the key was revoked or has expired: it is forgotten here and,
    when it came from the credentials file, on this computer too.
    """
    _connect()
    status, payload = keyed_request(method, path, body)
    if status < FIRST_ERROR_STATUS and payload.get("ok"):
        return payload
    message = error_message(payload, status)
    if status == HTTPStatus.UNAUTHORIZED and _forget_rejected_key():
        message = REVOKED
    msg = f"rakiura: {message}"
    raise RakiuraError(msg, error_code(payload), status=status)


def download(path: str) -> tuple[Download, str | None]:
    """A file from the notebook API, whatever the status, and where the key came from (``session.key_source``).

    A 401 forgets the key, as in call(); the source returned is the one it had.
    Raises a RakiuraError when there is no key and connecting fails (code
    ``not_connected``), or when Rakiura cannot be reached (code ``unreachable``).
    """
    _connect()
    source = session.key_source
    reply = keyed_download(path)
    if reply.status == HTTPStatus.UNAUTHORIZED:
        _forget_rejected_key()
    return reply, source


def _connect() -> None:
    """Connect first when this session has no key yet (the one-click sign-in); a RakiuraError if that fails."""
    if not session.key and not login(quiet=session.quiet):
        msg = "rakiura: not connected."
        raise RakiuraError(msg, "not_connected")


def _forget_rejected_key() -> bool:
    """Forget a key Rakiura refused; True when it was also removed from this computer's credentials file."""
    saved = session.key_source in SAVED_SOURCES
    if saved:
        forget_saved_key(session.url)
    session.forget_key()
    return saved

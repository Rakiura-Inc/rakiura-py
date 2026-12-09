"""hand_in(): put a copy of this notebook, outputs included, on its step.

The notebook goes straight to storage through an upload address Rakiura signs
for it, then Rakiura adds it to the step like any other staged file. In Colab
the live notebook is read from Colab itself; elsewhere the saved file is read,
so unsaved changes are not included.
"""

import json
import re
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any

from ._api import call
from ._config import COLAB_NOTEBOOK_TIMEOUT_SECONDS, NOTEBOOK_MAX_BYTES
from ._environment import detect_notebook_path, environment
from ._git import toplevel
from ._runs import ensure_run
from ._session import RakiuraError, fail, say, session
from ._steps import PART_RE, _submit
from ._transport import put_upload

DEFAULT_FILE_NAME = "notebook.ipynb"
# What the server takes for a file name and a title.
NAME_MAX_CHARS = 200
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
MEGABYTE = 1024 * 1024
UPLOAD_AGAIN = "Your notebook is fine; run this cell again."
SAVE_FIRST = "It is the last saved copy: if you changed anything since, save the notebook and run this cell again."
# Rakiura's staged line ends by pointing at rakiura.submit() "or the step page"; the notebook says which button.
_SUBMIT_TAIL_RE = re.compile(r"\s*Submit it with rakiura\.submit\(\) or from the step page: (\S+)\s*$")
SUBMIT_ON_STEP = "To send it for review, press Submit for review on the step: {url}"


@dataclass
class Notebook:
    """The notebook as it will be handed in."""

    data: bytes
    file_name: str
    saved_copy: bool  # read from the file on disk, so unsaved changes are not in it


def hand_in(
    part: str | None = None,
    *,
    step: str | None = None,
    title: str | None = None,
    submit: bool = False,
    note: str | None = None,
) -> bool:
    """Put a copy of this notebook, outputs included, on its step, ready to hand in.

    ``part`` is a part of this notebook (as in ``rakiura.done(part)``); Rakiura
    knows which step it counts toward. ``step`` names a step by its id
    (``"ONB-002-D6"``) instead. With neither, the part of the last
    ``done(...)`` in this session is used. ``title`` names the file on the
    step. With ``submit=True`` the step is then sent for review, as
    ``rakiura.submit(note=note)``.

    In Colab the notebook is read as it is now. In Jupyter and VS Code the
    saved file is read, so save the notebook first. Up to 25 MB.
    Returns True when the notebook is on the step (and, with ``submit=True``,
    sent for review).
    """
    target = _target(part, step)
    if target is None:
        return False
    notebook = _read_notebook()
    if notebook is None or not _fits(notebook):
        return False
    if "part" in target and not ensure_run():
        return False
    if session.run_id:
        target = {**target, "runId": session.run_id}
    if not _upload_and_stage(notebook, target, title):
        return False
    return not submit or _submit_target(target, note)


def _submit_target(target: dict[str, Any], note: str | None) -> bool:
    """Send the step ``target`` points at for review, as rakiura.submit() does."""
    if "part" in target:
        return _submit(part=target["part"], note=note)
    return _submit(step=target["deliverableRef"], note=note)


def _target(part: str | None, step: str | None) -> dict[str, Any] | None:
    """``{"part": ...}`` or ``{"deliverableRef": ...}``, or None after saying what is wrong."""
    if part and step:
        fail('rakiura: hand_in takes a part or a step, not both. For example rakiura.hand_in("exercise-1").')
        return None
    if step:
        if not isinstance(step, str) or not step.strip():
            fail('rakiura: a step is named by its id, for example rakiura.hand_in(step="ONB-002-D6").')
            return None
        return {"deliverableRef": step.strip()}
    part = part or session.last_part
    if not part:
        fail('rakiura: say which part this notebook hands in, for example rakiura.hand_in("exercise-1").')
        return None
    if not isinstance(part, str) or not PART_RE.match(part.strip()):
        fail('rakiura: a part name is letters, digits and . _ : - (for example "part-2").')
        return None
    return {"part": part.strip()}


# ── reading the notebook ─────────────────────────────────────────────────────


def _read_notebook() -> Notebook | None:
    """The notebook to hand in, from Colab or from its file, or None after saying why not."""
    if environment() == "colab":
        return _read_from_colab()
    return _read_from_file()


def _read_from_colab() -> Notebook | None:
    """The live notebook, as Colab hands it over (outputs included)."""
    try:
        from google.colab import _message  # only there in Colab
    except ImportError:
        fail(
            "rakiura: could not read this notebook from Colab. "
            "Use File > Download > Download .ipynb and hand it in on the step page."
        )
        return None
    try:
        reply = _message.blocking_request("get_ipynb", request="", timeout_sec=COLAB_NOTEBOOK_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 - Colab's timeout or any refusal: one line, no traceback
        reply = None
    ipynb = reply.get("ipynb") if isinstance(reply, dict) else None
    if not isinstance(ipynb, dict):
        fail("rakiura: Colab did not hand over the notebook in time. Wait a moment and run this cell again.")
        return None
    data = json.dumps(ipynb, ensure_ascii=False).encode("utf-8")
    return Notebook(data, _colab_file_name(ipynb), saved_copy=False)


def _colab_file_name(ipynb: dict[str, Any]) -> str:
    """The notebook's name in Colab, else the one rakiura.start() was told, else notebook.ipynb."""
    colab = (ipynb.get("metadata") or {}).get("colab") or {}
    name = colab.get("name") if isinstance(colab, dict) else None
    return _file_name(name) or _file_name((session.run_info or {}).get("notebookPath")) or DEFAULT_FILE_NAME


def _file_name(path: Any) -> str | None:
    """The bare file name of ``path`` when it is a notebook, never a folder."""
    if not isinstance(path, str) or not path.strip():
        return None
    name = _CONTROL_CHARS_RE.sub("", path.strip().replace("\\", "/").rsplit("/", 1)[-1]).strip()
    if not name.lower().endswith(".ipynb") or name.lower() == ".ipynb":
        return None
    if len(name) > NAME_MAX_CHARS:
        stem, suffix = name[: -len(".ipynb")], name[-len(".ipynb") :]
        name = stem[: NAME_MAX_CHARS - len(suffix)].rstrip() + suffix
    return name


def _clean_title(title: Any) -> str | None:
    """``title`` on one line, without control characters, cut to what the server takes; None if empty."""
    if title is None:
        return None
    cleaned = " ".join(_CONTROL_CHARS_RE.sub(" ", str(title)).split())
    return cleaned[:NAME_MAX_CHARS].rstrip() or None


def _notebook_file() -> Path | None:
    """The notebook's file on disk: what Jupyter or VS Code says, else what rakiura.start() was told."""
    candidates: list[Path] = []
    detected = detect_notebook_path()
    if detected:
        candidates.append(Path(detected).expanduser())
    started = (session.run_info or {}).get("notebookPath")
    if isinstance(started, str) and started:
        top = toplevel()
        if top:
            candidates.append(Path(top) / started)
        candidates.append(Path.cwd() / started)
    return next((path for path in candidates if path.is_file()), None)


def _read_from_file() -> Notebook | None:
    """The saved notebook file (unsaved changes are not in it)."""
    path = _notebook_file()
    if path is None:
        fail(
            'rakiura: could not find this notebook\'s file. Run rakiura.start(notebook="path/to/this.ipynb") first, '
            "then save the notebook and run this cell again."
        )
        return None
    try:
        data = path.read_bytes()
    except OSError:
        fail(f"rakiura: could not read {path.name}. Save the notebook and run this cell again.")
        return None
    return Notebook(data, _file_name(path.name) or DEFAULT_FILE_NAME, saved_copy=True)


def _fits(notebook: Notebook) -> bool:
    """True when the notebook is a notebook and fits under the size limit; otherwise says what to do."""
    size = len(notebook.data)
    if size > NOTEBOOK_MAX_BYTES:
        fail(
            f"rakiura: this notebook is {size / MEGABYTE:.1f} MB, over the {NOTEBOOK_MAX_BYTES // MEGABYTE} MB limit. "
            "Clear the biggest outputs (images, long printouts), save, and run this cell again."
        )
        return False
    try:
        parsed = json.loads(notebook.data)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("cells"), list):
        fail(f"rakiura: {notebook.file_name} is not a readable notebook. Save it and run this cell again.")
        return False
    return True


# ── sending it ───────────────────────────────────────────────────────────────


def _upload_and_stage(notebook: Notebook, target: dict[str, Any], title: str | None) -> bool:
    """Ask for an upload address, upload the notebook there, and add it to the step."""
    try:
        presign = call(
            "POST",
            "/notebooks/presign",
            {**target, "fileName": notebook.file_name, "sizeBytes": len(notebook.data)},
        )
        token = _upload(presign, notebook.data)
        body: dict[str, Any] = {"uploadToken": token}
        if title := _clean_title(title):
            body["title"] = title
        staged = call("POST", "/notebooks/stage", body)
    except RakiuraError as exc:
        fail(str(exc))
        return False
    message = staged.get("message")
    say(f"rakiura: {_point_at_submit(message)}" if isinstance(message, str) and message else _staged_line(staged))
    if notebook.saved_copy:
        say(f"rakiura: {SAVE_FIRST}")
    return True


def _upload(presign: dict[str, Any], data: bytes) -> str:
    """PUT the notebook to the address in the presign reply; return its uploadToken, or a RakiuraError."""
    upload_url, headers, token = presign.get("uploadUrl"), presign.get("headers") or {}, presign.get("uploadToken")
    if not (isinstance(upload_url, str) and isinstance(token, str) and token and isinstance(headers, dict)):
        msg = "rakiura: unexpected reply from Rakiura, so the notebook was not sent."
        raise RakiuraError(msg)
    try:
        status = put_upload(upload_url, headers, data)
    except RakiuraError as exc:
        if exc.code == "upload_not_https":
            raise  # running the cell again would not help
        msg = f"{exc} {UPLOAD_AGAIN}"
        raise RakiuraError(msg) from exc
    if not HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES:
        msg = f"rakiura: the notebook upload did not go through (HTTP {status}). {UPLOAD_AGAIN}"
        raise RakiuraError(msg, status=status)
    return token


def _point_at_submit(message: str) -> str:
    """Rakiura's staged line, ending with the button to press on the step instead of a call to run."""
    tail = _SUBMIT_TAIL_RE.search(message)
    if tail is None:
        return message
    head = message[: tail.start()].rstrip()
    return f"{head} {SUBMIT_ON_STEP.format(url=tail.group(1))}"


def _staged_line(staged: dict[str, Any]) -> str:
    """The line to print when the server sends no message of its own."""
    title = (staged.get("staged") or {}).get("title")
    what = f'"{title}"' if isinstance(title, str) and title else "Your notebook"
    return f"rakiura: {what} is on the step, ready to hand in."

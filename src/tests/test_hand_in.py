"""hand_in(): the notebook itself, outputs included, goes to its step. The HTTP layer is mocked throughout."""

import json
import sys
import types

import pytest

import rakiura
from rakiura import _config, _handin, _transport

GOOD_KEY = "rknb_" + "a" * 64
UPLOAD_URL = "https://uploads.example-storage.com/nb/abc.ipynb?X-Amz-Signature=secret-signature"
UPLOAD_TOKEN = "upl_secret_token"  # noqa: S105 - a made-up value the tests look for in the output
API = "https://labs.rakiura.co/api/notebook/v1"

NOTEBOOK = {
    "cells": [{"cell_type": "code", "source": "1 + 1", "outputs": [{"output_type": "execute_result"}]}],
    "metadata": {"colab": {"name": "Tutorial 1.ipynb"}},
    "nbformat": 4,
    "nbformat_minor": 5,
}


def presigned(headers: dict[str, str] | None = None, url: str = UPLOAD_URL) -> tuple[int, dict]:
    return 200, {
        "ok": True,
        "uploadUrl": url,
        "headers": headers if headers is not None else {"Content-Type": "application/x-ipynb+json"},
        "uploadToken": UPLOAD_TOKEN,
        "expiresAt": "2026-12-04T12:15:00Z",
    }


def staged(message: str | None = "Your notebook is on ONB-002-D6, ready to hand in.") -> tuple[int, dict]:
    reply = {"ok": True, "staged": {"id": "art_1", "title": "Tutorial 1.ipynb", "created": True}}
    if message is not None:
        reply["message"] = message
    return 200, reply


def refused(status: int, message: str) -> tuple[int, dict]:
    return status, {"ok": False, "error": {"code": "refused", "message": message}}


class Wire:
    """Stands in for ``_transport._send``: records each request and answers from a queue.

    A reply is ``(status, body)``, or an exception to raise as if the network failed.
    """

    def __init__(self, *replies: object) -> None:
        self.replies = list(replies)
        self.sent: list[dict] = []

    def __call__(self, method, url, headers, data, timeout=None):
        is_json = headers.get("Content-Type") == "application/json"
        body = json.loads(data) if data and is_json else data
        self.sent.append({"method": method, "url": url, "headers": headers, "body": body, "timeout": timeout})
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        assert isinstance(reply, tuple)
        status, payload = reply
        return status, payload if isinstance(payload, str) else json.dumps(payload)

    def paths(self) -> list[str]:
        return [f"{r['method']} {r['url'].removeprefix(API)}" for r in self.sent]


@pytest.fixture
def wire(monkeypatch, tmp_path):
    """Connected with a key, the HTTP layer mocked, and a throwaway credentials file."""
    monkeypatch.setenv("RAKIURA_CREDENTIALS", str(tmp_path / "credentials"))
    monkeypatch.delenv("RAKIURA_URL", raising=False)
    rakiura.login(GOOD_KEY, remember=False)

    def install(*replies):
        fake = Wire(*replies)
        monkeypatch.setattr(_transport, "_send", fake)
        return fake

    return install


@pytest.fixture
def colab(monkeypatch):
    """A fake Colab whose kernel hands over the notebook (or does what the test sets)."""
    message = types.SimpleNamespace(calls=[])

    def blocking_request(kind, request="", timeout_sec=None):
        message.calls.append((kind, request, timeout_sec))
        return {"ipynb": NOTEBOOK}

    message.blocking_request = blocking_request
    monkeypatch.setitem(sys.modules, "google", types.ModuleType("google"))
    monkeypatch.setitem(sys.modules, "google.colab", types.SimpleNamespace(_message=message))
    monkeypatch.setitem(sys.modules, "google.colab._message", message)
    return message


@pytest.fixture
def notebook_file(monkeypatch, tmp_path):
    """A saved notebook that Jupyter says is the one running."""
    path = tmp_path / "tutorial_1.ipynb"
    path.write_text(json.dumps({**NOTEBOOK, "metadata": {}}), encoding="utf-8")
    monkeypatch.setenv("JPY_SESSION_NAME", str(path))
    return path


def last_line(capsys) -> str:
    return capsys.readouterr().out.strip().splitlines()[-1]


def assert_nothing_secret(out: str) -> None:
    for secret in (GOOD_KEY, UPLOAD_TOKEN, "secret-signature", "uploads.example-storage.com"):
        assert secret not in out


# ── Colab ────────────────────────────────────────────────────────────────────


def test_colab_hands_in_the_live_notebook_to_a_step(wire, colab, capsys):
    sent = wire(presigned(), (200, ""), staged())
    assert rakiura.hand_in(step="ONB-002-D6", title="My tutorial 1") is True

    assert colab.calls == [("get_ipynb", "", _config.COLAB_NOTEBOOK_TIMEOUT_SECONDS)]
    presign, put, stage = sent.sent
    data = json.dumps(NOTEBOOK, ensure_ascii=False).encode("utf-8")
    assert presign["url"] == f"{API}/notebooks/presign"
    assert presign["body"] == {"deliverableRef": "ONB-002-D6", "fileName": "Tutorial 1.ipynb", "sizeBytes": len(data)}
    assert presign["headers"]["Authorization"] == f"Bearer {GOOD_KEY}"

    assert put["method"] == "PUT"
    assert put["url"] == UPLOAD_URL
    assert put["body"] == data
    assert put["headers"]["Content-Type"] == "application/x-ipynb+json"
    assert "Authorization" not in put["headers"]
    assert put["timeout"] == _config.UPLOAD_TIMEOUT_SECONDS

    assert stage["url"] == f"{API}/notebooks/stage"
    assert stage["body"] == {"uploadToken": UPLOAD_TOKEN, "title": "My tutorial 1"}

    out = capsys.readouterr().out
    assert out.strip().splitlines()[-1] == "rakiura: Your notebook is on ONB-002-D6, ready to hand in."
    assert "save the notebook" not in out  # Colab's copy is the live one
    assert_nothing_secret(out)


def test_colab_that_times_out_says_so_and_sends_nothing(wire, colab, capsys):
    def too_slow(*_args, **_kwargs):
        msg = "Timed out waiting for response"
        raise TimeoutError(msg)

    colab.blocking_request = too_slow
    sent = wire()
    assert rakiura.hand_in(step="ONB-002-D6") is False
    assert sent.sent == []
    assert last_line(capsys) == (
        "rakiura: Colab did not hand over the notebook in time. Wait a moment and run this cell again."
    )


def test_colab_reply_without_the_notebook_says_so(wire, colab, capsys):
    colab.blocking_request = lambda *_args, **_kwargs: {"something": "else"}
    sent = wire()
    assert rakiura.hand_in(step="ONB-002-D6") is False
    assert sent.sent == []
    assert "Colab did not hand over the notebook" in last_line(capsys)


def test_colab_name_falls_back_to_the_started_notebook(wire, colab):
    colab.blocking_request = lambda *_args, **_kwargs: {"ipynb": {**NOTEBOOK, "metadata": {}}}
    rakiura._session.run_info = {"notebookPath": "onboarding/tutorial_2.ipynb"}
    sent = wire(presigned(), (200, ""), staged())
    assert rakiura.hand_in(step="ONB-002-D6") is True
    assert sent.sent[0]["body"]["fileName"] == "tutorial_2.ipynb"


# ── a saved file (Jupyter, VS Code) ──────────────────────────────────────────


def test_file_is_handed_in_for_a_part_of_the_current_run(wire, notebook_file, capsys):
    rakiura._session.run_id = "run_1"
    sent = wire(presigned(), (200, ""), staged(message=None))
    assert rakiura.hand_in("exercise-1") is True

    presign, put, stage = sent.sent
    assert presign["body"] == {
        "part": "exercise-1",
        "runId": "run_1",
        "fileName": "tutorial_1.ipynb",
        "sizeBytes": notebook_file.stat().st_size,
    }
    assert put["body"] == notebook_file.read_bytes()
    assert stage["body"] == {"uploadToken": UPLOAD_TOKEN}

    out = capsys.readouterr().out
    assert out.strip().splitlines()[-2:] == [
        'rakiura: "Tutorial 1.ipynb" is on the step, ready to hand in.',
        "rakiura: " + _handin.SAVE_FIRST,
    ]
    assert_nothing_secret(out)


def test_part_defaults_to_the_last_done(wire, notebook_file):
    rakiura._session.run_id = "run_1"
    rakiura._session.last_part = "part-3"
    sent = wire(presigned(), (200, ""), staged())
    assert rakiura.hand_in() is True
    assert sent.sent[0]["body"]["part"] == "part-3"


def test_a_step_carries_the_run_when_there_is_one(wire, notebook_file):
    rakiura._session.run_id = "run_1"
    sent = wire(presigned(), (200, ""), staged())
    assert rakiura.hand_in(step="ONB-002-D6") is True
    assert sent.sent[0]["body"]["runId"] == "run_1"
    assert "part" not in sent.sent[0]["body"]


def test_file_is_found_from_the_path_given_to_start(wire, tmp_path, monkeypatch):
    (tmp_path / "tutorial_3.ipynb").write_text(json.dumps(NOTEBOOK), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    rakiura._session.run_info = {"notebookPath": "tutorial_3.ipynb"}
    sent = wire(presigned(), (200, ""), staged())
    assert rakiura.hand_in(step="ONB-002-D6") is True
    assert sent.sent[0]["body"]["fileName"] == "tutorial_3.ipynb"


def test_no_file_to_read_says_how_to_name_it(wire, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    sent = wire()
    assert rakiura.hand_in(step="ONB-002-D6") is False
    assert sent.sent == []
    assert "could not find this notebook's file" in last_line(capsys)


def test_a_file_that_is_not_a_notebook_is_refused(wire, notebook_file, capsys):
    notebook_file.write_text("not json", encoding="utf-8")
    sent = wire()
    assert rakiura.hand_in(step="ONB-002-D6") is False
    assert sent.sent == []
    assert last_line(capsys) == "rakiura: tutorial_1.ipynb is not a readable notebook. Save it and run this cell again."


def test_a_part_without_a_run_asks_for_start(wire, colab, capsys):
    sent = wire()
    assert rakiura.hand_in("exercise-1") is False
    assert sent.sent == []
    assert "rakiura.start(notebook=" in last_line(capsys)


# ── refusals and failures ────────────────────────────────────────────────────


def test_the_limit_is_25_mb():
    assert _config.NOTEBOOK_MAX_BYTES == 25 * 1024 * 1024


def test_too_big_is_refused_before_calling_the_server(wire, notebook_file, monkeypatch, capsys):
    notebook_file.write_bytes(b" " * (3 * 1024 * 1024))
    monkeypatch.setattr(_handin, "NOTEBOOK_MAX_BYTES", 2 * 1024 * 1024)
    sent = wire()
    assert rakiura.hand_in(step="ONB-002-D6") is False
    assert sent.sent == []
    assert last_line(capsys) == (
        "rakiura: this notebook is 3.0 MB, over the 2 MB limit. "
        "Clear the biggest outputs (images, long printouts), save, and run this cell again."
    )


def test_presign_refused_prints_the_servers_line_and_uploads_nothing(wire, notebook_file, capsys):
    sent = wire(refused(403, "This step isn't open to you."))
    assert rakiura.hand_in(step="ONB-002-D6") is False
    assert sent.paths() == ["POST /notebooks/presign"]
    assert last_line(capsys) == "rakiura: This step isn't open to you."


def test_storage_refusing_the_upload_never_stages(wire, notebook_file, capsys):
    sent = wire(presigned(), (403, "<Error>AccessDenied</Error>"))
    assert rakiura.hand_in(step="ONB-002-D6") is False
    assert sent.paths() == ["POST /notebooks/presign", f"PUT {UPLOAD_URL}"]
    out = capsys.readouterr().out
    assert out.strip().splitlines()[-1] == (
        "rakiura: the notebook upload did not go through (HTTP 403). Your notebook is fine; run this cell again."
    )
    assert_nothing_secret(out)


def test_an_upload_that_cannot_connect_never_names_the_address(wire, notebook_file, capsys):
    sent = wire(presigned(), ConnectionError(f"cannot connect to {UPLOAD_URL}"))
    assert rakiura.hand_in(step="ONB-002-D6") is False
    assert len(sent.sent) == 2
    out = capsys.readouterr().out
    assert out.strip().splitlines()[-1] == (
        "rakiura: the notebook upload did not go through (ConnectionError). Your notebook is fine; run this cell again."
    )
    assert_nothing_secret(out)


@pytest.mark.parametrize(
    "url", ["http://uploads.example-storage.com/x", "ftp://uploads.example-storage.com/x", "https:///x", ""]
)
def test_an_upload_address_that_is_not_https_is_never_used(wire, notebook_file, url, capsys):
    sent = wire(presigned(url=url))
    assert rakiura.hand_in(step="ONB-002-D6") is False
    assert sent.paths() == ["POST /notebooks/presign"]
    assert last_line(capsys) == "rakiura: Rakiura gave an upload address that is not https, so nothing was sent."


def test_credentials_are_never_sent_to_the_upload_address(wire, notebook_file):
    headers = {
        "Content-Type": "application/x-ipynb+json",
        "x-amz-meta-run": "run_1",
        "Authorization": f"Bearer {GOOD_KEY}",
        "Cookie": "session=1",
    }
    sent = wire(presigned(headers=headers), (200, ""), staged())
    assert rakiura.hand_in(step="ONB-002-D6") is True
    put_headers = sent.sent[1]["headers"]
    assert {name.lower() for name in put_headers} == {"content-type", "x-amz-meta-run", "user-agent"}


def test_a_presign_reply_without_a_token_sends_nothing(wire, notebook_file, capsys):
    sent = wire((200, {"ok": True, "uploadUrl": UPLOAD_URL, "headers": {}}))
    assert rakiura.hand_in(step="ONB-002-D6") is False
    assert sent.paths() == ["POST /notebooks/presign"]
    assert last_line(capsys) == "rakiura: unexpected reply from Rakiura, so the notebook was not sent."


def test_stage_refused_prints_the_servers_line(wire, notebook_file, capsys):
    sent = wire(presigned(), (200, ""), refused(410, "That upload has expired. Run this cell again."))
    assert rakiura.hand_in(step="ONB-002-D6") is False
    assert len(sent.sent) == 3
    assert last_line(capsys) == "rakiura: That upload has expired. Run this cell again."


def test_offline_is_one_line_and_never_raises(wire, notebook_file, capsys):
    sent = wire(ConnectionError("offline"))
    assert rakiura.hand_in(step="ONB-002-D6") is False
    assert len(sent.sent) == 1
    assert last_line(capsys).startswith("rakiura: could not reach https://labs.rakiura.co (ConnectionError).")


def test_part_and_step_together_are_refused(wire, notebook_file, capsys):
    sent = wire()
    assert rakiura.hand_in("exercise-1", step="ONB-002-D6") is False
    assert sent.sent == []
    assert "a part or a step, not both" in last_line(capsys)


def test_no_part_no_step_and_nothing_done_asks_which(wire, notebook_file, capsys):
    sent = wire()
    assert rakiura.hand_in() is False
    assert sent.sent == []
    assert 'rakiura.hand_in("exercise-1")' in last_line(capsys)


def test_a_bad_part_name_is_refused(wire, notebook_file, capsys):
    sent = wire()
    assert rakiura.hand_in("part 2!") is False
    assert sent.sent == []
    assert "a part name is" in last_line(capsys)


# ── submit=True ──────────────────────────────────────────────────────────────


def test_submit_true_sends_the_step_for_review_with_the_note(wire, notebook_file, capsys):
    submitted = {"ok": True, "deliverable": {"displayId": "ONB-002-D6", "url": "https://labs.rakiura.co/s/1"}}
    sent = wire(presigned(), (200, ""), staged(), (200, {**submitted, "attached": 1}))
    assert rakiura.hand_in(step="ONB-002-D6", submit=True, note="Done, see part 3") is True
    assert sent.paths()[-1] == "POST /submit"
    assert sent.sent[-1]["body"] == {"deliverableRef": "ONB-002-D6", "note": "Done, see part 3"}
    assert last_line(capsys) == (
        "rakiura: sent ONB-002-D6 for review with 1 item. See it here: https://labs.rakiura.co/s/1"
    )


def test_submit_true_for_a_part_submits_that_part(wire, notebook_file):
    rakiura._session.run_id = "run_1"
    submitted = {"ok": True, "deliverable": {"displayId": "ONB-002-D6"}, "attached": 2}
    sent = wire(presigned(), (200, ""), staged(), (200, submitted))
    assert rakiura.hand_in("exercise-1", submit=True) is True
    assert sent.sent[-1]["body"] == {"runId": "run_1", "checkpoint": "exercise-1"}


def test_submit_true_never_submits_when_staging_failed(wire, notebook_file):
    sent = wire(presigned(), (500, ""))
    assert rakiura.hand_in(step="ONB-002-D6", submit=True) is False
    assert "POST /submit" not in sent.paths()


def test_the_upload_goes_through_requests_without_redirects_netrc_or_the_key(monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return types.SimpleNamespace(status_code=200, text="")

    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(request=request))
    rakiura.login(GOOD_KEY, remember=False)
    assert _transport.put_upload(UPLOAD_URL, {"Content-Type": "application/x-ipynb+json"}, b"{}") == 200
    ((method, url, kwargs),) = calls
    assert (method, url) == ("PUT", UPLOAD_URL)
    assert kwargs["data"] == b"{}"
    assert kwargs["allow_redirects"] is False
    assert kwargs["timeout"] == _config.UPLOAD_TIMEOUT_SECONDS
    assert "Authorization" not in kwargs["headers"]
    marker = object()
    assert kwargs["auth"](marker) is marker  # nothing from ~/.netrc is added either


def test_a_long_or_multiline_title_is_cut_to_what_rakiura_takes(wire, notebook_file):
    sent = wire(presigned(), (200, ""), staged())
    assert rakiura.hand_in(step="ONB-002-D6", title="  My\ttutorial\n" + "x" * 300) is True
    title = sent.sent[2]["body"]["title"]
    assert len(title) == _handin.NAME_MAX_CHARS
    assert title.startswith("My tutorial xxx")


def test_a_blank_title_is_left_to_rakiura(wire, notebook_file):
    sent = wire(presigned(), (200, ""), staged())
    assert rakiura.hand_in(step="ONB-002-D6", title=" \n ") is True
    assert sent.sent[2]["body"] == {"uploadToken": UPLOAD_TOKEN}


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Tutorial 1.ipynb", "Tutorial 1.ipynb"),
        ("folder\\Copy of Tutorial.ipynb", "Copy of Tutorial.ipynb"),
        ("a/b/c.ipynb", "c.ipynb"),
        ("bad\x00name.ipynb", "badname.ipynb"),
        ("x" * 300 + ".ipynb", "x" * 194 + ".ipynb"),
        ("notes.txt", None),
        (".ipynb", None),
        ("", None),
        (None, None),
    ],
)
def test_file_names_are_bare_notebook_names_rakiura_takes(name, expected):
    assert _handin._file_name(name) == expected


def test_staged_line_points_at_the_submit_button_on_the_step(wire, notebook_file, capsys):
    rakiura._session.run_id = "run_1"
    url = "https://labs.rakiura.co/lab/deliverables/d-onb-1"
    tail = f"Submit it with rakiura.submit() or from the step page: {url}"
    wire(presigned(), (200, ""), staged(message=f"Your notebook is staged on ONB-002-D6. {tail}"))
    assert rakiura.hand_in("exercise-1") is True
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[-2] == (
        "rakiura: Your notebook is staged on ONB-002-D6. "
        f"To send it for review, press Submit for review on the step: {url}"
    )
    assert "rakiura.submit" not in lines[-2]


def test_a_staged_line_without_the_submit_tail_is_kept_as_it_is():
    message = "This notebook is already part of your submission on ONB-002-D6: https://x/deliverables/d"
    assert _handin._point_at_submit(message) == message

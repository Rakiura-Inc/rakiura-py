"""install(): a lab's package, from Rakiura, into this kernel. The HTTP layer and pip are fakes throughout."""

import json
import subprocess
import sys
import types
from collections.abc import Iterator
from pathlib import Path

import pytest

import rakiura
from rakiura import _install, _login, _transport
from rakiura._transport import Download

from .conftest import FakeApi, serve

GOOD_KEY = "rknb_" + "a" * 64
API = "https://labs.rakiura.co/api/notebook/v1"
WHEEL = "habtrain-0.1.0-py3-none-any.whl"
WHEEL_BYTES = b"PK\x03\x04 a wheel is a zip file"
NOT_IN_LAB = "rakiura: Your Rakiura account isn't in a lab that uses this notebook yet. Ask the lab to add you."


def wheel_reply(name: str = WHEEL, data: bytes = WHEEL_BYTES) -> Download:
    return Download(200, data, {"content-disposition": f'attachment; filename="{name}"'})


def refused(status: int) -> Download:
    return Download(status, json.dumps({"error": "no"}).encode(), {"content-type": "application/json"})


class Fetcher:
    """Stands in for ``_transport._fetch``: records each GET and answers from a queue (or raises)."""

    def __init__(self, *replies: object) -> None:
        self.replies = list(replies)
        self.sent: list[dict] = []

    def __call__(self, url, headers, timeout=None):
        self.sent.append({"url": url, "headers": headers})
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def paths(self) -> list[str]:
        return [request["url"].removeprefix(API) for request in self.sent]


class Pip:
    """Stands in for ``_install._run_pip``: records the command and what the wheel file held when pip ran."""

    def __init__(self, returncode: int = 0, stderr: str = "", error: BaseException | None = None) -> None:
        self.returncode, self.stderr, self.error = returncode, stderr, error
        self.commands: list[list[str]] = []
        self.wheel_paths: list[Path] = []
        self.wheel_bytes: list[bytes] = []

    def __call__(self, command):
        self.commands.append(command)
        path = Path(command[-1].split(" @ file://", 1)[1])
        self.wheel_paths.append(path)
        self.wheel_bytes.append(path.read_bytes())
        if self.error:
            raise self.error
        return subprocess.CompletedProcess(command, self.returncode, stdout="", stderr=self.stderr)


@pytest.fixture
def fetch(monkeypatch, tmp_path):
    """Connected with a key and a throwaway credentials file; returns a function that sets Rakiura's replies."""
    monkeypatch.setenv("RAKIURA_CREDENTIALS", str(tmp_path / "credentials"))
    monkeypatch.delenv("RAKIURA_URL", raising=False)
    rakiura.login(GOOD_KEY, remember=False)

    def answer(*replies):
        fake = Fetcher(*replies)
        monkeypatch.setattr(_transport, "_fetch", fake)
        return fake

    return answer


@pytest.fixture
def pip(monkeypatch):
    fake = Pip()
    monkeypatch.setattr(_install, "_run_pip", fake)
    return fake


@pytest.fixture
def colab(monkeypatch):
    monkeypatch.setenv("COLAB_RELEASE_TAG", "release-colab-20261201")


@pytest.fixture
def lab_package(monkeypatch, tmp_path) -> Iterator[Path]:
    """An installed labpkg 0.3.0: extra "orbits" needs pytest (installed), extra "tess" needs a missing package."""
    dist_info = tmp_path / "site" / "labpkg-0.3.0.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: labpkg\nVersion: 0.3.0\n"
        "Provides-Extra: orbits\nProvides-Extra: tess\n"
        'Requires-Dist: pytest>=1; extra == "orbits"\n'
        "Requires-Dist: not-installed-anywhere>=1; extra == 'tess'\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path / "site"))
    return dist_info


def last_line(capsys) -> str:
    return capsys.readouterr().out.strip().splitlines()[-1]


# ── installing from Rakiura ──────────────────────────────────────────────────


def test_colab_downloads_the_wheel_with_the_key_and_pip_installs_it_with_its_extras(fetch, pip, colab, capsys):
    sent = fetch(wheel_reply())
    assert rakiura.install("habtrain[orbits]") is None
    assert sent.paths() == ["/packages/habtrain/wheel"]
    assert sent.sent[0]["headers"]["Authorization"] == f"Bearer {GOOD_KEY}"
    ((command),) = pip.commands
    assert command[:5] == [sys.executable, "-m", "pip", "install", "-q"]
    assert command[5] == f"habtrain[orbits] @ {pip.wheel_paths[0].as_uri()}"
    assert pip.wheel_paths[0].name == WHEEL  # its real file name, which pip reads the version from
    assert pip.wheel_bytes == [WHEEL_BYTES]
    assert not pip.wheel_paths[0].parent.exists()  # the temporary folder is gone afterwards
    out = capsys.readouterr().out
    assert "rakiura: installing habtrain 0.1.0." in out
    assert out.strip().splitlines()[-1] == "rakiura: habtrain 0.1.0 is installed."
    assert GOOD_KEY not in out


def test_without_extras_pip_gets_the_bare_name(fetch, pip, colab):
    fetch(wheel_reply())
    rakiura.install("habtrain")
    assert pip.commands[0][-1].startswith("habtrain @ file://")


def test_several_extras_and_spaces(fetch, pip, colab):
    fetch(wheel_reply())
    rakiura.install(" habtrain[ orbits , tess ] ")
    assert pip.commands[0][-1].startswith("habtrain[orbits,tess] @ file://")


def test_the_name_in_the_address_is_normalized(fetch, pip, colab):
    sent = fetch(wheel_reply("Lab_Pkg-1.0-py3-none-any.whl"))
    rakiura.install("Lab_Pkg")
    assert sent.paths() == ["/packages/lab-pkg/wheel"]
    assert pip.commands[0][-1].startswith("Lab_Pkg @ file://")


def test_running_it_again_installs_again(fetch, pip, colab):
    fetch(wheel_reply(), wheel_reply())
    rakiura.install("habtrain[orbits]")
    rakiura.install("habtrain[orbits]")
    assert len(pip.commands) == 2


def test_not_connected_it_signs_in_first(monkeypatch, tmp_path, pip, colab, capsys):
    monkeypatch.setenv("RAKIURA_CREDENTIALS", str(tmp_path / "credentials"))
    monkeypatch.setattr(_login.time, "sleep", lambda _s: None)
    device = {
        "ok": True,
        "deviceCode": "d",
        "userCode": "WXYZ",
        "verificationUri": "https://labs.rakiura.co/oauth/device",
    }
    token = {"ok": True, "key": GOOD_KEY, "member": {"name": "Ada"}, "lab": {"name": "Habitability"}}
    replies = [device, token]

    def send(*_args, **_kwargs):
        return 200, json.dumps(replies.pop(0))

    monkeypatch.setattr(_transport, "_send", send)
    sent = Fetcher(wheel_reply())
    monkeypatch.setattr(_transport, "_fetch", sent)
    rakiura.install("habtrain[orbits]")
    assert sent.sent[0]["headers"]["Authorization"] == f"Bearer {GOOD_KEY}"
    out = capsys.readouterr().out
    assert "click Allow" in out
    assert "connected as Ada in Habitability" in out
    assert len(pip.commands) == 1


def test_a_sign_in_that_fails_says_to_connect_and_installs_nothing(monkeypatch, tmp_path, pip, colab, capsys):
    monkeypatch.setenv("RAKIURA_CREDENTIALS", str(tmp_path / "credentials"))
    monkeypatch.setattr(_transport, "_send", lambda *_a, **_k: (500, json.dumps({"error": {"message": "down"}})))
    sent = Fetcher()
    monkeypatch.setattr(_transport, "_fetch", sent)
    rakiura.install("habtrain")
    assert sent.sent == []
    assert pip.commands == []
    assert (
        last_line(capsys)
        == "rakiura: habtrain comes from Rakiura, so connect first: run this cell again and click Allow."
    )


# ── when Rakiura says no ─────────────────────────────────────────────────────


def test_401_says_how_to_connect_again_and_forgets_the_key(fetch, pip, colab, capsys):
    fetch(refused(401))
    rakiura.install("habtrain")
    assert pip.commands == []
    line = last_line(capsys)
    assert line.startswith("rakiura: Rakiura did not accept this notebook's key")
    assert "rakiura.login() with no key" in line  # the key came from an argument here
    assert GOOD_KEY not in line
    assert rakiura._session.key is None  # the next run of the cell signs in afresh


@pytest.mark.parametrize(("source", "advice"), [("colab", "Remove RAKIURA_KEY"), ("device", "to connect again.")])
def test_401_advice_depends_on_where_the_key_came_from(fetch, pip, colab, capsys, source, advice):
    fetch(refused(401))
    rakiura._session.key_source = source
    rakiura.install("habtrain")
    assert advice in last_line(capsys)


def test_403_passes_rakiuras_own_message_through(fetch, pip, colab, capsys):
    message = "Your account isn't in a lab that uses this notebook yet."
    body = json.dumps({"ok": False, "error": {"code": "forbidden", "message": message}}).encode()
    fetch(Download(403, body, {"content-type": "application/json"}))
    rakiura.install("habtrain")
    assert pip.commands == []
    assert last_line(capsys) == f"rakiura: {message}"


def test_a_server_message_is_kept_to_one_short_line(fetch, pip, colab, capsys):
    body = json.dumps({
        "ok": False,
        "error": {"code": "rate_limited", "message": "Too many\n\x1b[31mtries " + "x" * 900},
    })
    fetch(Download(429, body.encode(), {"retry-after": "10"}))
    rakiura.install("habtrain")
    line = last_line(capsys)
    assert line.startswith("rakiura: Too many [31mtries x")
    assert "\x1b" not in line
    assert len(line) <= len("rakiura: ") + _install.SERVER_MESSAGE_MAX_CHARS


def test_403_says_ask_the_lab(fetch, pip, colab, capsys):
    fetch(refused(403))
    rakiura.install("habtrain")
    assert pip.commands == []
    assert last_line(capsys) == NOT_IN_LAB
    assert rakiura._session.key == GOOD_KEY


def test_404_names_the_package(fetch, pip, colab, capsys):
    fetch(refused(404))
    rakiura.install("habtrian")
    assert last_line(capsys) == "rakiura: Rakiura has no package called habtrian. Check the name, or ask the lab."


def test_another_status_says_wait_and_run_again(fetch, pip, colab, capsys):
    fetch(Download(503, b"<html>busy</html>", {}))
    rakiura.install("habtrain")
    assert (
        last_line(capsys)
        == "rakiura: Rakiura could not send habtrain (HTTP 503). Wait a minute and run this cell again."
    )


def test_retry_after_says_how_long_to_wait(fetch, pip, colab, capsys):
    fetch(Download(503, b"", {"retry-after": "30"}))
    rakiura.install("habtrain")
    assert last_line(capsys) == (
        "rakiura: Rakiura could not send habtrain (HTTP 503). Wait 30 seconds and run this cell again."
    )


def test_too_large_does_not_say_try_again(fetch, pip, colab, capsys):
    fetch(Download(502, b"", {}))
    rakiura.install("habtrain")
    assert last_line(capsys) == "rakiura: habtrain is too large for Rakiura to send. Tell the lab's PI."


def test_a_redirect_is_not_followed_or_installed(fetch, pip, colab, capsys):
    fetch(Download(302, b"", {"location": "https://elsewhere.example.com/x.whl"}))
    rakiura.install("habtrain")
    assert pip.commands == []
    assert (
        last_line(capsys) == "rakiura: https://labs.rakiura.co answered with a redirect, so habtrain was not installed."
    )


def test_offline_is_one_line_and_never_raises(fetch, pip, colab, capsys):
    fetch(ConnectionError(f"secret detail {GOOD_KEY}"))
    rakiura.install("habtrain")
    out = capsys.readouterr().out
    assert out.strip().splitlines()[-1] == (
        "rakiura: could not reach https://labs.rakiura.co (ConnectionError). habtrain was not installed. "
        "Check the internet connection and run this cell again."
    )
    assert GOOD_KEY not in out
    assert pip.commands == []


@pytest.mark.parametrize(
    "reply",
    [
        Download(200, WHEEL_BYTES, {}),  # no file name
        wheel_reply("habtrain.zip"),  # not a wheel's name
        wheel_reply("othertool-0.1.0-py3-none-any.whl"),  # another package
        wheel_reply(data=b'{"ok": true}'),  # not a zip file
    ],
)
def test_a_reply_that_is_not_this_packages_wheel_is_not_installed(fetch, pip, colab, capsys, reply):
    fetch(reply)
    rakiura.install("habtrain")
    assert pip.commands == []
    assert last_line(capsys) == "rakiura: unexpected reply from https://labs.rakiura.co, so habtrain was not installed."


def test_folders_in_the_file_name_are_dropped(fetch, pip, colab, tmp_path):
    fetch(wheel_reply(f"../../{WHEEL}"))
    rakiura.install("habtrain")
    assert pip.wheel_paths[0].name == WHEEL
    assert pip.wheel_paths[0].parent.name.startswith("rakiura-")  # inside the temporary folder


# ── when pip says no ─────────────────────────────────────────────────────────


def test_no_room_for_the_wheel_is_one_line(fetch, pip, colab, monkeypatch, capsys):
    fetch(wheel_reply())

    def disk_full(self, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_bytes", disk_full)
    rakiura.install("habtrain")
    assert pip.commands == []
    assert last_line(capsys) == "rakiura: could not install habtrain (OSError). Run this cell again."


def test_pip_does_not_get_the_key_from_the_environment(monkeypatch):
    seen = {}

    def run(command, **options):
        seen.update(options)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setenv("RAKIURA_KEY", GOOD_KEY)
    monkeypatch.setattr(subprocess, "run", run)
    _install._run_pip(["pip"])
    assert "RAKIURA_KEY" not in seen["env"]
    assert seen["env"].get("PATH") == __import__("os").environ.get("PATH")


def test_a_pip_failure_prints_its_last_line(fetch, monkeypatch, colab, capsys):
    fetch(wheel_reply())
    failing = Pip(1, "Collecting x\nERROR: No matching distribution found for orbitize>=3.4\n")
    monkeypatch.setattr(_install, "_run_pip", failing)
    rakiura.install("habtrain[orbits]")
    assert last_line(capsys) == (
        "rakiura: pip could not install habtrain: ERROR: No matching distribution found for orbitize>=3.4"
    )


def test_a_pip_that_never_finishes_is_stopped(fetch, monkeypatch, colab, capsys):
    fetch(wheel_reply())
    monkeypatch.setattr(_install, "_run_pip", Pip(error=subprocess.TimeoutExpired("pip", 1)))
    rakiura.install("habtrain")
    assert last_line(capsys) == "rakiura: installing habtrain took too long, so it was stopped. Run this cell again."


def test_stopping_the_cell_during_pip_is_one_line(fetch, monkeypatch, colab, capsys):
    fetch(wheel_reply())
    monkeypatch.setattr(_install, "_run_pip", Pip(error=KeyboardInterrupt()))
    rakiura.install("habtrain")
    assert last_line(capsys) == "rakiura: installing habtrain was stopped. Run this cell again to install it."


# ── already installed (a codespace, uv on a laptop) ─────────────────────────


@pytest.mark.parametrize("spec", ["labpkg", "labpkg[orbits]", "labpkg>=0.2", "labpkg[orbits]>=0.3,<1"])
def test_outside_colab_an_installed_package_is_left_as_it_is(fetch, pip, lab_package, capsys, spec):
    sent = fetch()
    rakiura.install(spec)
    assert sent.sent == []
    assert pip.commands == []
    assert last_line(capsys) == "rakiura: labpkg 0.3.0 is already installed."


@pytest.mark.parametrize(
    ("spec", "requirement"),
    [
        ("labpkg[tess]", "labpkg[tess]"),  # an extra whose requirement is missing
        ("labpkg[gpu]", "labpkg[gpu]"),  # an extra the installed copy does not declare
        ("labpkg>=0.4", "labpkg"),  # too old; pip gets no version, it installs what Rakiura sent
        ("labpkg==0.2", "labpkg"),
    ],
)
def test_outside_colab_a_missing_extra_or_another_version_is_downloaded(fetch, pip, lab_package, spec, requirement):
    sent = fetch(wheel_reply("labpkg-0.4.0-py3-none-any.whl"))
    rakiura.install(spec)
    assert sent.paths() == ["/packages/labpkg/wheel"]
    assert pip.commands[0][-1].split(" @ ")[0] == requirement


def test_in_colab_an_installed_package_is_downloaded_again(fetch, pip, lab_package, colab):
    sent = fetch(wheel_reply("labpkg-0.4.0-py3-none-any.whl"))
    rakiura.install("labpkg")
    assert sent.paths() == ["/packages/labpkg/wheel"]


def test_a_version_needs_the_packaging_library_to_skip(fetch, pip, lab_package, monkeypatch):
    monkeypatch.setitem(sys.modules, "packaging.specifiers", None)  # import -> ImportError
    sent = fetch(wheel_reply("labpkg-0.4.0-py3-none-any.whl"))
    rakiura.install("labpkg>=0.2")
    assert len(sent.sent) == 1  # could not check the version, so it downloads to be sure


# ── what a spec looks like ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "spec",
    [
        "",
        "   ",
        "habtrain[or bits]",
        "habtrain[orbits",
        "../habtrain",
        "habtrain @ https://github.com/Rakiura-Inc/limits-of-habitability",
        "habtrain; python_version > '3'",
        "-r requirements.txt",
        "habtrain[orbits]>=",
        42,
        None,
    ],
)
def test_a_spec_that_is_not_a_package_never_reaches_rakiura(fetch, pip, colab, capsys, spec):
    sent = fetch()
    rakiura.install(spec)
    assert sent.sent == []
    assert pip.commands == []
    assert last_line(capsys).startswith("rakiura: name the package to install")


# ── the HTTP layer ───────────────────────────────────────────────────────────


class _Wheel(FakeApi):
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's name
        self.record()
        if self.headers.get("Authorization") != f"Bearer {GOOD_KEY}":
            self.reply(401, {"error": "bad key"})
            return
        if self.path.endswith("/packages/habtrain/wheel"):
            self.reply_raw(200, WHEEL_BYTES, {"Content-Disposition": f'attachment; filename="{WHEEL}"'})
            return
        self.reply(404, {"error": "no such package"})


@pytest.fixture
def wheel_server(monkeypatch) -> Iterator[str]:
    _Wheel.received = []
    monkeypatch.setitem(sys.modules, "requests", None)  # urllib, as without requests installed
    yield from serve(_Wheel)


def test_urllib_brings_the_bytes_and_the_file_name(wheel_server, pip, colab, monkeypatch, tmp_path):
    monkeypatch.setenv("RAKIURA_CREDENTIALS", str(tmp_path / "credentials"))
    rakiura.login(GOOD_KEY, url=wheel_server, remember=False)
    rakiura.install("habtrain")
    assert [request[1] for request in _Wheel.received] == ["/api/notebook/v1/packages/habtrain/wheel"]
    assert pip.wheel_bytes == [WHEEL_BYTES]
    assert pip.wheel_paths[0].name == WHEEL


def test_urllib_hands_back_an_error_status_with_its_headers(wheel_server, monkeypatch, tmp_path):
    monkeypatch.setenv("RAKIURA_CREDENTIALS", str(tmp_path / "credentials"))
    rakiura.login(GOOD_KEY, url=wheel_server, remember=False)
    reply = _transport.keyed_download("/packages/nothing/wheel")
    assert reply.status == 404
    assert json.loads(reply.data) == {"error": "no such package"}
    assert reply.headers["content-type"] == "application/json"


def test_requests_is_told_not_to_redirect_and_not_to_use_netrc(monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return types.SimpleNamespace(status_code=200, content=WHEEL_BYTES, headers={"Content-Disposition": "x"})

    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(request=request))
    reply = _transport._fetch("https://labs.rakiura.co/x", {"A": "b"})
    assert reply == Download(200, WHEEL_BYTES, {"content-disposition": "x"})
    ((method, url, kwargs),) = calls
    assert (method, url) == ("GET", "https://labs.rakiura.co/x")
    assert kwargs["allow_redirects"] is False
    assert kwargs["timeout"] == 120
    marker = object()
    assert kwargs["auth"](marker) is marker

"""install(): pip-install a lab's own package, which Rakiura hands to the lab's signed-in members.

A lab can keep the package its notebooks use in a private repository. Rakiura
serves that package's wheel to members of a lab that uses it, so a notebook's
setup cell installs it with the member's key instead of from GitHub:

    rakiura.install("habtrain[orbits]")

The wheel is saved under its own file name in a temporary folder, installed
with this kernel's pip, and the folder removed. Outside Colab (a codespace, a
laptop with uv), a package that is already installed, with its extras, is left
as it is and nothing is downloaded.
"""

import importlib
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from urllib.parse import quote

from ._api import download
from ._environment import environment
from ._session import RakiuraError, fail, say, session
from ._transport import FIRST_ERROR_STATUS, FIRST_REDIRECT_STATUS, Download

_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_SPECIFIER = r"(?:===|==|!=|<=|>=|~=|<|>)\s*[A-Za-z0-9.*+!_-]+"
# A package as pip writes it: a name, extras in brackets, then version specifiers ("habtrain[orbits]>=0.2").
_SPEC_RE = re.compile(
    rf"^(?P<name>{_NAME})\s*(?:\[(?P<extras>[^\]]*)\])?\s*(?P<version>{_SPECIFIER}(?:\s*,\s*{_SPECIFIER})*)?$"
)
_EXTRA_RE = re.compile(rf"^{_NAME}$")
# A wheel's file name: name-version(-build)?-python-abi-platform.whl (PEP 427).
_WHEEL_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9_.]+)-(?P<version>[A-Za-z0-9_.!+]+)(?:-\d[\w.]*)?-[\w.]+-[\w.]+-[\w.]+\.whl$"
)
_FILENAME_RE = re.compile(r"""filename\s*=\s*"?([^";]+)"?""", re.IGNORECASE)
# The marker of a requirement that only an extra brings in, as in 'orbitize>=3.4; extra == "orbits"'.
_EXTRA_MARKER_RE = re.compile(r"""\bextra\s*==\s*["']([^"']+)["']""")
_REQUIREMENT_NAME_RE = re.compile(rf"^\s*({_NAME})")
ZIP_MAGIC = b"PK\x03\x04"  # every wheel is a zip file
# orbitize! and the like are built from source in Colab, which takes minutes; a stuck pip is stopped after this.
PIP_TIMEOUT_SECONDS = 30 * 60
RUN_AGAIN = "run this cell again"
# 502 is how Rakiura says a package is over its size limit (too_large); 413 is the usual status for it.
TOO_LARGE_STATUSES = frozenset({HTTPStatus.REQUEST_ENTITY_TOO_LARGE, HTTPStatus.BAD_GATEWAY})
SERVER_MESSAGE_MAX_CHARS = 300  # Rakiura's messages are one sentence; anything longer is cut
# pip and the build steps of an extra's dependencies have no use for the notebook key.
KEY_ENVIRONMENT_VARIABLE = "RAKIURA_KEY"
ENVIRONMENT_KEY_SOURCES = ("env", "colab")  # login() read the key from RAKIURA_KEY; it would read it again


@dataclass(frozen=True)
class Package:
    """What to install: a name, its extras and, optionally, the versions that will do."""

    name: str
    extras: tuple[str, ...] = ()
    version: str | None = None  # a specifier such as ">=0.2", checked only against an installed copy

    @property
    def requirement_name(self) -> str:
        """``name[extra,extra]``, as pip takes it."""
        return f"{self.name}[{','.join(self.extras)}]" if self.extras else self.name


def install(spec: str) -> None:
    """Install a lab's package from Rakiura, for example ``rakiura.install("habtrain[orbits]")``.

    Connects first if this notebook is not connected yet (open the link it
    prints and click Allow). Rakiura sends the package only to members of a
    lab that uses it. Outside Colab, a package that is already installed with
    those extras (and, with a version such as ``"habtrain>=0.2"``, at a
    version that will do) is left as it is. Running it again is harmless.
    Like every call here, it prints a line instead of raising.
    """
    package = _parse(spec)
    if package is None:
        return
    if environment() != "colab":
        installed = _installed_version(package)
        if installed:
            say(f"rakiura: {package.name} {installed} is already installed.")
            return
    reply = _fetch(package)
    if reply is None:
        return
    wheel_name = _wheel_name(reply, package)
    if wheel_name is None:
        return
    _pip_install(package, wheel_name, reply.data)


def _parse(spec: object) -> Package | None:
    """The package ``spec`` names, or None after saying what a spec looks like."""
    match = _SPEC_RE.match(spec.strip()) if isinstance(spec, str) else None
    extras = [extra.strip() for extra in (match.group("extras") or "").split(",")] if match else []
    extras = [extra for extra in extras if extra]
    if match is None or not all(_EXTRA_RE.match(extra) for extra in extras):
        fail('rakiura: name the package to install, with any extras, for example rakiura.install("habtrain[orbits]").')
        return None
    version = re.sub(r"\s+", "", match.group("version") or "") or None
    return Package(match.group("name"), tuple(extras), version)


def _normalized(name: str) -> str:
    """A package name as package indexes compare them (PEP 503): lower case, runs of - _ . as one -."""
    return re.sub(r"[-_.]+", "-", name).lower()


# ── already installed? ───────────────────────────────────────────────────────


def _installed_version(package: Package) -> str | None:
    """The installed version when it will do: the right version, with every extra's requirements installed."""
    try:
        installed = importlib.metadata.version(package.name)
    except importlib.metadata.PackageNotFoundError:
        return None
    if package.version and not _satisfies(installed, package.version):
        return None
    if not all(_extra_installed(package.name, extra) for extra in package.extras):
        return None
    return installed


def _satisfies(version: str, specifier: str) -> bool:
    """True when ``version`` meets ``specifier``. Without the packaging library, False: download to be sure."""
    try:
        from packaging.specifiers import SpecifierSet  # there wherever pip is, but not always importable
        from packaging.version import Version
    except ImportError:
        return False
    try:
        return Version(version) in SpecifierSet(specifier)
    except ValueError:  # InvalidVersion and InvalidSpecifier are both ValueErrors
        return False


def _extra_installed(name: str, extra: str) -> bool:
    """True when the package declares ``extra`` and everything that extra brings in is installed."""
    metadata = importlib.metadata.metadata(name)
    if _normalized(extra) not in {_normalized(declared) for declared in metadata.get_all("Provides-Extra") or []}:
        return False
    for requirement in importlib.metadata.requires(name) or []:
        requirement_name, _, marker = requirement.partition(";")
        extras = {_normalized(found) for found in _EXTRA_MARKER_RE.findall(marker)}
        found = _REQUIREMENT_NAME_RE.match(requirement_name)
        if _normalized(extra) in extras and found and not _distribution_installed(found.group(1)):
            return False
    return True


def _distribution_installed(name: str) -> bool:
    try:
        importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        return False
    return True


# ── getting it from Rakiura ──────────────────────────────────────────────────


def _fetch(package: Package) -> Download | None:
    """Rakiura's reply carrying the wheel, or None after saying, in plain words, why there is none."""
    try:
        reply, key_source = download(f"/packages/{quote(_normalized(package.name), safe='')}/wheel")
    except RakiuraError as exc:
        if exc.code == "not_connected":
            fail(f"rakiura: {package.name} comes from Rakiura, so connect first: {RUN_AGAIN} and click Allow.")
        elif exc.code == "unreachable":
            fail(f"{exc} {package.name} was not installed. Check the internet connection and {RUN_AGAIN}.")
        else:
            fail(str(exc))
        return None
    if reply.status == HTTPStatus.OK:
        return reply
    if reply.status == HTTPStatus.UNAUTHORIZED:
        fail(_key_refused(key_source))
    else:
        fail(_refusal(reply, package.name))
    return None


def _key_refused(key_source: str | None) -> str:
    """The line for a 401, saying how to connect again given where the refused key came from."""
    refused = "rakiura: Rakiura did not accept this notebook's key: it has expired or was revoked."
    if key_source in ENVIRONMENT_KEY_SOURCES:
        return f"{refused} Remove RAKIURA_KEY from Colab's Secrets panel or the environment, then {RUN_AGAIN}."
    if key_source == "argument":
        return f"{refused} Run rakiura.login() with no key to connect with one click, then {RUN_AGAIN}."
    return f"{refused} {RUN_AGAIN.capitalize()} to connect again."


def _refusal(reply: Download, name: str) -> str:
    """The line to print when Rakiura does not send the package: Rakiura's own message when it gave one."""
    status = reply.status
    if FIRST_REDIRECT_STATUS <= status < FIRST_ERROR_STATUS:
        return f"rakiura: {session.url} answered with a redirect, so {name} was not installed."
    message = _server_message(reply.data)
    if message:
        return message if message.startswith("rakiura:") else f"rakiura: {message}"
    if status == HTTPStatus.FORBIDDEN:
        return "rakiura: Your Rakiura account isn't in a lab that uses this notebook yet. Ask the lab to add you."
    if status == HTTPStatus.NOT_FOUND:
        return f"rakiura: Rakiura has no package called {name}. Check the name, or ask the lab."
    if status in TOO_LARGE_STATUSES:
        return f"rakiura: {name} is too large for Rakiura to send. Tell the lab's PI."
    wait = reply.headers.get("retry-after", "").strip()
    wait = f"{wait} seconds" if wait.isdigit() else "a minute"
    return f"rakiura: Rakiura could not send {name} (HTTP {status}). Wait {wait} and {RUN_AGAIN}."


def _server_message(data: bytes) -> str | None:
    """The ``error.message`` of Rakiura's JSON refusal, as one short line; None when there is none."""
    try:
        payload = json.loads(data.decode("utf-8"))
    except ValueError:  # not UTF-8, or not JSON (an HTML error page from a proxy)
        return None
    error = payload.get("error") if isinstance(payload, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(message, str):
        return None
    line = " ".join("".join(c if c.isprintable() else " " for c in message).split())
    return line[:SERVER_MESSAGE_MAX_CHARS] or None


def _wheel_name(reply: Download, package: Package) -> str | None:
    """The wheel's own file name, from the reply, when the reply is a wheel of this package; else None."""
    found = _FILENAME_RE.search(reply.headers.get("content-disposition", ""))
    file_name = found.group(1).strip().replace("\\", "/").rsplit("/", 1)[-1] if found else ""
    wheel = _WHEEL_RE.match(file_name)
    if wheel and _normalized(wheel.group("name")) == _normalized(package.name) and reply.data.startswith(ZIP_MAGIC):
        return file_name
    fail(f"rakiura: unexpected reply from {session.url}, so {package.name} was not installed.")
    return None


# ── installing it ────────────────────────────────────────────────────────────


def _pip_install(package: Package, wheel_name: str, data: bytes) -> None:
    """Install the wheel, with the package's extras, into this kernel's Python."""
    version = wheel_name.split("-")[1]
    say(f"rakiura: installing {package.name} {version}.")
    try:
        with tempfile.TemporaryDirectory(prefix="rakiura-") as folder:
            path = Path(folder) / wheel_name
            path.write_bytes(data)
            requirement = f"{package.requirement_name} @ {path.as_uri()}"
            done = _run_pip([sys.executable, "-m", "pip", "install", "-q", requirement])
    except subprocess.TimeoutExpired:
        fail(f"rakiura: installing {package.name} took too long, so it was stopped. {RUN_AGAIN.capitalize()}.")
        return
    except KeyboardInterrupt:
        fail(f"rakiura: installing {package.name} was stopped. {RUN_AGAIN.capitalize()} to install it.")
        return
    except OSError as exc:  # no room for the wheel, or no pip to run
        fail(f"rakiura: could not install {package.name} ({exc.__class__.__name__}). {RUN_AGAIN.capitalize()}.")
        return
    if done.returncode != 0:
        fail(f"rakiura: pip could not install {package.name}: {_last_line(done.stderr or done.stdout)}")
        return
    importlib.invalidate_caches()  # so this kernel finds the new package without a restart
    say(f"rakiura: {package.name} {version} is installed.")


def _run_pip(command: list[str]) -> subprocess.CompletedProcess[str]:
    """Run pip, its output captured; raises TimeoutExpired when it runs far too long."""
    # The name and extras were checked by _parse; the path is our own temporary file.
    env = {name: value for name, value in os.environ.items() if name != KEY_ENVIRONMENT_VARIABLE}
    return subprocess.run(  # noqa: S603 - see above
        command, capture_output=True, text=True, timeout=PIP_TIMEOUT_SECONDS, check=False, env=env
    )


def _last_line(output: str) -> str:
    """pip's last non-empty line, usually the reason it stopped."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else "no reason given."

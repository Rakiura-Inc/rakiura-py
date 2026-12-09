# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/).

## Unreleased

Nothing yet.

## 0.5.2 - 2026-12-08

### Changed

- After `rakiura.hand_in(...)`, the line that says the notebook is on the step now ends by pointing at
  the step's **Submit for review** button and its link, instead of "Submit it with rakiura.submit() or
  from the step page".

## 0.5.1 - 2026-12-07

### Changed

- In a notebook, the sign-in link is now a highlighted box with a "Connect this notebook to Rakiura"
  button and the code to check, so it is hard to miss. The printed line stays for terminals and logs.

## 0.5.0 - 2026-12-07

### Added

- `rakiura.install(spec)`, for example `rakiura.install("habtrain[orbits]")`, installs a lab's own
  package from Rakiura, so a lab can keep that package in a private repository. It connects first
  if needed (the one-click sign-in), downloads the wheel with the notebook key
  (`GET /packages/<name>/wheel`), saves it under its own file name in a temporary folder and runs
  `python -m pip install -q "<name>[extras] @ file://<path>"` in the notebook's Python. Rakiura
  refusing (signed out, not in a lab that uses the package, no such package), being offline or pip
  failing each print one plain line, Rakiura's own message when it sends one; nothing raises. pip
  runs without `RAKIURA_KEY` in its environment. Outside Colab, a package already installed
  with those extras (and at a version that meets one given, as in `"habtrain>=0.2"`) is left as it
  is, so a codespace or a uv checkout downloads nothing.

## 0.4.0 - 2026-12-04

### Added

- `rakiura.hand_in(part=None, *, step=None, title=None, submit=False, note=None)` puts a copy of
  the notebook, outputs included, on its step, so a notebook from a private repository or a Drive
  copy can be handed in without a GitHub link. In Colab it reads the live notebook; in Jupyter
  and VS Code it reads the saved file and reminds you to save first. Up to 25 MB, checked before
  anything is sent. The notebook is uploaded straight to storage at an https address Rakiura signs
  for it (`POST /notebooks/presign`), with no key or cookie sent there, then added to the step
  (`POST /notebooks/stage`). `submit=True` then sends the step for review, as `rakiura.submit()`.
  Like every call, it prints one line and returns False instead of raising.
- pip-audit and OpenSSF Scorecard workflows, SECURITY.md (private vulnerability reports),
  CONTRIBUTING.md, CODEOWNERS and `.copier-answers.yml` for template updates.

### Changed

- CI calls Rakiura-Inc's shared workflows (tests, git hooks, release) instead of carrying its own
  steps. A release now also records build provenance for the wheel and sdist.
- Lint now limits function complexity (ruff C901 and PLR rules), as in the Rakiura template.

## 0.3.1 - 2026-11-03

### Fixed

- Lab helpers again find a key saved in Colab Secrets or a credentials file. `rakiura._colab_secret()`
  and `rakiura._credentials_path()`, which nmrtrain and habtrain call and 0.3.0 removed, are back
  with their 0.2.0 behaviour, and a contract test keeps them from being removed again.

## 0.3.0 - 2026-11-03

Nothing changes for a notebook: `rakiura.start`, `done`, `stage_text`, `submit`, the one-click
Allow sign-in and the `RAKIURA_KEY` secret work exactly as before, with the same messages.

### Changed

- Needs Python 3.11 or later; tested on 3.11, 3.12, 3.13, 3.14 and 3.15. Python 3.9 and 3.10
  have reached end of life and are no longer supported. Colab runs 3.12.
- The code is split into small modules (sign-in, runs, steps, staging, HTTP, saved key) instead
  of one 1,100-line file. The public names are unchanged and still import from `rakiura`.
- Built with hatchling instead of setuptools; developed with uv.
- A credentials file with an expiry time that has no time zone no longer raises; the key is used.

### Added

- CI on every pull request: tests on Python 3.11 to 3.15 (in parallel and in random order), the
  built wheel installed in a clean venv and tested, ruff, ty, and the git hooks (pre-commit).
- A release workflow: pushing a `v*` tag builds the wheel and sdist and attaches them to a GitHub
  Release.
- Renovate configuration for dependency updates.
- More tests, including unit tests with the HTTP layer mocked.

## 0.2.0 - 2026-10-18

- One-click sign-in (`rakiura.start()` prints a link; click Allow), runs with notebook, repository
  and commit, `done()` and `submit()`.

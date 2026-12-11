"""Sellbird — the open-source outreach platform that runs on your Claude or Codex subscription."""

import sys

# Fail with a sentence someone can act on, not a SyntaxError from deep inside
# a module. `python3 -m venv` on macOS builds from the system 3.9, so this is
# the single most likely first-run problem. pip's requires-python check stops
# an install on an old Python, but not `python3 -m sellbird` run from a clone,
# so the minimum is checked here too.
MIN_PYTHON = (3, 11)
if sys.version_info < MIN_PYTHON:  # pragma: no cover - version guard
    raise RuntimeError(
        f"Sellbird needs Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+, but this is "
        f"{sys.version_info.major}.{sys.version_info.minor} "
        f"({sys.executable}). On macOS `python3` is the system 3.9 — rebuild "
        f"the venv from a newer Python:\n"
        f"    brew install python@3.13\n"
        f"    rm -rf .venv && $(brew --prefix)/bin/python3.13 -m venv .venv\n"
        f"    source .venv/bin/activate && pip install -e ."
    )


def _adopt_legacy_env() -> list[str]:
    # Imported here rather than at the top so an old Python stops at the
    # version guard above, never inside sellbird.legacy or what it imports.
    from sellbird.legacy import adopt_legacy_env

    return adopt_legacy_env()


# Sellbird used to be called Harvey. Honour HARVEY_* settings before any
# module reads its SELLBIRD_* counterpart at import time (see sellbird/legacy.py).
LEGACY_ENV = _adopt_legacy_env()

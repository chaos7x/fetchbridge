"""Gemeinsame Test-Infrastruktur für das fetchbridge-Package (src/fetchbridge/)."""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


@pytest.fixture(scope="session")
def config():
    from fetchbridge import config
    return config


@pytest.fixture(scope="session")
def mover():
    from fetchbridge import mover
    return mover


@pytest.fixture(scope="session")
def healthcheck():
    from fetchbridge import healthcheck
    return healthcheck


@pytest.fixture(scope="session")
def inotify_tree():
    from fetchbridge import inotify_tree
    return inotify_tree


@pytest.fixture(scope="session")
def daemon():
    from fetchbridge import daemon
    return daemon


@pytest.fixture(scope="session")
def logging_setup():
    from fetchbridge import logging_setup
    return logging_setup


@pytest.fixture(autouse=True)
def reset_mover_state():
    """mover merkt sich Dateien modulweit - zwischen Tests zurücksetzen."""
    from fetchbridge import mover
    yield
    for name in ("_copied", "_pending"):
        getattr(mover, name, set()).clear()

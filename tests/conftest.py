"""Point the app at a throwaway data folder before anything imports it."""

import os
import tempfile

os.environ["CHARTBOT_DATA_DIR"] = tempfile.mkdtemp(prefix="chartbot-tests-")
os.environ["OLLAMA_HOST"] = "http://127.0.0.1:1"  # no model: test the built-in answers

import pytest

from init_event_db import init_database


@pytest.fixture(autouse=True)
def fresh_database():
    init_database()

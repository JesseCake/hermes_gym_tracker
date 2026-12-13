"""Import the plugin as a package (``hermes_gym_tracker``, or whatever the folder is called)."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
PKG = ROOT.name


def plugin(module: str):
    return importlib.import_module(f"{PKG}.{module}")


class FakeHelper:
    """Stands in for the model: answers with the next scripted JSON, and keeps what it was sent."""

    def __init__(self):
        self.answers: list = []
        self.sent: list[list[dict]] = []

    def __call__(self, messages):
        self.sent.append(messages)
        if not self.answers:
            raise AssertionError("the helper was called without a scripted answer")
        answer = self.answers.pop(0)
        return answer if isinstance(answer, str) else "<think>hmm</think>\n" + json.dumps(answer)


@pytest.fixture
def helper():
    return FakeHelper()


@pytest.fixture
def gym(tmp_path, helper):
    people = plugin("people")
    tracker = plugin("tracker")
    (tmp_path / "people.yaml").write_text(
        "people:\n  jesse:\n    name: Jesse\n    profiles: [default]\n    accounts: ['telegram:111']\n"
        "  dean:\n    name: Dean\n    profiles: [supernova---dean]\n")
    t = tracker.Tracker(tmp_path / "gym", people.People(tmp_path / "people.yaml"), ask=helper)
    yield t
    t.store.close()


@pytest.fixture
def jesse(gym):
    return gym.people.find("Jesse")


@pytest.fixture
def dean(gym):
    return gym.people.find("Dean")

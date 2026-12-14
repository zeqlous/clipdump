"""Tests never wait for a person: input() and stdin fail at once (see conftest.py)."""

from __future__ import annotations

import sys

import pytest


def test_input_fails_instead_of_waiting() -> None:
    with pytest.raises(AssertionError, match="read from stdin"):
        input("Type replace: ")


def test_stdin_fails_instead_of_waiting() -> None:
    with pytest.raises(AssertionError, match="read from stdin"):
        sys.stdin.readline()


def test_a_test_can_still_give_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("builtins.input", lambda _prompt="": "replace")
    assert input("Type replace: ") == "replace"

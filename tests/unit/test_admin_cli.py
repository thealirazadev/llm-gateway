"""The operator workflow from the README, run through the CLI entry point."""

from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.auth import hash_key
from app.cli import main
from app.config import get_settings
from app.db import get_engine, session_scope, set_engine
from app.models import ModelRoute, Price, VirtualKey


@pytest.fixture
def lgw(db: Path, capsys: pytest.CaptureFixture[str]):
    def run(*args: str) -> tuple[int, str]:
        engine = get_engine()
        code = main(["--db", f"sqlite:///{db}", *args])
        # main() leaves the process on its own, disposed engine; reading through that reopens a
        # connection nothing closes, so go back to the test's engine.
        set_engine(engine)
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return run


def test_a_created_key_is_shown_once_and_stored_only_as_a_hash(lgw) -> None:
    code, out = lgw("keys", "create", "--name", "billing", "--budget", "25", "--cache")
    raw = next(word for word in out.split() if word.startswith("lgw_"))

    assert code == 0
    with session_scope() as session:
        key = session.scalar(select(VirtualKey))
        assert key.key_hash == hash_key(raw)
        assert (key.monthly_budget_usd, key.cache_enabled) == (25, True)
    code, listing = lgw("keys", "list")
    assert raw not in listing and "billing" in listing and "25.00" in listing


def test_duplicate_names_and_bad_budgets_are_rejected(lgw) -> None:
    assert lgw("keys", "create", "--name", "a")[0] == 0
    assert lgw("keys", "create", "--name", "a")[0] != 0
    assert lgw("keys", "create", "--name", "b", "--budget", "-1")[0] == 2
    assert lgw("keys", "set-budget", "a", "abc")[0] == 2
    assert lgw("keys", "set-budget", "missing", "5")[0] == 1


@pytest.mark.parametrize("value", ["NaN", "sNaN", "Infinity", "inf"])
def test_non_finite_amounts_are_usage_errors_and_store_nothing(lgw, value: str) -> None:
    # An infinite budget or price used to be stored, after which `keys list` and
    # `prices list` crashed on every run; NaN crashed the command itself.
    lgw("keys", "create", "--name", "app")
    assert lgw("keys", "create", "--name", "b", "--budget", value)[0] == 2
    assert lgw("keys", "set-budget", "app", value)[0] == 2
    assert lgw("prices", "add", "openai", "m", "--input", value, "--output", "1")[0] == 2
    assert (
        lgw(
            "prices", "add", "openai", "m", "--input", "1", "--output", "1", "--cached-input", value
        )[0]
        == 2
    )
    write = ("--cache-write", value)
    assert lgw("prices", "add", "openai", "m", "--input", "1", "--output", "1", *write)[0] == 2

    assert lgw("keys", "list")[0] == 0
    assert lgw("prices", "list")[1].strip() == "no prices recorded"
    with session_scope() as session:
        assert session.scalar(select(VirtualKey.monthly_budget_usd)) is None


def test_budget_change_and_revocation(lgw) -> None:
    lgw("keys", "create", "--name", "app")
    assert lgw("keys", "set-budget", "app", "10")[0] == 0
    assert lgw("keys", "revoke", "app", "--yes")[0] == 0
    with session_scope() as session:
        key = session.scalar(select(VirtualKey))
        assert (key.monthly_budget_usd, key.active) == (10, False)
    assert lgw("keys", "revoke", "nosuch", "--yes")[0] == 1


def test_revoke_asks_for_confirmation(lgw, monkeypatch) -> None:
    lgw("keys", "create", "--name", "app")
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    lgw("keys", "revoke", "app")
    with session_scope() as session:
        assert session.scalar(select(VirtualKey.active)) is True


def test_routes_need_a_provider_key_and_a_price(lgw, monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "")
    get_settings.cache_clear()
    code, out = lgw("routes", "set", "chat", "openai:gpt-4.1-mini")
    assert code != 0 and "OPENAI_API_KEY" in out

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    get_settings.cache_clear()
    code, out = lgw("routes", "set", "chat", "openai:gpt-4.1-mini")
    assert code != 0 and "no price row" in out

    assert (
        lgw("prices", "add", "openai", "gpt-4.1-mini", "--input", "0.4", "--output", "1.6")[0] == 0
    )
    assert lgw("routes", "set", "chat", "openai:gpt-4.1-mini")[0] == 0
    assert lgw("routes", "set", "chat", "nonsense")[0] != 0
    code, out = lgw("routes", "list")
    get_settings.cache_clear()

    assert "1. openai:gpt-4.1-mini" in out or "openai:gpt-4.1-mini" in out
    with session_scope() as session:
        assert [r.provider_model for r in session.scalars(select(ModelRoute))] == ["gpt-4.1-mini"]


def test_prices_are_append_only_and_listed_newest_first(lgw) -> None:
    lgw(
        "prices",
        "add",
        "openai",
        "m",
        "--input",
        "1",
        "--output",
        "2",
        "--effective-at",
        "2026-01-01T00:00:00Z",
    )
    lgw("prices", "add", "openai", "m", "--input", "3", "--output", "4")
    assert lgw("prices", "add", "openai", "m", "--input", "x", "--output", "4")[0] == 2
    assert (
        lgw(
            "prices",
            "add",
            "openai",
            "m",
            "--input",
            "1",
            "--output",
            "1",
            "--effective-at",
            "yesterday",
        )[0]
        == 2
    )

    lgw("prices", "add", "openai", "c", "--input", "2", "--output", "8", "--cached-input", "0.5")
    assert (
        lgw(
            "prices", "add", "openai", "c", "--input", "2", "--output", "8", "--cached-input", "-1"
        )[0]
        == 2
    )

    code, out = lgw("prices", "list", "--provider", "openai", "--model", "m")
    rows = [line.split() for line in out.splitlines()[1:]]

    assert code == 0
    assert [row[3] for row in rows] == ["3.00", "1.00"]
    assert [row[5] for row in rows] == ["-", "-"]
    cached = lgw("prices", "list", "--model", "c")[1].splitlines()[1].split()
    assert cached[3:6] == ["2.00", "8.00", "0.50"]
    assert cached[7] == "-"


def test_a_cache_write_rate_is_stored_and_listed_last(lgw) -> None:
    code, out = lgw(
        "prices", "add", "anthropic", "w", "--input", "3", "--output", "15", "--cache-write", "3.75"
    )
    assert code == 0
    assert "write=$3.75/Mtok" in out
    negative = ("--cache-write", "-1")
    assert (
        lgw("prices", "add", "anthropic", "w", "--input", "3", "--output", "15", *negative)[0] == 2
    )

    header, row = lgw("prices", "list", "--model", "w")[1].splitlines()[:2]
    # Appended after EFFECTIVE_AT so scripts that read the earlier columns by position still work.
    assert header.split()[-2:] == ["EFFECTIVE_AT", "WRITE_PER_MTOK"]
    assert row.split()[-1] == "3.75"
    with session_scope() as session:
        assert session.scalar(select(Price.cache_write_usd_per_mtok)) == Decimal("3.75")


def test_empty_listings_say_so(lgw) -> None:
    assert "no" in lgw("keys", "list")[1].lower()
    assert "no routes" in lgw("routes", "list")[1]
    assert lgw("prices", "list")[0] == 0


def test_an_unusable_database_url_is_a_usage_error(capsys) -> None:
    assert main(["--db", "notadb://x", "keys", "list"]) == 2

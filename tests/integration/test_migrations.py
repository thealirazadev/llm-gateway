"""Data migrations, run against a database built by the migrations before them."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parents[2]


def migrate(path: Path, revision: str) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    command.upgrade(config, revision)


def test_0005_recomputes_reserved_from_held_reservations(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    migrate(path, "0004")
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO virtual_keys (id, name, key_hash, key_last4, cache_enabled, active,"
                " created_at) VALUES (1, 'k', 'h', 'abcd', 0, 1, '2026-12-01 00:00:00')"
            )
        )
        # One unrounded hold still in flight; earlier settled holds left 0.0000002 behind.
        connection.execute(
            text(
                "INSERT INTO budget_periods (id, key_id, period, spent_usd, reserved_usd)"
                " VALUES (1, 1, '2026-12', 1.5, 0.0080005333),"
                " (2, 1, '2026-11', 3.25, -0.0000003)"
            )
        )
        for request_id, period_id, amount, state in (
            ("01HELD", 1, 0.0080003333, "held"),
            ("01DONE", 1, 0.0016032, "committed"),
            ("01NOV", 2, 0.0016032, "released"),
        ):
            connection.execute(
                text(
                    "INSERT INTO requests (id, key_id, model, status, streamed, cache_hit,"
                    " tokens_estimated, cost_usd, redactions, created_at)"
                    " VALUES (:id, 1, 'm', 'ok', 0, 0, 0, 0, 0, '2026-12-01 00:00:00')"
                ),
                {"id": request_id},
            )
            connection.execute(
                text(
                    "INSERT INTO reservations (request_id, period_id, amount_usd, state,"
                    " created_at, expires_at)"
                    " VALUES (:id, :period, :amount, :state, '2026-12-01', '2026-12-01')"
                ),
                {"id": request_id, "period": period_id, "amount": amount, "state": state},
            )

    migrate(path, "0005")

    with engine.connect() as connection:
        reserved = connection.execute(
            text("SELECT period, reserved_usd FROM budget_periods ORDER BY period")
        ).all()
        amounts = connection.execute(
            text("SELECT request_id, amount_usd FROM reservations ORDER BY request_id")
        ).all()
        spent = connection.execute(text("SELECT SUM(spent_usd) FROM budget_periods")).scalar()
    engine.dispose()
    assert reserved == [("2026-11", 0), ("2026-12", 0.008)]
    assert amounts == [("01DONE", 0.001603), ("01HELD", 0.008), ("01NOV", 0.001603)]
    assert spent == 4.75

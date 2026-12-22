from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.db import build_engine


def test_a_database_error_never_carries_the_values_it_was_given(tmp_path: Path) -> None:
    # Errors are logged with str(exc); bound values there would put cached answers in the logs.
    engine = build_engine(f"sqlite:///{tmp_path / 'errors.db'}")
    try:
        with pytest.raises(SQLAlchemyError) as raised, engine.connect() as connection:
            connection.execute(text("INSERT INTO missing VALUES (:value)"), {"value": "SECRET"})
        assert "SECRET" not in str(raised.value)
    finally:
        engine.dispose()

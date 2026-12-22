import pytest
from pydantic import ValidationError

from app.config import Settings


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LGW_UPSTREAM_TIMEOUT_SECONDS", "0"),
        ("LGW_CONNECT_TIMEOUT_SECONDS", "-1"),
        ("LGW_UPSTREAM_TIMEOUT_SECONDS", "nan"),
        ("LGW_UPSTREAM_TIMEOUT_SECONDS", "inf"),
        ("LGW_DEFAULT_MAX_OUTPUT_TOKENS", "0"),
        ("LGW_RESERVATION_TTL_SECONDS", "0"),
        ("LGW_CACHE_SIMILARITY_THRESHOLD", "0"),
        ("LGW_CACHE_SIMILARITY_THRESHOLD", "-0.5"),
        ("LGW_CACHE_SIMILARITY_THRESHOLD", "1.5"),
        ("LGW_CACHE_MAX_ENTRIES_PER_KEY", "-1"),
        ("LGW_MAX_BODY_KB", "0"),
    ],
)
def test_a_setting_that_cannot_work_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError, match=name.lower()):
        Settings(_env_file=None)


def test_the_defaults_are_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None)
    assert settings.lgw_cache_similarity_threshold == 0.93
    assert settings.lgw_upstream_timeout_seconds == 120.0

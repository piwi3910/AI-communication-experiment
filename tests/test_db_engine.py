"""Long-lived processes share one small engine per database URL."""

from ace.db import shared_engine


def test_one_engine_per_url_with_a_small_pool() -> None:
    a = shared_engine("postgresql+psycopg://u@db.invalid/one")
    assert shared_engine("postgresql+psycopg://u@db.invalid/one") is a
    assert shared_engine("postgresql+psycopg://u@db.invalid/two") is not a
    pool = a.pool
    assert pool.size() == 2  # type: ignore[attr-defined]
    assert pool._max_overflow == 4  # type: ignore[attr-defined]

import pytest
from psycopg.conninfo import make_conninfo


@pytest.fixture(autouse=True)
def _no_hangs(database_url, monkeypatch):
    """A test that deadlocks against the code under test fails after 20 s instead of hanging the run."""
    monkeypatch.setenv("DATABASE_URL", make_conninfo(
        database_url, options="-c lock_timeout=20s -c statement_timeout=60s"))

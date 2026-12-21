"""scripts/demo.py end to end, in quiet mode (no pauses). A scene prints its guarantee line only after checking it held,
so the walkthrough cannot drift from what the code does without this failing."""

import os
import sys

import psycopg

from airlock.crm import ADAPTERS
from scripts import demo


def test_every_scene_holds_its_guarantee_and_fits_the_screen(database_url, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["demo", "--quiet"])
    saved = dict(ADAPTERS)
    try:
        demo.main()
    finally:
        ADAPTERS.clear()
        ADAPTERS.update(saved)

    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if "✓" in line] == [f"  ✓ {demo.HELD[n]}" for n in range(1, 7)]
    assert any("7/7  Close" in line for line in lines)
    assert max(map(len, lines)) <= demo.WIDTH
    # Its throwaway database is gone, and DATABASE_URL points back at the test database.
    assert os.environ["DATABASE_URL"] == database_url
    with psycopg.connect(database_url) as conn:
        assert conn.execute("SELECT count(*) FROM pg_database WHERE datname = %s",
                            (f"airlock_demo_{os.getpid()}",)).fetchone()[0] == 0

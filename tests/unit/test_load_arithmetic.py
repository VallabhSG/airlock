"""The load harness's own arithmetic (scripts/load.py): every number in docs/LOAD.md goes through these."""

from collections import Counter

from scripts.load import double_writes, how_claim_reads, percentile, phases, ps_seconds, spread, throughput


def test_double_writes_are_counted_across_worker_processes():
    one, other = Counter({"r1": 1, "r2": 1}), Counter({"r1": 1, "r3": 1})  # r1 applied once in each process's CRM
    assert double_writes([one, other]) == 1
    assert double_writes([one]) == 0 and double_writes([Counter({"r1": 2})]) == 1 and double_writes([]) == 0


def test_percentile_is_the_nearest_rank():
    values = list(range(1, 101))  # 1..100
    assert percentile(values, 50) == 50
    assert percentile(values, 95) == 95
    assert percentile(values, 99) == 99
    assert percentile([7, 1, 3], 50) == 3  # unsorted input
    assert percentile([5], 99) == 5
    assert percentile([1, 2], 50) == 1 and percentile([1, 2], 51) == 2
    assert percentile([], 50) is None


def test_spread_prints_p50_p95_p99_in_ms():
    assert spread([1.234] * 10) == "1.2 / 1.2 / 1.2"
    assert spread(list(range(1, 101))) == "50 / 95 / 99"
    assert spread([]) == "- / - / -"


def test_throughput_is_finished_actions_over_the_time_to_the_last():
    assert throughput([101.0, 102.0, 105.0], start=100.0) == 3 / 5
    assert throughput([], start=100.0) == 0.0


def test_phases_of_an_update_and_of_a_note():
    update = {"start": 0.0, "claimed": 0.010, "reserved": 0.015, "reread": 0.320, "sending": 0.330, "sent": 0.630,
              "releasing": 0.640, "released": 0.645}
    got = phases(update)
    assert list(got) == ["claim", "reserve", "re-read", "intent", "CRM call", "outcome", "release"]
    assert [round(v, 6) for v in got.values()] == [10, 5, 305, 10, 300, 10, 5]
    note = {k: v for k, v in update.items() if k != "reread"}  # a note is not re-read: intent follows the reservation
    assert "re-read" not in phases(note) and round(phases(note)["intent"], 6) == 315
    stale = {"start": 0.0, "claimed": 0.01, "reserved": 0.02, "reread": 0.03, "releasing": 0.04, "released": 0.05}
    assert set(phases(stale)) == {"claim", "reserve", "re-read", "release"}  # stopped at the re-read: no send


def test_ps_seconds_reads_ps_cpu_time():
    assert ps_seconds("0:11.23") == 11.23
    assert ps_seconds("12:03.50") == 723.5
    assert ps_seconds("1:02:03.00") == 3723.0
    assert ps_seconds("2-00:00:01.00") == 172801.0


def test_how_claim_reads_names_the_index_and_the_sort():
    walk = ["Limit", "  ->  Index Scan using actions_due on actions a  (cost=0.54..10692.08 rows=685 width=51)"]
    assert how_claim_reads(walk) == "actions_due"
    sort = ["  Sort Key: a.next_run_at", "        ->  Bitmap Heap Scan on actions a  (cost=255.79..447.23 rows=685)"]
    assert how_claim_reads(sort) == "bitmap heap scan, then sorts"

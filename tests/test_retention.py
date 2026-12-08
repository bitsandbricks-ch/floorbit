"""Old rows out of the database in small batches, an hour at a time (issues #1666, #1667)."""
import json
import time

import pytest

from floorbit import audit, database, journal, recording, retention, timeline
from integrations import history

NOW = 1_800_000_000
DAY = 86400


class Registry:
    def __init__(self, on=True):
        self.on = on

    def demo_on(self):
        return self.on


@pytest.fixture(autouse=True)
def _state_in_tmp(app_module):
    """Documents and logs in the test's own database, not the checkout's. Postgres keeps the
    sightings and telemetry tables between tests: take this file's rows out again."""
    yield
    db = database.backend()
    for table in ("floorbit_endpoints", "floorbit_telemetry_points"):
        db.run(f"DELETE FROM {table} WHERE device IN (?, ?)", ("ret-demo-sw", "ret-real-sw"))


@pytest.fixture
def small_batches(monkeypatch):
    monkeypatch.setattr(journal, "BATCH", 3)
    monkeypatch.setattr(retention, "BATCH", 3)


def _ids(path):
    return [i for i, _ in journal.rows(path)]


def test_cutting_a_log_deletes_the_old_half_and_keeps_the_rest_as_it_is(small_batches):
    """It deleted the whole log and inserted the newer half again: WAL for every line kept."""
    path = timeline.path()
    for n in range(10):
        journal.append(path, json.dumps({"t": n, "title": "x" * 50}))
    before = _ids(path)
    journal.keep_newest_half_over(path, 100)
    assert _ids(path) == before[5:]                       # the same rows, not new copies
    assert [json.loads(line)["t"] for line in journal.lines(path)] == [5, 6, 7, 8, 9]


def test_thinning_the_recording_drops_frames_and_leaves_the_others_alone(small_batches):
    path = recording.path()
    now = NOW
    # Two days back, a frame every 5 minutes: older than a day thins to every 30 minutes.
    for k in range(2 * 288, 0, -1):
        journal.append(path, json.dumps({"t": now - k * 300}))
    journal.append(path, "{broken")
    rows = journal.rows(path)
    recording._compact(now)
    left = journal.rows(path)
    assert {i for i, _ in left} <= {i for i, _ in rows}   # nothing written again
    times = [json.loads(line)["t"] for _, line in left]
    assert len(times) == len(recording.thin([json.loads(line) for _, line in rows[:-1]], now))
    assert times == sorted(times)


def test_audit_entries_past_their_retention_go_in_batches(small_batches, monkeypatch, capsys):
    monkeypatch.setenv("FLOORBIT_AUDIT_RETENTION_DAYS", "30")
    stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t))  # noqa: E731
    for days in (40, 35, 31, 29, 1):
        journal.append(audit.path(), json.dumps({"time": stamp(NOW - days * DAY), "user": "alex",
                                                 "area": "settings", "action": "Saved settings"}))
    assert retention.prune_audit(NOW) == 3
    left = [json.loads(line)["time"] for line in journal.lines(audit.path())]
    assert left == [stamp(NOW - 29 * DAY), stamp(NOW - DAY)]
    # Every new entry also goes to the container's log, which keeps the whole trail.
    audit.record("settings", "Saved settings", user="alex")
    assert '[audit] {"time"' in capsys.readouterr().out


def test_audit_retention_zero_keeps_everything(monkeypatch):
    monkeypatch.setenv("FLOORBIT_AUDIT_RETENTION_DAYS", "0")
    journal.append(audit.path(), json.dumps({"time": "2001-01-01T00:00:00+0000", "action": "x"}))
    assert retention.prune_audit(NOW) == 0
    assert len(journal.lines(audit.path())) == 1


@pytest.mark.parametrize(("value", "seconds"), [
    (None, 7 * DAY), ("7d", 7 * DAY), ("36h", 36 * 3600), ("90m", 5400), ("3", 3 * DAY), ("0", None),
    ("soon", 7 * DAY),
])
def test_demo_retention_reads_like_a_time(monkeypatch, value, seconds):
    if value is None:
        monkeypatch.delenv("FLOORBIT_DEMO_RETENTION", raising=False)
    else:
        monkeypatch.setenv("FLOORBIT_DEMO_RETENTION", value)
    assert retention.demo_retention() == seconds


def _seed_demo_feed(db):
    for table in ("floorbit_endpoints", "floorbit_telemetry_points"):      # Postgres keeps them between tests
        db.run(f"DELETE FROM {table} WHERE device IN (?, ?)", ("ret-demo-sw", "ret-real-sw"))
    for days in (9, 8, 6, 1):
        t = NOW - days * DAY
        journal.append(timeline.path(), json.dumps({"t": t, "kind": "alert", "title": "sw-c-02 down"}))
        journal.append(history.path(), json.dumps({"ts": t, "event": "checkin", "seat": "A-1"}))
        journal.append(recording.path(), json.dumps({"t": t}))
        for device in ("ret-demo-sw", "ret-real-sw"):
            db.run("INSERT INTO floorbit_endpoints (mac, ip, device, port_key, first_seen, port, seat, vlan, "
                   "last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   ("020000000007", f"192.0.2.{days}", device, "gi1/0/1", int(t), "Gi1/0/1", "A-1", None, int(t)))
            db.run("INSERT INTO floorbit_telemetry_points (device, step, bucket, body) VALUES (?, ?, ?, ?)",
                   (device, 900, int(t), '{"Gi1/0/1|in_bps": 1.0}'))


def _count(db, table, device):
    return db.run(f"SELECT COUNT(*) FROM {table} WHERE device = ?", (device,), fetch=True)[0][0]


def test_old_demo_data_goes_and_real_rows_stay(small_batches, monkeypatch):
    monkeypatch.delenv("FLOORBIT_DEMO_RETENTION", raising=False)          # 7 days
    monkeypatch.setattr(retention, "demo_devices", lambda: ["ret-demo-sw"])
    db = database.backend()
    _seed_demo_feed(db)
    gone = retention.prune_demo(NOW, Registry(on=True))
    assert gone == {"timeline": 2, "checkin_history": 2, "recording": 2, "endpoints": 2, "telemetry": 2}
    assert [json.loads(line)["t"] for line in journal.lines(timeline.path())] == [NOW - 6 * DAY, NOW - DAY]
    assert _count(db, "floorbit_endpoints", "ret-demo-sw") == 2
    assert _count(db, "floorbit_endpoints", "ret-real-sw") == 4         # not the demo's: left alone
    assert _count(db, "floorbit_telemetry_points", "ret-demo-sw") == 2
    assert _count(db, "floorbit_telemetry_points", "ret-real-sw") == 4
    # A second round finds nothing more: nothing is rewritten.
    assert not any(retention.prune_demo(NOW, Registry(on=True)).values())


def test_without_the_demo_nothing_is_removed(monkeypatch):
    monkeypatch.setattr(retention, "demo_devices", lambda: ["ret-demo-sw"])
    db = database.backend()
    _seed_demo_feed(db)
    assert retention.prune_demo(NOW, Registry(on=False)) == {}
    assert len(journal.lines(timeline.path())) == 4
    monkeypatch.setenv("FLOORBIT_DEMO_RETENTION", "0")
    assert retention.prune_demo(NOW, Registry(on=True)) == {}


def test_only_the_leading_pod_prunes(monkeypatch):
    monkeypatch.setattr(retention.shared_state, "follower", lambda: True)
    called = []
    monkeypatch.setattr(retention, "prune_audit", lambda now=None: called.append(1) or 0)
    assert retention.run_once(NOW, Registry()) == {} and not called


def test_demo_devices_are_the_ones_the_demo_made(monkeypatch):
    from floorbit import store
    monkeypatch.setattr(store, "load_shared", lambda: {
        "agents": [{"id": "a1", "demo": True}, {"id": "a2"}],
    })
    from floorbit import inventory
    monkeypatch.setattr(inventory, "devices", lambda data: [
        {"name": "sw-a-01", "refs": {"demo": "1"}}, {"name": "core-real", "refs": {"netbox": 4}}])
    from floorbit.agent_history import device
    assert retention.demo_devices() == ["sw-a-01", device("a1")]

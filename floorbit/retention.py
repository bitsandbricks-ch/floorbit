"""Old rows out of the database, an hour at a time, in small batches (issues #1666, #1667).

Every row Postgres writes or deletes is write-ahead log that a backup archives and keeps, so
nothing here runs on a request: one background job on the pod that leads (floorbit/cluster.py)
looks once an hour and deletes at most ``BATCH`` rows per statement.

- **Audit log**: entries older than ``FLOORBIT_AUDIT_RETENTION_DAYS`` (90 days; 0 keeps them until
  the log's size cap). Every entry also goes to stdout as it is written, so the container's log
  (and what ships it, such as VictoriaLogs) keeps the full trail.
- **Demo data**: while the demo is on, what its live feed adds (the timeline, the check-in
  history, the recording, endpoint sightings and telemetry of the demo's own devices) older than
  ``FLOORBIT_DEMO_RETENTION`` (``7d``; ``36h``, ``90m`` or a number of days; ``0`` keeps it).
  The laid-out hall, crew and incidents stay: the demo is never laid out again over them.
- **Big documents**: with an S3 bucket set (``FLOORBIT_S3_*``), switch config copies and archived
  events still in the database move there, ``MOVE_PER_ROUND`` at a time (floorbit/blobs.py).
"""
import json
import re
import threading
import time
from datetime import datetime

from integrations import config

from . import database, journal, shared_state

EVERY = 3600            # seconds between rounds
FIRST_AFTER = 300       # the first round, after the start's own work
BATCH = journal.BATCH
AUDIT_DAYS = 90
DEMO_DEFAULT = '7d'
_UNITS = {'d': 86400, 'h': 3600, 'm': 60, 's': 1}


def demo_retention():
    """Seconds FLOORBIT_DEMO_RETENTION keeps demo data, or None for "keep it"."""
    raw = str(config.get('FLOORBIT_DEMO_RETENTION', DEMO_DEFAULT) or DEMO_DEFAULT).strip().lower()
    m = re.fullmatch(r'(\d+(?:\.\d+)?)\s*([dhms]?)', raw)
    if not m:
        print(f'[retention] FLOORBIT_DEMO_RETENTION={raw!r} is not a time like 7d or 36h: using {DEMO_DEFAULT}')
        return 7 * 86400
    seconds = float(m[1]) * _UNITS[m[2] or 'd']
    return seconds or None


def audit_retention():
    days = config.get_int('FLOORBIT_AUDIT_RETENTION_DAYS', AUDIT_DAYS, minimum=0)
    return days * 86400 if days else None


def _when(line, field):
    """A log line's time (unix seconds), or None when it has none."""
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if not isinstance(entry, dict):
        return None
    value = entry.get(field)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.strptime(value, '%Y-%m-%dT%H:%M:%S%z').timestamp()
        except ValueError:
            return None
    return None


def drop_log_lines_before(path, field, cutoff):
    """Delete the lines of one log whose ``field`` time is before ``cutoff``. Lines are in time
    order, so it stops at the first newer one. Returns how many went."""
    old = []
    for line_id, line in journal.rows(path):
        at = _when(line, field)
        if at is None:
            continue
        if at >= cutoff:
            break
        old.append(line_id)
    return journal.delete(path, old)


def prune_audit(now=None):
    keep = audit_retention()
    if keep is None:
        return 0
    from . import audit
    now = time.time() if now is None else now
    return drop_log_lines_before(audit.path(), 'time', now - keep)


def demo_devices():
    """Names of the devices the demo made (inventory refs say so), and its made-up agents' series."""
    from . import inventory
    from .agent_history import device as agent_series
    from .store import load_shared
    data = load_shared()
    names = [d['name'] for d in inventory.devices(data) if 'demo' in (d.get('refs') or {})]
    names += [agent_series(a['id']) for a in data.get('agents') or [] if a.get('demo')]
    return names


def _delete_rows(db, table, where, args):
    """``DELETE ... WHERE``, at most BATCH rows per statement, until none are left."""
    row = 'rowid' if db.kind == 'sqlite' else 'ctid'
    gone = 0
    while True:
        done = db.run(f'DELETE FROM {table} WHERE {row} IN (SELECT {row} FROM {table} WHERE {where} LIMIT ?) '
                      'RETURNING 1', (*args, BATCH), fetch=True) or []
        gone += len(done)
        if len(done) < BATCH:
            return gone


def prune_demo(now=None, registry=None):
    """What the demo's live feed added, older than FLOORBIT_DEMO_RETENTION. Only while it is on."""
    from integrations import history

    from . import recording, timeline
    from .sources import registry as sources_registry
    registry = registry or sources_registry
    if registry is None or not registry.demo_on():
        return {}
    keep = demo_retention()
    if keep is None:
        return {}
    now = time.time() if now is None else now
    cutoff = now - keep
    db = database.backend()
    gone = {
        'timeline': drop_log_lines_before(timeline.path(), 't', cutoff),
        'checkin_history': drop_log_lines_before(history.path(), 'ts', cutoff),
        'recording': drop_log_lines_before(recording.path(), 't', cutoff),
        'endpoints': 0, 'telemetry': 0,
    }
    for name in demo_devices():
        gone['endpoints'] += _delete_rows(db, 'floorbit_endpoints', 'device = ? AND last_seen < ?', (name, int(cutoff)))
        gone['telemetry'] += _delete_rows(db, 'floorbit_telemetry_points', 'device = ? AND bucket < ?',
                                          (name, int(cutoff)))
    return gone


MOVE_PER_ROUND = 200


def move_blobs():
    """With an S3 bucket set, switch config copies and archived events still in the database go
    there, a few a round (floorbit/blobs.py)."""
    from . import blobs
    return blobs.move(database.backend(), limit=MOVE_PER_ROUND) if blobs.enabled() else 0


def run_once(now=None, registry=None):
    """One round. Returns what went, by kind."""
    if shared_state.follower():
        return {}
    out = {}
    for name, job in (('audit', lambda: {'audit': prune_audit(now)}),
                      ('demo', lambda: prune_demo(now, registry)),
                      ('blobs', lambda: {'moved_to_bucket': move_blobs()})):
        try:
            out.update(job())
        except database.DatabaseUnavailable:
            return out                     # the next round tries again
        except Exception as exc:  # noqa: BLE001  # one failing kind must not stop the other
            print(f'[retention] {name}: {type(exc).__name__}: {exc}')
    if any(out.values()):
        print('[retention] removed ' + ', '.join(f'{n} {k.replace("_", " ")}' for k, n in out.items() if n))
    return out


def init_app(app, start_background=True):
    if not start_background or app.testing:
        return
    registry = app.extensions.get('floorbit_plugins')
    stop = threading.Event()
    app.extensions['floorbit_retention'] = stop

    def loop():
        if stop.wait(FIRST_AFTER):
            return
        while True:
            with app.app_context():
                run_once(registry=registry)
            if stop.wait(EVERY):
                return

    threading.Thread(target=loop, name='retention', daemon=True).start()

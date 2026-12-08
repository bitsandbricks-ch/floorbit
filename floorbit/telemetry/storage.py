"""Where telemetry is kept over time (docs/telemetry.md).

- **VictoriaMetrics** (``FLOORBIT_VICTORIAMETRICS_URL``, the optional sidecar): a normalised series
  per device and port every ``SAMPLE`` seconds (the raw points too, but only when Floorbit collects
  itself, in the demo: with an agent they stay on the agent, issue #955): ``fb_port_in_bps``, ``fb_port_out_bps``,
  ``fb_port_errors``, ``fb_port_up``, ``fb_device_up``, ``fb_device_cpu``, ``fb_device_mem``,
  ``fb_device_states``, with ``device`` and ``port`` labels, the same whichever driver sent them;
  a wireless controller's ``fb_device_wifi_clients`` and, per AP (its ``port`` label),
  ``fb_port_clients`` and ``fb_port_utilization``.
- **Lite** (no VictoriaMetrics): the normalised series only, in Floorbit's own database
  (SQLite or Postgres, table ``floorbit_telemetry_points``, one row per device and time with all its
  numbers): a point a minute for ``FINE_HOURS`` (6), a
  point every 15 minutes for ``FLOORBIT_TELEMETRY_DAYS`` (2). A point is the last sample in its
  minute (or quarter hour); it is kept in memory while its time is open and written once, when it
  closes. Writing every sample rewrote each quarter-hour row 30 times, most of the WAL Floorbit gave
  Postgres to archive (issue #1663). This process's readers see the open point from memory.
- Logs are not telemetry: the syslog goes to VictoriaLogs or Loki through their logs plugins.

MAC tables, ARP, neighbours and a wireless controller's client list (state.private) are never
stored: they name the people at the seats.
Redis is not used for any of it.
"""
import atexit
import contextlib
import json
import os
import threading
import time

import requests

from . import lineproto
from . import state as state_mod

SAMPLE = 30
FINE, COARSE = 60, 900
FINE_HOURS = 6
CHUNK = 200                      # rows per INSERT (4 values each, well under SQLite's limit)
SERIES_MAX = 300                 # a series name longer than this is left out
DEVICE_MAX = 200                 # floorbit_telemetry_points.device is VARCHAR(200)
TIMEOUT = 5
PORT_METRICS = ('in_bps', 'out_bps', 'errors', 'up')
DEVICE_METRICS = ('up', 'cpu', 'mem', 'states')
# A wireless controller's (state.Device.wifi_aps): clients on all its APs, and per AP (the "port")
# its clients and its busiest radio's channel utilization.
WIFI_METRICS = ('wifi_clients', 'clients', 'utilization')


def vm_url():
    return (os.environ.get('FLOORBIT_VICTORIAMETRICS_URL') or '').rstrip('/') or None


def keep_days():
    try:
        return max(1, min(30, int(os.environ.get('FLOORBIT_TELEMETRY_DAYS') or 2)))
    except ValueError:
        return 2


def series_key(device, port, metric):
    return f'{device}|{port or ""}|{metric}'


def snapshot(st=None, now=None):
    """{series key: value} from the latest picture: what gets stored every SAMPLE seconds."""
    st = st or state_mod.state
    now = time.time() if now is None else now
    out = {}
    with st._lock:
        for dev in st.devices.values():
            online = dev.online(now)
            out[series_key(dev.name, None, 'up')] = 1.0 if online else 0.0
            if not online:
                continue
            for metric, value in (('cpu', dev.cpu), ('mem', dev.mem), ('states', dev.states)):
                if value is not None:
                    out[series_key(dev.name, None, metric)] = float(value)
            if dev.aps:
                aps = [a for a in dev.wifi_aps(now) if a['status'] == 'up']
                clients = {a['name']: sum(r['clients'] for r in a['radios']) for a in aps}
                out[series_key(dev.name, None, 'wifi_clients')] = float(sum(clients.values()))
                for ap in aps:
                    out[series_key(dev.name, ap['name'], 'clients')] = float(clients[ap['name']])
                    used = [r['utilization'] for r in ap['radios'] if r['utilization'] is not None]
                    if used:
                        out[series_key(dev.name, ap['name'], 'utilization')] = float(max(used))
            for iface in dev.interfaces.values():
                if not iface.name or now - iface.seen > state_mod.STALE:
                    continue
                if iface.oper is not None:
                    out[series_key(dev.name, iface.name, 'up')] = 1.0 if iface.oper == 'up' else 0.0
                if iface.oper != 'up':
                    continue
                for metric, value in (('in_bps', iface.in_bps), ('out_bps', iface.out_bps)):
                    if value is not None:
                        out[series_key(dev.name, iface.name, metric)] = round(value, 1)
                rates = [r for r in (iface.in_err_rate, iface.out_err_rate) if r is not None]
                if rates:
                    out[series_key(dev.name, iface.name, 'errors')] = round(sum(rates), 3)
    return out


AGENT = 'agent:'      # a local agent's own numbers (agent_history.py), not a device's


def _points(body):
    try:
        found = json.loads(body)
    except (TypeError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _vm_name(device, port, metric):
    """The measurement and labels one series has in VictoriaMetrics."""
    if device.startswith(AGENT) and not port:
        return f'fb_agent_{metric}', {'agent': device[len(AGENT):]}
    tags = {'device': device}
    if port:
        tags['port'] = port
    return (f'fb_port_{metric}' if port else f'fb_device_{metric}'), tags


def _vm_line(key, value, at):
    name, tags = _vm_name(*key.split('|', 2))
    return lineproto.format_point(lineproto.Point(name, tags, {'value': float(value)}, at))


class Storage:
    def __init__(self, db):
        self.db = db                      # floorbit.database.Sql
        self.errors = {}                  # sink -> last error
        self.written = 0
        self._pruned = 0
        self._open = {}                   # (series, step) -> [bucket, value]: points whose time is open
        self._clock = 0.0                 # the newest sample time seen
        self._lock = threading.Lock()

    # ── writing ──
    def forward_raw(self, points):
        """Points that came in, to VictoriaMetrics, without the private tables."""
        url = vm_url()
        if not url:
            return 0
        lines = [lineproto.format_point(p) for p in points if not state_mod.private(p.measurement)]
        return self._vm_write(url, lines)

    def _vm_write(self, url, lines):
        if not lines:
            return 0
        try:
            resp = requests.post(f'{url}/write', data='\n'.join(lines).encode(), timeout=TIMEOUT)
        except requests.RequestException as exc:
            self.errors['victoriametrics'] = type(exc).__name__
            return 0
        if resp.status_code >= 300:
            self.errors['victoriametrics'] = f'HTTP {resp.status_code}'
            return 0
        self.errors.pop('victoriametrics', None)
        return len(lines)

    def sample(self, values, now=None):
        """Store one snapshot(): to VictoriaMetrics when it is there, else the lite rollups."""
        now = time.time() if now is None else now
        url = vm_url()
        if url:
            self.written += self._vm_write(url, [_vm_line(k, v, now) for k, v in values.items()])
            return
        now = float(now)
        late = []
        with self._lock:
            self._clock = max(self._clock, now)
            for key, value in values.items():
                if len(key) > SERIES_MAX or '\x00' in key or len(key.partition('|')[0]) > DEVICE_MAX:
                    # A name the table can't hold (a NUL byte, longer than its column) would stop
                    # the whole write at that row: leave just that series out.
                    continue
                device, _, rest = key.partition('|')
                for step in (FINE, COARSE):
                    bucket = int(now // step * step)
                    held = self._open.get((device, step))
                    if held is not None and bucket < held[0]:
                        late.append((device, step, bucket, {rest: float(value)}))   # an agent's spool
                        continue
                    if held is None or bucket > held[0]:
                        if held is not None:
                            late.append((device, step, held[0], held[1]))         # its time is over
                        held = self._open[(device, step)] = [bucket, {}]
                    held[1][rest] = float(value)                                   # the last one wins
            rows = late + self._closed(self._clock)
        if not self._write(rows):
            return
        self.written += len(values)
        if now - self._pruned > 3600:
            self.prune(now)

    def _closed(self, now):
        """Take out the points whose minute (or quarter hour) is over. Under the lock."""
        out = []
        for (device, step), (bucket, points) in list(self._open.items()):
            if bucket + step <= now:
                out.append((device, step, bucket, points))
                del self._open[(device, step)]
        return out

    def _write(self, rows):
        """``rows``: ``(device, step, bucket, {port|metric: value})``. One row per device and time:
        a row per number cost Postgres ~300 bytes of WAL each in the row and its index."""
        from ..database import DatabaseError
        if not rows:
            return True
        try:
            # Many rows per statement: one round trip per row took 5 s for 10,000 numbers on
            # a local Postgres, longer than SAMPLE at a bigger event over a real network.
            clash = []
            for i in range(0, len(rows), CHUNK):
                part = rows[i:i + CHUNK]
                done = self.db.run('INSERT INTO floorbit_telemetry_points (device, step, bucket, body) VALUES '
                                   + ', '.join(['(?, ?, ?, ?)'] * len(part))
                                   + ' ON CONFLICT (device, step, bucket) DO NOTHING RETURNING device, step, bucket',
                                   [x for d, st, b, pts in part for x in (d, st, b, json.dumps(pts))],
                                   fetch=True) or []
                written = {(d, int(st), int(b)) for d, st, b in done}
                clash += [r for r in part if (r[0], r[1], r[2]) not in written]
            # Already there (late numbers from an agent's spool, a restart within the minute):
            # merged with what is stored, the newer numbers win.
            for device, step, bucket, points in clash:
                found = self.db.run('SELECT body FROM floorbit_telemetry_points WHERE device = ? AND step = ? '
                                    'AND bucket = ?', (device, step, bucket), fetch=True)
                merged = {**(_points(found[0][0]) if found else {}), **points}
                self.db.run('UPDATE floorbit_telemetry_points SET body = ? '
                            'WHERE device = ? AND step = ? AND bucket = ?', (json.dumps(merged), device, step, bucket))
        except DatabaseError as exc:      # the database is away: those points are lost, never stop
            self.errors['database'] = str(exc)[:200]
            return False
        self.errors.pop('database', None)
        return True

    def flush(self):
        """Write the open points too (shutting down, tests)."""
        with self._lock:
            rows = [(device, step, bucket, points) for (device, step), (bucket, points) in self._open.items()]
            self._open.clear()
        return self._write(rows)

    def prune(self, now=None):
        now = time.time() if now is None else now
        self._pruned = now
        from ..database import DatabaseError
        try:
            sql = 'DELETE FROM floorbit_telemetry_points WHERE step = ? AND bucket < ?'
            self.db.run(sql, (FINE, int(now - FINE_HOURS * 3600)))
            self.db.run(sql, (COARSE, int(now - keep_days() * 86400)))
        except DatabaseError as exc:
            self.errors['database'] = str(exc)[:200]

    # ── reading ──
    def series(self, device, port, metric, hours=6, now=None):
        """[[unix time, value]] of one series, oldest first."""
        now = time.time() if now is None else now
        hours = max(0.25, min(float(hours), keep_days() * 24))
        since = now - hours * 3600
        url = vm_url()
        if url:
            return self._vm_series(url, device, port, metric, since, now)
        rest = series_key(device, port, metric).partition('|')[2]
        step = FINE if hours <= FINE_HOURS else COARSE
        rows = self.db.run('SELECT bucket, body FROM floorbit_telemetry_points WHERE device = ? AND step = ? '
                           'AND bucket >= ? ORDER BY bucket', (device, step, int(since)), fetch=True) or []
        out = {}
        for bucket, body in rows:
            value = _points(body).get(rest)
            if value is not None:
                out[int(bucket)] = float(value)
        with self._lock:
            held = self._open.get((device, step))
            if held is not None and held[0] >= since and rest in held[1]:
                out[held[0]] = held[1][rest]
        return [[b, v] for b, v in sorted(out.items())]

    def _vm_series(self, url, device, port, metric, since, now):
        from ..builtin_plugins.prometheus.plugin import quote
        name, tags = _vm_name(device, port, metric)
        selector = f'{name}_value{{' + ','.join(f'{k}={quote(v)}' for k, v in tags.items()) + '}'
        step = max(SAMPLE, int((now - since) / 400))
        try:
            resp = requests.get(f'{url}/api/v1/query_range', timeout=TIMEOUT,
                                params={'query': selector, 'start': int(since), 'end': int(now), 'step': step})
            body = resp.json()
        except (requests.RequestException, ValueError) as exc:
            self.errors['victoriametrics'] = f'{type(exc).__name__}'
            return []
        result = ((body.get('data') or {}).get('result') or [])
        return [[int(float(t)), float(v)] for t, v in (result[0].get('values') if result else [])]

    def status(self):
        return {'mode': 'victoriametrics' if vm_url() else 'lite',
                'keep_days': keep_days() if not vm_url() else None,
                'written': self.written, 'errors': dict(self.errors)}


_storage = None


def storage():
    """The process's storage, on Floorbit's database."""
    global _storage
    from .. import database
    db = database.backend()
    if _storage is None or _storage.db is not db:     # a new database (another state folder): its own storage
        if _storage is not None:
            _storage.flush()
        _storage = Storage(db)
    return _storage


@atexit.register
def _flush_at_exit():
    # A pod that stops (a new image, a scale-down) keeps its last minute.
    if _storage is not None:
        with contextlib.suppress(Exception):
            _storage.flush()


def reset():
    global _storage
    _storage = None

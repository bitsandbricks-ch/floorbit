"""The hosted side of the local agent (issue #2). See docs/agent.md.

A hosted Floorbit can't reach the event network: LibreNMS and NetBox sit behind the event's
firewall. A small agent runs there instead and opens the connection itself. It asks this instance
for work (a long poll), runs each call against the event's own sources and posts the answers back.
Nothing on the event network has to be reachable from outside.

- **Credentials:** an admin enrols an agent and gets its key once (``fba_<id>_<secret>``); only a
  hash is kept, in data.json under ``agents``. Revoking it stops the agent at its next request.
- **Calls:** ``Tunnel.call()`` queues a monitoring call and waits for the answer. While no agent
  has asked for work recently, a call fails at once, and the monitoring source answers from its
  last good data, marked stale (floorbit/sources/lastgood.py).
- **The source:** with an agent enrolled, ``AgentMonitoring`` is what ``sources.monitoring()``
  returns, so the floor plan, status monitor and check-in page work as with a local LibreNMS.
- **The inventory:** an inventory sync also asks the agent for its inventory plugins' devices
  (``inventory_feeds``), merged under each plugin's own id (floorbit/blueprints/inventory.py),
  and a cable import for their cables (``cable_feeds``, floorbit/cables.py).

One app process (gunicorn runs one worker), so the queue lives in memory.
"""
import collections
import hashlib
import hmac
import itertools
import os
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FutureTimeout

from .store import load_data, load_shared, save_data

KEY = 'agents'
PREFIX = 'fba_'
MAX_AGENTS = 10
AGENT_IMAGE = 'ghcr.io/bitsandbricks-ch/floorbit-agent'
_AGENT_REF = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'AGENT_REF')


def agent_image():
    """The agent image to run, tagged with the agent commit this Floorbit is built and tested with
    (AGENT_REF; the agent's image workflow tags every main commit with its short sha). ``latest``
    only when the file is missing, as in an old image."""
    try:
        with open(_AGENT_REF) as f:
            ref = f.read().strip()
    except OSError:
        ref = ''
    return f"{AGENT_IMAGE}:{ref[:12]}" if re.fullmatch(r'[0-9a-f]{40}', ref) else f'{AGENT_IMAGE}:latest'
NAME_RE = re.compile(r'^[^\x00-\x1f<>]{1,60}\Z')
KEY_RE = re.compile(r'^fba_([0-9a-f]{8})_([A-Za-z0-9_-]{20,80})\Z')
CONNECTED_FOR = 60       # an agent that asked for work this recently counts as connected
ROTATE_GRACE = 24 * 3600  # after a new key, the old one still works this long, or until the new one is used
CALL_TIMEOUT = 8         # seconds a page waits for the agent's answer
MAX_WAIT = 25            # longest long poll, under the usual 30 s proxy timeouts
MAX_PENDING = 200        # calls queued for the agent; more fail at once
# A live agent is always asking for work (a long poll, or its link's loop), so it takes a call within
# moments. One nobody took for TAKE_GRACE, while no agent for it asked in ASKED_RECENTLY, has nobody
# to go to: the agent died without a word (a long-poll agent has no link whose close says so).
TAKE_GRACE = 5
ASKED_RECENTLY = 10
# Seconds between "last seen" writes to data.json. Whether an agent is connected comes from the
# tunnel (this pod and the others, floorbit/cluster.py); the stored time only says when it was last
# there after it left. Each write is all of data.json, ~80 KB of Postgres WAL (issue #1665).
TOUCH_EVERY = 600
INVENTORY_TIMEOUT = 25   # a NetBox sync pages through every device: give it longer, under proxy timeouts
# What the agent may be asked: the monitoring source's methods (floorbit/sources), the feeds of
# its plugins (NetBox and others), the game servers' query and RCON (floorbit/game_query.py) and the
# services' DNS and TCP probes (floorbit/probes.py), and switch SSH: port actions, commands and the
# terminal (floorbit/switch_link.py).
METHODS = ('configured', 'devices', 'device_details', 'resolve_ip', 'port_stats', 'device_ports', 'arp',
           'port_clients', 'inventory_feeds', 'cable_feeds', 'firewall_feeds', 'health_feeds', 'dns_feeds',
           'wifi_feeds', 'game_query', 'game_rcon', 'neighbours', 'device_facts', 'active_alerts',
           'dns_probe', 'tcp_probe', 'check_probe', 'plugin', 'plugins_reload',
           'switch_call', 'shell_open', 'shell_io', 'shell_close', 'plugin_test')
PLUGIN_ID_RE = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,59}\Z')

_lock = threading.Lock()
_active = None            # ((data file, mtime), is an agent enrolled?)


class AgentError(ValueError):
    status = 400

    def __init__(self, message=''):
        super().__init__(message)
        # The text is ours (a validation message), never a stack trace.
        self.message = message


class AgentUnavailable(RuntimeError):
    """No agent is connected, or it didn't answer in time."""


def _hash(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def _public(a, now):
    seen = a.get('last_seen')
    return {'id': a['id'], 'name': a['name'], 'created_at': a['created_at'], 'created_by': a.get('created_by'),
            'last_seen': seen, 'version': a.get('version'), 'address': a.get('address'), 'protocol': a.get('protocol'),
            'connected': bool(seen and now - seen < CONNECTED_FOR), 'tags': list(a.get('tags') or []),
            'plugins_off': list(a.get('plugins_off') or []), 'local': bool(a.get('local')),
            'demo': bool(a.get('demo')),
            'renewed_at': a.get('renewed_at') or a['created_at'],
            'old_works_until': a['prev_until'] if a.get('prev_hash') and (a.get('prev_until') or 0) > now else None}


def outdated(agent_protocol, server_protocol=None):
    """Does the agent speak an older protocol than this Floorbit? The agent is released apart
    (bitsandbricks-ch/floorbit-agent), so its version number says nothing next to Floorbit's; the
    protocol does. Unknown: not flagged, no false alarms."""
    server_protocol = PROTOCOL if server_protocol is None else server_protocol
    return isinstance(agent_protocol, int) and agent_protocol < server_protocol


def all_agents(data=None, now=None):
    data = load_data() if data is None else data
    now = time.time() if now is None else now
    out = []
    demo = None
    for a in data.get(KEY) or []:
        row = _public(a, now)
        if a.get('demo'):
            # The demo's made-up agents (agent_demo.py): shown only while the demo is on.
            demo = _demo_on() if demo is None else demo
            if demo:
                from . import agent_demo
                out.append(agent_demo.live(row, now, PROTOCOL))
            continue
        # last_seen is written only every TOUCH_EVERY: the tunnel knows who is connected now, here
        # or on another pod, and when this pod last heard from it.
        row['connected'] = tunnel.connected(now, a['id'])
        heard = tunnel.heard(a['id'])
        if heard and heard > (row['last_seen'] or 0):
            row['last_seen'] = heard
        out.append({**row, 'stats': tunnel.stats(a['id'], now), 'relays': tunnel.relays(a['id'], now),
                    'report': tunnel.reported(a['id'], now),
                    'transport': tunnel.transport(a['id'], now) if row['connected'] else None})
    return out


def _version_key(version):
    parts = []
    for bit in str(version).lstrip('v').split('.'):
        digits = re.match(r'\d+', bit)
        parts.append(int(digits.group()) if digits else -1)
    return tuple(parts)


def newest_version(agents):
    """The highest version among the enrolled agents: the agent is released on its own, so this
    Floorbit can't know the newest release, but one agent behind the others is worth a look."""
    versions = [a['version'] for a in agents if a.get('version')]
    return max(versions, key=_version_key) if versions else None


def lan_here():
    """May this process talk to the event network itself? Only the local agent (it has an agent
    key). The Floorbit server never does, hosted or self-hosted (Mike, 2026-11-17: one way for
    both, tested the same); there is no switch to turn that back on."""
    return bool(os.environ.get('FLOORBIT_AGENT_KEY'))


def may_call_here(spec):
    """May this server ask a plugin's LAN methods itself? The demo plugin has no LAN, and a plugin
    with an agent part answers from what its agent sent."""
    return lan_here() or spec is None or spec.id == 'demo' or 'agent' in (spec.uses or ())


def active():
    """Does this server ask the event network's questions through the agent? Always, unless the
    demo data stands in for the hall and no agent is enrolled (or this is the agent itself). Every
    monitoring call asks, so the enrolment is kept until data.json changes."""
    if not lan_here() and not _demo_on():
        return True
    return _enrolled()


def _demo_on():
    from . import sources
    return bool(sources.registry is not None and sources.registry.demo_on())


def _enrolled():
    global _active
    from . import store
    # Agents are the tenant's, the tags they serve the event's: either changing counts.
    path = store.event_file()
    stamp = (path, store.stamp(path), store.stamp(store.tenant_file()))
    if stamp[1] is None and stamp[2] is None:
        return False
    if _active is None or _active[0] != stamp:
        # The demo's made-up agents take no calls: the demo plugin keeps answering.
        _active = (stamp, any(not a.get('demo') for a in load_data().get(KEY) or []))
    return _active[1]


def _forget_cache():
    global _active, _routes
    _active = _routes = None
    _pins[0] = None
    _doors.clear()
    _set_up.update(at=None, value=True)


_routes = None   # ((data file, mtime), routing)


def _routing():
    """(agents that serve only some tags -> those tags, every agent id, device name -> its tags with
    the ones its groups give it), kept until data.json changes: it's asked on every monitoring call.
    Tags took the place of halls (issue #869): a hall is just one way to group devices."""
    global _routes
    from . import inventory, inventory_scope, store
    # Agents are the tenant's, the tags they serve the event's: either changing counts.
    path = store.event_file()
    stamp = (path, store.stamp(path), store.stamp(store.tenant_file()))
    if stamp[1] is None and stamp[2] is None:
        return {}, [], {}
    if _routes is None or _routes[0] != stamp:
        data = load_data()
        agents = [a for a in data.get(KEY) or [] if not a.get('demo')]
        scoped = {a['id']: frozenset(a['tags']) for a in agents if a.get('tags')}
        by_name = {}
        if scoped:
            for dev in inventory.devices(data, include_hidden=True):
                by_name.setdefault(str(dev['name']).lower(), inventory_scope.device_tags(data, dev))
        _routes = (stamp, (scoped, [a['id'] for a in agents], by_name))
    return _routes[1]


def enrolled(agent_id):
    """Is this agent still enrolled? An open WebSocket link asks every few seconds, so revoking a
    key also ends the link it already has (docs/agent.md)."""
    return agent_id in _routing()[1]


# What an agent may report about itself (the agent's report(), floorbit-agent issue #3).
REPORT_KEYS = ('up_seconds', 'reconnects', 'link_drops', 'calls_busy', 'answers_failed',
               'syslog_received', 'syslog_sent', 'syslog_dropped', 'syslog_backlog', 'flows_packets',
               'captive_shown', 'captive_done', 'front_door_passed', 'front_door_failed')
# Numbers the agent's relays now count as plugins (their gauges in ``plugins.<id>.metrics``), not
# in the agent's own counters, which stay at 0: the page, the graphs and the history read these keys.
PLUGIN_NUMBERS = {'syslog_received': ('syslog-relay', 'received'), 'syslog_dropped': ('syslog-relay', 'dropped'),
                  'syslog_backlog': ('syslog-relay', 'waiting'), 'flows_packets': ('netflow-relay', 'packets'),
                  'front_door_passed': ('front-door', 'requests_passed'),
                  'front_door_failed': ('front-door', 'requests_failed')}
REPORT_FRESH = 180        # seconds: an older report says more about the past than about now


# The first argument is a switch.
HOST_METHODS = ('device_details', 'port_stats', 'device_ports', 'port_clients', 'neighbours', 'device_facts')


def _tags_of(by_name, hostname):
    """A device's tags by its name, or None for a device Floorbit doesn't know."""
    name = str(hostname or '').lower()
    found = by_name.get(name)
    return found if found is not None else by_name.get(name.split('.')[0])


def _serves(scoped, agent_id, tags):
    """An agent with no tags serves every device; one with tags, the devices with one of them."""
    return agent_id not in scoped or bool(scoped[agent_id] & tags)


def _agent_back():
    from . import sources
    sources.wake_status_monitor()


def ask(method, args=()):
    """A monitoring call, sent to the right agent.

    While no agent is limited to some tags, any agent answers (one queue). Once one is: a call
    about a switch goes to an agent for one of that switch's tags, and a call about everything (the device
    list, an IP, ARP) goes to every connected agent, and their answers are put together."""
    scoped, everyone, by_name = _routing()
    if method in HOST_METHODS and args:
        # A device given to one agent or a tag (telemetry.agent): only its collector knows it.
        owner = _pinned_agent(args[0], everyone, scoped)
        if owner is not None:
            return tunnel.call(method, args, targets={owner})
    if not scoped:
        # Two agents for the same tags (VIPs shared with VRRP, the agent's docs/vrrp.md): only the
        # primary one collects telemetry, so ask both and keep the answer that has something.
        if len(tunnel.connected_agents() & set(everyone)) < 2:
            return tunnel.call(method, args)
        return _ask_all(method, args, everyone)
    if method in HOST_METHODS and args:
        tags = _tags_of(by_name, args[0])
        if tags is None:        # a switch Floorbit doesn't know: whoever answers
            return tunnel.call(method, args)
        return tunnel.call(method, args, targets={a for a in everyone if _serves(scoped, a, tags)})
    return _ask_all(method, args, everyone)


_pins = [None, {}]      # (data stamp, {device name: targets.collector()}), like _routes


def _pinned_agent(hostname, everyone, scoped):
    """The connected agent a device is given to by name or by tag (telemetry.agent), else None:
    then the usual routing (nobody it was given to is here: the others take over,
    targets.for_agent). Raises AgentUnavailable when nobody it was given to is here and its
    failover is off."""
    from . import store
    from .telemetry import targets
    path = store.event_file()
    stamp = (path, store.stamp(path), store.stamp(store.tenant_file()))
    if stamp[1] is None and stamp[2] is None:
        return None
    if _pins[0] != stamp:
        try:
            _pins[1] = targets.pinned()
        except Exception as exc:  # noqa: BLE001  # routing must not fail on a bad inventory
            print(f'[agent] device agents: {exc}')
            _pins[1] = {}
        _pins[0] = stamp
    name = str(hostname or '').lower()
    who = _pins[1].get(name) or _pins[1].get(name.split('.')[0])
    if not who:
        return None
    given = {'agent': who['agent'] if who['agent'] in everyone else '', 'agent_tag': who['tag'],
             'failover': who['failover']}
    owner, kept = targets.owner_of(given, tunnel.connected_agents() & set(everyone), scoped)
    if owner is None and kept:
        raise AgentUnavailable(f'The local agent that collects {hostname} is not connected.')
    return owner


def agent_for(hostname):
    """The one connected agent that should talk to this switch: one serving one of its tags, else
    any. Its group's primary, or the switch's owner when the group splits its devices (both sticky
    while the agent is there); the next one takes over when it goes.
    For calls that hold something open on the agent (an SSH shell) or must not run twice (a port
    bounce), where ``ask()`` would ask every agent. Raises AgentUnavailable."""
    scoped, everyone, by_name = _routing()
    owner = _pinned_agent(hostname, everyone, scoped)
    if owner is not None:
        return owner
    connected = tunnel.connected_agents() & set(everyone)
    if scoped:
        tags = _tags_of(by_name, hostname)
        if tags is not None:
            connected = {a for a in connected if _serves(scoped, a, tags)}
    if not connected:
        raise AgentUnavailable(f'No local agent that reaches {hostname} is connected.')
    # Two agents sharing VIPs: only the primary logs in to switches (the agent's docs/vrrp.md), so
    # an SSH shell or port action from the standby would be the second login the primary avoids.
    from . import agent_ha
    first = sorted(agent_ha.action_targets(connected) or connected)[0]
    # A group that splits its devices (issue #1441): the device's owner logs in, as it polls it.
    tags = {a['id']: set(a.get('tags') or ()) for a in all_agents()}
    members = [a for a in agent_ha.split_members(first, connected, tags) if a in connected]
    group = agent_ha.split_group(first, set(members), tags, {a: tunnel.reported(a) for a in members}) \
        if len(members) > 1 else []
    return agent_ha.split_owner(hostname, group) or first



def check_agent(given='', host=''):
    """The connected agent a service check runs from (issue #1444), so its numbers come from one
    place and move only on failover. ``given`` is the check's "Checked from" (the same values as
    telemetry.agent: '' any agent, ``tag:<id>`` the agents with that tag, or an agent id); while
    nobody it names is connected, the default takes over. The default: a check of an inventory
    device (by name or management address) runs where that device is collected
    (``agent_for``), anything else on the group's primary. None when no agent is connected here:
    then whoever answers, as before."""
    from . import agent_ha, inventory
    from .telemetry import targets
    _scoped, everyone, _by_name = _routing()
    connected = tunnel.connected_agents() & set(everyone)
    if not connected:
        return None
    who = targets.collector(given)
    tags = {a['id']: set(a.get('tags') or ()) for a in all_agents()}
    owner, _given = targets.owner_of({'agent': who['agent'], 'agent_tag': who['tag']}, connected, tags)
    if owner is not None:
        return owner
    host = str(host or '').strip().lower()
    if host:
        for dev in inventory.devices(load_data(), include_hidden=True):
            name = str(dev.get('name') or '').lower()
            if host in (name, str(dev.get('mgmt_ip') or '').lower()) or host.split('.')[0] == name:
                try:
                    return agent_for(dev['name'])
                except AgentUnavailable:
                    break
    return sorted(agent_ha.action_targets(connected) or connected)[0]

HEDGE_AFTER = 3.0      # seconds: a lookup burst answers in under 2; longer means that agent hangs
_last_knew = [None]    # the agent that answered the last first-answer call
FIRST_ANSWER = {'resolve_ip'}   # None when an agent doesn't know: the first real answer is the answer


def _ask_all(method, args, everyone):
    """Every connected agent, the answers put together."""
    agents = sorted(tunnel.connected_agents() & set(everyone))
    if not agents:
        raise AgentUnavailable('No local agent is connected.')
    results, errors = [], []
    pool = ThreadPoolExecutor(len(agents))
    asked = {}     # future -> agent

    def ask_one(agent):
        fut = pool.submit(tunnel.call, method, args, CALL_TIMEOUT, {agent})
        asked[fut] = agent
        return fut

    try:
        rest = agents
        if method in FIRST_ANSWER and len(agents) > 1:
            # Two agents for the same tags would each ask LibreNMS about every seat. Ask the one that
            # knew last; the others only when it doesn't know, fails or hangs past HEDGE_AFTER.
            first = _last_knew[0] if _last_knew[0] in agents else agents[0]
            rest = [a for a in agents if a != first]
            lead = ask_one(first)
            try:
                found = lead.result(timeout=HEDGE_AFTER)
            except FutureTimeout:
                pass                       # still running: it joins the others below
            except (AgentUnavailable, AgentError) as exc:
                errors.append(exc)
                del asked[lead]
            else:
                if found:
                    return found
                results.append(found)
                del asked[lead]
        for agent in rest:
            ask_one(agent)
        for fut in as_completed(list(asked)):
            try:
                results.append(fut.result())
            except (AgentUnavailable, AgentError) as exc:
                errors.append(exc)
                continue
            if method in FIRST_ANSWER and results[-1]:
                # The agent that knows it: don't wait for one that was just killed (a check-in
                # held up to CALL_TIMEOUT during a failover).
                _last_knew[0] = asked[fut]
                return results[-1]
    finally:
        pool.shutdown(wait=False)
    if not results:
        raise errors[0]
    if method == 'devices':
        merged, seen = [], set()
        for result in results:
            for d in result or []:
                key = str(d.get('hostname') or d.get('display') or id(d)).lower() if isinstance(d, dict) else id(d)
                if key not in seen:
                    seen.add(key)
                    merged.append(d)
        return merged
    if method == 'arp':
        merged, seen = [], set()
        for row in (row for result in results for row in result or []):
            key = (row.get('ipv4_address'), row.get('mac_address'), row.get('hostname')) \
                if isinstance(row, dict) else id(row)
            if key not in seen:
                seen.add(key)
                merged.append(row)
        return merged
    if method == 'configured':
        return any(results)
    return next((r for r in results if r), None)     # resolve_ip: the agent that knows it


def enrol(name, by, now=None):
    """A new agent. Returns (its record, the key): the key is shown this once."""
    name = str(name or '').strip()
    if not NAME_RE.match(name):
        raise AgentError('Give the agent a name of up to 60 characters, such as the event or the site.')
    now = time.time() if now is None else now
    with _lock:
        data = load_data()
        agents = data.setdefault(KEY, [])
        if len(agents) >= MAX_AGENTS:
            raise AgentError(f'At most {MAX_AGENTS} agents. Revoke one you no longer use.')
        agent_id = secrets.token_hex(4)
        secret = secrets.token_urlsafe(32)
        record = {'id': agent_id, 'name': name, 'hash': _hash(secret), 'created_at': now, 'created_by': by,
                  'last_seen': None, 'version': None, 'address': None}
        agents.append(record)
        save_data(data)
    _forget_cache()
    return _public(record, now), f'{PREFIX}{agent_id}_{secret}'


LOCAL_ID = '10ca1000'       # the agent next to a self-hosted Floorbit: one fixed id, so restarts don't pile up agents
LOCAL_KEY_FILE_ENV = 'FLOORBIT_LOCAL_AGENT_KEY_FILE'


def _local_key_file():
    return (os.environ.get(LOCAL_KEY_FILE_ENV) or '').strip()


def _write_key_file(path, key):
    """The key, readable only by the image's user (the agent container runs as the same one)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
    tmp = path + '.tmp'
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8') as f:
        f.write(key + '\n')
    os.replace(tmp, path)


def bootstrap_local(path=None, now=None):
    """Self-hosted, Floorbit and its agent start side by side (docker-compose.yml, the Kubernetes
    pod) and share ``FLOORBIT_LOCAL_AGENT_KEY_FILE``: this side writes the key there and enrols the
    agent ("Local agent"), so nobody has to copy a key from Settings. The file is the truth: a key
    written by hand is taken over. Returns the agent id, or None when not set up this way."""
    path = path or _local_key_file()
    if not path or lan_here():
        return None
    now = time.time() if now is None else now
    try:
        with open(path, encoding='utf-8') as f:
            m = KEY_RE.match(f.read().strip())
    except OSError:
        m = None
    if m:
        agent_id, secret = m.groups()
    else:
        agent_id, secret = LOCAL_ID, secrets.token_urlsafe(32)
        _write_key_file(path, f'{PREFIX}{agent_id}_{secret}')
    digest = _hash(secret)
    with _lock:
        data = load_data()
        agents = data.setdefault(KEY, [])
        found = next((a for a in agents if a['id'] == agent_id), None)
        if found is None:
            agents.append({'id': agent_id, 'name': 'Local agent', 'hash': digest, 'created_at': now,
                           'created_by': 'setup', 'last_seen': None, 'version': None, 'address': None,
                           'local': True})
        elif found['hash'] != digest or found.get('prev_hash'):
            found.update(hash=digest, local=True, renewed_at=now)
            found.pop('prev_hash', None)
            found.pop('prev_until', None)
        else:
            return agent_id
        save_data(data)
    _forget_cache()
    return agent_id


def revoke(agent_id):
    with _lock:
        data = load_data()
        agents = data.get(KEY) or []
        found = next((a for a in agents if a['id'] == agent_id), None)
        if not found:
            err = AgentError('No such agent.')
            err.status = 404
            raise err
        data[KEY] = [a for a in agents if a['id'] != agent_id]
        save_data(data)
    _forget_cache()
    held = (found.get('cert') or {}).get('serials') or []
    if held:
        # Its server certificates would otherwise stay trusted until they run out (issue #1181).
        from . import agent_ca
        agent_ca.revoke(held)
    return found['name']


def _change(agent_id, fn):
    """Apply ``fn(record)`` to one agent under the lock; returns the record. 404 for no such agent."""
    with _lock:
        data = load_data()
        found = next((a for a in data.get(KEY) or [] if a['id'] == agent_id), None)
        if not found:
            err = AgentError('No such agent.')
            err.status = 404
            raise err
        fn(found)
        save_data(data)
    _forget_cache()
    return found


def rotate(agent_id, now=None):
    """A new key for an agent. The old one keeps working until the agent first uses the new one,
    at most ROTATE_GRACE, so the hall can swap it without the agent going dark. Returns (name, key)."""
    now = time.time() if now is None else now
    secret = secrets.token_urlsafe(32)

    def swap(a):
        if a.get('demo'):
            # A key would let anyone in as the made-up agent.
            raise AgentError('A demo agent has no key.')
        a.update(prev_hash=a['hash'], prev_until=now + ROTATE_GRACE, hash=_hash(secret), renewed_at=now)
    found = _change(agent_id, swap)
    key = f'{PREFIX}{agent_id}_{secret}'
    if found.get('local') and _local_key_file():
        # The agent next to us reads it from the shared file: it takes it at its next start, and
        # the old key keeps working until then (ROTATE_GRACE).
        try:
            _write_key_file(_local_key_file(), key)
        except OSError as exc:
            print(f'[agent] cannot write the new key to {_local_key_file()}: {exc}', flush=True)
    return found['name'], key


def rename(agent_id, name):
    name = str(name or '').strip()
    if not NAME_RE.match(name):
        raise AgentError('Give the agent a name of up to 60 characters, such as the event or the site.')
    old = {}

    def set_name(a):
        old['name'] = a['name']
        a['name'] = name
    _change(agent_id, set_name)
    return old['name'], name


def set_plugins_off(agent_id, plugin_ids):
    """The plugins this agent doesn't run though they are on here (another agent runs them)."""
    if not isinstance(plugin_ids, list) or not all(isinstance(p, str) for p in plugin_ids):
        raise AgentError('plugins_off must be a list of plugin ids.')
    wanted = sorted({p for p in plugin_ids if re.match(r'^[a-z][a-z0-9-]{0,39}$', p)})
    found = _change(agent_id, lambda a: a.__setitem__('plugins_off', wanted))
    return found['name'], wanted


def plugins_off(agent_id):
    found = next((a for a in load_data().get(KEY) or [] if a['id'] == agent_id), None)
    return set((found or {}).get('plugins_off') or [])


def set_tags(agent_id, tag_ids):
    """The inventory tags an agent answers for: the devices with one of them (directly or through
    their group). Empty means every device. Returns (agent name, the cleaned list)."""
    from . import inventory_scope
    if not isinstance(tag_ids, list):
        raise AgentError('tags must be a list of tag ids.')
    with _lock:
        data = load_data()
        known = {t['id'] for t in inventory_scope.tags(data)}
        wanted = []
        for tid in tag_ids:
            if str(tid) not in known:
                raise AgentError('No such tag.')
            if str(tid) not in wanted:
                wanted.append(str(tid))
        found = next((a for a in data.get(KEY) or [] if a['id'] == agent_id), None)
        if not found:
            err = AgentError('No such agent.')
            err.status = 404
            raise err
        found['tags'] = wanted
        found.pop('halls', None)
        save_data(data)
    _forget_cache()
    return found['name'], wanted


def check(key, version=None, address=None, now=None, protocol=None, reachable=True):
    """The agent a key belongs to, or None. Notes when it was last seen (now and then), and, when
    the request shows calls can reach it (``reachable``), that it is connected."""
    m = KEY_RE.match(str(key or '').strip())
    if not m:
        return None
    now = time.time() if now is None else now
    agent_id, secret = m.groups()
    data = load_shared()     # every agent request asks: don't parse data.json each time
    found = next((a for a in data.get(KEY) or [] if a['id'] == agent_id), None)
    if not found:
        return None
    if hmac.compare_digest(found['hash'], _hash(secret)):
        if found.get('prev_hash'):
            # The new key is in use: the old one stops working now.
            with _lock:
                data = load_data()
                for a in data.get(KEY) or []:
                    if a['id'] == agent_id:
                        a.pop('prev_hash', None)
                        a.pop('prev_until', None)
                save_data(data)
    elif not (found.get('prev_hash') and (found.get('prev_until') or 0) > now
              and hmac.compare_digest(found['prev_hash'], _hash(secret))):
        return None
    if reachable:
        tunnel.seen(now, agent_id)
    try:
        protocol = int(protocol) if protocol is not None else None
    except (TypeError, ValueError):
        protocol = None
    if (not found.get('last_seen') or now - found['last_seen'] >= TOUCH_EVERY or found.get('version') != version
            or found.get('protocol') != protocol):
        with _lock:
            data = load_data()
            for a in data.get(KEY) or []:
                if a['id'] == agent_id:
                    a.update(last_seen=now, version=(str(version)[:40] if version else None),
                             address=(str(address)[:64] if address else None), protocol=protocol)
            save_data(data)
    return {'id': found['id'], 'name': found['name']}


_doors = {}               # key -> (agent id or None, checked at): front-door requests come per asset
DOOR_RECHECK = 30         # seconds a key's answer is kept; a revoked key stops working within this


def front_door(key, now=None):
    """The id of the agent whose front door passed this request on, or None (agent's front_door.py).
    The request is an attendee's, passed on and signed by the agent (agent_identity.py): its key
    and its signature both have to hold. Asked more than once per request: the answer is kept."""
    from flask import g, has_request_context
    if has_request_context() and 'front_door_agent' in g:
        return g.front_door_agent
    found = _door_key(key, now)
    if found and has_request_context():
        found = _door_signed(found)
    if has_request_context():
        g.front_door_agent = found
    return found


def _door_signed(agent_id):
    from flask import request

    from . import agent_identity
    identity = agent_identity.pinned(agent_id)
    if identity is None:
        return None
    query = request.query_string.decode('latin-1')
    try:
        agent_identity.verify(agent_id, identity, request.method, request.path + (f'?{query}' if query else ''),
                              request.headers.get(agent_identity.SIGNATURE_HEADER), request.get_data())
    except agent_identity.IdentityError as exc:
        print(f'[agent] front-door request {request.method} {request.path} refused: {exc}', flush=True)
        return None
    return agent_id


def _door_key(key, now=None):
    key = str(key or '').strip()
    m = KEY_RE.match(key)
    if not m:
        return None
    now = time.monotonic() if now is None else now
    cached = _doors.get(key)
    if cached and now - cached[1] < DOOR_RECHECK:
        return cached[0]
    agent_id, secret = m.groups()
    found = next((a for a in load_data().get(KEY) or [] if a['id'] == agent_id), None)
    wall = time.time()
    ok = bool(found) and (hmac.compare_digest(found['hash'], _hash(secret)) or bool(
        found.get('prev_hash') and (found.get('prev_until') or 0) > wall
        and hmac.compare_digest(found['prev_hash'], _hash(secret))))
    if len(_doors) > 50:            # only ever a few real keys: don't let guesses grow it
        _doors.clear()
    _doors[key] = (agent_id if ok else None, now)
    return _doors[key][0]


# ── The call tunnel ────────────────────────────────────────────────────────────────────────────

# The agent protocol (/api/agent/v1, docs/agent.md "The protocol"). The agent lives in its own
# repository, so the two are released apart: a change the other side can't follow gets a new number.
# 2 adds the WebSocket link (/api/agent/v2/link); everything from 1 stays as it was.
PROTOCOL = 2
PROTOCOLS = (1, 2)        # what this Floorbit understands
RELAY_RECENT = 600       # syslog or flows sent within this long count as relayed
STATS_WINDOW = 3600      # the Local agents page shows the last hour's calls
STATS_KEEP = 5000        # answers kept per agent for that, at most


class _Call:
    __slots__ = ('agent', 'args', 'done', 'error', 'id', 'method', 'ok', 'result', 'taken', 'taken_at', 'targets',
                 'unavailable')

    def __init__(self, call_id, method, args, targets=None):
        self.id, self.method, self.args = call_id, method, args
        self.targets = targets     # agent ids that may take it; None: any
        self.done = threading.Event()
        self.ok, self.result, self.error, self.taken = False, None, None, False
        self.agent, self.taken_at = None, None
        self.unavailable = False


class Tunnel:
    def __init__(self):
        self._cond = threading.Condition()
        self._pending = collections.deque()
        self._calls = {}
        self._ids = itertools.count(1)
        self._stats = {}          # agent id -> deque of (when, ms, ok, method, error)
        self._seen = {}           # agent id -> when it last asked for work
        self._relayed = {}        # agent id -> {"syslog" | "flows": {"at", "count"}}
        self._reports = {}        # agent id -> the agent's own numbers, as it last sent them
        self._links = {}          # agent id -> WebSocket links open to this pod
        self._asking = {}         # agent id -> None while in take(), else when it last left it
        self._era = 0             # bumped by reset(): a take() from before it gives up
        self.last_seen = None

    def reset(self):
        with self._cond:
            self._pending.clear()
            self._calls.clear()
            self._stats.clear()
            self._seen.clear()
            self._links.clear()
            self._asking.clear()
            self._relayed.clear()
            self._reports.clear()
            self.last_seen = None
            # A long poll still waiting from before must not take calls made after the reset.
            self._era += 1
            self._cond.notify_all()

    def relayed(self, agent, kind, count=0, now=None):
        """An agent sent syslog or a flow summary: the Local agents page shows what each one relays."""
        now = time.time() if now is None else now
        with self._cond:
            seen = self._relayed.setdefault(agent, {}).setdefault(kind, {'at': now, 'count': 0})
            seen['at'] = now
            seen['count'] += count

    def relays(self, agent, now=None):
        """{kind: {"at", "count"}} for what the agent sent in the last RELAY_RECENT seconds."""
        now = time.time() if now is None else now
        with self._cond:
            return {kind: dict(v) for kind, v in self._relayed.get(agent, {}).items() if now - v['at'] < RELAY_RECENT}

    def _back(self, agent, now):
        """Was the agent away until now? Then the monitoring source answers again: the status
        monitor checks right away instead of within its interval, during which every lookup was
        answered from old data (a restart of the agent or of Floorbit cost up to a minute)."""
        last = self._seen.get(agent)
        return last is None or now - last > CONNECTED_FOR

    def seen(self, now=None, agent=None):
        self.last_seen = time.time() if now is None else now
        if agent is not None:
            back = self._back(agent, self.last_seen)
            self._seen[agent] = self.last_seen
            if back:
                self._drop_lease(agent)
                _agent_back()
            from . import cluster
            if cluster.current is not None:
                cluster.current.agent_seen(agent, self.last_seen)

    def _drop_lease(self, agent):
        """An agent that was away gave up its lease when it lost the link (floorbit-agent's
        plugin_host.primary): its last report must not win it back from the one that took over."""
        with self._cond:
            found = self._reports.get(agent)
            if found and 'lease' in found:
                self._reports[agent] = {k: v for k, v in found.items() if k != 'lease'}

    def waiting_on(self, agent, older_than, now=None):
        """Has the agent held a call for longer than ``older_than`` seconds without answering?"""
        now = time.monotonic() if now is None else now
        with self._cond:
            return any(c.agent == agent and c.taken_at is not None and not c.done.is_set()
                       and now - c.taken_at > older_than for c in self._calls.values())

    def seen_on_link(self, agent, now=None):
        """seen() from a WebSocket link, only while it is open: the link's loop may still be in its
        last turn when the reader found it closed, and must not bring the agent back."""
        now = time.time() if now is None else now
        with self._cond:
            if not self._links.get(agent):
                return False
            back = self._back(agent, now)
            self.last_seen = self._seen[agent] = now
        if back:
            self._drop_lease(agent)
            _agent_back()
        from . import cluster
        if cluster.current is not None:
            cluster.current.agent_seen(agent, now)
        return True

    def transport(self, agent, now=None):
        """How the agent reaches this pod: "websocket" (protocol 2's link), "poll" (the HTTPS long
        poll), or None when it talks to another pod and this one can't tell."""
        now = time.time() if now is None else now
        with self._cond:
            if self._links.get(agent):
                return 'websocket'
        return 'poll' if self._here(now, agent) else None

    def linked(self, agent):
        with self._cond:
            self._links[agent] = self._links.get(agent, 0) + 1

    def unlinked(self, agent, now=None):
        """An agent's WebSocket link closed. When it was its last one, the agent is gone now, not
        CONNECTED_FOR later: a killed agent or a dropped line would otherwise hold every page for
        CALL_TIMEOUT. Calls only it could take fail at once (pages answer from their last good
        data), and so do the ones it had taken: their answers can't come back on a closed link."""
        now = time.time() if now is None else now
        with self._cond:
            left = self._links.get(agent, 0) - 1
            if left > 0:
                self._links[agent] = left
                return False
            self._links.pop(agent, None)
            self._seen.pop(agent, None)
            found = self._reports.get(agent)
            held = bool(found and found.get('lease'))
            if found and 'lease' in found:
                self._reports[agent] = {k: v for k, v in found.items() if k != 'lease'}
            self.last_seen = max(self._seen.values(), default=None)
            alive = {a for a, seen in self._seen.items() if now - seen < CONNECTED_FOR}
            for call in list(self._calls.values()):
                if call.done.is_set():
                    continue
                if call.taken:
                    lost = call.agent == agent
                    reason = (f'The local agent went away before it answered {call.method}; '
                              'it may have run. Look before trying again.')
                else:
                    lost = not (alive if call.targets is None else call.targets & alive)
                    reason = 'The local agent is not connected.'
                if lost:
                    if call in self._pending:
                        self._pending.remove(call)
                    call.ok, call.error, call.unavailable = False, reason, True
                    call.done.set()
        from . import cluster
        if cluster.current is not None:
            cluster.current.agent_left(agent)
        if held:
            # The primary went: its group's next agent takes the lease with this pull, not in a minute.
            from .agent_plugins import reload_agents
            reload_agents()
        return True

    def heard(self, agent):
        """When this pod last heard from ``agent``, or None."""
        return self._seen.get(agent)

    def _here(self, now, agent=None):
        seen = self.last_seen if agent is None else self._seen.get(agent)
        return seen is not None and now - seen < CONNECTED_FOR

    def _elsewhere(self, now):
        """{agent id: pod} for agents connected to another pod (several pods, floorbit/cluster.py)."""
        from . import cluster
        return cluster.current.agents_elsewhere(now) if cluster.current is not None else {}

    def connected(self, now=None, agent=None):
        """Is any agent (or this one) connected, to this pod or another?"""
        now = time.time() if now is None else now
        if self._here(now, agent):
            return True
        elsewhere = self._elsewhere(now)
        return bool(elsewhere) if agent is None else agent in elsewhere

    def connected_agents(self, now=None):
        now = time.time() if now is None else now
        return {a for a, seen in list(self._seen.items()) if now - seen < CONNECTED_FOR} | set(self._elsewhere(now))

    def call(self, method, args=(), timeout=CALL_TIMEOUT, targets=None):
        """Ask an agent (one of ``targets``, any when None); returns its answer. Raises
        AgentUnavailable, or AgentError with its error. With several pods, an agent connected to
        another pod is asked through that pod."""
        if method not in METHODS:
            raise AgentError(f'{method} is not something the agent answers.')
        now = time.time()
        here = {a for a, seen in list(self._seen.items()) if now - seen < CONNECTED_FOR}
        local = bool(here & set(targets)) if targets is not None else self._here(now)
        if not local:
            pods = {pod for agent, pod in self._elsewhere(now).items() if targets is None or agent in targets}
            if pods:
                from . import cluster
                answer = cluster.current.forward(sorted(pods)[0], method, list(args),
                                                 set(targets) if targets is not None else None, timeout)
                if answer is None:
                    raise AgentUnavailable(f'The local agent did not answer {method} within {timeout} s.')
                if answer.get('ok'):
                    return answer.get('result')
                raise (AgentUnavailable if answer.get('unavailable') else AgentError)(
                    answer.get('error') or f'{method} failed on the agent.')
        return self.call_here(method, args, timeout, targets)

    def call_here(self, method, args=(), timeout=CALL_TIMEOUT, targets=None):
        """Ask an agent connected to this pod."""
        if method not in METHODS:
            raise AgentError(f'{method} is not something the agent answers.')
        if targets is not None:
            now = time.time()
            targets = frozenset(targets)
            if not targets & {a for a, seen in list(self._seen.items()) if now - seen < CONNECTED_FOR}:
                raise AgentUnavailable('No local agent for this device is connected.')
        elif not self._here(time.time()):
            raise AgentUnavailable('The local agent is not connected.')
        with self._cond:
            if len(self._pending) >= MAX_PENDING:
                raise AgentUnavailable('The local agent has too much to do.')
            call = _Call(str(next(self._ids)), method, list(args), targets)
            self._calls[call.id] = call
            self._pending.append(call)
            self._cond.notify_all()
        try:
            grace = min(timeout, TAKE_GRACE)
            if not call.done.wait(grace):
                with self._cond:
                    gone = [] if call.taken else self._nobody_asking(targets, time.monotonic())
                    for agent in gone:
                        self._seen.pop(agent, None)      # the next calls fail at once, not after the grace
                    if gone:
                        self.last_seen = max(self._seen.values(), default=None)
                if gone:
                    raise AgentUnavailable('The local agent is not connected.')
                if not call.done.wait(timeout - grace):
                    raise AgentUnavailable(f'The local agent did not answer {method} within {timeout} s.')
        finally:
            with self._cond:
                self._calls.pop(call.id, None)
                if call in self._pending:
                    self._pending.remove(call)
        if not call.ok:
            raise (AgentUnavailable if call.unavailable else AgentError)(call.error or f'{method} failed on the agent.')
        return call.result

    def take(self, wait=MAX_WAIT, limit=20, agent=None):
        """The calls waiting for the agent, waiting up to ``wait`` seconds for the first one."""
        deadline = time.monotonic() + max(0.0, min(float(wait), MAX_WAIT))

        def mine(call):
            return call.targets is None or agent in call.targets

        with self._cond:
            era = self._era
            self._asking[agent] = None
            try:
                while self._era == era and not any(mine(c) for c in self._pending):
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return []
                    self._cond.wait(left)
                if self._era != era:
                    return []
                out = []
                for call in list(self._pending):
                    if len(out) >= limit:
                        break
                    if mine(call):
                        self._pending.remove(call)
                        call.taken, call.agent, call.taken_at = True, agent, time.monotonic()
                        out.append({'id': call.id, 'method': call.method, 'args': call.args})
                return out
            finally:
                if self._era == era:
                    self._asking[agent] = time.monotonic()

    def _nobody_asking(self, targets, now):
        """The agents (of ``targets``) that should have taken a call but didn't ask lately; empty
        when one of them is asking. Called under the lock."""
        mine = [a for a in self._seen if targets is None or a in targets]
        quiet = [a for a in mine if self._asking.get(a, 0) is not None
                 and now - (self._asking.get(a) or 0) > ASKED_RECENTLY]
        return quiet if len(quiet) == len(mine) else []

    def give_back(self, taken):
        """Calls an agent took but can't deliver (its link closed meanwhile): another agent, or
        this one once it is back, takes them instead of the caller waiting out its timeout."""
        with self._cond:
            for item in reversed(taken):
                call = self._calls.get(str(item['id']))
                if call is not None and call.taken and not call.done.is_set():
                    call.taken, call.agent, call.taken_at = False, None, None
                    self._pending.appendleft(call)
            self._cond.notify_all()

    def answer(self, call_id, ok, result=None, error=None, agent=None):
        """The agent's answer to one call. False when nobody waits for it any more, or when another
        agent took it: one site's agent must not answer for another's."""
        with self._cond:
            call = self._calls.get(str(call_id))
        if call is None or (agent is not None and call.agent is not None and call.agent != agent):
            return False
        call.ok, call.result, call.error = bool(ok), result, (str(error)[:300] if error else None)
        call.done.set()
        if call.agent is not None and call.taken_at is not None:
            ms = (time.monotonic() - call.taken_at) * 1000
            with self._cond:
                log = self._stats.setdefault(call.agent, collections.deque(maxlen=STATS_KEEP))
                log.append((time.time(), ms, call.ok, call.method, call.error))
        return True

    def report(self, agent, raw, now=None):
        """The agent's own numbers (floorbit-agent's /metrics, summed up), sent every half minute.
        Only known keys, only numbers: what an agent sends is not trusted."""
        if not isinstance(raw, dict):
            return
        clean = {k: raw[k] for k in REPORT_KEYS
                 if isinstance(raw.get(k), (int, float)) and not isinstance(raw.get(k), bool) and raw[k] >= 0}
        from .agent_plugins import clean_health
        plugins = clean_health(raw.get('plugins'))
        if plugins:
            clean['plugins'] = plugins
            for key, (pid, metric) in PLUGIN_NUMBERS.items():
                value = (plugins.get(pid) or {}).get('metrics', {}).get(metric)
                if value is not None and value >= 0:
                    clean[key] = max(clean.get(key) or 0, value)
        from .agent_plugins import clean_updates, clean_vrrp
        from .agent_settings import clean_report
        from .agent_updates import clean as clean_agent_update
        from .disk_budget import clean as clean_disk
        for key, cleaner in (('updates', clean_updates), ('vrrp', clean_vrrp), ('settings', clean_report),
                             ('agent_update', clean_agent_update), ('disk', clean_disk)):
            value = cleaner(raw.get(key))
            if value is not None:
                clean[key] = value
        if isinstance(raw.get('lease'), bool):
            clean['lease'] = raw['lease']      # it holds its group's lease (agent_ha.lease_holder)
        caps = raw.get('capabilities')
        if isinstance(caps, list):
            # What it can do (agent_ha.CAPABILITIES); names Floorbit doesn't know yet are kept to show.
            clean['capabilities'] = sorted({c for c in caps[:32]
                                            if isinstance(c, str) and re.match(r'^[a-z][a-z0-9_]{0,31}$', c)})
        # Where laptops on the event network reach the agent (the seat walk-through, seat_walk.py).
        lan_url = raw.get('lan_url')
        if isinstance(lan_url, str) and re.match(r'^https?://[A-Za-z0-9.:\[\]-]{1,120}(/[^\s]{0,60})?$', lan_url):
            clean['lan_url'] = lan_url
        # The ports the host publishes its front door on, when not 443/80 (compose.yml, issue #1361).
        ports = raw.get('front_door_ports')
        if isinstance(ports, dict):
            ports = {k: ports[k] for k in ('https', 'http')
                     if isinstance(ports.get(k), int) and not isinstance(ports[k], bool) and 0 < ports[k] < 65536}
            if ports:
                clean['front_door_ports'] = ports
        clean['at'] = time.time() if now is None else now
        with self._cond:
            before = self._reports.get(agent)
            self._reports[agent] = clean
        from . import agent_history
        agent_history.record(agent, before, clean, self.stats(agent, clean['at']))
        if plugins:
            from .agent_plugins import note_blocks
            note_blocks(agent, before, clean)
        if clean.get('updates'):
            from .agent_plugins import note_updates
            note_updates(agent, before, clean, now=clean['at'])
        if clean.get('agent_update'):
            from .agent_updates import note as note_agent_update
            note_agent_update(agent, before, clean, now=clean['at'])
        from .agent_ha import splits

        def step(report):
            mine = (report or {}).get('agent_update') or {}
            return mine.get('running'), mine.get('trial')
        if (((before or {}).get('vrrp') or {}).get('primary') != (clean.get('vrrp') or {}).get('primary')
                or (before or {}).get('lease') != clean.get('lease')
                or splits(before) != splits(clean)
                or (before or {}).get('capabilities') != clean.get('capabilities')
                # An agent of an HA group finished its update: the next one gets it now (agent_updates.py).
                or (before is not None and step(before) != step(clean))):
            # An agent became primary or stopped being it: a split (two primaries) or its end must reach
            # the agents' plugin config now, not at their next minute's pull (agent_ha.stand_by_for).
            from .agent_plugins import reload_agents
            reload_agents()

    def reported(self, agent, now=None):
        """What the agent last reported, or None when it never did or it's older than REPORT_FRESH."""
        now = time.time() if now is None else now
        with self._cond:
            found = self._reports.get(agent)
        return dict(found) if found and now - found['at'] < REPORT_FRESH else None

    def stats(self, agent, now=None):
        """The last hour of one agent's answers: how many, how many failed, the median time, the
        last error. Kept in memory only, so a restart starts over."""
        now = time.time() if now is None else now
        with self._cond:
            recent = [r for r in self._stats.get(agent) or () if now - r[0] < STATS_WINDOW]
        if not recent:
            return {'calls': 0, 'failed': 0, 'median_ms': None, 'last_error': None}
        times = sorted(r[1] for r in recent)
        failed = [r for r in recent if not r[2]]
        last = failed[-1] if failed else None
        return {'calls': len(recent), 'failed': len(failed), 'median_ms': round(times[len(times) // 2]),
                'last_error': {'at': last[0], 'method': last[3], 'error': last[4]} if last else None}


tunnel = Tunnel()


def inventory_feeds():
    """The agent's inventory plugins and their devices: ``[{plugin, name, items | error}]``."""
    return feeds('inventory_feeds')


def cable_feeds():
    """The agent's plugins that know cables (NetBox) and their cables, as ``inventory_feeds``."""
    return feeds('cable_feeds')


def feeds(method, args=()):
    """``[{plugin, name, base, base_name, items | error}]`` from the agent. Raises AgentUnavailable
    or AgentError. Feeds that don't look right are dropped.

    Once an agent serves only some tags, each group of connected agents (the same tags) is asked,
    and each group's feeds get their own id (``netbox.<agent id>``, the group's smallest id): two
    sites' NetBox servers must not mark each other's devices gone. One agent of a group answers
    for it, its primary first, so a pair doesn't fetch NetBox twice or list it twice.
    ``base`` and ``base_name`` stay the plugin's own."""
    from . import agent_ha
    scoped, everyone, _ = _routing()
    if not scoped:
        return _clean_feeds(tunnel.call(method, args, timeout=INVENTORY_TIMEOUT))
    agents = sorted(tunnel.connected_agents() & set(everyone))
    if not agents:
        raise AgentUnavailable('No local agent is connected.')
    names = {a['id']: a['name'] for a in load_data().get(KEY) or []}
    groups = agent_ha.one_per_group(agents)

    def ask(order):
        exc = None
        for agent in order:
            try:
                return _clean_feeds(tunnel.call(method, args, INVENTORY_TIMEOUT, {agent}))
            except (AgentUnavailable, AgentError) as e:
                exc = e
        raise exc

    out = []
    with ThreadPoolExecutor(len(groups)) as pool:
        futures = [(gid, pool.submit(ask, order)) for gid, order in groups]
        for gid, fut in futures:
            name = names.get(gid, gid)
            try:
                got = fut.result()
            except (AgentUnavailable, AgentError) as exc:
                out.append({'plugin': f'agent.{gid}', 'name': name, 'base': f'agent.{gid}',
                            'base_name': name, 'error': str(exc)[:300]})
                continue
            for f in got:
                f.update(plugin=f"{f['plugin']}.{gid}", name=f"{f['name']}, {name}"[:60])
                out.append(f)
    return out


def _clean_feeds(feeds):
    out = []
    for f in feeds if isinstance(feeds, list) else []:
        if not isinstance(f, dict) or not PLUGIN_ID_RE.match(str(f.get('plugin') or '')):
            continue
        name = str(f.get('name') or f['plugin'])[:60]
        base = {'plugin': f['plugin'], 'name': name, 'base': f['plugin'], 'base_name': name}
        if f.get('error') or not isinstance(f.get('items'), list):
            out.append({**base, 'error': str(f.get('error') or 'no devices sent')[:300]})
        else:
            out.append({**base, 'items': f['items']})
    return out


# ── The monitoring source it feeds ─────────────────────────────────────────────────────────────

SET_UP_EVERY = 30         # seconds an agent's "is monitoring set up?" answer is kept
SET_UP_RETRY = 5          # seconds before asking again when the agent didn't answer
_set_up = {'at': None, 'value': True}


def monitoring_set_up(now=None):
    """Has a connected agent a monitoring plugin that is set up? LibreNMS is on by default, so
    without asking, an agent with no LibreNMS URL got the status monitor's device list call every
    minute, and each one failed. Asked at most every SET_UP_EVERY seconds; while no agent can
    answer, the last answer stands (an agent away is not monitoring switched off)."""
    now = time.monotonic() if now is None else now
    if _set_up['at'] is not None and 0 <= now - _set_up['at'] < SET_UP_EVERY:
        return _set_up['value']
    if tunnel.connected_agents():
        # Kept only once an agent answered: right after it connects the first ask can miss, and the
        # pages' calls in the meantime would all go to an agent with nothing to answer them.
        try:
            _set_up['value'] = bool(ask('configured'))
            _set_up['at'] = now
        except AgentUnavailable:
            _set_up['at'] = now - SET_UP_EVERY + SET_UP_RETRY    # a hung link must not slow every page
        except AgentError:
            _set_up['value'] = False      # the agent answered: no monitoring plugin there
            _set_up['at'] = now
    return _set_up['value']

def monitoring_source():
    """The agent-fed monitoring source (floorbit/sources), made here to keep the import late."""
    from .plugins.base import PluginError
    from .sources import PluginMonitoring

    class AgentMonitoring(PluginMonitoring):
        """``sources.monitoring()`` while an agent is enrolled: every call goes through the tunnel.
        A failed or unanswered call is a PluginError, so the last good answer is used, marked stale."""

        def __init__(self):   # no registry or plugin spec: the plugin runs on the agent
            self.name = 'agent'
            self.label = 'Local agent'

        def _call(self, method, *args):
            try:
                return ask(method, args)
            except (AgentUnavailable, AgentError) as exc:
                raise PluginError(str(exc)) from None

        def enabled(self):
            return monitoring_set_up()

        def device_ports(self, hostname):
            from . import sources
            if sources.offline():
                return []
            try:
                return self._call('device_ports', hostname) or []
            except PluginError as exc:
                print(f'[agent] device_ports failed: {exc}')
                return []

        def port_clients(self, hostname):
            return self._call('port_clients', hostname) or []

        def neighbours(self, hostname):
            return self._call('neighbours', hostname) or []

        def active_alerts(self):
            # An agent older than this method says it doesn't know it: nothing is cleared then.
            try:
                rows = self._call('active_alerts')
            except PluginError as exc:
                print(f'[agent] active_alerts failed: {exc}')
                return None
            return rows if isinstance(rows, list) else None

        def device_facts(self, hostname):
            # An agent older than this method says it doesn't know it: discovery then has no facts.
            try:
                return self._call('device_facts', hostname) or {}
            except PluginError as exc:
                print(f'[agent] device_facts failed: {exc}')
                return {}

    return AgentMonitoring()

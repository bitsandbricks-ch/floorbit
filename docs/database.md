# Database: SQLite or Postgres

Floorbit keeps its state as a set of documents: `data.json` (the floor plan, accounts and
settings), saved floor plan templates, past events, plugin state, check-ins and the last good
monitoring data. They always live in a database, chosen by one setting, `FLOORBIT_DATABASE_URL`:

| `FLOORBIT_DATABASE_URL` | Where documents live | For |
| --- | --- | --- |
| *(not set)* | `floorbit.db`, one SQLite file in the state folder (`/app/state` in Docker) | the default; self-hosted setups on one server |
| `sqlite:////somewhere/else.db` | that SQLite file | the same, in another place |
| `postgresql://floorbit:password@db.example.com/floorbit` | a Postgres database | hosted Floorbit, several replicas, a managed database, backups by your DBA |

Note the four slashes for an absolute SQLite path (`sqlite:///` + `/somewhere/else.db`).
Postgres needs the `psycopg` package, which the Docker image has.

Earlier versions kept every document as a JSON file in the state folder when
`FLOORBIT_DATABASE_URL` wasn't set. That third way is gone, so every install runs the same code; the
files move into the database by themselves (below).

## Connections

Floorbit shares a small pool of connections between all its threads (page requests, live-update
streams and background jobs): at most `FLOORBIT_DATABASE_POOL` per process, **5** by default. A
thread that finds them all busy waits up to 30 seconds for one. A connection whose statement failed
is closed instead of reused.

That keeps Floorbit small on a shared Postgres: with the flow collector running too, count 5 per
process. Raise it for a busy event with many open screens; 1 works but makes every page wait for
every background job.

## Moving from the JSON files

An install that kept its documents as JSON files (every one without `FLOORBIT_DATABASE_URL`, before
the files were retired) needs nothing: update and restart.

- The first time Floorbit reads a document the database doesn't have yet, it **imports it from its
  file**, once. Your floor plan, accounts and settings are all there after the restart. A file cut
  short by a full disk is imported from the last complete copy beside it (`data.json.next`).
- After that the file is no longer read or written: **editing `data.json` by hand no longer does
  anything**. It stays where it was, so it doubles as a backup of the moment of the move. Delete it
  when you're happy.
- To go to Postgres later, make a backup under **Settings > Backup and restore**, set
  `FLOORBIT_DATABASE_URL` and restore it.

## What stays in the state folder

The database holds the documents above. These are still files in the state folder, so **keep a
volume on it** even with a database ([kubernetes.md](kubernetes.md#keep-the-volume)):

- hall background images,
- syslog and flow statistics.

## Logs

The audit log, the event timeline, the check-in history and the event recording are in the
database too, in the table `floorbit_log`, so every Floorbit pod writes the same log and a replaced
container loses nothing. Like documents, each log is imported from its `.jsonl` file the first
time it is used, once; the file then stays as a backup. A log is cut by deleting its oldest lines,
a few hundred at a time, never by writing the rest again. Floorbit's own log (what it prints) is
not in the database: it goes to the container's log ([syslog.md](syslog.md)); see
[audit.md](audit.md#where-it-is-kept) for how long audit entries stay.

## Big documents in an S3 bucket (optional)

Switch config copies ([configs.md](configs.md)) and archived events ([events.md](events.md)) are
files more than state: written once, read now and then, sometimes megabytes. With an S3-compatible
bucket set, their content goes there (gzipped, named by its SHA-256) and the database keeps only a
small pointer: the object's key, size and hash. Without one, they stay in the database as before.
The floor plan and the other documents always stay in the database.

| Variable | Default | What it is |
| --- | --- | --- |
| `FLOORBIT_S3_BUCKET` | *(empty: off)* | The bucket. Nothing goes to S3 without it. |
| `FLOORBIT_S3_ENDPOINT` | *(AWS)* | The endpoint of MinIO, Garage, Ceph and others, like `https://s3.example.com`. |
| `FLOORBIT_S3_REGION` | `us-east-1` | The bucket's region. |
| `FLOORBIT_S3_PREFIX` | `floorbit/` | A folder in the bucket; the documents go under `docs/` in it. |
| `FLOORBIT_S3_ACCESS_KEY`, `FLOORBIT_S3_ACCESS_KEY_FILE` | | The access key, or a file that holds it (a Kubernetes secret). |
| `FLOORBIT_S3_SECRET_KEY`, `FLOORBIT_S3_SECRET_KEY_FILE` | | The secret key, or a file that holds it. |

Floorbit needs to read, write and delete objects under the prefix (`s3:GetObject`, `s3:PutObject`,
`s3:DeleteObject`), nothing else. These are separate from the backup bucket (`S3_BACKUP_*`,
[backup.md](backup.md)); both may point at the same bucket with different prefixes.

Documents already in the database move to the bucket by themselves, up to 200 an hour; to move
them all now, run `flask --app app storage move-blobs`. **Before turning the bucket off**, run
`flask --app app storage move-blobs --back`: a pointer can only be read while the bucket is set.
A bucket that is away makes those documents unreadable for a while, like a database that is away;
the rest of Floorbit works on.

## Write volume

Every row Postgres writes goes into its write-ahead log (WAL), and a backup that archives WAL keeps
all of it for its retention time. Floorbit writes only what changed:

- A document is saved only when its text changed: saving the same thing again writes nothing.
- Telemetry (lite) writes each point once, when its minute or quarter hour is over.
- Endpoint sightings update a row's last-seen time every 5 minutes, not every read.
- A local agent's "last seen" goes into `data.json` every 10 minutes; whether it is connected right
  now comes from the link, not from the database.
- The stats (`stats.json`) are saved every 5 minutes.

On a CloudNativePG cluster, WAL is archived uncompressed by default, and `archive_timeout` (5 minutes)
closes a 16 MB segment in every 5 minutes that saw any write, from any database on the cluster:
up to 4.6 GB a day however little was written. Turn on WAL compression
(`spec.backup.barmanObjectStore.wal.compression: zstd`, or `gzip`) and size the backup retention for it.

## Schema and migrations

Floorbit creates its tables itself, on the first connection. Each schema change is a numbered step
that runs once and is recorded in the table `floorbit_schema`; all steps run in one transaction,
so a failed step leaves nothing behind. Two processes starting at the same moment (the web app and
the flow collector) take turns. The same steps run on SQLite and Postgres.

## Health

At start Floorbit waits up to 10 seconds (`FLOORBIT_DATABASE_WAIT`) for the database, for a
database container that comes up a little after it.

## Two saves at once

Requests and background tasks each load a whole document, change their part and save it. A save
keeps what others saved since it was loaded: objects merge key by key, and lists of objects with an
`id` (teams, seat blocks, incidents) item by item, so two crew members adding a team at the same
moment both keep theirs. Two saves that change the same value keep the last one.

With several replicas on one database, a save is written only if the row is still the version it
merged with; otherwise it merges again with the newer one (up to 8 times, then the save is refused
with an error instead of being lost). SQLite is one file on one server: for several replicas on
several nodes, use Postgres.

## Reading

Each document's update time is asked at most once a second. While it hasn't changed, Floorbit
reads the copy it already holds instead of fetching the whole document again, so a request that
looks at the floor plan several times costs no extra queries. Saves from this process show at
once; with several replicas, another one's save shows within that second.

## When the database is away

Floorbit keeps running without its database, whether it went away while running or wasn't there at
the start, and comes back by itself:

- **Reading** goes on from the last copy of each document this process read or saved, so the
  floor plan, the Seats view, the problems list and the big screens keep working. Live status from
  LibreNMS, the agents and Redis doesn't need the database and keeps updating.
- **Saving** is refused with `503` and `{"code": "database_unavailable"}` and a clear message
  (in German for German readers); nothing is queued or half saved. A document Floorbit hasn't read
  yet answers the same, never an empty one in its place. A page that needs one shows a short
  "Database unavailable" page that reloads itself every 10 seconds.
- **The crew pages** show a banner while it is away and "Database back" once it answers again.
- **Trying again**: the first try after 1 second, then the wait doubles up to 30 seconds. Between
  tries, requests don't wait on the database at all. While it answers, Floorbit asks it every
  15 seconds in the background, so the banner and `/healthz` notice an outage without a request.
- **Counters** that keep their counts in the database (DNS, LAN cache) wait until they have read
  them, so they never save a count that started from nothing over the stored one.

Started without the database, nothing has been read yet: signing in, and most pages, wait until it
is back. Set `SECRET_KEY` (the Kubernetes example does), so sessions signed before stay valid even
then; without it the generated key lives in the database too.

`GET /healthz` stays `200` and says `"database": "down"` with how long, because Floorbit keeps
serving and a restart wouldn't bring the database back. So Docker and Kubernetes leave it running
instead of restarting it in a loop. `GET /healthz?strict=1` answers `503` while the database is
away, for a load balancer that has another instance to send people to.

The log says where documents are kept, with the password left out, and when the database goes
away and comes back:

```
[store] Keeping documents in postgres (postgresql://floorbit:***@db.example.com/floorbit)
[store] The database postgres (...) doesn't answer (...). Pages show the last copies read and saving is off until it is back; trying again in the background.
[store] The database answers again after 42 s.
```

A dropped connection (a restart, a failover) is reopened once per request before it counts as away.

**Busy is not away.** Another program holding the SQLite file for writing (a backup tool, `sqlite3`
in a shell) makes a save wait up to 10 seconds, then answer `503` with
`{"code": "database_busy"}` and `Retry-After: 2`. The same happens when every pooled connection has
been in use for 30 seconds. Nothing counts as down, so there is no banner: the crew sees the
message and saves again.

## Tests

The suite runs on a fresh SQLite file per test, as Floorbit does by default.
`FLOORBIT_TEST_DATABASE=postgres pytest` runs it on the database in `FLOORBIT_TEST_POSTGRES_URL`
(emptied before each test). CI runs both.

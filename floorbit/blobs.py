"""Big, write-once documents in S3-compatible object storage, not in the database (issue #1668).

Off unless ``FLOORBIT_S3_BUCKET`` and its keys are set: then the database keeps the documents as
before. With them, the bodies of the documents that are files more than state (switch config
copies, archived events) go to the bucket, gzipped and named by their content's SHA-256; the
database row keeps only a small pointer (the object key, size and hash). Every row Postgres
writes is WAL it archives and keeps, and the database volume is shared; a bucket is cheaper for
megabytes nobody edits.

The data.json and the other documents Floorbit merges and compares while saving stay in the
database: they need its compare-and-swap (floorbit/store.py).

``move()`` takes the documents that are still in the database to the bucket (``--back`` brings
them home, before turning S3 off): ``flask --app app storage move-blobs``. The hourly retention
job (floorbit/retention.py) moves a batch of them too, so nothing needs doing after setting S3 up.

Settings (environment only: the bucket must be known before the database is read):

| Variable | |
| --- | --- |
| ``FLOORBIT_S3_ENDPOINT`` | ``https://s3.example.com`` for MinIO, Garage, Ceph...; empty for AWS |
| ``FLOORBIT_S3_REGION`` | ``us-east-1`` by default |
| ``FLOORBIT_S3_BUCKET`` | the bucket; nothing is offloaded without it |
| ``FLOORBIT_S3_PREFIX`` | a folder in the bucket, ``floorbit/`` by default |
| ``FLOORBIT_S3_ACCESS_KEY`` / ``_FILE`` | the access key, or a file holding it |
| ``FLOORBIT_S3_SECRET_KEY`` / ``_FILE`` | the secret key, or a file holding it |
"""
import gzip
import hashlib
import json
import os
import threading

from .database import DatabaseError

MARK = '{"_blob":'          # a stored body starting like this is a pointer, not the document
FOLDERS = ('configs', 'events')
SKIP = ('index.json', 'nightly.json')     # the config folder's own small, often-written documents
CACHE = 32                  # bodies kept in memory, newest last

_cache = {}
_lock = threading.Lock()


class BlobError(DatabaseError):
    """The bucket refused or is away: to callers, a database error like any other."""


def _secret(name):
    path = (os.environ.get(f'{name}_FILE') or '').strip()
    if path:
        try:
            with open(path, encoding='utf-8') as f:
                return f.read().strip()
        except OSError as exc:
            raise BlobError(f'{name}_FILE can not be read: {exc.strerror}') from None
    return (os.environ.get(name) or '').strip()


def settings():
    """The bucket's settings in the shape floorbit/s3_backup.py signs requests with, or None when off."""
    from . import s3_backup
    bucket = (os.environ.get('FLOORBIT_S3_BUCKET') or '').strip()
    if not bucket:
        return None
    s = {'endpoint': (os.environ.get('FLOORBIT_S3_ENDPOINT') or '').strip().rstrip('/'),
         'region': (os.environ.get('FLOORBIT_S3_REGION') or 'us-east-1').strip(),
         'bucket': bucket,
         'prefix': (os.environ.get('FLOORBIT_S3_PREFIX') or 'floorbit/').strip().lstrip('/'),
         'access_key': _secret('FLOORBIT_S3_ACCESS_KEY'), 'secret_key': _secret('FLOORBIT_S3_SECRET_KEY')}
    if not (s['access_key'] and s['secret_key']):
        raise BlobError('FLOORBIT_S3_BUCKET is set but its access key or secret key is not.')
    if not s3_backup.BUCKET_RE.match(s['bucket']) or not s3_backup.REGION_RE.match(s['region']):
        raise BlobError('FLOORBIT_S3_BUCKET or FLOORBIT_S3_REGION is not a valid name.')
    if not s3_backup.PREFIX_RE.match(s['prefix']) or '..' in s['prefix']:
        raise BlobError('FLOORBIT_S3_PREFIX may only hold letters, digits, ., _, - and /.')
    if s['prefix'] and not s['prefix'].endswith('/'):
        s['prefix'] += '/'
    return s


def enabled():
    try:
        return settings() is not None
    except BlobError as exc:
        print(f'[blobs] {exc} Documents stay in the database.')
        return False


def is_blob(key):
    """Is the document ``key`` (its path under the state folder) one that goes to the bucket?"""
    parts = str(key).split('/')
    if len(parts) < 2 or parts[-1] in SKIP or not parts[-1].endswith('.json'):
        return False
    return any(folder in parts[:-1] for folder in FOLDERS)


def is_pointer(stored):
    return isinstance(stored, str) and stored.startswith(MARK)


def _request(method, object_key, body=b''):
    from . import s3_backup
    s = settings()
    if s is None:
        raise BlobError('This document is in an S3 bucket, but FLOORBIT_S3_BUCKET is not set.')
    try:
        return s3_backup._request(s, method, s['prefix'] + object_key, body=body)
    except s3_backup.S3Error as exc:
        raise BlobError(str(exc)) from None


def store(key, text):
    """Put the document's text in the bucket; returns the pointer to keep in the database instead."""
    raw = text.encode('utf-8')
    digest = hashlib.sha256(raw).hexdigest()
    object_key = f'docs/{key}/{digest}.json.gz'
    _request('PUT', object_key, gzip.compress(raw, mtime=0))
    _remember(object_key, text)
    return json.dumps({'_blob': {'key': object_key, 'size': len(raw), 'sha256': digest}}, separators=(',', ':'))


def _pointer(stored):
    try:
        found = json.loads(stored)['_blob']
        return found['key'], found['sha256']
    except (ValueError, KeyError, TypeError):
        raise BlobError('A document pointer in the database is broken.') from None


def load(stored):
    """The document's text for a pointer ``store`` returned."""
    object_key, digest = _pointer(stored)
    with _lock:
        if object_key in _cache:
            return _cache[object_key]
    raw = gzip.decompress(_request('GET', object_key).content)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise BlobError(f'{object_key} in the bucket is not what Floorbit stored.')
    text = raw.decode('utf-8')
    _remember(object_key, text)
    return text


def forget(stored):
    """Delete the object a pointer names (the document was replaced or deleted). Never raises."""
    try:
        object_key, _ = _pointer(stored)
        with _lock:
            _cache.pop(object_key, None)
        _request('DELETE', object_key)
    except BlobError as exc:
        print(f'[blobs] could not delete an old copy from the bucket: {exc}')


def _remember(object_key, text):
    with _lock:
        _cache.pop(object_key, None)
        _cache[object_key] = text
        while len(_cache) > CACHE:
            _cache.pop(next(iter(_cache)))


def move(db, back=False, limit=None):
    """Documents to the bucket (or, with ``back``, home into the database), oldest first. Returns
    how many moved. Each is one row update; ``limit`` caps a round."""
    if not back and not enabled():
        return 0
    rows = db.run('SELECT doc_key, updated_at FROM floorbit_documents ORDER BY updated_at', fetch=True) or []
    moved = 0
    for key, stamp in rows:
        if limit is not None and moved >= limit:
            break
        if not is_blob(key):
            continue
        found = db.run('SELECT body FROM floorbit_documents WHERE doc_key = ? AND updated_at = ?',
                       (key, stamp), fetch=True)
        if not found or is_pointer(found[0][0]) != back:
            continue
        body = found[0][0]
        new = load(body) if back else store(key, body)
        # Only if nobody saved it meanwhile; the time stays, so readers' copies stay good.
        done = db.run('UPDATE floorbit_documents SET body = ? WHERE doc_key = ? AND updated_at = ? '
                      'RETURNING doc_key', (new, key, stamp), fetch=True)
        if done:
            moved += 1
            if back:
                forget(body)
    return moved


def register_cli(app):
    import click
    from flask.cli import AppGroup

    group = AppGroup('storage', help='Where Floorbit keeps big documents.')

    @group.command('move-blobs')
    @click.option('--back', is_flag=True, help='Bring them from the bucket back into the database.')
    def move_blobs(back):
        """Switch config copies and archived events to the S3 bucket (FLOORBIT_S3_*)."""
        from . import database
        if not back and not enabled():
            raise click.ClickException('Set FLOORBIT_S3_BUCKET and its keys first (docs/database.md).')
        try:
            moved = move(database.backend(), back=back)
        except BlobError as exc:
            raise click.ClickException(str(exc)) from None
        click.echo(f'Moved {moved} document(s) {"into the database" if back else "to the bucket"}.')

    app.cli.add_command(group)

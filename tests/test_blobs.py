"""Switch config copies and archived events in an S3 bucket, a pointer in the database (issue #1668).
No network: the bucket is a dict behind the signed-request helper."""
import gzip
import json

import pytest

from floorbit import blobs, database, retention, s3_backup, store


class FakeResp:
    def __init__(self, content=b""):
        self.content = content


@pytest.fixture
def bucket(app_module, monkeypatch):
    objects, calls = {}, []

    def request(s, method, key="", query=None, body=b"", stream=False):
        calls.append((method, key))
        assert s["bucket"] == "floorbit-docs" and s["access_key"] == "AKIAEXAMPLE"
        if method == "PUT":
            objects[key] = body
            return FakeResp()
        if method == "GET":
            if key not in objects:
                raise s3_backup.S3Error("The bucket answered 404: NoSuchKey")
            return FakeResp(objects[key])
        if method == "DELETE":
            objects.pop(key, None)
            return FakeResp()
        raise AssertionError(method)

    monkeypatch.setattr(s3_backup, "_request", request)
    monkeypatch.setattr(blobs, "_cache", {})
    return objects, calls


@pytest.fixture
def s3_on(monkeypatch, tmp_path):
    monkeypatch.setenv("FLOORBIT_S3_BUCKET", "floorbit-docs")
    monkeypatch.setenv("FLOORBIT_S3_ENDPOINT", "https://s3.example.com")
    monkeypatch.setenv("FLOORBIT_S3_ACCESS_KEY", "AKIAEXAMPLE")
    secret = tmp_path / "s3-secret"
    secret.write_text("example-secret\n")
    monkeypatch.setenv("FLOORBIT_S3_SECRET_KEY_FILE", str(secret))


def _config_path(name="sw-a-01", cid="c1"):
    return store.event_path("configs", name, f"{cid}.json")


def _row(path):
    db = database.backend()
    return db.run("SELECT body FROM floorbit_documents WHERE doc_key = ?", (database.key_for(path, db.root),),
                  fetch=True)[0][0]


def test_which_documents_go_to_the_bucket():
    assert blobs.is_blob("configs/sw-a-01/20261208-abc.json")
    assert blobs.is_blob("tenants/t1/events/2026/configs/sw-a-01/x.json")
    assert blobs.is_blob("events/20261208-0a1b2c3d.json")
    assert not blobs.is_blob("configs/index.json") and not blobs.is_blob("configs/nightly.json")
    assert not blobs.is_blob("data.json") and not blobs.is_blob("stats.json")


def test_without_a_bucket_everything_stays_in_the_database(bucket, monkeypatch):
    monkeypatch.delenv("FLOORBIT_S3_BUCKET", raising=False)
    objects, _ = bucket
    store.write_json(_config_path(), {"text": "hostname sw-a-01\n"})
    assert not objects and json.loads(_row(_config_path())) == {"text": "hostname sw-a-01\n"}


def test_a_config_copy_goes_to_the_bucket_and_reads_back(bucket, s3_on):
    objects, calls = bucket
    body = {"text": "hostname sw-a-01\n" * 2000}
    store.write_json(_config_path(), body)
    pointer = _row(_config_path())
    assert blobs.is_pointer(pointer) and len(pointer) < 300            # only the pointer in the database
    (key, stored), = objects.items()
    assert key.startswith("floorbit/docs/") and json.loads(gzip.decompress(stored)) == body
    blobs._cache.clear()
    database.backend()._docs.clear()
    assert store.read_json(_config_path()) == body
    # Saving the same again uploads the same object and writes no new row.
    store.write_json(_config_path(), body)
    assert _row(_config_path()) == pointer and len(objects) == 1
    # A new version replaces the old object; deleting the document deletes its object.
    store.write_json(_config_path(), {"text": "hostname sw-a-02\n"})
    assert len(objects) == 1 and _row(_config_path()) != pointer
    assert store.delete_json(_config_path())
    assert not objects
    assert ("DELETE", key) in calls


def test_existing_documents_move_to_the_bucket_and_back(bucket, s3_on, monkeypatch):
    objects, _ = bucket
    monkeypatch.delenv("FLOORBIT_S3_BUCKET")
    for cid in ("c1", "c2", "c3"):
        store.write_json(_config_path(cid=cid), {"text": cid})
    store.write_json(store.event_path("data.json"), {"stays": True})
    db = database.backend()
    stamps = db.run("SELECT doc_key, updated_at FROM floorbit_documents ORDER BY doc_key", fetch=True)
    monkeypatch.setenv("FLOORBIT_S3_BUCKET", "floorbit-docs")
    assert blobs.move(db, limit=2) == 2
    assert blobs.move(db) == 1 and blobs.move(db) == 0                  # one more, then nothing left
    assert len(objects) == 3 and all(blobs.is_pointer(_row(_config_path(cid=c))) for c in ("c1", "c2", "c3"))
    assert not blobs.is_pointer(_row(store.event_path("data.json")))
    # The update times stay, so no reader's copy goes stale and nothing looks changed.
    assert db.run("SELECT doc_key, updated_at FROM floorbit_documents ORDER BY doc_key", fetch=True) == stamps
    db._docs.clear()
    blobs._cache.clear()
    assert store.read_json(_config_path(cid="c2")) == {"text": "c2"}
    # Back home, before turning the bucket off.
    assert blobs.move(db, back=True) == 3
    assert not objects and json.loads(_row(_config_path(cid="c1"))) == {"text": "c1"}


def test_the_hourly_job_moves_them_and_the_command_does_all(bucket, s3_on, app_module, monkeypatch):
    monkeypatch.delenv("FLOORBIT_S3_BUCKET")
    store.write_json(_config_path(), {"text": "x"})
    monkeypatch.setenv("FLOORBIT_S3_BUCKET", "floorbit-docs")
    monkeypatch.setattr(retention, "prune_demo", lambda now=None, registry=None: {})
    assert retention.run_once()["moved_to_bucket"] == 1
    store.write_json(_config_path(cid="c9"), {"text": "y"})              # written straight to the bucket
    runner = app_module.app.test_cli_runner()
    out = runner.invoke(args=["storage", "move-blobs"])
    assert out.exit_code == 0 and "Moved 0 document(s) to the bucket" in out.output
    out = runner.invoke(args=["storage", "move-blobs", "--back"])
    assert out.exit_code == 0 and "Moved 2 document(s) into the database" in out.output


def test_a_bucket_that_is_away_is_a_database_error_not_a_crash(bucket, s3_on):
    objects, _ = bucket
    store.write_json(_config_path(), {"text": "x"})
    objects.clear()
    blobs._cache.clear()
    database.backend()._docs.clear()
    with pytest.raises(database.DatabaseError):
        store.read_json(_config_path())


def test_half_set_up_settings_keep_documents_in_the_database(bucket, monkeypatch, capsys):
    monkeypatch.setenv("FLOORBIT_S3_BUCKET", "floorbit-docs")
    monkeypatch.delenv("FLOORBIT_S3_ACCESS_KEY", raising=False)
    monkeypatch.delenv("FLOORBIT_S3_ACCESS_KEY_FILE", raising=False)
    assert not blobs.enabled()
    assert "access key or secret key" in capsys.readouterr().out
    store.write_json(_config_path(), {"text": "x"})
    assert not blobs.is_pointer(_row(_config_path()))

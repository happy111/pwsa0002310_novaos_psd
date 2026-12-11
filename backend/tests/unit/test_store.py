import io

import pytest

from agent.testing.fakes import FakeS3
from backend.store import AlreadyExists, Store


@pytest.fixture
def s3():
    return FakeS3()


@pytest.fixture
def store(s3):
    return Store(s3, "novos-agents", "psd-engine/")


def test_keys_and_uris(store):
    key = store.key("runs", "r1", "run.json")
    assert key == "psd-engine/runs/r1/run.json"
    assert store.uri(key) == "s3://novos-agents/psd-engine/runs/r1/run.json"
    assert store.key_of(store.uri(key)) == key
    with pytest.raises(ValueError):
        store.key_of("s3://other-bucket/x")


def test_json_round_trip_and_missing_key(store):
    store.put_json("psd-engine/a.json", {"n": 1})
    assert store.get_json("psd-engine/a.json") == {"n": 1}
    assert store.get_json("psd-engine/missing.json") is None


def test_write_once(store):
    # R-LC-2 / R-LC-3: an immutable record cannot be overwritten.
    store.put_json("psd-engine/decision.json", {"decision": "approve"}, create_only=True)
    with pytest.raises(AlreadyExists):
        store.put_json("psd-engine/decision.json", {"decision": "request_changes"}, create_only=True)
    assert store.get_json("psd-engine/decision.json") == {"decision": "approve"}


def test_every_write_uses_kms(store, s3):
    # NFR-1: the bucket policy rejects any write without SSE-KMS.
    store.put_json("psd-engine/a.json", {})
    store.put_bytes("psd-engine/b.bin", b"x")
    store.put_file("psd-engine/c.bin", io.BytesIO(b"y"))
    assert len(s3.writes) == 3
    assert all(w["ServerSideEncryption"] == "aws:kms" for w in s3.writes)


def test_list_dirs(store):
    for key in ("runs/r1/run.json", "runs/r2/run.json", "runs/r2/files/f1/meta.json", "runs.json"):
        store.put_json(store.key(key), {})
    assert store.list_dirs(store.key("runs")) == ["r1", "r2"]
    assert store.list_dirs(store.key("nothing")) == []

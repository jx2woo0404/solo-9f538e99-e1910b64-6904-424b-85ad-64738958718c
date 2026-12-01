"""Web API for cache reports, cache clear, and report-mode fallback."""

import io

import pytest

from mptcp_drill.app import create_app
from mptcp_drill.core import DrillStore


@pytest.fixture()
def client():
    app = create_app(DrillStore())
    app.config.update(TESTING=True)
    return app.test_client()


def start(client, payload=b"z" * 1000, cap=4, piece_size="100"):
    res = client.post(
        "/api/session",
        data={
            "file": (io.BytesIO(payload), "report.txt"),
            "cache_cap": str(cap),
            "piece_size": piece_size,
        },
        content_type="multipart/form-data",
    )
    assert res.status_code == 201, res.get_json()
    return res.get_json()["state"]


def deliver(client, link, *seqs):
    for seq in seqs:
        assert client.post("/api/dispatch", json={"link": link, "seq": seq}).status_code == 200
        assert client.post("/api/arrive", json={"link": link, "seq": seq}).status_code == 200


def state(client):
    return client.get("/api/state").get_json()["state"]


def test_report_generate_hold_release_flow(client):
    start(client)
    deliver(client, "A", 2, 3)
    snap = state(client)
    assert snap["receiver"]["cache_seqs"] == [2, 3]

    res = client.post("/api/report/generate")
    assert res.status_code == 200
    snap = res.get_json()["state"]
    assert snap["reports"]["held_count"] == 1
    assert snap["reports"]["held"][0]["cache_seqs"] == [2, 3]
    assert snap["reports"]["latest_received"] is None

    # Held report must not change the retransmit decision yet.
    rt = client.post("/api/retransmit", json={"link": "B"}).get_json()["state"]
    assert 2 in rt["ack"]["links"]["B"]["inflight_seqs"]
    assert rt["reports"]["last_retransmit"]["skipped_seqs"] == []

    # Release it: the sender now has an authoritative report.
    released = client.post("/api/report/release", json={}).get_json()["state"]
    assert released["reports"]["held_count"] == 0
    assert released["reports"]["latest_received"]["report_id"] == 1
    assert released["reports"]["latest_received"]["cache_seqs"] == [2, 3]


def test_release_report_skips_cached(client):
    start(client)
    deliver(client, "A", 2, 3)
    client.post("/api/report/generate")
    client.post("/api/report/release")
    rt = client.post("/api/retransmit", json={"link": "B"}).get_json()["state"]
    assert rt["reports"]["last_retransmit"]["skipped_seqs"] == [2, 3]
    assert 2 not in rt["ack"]["links"]["B"]["inflight_seqs"]


def test_release_specific_report_and_errors(client):
    start(client)
    deliver(client, "A", 2, 3)
    assert client.post("/api/report/release", json={}).status_code == 409
    client.post("/api/report/generate")
    assert client.post("/api/report/release", json={"report_id": 99}).status_code == 409
    assert client.post("/api/report/release", json={"report_id": "x"}).status_code == 400
    assert client.post("/api/report/release", json={"report_id": 1}).status_code == 200


def test_clear_cache_and_epoch(client):
    start(client)
    deliver(client, "A", 2, 3)
    client.post("/api/report/generate")
    client.post("/api/report/release")
    assert state(client)["receiver"]["cache_epoch"] == 0

    cleared = client.post("/api/cache/clear").get_json()["state"]
    assert cleared["receiver"]["cache_seqs"] == []
    assert cleared["receiver"]["cache_cleared"] == 1
    assert cleared["receiver"]["cache_epoch"] == 1

    client.post("/api/report/generate")
    client.post("/api/report/release")
    rt = client.post("/api/retransmit", json={"link": "B"}).get_json()["state"]
    inflight = rt["ack"]["links"]["B"]["inflight_seqs"]
    assert 2 in inflight and 3 in inflight
    assert rt["reports"]["last_retransmit"]["skipped_seqs"] == []


def test_report_mode_toggle_validation_and_fallback(client):
    start(client)
    deliver(client, "A", 2, 3)
    client.post("/api/report/generate")
    client.post("/api/report/release")

    assert client.post("/api/report/mode", json={}).status_code == 400
    off = client.post("/api/report/mode", json={"enabled": False}).get_json()["state"]
    assert off["reports"]["enabled"] is False

    rt = client.post("/api/retransmit", json={"link": "B"}).get_json()["state"]
    assert 2 in rt["ack"]["links"]["B"]["inflight_seqs"]
    assert 3 in rt["ack"]["links"]["B"]["inflight_seqs"]
    assert rt["reports"]["last_retransmit"]["skipped_seqs"] == []
    assert rt["reports"]["last_retransmit"]["report_enabled"] is False

    on = client.post("/api/report/mode", json={"enabled": True}).get_json()["state"]
    assert on["reports"]["enabled"] is True


def test_report_endpoints_require_session(client):
    for path in ("/api/report/generate", "/api/report/release", "/api/report/release_all",
                 "/api/cache/clear"):
        assert client.post(path).status_code == 404
    assert client.post("/api/report/mode", json={"enabled": True}).status_code == 404


def test_piece_snapshot_includes_cache_drops(client):
    start(client)
    deliver(client, "A", 2, 3)
    client.post("/api/cache/clear")
    snap = state(client)
    by_seq = {p["seq"]: p for p in snap["pieces"]}
    assert by_seq[2]["cache_drops"] == 1
    assert by_seq[3]["cache_drops"] == 1

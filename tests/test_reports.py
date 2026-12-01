"""Cache-report / retransmission-skip semantics."""

import pytest

from mptcp_drill.core import DrillError, DrillSession


def make_session(payload: bytes, cap: int = 8, piece_size: int = 100):
    return DrillSession("report.bin", payload, cache_cap=cap, piece_size=piece_size)


def send_and_arrive(session, link, *seqs):
    for seq in seqs:
        session.dispatch(link, seq)
        session.arrive(link, seq)


def cache_abc(session, seqs=(2, 3)):
    """Bring fragments out of order into the cache with a gap at #0."""
    for seq in seqs:
        session.dispatch("A", seq)
        session.arrive("A", seq)


def test_no_report_means_retransmit_resends_cached_fragments():
    s = make_session(b"a" * 1000, cap=4)
    cache_abc(s)
    assert s.snapshot()["receiver"]["cache_seqs"] == [2, 3]

    s.retransmit("B")
    snap = s.snapshot()
    # Without a report the sender has no idea the receiver already holds 2,3.
    assert set(snap["ack"]["links"]["B"]["inflight_seqs"]) >= {0, 1, 2, 3}
    assert snap["reports"]["last_retransmit"]["skipped_seqs"] == []


def test_generated_but_held_report_does_not_affect_sender():
    s = make_session(b"b" * 1000, cap=4)
    cache_abc(s)
    s.generate_cache_report()
    snap = s.snapshot()
    assert snap["reports"]["held_count"] == 1
    assert snap["reports"]["latest_received"] is None

    s.retransmit("B")
    snap = s.snapshot()
    assert 2 in snap["ack"]["links"]["B"]["inflight_seqs"]
    assert snap["reports"]["last_retransmit"]["skipped_seqs"] == []


def test_released_report_lets_sender_skip_cached_fragments():
    s = make_session(b"c" * 1000, cap=4)
    cache_abc(s)
    s.generate_cache_report()
    s.release_cache_report()

    s.retransmit("B")
    snap = s.snapshot()
    inflight = snap["ack"]["links"]["B"]["inflight_seqs"]
    assert 2 not in inflight and 3 not in inflight
    assert set(inflight) == {0, 1, 4, 5, 6, 7, 8, 9}
    report = snap["reports"]["last_retransmit"]
    assert report["skipped_seqs"] == [2, 3]
    assert report["used_report_id"] == 1


def test_skip_never_releases_sender_copy():
    s = make_session(b"d" * 1000, cap=4)
    cache_abc(s)
    s.generate_cache_report()
    s.release_cache_report()
    s.retransmit("B")
    snap = s.snapshot()
    # Skipped-but-cached fragments are still retained: only DATA ACK releases.
    assert 2 in snap["sender"]["retained_seqs"]
    assert 3 in snap["sender"]["retained_seqs"]
    assert snap["ack"]["data_ack_pieces"] == 0
    # And they are still not data-acked.
    assert s.pieces[2].end > s.data_ack


def test_data_ack_release_is_independent_of_reports():
    s = make_session(b"e" * 300, cap=4)
    for seq in range(3):
        s.dispatch("A", seq)
        s.arrive("A", seq)
    snap = s.snapshot()
    assert snap["sender"]["retained_count"] == 0
    assert snap["ack"]["data_ack_pieces"] == 3


def test_report_mode_off_falls_back_to_resending_everything():
    s = make_session(b"f" * 1000, cap=4)
    cache_abc(s)
    s.generate_cache_report()
    s.release_cache_report()
    s.set_report_mode(False)

    s.retransmit("B")
    snap = s.snapshot()
    assert 2 in snap["ack"]["links"]["B"]["inflight_seqs"]
    assert 3 in snap["ack"]["links"]["B"]["inflight_seqs"]
    assert snap["reports"]["last_retransmit"]["skipped_seqs"] == []
    assert snap["reports"]["last_retransmit"]["report_enabled"] is False
    assert snap["reports"]["enabled"] is False


def test_report_mode_can_be_reenabled():
    s = make_session(b"g" * 1000, cap=4)
    cache_abc(s)
    s.generate_cache_report()
    s.release_cache_report()
    s.set_report_mode(False)
    s.set_report_mode(True)
    s.retransmit("B")
    snap = s.snapshot()
    assert snap["reports"]["last_retransmit"]["skipped_seqs"] == [2, 3]


def test_clear_cache_then_post_clear_report_resends_lost_fragments():
    s = make_session(b"h" * 1000, cap=4)
    cache_abc(s)  # #2/#3 cached
    s.generate_cache_report()
    s.release_cache_report()  # sender knows 2,3 cached

    s.clear_cache()
    assert s.snapshot()["receiver"]["cache_seqs"] == []
    snap = s.snapshot()
    assert snap["receiver"]["cache_cleared"] == 1
    assert snap["receiver"]["cache_epoch"] == 1

    # A post-clear report is authoritative and lists nothing.
    s.generate_cache_report()
    s.release_cache_report()

    s.retransmit("B")
    snap = s.snapshot()
    inflight = snap["ack"]["links"]["B"]["inflight_seqs"]
    assert 2 in inflight and 3 in inflight
    assert snap["reports"]["last_retransmit"]["skipped_seqs"] == []


def test_late_old_report_cannot_block_dropped_fragments():
    s = make_session(b"i" * 1000, cap=4)
    cache_abc(s)
    s.generate_cache_report()  # r1 epoch 0, holds [2,3]
    s.clear_cache()
    s.generate_cache_report()  # r2 epoch 1, holds []

    # Deliver the newer report first, then an out-of-order older one.
    s.release_cache_report(2)
    s.release_cache_report(1)

    snap = s.snapshot()
    assert snap["reports"]["latest_received"]["report_id"] == 2
    assert snap["reports"]["stale_ignored"] == 1

    s.retransmit("B")
    snap = s.snapshot()
    assert 2 in snap["ack"]["links"]["B"]["inflight_seqs"]
    assert 3 in snap["ack"]["links"]["B"]["inflight_seqs"]
    assert snap["reports"]["last_retransmit"]["skipped_seqs"] == []


def test_out_of_order_release_of_same_epoch_newest_wins():
    s = make_session(b"j" * 1000, cap=4)
    cache_abc(s)
    s.generate_cache_report()  # r1 epoch 0 [2,3]
    s.dispatch("A", 4)
    s.arrive("A", 4)
    s.generate_cache_report()  # r2 epoch 0 [2,3,4]
    # Release newer then older.
    s.release_cache_report(2)
    s.release_cache_report(1)
    snap = s.snapshot()
    assert snap["reports"]["latest_received"]["report_id"] == 2
    assert snap["reports"]["stale_ignored"] == 1

    s.retransmit("B")
    snap = s.snapshot()
    assert set(snap["reports"]["last_retransmit"]["skipped_seqs"]) == {2, 3, 4}


def test_release_unknown_or_empty_report_errors():
    s = make_session(b"k" * 300, cap=4)
    with pytest.raises(DrillError, match="没有暂扣"):
        s.release_cache_report()
    s.generate_cache_report()
    with pytest.raises(DrillError, match="不在接收端暂扣队列"):
        s.release_cache_report(99)


def test_release_all_reports_delivers_oldest_first():
    s = make_session(b"l" * 1000, cap=4)
    cache_abc(s)
    s.generate_cache_report()
    s.dispatch("A", 4)
    s.arrive("A", 4)
    s.generate_cache_report()
    snap = s.release_all_cache_reports()
    assert snap["reports"]["held_count"] == 0
    assert snap["reports"]["released"] == 2
    assert snap["reports"]["latest_received"]["report_id"] == 2


def test_skip_report_seqs_already_data_acked_are_ignored():
    s = make_session(b"m" * 500, cap=4)
    # Cache #2,#3, report them, then fill the gap so they get DATA ACKed.
    cache_abc(s, seqs=(2, 3))
    s.generate_cache_report()
    s.release_cache_report()
    send_and_arrive(s, "B", 0, 1)  # drains cache, data ACK = 4
    assert s.snapshot()["receiver"]["cache_seqs"] == []

    # Retransmit should neither skip nor resend the now-released 2,3.
    remaining = [4]
    s.dispatch("B", 4)
    with pytest.raises(DrillError):
        s.retransmit("B")
    snap = s.snapshot()
    assert set(snap["sender"]["retained_seqs"]) == set(remaining)


def test_retransmit_reports_skip_even_when_nothing_else_to_send():
    s = make_session(b"n" * 300, cap=4)  # 3 pieces
    for seq in (0, 1, 2):
        s.dispatch("A", seq)
        s.arrive("A", seq)
    # Everything is data-acked; nothing to send and nothing cached.
    with pytest.raises(DrillError):
        s.retransmit("B")


def test_preclear_report_released_after_clear_does_not_skip_dropped():
    s = make_session(b"p" * 1000, cap=4)
    cache_abc(s)
    s.generate_cache_report()  # r1 epoch 0 [2,3], held
    s.clear_cache()
    # Release the pre-clear report: the sender's latest is now epoch 0, but its
    # skip set is filtered so a *dropped* fragment is not treated as cached.
    s.release_cache_report(1)
    snap = s.snapshot()
    assert snap["reports"]["latest_received"]["report_id"] == 1

    s.retransmit("B")
    snap = s.snapshot()
    inflight = snap["ack"]["links"]["B"]["inflight_seqs"]
    # The pre-clear report still listed 2,3, but they are no longer cached, so
    # they must be resent, not skipped.
    assert 2 in inflight and 3 in inflight
    last = snap["reports"]["last_retransmit"]
    assert last["skipped_seqs"] == []
    assert last["report_stale"] is True
    assert last["used_report_id"] is None


def test_clear_without_new_report_safely_resends():
    s = make_session(b"q" * 1000, cap=4)
    cache_abc(s)
    s.generate_cache_report()
    s.release_cache_report()  # sender holds epoch 0 [2,3]
    s.clear_cache()           # no new report yet
    snap = s.snapshot()
    assert snap["reports"]["latest_received"]["epoch"] == 0
    assert snap["receiver"]["cache_epoch"] == 1

    s.retransmit("B")
    snap = s.snapshot()
    inflight = snap["ack"]["links"]["B"]["inflight_seqs"]
    assert 2 in inflight and 3 in inflight
    last = snap["reports"]["last_retransmit"]
    assert last["skipped_seqs"] == []
    assert last["report_stale"] is True


def test_report_created_at_and_payload_shape():
    s = make_session(b"o" * 500, cap=4)
    cache_abc(s)
    snap = s.generate_cache_report()
    held = snap["reports"]["held"]
    assert held[0]["report_id"] == 1
    assert held[0]["epoch"] == 0
    assert held[0]["rcv_next"] == 0
    assert held[0]["cache_seqs"] == [2, 3]
    assert "created_at" in held[0]

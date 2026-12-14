"""
Tests for the graphite metrics sender in aprs2_graphite.py: a full queue
must not crash or stall the sender.
"""

import logging
import queue
import types

import pytest

import aprs2_graphite


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(aprs2_graphite.time, 'monotonic', lambda: now[0])

    def advance(seconds):
        now[0] += seconds
    return advance


class CountingQueue(queue.Queue):
    """A queue counting how many times a sender waited for room."""
    def __init__(self, maxsize):
        super().__init__(maxsize)
        self.waits = 0

    def put(self, item, block=True, timeout=None):
        try:
            return super().put(item, block=False)
        except queue.Full:
            self.waits += 1
            raise


@pytest.fixture
def sender(monkeypatch, clock):
    """A sender over a connected graphite thread stand-in, which nothing consumes from."""
    thread = types.SimpleNamespace(graphite=object(), queue=CountingQueue(2), drop_until=None)
    monkeypatch.setattr(aprs2_graphite, 'g_thread', thread)
    s = aprs2_graphite.GraphiteSender(logging.getLogger('test-graphite'), 'server.T2X')
    s.thread = thread
    return s


def test_metrics_are_queued(sender):
    assert sender.send('score', 1.5) is True
    assert sender.thread.queue.get_nowait() == ('aprs2.server.T2X.score', 1.5)


def test_not_queued_while_disconnected(sender):
    sender.thread.graphite = None
    assert sender.send('score', 1) is None
    assert sender.thread.queue.empty()


def test_full_queue_drops_the_metric(sender, caplog):
    assert sender.send('a', 1) is True
    assert sender.send('b', 2) is True
    assert sender.send('c', 3) is False
    assert "queue full" in caplog.text


def test_full_queue_is_waited_for_only_once(sender, clock, caplog):
    sender.send('a', 1)
    sender.send('b', 2)
    for i in range(500):
        assert sender.send('m%d' % i, i) is False
    assert sender.thread.queue.waits == 1
    assert caplog.text.count("queue full") == 1

    # still full after the holdoff: one more wait
    clock(aprs2_graphite.queue_full_holdoff + 1)
    assert sender.send('x', 1) is False
    assert sender.send('y', 1) is False
    assert sender.thread.queue.waits == 2


def test_sending_resumes_after_the_holdoff(sender, clock):
    sender.send('a', 1)
    sender.send('b', 2)
    assert sender.send('c', 3) is False

    # room in the queue again, but still within the holdoff
    sender.thread.queue.get_nowait()
    assert sender.send('d', 4) is False

    clock(aprs2_graphite.queue_full_holdoff + 1)
    assert sender.send('e', 5) is True
    assert sender.thread.drop_until is None

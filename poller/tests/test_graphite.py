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


# ---- the sending thread ----

import graphitesend


class FakeClient:
    """Stands in for graphitesend.GraphiteClient."""
    instances = []
    connect_exc = None

    def __init__(self, **kwargs):
        if FakeClient.connect_exc:
            raise FakeClient.connect_exc
        self.kwargs = kwargs
        self.socket = object()
        self.sent = []
        self.send_exc = None
        self.disconnect_exc = None
        self.disconnected = False
        FakeClient.instances.append(self)

    def send(self, metric, value):
        if self.send_exc:
            raise self.send_exc
        self.sent.append((metric, value))

    def disconnect(self):
        self.disconnected = True
        self.socket = None
        if self.disconnect_exc:
            raise self.disconnect_exc


@pytest.fixture
def client(monkeypatch):
    FakeClient.instances = []
    FakeClient.connect_exc = None
    monkeypatch.setattr(aprs2_graphite.graphitesend, 'GraphiteClient', FakeClient)
    return FakeClient


@pytest.fixture
def thread(client, clock):
    """A graphite thread object without its consumer thread running."""
    t = aprs2_graphite.GraphiteThread.__new__(aprs2_graphite.GraphiteThread)
    t.log = logging.getLogger('test-graphite')
    t.graphite = None
    t.last_connect_attempt = None
    t.drop_until = None
    t.queue = queue.Queue(10)
    t.stopping = aprs2_graphite.threading.Event()
    return t


def test_connect(thread, client):
    thread.check_connect()
    assert len(client.instances) == 1
    assert thread.graphite is client.instances[0]
    assert thread.graphite.kwargs == {'fqdn_squash': True, 'graphite_server': 't2graph.aprs2.net', 'graphite_port': 2003}
    # connected: nothing more to do
    thread.check_connect()
    assert len(client.instances) == 1


def test_failed_connect_is_retried_after_the_reconnect_interval(thread, client, clock, caplog):
    client.connect_exc = graphitesend.GraphiteSendException("no route")
    thread.check_connect()
    assert thread.graphite is None
    assert "Failed to connect to Graphite" in caplog.text

    client.connect_exc = None
    clock(aprs2_graphite.reconnect_interval - 1)
    thread.check_connect()
    assert thread.graphite is None

    clock(1)
    thread.check_connect()
    assert thread.graphite is client.instances[0]


def test_client_which_lost_its_socket_is_replaced(thread, client, clock):
    thread.check_connect()
    old = thread.graphite
    old.socket = None

    # not right away: while waiting, senders see that we are disconnected
    client.connect_exc = IOError("down")
    clock(aprs2_graphite.reconnect_interval)
    thread.check_connect()
    assert thread.graphite is None

    client.connect_exc = None
    clock(aprs2_graphite.reconnect_interval)
    thread.check_connect()
    assert thread.graphite is not None and thread.graphite is not old


def test_transmit(thread, client):
    thread.check_connect()
    thread.transmit('aprs2.server.T2X.score', 1.5)
    assert thread.graphite.sent == [('aprs2.server.T2X.score', 1.5)]


def test_transmit_while_disconnected_drops_the_metric(thread):
    thread.transmit('aprs2.server.T2X.score', 1.5)
    assert thread.graphite is None


@pytest.mark.parametrize('disconnect_exc', [None, IOError("already gone")])
def test_failed_send_disconnects(thread, client, caplog, disconnect_exc):
    thread.check_connect()
    c = thread.graphite
    c.send_exc = graphitesend.GraphiteSendException("broken pipe")
    c.disconnect_exc = disconnect_exc
    thread.transmit('m', 1)
    assert c.disconnected is True
    assert thread.graphite is None
    assert "Graphite send failed" in caplog.text


class ScriptedQueue:
    """
    A queue which hands out the given items, an Empty for each None, and
    stops the consumer after the last one.
    """
    def __init__(self, thread, items):
        self.thread = thread
        self.items = list(items)
        self.done = 0

    def get(self, block=True, timeout=None):
        item = self.items.pop(0)
        if not self.items:
            self.thread.stopping.set()
        if item is None:
            raise queue.Empty()
        return item

    def task_done(self):
        self.done += 1


def consume(thread, items):
    thread.queue = ScriptedQueue(thread, items)
    thread._GraphiteThread__consume()
    return thread.queue


def test_consumer_sends_the_queued_metrics(thread, client):
    q = consume(thread, [('a', 1), ('b', 2)])
    assert client.instances[0].sent == [('a', 1), ('b', 2)]
    assert q.done == 2


def test_consumer_reconnects_while_idle(thread, client, clock):
    # senders queue nothing while disconnected, so an idle consumer has to reconnect
    client.connect_exc = IOError("down")
    consume(thread, [None])
    assert thread.graphite is None
    client.connect_exc = None
    clock(aprs2_graphite.reconnect_interval)
    thread.stopping.clear()
    consume(thread, [None])
    assert thread.graphite is client.instances[0]


def test_consumer_survives_a_failing_reconnect(thread, monkeypatch, caplog):
    def crash():
        raise RuntimeError("unexpected")
    monkeypatch.setattr(thread, 'check_connect', crash)
    consume(thread, [None, None])
    assert caplog.text.count("reconnect failed") == 2


def test_consumer_survives_a_bad_item(thread, client, caplog):
    q = consume(thread, [('a', 1), 'not a pair of things', ('b', 2)])
    assert client.instances[0].sent == [('a', 1), ('b', 2)]
    # the bad item is marked done too, so that the queue can be joined
    assert q.done == 3
    assert "GraphiteThread: Traceback" in caplog.text


def test_thread_runs(client, monkeypatch):
    """The real thing: a sender, the queue and the consumer thread."""
    monkeypatch.setattr(aprs2_graphite, 'g_thread', None)
    s = aprs2_graphite.GraphiteSender(logging.getLogger('test-graphite'), 'server.T2X')
    t = aprs2_graphite.g_thread
    try:
        assert isinstance(t, aprs2_graphite.GraphiteThread)
        assert s.send('score', 1.5) is True
        assert s.send('ok', 1) is True
        t.queue.join()
        assert client.instances[0].sent == [('aprs2.server.T2X.score', 1.5), ('aprs2.server.T2X.ok', 1)]

        # another sender uses the same thread
        aprs2_graphite.GraphiteSender(logging.getLogger('test-graphite'), 'server.T2Y').send('ok', 0)
        assert aprs2_graphite.g_thread is t
        t.queue.join()
        assert client.instances[0].sent[-1] == ('aprs2.server.T2Y.ok', 0)
    finally:
        t.stopping.set()


def test_concurrent_senders_start_one_thread(monkeypatch):
    # The polling threads make their senders at the same time, and the
    # graphite thread is slow to start: it connects first.
    import threading
    import time
    started = []
    class SlowThread:
        def __init__(self, log):
            started.append(self)
            time.sleep(0.05)
    monkeypatch.setattr(aprs2_graphite, 'g_thread', None)
    monkeypatch.setattr(aprs2_graphite, 'GraphiteThread', SlowThread)
    log = logging.getLogger('test-graphite')
    threads = [threading.Thread(target=aprs2_graphite.GraphiteSender, args=(log, 'server.T2X')) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(started) == 1
    assert aprs2_graphite.g_thread is started[0]

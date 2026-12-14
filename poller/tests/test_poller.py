"""
Tests for the poller process in aprs2net-poller.py: how a poll result is
turned into server state and stored.
"""

import logging
import types

import pytest


class FakeRedis:
    def __init__(self):
        self.status = {}
        self.logs = []
        self.messages = []
        self.avail_calls = []

    def getServerStatus(self, id):
        return self.status.get(id)

    def setServerStatus(self, id, state):
        self.status[id] = state

    def storeServerLog(self, id, entry):
        self.logs.append((id, entry))

    def sendServerStatusMessage(self, msg):
        self.messages.append(msg)

    def updateAvail(self, id, seconds, is_up):
        self.avail_calls.append((id, seconds, is_up))
        return (99.0, 98.0)


class FakePoll:
    """Stands in for aprs2_poll.Poll with a scripted outcome."""
    outcome = True
    props = {}
    raise_exc = None

    def __init__(self, log, server, red, software_type_cache, rates_cache, address_map):
        self.log = log
        self.properties = dict(FakePoll.props)
        self.errors = []

    def poll(self):
        self.log.info("fake poll")
        if FakePoll.raise_exc:
            raise FakePoll.raise_exc
        if not FakePoll.outcome:
            self.errors.append(['web-http-fail', 'down'])
        return FakePoll.outcome

    def error(self, code, msg):
        self.errors.append([code, msg])
        return False


@pytest.fixture
def poller(poller_module, monkeypatch):
    monkeypatch.setattr(poller_module.aprs2_poll, 'Poll', FakePoll)
    FakePoll.outcome = True
    FakePoll.props = {'id': 'T2TEST', 'type': 'aprsc', 'soft': 'aprsc', 'vers': '2.1.19', 'os': 'Linux', 'score': 12.5}
    FakePoll.raise_exc = None

    metrics = []

    class FakeSender:
        def __init__(self, log, fqdn):
            self.fqdn = fqdn

        def send(self, metric, value):
            metrics.append((self.fqdn, metric, value))
    monkeypatch.setattr(poller_module.aprs2_graphite, 'GraphiteSender', FakeSender)

    now = [10000]
    monkeypatch.setattr(poller_module.time, 'time', lambda: now[0])

    p = poller_module.Poller.__new__(poller_module.Poller)
    p.log = logging.getLogger('test-poller')
    p.log_poller = logging.getLogger('test-poller.poll')
    p.red = FakeRedis()
    p.software_type_cache = {}
    p.rates_cache = {}
    p.address_map = {}
    p.poll_interval = 300
    p.metrics = metrics
    p.now = now
    return p


SERVER = {'id': 'T2TEST', 'ipv4': '10.0.0.1'}


def test_successful_poll_stores_state(poller):
    poller.perform_poll(SERVER)
    state = poller.red.status['T2TEST']
    assert state['status'] == 'ok'
    assert state['props']['score'] == 12.5
    assert state['errors'] == []
    assert state['last_test'] == 10000
    assert state['last_change'] == 10000
    assert poller.red.messages[0] == {'config': SERVER, 'status': state}
    assert poller.red.logs[0][0] == 'T2TEST'
    assert 'fake poll' in poller.red.logs[0][1]['log']
    assert ('server.T2TEST', 'ok', 1) in poller.metrics
    assert ('server.T2TEST', 'score', 12.5) in poller.metrics


def test_failed_poll_keeps_software_info_from_previous(poller):
    poller.perform_poll(SERVER)
    FakePoll.outcome = False
    FakePoll.props = {}
    poller.now[0] = 10300
    poller.perform_poll(SERVER)
    state = poller.red.status['T2TEST']
    assert state['status'] == 'fail'
    assert state['errors'] == [['web-http-fail', 'down']]
    assert state['props']['soft'] == 'aprsc' and state['props']['vers'] == '2.1.19'
    assert 'score' not in state['props']
    assert state['last_change'] == 10300
    assert ('server.T2TEST', 'ok', 0) in poller.metrics


def test_last_change_only_moves_on_status_change(poller):
    poller.perform_poll(SERVER)
    poller.now[0] = 10300
    poller.perform_poll(SERVER)
    assert poller.red.status['T2TEST']['last_change'] == 10000
    assert poller.red.status['T2TEST']['last_test'] == 10300


def test_availability_updated_between_regular_polls(poller):
    poller.perform_poll(SERVER)
    assert poller.red.avail_calls == []   # no previous test to measure from
    poller.now[0] = 10300
    poller.perform_poll(SERVER)
    assert poller.red.avail_calls == [('T2TEST', 300, True)]
    assert poller.red.status['T2TEST']['avail_3'] == 99.0
    # a gap of three intervals or more is not counted
    poller.now[0] = 10300 + 900
    poller.perform_poll(SERVER)
    assert len(poller.red.avail_calls) == 1


def test_availability_not_updated_when_out_of_service(poller):
    server = dict(SERVER, out_of_service=True)
    poller.perform_poll(server)
    poller.now[0] = 10300
    poller.perform_poll(server)
    assert poller.red.avail_calls == []


def test_crashing_poll_is_a_failure(poller):
    FakePoll.raise_exc = RuntimeError("boom")
    poller.perform_poll(SERVER)
    state = poller.red.status['T2TEST']
    assert state['status'] == 'fail'
    assert state['errors'][0][0] == 'crash'
    assert 'boom' in state['errors'][0][1]


# ---- startup ----

CONFIG = """
[poller]
site_descr=Test Site, FI
poll_interval=120
portal_servers_url=https://portal.example.com/servers
portal_rotates_url=https://portal.example.com/rotates
portal_min_servers_pct=30
"""


class FakeConfigManager:
    def __init__(self, log, red, servers_url, rotates_url, min_servers_pct=None):
        self.args = (red, servers_url, rotates_url, min_servers_pct)
        self.started = False

    def start(self):
        self.started = True


class StartRedis(FakeRedis):
    def __init__(self, **kwargs):
        super().__init__()
        self.kwargs = kwargs
        self.web_config = None

    def setWebConfig(self, conf):
        self.web_config = conf


@pytest.fixture
def start(poller_module, monkeypatch, tmp_path):
    logging_configs = []
    monkeypatch.setattr(poller_module.logging.config, 'fileConfig', logging_configs.append)
    # the constructor switches log timestamps to UTC, for the whole process
    monkeypatch.setattr(logging.Formatter, 'converter', logging.Formatter.converter)
    monkeypatch.setattr(poller_module.aprs2_redis, 'APRS2Redis', StartRedis)
    monkeypatch.setattr(poller_module.aprs2_config, 'ConfigManager', FakeConfigManager)

    def start(config=CONFIG):
        path = tmp_path / 'poller.conf'
        path.write_text(config)
        p = poller_module.Poller(str(path))
        assert logging_configs == [str(path)]
        return p
    return start


def test_startup(start, poller_module):
    p = start()
    assert p.poll_interval == 120
    assert p.web_config == {'site_descr': 'Test Site, FI'}
    # the poller uses the default redis database, the DNS driver another
    assert p.red.kwargs == {}
    assert p.red.web_config == p.web_config
    assert p.config_manager.args == (p.red, 'https://portal.example.com/servers',
        'https://portal.example.com/rotates', 30)
    assert p.config_manager.started is True
    assert (p.threads_now, p.threads_max, p.threads) == (0, 32, [])
    assert p.software_type_cache == {} and p.rates_cache == {} and p.address_map == {}
    assert logging.Formatter.converter is poller_module.time.gmtime


def test_startup_defaults(start):
    p = start('[poller]\n')
    assert p.poll_interval == 300
    assert p.web_config == {'site_descr': 'Unconfigured, CC'}
    assert p.config_manager.args[3] == 50


# ---- scheduling ----

class QueueRedis(FakeRedis):
    """Adds the server list and the polling queue."""
    def __init__(self):
        super().__init__()
        self.servers = {}
        self.due = []
        self.pollq = {}
        self.removed = []
        self.address_maps = []

    def getPollSet(self):
        return list(self.due)

    def getServer(self, id):
        return self.servers.get(id)

    def setPollQ(self, id, t):
        self.pollq[id] = t

    def delPollQ(self, id):
        self.removed.append(id)

    def getAddressMap(self):
        self.address_maps.append(1)
        return {'10.0.0.1': 'T2A', 'n': len(self.address_maps)}


@pytest.fixture
def scheduler(poller):
    poller.red = QueueRedis()
    poller.threads_now = 0
    poller.threads_max = 32
    poller.threads = []
    poller.address_map_refresh_t = 0
    poller.address_map_refresh_int = 300
    poller.polled = []

    def poll(server):
        poller.threads_now += 1
        poller.polled.append(server['id'])
    poller.poll = poll
    return poller


def test_due_servers_are_polled_and_rescheduled(scheduler):
    red = scheduler.red
    red.servers = {'T2A': {'id': 'T2A'}, 'T2B': {'id': 'T2B'}}
    red.due = ['T2A', 'T2B']
    scheduler.loop_consider_polls()
    assert scheduler.polled == ['T2A', 'T2B']
    assert red.pollq == {'T2A': 10300, 'T2B': 10300}
    assert red.removed == []


def test_nothing_due(scheduler):
    scheduler.loop_consider_polls()
    assert scheduler.polled == []


def test_removed_servers_are_dropped_from_the_queue(scheduler):
    red = scheduler.red
    red.servers = {'T2A': {'id': 'T2A'}, 'T2DEL': {'id': 'T2DEL', 'deleted': True}}
    red.due = ['T2GONE', 'T2DEL', 'T2A']
    scheduler.loop_consider_polls()
    assert scheduler.polled == ['T2A']
    assert red.removed == ['T2GONE', 'T2DEL']
    assert red.pollq == {'T2A': 10300}


def test_thread_limit(scheduler):
    red = scheduler.red
    red.servers = {i: {'id': i} for i in ('T2A', 'T2B', 'T2C')}
    red.due = ['T2A', 'T2B', 'T2C']
    scheduler.threads_now = 30
    scheduler.loop_consider_polls()
    # the rest stay due, and are polled when a thread is free
    assert scheduler.polled == ['T2A', 'T2B']
    assert sorted(red.pollq) == ['T2A', 'T2B']


def test_poll_runs_in_a_thread(poller):
    done = []
    poller.threads_now = 0
    poller.threads = []
    poller.perform_poll = done.append
    type(poller).poll(poller, SERVER)
    assert poller.threads_now == 1
    assert len(poller.threads) == 1
    poller.threads[0].join(5)
    assert done == [SERVER]
    assert poller.threads[0].daemon is True

    # the finished thread is reaped
    poller.loop_reap_old_threads()
    assert (poller.threads_now, poller.threads) == (0, [])


def test_running_threads_are_kept(poller):
    running = types.SimpleNamespace(is_alive=lambda: True, ident=1)
    joined = []
    finished = types.SimpleNamespace(is_alive=lambda: False, ident=2, join=lambda: joined.append(2))
    poller.threads = [running, finished]
    poller.threads_now = 2
    poller.loop_reap_old_threads()
    assert poller.threads == [running]
    assert poller.threads_now == 1
    assert joined == [2]


def test_address_map_is_refreshed_at_intervals(scheduler):
    scheduler.load_address_map()
    assert scheduler.address_map == {'10.0.0.1': 'T2A', 'n': 1}
    scheduler.now[0] += 300
    scheduler.load_address_map()
    assert scheduler.address_map['n'] == 1
    scheduler.now[0] += 1
    scheduler.load_address_map()
    assert scheduler.address_map['n'] == 2


def test_address_map_is_refreshed_when_the_clock_jumps_back(scheduler):
    scheduler.load_address_map()
    scheduler.now[0] -= 1
    scheduler.load_address_map()
    assert scheduler.address_map['n'] == 2


def test_main_loop(scheduler, poller_module, monkeypatch):
    class Stop(Exception):
        pass

    rounds = []

    def sleep(seconds):
        rounds.append((seconds, list(scheduler.polled)))
        if len(rounds) == 3:
            raise Stop()
        if len(rounds) == 1:
            # all threads busy during the second round
            scheduler.threads_now = scheduler.threads_max

    monkeypatch.setattr(poller_module.time, 'sleep', sleep)
    scheduler.red.servers = {'T2A': {'id': 'T2A'}}
    scheduler.red.due = ['T2A']
    scheduler.threads = [types.SimpleNamespace(is_alive=lambda: len(rounds) < 2, ident=1, join=lambda: None)]
    with pytest.raises(Stop):
        scheduler.loop()
    assert scheduler.address_map['n'] == 1
    # polled on the first round, not on the second with no free threads,
    # and again on the third when the old thread had been reaped
    assert rounds == [(1, ['T2A']), (1, ['T2A']), (1, ['T2A', 'T2A'])]

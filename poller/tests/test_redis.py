"""
Tests for the status storage in aprs2_redis.py, over an in-memory stand-in
for the redis client: what is stored under which key, the JSON encoding,
the polling queue and the availability statistics.
"""

import json

import pytest

import aprs2_redis


class FakeRedisClient:
    """
    The part of redis.Redis which APRS2Redis uses. Values come back as
    strings, as they do from a client with decode_responses set.
    """
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.strings = {}
        self.hashes = {}
        self.zsets = {}
        self.published = []

    def set(self, key, value):
        self.strings[key] = str(value)
        return True

    def get(self, key):
        return self.strings.get(key)

    def publish(self, channel, msg):
        self.published.append((channel, msg))

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = str(value)

    def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    def hmget(self, key, fields):
        return [self.hget(key, f) for f in fields]

    def hdel(self, key, *fields):
        for f in fields:
            self.hashes.get(key, {}).pop(f, None)

    def hkeys(self, key):
        return list(self.hashes.get(key, {}))

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def hincrby(self, key, field, amount):
        value = int(self.hget(key, field) or 0) + amount
        self.hset(key, field, value)
        return value

    def zadd(self, key, mapping):
        # redis-py 3 takes a mapping of members to scores
        assert isinstance(mapping, dict)
        self.zsets.setdefault(key, {}).update(mapping)

    def zscore(self, key, member):
        return self.zsets.get(key, {}).get(member)

    def zrem(self, key, member):
        return 1 if self.zsets.get(key, {}).pop(member, None) != None else 0

    def _ordered(self, key):
        z = self.zsets.get(key, {})
        return sorted(z, key=lambda m: (z[m], m))

    def zrange(self, key, start, end):
        assert (start, end) == (0, -1)
        return self._ordered(key)

    def zrangebyscore(self, key, min, max, start, num):
        z = self.zsets.get(key, {})
        return [m for m in self._ordered(key) if min <= z[m] <= max][start:start + num]


@pytest.fixture
def red(monkeypatch):
    monkeypatch.setattr(aprs2_redis.redis, 'Redis', FakeRedisClient)
    return aprs2_redis.APRS2Redis()


def test_client_setup(monkeypatch):
    monkeypatch.setattr(aprs2_redis.redis, 'Redis', FakeRedisClient)
    assert aprs2_redis.APRS2Redis().red.kwargs == {
        'host': 'localhost', 'port': 6379, 'db': 0, 'encoding': 'utf-8', 'decode_responses': True,
    }
    assert aprs2_redis.APRS2Redis(host='redis.example.com', port=1234, db=1).red.kwargs == {
        'host': 'redis.example.com', 'port': 1234, 'db': 1, 'encoding': 'utf-8', 'decode_responses': True,
    }


def test_lsum():
    assert aprs2_redis.lsum([]) == 0
    assert aprs2_redis.lsum(['1', None, 2, '30']) == 33


def test_web_config(red):
    red.setWebConfig({'site_descr': 'Test, FI'})
    assert json.loads(red.red.strings['aprs2.webconfig']) == {'site_descr': 'Test, FI'}


def test_address_map(red):
    assert red.getAddressMap() == {}
    red.setAddressMap({'10.0.0.1': 'T2A'})
    assert red.getAddressMap() == {'10.0.0.1': 'T2A'}


def test_status_messages(red):
    red.sendServerStatusMessage({'config': {'id': 'T2A'}})
    red.sendDnsStatusMessage({'reload': 'full'})
    assert [(ch, json.loads(m)) for ch, m in red.red.published] == [
        ('aprs2.chStatus', {'config': {'id': 'T2A'}}),
        ('aprs2.chStatusDns', {'reload': 'full'}),
    ]


def test_servers(red):
    assert red.getServer('T2A') is None
    assert red.getServers() == {}
    assert red.getServerIds() == []

    a = {'id': 'T2A', 'ipv4': '10.0.0.1', 'member': ['rotate.aprs2.net']}
    b = {'id': 'T2B', 'ipv4': '10.0.0.2'}
    red.storeServer(a)
    red.storeServer(b)
    assert red.getServer('T2A') == a
    assert red.getServers() == {'T2A': a, 'T2B': b}
    assert sorted(red.getServerIds()) == ['T2A', 'T2B']


def test_server_status(red):
    assert red.getServerStatus('T2A') is None
    red.setServerStatus('T2A', {'status': 'ok', 'props': {'score': 1.5}})
    assert red.getServerStatus('T2A') == {'status': 'ok', 'props': {'score': 1.5}}


def test_deleting_a_server_removes_its_status_and_log(red):
    for id in ('T2A', 'T2B'):
        red.storeServer({'id': id})
        red.setServerStatus(id, {'status': 'ok'})
        red.storeServerLog(id, {'t': 1, 'log': 'x\n'})
    red.delServer('T2A')
    assert red.getServerIds() == ['T2B']
    assert red.getServerStatus('T2A') is None
    assert red.getServerStatus('T2B') == {'status': 'ok'}
    assert list(red.red.hashes['aprs2.serverlog']) == ['T2B']
    assert json.loads(red.red.hashes['aprs2.serverlog']['T2B']) == {'t': 1, 'log': 'x\n'}


def test_deleting_a_server_removes_its_availability_statistics(red):
    day = 86400 * 19000
    avail = red.red.hashes.setdefault('aprs2.avail', {})
    for id in ('T2A', 'T2AB', 'T2B'):
        for d in (day, day - 86400, day - 40 * 86400):
            avail['%s.%d.up' % (id, d)] = '300'
            avail['%s.%d.down' % (id, d)] = '60'
    red.delServer('T2A')
    # the other servers keep theirs, also one whose ID begins with the same letters
    assert sorted(set(k.split('.')[0] for k in avail)) == ['T2AB', 'T2B']
    assert len(avail) == 12


def test_deleting_a_server_without_availability_statistics(red):
    red.storeServer({'id': 'T2A'})
    red.delServer('T2A')
    assert red.getServerIds() == []


def test_poll_queue(red, monkeypatch):
    monkeypatch.setattr(aprs2_redis.time, 'time', lambda: 1000.0)
    assert red.getPollQ('T2A') is None
    for id, t in (('T2LATE', 1001), ('T2C', 900), ('T2A', 100), ('T2NOW', 1000), ('T2B', 500), ('T2D', 950), ('T2E', 999)):
        red.setPollQ(id, t)
    assert red.getPollQ('T2B') == 500

    assert red.getPollList() == ['T2A', 'T2B', 'T2C', 'T2D', 'T2E', 'T2NOW', 'T2LATE']
    # the servers which are due, the longest overdue first, four at a time
    assert red.getPollSet() == ['T2A', 'T2B', 'T2C', 'T2D']
    assert red.getPollSet(max=2) == ['T2A', 'T2B']
    assert red.getPollSet(max=10) == ['T2A', 'T2B', 'T2C', 'T2D', 'T2E', 'T2NOW']

    # polled: scheduled again
    red.setPollQ('T2A', 1300)
    assert red.getPollSet() == ['T2B', 'T2C', 'T2D', 'T2E']

    red.delPollQ('T2B')
    assert red.getPollQ('T2B') is None
    assert 'T2B' not in red.getPollList()


def test_rotates(red):
    assert red.getRotates() == {}
    red.storeRotate('rotate.aprs2.net', {'members': ['T2A', 'T2B']})
    red.storeRotate('euro.aprs2.net', {'members': ['T2A']})
    red.storeRotateStats('euro.aprs2.net', {'clients': 5})
    red.storeRotateStats('rotate.aprs2.net', {'clients': 10})
    assert sorted(red.getRotateIds()) == ['euro.aprs2.net', 'rotate.aprs2.net']
    assert red.getRotates() == {
        'rotate.aprs2.net': {'members': ['T2A', 'T2B']},
        'euro.aprs2.net': {'members': ['T2A']},
    }

    # a removed rotate loses its statistics too
    red.delRotate('euro.aprs2.net')
    assert red.getRotateIds() == ['rotate.aprs2.net']
    assert {k: json.loads(v) for k, v in red.red.hashes['aprs2.rotateStats'].items()} == {'rotate.aprs2.net': {'clients': 10}}


def test_rotate_status(red):
    red.storeRotateStatus({'T2A': {'rotate.aprs2.net': 1}})
    assert json.loads(red.red.strings['aprs2.rotateStatus']) == {'T2A': {'rotate.aprs2.net': 1}}


# ---- availability ----

DAY = 86400
TODAY = 20000 * DAY


@pytest.fixture
def at(monkeypatch):
    """Set the time of day, in seconds from the UTC midnight of TODAY."""
    def at(seconds):
        monkeypatch.setattr(aprs2_redis.time, 'time', lambda: TODAY + seconds + 0.5)
    at(DAY // 4)
    return at


def avail_key(id, days_ago, state):
    return '%s.%d.%s' % (id, TODAY - days_ago * DAY, state)


def preload(red, id, days_ago, state, seconds):
    red.red.hset('aprs2.avail', avail_key(id, days_ago, state), seconds)


def test_availability_of_a_new_server(red, at):
    assert red.updateAvail('T2A', 300, True) == (100.0, 100.0)
    assert red.updateAvail('T2A', 100, False) == (75.0, 75.0)
    assert red.updateAvail('T2A', 400, True) == (87.5, 87.5)
    assert red.red.hashes['aprs2.avail'] == {
        avail_key('T2A', 0, 'up'): '700',
        avail_key('T2A', 0, 'down'): '100',
    }


def test_availability_of_a_server_which_has_only_been_down(red, at):
    assert red.updateAvail('T2A', 300, False) == (0.0, 0.0)


def test_availability_is_per_server(red, at):
    red.updateAvail('T2A', 300, False)
    assert red.updateAvail('T2B', 300, True) == (100.0, 100.0)


def test_30_day_availability(red, at):
    preload(red, 'T2A', 1, 'up', 600)
    preload(red, 'T2A', 29, 'down', 300)
    # 30 days ago is not counted any more
    preload(red, 'T2A', 30, 'down', 100000)
    avail_3, avail_30 = red.updateAvail('T2A', 300, True)
    assert avail_30 == pytest.approx(900 / 1200.0 * 100)
    assert avail_3 == 100.0


@pytest.mark.parametrize('time_of_day, fraction', [(0, 1.0), (DAY // 4, 0.75), (DAY // 2, 0.5), (DAY - 1, 1.0 / DAY)])
def test_3_day_availability_fades_out_the_oldest_day(red, at, time_of_day, fraction):
    # Today and the two days before count in full, and the day before
    # those by as much as is left of today, so that the figure does not
    # jump at midnight.
    at(time_of_day)
    preload(red, 'T2A', 2, 'up', 500)
    preload(red, 'T2A', 3, 'down', 400)
    preload(red, 'T2A', 3, 'up', 200)
    preload(red, 'T2A', 4, 'down', 5000)
    avail_3, avail_30 = red.updateAvail('T2A', 300, True)
    up = 800 + 200 * fraction
    assert avail_3 == pytest.approx(up / (up + 400 * fraction) * 100)
    assert avail_30 == pytest.approx(1000 / 6400.0 * 100)


def test_old_availability_records_are_expired(red, at):
    for days_ago in (30, 31, 37, 38):
        preload(red, 'T2A', days_ago, 'up', 100)
        preload(red, 'T2A', days_ago, 'down', 100)
    preload(red, 'T2B', 31, 'up', 100)
    red.updateAvail('T2A', 300, True)
    assert sorted(red.red.hashes['aprs2.avail']) == sorted([
        avail_key('T2A', 0, 'up'),
        avail_key('T2A', 30, 'up'), avail_key('T2A', 30, 'down'),
        # Only a week's worth of old days is removed on each update, which
        # is enough when the updates keep coming
        avail_key('T2A', 38, 'up'), avail_key('T2A', 38, 'down'),
        avail_key('T2B', 31, 'up'),
    ])

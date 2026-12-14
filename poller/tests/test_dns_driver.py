"""
Tests for the DNS driver's polling round: the failover heartbeat rule,
cache clearing on failover transitions, and the backup not sending metrics.
"""

import socket
import time
import types

import pytest


class FakeFailover:
    def __init__(self, active=True, role='primary'):
        self.active = active
        self.role = role
        self.heartbeats = []
        self.heartbeat_ok = True

    def this_is_active(self):
        return self.active

    def update_record(self, *, update_callback):
        self.heartbeats.append(update_callback)
        return self.heartbeat_ok


@pytest.fixture
def round_driver(driver, monkeypatch):
    """
    A driver whose poll() round runs without pollers or redis: the status
    fetch and merge are stubbed, and update_dns is replaced per test.
    """
    driver.fetch_full_status = lambda: {'poller': {}}
    driver.red = types.SimpleNamespace(getServers=lambda: {}, sendDnsStatusMessage=lambda m: None)
    driver.merge_status = lambda servers, status_set: {}
    driver.update_dns = lambda servers, status: None
    driver.failover = FakeFailover()
    return driver


@pytest.fixture
def mono(driver_module, monkeypatch):
    now = [5000.0]
    monkeypatch.setattr(driver_module.time, 'monotonic', lambda: now[0])

    def advance(seconds):
        now[0] += seconds
    return advance


def pushes(driver, names, fail=()):
    """An update_dns stand-in pushing one A record per name."""
    def update_dns(servers, status):
        driver.dns_update_cache = {}
        for i, n in enumerate(names):
            driver.dns_push('x', n + '.aprs2.net', ['10.0.0.%d' % i])
    return update_dns


class FlakyBind:
    """Fails the UPDATE for names starting with any of the given prefixes."""
    def __init__(self, fake_bind, fail_prefixes):
        self.fake_bind = fake_bind
        self.fail_prefixes = fail_prefixes

    def __call__(self, update, where, timeout=None):
        for r in update.update:
            if any(str(r.name).startswith(p) for p in self.fail_prefixes):
                raise socket.error("down")
        return self.fake_bind(update, where, timeout)


# ---- failover configuration ----

@pytest.mark.parametrize('record, iid, role, expect', [
    ('', '', 'primary', False),
    ('_hb.aprs2.net', 'a', 'primary', True),
    ('_hb.aprs2.net', 'b', 'backup', True),
    ('_hb.aprs2.net', '', 'primary', ValueError),
    # a backup without an instance id must not run as a second primary
    ('_hb.aprs2.net', '', 'backup', ValueError),
    ('', 'b', 'backup', ValueError),
    ('', '', 'backup', ValueError),
    # an empty record disables failover on a primary, whatever else is set
    ('', 'a', 'primary', False),
    # the primary cannot write a heartbeat outside the zones it manages
    ('_hb.example.org', 'a', 'primary', ValueError),
    ('_hb.xaprs2.net', 'a', 'primary', ValueError),
    ('aprs2.net', 'a', 'primary', ValueError),
    # the backup only looks the record up
    ('_hb.example.org', 'b', 'backup', True),
])
def test_failover_configured(driver, record, iid, role, expect):
    driver.failover_record = record
    driver.failover_instance_id = iid
    driver.failover_role = role
    if expect is ValueError:
        with pytest.raises(ValueError):
            driver.failover_configured()
    else:
        assert driver.failover_configured() is expect


# ---- heartbeat after an update round ----

def test_heartbeat_written_after_clean_round(round_driver, driver_module):
    round_driver.update_dns = pushes(round_driver, ['a', 'b'])
    round_driver.poll()
    assert len(round_driver.failover.heartbeats) == 1
    assert round_driver.failover.heartbeats[0].__func__ is driver_module.DNSDriver.dns_push_txt


def test_heartbeat_written_when_nothing_to_push(round_driver):
    round_driver.poll()
    assert len(round_driver.failover.heartbeats) == 1


@pytest.mark.parametrize('names,failing,expect_heartbeat', [
    (['a'], ['a.'], False),
    (['a', 'b'], ['a.'], True),
    (['a', 'b', 'c'], ['a.', 'b.'], False),
    (['a', 'b', 'c', 'e'], ['a.', 'b.'], True),
    (['a', 'b', 'c', 'e'], ['a.', 'b.', 'c.'], False),
])
def test_heartbeat_needs_half_of_pushes_to_succeed(round_driver, fake_bind, monkeypatch, names, failing, expect_heartbeat):
    import dns.query
    monkeypatch.setattr(dns.query, 'tcp', FlakyBind(fake_bind, failing))
    round_driver.update_dns = pushes(round_driver, names)
    round_driver.poll()
    assert (len(round_driver.failover.heartbeats) == 1) is expect_heartbeat


def test_failure_counters_reset_each_round(round_driver, fake_bind):
    fake_bind.raise_exc = socket.error("down")
    round_driver.update_dns = pushes(round_driver, ['a'])
    round_driver.poll()
    assert round_driver.failover.heartbeats == []

    fake_bind.raise_exc = None
    round_driver.update_dns = lambda servers, status: None
    round_driver.poll()
    assert len(round_driver.failover.heartbeats) == 1


def test_passive_backup_does_not_update_or_heartbeat(round_driver):
    round_driver.failover = FakeFailover(active=False, role='backup')
    called = []
    round_driver.update_dns = lambda servers, status: called.append(1)
    round_driver.poll()
    assert called == []
    assert round_driver.failover.heartbeats == []


def test_without_failover_dns_is_always_updated(round_driver):
    round_driver.failover = None
    called = []
    round_driver.update_dns = lambda servers, status: called.append(1)
    round_driver.poll()
    assert called == [1]


def test_round_without_any_poller_status_does_nothing(round_driver):
    round_driver.fetch_full_status = lambda: {}
    called = []
    round_driver.update_dns = lambda servers, status: called.append(1)
    round_driver.poll()
    assert called == []
    assert round_driver.failover.heartbeats == []


# ---- individual server names ----

def host_pushes(driver, servers, status):
    """Run update_dns_hosts, returning what was pushed for each name."""
    driver.master_rotate = 'rotate.aprs2.net'
    pushed = {}
    def dns_push(logid, fqdn, v4_addrs=[], v6_addrs=[], cname=None):
        assert fqdn not in pushed
        pushed[fqdn] = ('CNAME', cname) if cname else (v4_addrs, v6_addrs)
    driver.dns_push = dns_push
    driver.update_dns_hosts(servers, status)
    return pushed


def host(name, member, **kw):
    d = {'host': name, 'domain': 'aprs2.net', 'ipv4': '10.0.0.1', 'ipv6': '2001:db8::1', 'member': member}
    d.update(kw)
    return d

OK = {'status': 'ok'}
FAIL = {'status': 'fail'}
ROT = ['rotate.aprs2.net']
HUB = ['hubs.aprs2.net']
ADDRS = (['10.0.0.1'], ['2001:db8::1'])
TO_ROTATE = ('CNAME', 'rotate.aprs2.net')


def test_server_names(driver):
    servers = {
        'T2OK': host('ok', ROT),
        'T2FAIL': host('fail', ROT),
        'T2NOSTATUS': host('nostatus', ROT),
        'T2OOS': host('oos', ROT, out_of_service=True),
        'T2DEL': host('del', ROT, deleted=True),
    }
    status = {'T2OK': OK, 'T2FAIL': FAIL, 'T2OOS': OK, 'T2DEL': OK}
    assert host_pushes(driver, servers, status) == {
        'ok.aprs2.net': ADDRS,
        'fail.aprs2.net': TO_ROTATE,
        'nostatus.aprs2.net': TO_ROTATE,
        'oos.aprs2.net': TO_ROTATE,
        'del.aprs2.net': TO_ROTATE,
    }


def test_hub_names_are_never_pointed_to_the_rotate(driver):
    servers = {
        'T2HUBOK': host('hubok', HUB),
        'T2HUBFAIL': host('hubfail', HUB),
        'T2HUBOOS': host('huboos', HUB, out_of_service=True),
    }
    status = {'T2HUBOK': OK, 'T2HUBFAIL': FAIL, 'T2HUBOOS': FAIL}
    assert host_pushes(driver, servers, status) == {
        'hubok.aprs2.net': ADDRS,
        'hubfail.aprs2.net': ADDRS,
        'huboos.aprs2.net': ADDRS,
    }


@pytest.mark.parametrize('status', [OK, FAIL, None])
def test_deleted_hub_is_removed_from_dns(driver, status):
    servers = {'T2HUBDEL': host('hubdel', HUB + ROT, deleted=True)}
    merged = {'T2HUBDEL': status} if status else {}
    # no addresses, no CNAME: the name is deleted
    assert host_pushes(driver, servers, merged) == {'hubdel.aprs2.net': ([], [])}


def test_deleted_hub_name_in_use_by_another_server_is_kept(driver):
    servers = {
        'T2HUBOLD': host('hub', HUB, deleted=True),
        'T2HUBNEW': host('hub', HUB, ipv4='10.0.0.2', ipv6=None),
    }
    assert host_pushes(driver, servers, {'T2HUBNEW': OK}) == {'hub.aprs2.net': (['10.0.0.2'], [])}


def test_deleting_a_name_on_bind(driver, fake_bind):
    import dns.rdatatype
    assert driver.dns_push('x', 'hubdel.aprs2.net') is True
    update = fake_bind.sent[0]
    # only the deletion of the name's records, nothing added
    assert [(str(r.name), r.rdtype, len(r)) for r in update.update] == [('hubdel.aprs2.net.', dns.rdatatype.ANY, 0)]
    # and not sent again while nothing changes
    driver.dns_push('x', 'hubdel.aprs2.net')
    assert len(fake_bind.sent) == 1


# ---- a failing round ----

def test_failing_round_does_not_stop_the_driver(round_driver, fake_bind, caplog):
    def crash(servers, status):
        round_driver.dns_push('x', 'a.aprs2.net', ['10.0.0.1'])
        raise RuntimeError("redis went away")
    round_driver.update_dns = crash

    round_driver.poll_round()
    assert "Polling round failed" in caplog.text
    assert "redis went away" in caplog.text
    # no heartbeat for a round which did not finish
    assert round_driver.failover.heartbeats == []
    # what was pushed before the failure stays in the update cache
    assert list(round_driver.dns_update_cache) == ['a.aprs2.net']

    # and the next round runs as usual
    round_driver.update_dns = lambda servers, status: round_driver.dns_push('x', 'b.aprs2.net', ['10.0.0.2'])
    round_driver.poll_round()
    assert len(round_driver.failover.heartbeats) == 1
    assert len(fake_bind.sent) == 2


def test_failing_status_fetch_does_not_stop_the_driver(round_driver):
    def crash():
        raise ValueError("unexpected JSON")
    round_driver.fetch_full_status = crash
    round_driver.poll_round()


# ---- cache clearing on failover transitions ----

def test_cache_cleared_on_transitions(round_driver, mono):
    fo = FakeFailover(active=False, role='backup')
    round_driver.failover = fo
    cache = {'rotate.aprs2.net': 'x'}

    round_driver.dns_update_cache = dict(cache)
    round_driver.poll()
    assert round_driver.dns_update_cache == {}     # first round starts clean

    round_driver.dns_update_cache = dict(cache)
    mono(60)
    round_driver.poll()
    assert round_driver.dns_update_cache == cache  # unchanged state keeps it

    fo.active = True
    mono(60)
    round_driver.poll()
    assert round_driver.dns_update_cache == {}     # passive -> active

    round_driver.dns_update_cache = dict(cache)
    mono(60)
    round_driver.poll()
    assert round_driver.dns_update_cache == cache

    fo.active = False
    mono(60)
    round_driver.poll()
    assert round_driver.dns_update_cache == {}     # active -> passive


def test_cache_cleared_after_long_gap_between_rounds(round_driver, mono):
    cache = {'rotate.aprs2.net': 'x'}
    round_driver.poll()

    round_driver.dns_update_cache = dict(cache)
    mono(round_driver.failover_timeout - 1)
    round_driver.poll()
    assert round_driver.dns_update_cache == cache

    round_driver.dns_update_cache = dict(cache)
    mono(round_driver.failover_timeout + 1)
    round_driver.poll()
    assert round_driver.dns_update_cache == {}


def test_cache_cleared_when_heartbeat_resumes_after_timeout(round_driver, mono):
    # The primary keeps running its rounds, but the heartbeat does not get
    # written for longer than the timeout: the backup may have taken over.
    fo = round_driver.failover
    cache = {'rotate.aprs2.net': 'x'}
    round_driver.poll()

    fo.heartbeat_ok = False
    for i in range(round_driver.failover_timeout // 120 + 1):
        round_driver.dns_update_cache = dict(cache)
        mono(120)
        round_driver.poll()
        assert round_driver.dns_update_cache == cache

    fo.heartbeat_ok = True
    mono(120)
    round_driver.poll()
    assert round_driver.dns_update_cache == {}

    # only once
    round_driver.dns_update_cache = dict(cache)
    mono(120)
    round_driver.poll()
    assert round_driver.dns_update_cache == cache


def test_cache_cleared_when_heartbeat_withheld_past_timeout(round_driver, fake_bind, monkeypatch, mono):
    # Most pushes failing withholds the heartbeat; once it is written
    # again after the timeout, the names cached all along are pushed again.
    names = ['a', 'b', 'c']
    def update_dns(servers, status):
        for i, n in enumerate(names):
            round_driver.dns_push('x', n + '.aprs2.net', ['10.0.0.%d' % i])
    round_driver.update_dns = update_dns
    round_driver.failover_last_heartbeat = 5000.0
    monkeypatch.setattr('dns.query.tcp', FlakyBind(fake_bind, ['b', 'c']))
    round_driver.poll()
    assert round_driver.failover.heartbeats == []
    assert list(round_driver.dns_update_cache) == ['a.aprs2.net']

    mono(round_driver.failover_timeout + 1)
    monkeypatch.setattr('dns.query.tcp', fake_bind)
    round_driver.failover_last_round = None   # not the stalled-round case
    round_driver.poll()
    assert len(round_driver.failover.heartbeats) == 1
    assert round_driver.dns_update_cache == {}


def test_short_heartbeat_gap_keeps_cache(round_driver, mono):
    fo = round_driver.failover
    cache = {'rotate.aprs2.net': 'x'}
    round_driver.poll()
    fo.heartbeat_ok = False
    mono(120)
    round_driver.poll()
    fo.heartbeat_ok = True
    round_driver.dns_update_cache = dict(cache)
    mono(120)
    round_driver.poll()
    assert round_driver.dns_update_cache == cache


def test_records_repushed_once_after_transition(round_driver, fake_bind, mono):
    fo = FakeFailover(active=False, role='backup')
    round_driver.failover = fo
    round_driver.update_dns = lambda servers, status: round_driver.dns_push('x', 'rotate.aprs2.net', ['7.7.7.7'])

    round_driver.poll()
    assert fake_bind.sent == []
    fo.active = True
    mono(60)
    round_driver.poll()
    mono(60)
    round_driver.poll()
    assert len(fake_bind.sent) == 1


def test_no_failover_never_touches_cache(round_driver, mono):
    round_driver.failover = None
    round_driver.dns_update_cache = {'k': 'v'}
    mono(10000)
    assert round_driver.failover_this_is_active() is True
    assert round_driver.dns_update_cache == {'k': 'v'}


# ---- metrics ----

@pytest.fixture
def merge_driver(driver, driver_module, monkeypatch):
    built = []

    class FakeSender:
        def __init__(self, log, fqdn):
            built.append(fqdn)

        def send(self, metric, value):
            pass
    monkeypatch.setattr(driver_module.aprs2_graphite, 'GraphiteSender', FakeSender)

    driver.max_test_result_age = 10 ** 9
    driver.red = types.SimpleNamespace(
        getServerStatus=lambda i: None,
        updateAvail=lambda i, t, ok: (100.0, 100.0),
        setServerStatus=lambda i, m: None)
    driver.senders_built = built
    return driver


SERVERS = {'T2TEST': {'id': 'T2TEST', 'host': 'test', 'deleted': False, 'out_of_service': False}}


def status_set():
    return {'T2TEST': {'fi': {
        'id': 'T2TEST', 'status': 'ok', 'score': 1.0, 'last_test': time.time(),
        'props': {'clients': 1}, 'avail_3': 100, 'fullfeed_status': 'ok'}}}


def test_primary_sends_metrics(merge_driver):
    merge_driver.send_metrics = True
    merge_driver.merge_status(SERVERS, status_set())
    assert merge_driver.senders_built == ['server.T2TEST']


def test_backup_sends_no_metrics(merge_driver):
    merge_driver.send_metrics = False
    merged = merge_driver.merge_status(SERVERS, status_set())
    assert merge_driver.senders_built == []
    # the status is still merged for the local database and web UI
    assert merged['T2TEST']['status'] == 'ok'


# ---- the poller hosts ----

def test_poller_host_is_never_pointed_to_the_rotate(driver, caplog):
    # A t2poll host is not an APRS-IS server; its name must not start
    # answering with the rotate's servers.
    servers = {
        'T2POLL': host('t2poll-a', ROT),
        'T2FAIL': host('fail', ROT),
    }
    assert host_pushes(driver, servers, {'T2POLL': FAIL, 'T2FAIL': FAIL}) == {'fail.aprs2.net': TO_ROTATE}
    assert 'trying to do a CNAME for a t2poll server' in caplog.text


def test_working_poller_host_gets_its_addresses(driver):
    assert host_pushes(driver, {'T2POLL': host('t2poll-a', ROT)}, {'T2POLL': OK}) == {'t2poll-a.aprs2.net': ADDRS}


def test_ipv6_only_server(driver):
    servers = {'T2V6': host('v6', ROT, ipv4=None)}
    assert host_pushes(driver, servers, {'T2V6': OK}) == {'v6.aprs2.net': ([], ['2001:db8::1'])}


def test_name_shared_by_a_working_and_a_failing_server_keeps_its_addresses(driver):
    servers = {
        'T2OLD': host('shared', ROT, ipv4='10.0.0.9'),
        'T2NEW': host('shared', ROT),
    }
    assert host_pushes(driver, servers, {'T2OLD': FAIL, 'T2NEW': OK}) == {'shared.aprs2.net': ADDRS}

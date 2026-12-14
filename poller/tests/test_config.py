"""
Tests for the portal configuration processing in aprs2_config.py.
"""

import logging

import pytest

from aprs2_config import ConfigManager


class FakeRedis:
    def __init__(self):
        self.rotates = {}
        self.servers = {}
        self.pollq = {}
        self.address_map = None
        self.log = []

    def storeRotate(self, id, rot):
        self.rotates[id] = rot

    def getRotateIds(self):
        return list(self.rotates)

    def delRotate(self, id):
        self.rotates.pop(id, None)
        self.log.append(('delRotate', id))

    def storeServer(self, server):
        self.servers[server['id']] = server

    def delServer(self, id):
        self.servers.pop(id, None)
        self.log.append(('delServer', id))

    def getServerIds(self):
        return list(self.servers)

    def setPollQ(self, id, t):
        self.pollq[id] = t

    def getPollQ(self, id):
        return self.pollq.get(id)

    def delPollQ(self, id):
        self.pollq.pop(id, None)
        self.log.append(('delPollQ', id))

    def getPollList(self):
        return list(self.pollq)

    def setAddressMap(self, m):
        self.address_map = m


@pytest.fixture
def red():
    return FakeRedis()


@pytest.fixture
def manager(red):
    return ConfigManager(logging.getLogger('test-config'), red, 'http://servers', 'http://rotates',
        unmanaged_rotates={'firenet.aprs2.net': 1})


def portal_json():
    return {
        'rotate.aprs2.net': {
            'descr': 'Tier 2',
            'servers': {
                't2test': {'host': 'test', 'ipv4': '10.0.0.1', 'ipv6': '2001:db8::1'},
                'T2SIX': {'host': 'six', 'ipv6': '2001:db8::6'},
                'T2OLD': {'host': 'old', 'ipv4': '10.0.0.9', 'deleted': True},
                'T2POLL-FI': {'host': 'poller', 'ipv4': '10.0.0.100'},
            },
        },
        'hubs.aprs2.net': {
            'descr': 'Hubs',
            'servers': {
                't2test': {'host': 'test', 'ipv4': '10.0.0.1', 'ipv6': '2001:db8::1'},
                'T2HUB1': {'host': 'hub1', 'ipv4': '10.0.0.5'},
            },
        },
        'firenet.aprs2.net': {
            'descr': 'Firenet',
            'servers': {
                'T2FIRE': {'host': 'fire', 'ipv4': '10.0.0.7'},
            },
        },
        't2poll.aprs2.net': {
            'descr': 'Pollers',
            'servers': {'T2POLL-FI': {'host': 'poller', 'ipv4': '10.0.0.100'}},
        },
    }


def test_rotates_stored_with_members(manager, red):
    manager.process_config_json(portal_json())
    assert set(red.rotates) == {'rotate.aprs2.net', 'hubs.aprs2.net', 'firenet.aprs2.net'}
    # the member IDs are upper case, as the IDs of the servers are
    assert red.rotates['rotate.aprs2.net']['members'] == ['T2TEST', 'T2SIX', 'T2OLD']
    assert red.rotates['hubs.aprs2.net']['members'] == ['T2TEST', 'T2HUB1']
    assert red.rotates['rotate.aprs2.net']['descr'] == 'Tier 2'
    assert 'servers' not in red.rotates['rotate.aprs2.net']


def test_server_ids_are_uppercased_everywhere(manager, red):
    cfg = {
        'rotate.aprs2.net': {'servers': {
            't2lower': {'host': 'lower', 'ipv4': '10.0.0.1'},
            'T2Mixed': {'host': 'mixed', 'ipv4': '10.0.0.2', 'ipv6': '2001:db8::2'},
            't2poll-fi': {'host': 'poller', 'ipv4': '10.0.0.100'},
        }},
        'hubs.aprs2.net': {'servers': {
            # the same server, written in another way in another rotate
            'T2LOWER': {'host': 'lower', 'ipv4': '10.0.0.1'},
            # and twice in the same rotate
            't2mixed': {'host': 'mixed', 'ipv4': '10.0.0.2'},
            'T2MIXED': {'host': 'mixed', 'ipv4': '10.0.0.2'},
        }},
    }
    assert manager.process_config_json(cfg) is True
    assert red.rotates['rotate.aprs2.net']['members'] == ['T2LOWER', 'T2MIXED']
    assert red.rotates['hubs.aprs2.net']['members'] == ['T2LOWER', 'T2MIXED']
    assert set(red.servers) == {'T2LOWER', 'T2MIXED'}
    assert red.servers['T2LOWER']['id'] == 'T2LOWER'
    assert red.servers['T2LOWER']['member'] == ['rotate.aprs2.net', 'hubs.aprs2.net']
    assert red.servers['T2MIXED']['member'] == ['rotate.aprs2.net', 'hubs.aprs2.net']
    assert set(red.pollq) == {'T2LOWER', 'T2MIXED'}
    assert red.address_map == {'10.0.0.1': 'T2LOWER', '10.0.0.2': 'T2MIXED', '2001:db8::2': 'T2MIXED'}


def test_removed_rotates_are_deleted(manager, red):
    # left over from an earlier config; the poller rotate is never stored
    red.rotates = {'gone.aprs2.net': {'members': ['T2TEST']}}
    manager.process_config_json(portal_json())
    assert set(red.rotates) == {'rotate.aprs2.net', 'hubs.aprs2.net', 'firenet.aprs2.net'}
    assert ('delRotate', 'gone.aprs2.net') in red.log

    # a rotate dropped from the portal config goes away on the next round
    cfg = portal_json()
    del cfg['hubs.aprs2.net']
    manager.process_config_json(cfg)
    assert set(red.rotates) == {'rotate.aprs2.net', 'firenet.aprs2.net'}
    assert [e for e in red.log if e[0] == 'delRotate'] == [('delRotate', 'gone.aprs2.net'), ('delRotate', 'hubs.aprs2.net')]


def test_servers_stored_uppercased_with_memberships(manager, red):
    manager.process_config_json(portal_json())
    assert set(red.servers) == {'T2TEST', 'T2OLD', 'T2HUB1', 'T2FIRE'}
    t = red.servers['T2TEST']
    assert t['id'] == 'T2TEST'
    assert t['member'] == ['rotate.aprs2.net', 'hubs.aprs2.net']
    assert t['show_members'] == 1
    # a server only in an unmanaged rotate does not show its memberships
    assert 'show_members' not in red.servers['T2FIRE']


def test_ipv6_only_server_is_dropped(manager, red):
    red.servers['T2SIX'] = {'id': 'T2SIX'}
    red.pollq['T2SIX'] = 1
    manager.process_config_json(portal_json())
    assert 'T2SIX' not in red.servers
    assert 'T2SIX' not in red.pollq


def test_pollers_are_not_servers(manager, red):
    manager.process_config_json(portal_json())
    assert 'T2POLL-FI' not in red.servers
    assert 't2poll.aprs2.net' not in red.rotates


def test_poll_queue(manager, red, monkeypatch):
    monkeypatch.setattr('aprs2_config.time.time', lambda: 1000)
    monkeypatch.setattr('aprs2_config.random.randint', lambda a, b: 7)
    red.pollq = {'T2HUB1': 500, 'T2GONE': 600}
    red.servers = {'T2GONE': {'id': 'T2GONE'}}
    manager.process_config_json(portal_json())
    # new servers are queued with a random spread, existing ones keep their slot
    assert red.pollq['T2TEST'] == 1007
    assert red.pollq['T2HUB1'] == 500
    # deleted servers are not polled, servers gone from the portal are removed
    assert 'T2OLD' not in red.pollq
    assert 'T2OLD' in red.servers
    assert 'T2GONE' not in red.pollq
    assert 'T2GONE' not in red.servers


def test_address_map(manager, red):
    manager.process_config_json(portal_json())
    assert red.address_map == {
        '10.0.0.1': 'T2TEST', '2001:db8::1': 'T2TEST',
        '10.0.0.9': 'T2OLD', '10.0.0.5': 'T2HUB1', '10.0.0.7': 'T2FIRE',
    }


def previous_state(red):
    red.servers = {'T2X': {'id': 'T2X'}}
    red.pollq = {'T2X': 1}
    red.rotates = {'rotate.aprs2.net': {'members': ['T2X']}}
    red.address_map = {'10.0.0.1': 'T2X'}


def assert_previous_state_kept(red):
    assert red.servers == {'T2X': {'id': 'T2X'}}
    assert red.pollq == {'T2X': 1}
    assert red.rotates == {'rotate.aprs2.net': {'members': ['T2X']}}
    assert red.address_map == {'10.0.0.1': 'T2X'}
    assert red.log == []


@pytest.mark.parametrize('config', [
    {},
    [],
    None,
    # only pollers
    {'t2poll.aprs2.net': {'servers': {'T2POLL-FI': {'host': 'poller', 'ipv4': '10.0.0.100'}}}},
    # rotates without servers
    {'rotate.aprs2.net': {'servers': {}}, 'hubs.aprs2.net': {'servers': {}}},
    # no usable servers: IPv6 only
    {'rotate.aprs2.net': {'servers': {'T2SIX': {'host': 'six', 'ipv6': '2001:db8::6'}}}},
])
def test_empty_config_is_ignored(manager, red, config):
    # A suddenly empty config must not delete all the servers and rotates
    previous_state(red)
    assert manager.process_config_json(config) is False
    assert_previous_state_kept(red)


def test_broken_config_writes_nothing(manager, red):
    # the whole config is checked before anything is written
    previous_state(red)
    cfg = portal_json()
    cfg['zzz.aprs2.net'] = 'not a rotate'
    with pytest.raises(Exception):
        manager.process_config_json(cfg)
    assert_previous_state_kept(red)


def known_servers(red, n):
    red.servers = dict(('T2S%d' % i, {'id': 'T2S%d' % i}) for i in range(n))


def test_shrunken_config_is_ignored(manager, red, caplog):
    # portal_json() has 4 usable servers: less than half of 9
    known_servers(red, 9)
    before = dict(red.servers)
    assert manager.process_config_json(portal_json()) is False
    assert red.servers == before
    assert red.rotates == {} and red.log == [] and red.address_map is None
    assert "portal_min_servers_pct=0" in caplog.text


def test_config_with_half_of_the_servers_is_applied(manager, red):
    known_servers(red, 8)
    assert manager.process_config_json(portal_json()) is True
    assert 'T2S0' not in red.servers and 'T2TEST' in red.servers


def test_shrunken_config_is_applied_with_check_disabled(manager, red):
    known_servers(red, 100)
    manager.min_servers_pct = 0
    assert manager.process_config_json(portal_json()) is True
    assert 'T2S0' not in red.servers and 'T2TEST' in red.servers


def test_shrunken_config_is_fetched_again(manager, red, monkeypatch):
    known_servers(red, 100)
    manager.config_etag = '"e0"'
    monkeypatch.setattr(manager, 'fetch_config', lambda url, etag=None: (portal_json(), '"e1"'))
    assert manager.refresh_config() is False
    assert manager.config_etag == '"e0"'


def test_good_config_is_applied(manager, red):
    previous_state(red)
    assert manager.process_config_json(portal_json()) is True
    assert 'T2X' not in red.servers and 'T2TEST' in red.servers


# ---- etag handling ----

def test_etag_remembered_after_config_is_applied(manager, monkeypatch):
    monkeypatch.setattr(manager, 'fetch_config', lambda url, etag=None: (portal_json(), '"e1"'))
    assert manager.refresh_config() is True
    assert manager.config_etag == '"e1"'


def test_etag_not_remembered_for_ignored_config(manager, red, monkeypatch):
    # an empty config is fetched again on the next round
    manager.config_etag = '"e0"'
    monkeypatch.setattr(manager, 'fetch_config', lambda url, etag=None: ({}, '"e1"'))
    assert manager.refresh_config() is False
    assert manager.config_etag == '"e0"'


def test_etag_not_remembered_if_processing_fails(manager, monkeypatch):
    # A config which failed to apply must be fetched and processed again,
    # not skipped as unmodified on the next round.
    manager.config_etag = '"e0"'
    monkeypatch.setattr(manager, 'fetch_config', lambda url, etag=None: ({}, '"e1"'))

    def crash(j):
        raise RuntimeError("redis down")
    monkeypatch.setattr(manager, 'process_config_json', crash)
    with pytest.raises(RuntimeError):
        manager.refresh_config()
    assert manager.config_etag == '"e0"'

    applied = []
    monkeypatch.setattr(manager, 'process_config_json', lambda j: applied.append(j) or True)
    manager.refresh_config()
    assert applied == [{}]
    assert manager.config_etag == '"e1"'


def test_etag_kept_when_nothing_fetched(manager, monkeypatch):
    manager.config_etag = '"e0"'
    monkeypatch.setattr(manager, 'fetch_config', lambda url, etag=None: (False, None))
    assert manager.refresh_config() is False
    assert manager.config_etag == '"e0"'

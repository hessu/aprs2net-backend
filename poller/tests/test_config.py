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


def test_address_map_has_ipv6_addresses_in_canonical_form(manager, red):
    # the poller looks up the uplink addresses in their canonical form
    manager.process_config_json({'rotate.aprs2.net': {'servers': {
        'T2UPPER': {'host': 'upper', 'ipv4': '10.0.0.1', 'ipv6': '2001:DB8::A'},
        'T2LONG': {'host': 'long', 'ipv4': '10.0.0.2', 'ipv6': '2001:0db8:0000:0000:0000:0000:0000:000b'},
        'T2SPACE': {'host': 'space', 'ipv4': '10.0.0.3', 'ipv6': ' 2001:db8::c '},
        'T2ODD': {'host': 'odd', 'ipv4': '10.0.0.4', 'ipv6': 'not an address'},
    }}})
    assert red.address_map == {
        '10.0.0.1': 'T2UPPER', '2001:db8::a': 'T2UPPER',
        '10.0.0.2': 'T2LONG', '2001:db8::b': 'T2LONG',
        '10.0.0.3': 'T2SPACE', '2001:db8::c': 'T2SPACE',
        '10.0.0.4': 'T2ODD', 'not an address': 'T2ODD',
    }
    # the server's configuration is stored as the portal gave it
    assert red.servers['T2UPPER']['ipv6'] == '2001:DB8::A'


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


# ---- downloading ----

import json
import types

import aprs2_config


class FakeSession:
    """Stands in for a requests session: one scripted response to get()."""
    def __init__(self, status_code=200, content=b'{}', headers=None, exc=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.exc = exc
        self.requests = []

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        if self.exc:
            raise self.exc

        return self.response()

    def response(self):
        def raise_for_status():
            if self.status_code >= 400:
                raise IOError("HTTP %d" % self.status_code)
        return types.SimpleNamespace(status_code=self.status_code, content=self.content,
            text=self.content.decode('UTF-8'), headers=self.headers, raise_for_status=raise_for_status)


def test_fetch_config(manager):
    s = FakeSession(content=json.dumps(portal_json()).encode(), headers={'etag': '"e1"'})
    assert manager.fetch_config('http://rotates', session=s) == (portal_json(), '"e1"')
    assert s.requests == [('http://rotates', {
        'headers': {'User-agent': 'aprs2net-ConfigManager/2.0'},
        'timeout': 30, 'verify': True, 'cert': None,
    })]
    # the etag is only remembered by the caller, once the config is applied
    assert manager.config_etag is None


def test_fetch_config_without_an_etag(manager):
    assert manager.fetch_config('http://rotates', session=FakeSession(content=b'{"a": 1}')) == ({'a': 1}, None)


def test_fetch_config_asks_for_changes_only(manager):
    manager.config_etag = '"e1"'
    s = FakeSession(status_code=304)
    assert manager.fetch_config('http://rotates', session=s) == (False, None)
    assert s.requests[0][1]['headers'] == {'User-agent': 'aprs2net-ConfigManager/2.0', 'If-None-Match': '"e1"'}
    # the manager's own headers are not changed
    assert manager.rhead == {'User-agent': 'aprs2net-ConfigManager/2.0'}


def test_fetch_config_same_etag_is_not_processed_again(manager):
    # a server which answers 200 with the config we already have
    manager.config_etag = '"e1"'
    s = FakeSession(content=b'{"a": 1}', headers={'etag': '"e1"'})
    assert manager.fetch_config('http://rotates', session=s) == (False, '"e1"')


@pytest.mark.parametrize('session', [
    FakeSession(exc=IOError("connection refused")),
    FakeSession(status_code=500),
    FakeSession(status_code=404),
    FakeSession(status_code=204, content=b''),
    FakeSession(content=b'<html>maintenance</html>', headers={'etag': '"e1"'}),
], ids=['connection-error', 'http-500', 'http-404', 'http-204', 'bad-json'])
def test_fetch_config_failures(manager, session):
    assert manager.fetch_config('http://rotates', session=session) == (False, None)


def test_fetch_config_uses_client_credentials(red):
    m = ConfigManager(logging.getLogger('test-config'), red, 'http://servers', 'http://rotates',
        credentials=('cert.pem', 'key.pem'))
    s = FakeSession()
    m.fetch_config('http://servers', session=s)
    assert s.requests[0][1]['cert'] == ('cert.pem', 'key.pem')


def test_refresh_config_downloads_and_applies(manager, red, monkeypatch):
    s = FakeSession(content=json.dumps(portal_json()).encode(), headers={'etag': '"e1"'})
    monkeypatch.setattr(aprs2_config.requests, 'Session', lambda: s)
    assert manager.refresh_config() is True
    assert s.requests[0][0] == 'http://rotates'
    assert 'T2TEST' in red.servers
    assert manager.config_etag == '"e1"'

    # the next round asks for changes only, and gets none
    s.status_code = 304
    assert manager.refresh_config() is False
    assert s.requests[1][1]['headers']['If-None-Match'] == '"e1"'
    assert manager.config_etag == '"e1"'


def test_refresh_config_download_failure_keeps_the_config(manager, red, monkeypatch):
    previous_state(red)
    monkeypatch.setattr(aprs2_config.requests, 'Session', lambda: FakeSession(exc=IOError("down")))
    assert manager.refresh_config() is False
    assert_previous_state_kept(red)


# ---- the config thread ----

def test_config_thread_refreshes_until_shutdown(manager, monkeypatch, caplog):
    rounds = []
    sleeps = []

    def refresh():
        rounds.append(1)
        if len(rounds) == 1:
            raise RuntimeError("portal exploded")

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            manager.shutdown = True

    monkeypatch.setattr(manager, 'refresh_config', refresh)
    monkeypatch.setattr(aprs2_config.time, 'sleep', sleep)
    manager.cfg_loop()
    # the crash of the first round did not stop the thread
    assert len(rounds) == 3
    assert sleeps == [120, 120, 120]
    assert "refresh_config crashed" in caplog.text


def test_start_runs_the_config_thread(manager, monkeypatch):
    ran = []
    monkeypatch.setattr(manager, 'cfg_loop', lambda: ran.append(aprs2_config.threading.current_thread()))
    manager.start()
    manager.cfg_thread.join(5)
    assert ran == [manager.cfg_thread]
    assert manager.cfg_thread.daemon is True


# ---- portal login, test set ----

LOGIN_URL = 'https://t2sysop.aprs2.net/accounts/login/'
LOGIN_PAGE = b"""<html><form method="post">
<input type='hidden' name='csrfmiddlewaretoken' value='f03Wi2WTERnpMx1Po8nweb2ySuU1oJ4U' />
<input type="text" name="username"/><input type="password" name="password"/>
</form></html>"""


class LoginSession(FakeSession):
    """A session for the portal login: the login form, and a scripted answer to posting it."""
    def __init__(self, post_status=200, post_exc=None, **kwargs):
        super().__init__(**kwargs)
        self.post_status = post_status
        self.post_exc = post_exc
        self.posts = []

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        if self.post_exc:
            raise self.post_exc
        self.status_code = self.post_status
        return self.response()


def test_login(manager, monkeypatch, caplog):
    s = LoginSession(content=LOGIN_PAGE)
    monkeypatch.setattr(aprs2_config.requests, 'Session', lambda: s)
    with caplog.at_level(logging.DEBUG):
        # the logged in session is returned, for fetching the config with
        assert manager.login('user', 'secret-password') is s
    assert s.requests == [(LOGIN_URL, {'timeout': 30, 'verify': True})]
    # the form is posted back with the CSRF token found on the page
    assert s.posts == [(LOGIN_URL, {
        'data': {'username': 'user', 'password': 'secret-password',
            'csrfmiddlewaretoken': 'f03Wi2WTERnpMx1Po8nweb2ySuU1oJ4U', 'next': ''},
        'timeout': 30, 'verify': True,
    })]
    assert s.headers == {'Referer': LOGIN_URL}
    assert 'secret-password' not in caplog.text


def test_login_page_without_a_csrf_token(manager, monkeypatch, caplog):
    s = LoginSession(content=b'<html>Maintenance break</html>')
    monkeypatch.setattr(aprs2_config.requests, 'Session', lambda: s)
    assert manager.login('user', 'password') is None
    assert s.posts == []
    assert "CSRF token not found" in caplog.text


@pytest.mark.parametrize('kwargs', [{'post_status': 403}, {'post_exc': IOError("reset")}], ids=['refused', 'connection-error'])
def test_login_post_failure(manager, monkeypatch, caplog, kwargs):
    s = LoginSession(content=LOGIN_PAGE, **kwargs)
    monkeypatch.setattr(aprs2_config.requests, 'Session', lambda: s)
    assert manager.login('user', 'password') is None
    assert "Portal login step 2" in caplog.text
    assert 'password' not in caplog.text.replace('accounts/login', '')


def test_login_connection_failure(manager, monkeypatch, caplog):
    monkeypatch.setattr(aprs2_config.requests, 'Session', lambda: FakeSession(exc=IOError("down")))
    assert manager.login('user', 'password') is None
    assert "Portal login step 1" in caplog.text
    assert 'password' not in caplog.text


def test_login_refused(manager, monkeypatch, caplog):
    monkeypatch.setattr(aprs2_config.requests, 'Session', lambda: FakeSession(status_code=503))
    assert manager.login('user', 'password') is None
    assert "Portal login step 1" in caplog.text


def test_load_test_set(manager, red, monkeypatch):
    monkeypatch.setattr(aprs2_config.time, 'time', lambda: 1000)
    manager.test_load(None)
    assert sorted(red.servers) == sorted(aprs2_config.test_setup)
    assert red.servers['T2FINLAND'] == {'id': 'T2FINLAND', 'host': 'finland', 'ipv4': '85.188.1.32', 'ipv6': '2001:67c:15c:1::32'}
    # one server is polled right away, the rest are spread over half a minute
    assert red.pollq['T2BRAZIL'] == 0
    assert all(1000 <= t <= 1030 for id, t in red.pollq.items() if id != 'T2BRAZIL')
    assert sorted(red.pollq) == sorted(red.servers)

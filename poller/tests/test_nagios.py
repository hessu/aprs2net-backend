"""
Tests for the nagios scripts: aprs2net-nagios.py, which writes a nagios
configuration from the portal's server list, and aprs2net-nagtest.py, the
nagios service check reading a server's status from redis.
"""

import configparser
import json
import logging
import os
import types

import pytest

import aprs2_config
from test_config import FakeSession, LoginSession, LOGIN_PAGE, LOGIN_URL

SERVERS_URL = 'https://portal.example.com/servers'


# ---- aprs2net-nagios.py: startup ----

@pytest.fixture
def start(nagios_module, monkeypatch, tmp_path):
    """Returns a function starting a NagiosDriver with the given [nagios] settings."""
    logging_configs = []
    monkeypatch.setattr(nagios_module.logging.config, 'fileConfig', logging_configs.append)
    # the constructor switches log timestamps to UTC, for the whole process
    monkeypatch.setattr(logging.Formatter, 'converter', logging.Formatter.converter)

    def start(extra='', out='nagios/t2.cfg'):
        (tmp_path / 'nagios').mkdir(exist_ok=True)
        path = tmp_path / 'poller.conf'
        text = '[nagios]\nportal_servers_url=%s\n' % SERVERS_URL
        if out:
            text += 'write_nagios_config=%s\n' % (tmp_path / out)
        path.write_text(text + extra)
        d = nagios_module.NagiosDriver(str(path))
        assert logging_configs == [str(path)]
        d.out = tmp_path / out if out else None
        return d
    return start


def test_startup_defaults(start, nagios_module):
    d = start()
    assert d.poll_interval == 120
    assert d.write_nagios_config == str(d.out)
    assert d.ignored_serverid_prefixes == []
    assert (d.client_cert, d.client_key, d.client_user, d.client_pass) == (None, None, None, None)
    # only the server list is used, and nothing is stored in redis
    m = d.config_manager
    assert isinstance(m, aprs2_config.ConfigManager)
    assert (m.red, m.portal_servers_url, m.portal_rotates_url, m.client_credentials) == (None, SERVERS_URL, None, None)
    assert logging.Formatter.converter is nagios_module.time.gmtime


def test_startup_settings(start):
    d = start('poll_interval=300\nclient_cert=/etc/t2/cert.pem\nclient_key=/etc/t2/key.pem\n'
        'client_user=nagios\nclient_pass=secret\nignored_serverid_prefixes=T2POLL, T2TEST,,\n')
    assert d.poll_interval == 300
    assert (d.client_user, d.client_pass) == ('nagios', 'secret')
    assert d.config_manager.client_credentials == ('/etc/t2/cert.pem', '/etc/t2/key.pem')
    assert d.ignored_serverid_prefixes == ['T2POLL', 'T2TEST']


def test_client_certificate_with_the_key_in_the_same_file(start):
    assert start('client_cert=/etc/t2/both.pem\n').config_manager.client_credentials == '/etc/t2/both.pem'


def test_output_file_is_required(start):
    with pytest.raises(configparser.NoOptionError):
        start(out=None)


# ---- aprs2net-nagios.py: the configuration written ----

def portal_servers():
    return {
        'T2PLAIN': {'host': 'plain', 'ipv4': '10.0.0.1', 'ipv6': '2001:db8::1'},
        'T2ALERT': {'host': 'alert', 'ipv4': '10.0.0.2', 'email_alerts': True, 'email': 'sysop@example.com'},
        # alerts wanted, but no address to send them to
        'T2NOMAIL': {'host': 'nomail', 'ipv4': '10.0.0.3', 'email_alerts': True, 'email': ''},
        # an address, but no alerts wanted
        'T2QUIET': {'host': 'quiet', 'ipv4': '10.0.0.4', 'email_alerts': False, 'email': 'quiet@example.com'},
        'T2DEL': {'host': 'del', 'ipv4': '10.0.0.5', 'deleted': True},
        'T2SIX': {'host': 'six', 'ipv6': '2001:db8::6'},
        'T2POLL-FI': {'host': 'poll', 'ipv4': '10.0.0.7'},
    }


EXPECTED = """define host {
    use t2server-host
    host_name T2PLAIN
    address 10.0.0.1
    contact_groups t2-obsessed
}

define contact {
    contact_name sysop_T2ALERT
    alias Sysop of T2ALERT
    service_notification_period 24x7
    host_notification_period        24x7
    service_notification_options    w,u,c,r,f
    host_notification_options       d,r,f
    service_notification_commands   notify-service-by-email
    host_notification_commands      notify-host-by-email
    email sysop@example.com
}
define contactgroup {
    contactgroup_name sysops_T2ALERT
    alias Sysops of T2ALERT
    members sysop_T2ALERT
}

define host {
    use t2server-host
    host_name T2ALERT
    address 10.0.0.2
    contact_groups t2-obsessed,sysops_T2ALERT
}

define host {
    use t2server-host
    host_name T2NOMAIL
    address 10.0.0.3
    contact_groups t2-obsessed
}

define host {
    use t2server-host
    host_name T2QUIET
    address 10.0.0.4
    contact_groups t2-obsessed
}

define hostgroup {
    hostgroup_name t2-is-servers
    alias T2 APRS-IS servers
    members T2PLAIN,T2ALERT,T2NOMAIL,T2QUIET
}
"""


def test_nagios_config(start):
    d = start('ignored_serverid_prefixes=T2POLL\n')
    assert d.process_config(portal_servers()) is True
    assert d.out.read_text() == EXPECTED
    # written through a temporary file, which is not left behind
    assert os.listdir(str(d.out.parent)) == ['t2.cfg']


def test_nothing_is_ignored_by_default(start):
    d = start()
    d.process_config(portal_servers())
    assert 'host_name T2POLL-FI\n' in d.out.read_text()


def test_several_ignored_prefixes(start):
    d = start('ignored_serverid_prefixes=T2POLL,T2Q,T2A\n')
    d.process_config(portal_servers())
    assert '    members T2PLAIN,T2NOMAIL\n' in d.out.read_text()


def test_new_config_replaces_the_old(start):
    d = start()
    d.out.write_text('old')
    assert d.process_config({'T2ÄÖ': {'ipv4': '10.0.0.1'}}) is True
    assert 'host_name T2ÄÖ\n' in d.out.read_text(encoding='UTF-8')


def test_config_without_servers(start):
    d = start()
    assert d.process_config({}) is True
    assert d.out.read_text().endswith('    members \n}\n')


@pytest.mark.parametrize('conf', [[], None, 'servers'])
def test_broken_server_list_is_ignored(start, conf):
    d = start()
    d.out.write_text('old')
    assert d.process_config(conf) is False
    assert d.out.read_text() == 'old'


def test_failing_to_write(start, caplog):
    d = start(out='missing-directory/t2.cfg')
    assert d.process_config(portal_servers()) is False
    assert "Failed to write to" in caplog.text


def test_failing_to_replace_the_old_config(start, caplog):
    d = start()
    # something a file cannot be renamed over
    d.out.mkdir()
    (d.out / 'x').write_text('')
    assert d.process_config(portal_servers()) is False
    assert "Failed to rename" in caplog.text


# ---- aprs2net-nagios.py: the polling round ----

def portal(monkeypatch, session):
    monkeypatch.setattr(aprs2_config.requests, 'Session', lambda: session)
    return session


def test_poll_downloads_and_writes(start, monkeypatch):
    d = start()
    s = portal(monkeypatch, FakeSession(content=json.dumps(portal_servers()).encode(), headers={'etag': '"e1"'}))
    assert d.poll() is True
    assert s.requests[0][0] == SERVERS_URL
    assert 'host_name T2PLAIN\n' in d.out.read_text()

    # the next round asks for changes only: nothing new, nothing written
    d.out.unlink()
    s.status_code = 304
    assert d.poll() is False
    assert s.requests[1][1]['headers']['If-None-Match'] == '"e1"'
    assert not d.out.exists()


def test_poll_with_a_client_certificate(start, monkeypatch):
    d = start('client_cert=cert.pem\nclient_key=key.pem\n')
    s = portal(monkeypatch, FakeSession(content=b'{}'))
    assert d.poll() is True
    assert s.requests[0][1]['cert'] == ('cert.pem', 'key.pem')


def test_poll_download_failure(start, monkeypatch):
    d = start()
    portal(monkeypatch, FakeSession(exc=IOError("down")))
    assert d.poll() is False
    assert not d.out.exists()


def test_config_which_was_not_written_is_downloaded_again(start, monkeypatch):
    d = start()
    s = portal(monkeypatch, FakeSession(content=json.dumps(portal_servers()).encode(), headers={'etag': '"e1"'}))
    d.out.mkdir()
    (d.out / 'x').write_text('')
    assert d.poll() is False
    assert d.config_manager.config_etag is None

    (d.out / 'x').unlink()
    d.out.rmdir()
    assert d.poll() is True
    assert 'If-None-Match' not in s.requests[1][1]['headers']
    assert d.config_manager.config_etag == '"e1"'


def test_poll_logs_in_first(start, monkeypatch):
    d = start('client_user=nagios\nclient_pass=secret\n')
    s = portal(monkeypatch, LoginSession(content=LOGIN_PAGE))

    def logged_in(url, **kwargs):
        # after the login, the same session fetches the server list
        s.content = json.dumps(portal_servers()).encode()
        return LoginSession.post(s, url, **kwargs)
    s.post = logged_in
    assert d.poll() is True
    assert [r[0] for r in s.requests] == [LOGIN_URL, SERVERS_URL]
    assert s.posts[0][1]['data']['username'] == 'nagios'
    assert 'host_name T2PLAIN\n' in d.out.read_text()


def test_poll_without_a_password_does_not_log_in(start, monkeypatch):
    d = start('client_user=nagios\n')
    s = portal(monkeypatch, FakeSession(content=b'{}'))
    assert d.poll() is True
    assert [r[0] for r in s.requests] == [SERVERS_URL]


def test_failed_login_ends_the_round(start, monkeypatch):
    d = start('client_user=nagios\nclient_pass=secret\n')
    s = portal(monkeypatch, LoginSession(content=LOGIN_PAGE, post_status=403))
    assert d.poll() is False
    assert [r[0] for r in s.requests] == [LOGIN_URL]
    assert not d.out.exists()


def test_main_loop(start, nagios_module, monkeypatch):
    class Stop(Exception):
        pass

    events = []

    def sleep(seconds):
        events.append(seconds)
        if len(events) == 4:
            raise Stop()

    d = start('poll_interval=60\n')
    d.poll = lambda: events.append('poll')
    monkeypatch.setattr(nagios_module.time, 'sleep', sleep)
    with pytest.raises(Stop):
        d.loop()
    assert events == ['poll', 60, 'poll', 60]


def test_main_loop_survives_a_failing_round(start, nagios_module, monkeypatch, caplog):
    class Stop(Exception):
        pass

    events = []

    def sleep(seconds):
        events.append(seconds)
        if len(events) == 4:
            raise Stop()

    d = start('poll_interval=60\n')
    d.out.write_text('old')
    # a server which is not an object in the server list
    monkeypatch.setattr(d.config_manager, 'fetch_config', lambda url, session=None: ({'T2A': 'broken'}, 'etag-1'))
    monkeypatch.setattr(nagios_module.time, 'sleep', sleep)
    with pytest.raises(Stop):
        d.loop()
    assert events == [60, 60, 60, 60]
    assert "Polling round failed" in caplog.text
    # the old configuration is kept, and the list is downloaded again
    assert d.out.read_text() == 'old'
    assert d.config_manager.config_etag is None


# ---- aprs2net-nagtest.py ----

@pytest.mark.parametrize('seconds, expect', [
    (0, '0s'),
    (1, '1s'),
    (59, '59s'),
    (60, '1m'),
    (61, '1m1s'),
    (3600, '1h'),
    (3661, '1h1m1s'),
    (86400, '1d'),
    (86399, '23h59m59s'),
    (93784, '1d2h3m4s'),
    (132 * 86400 + 18 * 3600 + 34 * 60 + 27, '132d18h34m27s'),
    # javAPRSSrvr uptimes are not whole seconds
    (3600.0, '1h'),
    (93784.4, '1d2h3m4s'),
    (0.4, '0s'),
    # whole seconds, not rounded up to 60s
    (3599.6, '59m59s'),
    (59.9, '59s'),
    (86399.99, '23h59m59s'),
])
def test_dur_str(nagtest_module, seconds, expect):
    assert nagtest_module.dur_str(seconds) == expect


class StatusRedis:
    status = {}
    fail = None

    def __init__(self, db=0):
        StatusRedis.db = db

    def getServerStatus(self, id):
        if StatusRedis.fail:
            raise StatusRedis.fail
        return StatusRedis.status.get(id)


@pytest.fixture
def nagtest(nagtest_module, monkeypatch):
    monkeypatch.setattr(nagtest_module.aprs2_redis, 'APRS2Redis', StatusRedis)
    StatusRedis.fail = None
    StatusRedis.status = {
        'T2OK': {'status': 'ok', 'props': {'clients': 123, 'uptime': 93784, 'soft': 'aprsc', 'vers': '3.0.1'}},
        'T2BARE': {'status': 'ok'},
        'T2NOPROPS': {'status': 'ok', 'props': None},
        'T2PARTIAL': {'status': 'ok', 'props': {'soft': 'javAPRSSrvr'}},
        'T2FAIL': {'status': 'fail', 'errors': [['IS4-timeout', 'ipv4 TCP 14580: timed out'], ['x', 'second problem']]},
        'T2FAILBARE': {'status': 'fail'},
        'T2ODD': {'status': 'maintenance'},
        'T2EMPTY': {},
    }
    return nagtest_module


@pytest.mark.parametrize('id, ret, line', [
    ('T2OK', 0, 'IS OK - 123 clients, uptime 1d2h3m4s, aprsc 3.0.1'),
    ('T2BARE', 0, 'IS OK - '),
    ('T2NOPROPS', 0, 'IS OK - '),
    ('T2PARTIAL', 0, 'IS OK - javAPRSSrvr '),
    ('T2FAIL', 2, 'IS CRITICAL - ipv4 TCP 14580: timed out, second problem'),
    ('T2FAILBARE', 2, 'IS CRITICAL - '),
    ('T2ODD', 3, 'IS UNKNOWN - '),
    ('T2EMPTY', 3, 'IS UNKNOWN - '),
    ('T2GONE', 3, 'IS server not known - T2GONE not in redis database'),
])
def test_check(nagtest, id, ret, line):
    assert nagtest.NagiosTest().check(id) == (ret, line)
    # the merged status of the DNS driver, not that of a poller on the same host
    assert StatusRedis.db == 1


def test_main(nagtest, capsys):
    assert nagtest.main(['aprs2net-nagtest', 'T2OK']) == 0
    assert capsys.readouterr().out == 'IS OK - 123 clients, uptime 1d2h3m4s, aprsc 3.0.1\n'
    assert nagtest.main(['aprs2net-nagtest', 'T2FAIL']) == 2
    assert capsys.readouterr().out.startswith('IS CRITICAL - ')


def test_main_usage(nagtest, capsys):
    assert nagtest.main(['aprs2net-nagtest']) == 1
    assert capsys.readouterr().out == 'Usage: aprs2net-nagtest T2SERVERID\n'


def test_main_redis_down_is_unknown(nagtest, capsys):
    StatusRedis.fail = ConnectionError("Connection refused")
    assert nagtest.main(['aprs2net-nagtest', 'T2OK']) == 3
    out = capsys.readouterr().out
    assert out.startswith('IS UNKNOWN - status check failed: ') and 'Connection refused' in out
    assert out.count('\n') == 1

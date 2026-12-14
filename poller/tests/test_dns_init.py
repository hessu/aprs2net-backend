"""
Tests for the DNS driver's startup: reading the configuration file and
setting up the backends, failover and the config manager; and for the
main loop.
"""

import logging
import types

import pytest

import dns.name

from conftest import FakeRedis

BASE = """
[dns]
site_descr=Master Test
master_rotate=rotate.aprs2.net
pollers=http://poll1.example.com/   http://poll2.example.com/
portal_servers_url=https://portal.example.com/servers
portal_rotates_url=https://portal.example.com/rotates
dns_master=127.0.0.1
dns_zones=aprs2.net  sub.aprs2.net
"""

TSIG_KEY = 'c1SUtd8gpvEIsyu5844lYVQ1REHT9H9FzfuzLYbiFEU='


class FakeConfigManager:
    def __init__(self, log, red, servers_url, rotates_url, unmanaged_rotates, min_servers_pct=None):
        self.args = (red, servers_url, rotates_url, unmanaged_rotates, min_servers_pct)
        self.started = False

    def start(self):
        self.started = True


@pytest.fixture
def start(driver_module, monkeypatch, tmp_path):
    """
    Returns a function which starts a DNSDriver from the base config and
    the given extra [dns] settings, without redis, the config manager
    thread, the cloudflare client or the logging setup.
    """
    env = types.SimpleNamespace(logging_configs=[], cloudflare=[], redis_db=[])

    def fake_redis(db=0):
        env.redis_db.append(db)
        return FakeRedis()

    def fake_cf(log, token, zones):
        env.cloudflare.append((token, zones))
        return 'the cloudflare client'

    monkeypatch.setattr(driver_module.logging.config, 'fileConfig', env.logging_configs.append)
    # the constructor switches log timestamps to UTC, for the whole process
    monkeypatch.setattr(logging.Formatter, 'converter', logging.Formatter.converter)
    monkeypatch.setattr(driver_module.aprs2_redis, 'APRS2Redis', fake_redis)
    monkeypatch.setattr(driver_module.aprs2_config, 'ConfigManager', FakeConfigManager)
    monkeypatch.setattr(driver_module, 'aprs2cf', fake_cf)

    def start(extra='', base=BASE):
        path = tmp_path / 'poller.conf'
        path.write_text(base + '\n' + extra)
        d = driver_module.DNSDriver(str(path))
        d.env = env
        assert env.logging_configs == [str(path)]
        return d
    return start


def test_defaults(start, driver_module):
    d = start()
    assert d.dns_master == '127.0.0.1'
    assert d.poll_interval == 120
    assert d.dns_ttl == 300
    assert d.max_test_result_age == 660
    assert d.min_polled_servers == 80
    assert d.min_polled_ok_pct == 55
    assert d.fullfeed_min_clients == 200
    assert d.master_rotate == 'rotate.aprs2.net'
    assert d.fullfeed_rotate == 'full-feed.aprs2.net'
    assert d.is2_rotate == 'is2.aprs2.net'
    assert d.fullfeed_is2_rotate == 'full-feed-is2.aprs2.net'
    assert d.derived_rotates == ['full-feed.aprs2.net', 'is2.aprs2.net', 'full-feed-is2.aprs2.net']
    assert d.unmanaged_rotates == ['hubs.aprs2.net', 'hub-rotate.aprs2.net', 'cwop.aprs.net', 'rotate.aprs.net']

    # no optional features
    assert d.dns_zone_override is None
    assert d.dns_keyring is None
    assert d.dns_cloudflare is None
    assert d.env.cloudflare == []
    assert d.failover is None
    assert d.send_metrics is True

    assert d.dns_update_cache == {}
    assert (d.dns_push_attempts, d.dns_push_failures) == (0, 0)
    assert logging.Formatter.converter is driver_module.time.gmtime


def test_lists_are_split_on_any_whitespace(start):
    d = start('unmanaged_rotates=\n')
    assert d.pollers == ['http://poll1.example.com/', 'http://poll2.example.com/']
    assert d.dns_zones == ['aprs2.net', 'sub.aprs2.net']
    assert d.unmanaged_rotates == []


def test_settings_are_read(start):
    d = start('poll_interval=60\ndns_ttl=120\nfullfeed_min_clients=50\nmin_polled_servers=5\n'
        'min_polled_ok_pct=70\nmax_test_result_age=300\n')
    assert (d.poll_interval, d.dns_ttl, d.fullfeed_min_clients) == (60, 120, 50)
    assert (d.min_polled_servers, d.min_polled_ok_pct, d.max_test_result_age) == (5, 70, 300)


def test_derived_rotates_can_be_disabled(start):
    d = start('fullfeed_rotate=\nfullfeed_is2_rotate=\n')
    assert d.fullfeed_rotate == ''
    assert d.derived_rotates == ['is2.aprs2.net']
    assert d.web_config['fullfeed_rotate'] == ''


def test_redis_and_web_config(start):
    d = start()
    # the DNS driver has its own redis database, apart from a poller on the same host
    assert d.env.redis_db == [1]
    assert d.red.web_config == d.web_config == {
        'site_descr': 'Master Test',
        'master': 1,
        'master_rotate': 'rotate.aprs2.net',
        'fullfeed_rotate': 'full-feed.aprs2.net',
        'is2_rotate': 'is2.aprs2.net',
        'fullfeed_is2_rotate': 'full-feed-is2.aprs2.net',
    }


def test_config_manager_is_started(start):
    d = start('portal_min_servers_pct=30\n')
    assert d.config_manager.args == (d.red, 'https://portal.example.com/servers',
        'https://portal.example.com/rotates', d.unmanaged_rotates, 30)
    assert d.config_manager.started is True


@pytest.mark.parametrize('missing', ['site_descr', 'master_rotate', 'pollers'])
def test_required_settings(start, missing):
    import configparser
    base = '\n'.join(l for l in BASE.splitlines() if not l.startswith(missing + '='))
    with pytest.raises(configparser.NoOptionError):
        start(base=base)


def test_tsig_key(start):
    d = start('dns_tsig_key=%s\n' % TSIG_KEY)
    assert list(d.dns_keyring) == [dns.name.from_text('aprs2net-dns.')]


def test_cloudflare_backend(start):
    d = start('cloudflare_token=secret\ncloudflare_zones=aprs2.net aprs.is\n')
    assert d.env.cloudflare == [('secret', ['aprs2.net', 'aprs.is'])]
    assert d.dns_cloudflare == 'the cloudflare client'


def test_cloudflare_zones_alone_do_not_enable_cloudflare(start):
    d = start('cloudflare_zones=aprs2.net\n')
    assert d.dns_cloudflare is None


def test_zone_override(start, caplog):
    with caplog.at_level(logging.WARNING):
        d = start('dns_zone_override=test.example.com\n')
    assert d.dns_zone_override == 'test.example.com'
    assert 'DNS zone override in effect' in caplog.text


# ---- failover ----

FAILOVER = 'failover_record=_aprs2_heartbeat.aprs2.net\nfailover_instance_id=i1\n'


def test_failover_primary(start, mono_start):
    d = start(FAILOVER + 'failover_timeout=600\nfailover_record_ttl=30\n')
    assert d.failover.failover_record == '_aprs2_heartbeat.aprs2.net'
    assert d.failover.failover_instance_id == 'i1'
    assert d.failover.role == 'primary'
    assert d.failover.timeout == 600
    assert d.failover_record_ttl == 30
    assert d.send_metrics is True
    assert d.failover_was_active is None
    assert d.failover_last_round is None
    # the heartbeat timeout is counted from startup
    assert d.failover_last_heartbeat == 1234.5


def test_failover_backup_sends_no_metrics(start):
    d = start(FAILOVER + 'failover_role=backup\n')
    assert d.failover.role == 'backup'
    assert d.failover.timeout == 900
    assert d.send_metrics is False


def test_backup_does_not_need_to_manage_the_heartbeat_zone(start):
    d = start('failover_record=_aprs2_heartbeat.example.org\nfailover_instance_id=i2\nfailover_role=backup\n')
    assert d.failover.failover_record == '_aprs2_heartbeat.example.org'


def test_heartbeat_is_looked_up_in_the_override_zone(start):
    d = start(FAILOVER + 'dns_zone_override=test.example.com\n')
    assert d.failover.failover_record == '_aprs2_heartbeat.test.example.com'


@pytest.mark.parametrize('extra', [
    'failover_role=backup\n',
    'failover_record=_aprs2_heartbeat.aprs2.net\n',
    'failover_record=_aprs2_heartbeat.example.org\nfailover_instance_id=i1\n',
    FAILOVER + 'failover_role=secondary\n',
], ids=['backup-without-record', 'no-instance-id', 'record-not-in-zones', 'bad-role'])
def test_bad_failover_config_is_refused(start, extra):
    with pytest.raises(ValueError):
        start(extra)


@pytest.fixture
def mono_start(driver_module, monkeypatch):
    monkeypatch.setattr(driver_module.time, 'monotonic', lambda: 1234.5)


# ---- the main loop ----

def test_loop_runs_rounds_at_the_poll_interval(driver, driver_module, monkeypatch):
    events = []

    class Stop(Exception):
        pass

    def sleep(seconds):
        events.append(seconds)
        if len(events) >= 4:
            raise Stop()

    def poll():
        events.append('poll')
        if len(events) == 1:
            raise RuntimeError("a failing round")

    monkeypatch.setattr(driver_module.time, 'sleep', sleep)
    driver.poll = poll
    driver.poll_interval = 120
    with pytest.raises(Stop):
        driver.loop()
    # the failed first round did not stop the loop
    assert events == ['poll', 120, 'poll', 120]

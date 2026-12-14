"""
Tests for the DNS driver's record push paths: BIND dynamic updates, the
cloudflare client, the zone override and failure reporting.
"""

import socket
import types

import pytest

import dns.exception
import dns.rdatatype
import dns.rcode
import dns.tsig

HEARTBEAT = '_aprs2_heartbeat.aprs2.net'


def rrset_names(update):
    return [str(r.name) for r in update.update]


# ---- BIND ----

def test_bind_txt_push(driver, fake_bind):
    assert driver.dns_push_txt(HEARTBEAT, 'iid=i1 t=1234') is True
    assert len(fake_bind.sent) == 1
    update = fake_bind.sent[0]
    assert str(update.question[0].name) == 'aprs2.net.'

    # old records are deleted first, then the TXT is added with the short TTL
    assert update.update[0].rdtype == dns.rdatatype.ANY
    assert str(update.update[0].name) == HEARTBEAT + '.'
    txt = fake_bind.rrsets(dns.rdatatype.TXT)
    assert len(txt) == 1
    assert str(txt[0].name) == HEARTBEAT + '.'
    assert txt[0].ttl == 60
    # the value with its spaces is one character string
    assert [b''.join(r.strings) for r in txt[0]] == [b'iid=i1 t=1234']


def test_bind_txt_quoting(driver, fake_bind):
    driver.dns_push_txt(HEARTBEAT, 'say "hi" \\ there')
    txt = fake_bind.rrsets(dns.rdatatype.TXT)
    assert [b''.join(r.strings) for r in txt[0]] == [b'say "hi" \\ there']


def test_bind_address_push_uses_default_ttl(driver, fake_bind):
    assert driver.dns_push('x', 'rotate.aprs2.net', ['1.2.3.4'], ['2001:db8::1']) is True
    a = fake_bind.rrsets(dns.rdatatype.A)
    aaaa = fake_bind.rrsets(dns.rdatatype.AAAA)
    assert a[0].ttl == 600 and aaaa[0].ttl == 600
    assert [r.address for r in a[0]] == ['1.2.3.4']
    assert [r.address for r in aaaa[0]] == ['2001:db8::1']


def test_bind_cname_push(driver, fake_bind):
    driver.dns_push('x', 'host.aprs2.net', cname='rotate.aprs2.net')
    cname = fake_bind.rrsets(dns.rdatatype.CNAME)
    # names in an UPDATE are stored relative to the zone origin
    target = cname[0][0].target.derelativize(fake_bind.sent[0].origin)
    assert str(target) == 'rotate.aprs2.net.'
    assert fake_bind.rrsets(dns.rdatatype.A) == []


def test_unmanaged_zone_is_skipped(driver, fake_bind):
    assert driver.dns_push_txt('_x.example.org', 'v') is True
    assert driver.dns_push('x', 'host.example.org', ['1.1.1.1']) is True
    assert fake_bind.sent == []
    assert driver.dns_push_failures == 0


def test_unchanged_records_are_not_pushed_again(driver, fake_bind):
    driver.dns_push('x', 'rotate.aprs2.net', ['1.1.1.1', '2.2.2.2'])
    # scoring order changes do not matter
    driver.dns_push('x', 'rotate.aprs2.net', ['2.2.2.2', '1.1.1.1'])
    assert len(fake_bind.sent) == 1
    driver.dns_push('x', 'rotate.aprs2.net', ['2.2.2.2'])
    assert len(fake_bind.sent) == 2


def test_heartbeat_is_never_deduplicated(driver, fake_bind):
    driver.dns_push_txt(HEARTBEAT, 'same')
    driver.dns_push_txt(HEARTBEAT, 'same')
    assert len(fake_bind.sent) == 2


def test_no_zones_configured_pushes_nothing(driver, fake_bind):
    driver.dns_zones = []
    pushed = []
    driver.dns_cloudflare = types.SimpleNamespace(dns_push=lambda *a, **kw: pushed.append(a) or True)
    assert driver.dns_push('x', 'rotate.aprs2.net', ['1.2.3.4']) is True
    assert driver.dns_push('x', 'host..', ['1.2.3.4']) is True
    assert driver.dns_push_txt(HEARTBEAT, 'v1') is True
    assert fake_bind.sent == [] and pushed == []
    assert driver.dns_push_attempts == 0 and driver.dns_update_cache == {}


@pytest.mark.parametrize('zones', [
    ['aprs2.net', 'sub.aprs2.net', 'aprs.is'],
    ['sub.aprs2.net', 'aprs2.net', 'aprs.is'],
    ['aprs.is', 'aprs2.net', 'sub.aprs2.net'],
])
def test_longest_matching_zone_is_picked(driver, zones):
    driver.dns_zones = zones
    assert driver.dns_pick_zone('rotate.aprs2.net') == 'aprs2.net'
    assert driver.dns_pick_zone('rotate.sub.aprs2.net') == 'sub.aprs2.net'
    assert driver.dns_pick_zone('a.b.sub.aprs2.net') == 'sub.aprs2.net'
    assert driver.dns_pick_zone('xsub.aprs2.net') == 'aprs2.net'
    assert driver.dns_pick_zone('rotate.aprs.is') == 'aprs.is'
    assert driver.dns_pick_zone('rotate.example.org') is None
    # the zone apex itself is not a name in the zone to update
    assert driver.dns_pick_zone('aprs2.net') is None


# ---- failure reporting ----

def test_bind_connection_failure(driver, fake_bind):
    fake_bind.raise_exc = socket.error("down")
    assert driver.dns_push('x', 'rotate.aprs2.net', ['1.1.1.1']) is False
    assert driver.dns_push_txt(HEARTBEAT, 'v') is False
    assert 'rotate.aprs2.net' not in driver.dns_update_cache
    assert driver.dns_push_failures == 1
    assert driver.dns_push_attempts == 1


def test_failed_push_is_retried_next_time(driver, fake_bind):
    fake_bind.raise_exc = socket.error("down")
    driver.dns_push('x', 'rotate.aprs2.net', ['1.1.1.1'])
    fake_bind.raise_exc = None
    assert driver.dns_push('x', 'rotate.aprs2.net', ['1.1.1.1']) is True
    assert len(fake_bind.sent) == 1
    assert driver.dns_update_cache['rotate.aprs2.net'] == '1.1.1.1 '
    # and now it is cached
    driver.dns_push('x', 'rotate.aprs2.net', ['1.1.1.1'])
    assert len(fake_bind.sent) == 1


@pytest.mark.parametrize('rcode', [dns.rcode.REFUSED, dns.rcode.NOTAUTH, dns.rcode.SERVFAIL])
def test_bind_refused_update_is_a_failure(driver, fake_bind, rcode):
    fake_bind.rcode = rcode
    assert driver.dns_push('x', 'rotate.aprs2.net', ['2.2.2.2']) is False
    assert driver.dns_push_failures == 1
    assert 'rotate.aprs2.net' not in driver.dns_update_cache


def test_push_fails_if_either_backend_fails(driver, fake_bind):
    class FailingCF:
        def dns_push(self, *a, **kw):
            return False
    driver.dns_cloudflare = FailingCF()
    assert driver.dns_push('x', 'rotate.aprs2.net', ['3.3.3.3']) is False
    assert len(fake_bind.sent) == 1
    assert driver.dns_push_failures == 1
    assert 'rotate.aprs2.net' not in driver.dns_update_cache


# ---- zone override ----

class CapturingCF:
    def __init__(self):
        self.pushes = []

    def dns_push(self, logid, zone, fqdn, *args, **kw):
        self.pushes.append((zone, fqdn, kw.get('txt')))
        return True


def test_override_off_uses_real_zone(driver, fake_bind):
    driver.dns_cloudflare = CapturingCF()
    driver.dns_push_txt(HEARTBEAT, 'v1')
    assert str(fake_bind.sent[0].question[0].name) == 'aprs2.net.'
    assert rrset_names(fake_bind.sent[0])[0] == HEARTBEAT + '.'
    assert driver.dns_cloudflare.pushes == [('aprs2.net', HEARTBEAT, 'v1')]


def test_override_rewrites_zone_and_name_on_both_backends(driver, fake_bind):
    driver.dns_zone_override = 'aprs.is'
    driver.dns_cloudflare = CapturingCF()

    driver.dns_push_txt(HEARTBEAT, 'v2')
    assert str(fake_bind.sent[0].question[0].name) == 'aprs.is.'
    assert rrset_names(fake_bind.sent[0])[0] == '_aprs2_heartbeat.aprs.is.'
    assert driver.dns_cloudflare.pushes == [('aprs.is', '_aprs2_heartbeat.aprs.is', 'v2')]

    driver.dns_push('x', 'rotate.aprs2.net', ['5.6.7.8'])
    assert rrset_names(fake_bind.sent[1])[0] == 'rotate.aprs.is.'
    assert driver.dns_cloudflare.pushes[1][:2] == ('aprs.is', 'rotate.aprs.is')
    # the change cache is keyed on the real name
    assert 'rotate.aprs2.net' in driver.dns_update_cache


def test_override_leaves_unmanaged_names_alone(driver, fake_bind):
    driver.dns_zone_override = 'aprs.is'
    driver.dns_push_txt('_x.example.org', 'v')
    assert fake_bind.sent == []
    assert driver.dns_apply_zone_override(None, 'q.example.org') == (None, 'q.example.org')
    assert driver.dns_apply_zone_override('aprs2.net', 'a.b.aprs2.net') == ('aprs.is', 'a.b.aprs.is')


# ---- cloudflare ----

CF_NAME = '_aprs2_heartbeat.aprs.is'


def test_cf_creates_txt_record(cloudflare):
    assert cloudflare.dns_push('hb', 'aprs.is', CF_NAME, txt='iid=i1 t=1', ttl=60) is True
    assert cloudflare.api.calls == [('post', {
        'name': '_aprs2_heartbeat', 'type': 'TXT', 'content': 'iid=i1 t=1',
        'comment': 'aprs2-dynamic', 'ttl': 60})]


def test_cf_replaces_txt_in_place(cloudflare):
    cloudflare.api.records = [{'id': 'r1', 'name': CF_NAME, 'type': 'TXT', 'content': '"iid=i1 t=1"'}]
    assert cloudflare.dns_push('hb', 'aprs.is', CF_NAME, txt='iid=i1 t=2', ttl=60) is True
    assert [c[:2] for c in cloudflare.api.calls] == [('put', 'r1')]
    assert cloudflare.api.calls[0][2]['content'] == 'iid=i1 t=2'


def test_cf_same_txt_is_noop_even_if_api_quotes_it(cloudflare):
    cloudflare.api.records = [{'id': 'r1', 'name': CF_NAME, 'type': 'TXT', 'content': '"iid=i1 t=2"'}]
    assert cloudflare.dns_push('hb', 'aprs.is', CF_NAME, txt='iid=i1 t=2', ttl=60) is True
    assert cloudflare.api.calls == []


def test_cf_txt_replaces_first_and_deletes_rest(cloudflare):
    cloudflare.api.records = [
        {'id': 'r1', 'name': CF_NAME, 'type': 'A', 'content': '1.1.1.1'},
        {'id': 'r2', 'name': CF_NAME, 'type': 'TXT', 'content': 'old'},
    ]
    cloudflare.dns_push('hb', 'aprs.is', CF_NAME, txt='new', ttl=60)
    assert [c[:2] for c in cloudflare.api.calls] == [('put', 'r1'), ('delete', 'r2')]


def test_cf_txt_keeps_matching_and_deletes_stray(cloudflare):
    cloudflare.api.records = [
        {'id': 'r1', 'name': CF_NAME, 'type': 'A', 'content': '1.1.1.1'},
        {'id': 'r2', 'name': CF_NAME, 'type': 'TXT', 'content': 'same'},
    ]
    cloudflare.dns_push('hb', 'aprs.is', CF_NAME, txt='same', ttl=60)
    assert cloudflare.api.calls == [('delete', 'r1')]


def test_cf_txt_with_other_data_rejected(cloudflare):
    with pytest.raises(ValueError):
        cloudflare.dns_push('hb', 'aprs.is', CF_NAME, v4_addrs=['1.1.1.1'], txt='x')


def test_cf_address_path_ignores_txt_records(cloudflare):
    cloudflare.api.records = [
        {'id': 'r1', 'name': 'rot.aprs.is', 'type': 'A', 'content': '1.1.1.1'},
        {'id': 'r2', 'name': 'rot.aprs.is', 'type': 'TXT', 'content': 'unrelated'},
    ]
    assert cloudflare.dns_push('x', 'aprs.is', 'rot.aprs.is', v4_addrs=['1.1.1.1']) is True
    assert cloudflare.api.calls == []


def test_cf_address_change(cloudflare):
    cloudflare.api.records = [{'id': 'r1', 'name': 'rot.aprs.is', 'type': 'A', 'content': '1.1.1.1'}]
    assert cloudflare.dns_push('x', 'aprs.is', 'rot.aprs.is', v4_addrs=['2.2.2.2', '1.1.1.1'], v6_addrs=['2001:db8::1']) is True
    kinds = sorted((c[0], c[-1]['type'], c[-1]['content']) for c in cloudflare.api.calls)
    assert kinds == [('post', 'A', '2.2.2.2'), ('post', 'AAAA', '2001:db8::1')]


def test_cf_api_errors_are_reported(cloudflare):
    cloudflare.api.records = [{'id': 'r1', 'name': CF_NAME, 'type': 'TXT', 'content': 'old'}]
    cloudflare.api.fail = {'put'}
    assert cloudflare.dns_push('hb', 'aprs.is', CF_NAME, txt='new', ttl=60) is False

    cloudflare.api.records = [{'id': 'r1', 'name': CF_NAME, 'type': 'A', 'content': '9.9.9.9'}]
    assert cloudflare.dns_push('x', 'aprs.is', CF_NAME, v4_addrs=['8.8.8.8']) is False

    cloudflare.api.fail = {'get'}
    assert cloudflare.dns_push('x', 'aprs.is', CF_NAME, v4_addrs=['8.8.8.8']) is False


@pytest.mark.parametrize('method', ['get', 'put', 'post', 'delete'])
def test_cf_other_exceptions_are_failures_too(cloudflare, method):
    # Older client versions let a requests HTTPError through for a 5xx
    # response, instead of raising a CloudFlareAPIError. This must be a
    # failed push, not a crash.
    import requests
    cloudflare.api.fail = {method}
    cloudflare.api.fail_exc = requests.exceptions.HTTPError("529 Server Error: <none> for url: https://api.example/")

    # A push with one record to replace and others to delete
    cloudflare.api.records = [
        {'id': 'r1', 'name': CF_NAME, 'type': 'A', 'content': '9.9.9.9'},
        {'id': 'r2', 'name': CF_NAME, 'type': 'A', 'content': '9.9.9.8'},
        {'id': 'r3', 'name': CF_NAME, 'type': 'AAAA', 'content': '2001:db8::9'},
    ]
    if method != 'post':
        assert cloudflare.dns_push('x', 'aprs.is', CF_NAME, v4_addrs=['8.8.8.8']) is False
    # Pushes creating new records
    cloudflare.api.records = []
    if method in ('get', 'post'):
        assert cloudflare.dns_push('x', 'aprs.is', CF_NAME, v4_addrs=['8.8.8.8']) is False
        assert cloudflare.dns_push('x', 'aprs.is', CF_NAME, cname='rotate.aprs2.net') is False
        assert cloudflare.dns_push('hb', 'aprs.is', CF_NAME, txt='new', ttl=60) is False

    # CNAME and TXT replacing old records
    old = [
        {'id': 'r1', 'name': CF_NAME, 'type': 'A', 'content': '9.9.9.9'},
        {'id': 'r2', 'name': CF_NAME, 'type': 'A', 'content': '9.9.9.8'},
    ]
    cloudflare.api.records = list(old)
    if method != 'post':
        assert cloudflare.dns_push('x', 'aprs.is', CF_NAME, cname='rotate.aprs2.net') is False
        assert cloudflare.dns_push('hb', 'aprs.is', CF_NAME, txt='new', ttl=60) is False


def test_cf_no_records_wanted_deletes_the_name(cloudflare):
    cloudflare.api.records = [
        {'id': 'r1', 'name': 'hub.aprs.is', 'type': 'A', 'content': '1.1.1.1'},
        {'id': 'r2', 'name': 'hub.aprs.is', 'type': 'AAAA', 'content': '2001:db8::1'},
    ]
    assert cloudflare.dns_push('x', 'aprs.is', 'hub.aprs.is', ttl=300) is True
    assert sorted(cloudflare.api.calls) == [('delete', 'r1'), ('delete', 'r2')]

    cloudflare.api.calls.clear()
    cloudflare.api.records = [{'id': 'r3', 'name': 'hub.aprs.is', 'type': 'CNAME', 'content': 'rotate.aprs2.net'}]
    assert cloudflare.dns_push('x', 'aprs.is', 'hub.aprs.is', ttl=300) is True
    assert cloudflare.api.calls == [('delete', 'r3')]


@pytest.mark.parametrize('addr', [
    '2001:DB8::1',
    '2001:0db8:0000:0000:0000:0000:0000:0001',
    '2001:db8:0:0:0:0:0:1',
    ' 2001:db8::1',
])
def test_cf_ipv6_address_in_another_form_is_the_same_address(cloudflare, addr):
    cloudflare.api.records = [
        {'id': 'r1', 'name': 'rot.aprs.is', 'type': 'A', 'content': '1.1.1.1'},
        {'id': 'r2', 'name': 'rot.aprs.is', 'type': 'AAAA', 'content': '2001:db8::1'},
    ]
    assert cloudflare.dns_push('x', 'aprs.is', 'rot.aprs.is', v4_addrs=['1.1.1.1'], v6_addrs=[addr]) is True
    assert cloudflare.api.calls == []


def test_cf_addresses_are_created_in_canonical_form(cloudflare):
    cloudflare.api.records = [{'id': 'r2', 'name': 'rot.aprs.is', 'type': 'AAAA', 'content': '2001:db8::2'}]
    assert cloudflare.dns_push('x', 'aprs.is', 'rot.aprs.is', v6_addrs=['2001:0DB8:0::0001']) is True
    assert cloudflare.api.calls == [('put', 'r2', {'name': 'rot', 'type': 'AAAA', 'content': '2001:db8::1', 'comment': 'aprs2-dynamic'})]


def test_cf_address_given_twice_is_one_record(cloudflare):
    assert cloudflare.dns_push('x', 'aprs.is', 'rot.aprs.is',
        v4_addrs=['1.1.1.1', '2.2.2.2', '1.1.1.1'],
        v6_addrs=['2001:DB8::1', '2001:db8:0:0:0:0:0:1', '2001:db8::1']) is True
    assert [(c[0], c[-1]['type'], c[-1]['content']) for c in cloudflare.api.calls] == [
        ('post', 'A', '1.1.1.1'),
        ('post', 'A', '2.2.2.2'),
        ('post', 'AAAA', '2001:db8::1'),
    ]


def test_cf_something_not_an_address_is_passed_as_it_is(cloudflare):
    # left for the API to refuse
    assert cloudflare.dns_push('x', 'aprs.is', 'rot.aprs.is', v4_addrs=['not-an-address']) is True
    assert cloudflare.api.calls[0][-1]['content'] == 'not-an-address'


# ---- cloudflare TTL ----

def test_cf_new_records_get_the_ttl(cloudflare):
    assert cloudflare.dns_push('x', 'aprs.is', 'rot.aprs.is', v4_addrs=['1.1.1.1'], v6_addrs=['2001:db8::1'], ttl=300) is True
    assert [c[-1]['ttl'] for c in cloudflare.api.calls] == [300, 300]

    cloudflare.api.calls.clear()
    assert cloudflare.dns_push('x', 'aprs.is', 'other.aprs.is', cname='rotate.aprs2.net', ttl=300) is True
    assert cloudflare.api.calls == [('post', {'name': 'other', 'type': 'CNAME', 'content': 'rotate.aprs2.net',
        'comment': 'aprs2-dynamic', 'ttl': 300})]


def test_cf_no_ttl_given_leaves_ttl_out(cloudflare):
    cloudflare.api.records = [{'id': 'r1', 'name': 'rot.aprs.is', 'type': 'A', 'content': '1.1.1.1', 'ttl': 1}]
    assert cloudflare.dns_push('x', 'aprs.is', 'rot.aprs.is', v4_addrs=['1.1.1.1', '2.2.2.2']) is True
    assert cloudflare.api.calls == [('post', {'name': 'rot', 'type': 'A', 'content': '2.2.2.2', 'comment': 'aprs2-dynamic'})]


def test_cf_existing_records_with_wrong_ttl_are_updated(cloudflare):
    cloudflare.api.records = [
        {'id': 'r1', 'name': 'rot.aprs.is', 'type': 'A', 'content': '1.1.1.1', 'ttl': 1},
        {'id': 'r2', 'name': 'rot.aprs.is', 'type': 'A', 'content': '2.2.2.2', 'ttl': 300},
        {'id': 'r3', 'name': 'rot.aprs.is', 'type': 'AAAA', 'content': '2001:db8::1', 'ttl': 1},
    ]
    assert cloudflare.dns_push('x', 'aprs.is', 'rot.aprs.is', v4_addrs=['1.1.1.1', '2.2.2.2'], v6_addrs=['2001:db8::1'], ttl=300) is True
    assert cloudflare.api.calls == [
        ('put', 'r1', {'name': 'rot', 'type': 'A', 'content': '1.1.1.1', 'comment': 'aprs2-dynamic', 'ttl': 300}),
        ('put', 'r3', {'name': 'rot', 'type': 'AAAA', 'content': '2001:db8::1', 'comment': 'aprs2-dynamic', 'ttl': 300}),
    ]


def test_cf_existing_cname_with_wrong_ttl_is_updated(cloudflare):
    cloudflare.api.records = [{'id': 'r1', 'name': 'x.aprs.is', 'type': 'CNAME', 'content': 'rotate.aprs2.net', 'ttl': 1}]
    assert cloudflare.dns_push('x', 'aprs.is', 'x.aprs.is', cname='rotate.aprs2.net', ttl=300) is True
    assert cloudflare.api.calls == [
        ('put', 'r1', {'name': 'x', 'type': 'CNAME', 'content': 'rotate.aprs2.net', 'comment': 'aprs2-dynamic', 'ttl': 300}),
    ]

    cloudflare.api.records[0]['ttl'] = 300
    cloudflare.api.calls.clear()
    assert cloudflare.dns_push('x', 'aprs.is', 'x.aprs.is', cname='rotate.aprs2.net', ttl=300) is True
    assert cloudflare.api.calls == []


def test_cf_ttl_update_failure_is_reported(cloudflare):
    cloudflare.api.records = [{'id': 'r1', 'name': 'rot.aprs.is', 'type': 'A', 'content': '1.1.1.1', 'ttl': 1}]
    cloudflare.api.fail = {'put'}
    assert cloudflare.dns_push('x', 'aprs.is', 'rot.aprs.is', v4_addrs=['1.1.1.1'], ttl=300) is False


def test_driver_passes_dns_ttl_to_cloudflare(driver, fake_bind):
    seen = []
    class CF:
        def dns_push(self, logid, zone, fqdn, v4_addrs=[], v6_addrs=[], cname=None, txt=None, ttl=None):
            seen.append(ttl)
            return True
    driver.dns_cloudflare = CF()
    driver.dns_push('x', 'rotate.aprs2.net', ['5.6.7.8'])
    driver.dns_push('x', 'host.aprs2.net', cname='rotate.aprs2.net')
    assert seen == [600, 600]


def test_cf_unknown_zone_is_a_failure(cloudflare):
    assert cloudflare.dns_push('x', 'nope.example', 'a.nope.example', v4_addrs=['1.1.1.1']) is False
    assert cloudflare.api.calls == []


# ---- other BIND failures ----

@pytest.mark.parametrize('exc', [
    dns.tsig.PeerBadKey(),
    dns.exception.Timeout(),
    RuntimeError("anything else"),
], ids=['bad-key', 'timeout', 'other'])
def test_bind_update_error_is_a_failed_push(driver, fake_bind, exc):
    fake_bind.raise_exc = exc
    assert driver.dns_push('x', 'rotate.aprs2.net', ['1.1.1.1']) is False
    assert 'rotate.aprs2.net' not in driver.dns_update_cache
    assert (driver.dns_push_attempts, driver.dns_push_failures) == (1, 1)


# ---- cloudflare client setup ----

def test_cloudflare_client_gets_a_request_timeout(caplog):
    """
    With the cloudflare client which is installed: the client must still
    take a session from us, which is what gives the API requests a timeout.
    """
    import logging
    import aprs2_cloudflare
    with caplog.at_level(logging.DEBUG):
        cf = aprs2_cloudflare.aprs2cf(logging.getLogger('test-cloudflare'), 'very-secret-token', ['aprs2.net'])
    assert isinstance(cf.cf._base.network.session, aprs2_cloudflare.TimeoutSession)
    assert cf.zones == ['aprs2.net']
    assert sorted(cf.zone_ids) == ['aprs.is', 'aprs2.net']
    # the token is not logged
    assert 'very-secret-token' not in caplog.text


@pytest.mark.parametrize('client', [
    types.SimpleNamespace(),
    types.SimpleNamespace(_base=types.SimpleNamespace()),
    types.SimpleNamespace(_base=types.SimpleNamespace(network=types.SimpleNamespace())),
    # a client which has already made itself a session
    types.SimpleNamespace(_base=types.SimpleNamespace(network=types.SimpleNamespace(session=object()))),
], ids=['no-base', 'no-network', 'no-session-attribute', 'has-session'])
def test_unsupported_cloudflare_client_is_refused(monkeypatch, client):
    import logging
    import aprs2_cloudflare
    monkeypatch.setattr(aprs2_cloudflare.CloudFlare, 'CloudFlare', lambda token: client)
    with pytest.raises(RuntimeError, match='request timeout'):
        aprs2_cloudflare.aprs2cf(logging.getLogger('test-cloudflare'), 'token', [])


@pytest.mark.parametrize('given, expect', [
    ({}, (10, 20)),
    ({'timeout': None}, (10, 20)),
    ({'timeout': 5}, 5),
])
def test_timeout_session_applies_the_default_timeout(monkeypatch, given, expect):
    import requests
    import aprs2_cloudflare
    seen = []
    def request(self, method, url, **kwargs):
        seen.append((method, url, kwargs))
        return 'response'
    monkeypatch.setattr(requests.Session, 'request', request)
    assert aprs2_cloudflare.TimeoutSession().request('GET', 'https://api.example.com/', **given) == 'response'
    assert seen == [('GET', 'https://api.example.com/', {'timeout': expect})]


def test_cloudflare_cname_with_addresses_is_refused(cloudflare):
    with pytest.raises(ValueError):
        cloudflare.dns_push('x', 'aprs2.net', 'rotate.aprs2.net', v4_addrs=['1.1.1.1'], cname='other.aprs2.net')
    assert cloudflare.api.calls == []


def test_cloudflare_name_outside_the_zone_is_a_failure(cloudflare, caplog):
    assert cloudflare.dns_push('x', 'aprs2.net', 'rotate.example.org', v4_addrs=['1.1.1.1']) is False
    assert 'FQDN rotate.example.org does not end with zone .aprs2.net' in caplog.text
    # nothing is done to the name which cutting the zone off would leave
    assert cloudflare.api.calls == []


# ---- cloudflare as the only backend ----

class RecordingCloudflare:
    def __init__(self):
        self.pushes = []

    def dns_push(self, logid, zone, fqdn, v4_addrs=[], v6_addrs=[], cname=None, txt=None, ttl=None):
        self.pushes.append((zone, fqdn, v4_addrs, v6_addrs, cname, txt, ttl))
        return True


def test_cloudflare_without_bind(driver, fake_bind):
    driver.dns_master = ''
    driver.dns_keyring = None
    driver.dns_cloudflare = cf = RecordingCloudflare()
    assert driver.dns_push('x', 'rotate.aprs2.net', ['1.1.1.2', '1.1.1.1'], ['2001:db8::1']) is True
    assert driver.dns_push('x', 'euro.aprs2.net', cname='rotate.aprs2.net') is True
    assert driver.dns_push_txt(HEARTBEAT, 'v') is True
    assert fake_bind.sent == []
    assert cf.pushes == [
        ('aprs2.net', 'rotate.aprs2.net', ['1.1.1.1', '1.1.1.2'], ['2001:db8::1'], None, None, 600),
        ('aprs2.net', 'euro.aprs2.net', [], [], 'rotate.aprs2.net', None, 600),
        ('aprs2.net', HEARTBEAT, [], [], None, 'v', 60),
    ]

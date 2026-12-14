"""
Tests for the DNS driver's rotates: which servers are eligible for a
rotate, which of them are picked, the rotates derived from the master
rotate, and a whole DNS update round against the BIND backend.
"""

import pytest

MASTER = 'rotate.aprs2.net'
EURO = 'euro.aprs2.net'
FULLFEED = 'full-feed.aprs2.net'
IS2 = 'is2.aprs2.net'
FULLFEED_IS2 = 'full-feed-is2.aprs2.net'


def server(n, **kw):
    """Server number n: T2S<n>, with addresses ending in n."""
    d = {
        'id': 'T2S%d' % n, 'host': 's%d' % n, 'domain': 'aprs2.net',
        'ipv4': '10.0.0.%d' % n, 'ipv6': '2001:db8::%d' % n,
        'member': [MASTER],
    }
    d.update(kw)
    return d


def status(score=100, status='ok', **kw):
    """A merged status; keyword arguments other than the verdicts go in props."""
    top = {k: kw.pop(k) for k in list(kw) if k.endswith('_status') or k == 'fullfeed_score'}
    props = {'submit-http-8080-ipv4': True, 'worst_load': 10, 'clients': 10, 'rate_bytes_in': 1, 'rate_bytes_out': 2}
    props.update(kw)
    d = {'status': status, 'score': score, 'props': props}
    d.update(top)
    return d


def network(driver, count, rotates=None, **status_kw):
    """Set up servers 1..count, all OK and scored 100, 200, ..."""
    servers = {'T2S%d' % n: server(n) for n in range(1, count + 1)}
    merged = {'T2S%d' % n: status(score=n * 100, **status_kw) for n in range(1, count + 1)}
    driver.red.servers = servers
    driver.red.rotates = rotates if rotates != None else {MASTER: {'members': list(servers)}}
    return servers, merged


def ids(*numbers):
    return ['T2S%d' % n for n in numbers]


def v4(*numbers):
    return ' '.join(sorted('10.0.0.%d' % n for n in numbers))


def v6(*numbers):
    return ' '.join(sorted('2001:db8::%d' % n for n in numbers))


def addrs(v4_numbers, v6_numbers=None):
    """The update cache entry of a name with the addresses of these servers."""
    return v4(*v4_numbers) + ' ' + v6(*(v4_numbers if v6_numbers == None else v6_numbers))


# ---- eligibility ----

def test_rotate_eligible(full_driver):
    servers = {
        'T2S1': server(1),
        'T2S2': server(2, ipv6=None),
        'T2S3': server(3, ipv4=None),
        'T2DEL': server(10, deleted=True),
        'T2OOS': server(11, out_of_service=True),
        'T2FAIL': server(12),
        'T2NOSCORE': server(13),
        'T2NOSTATUS': server(14),
        'T2LOAD': server(15),
        'T2LOADOK': server(16),
    }
    merged = {
        'T2S1': status(), 'T2S2': status(), 'T2S3': status(),
        'T2DEL': status(), 'T2OOS': status(),
        'T2FAIL': status(status='fail'),
        'T2NOSCORE': status(score=None),
        'T2LOAD': status(worst_load=81),
        'T2LOADOK': status(worst_load=80),
    }
    members = list(servers) + ['T2UNKNOWN']
    not_deleted, ok, ok_v4, ok_v6 = full_driver.rotate_eligible(EURO, members, merged, servers)
    assert not_deleted == ['T2S1', 'T2S2', 'T2S3', 'T2OOS', 'T2FAIL', 'T2NOSCORE', 'T2NOSTATUS', 'T2LOAD', 'T2LOADOK']
    assert ok == ['T2S1', 'T2S2', 'T2S3', 'T2LOADOK']
    assert ok_v4 == ['T2S1', 'T2S2', 'T2LOADOK']
    assert ok_v6 == ['T2S1', 'T2S3', 'T2LOADOK']


def test_load_is_assumed_high_when_not_known(full_driver):
    merged = {'T2S1': status()}
    del merged['T2S1']['props']['worst_load']
    assert full_driver.rotate_eligible(EURO, ['T2S1'], merged, {'T2S1': server(1)})[1] == []


def test_master_rotate_needs_http_submit(full_driver):
    servers = {'T2S1': server(1), 'T2S2': server(2)}
    merged = {'T2S1': status(), 'T2S2': status(**{'submit-http-8080-ipv4': False})}
    for domain, expect in ((MASTER, ['T2S1']), (EURO, ['T2S1', 'T2S2'])):
        not_deleted, ok, ok_v4, ok_v6 = full_driver.rotate_eligible(domain, list(servers), merged, servers)
        assert ok == ['T2S1', 'T2S2']
        assert ok_v4 == expect
        assert ok_v6 == expect


# ---- picking the members ----

@pytest.mark.parametrize('count, expect_v4, expect_v6', [
    (1, 1, 1),
    (2, 2, 2),
    # at least 2, even if 55 % is less
    (3, 2, 2),
    (4, 2, 2),
    (5, 3, 3),
    # at most 3 IPv6 addresses
    (10, 6, 3),
    (14, 8, 3),
    # at most 8 IPv4 addresses
    (20, 8, 3),
])
def test_rotate_size(full_driver, count, expect_v4, expect_v6):
    servers, merged = network(full_driver, count)
    # the best scores, whatever order the members are listed in
    members = list(reversed(list(servers)))
    participating = {}
    assert full_driver.push_rotate(EURO, members, members, 'score', MASTER, merged, servers, participating) is True
    assert full_driver.dns_update_cache == {
        EURO: addrs(range(1, expect_v4 + 1), range(1, expect_v6 + 1)),
    }
    assert participating == {i: {EURO: 1} for i in ids(*range(1, expect_v4 + 1))}


def test_rotate_addresses_are_pushed_to_bind(full_driver, fake_bind):
    import dns.rdatatype
    servers, merged = network(full_driver, 2)
    full_driver.push_rotate(EURO, ids(1, 2), ids(2), 'score', MASTER, merged, servers, {})
    assert len(fake_bind.sent) == 1
    def pushed(rdtype):
        return sorted((str(r.name), r.ttl, str(x)) for r in fake_bind.rrsets(rdtype) for x in r)
    assert pushed(dns.rdatatype.A) == [(EURO + '.', 600, '10.0.0.1'), (EURO + '.', 600, '10.0.0.2')]
    assert pushed(dns.rdatatype.AAAA) == [(EURO + '.', 600, '2001:db8::2')]


def test_rotate_is_ordered_by_the_given_score(full_driver):
    servers, merged = network(full_driver, 4)
    for n in range(1, 5):
        merged['T2S%d' % n]['fullfeed_score'] = 1000 - n
    members = ids(1, 2, 3, 4)
    full_driver.push_rotate(FULLFEED, members, members, 'fullfeed_score', None, merged, servers, {})
    assert full_driver.dns_update_cache == {FULLFEED: addrs([3, 4])}


def test_participation_is_collected_over_rotates(full_driver):
    servers, merged = network(full_driver, 3)
    participating = {}
    full_driver.push_rotate(MASTER, ids(1, 2), ids(3), 'score', None, merged, servers, participating)
    full_driver.push_rotate(EURO, ids(1), [], 'score', MASTER, merged, servers, participating)
    assert participating == {
        'T2S1': {MASTER: 1, EURO: 1},
        'T2S2': {MASTER: 1},
        'T2S3': {MASTER: 1},
    }


def test_empty_rotate_is_pointed_to_the_fallback(full_driver):
    servers, merged = network(full_driver, 2)
    participating = {}
    assert full_driver.push_rotate(EURO, [], [], 'score', MASTER, merged, servers, participating) is False
    assert full_driver.dns_update_cache == {EURO: 'CNAME ' + MASTER}
    assert participating == {}


def test_rotate_without_ipv4_servers_is_empty(full_driver):
    servers, merged = network(full_driver, 2)
    assert full_driver.push_rotate(EURO, [], ids(1, 2), 'score', MASTER, merged, servers, {}) is False
    assert full_driver.dns_update_cache == {EURO: 'CNAME ' + MASTER}


def test_empty_rotate_without_a_fallback_is_left_alone(full_driver, fake_bind):
    servers, merged = network(full_driver, 2)
    assert full_driver.push_rotate(MASTER, [], [], 'score', None, merged, servers, {}) is False
    assert fake_bind.sent == []
    assert full_driver.dns_update_cache == {}


# ---- a single rotate ----

def test_update_rotate(full_driver):
    servers, merged = network(full_driver, 4)
    merged['T2S4']['status'] = 'fail'
    servers['T2S5'] = server(5, deleted=True)
    participating = {}
    full_driver.update_dns_rotate(EURO, {'members': ids(1, 2, 3, 4, 5)}, merged, servers, participating)
    assert full_driver.dns_update_cache == {EURO: addrs([1, 2])}
    assert sorted(participating) == ids(1, 2)
    # statistics cover all the working members, not only those picked
    assert full_driver.red.rotate_stats == {EURO: {
        'clients': 30, 'servers_ok': 3, 'servers': 4, 'rate_bytes_in': 3, 'rate_bytes_out': 6,
    }}


def test_failed_regional_rotate_falls_back_to_the_master_rotate(full_driver):
    servers, merged = network(full_driver, 2, status='fail')
    full_driver.update_dns_rotate(EURO, {'members': ids(1, 2)}, merged, servers, {})
    assert full_driver.dns_update_cache == {EURO: 'CNAME ' + MASTER}
    assert full_driver.red.rotate_stats == {}


def test_failed_master_rotate_is_left_alone(full_driver, fake_bind):
    servers, merged = network(full_driver, 2, status='fail')
    full_driver.update_dns_rotate(MASTER, {'members': ids(1, 2)}, merged, servers, {})
    assert fake_bind.sent == []
    assert full_driver.red.rotate_stats == {}


# ---- derived rotates ----

FF = dict(fullfeed_status='ok', fullfeed_score=100, fullfeed_clients_max=500, fullfeed_load=10, fullfeed_clients=7)


@pytest.mark.parametrize('change, expect', [
    ({}, True),
    ({'fullfeed_status': 'fail'}, False),
    ({'fullfeed_score': None}, False),
    # the port has to take at least fullfeed_min_clients clients
    ({'fullfeed_clients_max': 199}, False),
    ({'fullfeed_clients_max': 200}, True),
    ({'fullfeed_clients_max': None}, False),
    ({'fullfeed_load': 80}, True),
    ({'fullfeed_load': 81}, False),
    # unknown load is taken as a full port
    ({'fullfeed_load': None}, False),
])
def test_fullfeed_ok(full_driver, change, expect):
    kw = dict(FF)
    for k, v in change.items():
        if v == None and k != 'fullfeed_score':
            del kw[k]
        else:
            kw[k] = v
    assert full_driver.fullfeed_ok('T2S1', {'T2S1': status(**kw)}) is expect


def test_is2_ok(full_driver):
    assert full_driver.is2_ok('T2S1', {'T2S1': status(is2_status='ok')}) is True
    assert full_driver.is2_ok('T2S1', {'T2S1': status(is2_status='fail')}) is False
    assert full_driver.is2_ok('T2S1', {'T2S1': status()}) is False


@pytest.mark.parametrize('kw, expect', [
    (dict(FF, fullfeed_is2_status='ok'), True),
    (dict(FF, fullfeed_is2_status='fail'), False),
    (dict(FF), False),
    # has to be good for the full feed rotate, too
    (dict(FF, fullfeed_is2_status='ok', fullfeed_load=90), False),
    (dict(FF, fullfeed_is2_status='ok', fullfeed_status='fail'), False),
])
def test_fullfeed_is2_ok(full_driver, kw, expect):
    assert full_driver.fullfeed_is2_ok('T2S1', {'T2S1': status(**kw)}) is expect


def test_fullfeed_rotate(full_driver):
    servers, merged = network(full_driver, 6)
    # 1: the best full feed score but fails the master rotate's HTTP submit check
    merged['T2S1'].update(FF, fullfeed_score=1)
    merged['T2S1']['props']['submit-http-8080-ipv4'] = False
    # 2..5: full feed servers, the best full feed scores on the worst main scores
    for n in (2, 3, 4, 5):
        merged['T2S%d' % n].update(fullfeed_status='ok', fullfeed_score=1000 - n)
        merged['T2S%d' % n]['props'].update(fullfeed_clients_max=500, fullfeed_load=10, fullfeed_clients=n)
    # 5 has no IPv6 address
    servers['T2S5']['ipv6'] = None
    # 6: no full feed port

    participating = {}
    full_driver.update_dns_derived(FULLFEED, 'full feed', full_driver.fullfeed_ok, 'fullfeed_score', 'fullfeed_clients',
        full_driver.red.rotates, merged, servers, participating)
    # 55 % of the four on IPv4, and of the three on IPv6
    assert full_driver.dns_update_cache == {FULLFEED: addrs([5, 4], [4, 3])}
    assert participating == {i: {FULLFEED: 1} for i in ids(3, 4, 5)}
    # the full feed clients of the eligible servers, out of the master rotate's working servers
    assert full_driver.red.rotate_stats == {FULLFEED: {
        'clients': 2 + 3 + 4 + 5, 'servers_ok': 4, 'servers': 5, 'rate_bytes_in': 4, 'rate_bytes_out': 8,
    }}


def test_derived_rotate_without_eligible_servers_is_left_alone(full_driver, fake_bind):
    servers, merged = network(full_driver, 3)
    full_driver.update_dns_derived(IS2, 'IS2', full_driver.is2_ok, 'score', 'clients',
        full_driver.red.rotates, merged, servers, {})
    # no fallback: other servers may not have the service
    assert fake_bind.sent == []
    assert full_driver.red.rotate_stats == {}


def test_derived_rotate_needs_the_master_rotate(full_driver, fake_bind, caplog):
    servers, merged = network(full_driver, 3, rotates={EURO: {'members': ids(1, 2, 3)}}, is2_status='ok')
    full_driver.update_dns_derived(IS2, 'IS2', full_driver.is2_ok, 'score', 'clients',
        full_driver.red.rotates, merged, servers, {})
    assert fake_bind.sent == []
    assert 'Master rotate rotate.aprs2.net not configured' in caplog.text


# ---- statistics ----

def test_total_stats(full_driver):
    servers, merged = network(full_driver, 3)
    servers['T2S2']['out_of_service'] = True
    servers['T2S4'] = server(4, deleted=True)
    servers['T2S5'] = server(5)
    servers['T2S6'] = server(6)
    merged['T2S5'] = status(status='fail')
    merged['T2S6'] = status(score=None)
    # high load keeps a server out of the rotates, but it is working
    merged['T2S3']['props']['worst_load'] = 99
    full_driver.update_total_stats(servers, merged)
    assert full_driver.red.rotate_stats == {'total': {
        'clients': 20, 'servers_ok': 2, 'servers': 5, 'rate_bytes_in': 2, 'rate_bytes_out': 4,
    }}


def test_stats_of_servers_without_props(full_driver):
    full_driver.store_rotate_stats(EURO, ['T2S1'], ['T2S1', 'T2S2'], {'T2S1': {'status': 'ok'}})
    assert full_driver.red.rotate_stats == {EURO: {
        'clients': 0, 'servers_ok': 1, 'servers': 2, 'rate_bytes_in': 0, 'rate_bytes_out': 0,
    }}


# ---- the whole update ----

def whole_network(driver):
    servers, merged = network(driver, 6, rotates={
        MASTER: {'members': ids(1, 2, 3, 4, 5, 6)},
        EURO: {'members': ids(1, 2, 3)},
        'asia.aprs2.net': {'members': ids(6)},
        # an unmanaged rotate, and a derived one the portal knows too
        'hubs.aprs2.net': {'members': ids(1, 2)},
        FULLFEED: {'members': ids(6)},
    })
    for n in (1, 2, 3):
        merged['T2S%d' % n].update(FF, is2_status='ok')
        merged['T2S%d' % n]['props'].update(FF)
    merged['T2S1']['fullfeed_is2_status'] = 'ok'
    merged['T2S6']['status'] = 'fail'
    return servers, merged


def test_update_dns(full_driver, fake_bind):
    servers, merged = whole_network(full_driver)
    full_driver.update_dns(servers, merged)

    assert full_driver.dns_update_cache == {
        # 5 working servers: the best 3
        MASTER: addrs([1, 2, 3]),
        EURO: addrs([1, 2]),
        'asia.aprs2.net': 'CNAME ' + MASTER,
        FULLFEED: addrs([1, 2]),
        IS2: addrs([1, 2]),
        FULLFEED_IS2: addrs([1]),
        's1.aprs2.net': addrs([1]),
        's2.aprs2.net': addrs([2]),
        's3.aprs2.net': addrs([3]),
        's4.aprs2.net': addrs([4]),
        's5.aprs2.net': addrs([5]),
        's6.aprs2.net': 'CNAME ' + MASTER,
    }
    assert len(fake_bind.sent) == 12
    assert (full_driver.dns_push_attempts, full_driver.dns_push_failures) == (12, 0)

    assert full_driver.red.rotate_status == {
        'T2S1': {MASTER: 1, EURO: 1, FULLFEED: 1, IS2: 1, FULLFEED_IS2: 1},
        'T2S2': {MASTER: 1, EURO: 1, FULLFEED: 1, IS2: 1},
        'T2S3': {MASTER: 1},
    }
    assert {d: (s['servers_ok'], s['servers']) for d, s in full_driver.red.rotate_stats.items()} == {
        MASTER: (5, 6),
        EURO: (3, 3),
        FULLFEED: (3, 5),
        IS2: (3, 5),
        FULLFEED_IS2: (1, 5),
        'total': (5, 6),
    }

    # nothing changed: nothing is pushed on the next round
    full_driver.update_dns(servers, merged)
    assert len(fake_bind.sent) == 12


def test_update_dns_pushes_only_what_changed(full_driver, fake_bind):
    servers, merged = whole_network(full_driver)
    full_driver.update_dns(servers, merged)
    del fake_bind.sent[:]

    merged['T2S2']['status'] = 'fail'
    full_driver.update_dns(servers, merged)
    assert [str(u.update[0].name) for u in fake_bind.sent] == [
        MASTER + '.', EURO + '.', FULLFEED + '.', IS2 + '.', 's2.aprs2.net.',
    ]
    assert full_driver.dns_update_cache[MASTER] == addrs([1, 3])
    assert full_driver.dns_update_cache[EURO] == addrs([1, 3])
    assert full_driver.dns_update_cache['s2.aprs2.net'] == 'CNAME ' + MASTER


def test_derived_rotates_can_be_disabled(full_driver):
    full_driver.fullfeed_rotate = full_driver.is2_rotate = full_driver.fullfeed_is2_rotate = ''
    full_driver.derived_rotates = []
    servers, merged = whole_network(full_driver)
    full_driver.update_dns(servers, merged)
    cache = full_driver.dns_update_cache
    assert IS2 not in cache and FULLFEED_IS2 not in cache
    # a rotate of that name in the portal config is then an ordinary one
    assert cache[FULLFEED] == 'CNAME ' + MASTER
    assert sorted(full_driver.red.rotate_stats) == sorted([MASTER, EURO, 'total'])


def test_update_dns_without_dns_zones(full_driver, fake_bind):
    # no DNS backend: the status and statistics are still stored for the web UI
    full_driver.dns_zones = []
    servers, merged = whole_network(full_driver)
    full_driver.update_dns(servers, merged)
    assert fake_bind.sent == []
    assert full_driver.dns_update_cache == {}
    assert sorted(full_driver.red.rotate_status) == ids(1, 2, 3)
    assert 'total' in full_driver.red.rotate_stats


def test_whole_round(full_driver, fake_bind, driver_module, monkeypatch):
    """poll(): from the pollers' JSON to DNS updates and stored status."""
    import json, time, types
    servers, merged = whole_network(full_driver)
    full_driver.pollers = ['http://poll1.example.com/']
    body = {'result': 'full', 'servers': [
        {'config': {'id': i}, 'status': {'status': m['status'], 'last_test': time.time() - 5,
            'props': dict(m['props'], score=m['score'])}}
        for i, m in merged.items()
    ]}
    monkeypatch.setattr(driver_module.requests, 'get',
        lambda url, headers=None, timeout=None: types.SimpleNamespace(status_code=200, content=json.dumps(body).encode()))

    full_driver.poll()
    assert full_driver.dns_update_cache[MASTER] == addrs([1, 2, 3])
    assert full_driver.dns_update_cache['s6.aprs2.net'] == 'CNAME ' + MASTER
    assert full_driver.red.status['T2S1']['status'] == 'ok'
    assert full_driver.red.status['T2S6']['status'] == 'fail'
    assert full_driver.red.messages == [{'reload': 'full'}]

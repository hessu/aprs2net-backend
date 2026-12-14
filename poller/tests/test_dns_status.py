"""
Tests for the DNS driver's poller status handling: fetching the full
status from the pollers, refusing status sets which look broken, and
merging the results of several pollers into a verdict for each server.
"""

import json
import math
import time
import types

import pytest

SITE1 = 'poll1.example.com'
SITE2 = 'poll2.example.com'
SITE3 = 'poll3.example.com'


def polled(id, status='ok', age=10, **props):
    """A server as a poller reports it in its full status."""
    return {
        'config': {'id': id},
        'status': {'status': status, 'last_test': time.time() - age, 'props': props},
    }


def full(servers, result='full'):
    return {'result': result, 'servers': servers}


class FakePollers:
    """Stands in for requests.get: answers by URL, or raises."""
    def __init__(self, driver_module, monkeypatch):
        self.answers = {}
        self.calls = []
        monkeypatch.setattr(driver_module.requests, 'get', self)

    def answer(self, url, body, status_code=200):
        if not isinstance(body, (bytes, Exception)):
            body = json.dumps(body).encode()
        self.answers[url] = (status_code, body)

    def __call__(self, url, headers=None, timeout=None):
        self.calls.append((url, headers, timeout))
        status_code, body = self.answers[url]
        if isinstance(body, Exception):
            raise body
        return types.SimpleNamespace(status_code=status_code, content=body)


@pytest.fixture
def pollers(driver_module, monkeypatch):
    return FakePollers(driver_module, monkeypatch)


GOOD = [polled('T2A'), polled('T2B'), polled('T2C', status='fail')]


# ---- fetching ----

def test_fetch_full_status(full_driver, pollers):
    pollers.answer('http://poll1.example.com/api/full', full(GOOD))
    pollers.answer('http://poll2.example.com/api/full', full([polled('T2A'), polled('T2B'), polled('T2D')], result='ok'))
    status_set = full_driver.fetch_full_status()

    assert pollers.calls == [
        ('http://poll1.example.com/api/full', full_driver.rhead, 10.0),
        ('http://poll2.example.com/api/full', full_driver.rhead, 10.0),
    ]
    # per server, the status each poller gave it
    assert {id: sorted(sites) for id, sites in status_set.items()} == {
        'T2A': [SITE1, SITE2],
        'T2B': [SITE1, SITE2],
        'T2C': [SITE1],
        'T2D': [SITE2],
    }
    assert status_set['T2C'][SITE1]['status'] == 'fail'
    assert status_set['T2A'][SITE1] == GOOD[0]['status']


@pytest.mark.parametrize('status_code, body', [
    (200, IOError("connection refused")),
    (500, full(GOOD)),
    (200, b'<html>not json</html>'),
    (200, {'result': 'fail', 'servers': GOOD}),
], ids=['connection-error', 'http-500', 'bad-json', 'bad-result'])
def test_broken_poller_is_skipped(full_driver, pollers, status_code, body):
    pollers.answer('http://poll1.example.com/api/full', body, status_code)
    pollers.answer('http://poll2.example.com/api/full', full(GOOD))
    status_set = full_driver.fetch_full_status()
    # the other poller's results are still used
    assert sorted(status_set) == ['T2A', 'T2B', 'T2C']
    assert all(list(sites) == [SITE2] for sites in status_set.values())


@pytest.mark.parametrize('body', [
    [full(GOOD)],
    None,
    'full',
    42,
], ids=['list', 'null', 'string', 'number'])
def test_poller_returning_json_of_wrong_shape_is_skipped(full_driver, pollers, body):
    pollers.answer('http://poll1.example.com/api/full', body)
    pollers.answer('http://poll2.example.com/api/full', full(GOOD))
    status_set = full_driver.fetch_full_status()
    assert sorted(status_set) == ['T2A', 'T2B', 'T2C']
    assert all(list(sites) == [SITE2] for sites in status_set.values())


def test_poller_whose_status_crashes_the_checks_is_left_out_whole(full_driver, pollers, monkeypatch):
    pollers.answer('http://poll1.example.com/api/full', full(GOOD))
    pollers.answer('http://poll2.example.com/api/full', full(GOOD))
    add = full_driver.add_returned_server
    def crashing_add(siteid, s, status_set):
        # the first poller's set breaks after its first server went in
        if siteid == SITE1 and s['config']['id'] == 'T2B':
            raise RuntimeError("boom")
        add(siteid, s, status_set)
    monkeypatch.setattr(full_driver, 'add_returned_server', crashing_add)
    status_set = full_driver.fetch_full_status()
    assert sorted(status_set) == ['T2A', 'T2B', 'T2C']
    assert all(list(sites) == [SITE2] for sites in status_set.values())


def test_no_pollers_reachable(full_driver, pollers):
    pollers.answer('http://poll1.example.com/api/full', IOError("down"))
    pollers.answer('http://poll2.example.com/api/full', IOError("down"))
    assert full_driver.fetch_full_status() == {}


# ---- sanity checks of a returned status set ----

@pytest.mark.parametrize('j', [
    {'servers': GOOD},
    {'result': 'error', 'servers': GOOD},
    {'result': 'full'},
    {'result': 'full', 'servers': []},
    {'result': 'full', 'servers': {'T2A': GOOD[0]}},
    # fewer than min_polled_servers
    full(GOOD[:2]),
    # less than min_polled_ok_pct of the servers are OK: the poller is in trouble
    full([polled('T2A'), polled('T2B', status='fail'), polled('T2C', status='fail')]),
    full([polled('T2A'), {'config': {'id': 'T2B'}}, {'config': {'id': 'T2C'}, 'status': {}}]),
], ids=['no-result', 'bad-result', 'no-servers', 'empty-servers', 'servers-not-list', 'too-few', 'too-few-ok', 'too-few-with-status'])
def test_bad_status_set_is_discarded(full_driver, j):
    status_set = {}
    full_driver.check_returned_status(SITE1, j, status_set)
    assert status_set == {}


@pytest.mark.parametrize('ok, accepted', [(5, False), (6, True)])
def test_ok_percentage_limit(full_driver, ok, accepted):
    # 5/10 is under the 55 % limit, 6/10 is over it
    servers = [polled('T2%d' % i, status='ok' if i < ok else 'fail') for i in range(10)]
    status_set = {}
    full_driver.check_returned_status(SITE1, full(servers), status_set)
    assert len(status_set) == (10 if accepted else 0)


def test_unusable_servers_in_a_good_set_are_left_out(full_driver):
    servers = GOOD + [
        polled('T2OK'),
        {'config': {'id': 'T2NOSTATUS'}},
        {'status': {'status': 'ok', 'last_test': time.time()}},
        {'config': {}, 'status': {'status': 'ok', 'last_test': time.time()}},
        {'config': {'id': 'T2NOTEST'}, 'status': {'status': 'ok'}},
        # a test result older than max_test_result_age says nothing of the present
        polled('T2OLD', age=661),
        polled('T2RECENT', age=650),
        # valid JSON of the wrong shape, which would break the merging
        'T2STRING',
        None,
        {'config': 'T2CFGSTR', 'status': {'status': 'ok', 'last_test': time.time()}},
        {'config': {'id': 'T2STATSTR'}, 'status': 'ok'},
        {'config': {'id': 'T2TESTSTR'}, 'status': {'status': 'ok', 'last_test': 'now'}},
        {'config': {'id': 'T2PROPS'}, 'status': {'status': 'ok', 'last_test': time.time(), 'props': [1]}},
        polled('T2SCORE', score='12.5'),
        polled('T2FFSCORE', fullfeed_score='12.5'),
        polled('T2SCOREBASE', score=12.5, scorebase=[1, 2]),
        {'config': {'id': 'T2ERRORS'}, 'status': {'status': 'fail', 'last_test': time.time(), 'errors': 'broken'}},
        {'config': {'id': 'T2ERRPAIR'}, 'status': {'status': 'fail', 'last_test': time.time(), 'errors': [['a', 'b', 'c']]}},
        # props may be null, and the errors a list of pairs
        {'config': {'id': 'T2NULLPROPS'}, 'status': {'status': 'fail', 'last_test': time.time(),
            'props': None, 'errors': [['crash', 'Poller crashed']]}},
    ]
    status_set = {}
    full_driver.check_returned_status(SITE1, full(servers), status_set)
    assert sorted(status_set) == ['T2A', 'T2B', 'T2C', 'T2NULLPROPS', 'T2OK', 'T2RECENT']


# ---- merging ----

def stat(status='ok', last_test=1000, errors=None, **props):
    d = {'status': status, 'last_test': last_test, 'props': props}
    if errors is not None:
        d['errors'] = errors
    return d


def merge_one(driver, sites, server=None):
    """Merge the given per-poller statuses of a single server T2X."""
    servers = {'T2X': server} if server else {}
    merged = driver.merge_status(servers, {'T2X': sites})
    assert list(merged) == ['T2X']
    # the merged status is stored, too
    assert driver.red.status['T2X'] is merged['T2X']
    return merged['T2X']


@pytest.mark.parametrize('statuses, expect, count', [
    (['ok'], 'ok', '1/1'),
    (['fail'], 'fail', '0/1'),
    (['ok', 'fail'], 'ok', '1/2'),
    (['ok', 'fail', 'fail'], 'fail', '1/3'),
    (['ok', 'ok', 'fail'], 'ok', '2/3'),
    (['fail', 'fail', 'fail'], 'fail', '0/3'),
])
def test_merged_status_is_a_majority_vote(full_driver, statuses, expect, count):
    sites = {'site%d' % i: stat(s) for i, s in enumerate(statuses)}
    m = merge_one(full_driver, sites)
    assert m['status'] == expect
    assert m['c'] == count
    assert m['c_ok'] == statuses.count('ok')
    assert m['c_res'] == len(statuses)


def test_status_without_a_status_field_is_a_failure(full_driver):
    m = merge_one(full_driver, {SITE1: {'last_test': 1000}})
    assert m['status'] == 'fail'
    assert m['props'] == {}


def test_score_is_the_mean_and_props_come_from_the_latest_result(full_driver):
    m = merge_one(full_driver, {
        SITE1: stat(last_test=1000, score=100, clients=10, scorebase={'load': [60, 'x'], 'rate': [40, 'y']}),
        SITE2: stat(last_test=1010, score=200, clients=20, scorebase={'load': [200, 'z']}),
    })
    assert m['score'] == 150
    assert m['last_test'] == 1010
    assert m['props']['clients'] == 20
    # the merged score replaces the latest poller's own in the props
    assert m['props']['score'] == 150
    assert m['merged_scorebase'] == {
        SITE1: {'load': [60, 'x'], 'rate': [40, 'y']},
        SITE2: {'load': [200, 'z']},
    }
    assert m['merged_score_keys'] == ['load', 'rate']


def test_no_score_without_scored_results(full_driver):
    m = merge_one(full_driver, {SITE1: stat('fail'), SITE2: stat('fail')})
    assert 'score' not in m
    assert 'merged_scorebase' not in m
    assert m['errors'] == []


def test_errors_of_all_pollers_are_merged(full_driver):
    m = merge_one(full_driver, {
        SITE1: stat('fail', errors=[['connect', 'refused'], ['http', 'timeout at 1']]),
        SITE2: stat('fail', errors=[['http', 'timeout at 2']]),
    })
    assert sorted(m['errors']) == [['connect', 'refused'], ['http', 'timeout at 2']]


# -- state kept from the previous round --

def test_last_change_of_a_new_server(full_driver):
    assert merge_one(full_driver, {SITE1: stat(last_test=1000)})['last_change'] == 1000


@pytest.mark.parametrize('prev, expect', [
    ({'status': 'ok', 'last_change': 500}, 500),
    ({'status': 'fail', 'last_change': 500}, 1000),
    ({'status': 'ok'}, 1000),
], ids=['unchanged', 'changed', 'no-previous-change'])
def test_last_change(full_driver, prev, expect):
    full_driver.red.prev_status['T2X'] = prev
    assert merge_one(full_driver, {SITE1: stat(last_test=1000)})['last_change'] == expect


def test_availability_is_updated(full_driver):
    full_driver.red.prev_status['T2X'] = {'status': 'ok', 'last_test': 880, 'avail_3': 100.0, 'avail_30': 100.0}
    full_driver.red.avail = (99.99, 99.999)
    m = merge_one(full_driver, {SITE1: stat(last_test=1000)}, server={'id': 'T2X'})
    assert full_driver.red.avail_calls == [('T2X', 120, True)]
    assert (m['avail_3'], m['avail_30']) == (99.99, 99.999)


def test_downtime_is_counted_as_unavailable(full_driver):
    full_driver.red.prev_status['T2X'] = {'status': 'ok', 'last_test': 880}
    merge_one(full_driver, {SITE1: stat('fail', last_test=1000)}, server={'id': 'T2X'})
    assert full_driver.red.avail_calls == [('T2X', 120, False)]


@pytest.mark.parametrize('prev_test, server', [
    # the same test result again, or time going backwards
    (1000, {'id': 'T2X'}),
    (1100, {'id': 'T2X'}),
    # a gap of 3 poll intervals or more: nothing is known of the time between
    (1000 - 360, {'id': 'T2X'}),
    # a server which is out of service is not held to account
    (880, {'id': 'T2X', 'out_of_service': True}),
], ids=['same-test', 'backwards', 'long-gap', 'out-of-service'])
def test_availability_is_kept_as_it_was(full_driver, prev_test, server):
    full_driver.red.prev_status['T2X'] = {'status': 'ok', 'last_test': prev_test, 'avail_3': 99.5, 'avail_30': 99.9}
    m = merge_one(full_driver, {SITE1: stat(last_test=1000)}, server=server)
    assert full_driver.red.avail_calls == []
    assert (m['avail_3'], m['avail_30']) == (99.5, 99.9)


def test_no_availability_for_a_new_server(full_driver):
    m = merge_one(full_driver, {SITE1: stat(last_test=1000, score=100)}, server={'id': 'T2X'})
    assert full_driver.red.avail_calls == []
    assert 'avail_3' not in m
    assert m['score'] == 100


@pytest.mark.parametrize('avail_3, penalty', [
    (100.0, 0),
    (99.98, 0),
    (99.9, math.log(101) * 90),
    # capped
    (99.0, 500),
    (0.0, 500),
])
def test_availability_penalty(full_driver, avail_3, penalty):
    full_driver.red.prev_status['T2X'] = {'status': 'ok', 'last_test': 880}
    full_driver.red.avail = (avail_3, 100.0)
    m = merge_one(full_driver, {SITE1: stat(last_test=1000, score=100, fullfeed=True, fullfeed_score=50,
        scorebase={'load': [100, 'x']})}, server={'id': 'T2X'})
    assert m['score'] == pytest.approx(100 + penalty)
    # the full feed score gets the same penalty
    assert m['fullfeed_score'] == pytest.approx(50 + penalty)
    if penalty:
        assert m['merged_scorebase']['master'] == {'availability': [pytest.approx(penalty), '%.3f %%' % avail_3]}
        assert m['merged_score_keys'] == ['availability', 'load']
    else:
        assert 'master' not in m['merged_scorebase']


def test_penalty_applies_without_a_new_availability_sample(full_driver):
    # out of service: the old availability is kept, and still counts
    full_driver.red.prev_status['T2X'] = {'status': 'ok', 'last_test': 880, 'avail_3': 99.9, 'avail_30': 99.9}
    m = merge_one(full_driver, {SITE1: stat(last_test=1000, score=100)}, server={'id': 'T2X', 'out_of_service': True})
    assert m['score'] == pytest.approx(100 + math.log(101) * 90)


# -- full feed and IS2 --

def ff(score, status='ok', **props):
    return stat(status, score=100, fullfeed=True, fullfeed_score=score, **props)


def test_fullfeed_score_is_the_mean(full_driver):
    m = merge_one(full_driver, {SITE1: ff(100), SITE2: ff(300)})
    assert m['fullfeed_status'] == 'ok'
    assert m['fullfeed_score'] == 200
    assert m['props']['fullfeed_score'] == 200


@pytest.mark.parametrize('sites, expect', [
    ({SITE1: ff(100), SITE2: stat(score=100)}, 'ok'),
    ({SITE1: ff(100), SITE2: stat(score=100), SITE3: stat(score=100)}, 'fail'),
    ({SITE1: ff(100), SITE2: ff(100), SITE3: stat(score=100)}, 'ok'),
    # a full feed port without a score does not count
    ({SITE1: stat(score=100, fullfeed=True)}, 'fail'),
    ({SITE1: stat(score=100, fullfeed=False, fullfeed_score=100)}, 'fail'),
    # the server itself has to be OK
    ({SITE1: ff(100, status='fail')}, 'fail'),
], ids=['1/2', '1/3', '2/3', 'no-score', 'not-fullfeed', 'server-failing'])
def test_fullfeed_needs_a_majority(full_driver, sites, expect):
    m = merge_one(full_driver, sites)
    assert m['fullfeed_status'] == expect
    if expect == 'fail':
        assert 'fullfeed_score' not in m
        # not shown on the web UI either
        assert 'fullfeed_score' not in m['props']


@pytest.mark.parametrize('sites, is2, fullfeed_is2', [
    ({SITE1: ff(100, is2=True, fullfeed_is2=True)}, 'ok', 'ok'),
    ({SITE1: ff(100, is2=True)}, 'ok', 'fail'),
    ({SITE1: ff(100, fullfeed_is2=True)}, 'fail', 'fail'),
    # IS2 full feed needs a working full feed port
    ({SITE1: stat(score=100, is2=True, fullfeed_is2=True)}, 'ok', 'fail'),
    ({SITE1: ff(100, status='fail', is2=True, fullfeed_is2=True)}, 'fail', 'fail'),
    # majorities
    ({SITE1: ff(100, is2=True, fullfeed_is2=True), SITE2: ff(100, is2=True), SITE3: ff(100)}, 'ok', 'fail'),
    ({SITE1: ff(100, is2=True, fullfeed_is2=True), SITE2: ff(100), SITE3: ff(100)}, 'fail', 'fail'),
    ({SITE1: ff(100, is2=True, fullfeed_is2=True), SITE2: ff(100, is2=True, fullfeed_is2=True), SITE3: ff(100)}, 'ok', 'ok'),
], ids=['both', 'is2-only', 'fullfeed-is2-only', 'no-fullfeed', 'server-failing', 'is2-2/3', '1/3', 'both-2/3'])
def test_is2_verdicts(full_driver, sites, is2, fullfeed_is2):
    m = merge_one(full_driver, sites)
    assert m['is2_status'] == is2
    assert m['fullfeed_is2_status'] == fullfeed_is2
    # the merged verdicts replace the latest poller's own in the props
    assert m['props']['is2'] == (is2 == 'ok')
    assert m['props']['fullfeed_is2'] == (fullfeed_is2 == 'ok')


def test_props_of_an_ok_server_come_from_the_latest_ok_result(full_driver, graphite):
    # The latest result is a failed one, from the minority of the pollers:
    # the HTTP status page did not answer, so there is no load or client count.
    m = merge_one(full_driver, {
        SITE1: stat(last_test=1000, score=100, clients=10, worst_load=20),
        SITE2: stat(last_test=1010, score=200, clients=20, worst_load=30, **{'submit-http-8080-ipv4': 0.1}),
        SITE3: stat('fail', last_test=1020, score=1000, ping_loss=0.0),
    }, server={'id': 'T2X'})
    assert m['status'] == 'ok' and m['c'] == '2/3'
    # the time of the latest test is that of the latest result, whatever it was
    assert m['last_test'] == 1020
    assert m['props']['clients'] == 20
    assert m['props']['worst_load'] == 30
    assert m['props']['submit-http-8080-ipv4'] == 0.1
    assert 'ping_loss' not in m['props']
    # the score is still the mean of them all
    assert m['score'] == pytest.approx(1300 / 3)
    assert m['props']['score'] == m['score']
    assert graphite.sent['server.T2X.clients'] == 20
    assert graphite.sent['server.T2X.worst_load'] == 30


def test_props_of_a_failed_server_come_from_the_latest_result(full_driver):
    m = merge_one(full_driver, {
        SITE1: stat(last_test=1020, score=100, clients=10),
        SITE2: stat('fail', last_test=1000, score=1000, clients=20),
        SITE3: stat('fail', last_test=1010, score=1000, clients=30),
    })
    assert m['status'] == 'fail'
    assert m['last_test'] == 1020
    assert m['props']['clients'] == 10


# -- metrics --

def test_metrics_are_sent(full_driver, graphite):
    full_driver.red.prev_status['T2X'] = {'status': 'ok', 'last_test': 880}
    full_driver.red.avail = (100.0, 100.0)
    merge_one(full_driver, {SITE1: ff(50, clients=12, rate_bytes_in=1.5, worst_load=30, fullfeed_clients=3)},
        server={'id': 'T2X'})
    assert graphite.sent == {
        'server.T2X.merged_ok': 1,
        'server.T2X.merged_score': 100,
        'server.T2X.merged_avail_3': 100.0,
        'server.T2X.merged_fullfeed_score': 50,
        'server.T2X.clients': 12,
        'server.T2X.rate_bytes_in': 1.5,
        'server.T2X.worst_load': 30,
        'server.T2X.fullfeed_clients': 3,
    }


def test_metrics_of_a_failing_server(full_driver, graphite):
    merge_one(full_driver, {SITE1: stat('fail')}, server={'id': 'T2X'})
    assert graphite.sent == {'server.T2X.merged_ok': 0}


def test_no_metrics_for_an_unknown_server(full_driver, graphite):
    merge_one(full_driver, {SITE1: stat(score=100)})
    assert graphite.sent == {}


def test_backup_instance_sends_no_metrics(full_driver, graphite):
    full_driver.send_metrics = False
    merge_one(full_driver, {SITE1: stat(score=100)}, server={'id': 'T2X'})
    assert graphite.sent == {}


def test_all_servers_are_merged(full_driver):
    merged = full_driver.merge_status({}, {
        'T2A': {SITE1: stat(score=1), SITE2: stat(score=3)},
        'T2B': {SITE1: stat('fail')},
    })
    assert {id: (m['status'], m.get('score')) for id, m in merged.items()} == {'T2A': ('ok', 2), 'T2B': ('fail', None)}
    assert sorted(full_driver.red.status) == ['T2A', 'T2B']


def test_props_of_an_older_result_are_used_when_the_latest_has_none(full_driver, graphite):
    sites = {
        SITE1: {'status': 'fail', 'last_test': 1010, 'props': None},
        SITE2: stat('fail', last_test=1000, clients=5),
    }
    m = merge_one(full_driver, sites, server={'id': 'T2X'})
    assert m['status'] == 'fail'
    assert m['last_test'] == 1010
    assert graphite.sent == {'server.T2X.merged_ok': 0, 'server.T2X.clients': 5}

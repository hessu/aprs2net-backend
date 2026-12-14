"""
Tests for the parts of the server poller in aprs2_poll.py which talk to
the server: fetching the status page of each server software, the HTTP
submit port check, ping, and a whole polling round. HTTP, ping and the
port probes are faked.
"""

import time
import types

import pytest

import aprs2_poll
from test_poll import poll, fake_probes, aprsc_json, JAVAP4_XML, JAVAP3_HTML

STATUS = 'http://10.0.0.1:14501/'
SUBMIT = 'http://10.0.0.1:8080/'


class FakeHTTP:
    """Stands in for requests.get: answers by URL, anything else is a connection error."""
    def __init__(self):
        self.routes = {}
        self.calls = []

    def answer(self, url, status_code=200, body=b'', headers=None):
        if isinstance(body, str):
            content, text = body.encode(), body
        else:
            content, text = body, body.decode('UTF-8', 'replace')
        self.routes[url] = types.SimpleNamespace(status_code=status_code, content=content, text=text,
            headers=headers or {})

    def __call__(self, url, headers=None, timeout=None):
        self.calls.append((url, headers, timeout))
        if url not in self.routes:
            raise IOError("connection refused")
        return self.routes[url]


@pytest.fixture
def http(monkeypatch):
    h = FakeHTTP()
    monkeypatch.setattr(aprs2_poll.requests, 'get', h)
    return h


def json_body(j):
    import json
    return json.dumps(j).encode()


# ---- aprsc ----

def test_poll_aprsc(poll, http):
    http.answer(STATUS + 'status.json', body=json_body(aprsc_json()))
    assert poll.poll_aprsc() is True
    assert http.calls == [(STATUS + 'status.json', {'User-agent': 'aprs2net-poller/2.0'}, 5.0)]
    assert poll.properties['type'] == 'aprsc'
    assert poll.properties['clients'] == 500
    assert poll.score.http_status_t >= 0


def test_poll_aprsc_measures_the_clock_over_the_request(poll, http, monkeypatch):
    # the request takes from 1000 to 1002 on our clock; the server says 1010
    times = iter([1000.0, 1002.0])
    monkeypatch.setattr(aprs2_poll.time, 'time', lambda: next(times))
    http.answer(STATUS + 'status.json', body=json_body(aprsc_json(time_now=1010)))
    assert poll.poll_aprsc() is True
    assert poll.score.http_status_t == 2.0
    assert poll.properties['clock_offset'] == 8.0
    assert poll.check_clock() is False


@pytest.mark.parametrize('status_code, body, result, error', [
    # not aprsc, but may be something else
    (404, b'', None, None),
    (500, b'', False, 'web-http-fail'),
    (200, b'<html>', False, 'web-json-fail'),
    (200, b'{}', False, 'web-parse-fail'),
])
def test_poll_aprsc_failures(poll, http, status_code, body, result, error):
    http.answer(STATUS + 'status.json', status_code, body)
    assert poll.poll_aprsc() is result
    assert [e[0] for e in poll.errors] == ([error] if error else [])


def test_poll_aprsc_connection_error(poll, http):
    assert poll.poll_aprsc() is False
    assert poll.errors == [['web-http-fail', 'T2TEST: HTTP status page 14501 /status.json: Connection error: connection refused']]


@pytest.mark.parametrize('listener, error', [
    ({'addr': '0.0.0.0:14580', 'clients': 1, 'clients_max': 10}, 'does not specify protocol'),
    ({'proto': 'tcp', 'addr': '0.0.0.0:14580', 'clients_max': 10}, 'does not specify number of clients'),
    ({'proto': 'tcp', 'addr': '0.0.0.0:14580', 'clients': 1}, 'does not specify number of clients'),
])
def test_parse_aprsc_bad_listener(poll, listener, error):
    j = aprsc_json()
    j['listeners'].append(listener)
    assert poll.parse_aprsc(j) is False
    assert poll.errors[0][0] == 'web-parse-fail' and error in poll.errors[0][1]


def test_parse_aprsc_missing_totals_key(poll):
    j = aprsc_json()
    del j['totals']['connects']
    assert poll.parse_aprsc(j) is False
    assert poll.errors == [['web-parse-fail', 'aprsc status.json block "totals" does not specify "connects"']]


# ---- javAPRSSrvr 4 ----

def test_poll_javaprssrvr4(poll, http):
    http.answer(STATUS + 'detail.xml', body=JAVAP4_XML)
    assert poll.poll_javaprssrvr4() is True
    assert http.calls == [(STATUS + 'detail.xml', {'User-agent': 'aprs2net-poller/2.0'}, 5.0)]
    assert poll.properties['type'] == 'javap4'
    assert poll.score.http_status_t >= 0


@pytest.mark.parametrize('status_code, result, errors', [
    # not javAPRSSrvr 4, but may be something else
    (404, None, []),
    (500, False, [['web-http-fail', 'T2TEST: HTTP status page 14501 /detail.xml: HTTP status 500']]),
    (403, False, [['web-http-fail', 'T2TEST: HTTP status page 14501 /detail.xml: HTTP status 403']]),
])
def test_poll_javaprssrvr4_failures(poll, http, status_code, result, errors):
    http.answer(STATUS + 'detail.xml', status_code, JAVAP4_XML)
    assert poll.poll_javaprssrvr4() is result
    assert poll.errors == errors
    assert poll.properties == {}


def test_poll_javaprssrvr4_connection_error(poll, http):
    assert poll.poll_javaprssrvr4() is False
    assert poll.errors[0][0] == 'web-http-fail'


def without(xml, start, end=None):
    """Cut an element out of the detail.xml: from its start tag to its end tag."""
    a = xml.index(start)
    b = xml.index(end, a) + len(end) if end else a + len(start)
    return xml[:a] + xml[b:]


@pytest.mark.parametrize('xml, error', [
    (JAVAP4_XML.replace(b' version="4.3.0b01"', b''), 'Application name or version missing'),
    (JAVAP4_XML.replace(b'>javAPRSSrvr</software>', b'></software>'), 'Application name or version missing'),
    (without(JAVAP4_XML, b'<dupeprocessor>', b'</dupeprocessor>'), "No 'dupeprocessor' tag found"),
    (without(JAVAP4_XML, b'<servercall>', b'</servercall>'), "No 'servercall' tag found"),
    (without(JAVAP4_XML, b'<java>', b'</java>'), "No 'java' tag found"),
    (without(JAVAP4_XML, b'<os ', b'</os>'), "No 'os' tag found"),
    (without(JAVAP4_XML, b'<time><up', b'</time>'), "No 'time' tag found"),
    (without(JAVAP4_XML, b'<up millis="3600000"/>'), "No 'up' uptime tag found"),
    (without(JAVAP4_XML, b'<connections currentin="120" maximum="400"/>'), "No 'connections' tag found for 'listenerports'"),
    (without(JAVAP4_XML, b'<clients ', b'</clients>'), "No 'clients' tag"),
    (without(JAVAP4_XML, b'<current utc="1700000000000"/>'), "No 'current' time tag found"),
])
def test_parse_javaprssrvr4_missing_elements(poll, xml, error):
    assert poll.parse_javaprssrvr4(xml) is False
    assert poll.errors[0][0] == 'web-parse-fail'
    assert error in poll.errors[0][1]


def test_parse_javaprssrvr4_skips_clients_which_are_not_uplinks(poll):
    client = b'''<clientrcv>
      <login><callssid>T2HUB1</callssid></login>
      <time><connect utc="1699990000000"/><lastlinein utc="1699999990000"/></time>
      <upstream>true</upstream>
      <rcvdfrom packets="777"/>
      <remoteserver port="20152">hub1.aprs2.net</remoteserver>
      <class name="UpstreamClientRcv"/>
    </clientrcv>'''
    assert client in JAVAP4_XML
    variants = [
        without(client, b'<login>', b'</login>'),
        without(client, b'<time>', b'</time>'),
        without(client, b'<callssid>', b'</callssid>'),
        without(client, b'<upstream>', b'</upstream>'),
        without(client, b'<connect utc="1699990000000"/>'),
        without(client, b'<class name="UpstreamClientRcv"/>'),
        client.replace(b'UpstreamClientRcv', b'SomeOtherRcv'),
    ]
    xml = JAVAP4_XML.replace(client, b'\n'.join(variants))
    assert poll.parse_javaprssrvr4(xml) is True
    assert poll.properties['uplinks'] == []


def test_parse_javaprssrvr4_without_a_full_feed_port(poll):
    xml = JAVAP4_XML.replace(b'port="10152"', b'port="10155"')
    assert poll.parse_javaprssrvr4(xml) is True
    assert 'fullfeed_clients' not in poll.properties


# ---- javAPRSSrvr 3 ----

def test_poll_javaprssrvr3(poll, http):
    http.answer(STATUS, body=JAVAP3_HTML)
    assert poll.poll_javaprssrvr3() is True
    assert http.calls == [(STATUS, {'User-agent': 'aprs2net-poller/2.0'}, 5.0)]
    assert poll.properties['type'] == 'javap3'
    assert poll.score.http_status_t >= 0


def test_poll_javaprssrvr3_other_server_software(poll, http):
    # javAPRSSrvr 3 sends no Server header; anything that does is something else
    http.answer(STATUS, body='<html>aprsc</html>', headers={'server': 'aprsc'})
    assert poll.poll_javaprssrvr3() is None
    assert poll.errors == []


def test_poll_javaprssrvr3_unknown_page(poll, http):
    http.answer(STATUS, body='<html>It works!</html>')
    assert poll.poll_javaprssrvr3() is False
    # a failed server always has a reason
    assert [e[0] for e in poll.errors] == ['web-undetermined']


def test_poll_javaprssrvr3_connection_error(poll, http):
    assert poll.poll_javaprssrvr3() is False
    assert poll.errors[0][0] == 'web-http-fail'


@pytest.mark.parametrize('html, error', [
    (JAVAP3_HTML.replace('Total Inbound Connects', 'Inbound Connects'), "does not have numeric 'connects'"),
    (JAVAP3_HTML.replace('78,527,080', 'n/a'), "numeric 'total_bytes_in' parsing failed"),
])
def test_parse_javaprssrvr3_bad_numbers(poll, html, error):
    assert poll.parse_javaprssrvr3(html) is False
    assert poll.errors[0][0] == 'web-parse-fail' and error in poll.errors[0][1]


def test_parse_javaprssrvr3_without_uplinks(poll):
    html = JAVAP3_HTML[:JAVAP3_HTML.index('<TABLE><TH>Outbound')] + '</BODY></HTML>'
    assert poll.parse_javaprssrvr3(html) is True
    assert 'uplinks' not in poll.properties


# ---- HTTP submit port ----

@pytest.mark.parametrize('software, status_code', [('aprsc', 501), ('javap3', 400), ('javap4', 405)])
def test_http_submit_port(poll, http, software, status_code):
    poll.properties['type'] = software
    http.answer(SUBMIT, status_code)
    poll.poll_http_submit()
    assert http.calls == [(SUBMIT, {'User-agent': 'aprs2net-poller/2.0'}, 5.0)]
    assert poll.properties['submit-http-8080-ipv4'] >= 0
    assert poll.errors == []


@pytest.mark.parametrize('software, status_code, headers', [
    # some other web server on the port
    ('aprsc', 200, {}),
    ('aprsc', 404, {}),
    ('aprsc', 501, {'server': 'nginx'}),
    # the code of another server software
    ('javap4', 501, {}),
    ('unknown', 501, {}),
])
def test_not_a_http_submit_port(poll, http, software, status_code, headers):
    poll.properties['type'] = software
    http.answer(SUBMIT, status_code, headers=headers)
    poll.poll_http_submit()
    assert 'submit-http-8080-ipv4' not in poll.properties
    # not an error for the server, only keeps it out of the master rotate
    assert poll.errors == []


def test_http_submit_port_closed(poll, http):
    poll.properties['type'] = 'aprsc'
    poll.poll_http_submit()
    assert len(http.calls) == 1
    assert 'submit-http-8080-ipv4' not in poll.properties
    assert poll.errors == []


# ---- ping ----

PING_OK = b"""PING 10.0.0.1 (10.0.0.1) 56(84) bytes of data.
64 bytes from 10.0.0.1: icmp_seq=1 ttl=57 time=40.9 ms
64 bytes from 10.0.0.1: icmp_seq=2 ttl=57 time=41.1 ms

--- 10.0.0.1 ping statistics ---
30 packets transmitted, 27 received, 10% packet loss, time 29035ms
rtt min/avg/max/mdev = 40.864/41.011/41.150/0.106 ms
"""

PING_LOST = b"""PING 10.0.0.1 (10.0.0.1) 56(84) bytes of data.

--- 10.0.0.1 ping statistics ---
30 packets transmitted, 0 received, 100% packet loss, time 29700ms

"""


class FakePing:
    """Stands in for running the ping command: records the commands, returns the output set."""
    def __init__(self):
        self.commands = []
        self.data = b''

    def output(self, data):
        self.data = data

    def __call__(self, cmd, stdout=None, stderr=None):
        self.commands.append(cmd)
        return types.SimpleNamespace(communicate=lambda: (self.data, None))


@pytest.fixture
def ping(monkeypatch):
    p = FakePing()
    monkeypatch.setattr(aprs2_poll, 'Popen', p)
    return p


def test_ping(poll, ping):
    ping.output(PING_OK)
    poll.ping()
    assert ping.commands == [['ping', '-i', '1', '-w', '30', '-n', '10.0.0.1']]
    assert poll.properties == {'ping_loss': 10.0, 'ping_rtt_avg': 41.011, 'ping_rtt_max': 41.15}


def test_ping_all_lost(poll, ping):
    ping.output(PING_LOST)
    poll.ping()
    assert poll.properties == {'ping_loss': 100.0}


@pytest.mark.parametrize('output', [
    b'',
    b'ping: socket: Operation not permitted\n',
    b'ping: unknown host\nsomething\nelse\nentirely\n',
])
def test_ping_failure(poll, ping, output, caplog):
    ping.output(output)
    assert poll.ping() is False
    assert poll.properties == {}
    assert 'Ping 10.0.0.1 failed' in caplog.text
    # no ping result is not an error for the server
    assert poll.errors == []


# ---- the whole round ----

@pytest.fixture
def aprsc_server(http, ping, fake_probes):
    """A healthy aprsc server answering on all of its ports."""
    ping.output(PING_OK)
    http.answer(STATUS, body='<html>aprsc status</html>', headers={'server': 'aprsc'})
    http.answer(STATUS + 'status.json', body=json_body(aprsc_json(time_now=time.time())))
    http.answer(STATUS + 'detail.xml', 404)
    http.answer(SUBMIT, 501)
    return types.SimpleNamespace(http=http, probes=fake_probes)


def test_whole_poll_of_a_healthy_server(poll, aprsc_server):
    assert poll.poll() is True
    assert poll.errors == []
    p = poll.properties
    assert p['type'] == 'aprsc' and p['vers'] == '3.0.1'
    assert p['ping_loss'] == 10.0
    assert 'submit-http-8080-ipv4' in p
    assert p['fullfeed'] is True
    assert p['is2'] is True and p['fullfeed_is2'] is True
    assert p['score'] > 0 and p['fullfeed_score'] > 0
    assert 'server-fail' not in p['scorebase']
    assert poll.software_type_cache == {'T2TEST': 'aprsc'}
    assert 'T2TEST' in poll.rates_cache

    # javAPRSSrvr 3 is tried first, then aprsc; there was no need to try javAPRSSrvr 4
    assert [c[0] for c in aprsc_server.http.calls] == [STATUS, STATUS + 'status.json', SUBMIT]
    # the client port on both address families, then the full feed and IS2 ports
    assert aprsc_server.probes.calls[:2] == [('10.0.0.1', 14580, 'IS4'), ('2001:db8::1', 14580, 'IS6')]
    assert sorted(set(c[1] for c in aprsc_server.probes.calls)) == [10152, 10153, 14580, 14581]


def test_known_software_type_is_tried_first(poll, aprsc_server):
    poll.software_type_cache['T2TEST'] = 'aprsc'
    assert poll.poll() is True
    assert [c[0] for c in aprsc_server.http.calls] == [STATUS + 'status.json', SUBMIT]


def test_unknown_cached_software_type_is_forgotten(poll, aprsc_server):
    poll.software_type_cache['T2TEST'] = 'javap2'
    assert poll.poll() is True
    assert poll.software_type_cache == {'T2TEST': 'aprsc'}


def test_whole_poll_of_a_javaprssrvr4_server(poll, aprsc_server, http):
    http.answer(STATUS, 404, headers={'server': 'javAPRSSrvr'})
    http.answer(STATUS + 'status.json', 404)
    http.answer(STATUS + 'detail.xml', body=JAVAP4_XML)
    http.answer(SUBMIT, 405)
    poll.red.servers['T2HUB1']['id'] = 'T2HUB1'
    assert poll.poll() is True
    assert poll.properties['type'] == 'javap4'
    assert [c[0] for c in http.calls] == [STATUS, STATUS + 'status.json', STATUS + 'detail.xml', SUBMIT]
    assert poll.software_type_cache == {'T2TEST': 'javap4'}
    # does not report IS2 support
    assert poll.properties['is2_errors'] == [['is2-server', 'Server does not report IS2 support']]
    assert 'is2' not in poll.properties


def failed(poll):
    """Run the poll, expecting it to fail; returns the error codes."""
    assert poll.poll() is False
    assert poll.properties['scorebase']['server-fail'] == [1000, '1000']
    assert poll.properties['score'] >= 1000
    assert 'fullfeed_score' not in poll.properties
    return [e[0] for e in poll.errors]


def test_server_down(poll, http, ping, fake_probes):
    ping.output(PING_LOST)
    assert failed(poll) == ['web-http-fail']
    # the first failure ends the poll: one HTTP request, no port probes
    assert len(http.calls) == 1
    assert fake_probes.calls == []
    assert poll.properties['ping_loss'] == 100.0
    assert poll.software_type_cache == {}


def test_server_of_unknown_software(poll, aprsc_server, http):
    http.answer(STATUS + 'status.json', 404)
    assert failed(poll) == ['web-undetermined']
    assert len(http.calls) == 3


def test_broken_status_page_ends_the_poll(poll, aprsc_server, http):
    http.answer(STATUS + 'status.json', 500)
    assert failed(poll) == ['web-http-fail']
    assert poll.errors[0][1] == 'T2TEST: HTTP status page 14501 /status.json: HTTP status 500'
    assert [c[0] for c in http.calls] == [STATUS, STATUS + 'status.json']


def test_wrong_server_id_on_the_status_page(poll, aprsc_server, http):
    http.answer(STATUS + 'status.json', body=json_body(aprsc_json(time_now=time.time(), server_id='T2OTHER')))
    codes = failed(poll)
    assert len(codes) == 1
    assert aprsc_server.probes.calls == []
    assert poll.software_type_cache == {}


def test_bad_clock_fails_the_server_but_keeps_its_metrics(poll, aprsc_server, http):
    http.answer(STATUS + 'status.json', body=json_body(aprsc_json(time_now=time.time() - 3600)))
    assert failed(poll) == ['clock-offset']
    assert poll.properties['clients'] == 500
    assert aprsc_server.probes.calls == []


def test_failing_client_port_fails_the_server(poll, aprsc_server):
    aprsc_server.probes.results[(14580, 'IS6')] = ['timeout', 'no answer']
    assert failed(poll) == ['timeout']
    # the optional services are not looked at
    assert set(c[1] for c in aprsc_server.probes.calls) == {14580}
    assert 'fullfeed' not in poll.properties


def test_missing_uplink_fails_the_server(poll, aprsc_server, http):
    j = aprsc_json(time_now=time.time())
    j['uplinks'] = []
    http.answer(STATUS + 'status.json', body=json_body(j))
    assert failed(poll) == ['uplinks-none']


def test_failing_optional_services_do_not_fail_the_server(poll, aprsc_server):
    aprsc_server.probes.results[(10152, 'FF4')] = ['timeout', 'no answer']
    aprsc_server.probes.results[(14581, 'IS24')] = ['timeout', 'no answer']
    assert poll.poll() is True
    assert poll.errors == []
    assert 'fullfeed' not in poll.properties and 'fullfeed_score' not in poll.properties
    assert 'is2' not in poll.properties


def test_ipv4_only_server(poll, aprsc_server):
    del poll.server['ipv6']
    assert poll.poll() is True
    assert all(c[0] == '10.0.0.1' for c in aprsc_server.probes.calls)
    assert poll.properties['fullfeed'] is True and poll.properties['is2'] is True


def test_optional_services_are_only_tested_on_rotate_members(poll, aprsc_server):
    poll.server['member'] = ['firenet.aprs2.net']
    assert poll.poll() is True
    assert set(c[1] for c in aprsc_server.probes.calls) == {14580}
    assert 'fullfeed' not in poll.properties
    assert 'is2' not in poll.properties and 'is2_errors' not in poll.properties


def test_ipv6_only_fullfeed_listener_without_is2_upgrade(poll, aprsc_server, http):
    j = aprsc_json(time_now=time.time())
    full_feed = [l for l in j['listeners'] if l['addr'] == '0.0.0.0:10152'][0]
    del full_feed['is2_upgrade']
    http.answer(STATUS + 'status.json', body=json_body(j))
    assert poll.poll() is True
    # in the IS2 rotate, but not in the IS2 full feed rotate
    assert poll.properties['is2'] is True and poll.properties['fullfeed'] is True
    assert 'fullfeed_is2' not in poll.properties
    assert [e[0] for e in poll.properties['fullfeed_is2_errors']] == ['is2-upgrade']

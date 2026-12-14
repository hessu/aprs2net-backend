"""
Tests for the per-poll log buffer in aprs2_logbuf.py: every message goes
to the real logger, and into a buffer stored with the poll result.
"""

import logging

import pytest

import aprs2_logbuf


@pytest.fixture
def log():
    return aprs2_logbuf.PollingLog(logging.getLogger('test-logbuf'))


@pytest.mark.parametrize('method, level', [
    ('debug', 'DEBUG'), ('info', 'INFO'), ('warning', 'WARNING'), ('error', 'ERROR'), ('critical', 'CRITICAL'),
])
def test_message_is_logged_and_buffered(log, caplog, method, level):
    with caplog.at_level(logging.DEBUG):
        getattr(log, method)("%s: took %.1f s", 'T2TEST', 1.25)
    assert [(r.name, r.levelname, r.getMessage()) for r in caplog.records] == [
        ('test-logbuf', level, 'T2TEST: took 1.2 s'),
    ]
    assert len(log.buf) == 1
    assert log.buf[0].endswith(' - poller - %s - T2TEST: took 1.2 s' % level)


def test_exception_is_logged_with_its_traceback(log, caplog):
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        log.exception("poll of %s crashed", 'T2TEST')
    assert caplog.records[0].levelname == 'ERROR'
    assert caplog.records[0].exc_info[0] is RuntimeError
    assert log.buf[0].endswith(' - poller - ERROR - poll of T2TEST crashed')


def test_buffer_string(log):
    assert log.buffer_string() == "\n"
    log.info("first")
    log.error("second %d", 2)
    lines = log.buffer_string().split("\n")
    assert len(lines) == 3 and lines[2] == ''
    assert lines[0].endswith(' - INFO - first')
    assert lines[1].endswith(' - ERROR - second 2')


def test_buffers_are_separate(log):
    other = aprs2_logbuf.PollingLog(logging.getLogger('test-logbuf'))
    log.info("one")
    assert other.buf == []


def test_buffer_keeps_the_last_rows():
    log = aprs2_logbuf.PollingLog(logging.getLogger('test-logbuf'), bufLen=3)
    for i in range(5):
        log.info("row %d", i)
    assert [s.rsplit(' - ', 1)[1] for s in log.buf] == ['row 2', 'row 3', 'row 4']


def test_buffer_limit_default():
    log = aprs2_logbuf.PollingLog(logging.getLogger('test-logbuf'))
    for i in range(1005):
        log.debug("row %d", i)
    assert len(log.buf) == 1000
    assert log.buf[0].endswith(' - row 5') and log.buf[-1].endswith(' - row 1004')

# aprs2.net backend

PYTHON ?= python3

.PHONY: test coverage coverage-html deps-test

# The DNS driver: the driver itself, its cloudflare backend and the
# primary/backup failover. Its test coverage must not go below this.
DNS_SOURCES = aprs2net-dns.py,aprs2_cloudflare.py,failover.py
DNS_MIN_COVERAGE = 97

# Run the poller and DNS driver test suite
test:
	cd poller && $(PYTHON) -m pytest tests

# Run the test suite and report test coverage (lines and branches), settings
# in poller/.coveragerc. Fails if the tests fail, if the total coverage is
# below the fail_under set there, or if the coverage of the DNS driver is
# too low.
coverage:
	cd poller && $(PYTHON) -m pytest tests --cov --cov-report=term-missing
	@echo
	@echo "DNS driver coverage, at least $(DNS_MIN_COVERAGE) % required:"
	cd poller && $(PYTHON) -m coverage report --include='$(DNS_SOURCES)' --fail-under=$(DNS_MIN_COVERAGE)

# The same as a browsable report, in poller/htmlcov/index.html
coverage-html: coverage
	cd poller && $(PYTHON) -m coverage html

# Install the Python packages needed to run the tests
deps-test:
	$(PYTHON) -m pip install -r poller/requirements-test.txt

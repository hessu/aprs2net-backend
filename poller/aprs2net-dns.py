#!/usr/bin/python3

import time
import logging
import logging.config
import configparser
import sys
import traceback
import types
import socket
import math
from urllib.parse import urlparse

import requests
import json

import aprs2_redis
import aprs2_config
import aprs2_graphite
from aprs2_cloudflare import aprs2cf
from failover import Failover, ROLE_BACKUP

# dnspython.org
import dns.query
import dns.tsigkeyring
import dns.update

# All configuration variables need to be strings originally.
CONFIG_SECTION = 'dns'
DEFAULT_CONF = {
    # Server polling interval
    'poll_interval': '120',
    
    'max_test_result_age': '660',
    'min_polled_servers': '80',
    'min_polled_ok_pct': '55',
    
    # Portal URL for downloading configs
    'portal_servers_url': 'https://portal-url.example.com/blah',
    'portal_rotates_url': 'https://portal-url.example.com/blah',
    # A downloaded portal config is ignored if it has less than this many
    # percent of the servers known before: more likely a broken response
    # than a real change. Set to 0 to accept a real mass removal.
    'portal_min_servers_pct': '50',
    
    # rotates which are not managed
    'unmanaged_rotates': 'hubs.aprs2.net hub-rotate.aprs2.net cwop.aprs.net rotate.aprs.net',
    
    # Rotate of master rotate members which have a working full feed port.
    # Empty to disable.
    'fullfeed_rotate': 'full-feed.aprs2.net',
    # Minimum full feed port client capacity. Small ports might fill up
    # before load balancing gets to react.
    'fullfeed_min_clients': '200',
    
    # Rotate of master rotate members which serve IS2 clients: IS2 uplink,
    # IS2 upgrade on 14580 and an IS2-only port 14581. Empty to disable.
    'is2_rotate': 'is2.aprs2.net',
    # Rotate of full feed rotate members which also serve IS2 full feed
    # clients: IS2 upgrade on 10152 and an IS2-only port 10153. Empty to disable.
    'fullfeed_is2_rotate': 'full-feed-is2.aprs2.net',
    
    'dns_master': '',
    'dns_zones': '',
    'dns_tsig_key': '',

    # Zones on cloudflare backend
    'cloudflare_zones': '',
    # Access token for the cloudflare API
    'cloudflare_token': '',
    # For testing: write all records, on both the BIND and cloudflare
    # backends, into this zone instead of the zone they belong to, so that
    # rotate.aprs2.net becomes rotate.<override zone>. The failover
    # heartbeat is looked up from the override zone, too. Empty for
    # normal operation.
    'dns_zone_override': '',

    # Primary/backup failover between two DNS driver instances. Empty
    # failover_record disables it and this instance always updates DNS.
    # With failover_record set, failover_instance_id is required on both
    # instances; a partial configuration is refused at startup. The record
    # has to be in one of the dns_zones of the primary.
    # TXT record the primary rewrites as a heartbeat after each update round
    'failover_record': '',
    # instance identifier of this node, written into the heartbeat
    'failover_instance_id': '',
    # 'primary' always updates DNS and writes the heartbeat; 'backup' only
    # updates DNS while the heartbeat has not changed for failover_timeout
    'failover_role': 'primary',
    # seconds the heartbeat must stay unchanged before the backup takes over
    'failover_timeout': '900',
    # TTL of the heartbeat TXT record: short, so that the backup sees the
    # heartbeat stop without waiting for resolver caches
    'failover_record_ttl': '60',
    
    # DNS TTL of the A, AAAA and CNAME records, on both the BIND and
    # cloudflare backends
    'dns_ttl': '300',
}

def is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)

class DNSDriver:
    """
    aprs2.net DNS driver
    """
    def __init__(self, config_file='poller.conf'):
        # read logging config file
        logging.config.fileConfig(config_file)
        logging.Formatter.converter = time.gmtime
        
        self.log = logging.getLogger('dns')
        self.log.info("Starting up")
        
        # read configuration
        self.config = configparser.ConfigParser()
        self.config.add_section(CONFIG_SECTION)
        
        for option, value in DEFAULT_CONF.items():
            self.config.set(CONFIG_SECTION, option, value)
            
        self.config.read(config_file)
        
        self.dns_master = self.config.get(CONFIG_SECTION, 'dns_master')
        self.poll_interval = self.config.getint(CONFIG_SECTION, 'poll_interval')
        # Lists are split on any whitespace: an empty setting is an empty
        # list, and extra spaces do not make empty entries.
        self.dns_zones = self.config.get(CONFIG_SECTION, 'dns_zones').split()
        self.dns_zone_override = self.config.get(CONFIG_SECTION, 'dns_zone_override') or None
        if self.dns_zone_override:
            self.log.warning("DNS zone override in effect: all records will be written in zone %s", self.dns_zone_override)
        self.master_rotate = self.config.get(CONFIG_SECTION, 'master_rotate')
        self.unmanaged_rotates = self.config.get(CONFIG_SECTION, 'unmanaged_rotates').split()
        self.fullfeed_rotate = self.config.get(CONFIG_SECTION, 'fullfeed_rotate')
        self.fullfeed_min_clients = self.config.getint(CONFIG_SECTION, 'fullfeed_min_clients')
        self.is2_rotate = self.config.get(CONFIG_SECTION, 'is2_rotate')
        self.fullfeed_is2_rotate = self.config.get(CONFIG_SECTION, 'fullfeed_is2_rotate')
        # rotates derived from the master rotate's members by the poll results
        self.derived_rotates = [r for r in (self.fullfeed_rotate, self.is2_rotate, self.fullfeed_is2_rotate) if r]
        self.pollers = self.config.get(CONFIG_SECTION, 'pollers').split()
        self.max_test_result_age = self.config.getint(CONFIG_SECTION, 'max_test_result_age')
        self.min_polled_servers = self.config.getint(CONFIG_SECTION, 'min_polled_servers')
        self.min_polled_ok_pct = self.config.getint(CONFIG_SECTION, 'min_polled_ok_pct')

        self.failover_instance_id = self.config.get(CONFIG_SECTION, 'failover_instance_id')
        self.failover_record = self.config.get(CONFIG_SECTION, 'failover_record')
        self.failover_role = self.config.get(CONFIG_SECTION, 'failover_role')
        self.failover_timeout = self.config.getint(CONFIG_SECTION, 'failover_timeout')
        self.failover_record_ttl = self.config.getint(CONFIG_SECTION, 'failover_record_ttl')

        self.failover = None
        if self.failover_configured():
            # The heartbeat is looked up from where it is actually written,
            # which the zone override may move. The write goes through
            # dns_push_txt, which applies the override itself.
            heartbeat_lookup = self.dns_apply_zone_override(self.dns_pick_zone(self.failover_record), self.failover_record)[1]
            self.failover = Failover(logging.getLogger('failover'), heartbeat_lookup,
                self.failover_instance_id, self.failover_role, self.failover_timeout)
        
        # The backup instance never sends metrics to graphite, not even
        # while it is covering for the primary, so that the metrics are
        # not sent twice.
        self.send_metrics = not (self.failover and self.failover.role == ROLE_BACKUP)
        if not self.send_metrics:
            self.log.info("Failover: backup instance, not sending metrics to graphite")
        
        # Failover state on the previous round, and when the previous round
        # ran, for noticing that the other instance may have changed DNS
        # in the meantime
        self.failover_was_active = None
        self.failover_last_round = None
        # When the heartbeat was last written successfully. Counted from
        # startup, so that a heartbeat which only starts working later is
        # noticed, too.
        self.failover_last_heartbeat = time.monotonic()
        
        key = self.config.get(CONFIG_SECTION, 'dns_tsig_key')
        self.dns_keyring = None
        if key:
            self.dns_keyring = dns.tsigkeyring.from_text({ 'aprs2net-dns.' : key })
    
        cloudflare_zones = self.config.get(CONFIG_SECTION, 'cloudflare_zones').split()
        cloudflare_token = self.config.get(CONFIG_SECTION, 'cloudflare_token')
        self.dns_cloudflare = None
        # The token alone enables the cloudflare backend, as it always has:
        # the cloudflare client does not use the list of zones yet.
        if cloudflare_token:
            self.dns_cloudflare = aprs2cf(logging.getLogger('cloudflare'), cloudflare_token, cloudflare_zones)
    
        self.dns_ttl = self.config.getint(CONFIG_SECTION, 'dns_ttl')
        
        self.rhead = {'User-agent': 'aprs2net-dns/2.0'}
        self.http_timeout = 10.0
        
        # cache DNS state for each name, to prevent updates which do not change anything
        self.dns_update_cache = {}
        # DNS pushes attempted and failed during the current update round
        self.dns_push_attempts = 0
        self.dns_push_failures = 0
        
        # config object for the web UI
        self.web_config = {
            'site_descr': self.config.get(CONFIG_SECTION, 'site_descr'),
            'master': 1,
            'master_rotate': self.master_rotate,
            'fullfeed_rotate': self.fullfeed_rotate,
            'is2_rotate': self.is2_rotate,
            'fullfeed_is2_rotate': self.fullfeed_is2_rotate
        }
        
        # redis client
        self.red = aprs2_redis.APRS2Redis(db=1)
        self.red.setWebConfig(self.web_config)
        self.config_manager = aprs2_config.ConfigManager(logging.getLogger('config'),
        	self.red,
        	self.config.get(CONFIG_SECTION, 'portal_servers_url'),
        	self.config.get(CONFIG_SECTION, 'portal_rotates_url'),
        	self.unmanaged_rotates,
        	min_servers_pct=self.config.getint(CONFIG_SECTION, 'portal_min_servers_pct'))
        self.config_manager.start()
    
    def failover_configured(self):
        """
        Is failover configured? Raises ValueError for a partial failover
        configuration instead of quietly running without failover: an
        instance which was meant to be a backup would then always update
        DNS, next to the primary.
        """
        if self.failover_record == '':
            if self.failover_role == ROLE_BACKUP:
                raise ValueError("failover_role is backup, but failover_record is not set")
            return False
        
        if self.failover_instance_id == '':
            raise ValueError("failover_record is set, but failover_instance_id is not")
        
        # The primary writes the heartbeat, which it only does in the zones
        # it manages. Elsewhere the write would be skipped quietly: there
        # would be no heartbeat, and the backup would never take over.
        if self.failover_role != ROLE_BACKUP and self.dns_pick_zone(self.failover_record) == None:
            raise ValueError("failover_record %s is not in any of the managed dns_zones: %s"
                % (self.failover_record, ' '.join(self.dns_zones)))
        
        return True
    
    def fetch_full_status(self):
        """
        Fetch full status from each of the masters
        """
        
        status_set = {}
        
        for url in self.pollers:
            self.log.info("Fetching status: %s", url)
            siteid = urlparse(url).netloc
            
            t_start = time.time()
            
            try:
                r = requests.get('%sapi/full' % url, headers=self.rhead, timeout=self.http_timeout)
                d = r.content
            except Exception as e:
                self.log.error("%s: HTTP full JSON status fetch: Connection error: %s", siteid, str(e))
                continue
            
            if r.status_code != 200:
                self.log.error("%s: HTTP full JSON status fetch: Status code %d", siteid, r.status_code)
                continue
            
            t_end = time.time()
            t_dur = t_end - t_start
            
            self.log.debug("%s: HTTP GET /api/full returned: %r (%.3f s)", siteid, r.status_code, t_dur)
            
            try:
                j = json.loads(d)
            except Exception as e:
                self.log.error("%s: JSON parsing failed: %r", url, e)
                continue
            
            # The poller's servers are collected in a set of their own
            # first: whatever is wrong with the status of one poller, only
            # that poller is left out, and all of it.
            site_set = {}
            try:
                self.check_returned_status(siteid, j, site_set)
            except Exception:
                self.log.exception("%s: Processing of full status JSON failed, ignoring the poller", siteid)
                continue
            
            for id in site_set:
                status_set.setdefault(id, {}).update(site_set[id])
        
        return status_set
    
    def check_returned_status(self, siteid, j, status_set):
        """
        Check if the returned full status set is any good
        """
        
        if not isinstance(j, dict):
            self.log.error("%s: Full status JSON is not an object", siteid)
            return
        
        if j.get('result') != 'full' and j.get('result') != 'ok':
            self.log.error("%s: Full status JSON does not have result: ok/full", siteid)
            return
        
        servers = j.get('servers')
        if not servers:
            self.log.error("%s: Full status JSON does not contain servers", siteid)
            return
        
        if not type(servers) is list:
            self.log.error("%s: Full status JSON: servers is not a list", siteid)
            return
        
        if len(servers) < self.min_polled_servers:
            self.log.error("%s: %d servers polled - too few (min %d)!", siteid, len(servers), self.min_polled_servers)
            return
        
        # Check that a good amount of servers in the set are OK,
        # discard the whole set if the poller itself is in trouble.
        servers_ok = [s for s in servers if isinstance(s, dict)
            and isinstance(s.get('status'), dict) and s.get('status').get('status') == 'ok']
        servers_ok_pct = 100.0 * len(servers_ok) / len(servers)
        self.log.info("%s: %d/%d (%.1f %%) servers OK", siteid, len(servers_ok), len(servers), servers_ok_pct)
        
        if servers_ok_pct < self.min_polled_ok_pct:
            self.log.error("%s: Too few servers OK (%d/%d: %.1f %% < %.0f %%) - poller having trouble?",
                siteid, len(servers_ok), len(servers), servers_ok_pct, self.min_polled_ok_pct)
            return
        
        for s in servers:
            self.add_returned_server(siteid, s, status_set)
    
    def add_returned_server(self, siteid, s, status_set):
        """
        Add a single returned server to current status set
        """
        
        if not isinstance(s, dict):
            self.log.error("%s: Server in set is not an object", siteid)
            return
        
        cfg = s.get('config')
        stat = s.get('status')
        
        if not isinstance(cfg, dict) or not isinstance(stat, dict):
            self.log.error("%s: Server in set, with config or status missing", siteid)
            return
        
        id = cfg.get('id')
        last_test = stat.get('last_test')
        
        if not isinstance(id, str) or not is_number(last_test):
            self.log.error("%s: Server in set, with id or last_test missing", siteid)
            return
        
        problem = self.returned_status_problem(stat)
        if problem:
            self.log.error("%s: [%s] unusable status: %s", siteid, id, problem)
            return
        
        # the testing result must be quite recent to be useful
        test_age = time.time() - last_test
        if test_age > self.max_test_result_age:
            self.log.error("%s: [%s] test age %.0f > %.0f", siteid, id, test_age, self.max_test_result_age)
            return
        
        if id in status_set:
            set = status_set[id]
        else:
            set = status_set[id] = {}
        
        set[siteid] = stat
    
    def returned_status_problem(self, stat):
        """
        Check that the status a poller returned for a server has the
        shape merge_status() expects. Returns a description of what is
        wrong with it, or None if it is usable.
        """
        props = stat.get('props')
        if props != None:
            if not isinstance(props, dict):
                return "props is not an object"
            if 'score' in props and not is_number(props['score']):
                return "score is not a number"
            if props.get('fullfeed_score') != None and not is_number(props['fullfeed_score']):
                return "fullfeed_score is not a number"
            if 'scorebase' in props and not isinstance(props['scorebase'], dict):
                return "scorebase is not an object"
        
        errors = stat.get('errors', [])
        if not isinstance(errors, list):
            return "errors is not a list"
        for e in errors:
            if not isinstance(e, list) or len(e) != 2 or not isinstance(e[0], str):
                return "errors has an entry which is not a [code, message] pair"
        
        return None
    
    def merge_status(self, servers, status_set):
        """
        Merge status sets to produce final score for each server
        """
        
        merged = {}
        
        for id in status_set:
            ok_count = 0
            scores = []
            fullfeed_scores = []
            is2_count = 0
            fullfeed_is2_count = 0
            errors = {}
            score_sum = 0.0
            latest_ok = None
            latest_fail = None
            latest = None
            
            merged_scorebase = {}
            avg_scorebase = {}
            
            props_any = None # the properties with the latest timestamp, unless better ones are picked below
            
            for site in status_set[id]:
                stat = status_set[id][site]
                
                self.log.debug("status for %s at %s: %r", id, site, stat)
                
                status = stat.get('status', 'Unknown')
                props = stat.get('props', {})
                
                if latest == None or latest.get('last_test', 0) < stat.get('last_test', 0):
                    latest = stat
                    props_any = props
                
                if props_any == None and props:
                    props_any = props
                    
                if status == 'ok':
                    ok_count += 1
                    if latest_ok == None or latest_ok.get('last_test', 0) < stat.get('last_test', 0):
                        latest_ok = stat
                else:
                    if latest_fail == None or latest_fail.get('last_test', 0) < stat.get('last_test', 0):
                        latest_fail = stat

                if props != None and 'score' in props:
                    scores.append(props['score'])
                    score_sum += props['score']
                    if 'scorebase' in props:
                        sb = props['scorebase']
                        for k in sb:
                            avg_scorebase[k] = avg_scorebase[k] + sb[k] if (k in avg_scorebase) else sb[k]
                        merged_scorebase[site] = props['scorebase']
                
                if props and props.get('fullfeed') and props.get('fullfeed_score') != None:
                    fullfeed_scores.append(props['fullfeed_score'])
                
                if props and props.get('is2'):
                    is2_count += 1
                if props and props.get('fullfeed_is2'):
                    fullfeed_is2_count += 1
                
                e = stat.get('errors', [])
                for k, v in e:
                    errors[k] = v
            
            if ok_count >= 1 and float(ok_count) / len(status_set[id]) > 0.48:
                status = 'ok'
            else:
                status = 'fail'
            
            merged[id] = m = {
                'status': status,
                'c': '%d/%d' % (ok_count, len(status_set[id])),
                'c_ok': ok_count,
                'c_res': len(status_set[id])
            }
            
            # A server which is OK gets its properties from the latest
            # poll which found it OK. The latest poll of all may be a
            # failed one, from the minority of the pollers: its properties
            # lack the load and the HTTP submit result, which would drop
            # the server from its rotates, and its client counts from
            # the statistics.
            props_stat = latest_ok if status == 'ok' else latest
            if props_stat:
                if 'props' in props_stat:
                    m['props'] = props_stat.get('props')
                if props_stat.get('props'):
                    props_any = props_stat.get('props')
            
            if latest:
                m['last_test'] = latest.get('last_test')
            
            if not 'props' in m and props_any != None:
                m['props'] = props_any
            
            if errors:
                m['errors'] = [[k, errors[k]] for k in errors]
            else:
                m['errors'] = []
            
            #if latest_ok:
            #    m['s_ok'] = latest_ok
            
            #if latest_fail:
            #    m['s_fail'] = latest_fail
            
            # retain some properties
            prev_state = self.red.getServerStatus(id)
            if not prev_state or status != prev_state.get('status') or not prev_state.get('last_change'):
                m['last_change'] = m.get('last_test')
            else:
                m['last_change'] = prev_state.get('last_change')
            
            # update availability statistics
            server = servers.get(id)
            if prev_state and 'last_test' in prev_state and 'last_test' in m:
                tdif = m['last_test'] - prev_state['last_test']
                m['avail_3'] = prev_state.get('avail_3')
                m['avail_30'] = prev_state.get('avail_30')
                    
                if server and server.get('out_of_service', False):
                    self.log.debug("server out_of_service, not updating availability stats")
                else:
                    if tdif > 0 and tdif < self.poll_interval * 3:
                        m['avail_3'], m['avail_30'] = self.red.updateAvail(id, tdif, m['status'] == 'ok')
                    else:
                        self.log.debug("tdif %d not good, using old availability stats", tdif)
            
            # calculate availability penalty for score
            availability_score = 0
            if 'avail_3' in m and m['avail_3'] != None and m['avail_3'] < 99.98:
                availability_score = min(math.log((100.0-m['avail_3'])*1000+1)*90, 500)
            
            # start off with arithmetic mean of scores... later, figure out
            # something more sensible
            if len(scores) > 0:
                m['score'] = score_sum / len(scores)
                if availability_score > 0:
                    m['score'] += availability_score
                    merged_scorebase['master'] = { "availability": [availability_score, "%.3f %%" % m['avail_3'] ] }
                if m['props']:
                    m['props']['score'] = m['score']
                # just for the heading on the merged scorebase table, this needs to have
                # all the score components
                merged_score_keys = {}
                for n in merged_scorebase:
                    for k in merged_scorebase[n]:
                        merged_score_keys[k] = 1
                m['merged_score_keys'] = sorted(merged_score_keys.keys())
            
            if merged_scorebase:
                m['merged_scorebase'] = merged_scorebase
            
            # Full feed port: needs to work from a majority of pollers, too.
            # Scored separately, but with the same availability penalty.
            if status == 'ok' and float(len(fullfeed_scores)) / len(status_set[id]) > 0.48:
                m['fullfeed_status'] = 'ok'
                m['fullfeed_score'] = sum(fullfeed_scores) / len(fullfeed_scores) + availability_score
                if m.get('props'):
                    m['props']['fullfeed_score'] = m['fullfeed_score']
            else:
                m['fullfeed_status'] = 'fail'
                if m.get('props'):
                    m['props'].pop('fullfeed_score', None)
            
            # IS2: the IS2 port needs to work from a majority of pollers, too.
            # The IS2 rotate uses the server's main score, the IS2 full feed
            # rotate the full feed score. The merged verdicts replace the
            # latest poller's own in the props shown on the web UI.
            if status == 'ok' and float(is2_count) / len(status_set[id]) > 0.48:
                m['is2_status'] = 'ok'
            else:
                m['is2_status'] = 'fail'
            if m['is2_status'] == 'ok' and m['fullfeed_status'] == 'ok' \
                    and float(fullfeed_is2_count) / len(status_set[id]) > 0.48:
                m['fullfeed_is2_status'] = 'ok'
            else:
                m['fullfeed_is2_status'] = 'fail'
            if m.get('props'):
                m['props']['is2'] = m['is2_status'] == 'ok'
                m['props']['fullfeed_is2'] = m['fullfeed_is2_status'] == 'ok'
            
            # store state in local database
            #self.log.debug("merged status for %s: %r", id, m)
            self.red.setServerStatus(id, m)
            
            # push statistics (through a buffer and thread) to graphite
            if server and self.send_metrics:
                graphite_sender = aprs2_graphite.GraphiteSender(self.log, "server." + server["id"])
                graphite_sender.send('merged_ok', 1 if m.get('status') == 'ok' else 0)
                
                for k in ('score', 'avail_3', 'fullfeed_score'):
                    if k in m:
                        graphite_sender.send('merged_' + k, m.get(k))
                
                if props_any:
                    for k in ('clients', 'rate_bytes_in', 'rate_bytes_out', 'rate_connects', 'worst_load',
                              'fullfeed_clients', 'fullfeed_load'):
                        if k in props_any:
                            graphite_sender.send(k, props_any.get(k))
        
        return merged
    
    def update_dns(self, servers, merged_status):
        """
        Update DNS to match the current merged status
        """
        
        # Fetch setup from database (maintaned by config manager thread)
        rotates = self.red.getRotates()
        
        # Which servers are taking part in one of the rotations
        participating_servers = {}
        
        for d in rotates:
            if d in self.unmanaged_rotates or d in self.derived_rotates:
                continue
            self.update_dns_rotate(d, rotates[d], merged_status, servers, participating_servers)
        
        if self.fullfeed_rotate:
            self.update_dns_derived(self.fullfeed_rotate, 'full feed', self.fullfeed_ok,
                'fullfeed_score', 'fullfeed_clients',
                rotates, merged_status, servers, participating_servers)
        
        if self.is2_rotate:
            self.update_dns_derived(self.is2_rotate, 'IS2', self.is2_ok,
                'score', 'clients',
                rotates, merged_status, servers, participating_servers)
        
        if self.fullfeed_is2_rotate:
            self.update_dns_derived(self.fullfeed_is2_rotate, 'IS2 full feed', self.fullfeed_is2_ok,
                'fullfeed_score', 'fullfeed_clients',
                rotates, merged_status, servers, participating_servers)
        
        # Push the addresses of individual servers
        self.update_dns_hosts(servers, merged_status)
        
        #self.log.debug("participating servers: %r", participating_servers)
        self.red.storeRotateStatus(participating_servers)
        
        self.update_total_stats(servers, merged_status)
    
    def rotate_eligible(self, domain, members, status, servers):
        """
        Figure out which members of a rotate are eligible for being in it.
        Returns (members_not_deleted, members_ok, members_ok_v4, members_ok_v6).
        """
        
        # which members are OK, and which of them have IPv4 or IPv6 addresses available
        members_not_deleted = [i for i in members
            if servers.get(i) and servers.get(i).get('deleted') != True]
        members_ok = [i for i in members_not_deleted
            if status.get(i) and status.get(i).get('status') == 'ok' and status.get(i).get('score') != None
            and status.get(i).get('props', {}).get('worst_load', 100) <= 80
            and servers.get(i).get('out_of_service') != True]
            
        
        members_ok_v4 = [i for i in members_ok if servers.get(i).get('ipv4')]
        members_ok_v6 = [i for i in members_ok if servers.get(i).get('ipv6')]
        
        # For the master rotate, we only accept servers which support HTTP submit on port 8080.
        if domain == self.master_rotate:
            members_ok_v4 = [i for i in members_ok_v4 if status.get(i).get('props', {}).get('submit-http-8080-ipv4')]
            # v6 polling for HTTP is not done currently, since for some reason
            # python-requests does not accept IPv6 literal addresses in an URL yet.
            # Just use the v4 polling result for now and assume IPv6 HTTP is OK.
            members_ok_v6 = [i for i in members_ok_v6 if status.get(i).get('props', {}).get('submit-http-8080-ipv4')]
        
        self.log.debug("Members: %r", members)
        self.log.debug("Members ok ip4: %r", members_ok_v4)
        self.log.debug("Members ok ip6: %r", members_ok_v6)
        
        return (members_not_deleted, members_ok, members_ok_v4, members_ok_v6)
    
    def update_dns_rotate(self, domain, domain_conf, status, servers, participating_servers):
        """
        Update a single DNS rotate
        """
        self.log.info("Processing rotate %s ...", domain)
        #self.log.debug("Checking rotate %s: %r", domain, domain_conf)
        
        members_not_deleted, members_ok, members_ok_v4, members_ok_v6 = \
            self.rotate_eligible(domain, domain_conf.get('members'), status, servers)
        
        if domain == self.master_rotate:
            fallback_cname = None
        else:
            fallback_cname = self.master_rotate
        
        if self.push_rotate(domain, members_ok_v4, members_ok_v6, 'score', fallback_cname,
                status, servers, participating_servers):
            self.store_rotate_stats(domain, members_ok, members_not_deleted, status)
    
    def fullfeed_ok(self, i, status):
        """
        Is the server eligible for the full feed rotate: a working full feed
        port, large enough, and not too full.
        """
        st = status.get(i)
        props = st.get('props', {})
        if st.get('fullfeed_status') != 'ok' or st.get('fullfeed_score') == None:
            return False
        if props.get('fullfeed_clients_max', 0) < self.fullfeed_min_clients:
            self.log.info("%s: full feed port accepts %d clients, minimum %d - skipping",
                i, props.get('fullfeed_clients_max', 0), self.fullfeed_min_clients)
            return False
        return props.get('fullfeed_load', 100) <= 80
    
    def is2_ok(self, i, status):
        """
        Is the server eligible for the IS2 rotate: the pollers found it
        serving IS2 clients. The IS2 clients use the ordinary client ports,
        so the server's main load limits apply as for the master rotate.
        """
        return status.get(i).get('is2_status') == 'ok'
    
    def fullfeed_is2_ok(self, i, status):
        """
        Is the server eligible for the IS2 full feed rotate: eligible for
        the full feed rotate, and the pollers found it serving IS2 full feed
        clients.
        """
        return status.get(i).get('fullfeed_is2_status') == 'ok' and self.fullfeed_ok(i, status)
    
    def update_dns_derived(self, domain, descr, eligible, score_key, clients_key,
            rotates, status, servers, participating_servers):
        """
        Update a rotate derived from the master rotate: the servers which are
        eligible for the master rotate, and for which eligible(id, status)
        is True. Ordered by the score in score_key. The rotate's client
        count statistic is summed from clients_key.
        """
        self.log.info("Processing %s rotate %s ...", descr, domain)
        
        master_conf = rotates.get(self.master_rotate)
        if not master_conf:
            self.log.error("Master rotate %s not configured, cannot set up %s rotate %s", self.master_rotate, descr, domain)
            return
        
        members_not_deleted, members_ok, members_ok_v4, members_ok_v6 = \
            self.rotate_eligible(self.master_rotate, master_conf.get('members'), status, servers)
        
        ok_v4 = [i for i in members_ok_v4 if eligible(i, status)]
        ok_v6 = [i for i in members_ok_v6 if eligible(i, status)]
        
        self.log.debug("%s ok ip4: %r", descr, ok_v4)
        self.log.debug("%s ok ip6: %r", descr, ok_v6)
        
        # There is no good fallback, other servers may not have the service.
        if self.push_rotate(domain, ok_v4, ok_v6, score_key, None,
                status, servers, participating_servers):
            self.store_rotate_stats(domain, list(set(ok_v4) | set(ok_v6)),
                list(set(members_ok_v4) | set(members_ok_v6)), status, clients_key=clients_key)
    
    def push_rotate(self, domain, members_ok_v4, members_ok_v6, score_key, fallback_cname,
            status, servers, participating_servers):
        """
        Pick the best-scoring eligible members of a rotate and push them to DNS.
        If there are no working servers, CNAME the rotate to fallback_cname,
        or leave DNS untouched if fallback_cname is None.
        Returns True if addresses were pushed.
        """
        
        # sort by score
        scored_order_v4 = sorted(members_ok_v4, key=lambda x:status.get(x).get(score_key))
        scored_order_v6 = sorted(members_ok_v6, key=lambda x:status.get(x).get(score_key))
        
        # Adjust the sizes of rotates: Number of entries * 0.55, so that
        # load balancing happens even in smaller rotates (the few servers with
        # the worst score are left out).
        v4_limit = int(round(len(scored_order_v4) * 0.55))
        v6_limit = int(round(len(scored_order_v6) * 0.55))
        
        # Maximum limit for the sizes of rotates
        # The DNS reply packet needs to be <= 512 bytes, since there are still
        # broken resolvers out there, which don't do EDNS or TCP.
        v4_limit = min(v4_limit, 8)
        v6_limit = min(v6_limit, 3)
        
        # Have at least 2 addresses in the rotate, anyway.
        v4_limit = max(v4_limit, 2)
        v6_limit = max(v6_limit, 2)
        
        limited_order_v4 = scored_order_v4[0:v4_limit]
        limited_order_v6 = scored_order_v6[0:v6_limit]
        
        self.log.info("Scored order ip4: %r", [(i, '%.1f' % status.get(i).get(score_key)) for i in limited_order_v4])
        self.log.info("Left out     ip4: %r", [(i, '%.1f' % status.get(i).get(score_key)) for i in scored_order_v4[v4_limit:]])
        self.log.info("Scored order ip6: %r", [(i, '%.1f' % status.get(i).get(score_key)) for i in limited_order_v6])
        self.log.info("Left out     ip6: %r", [(i, '%.1f' % status.get(i).get(score_key)) for i in scored_order_v6[v6_limit:]])
        
        if len(limited_order_v4) < 1:
            if fallback_cname == None:
                self.log.error("Ouch! Rotate %s has no working servers - not doing anything!", domain)
                return False
            
            self.log.info("VERDICT %s: No working servers, CNAME %s", domain, fallback_cname)
            self.dns_push(domain, domain, cname=fallback_cname)
            return False
        
        for i in list(set(limited_order_v4) | set(limited_order_v6)):
            h = participating_servers.get(i)
            if h:
                h[domain] = 1
            else:
                participating_servers[i] = { domain: 1 }
        
        # Addresses to use, ordered by score
        v4_addrs = [servers.get(i).get('ipv4') for i in limited_order_v4]
        v6_addrs = [servers.get(i).get('ipv6') for i in limited_order_v6]
        
        self.dns_push(domain, domain, v4_addrs=v4_addrs, v6_addrs=v6_addrs)
        
        return True

    def update_total_stats(self, servers, status):
        """
        Calculate and store statistics for the whole server set
        """
    
        # which servers are OK
        members = servers.keys()
        members_not_deleted = [i for i in members
            if servers.get(i) and servers.get(i).get('deleted') != True]
        members_ok = [i for i in members_not_deleted
            if status.get(i) and status.get(i).get('status') == 'ok' and status.get(i).get('score') != None
            and servers.get(i).get('out_of_service') != True]
        
        self.store_rotate_stats('total', members_ok, members_not_deleted, status)
        
    def store_rotate_stats(self, domain, members_ok, members_not_deleted, status, clients_key='clients'):
        """
        Calculate and store some statistics for a rotate
        """
        total_clients = rate_bytes_in = rate_bytes_out = 0
        for i in members_ok:
            p = status.get(i).get('props', {})
            total_clients += p.get(clients_key, 0)
            rate_bytes_in += p.get('rate_bytes_in', 0)
            rate_bytes_out += p.get('rate_bytes_out', 0)
            
        self.log.info("%s: %d clients on %d/%d servers, total data rate %.0f/%.0f bytes/sec in/out",
            domain, total_clients, len(members_ok), len(members_not_deleted), rate_bytes_in, rate_bytes_out)
        self.red.storeRotateStats(domain, {
            'clients': total_clients,
            'servers_ok': len(members_ok), 'servers': len(members_not_deleted),
            'rate_bytes_out': rate_bytes_out,
            'rate_bytes_in': rate_bytes_in
        })
    
    def update_dns_hosts(self, servers, merged_status):
        """
        Push the addresses of individual servers to DNS
        """
        
        # which FQDNs should go in DNS, and which addresses for them
        names = {}
        # Which FQDNs should go in DNS, with CNAME pointing to rotate
        names_cnamed = {}
        # Which FQDNs should be removed from DNS
        names_deleted = {}
        
        for s in servers:
            serv = servers[s]
            #self.log.debug('Updating server %s: %r', s, serv)
            
            # TODO - use correct domain part!
            fqdn = serv.get('host') + '.' + serv.get('domain', '.')
            
            # Hubs are not pointed to the rotate when they are out of service
            # or failing: the servers connecting to a hub by its name would
            # end up on some other server. A deleted hub is removed from DNS.
            is_hub = 'hubs.aprs2.net' in serv.get('member')
            
            if is_hub and serv.get('deleted'):
                names_deleted[fqdn] = 1
            elif (serv.get('out_of_service') or serv.get('deleted') or merged_status.get(s, {}).get('status') != 'ok') and not is_hub:
                names_cnamed[fqdn] = 1
                if fqdn.startswith('t2poll'):
                    self.log.error('Oops, marking %s CNAMED: %r', fqdn, serv)
            else:
                if not fqdn in names:
                    names[fqdn] = { 'v4': [], 'v6': [] }
                    
                if serv.get('ipv4'):
                    names[fqdn]['v4'].append(serv.get('ipv4'))
                if serv.get('ipv6'):
                    names[fqdn]['v6'].append(serv.get('ipv6'))
        
        for fqdn in names:
            self.dns_push(fqdn, fqdn, v4_addrs=names[fqdn]['v4'], v6_addrs=names[fqdn]['v6'])
        
        # Add CNAMEs to rotate, but only for names which did not get A records
        for fqdn in names_cnamed:
            if fqdn not in names:
                if fqdn.startswith('t2poll-'):
                    self.log.error('Oops, trying to do a CNAME for a t2poll server!')
                else:
                    self.dns_push(fqdn, fqdn, cname=self.master_rotate)
        
        # Remove the names of deleted hubs, unless another server uses the name
        for fqdn in names_deleted:
            if fqdn not in names and fqdn not in names_cnamed:
                # no addresses and no CNAME: the name's records are deleted
                self.dns_push(fqdn, fqdn)
        
    def dns_pick_zone(self, fqdn):
        """
        Figure out which zone to update, based on FQDN: the longest of
        the managed zones the name is in, so that a name in a subzone
        goes in the subzone when its parent zone is managed, too.
        """
        
        zone = None
        for z in self.dns_zones:
            if fqdn.endswith('.' + z) and (zone == None or len(z) > len(zone)):
                zone = z
        
        return zone
    
    def dns_apply_zone_override(self, zone, fqdn):
        """
        Apply the testing zone override, if configured: return the zone to
        update and the FQDN within it. Without an override, or if the FQDN
        is not in a managed zone, both are returned as they are.
        """
        if not self.dns_zone_override or zone == None:
            return zone, fqdn
        
        name = fqdn[:-(len(zone) + 1)]
        return self.dns_zone_override, name + '.' + self.dns_zone_override

    def dns_push_txt(self, fqdn, value):
        """
        Push a single TXT record, replacing whatever the name had before.
        Used for the failover heartbeat, so this is not deduplicated through
        the update cache: the value changes on every round.
        """
        logid = 'heartbeat'
        
        # look up the zone file to update
        zone = self.dns_pick_zone(fqdn)
        if zone == None:
            self.log.info("DNS push [%s]: %s is not in a managed zone, not updating", logid, fqdn)
            return True
        
        zone, fqdn = self.dns_apply_zone_override(zone, fqdn)
        self.log.info("DNS pushing [%s]: %s: TXT %s", logid, fqdn, value)
        
        ok = True
        if self.dns_master and self.dns_keyring:
            ok = self.dns_push_bind(logid, zone, fqdn, txt=value, ttl=self.failover_record_ttl) and ok
        
        if self.dns_cloudflare:
            ok = self.dns_cloudflare.dns_push(logid, zone, fqdn, txt=value, ttl=self.failover_record_ttl) and ok
        
        return ok
    
    def dns_push(self, logid, fqdn, v4_addrs = [], v6_addrs = [], cname = None):
        """
        Push a set of A and AAAA records to the DNS, but only if they've
        changed. Returns False if the push was attempted and failed on any
        backend; a failed push is retried on the next round.
        """
        # Only push updates if DNS server is configured
        if not self.dns_zones:
            return True
            
        # check if there are any changes, sort the addresses first so that
        # scoring order changes do not cause cache misses
        v4_addrs = sorted(v4_addrs)
        v6_addrs = sorted(v6_addrs)
        if cname != None:
            cache_key = "CNAME " + cname
            v4_addrs = v6_addrs = []
        else:
            cache_key = ' '.join(v4_addrs) + ' ' + ' '.join(v6_addrs)
        
        if self.dns_update_cache.get(fqdn) == cache_key:
            #self.log.info("DNS push [%s]: %s - no changes", logid, fqdn)
            return True
        
        # look up the zone file to update
        zone = self.dns_pick_zone(fqdn)
        if zone == None:
            self.log.info("DNS push [%s]: %s is not in a managed zone, not updating", logid, fqdn)
            return True
        
        cache_fqdn = fqdn
        zone, fqdn = self.dns_apply_zone_override(zone, fqdn)
        self.log.info("DNS pushing [%s]: %s: %s", logid, fqdn, cache_key)
        
        self.dns_push_attempts += 1
        ok = True
        if self.dns_master and self.dns_keyring:
            ok = self.dns_push_bind(logid, zone, fqdn, v4_addrs, v6_addrs, cname) and ok
        
        if self.dns_cloudflare:
            ok = self.dns_cloudflare.dns_push(logid, zone, fqdn, v4_addrs, v6_addrs, cname, ttl=self.dns_ttl) and ok
        
        if ok:
            # remember what is in the DNS now, so that the same records are
            # not pushed again; a failed push is retried on the next round
            self.dns_update_cache[cache_fqdn] = cache_key
        else:
            self.dns_push_failures += 1
        
        return ok

    def dns_push_bind(self, logid, zone, fqdn, v4_addrs = [], v6_addrs = [], cname = None, txt = None, ttl = None):
        """
        Push a set of changes to a BIND nameserver using the regular DNS protocol.
        The name's old records are deleted and replaced with either a CNAME,
        a TXT record, or a set of A and AAAA records. Returns True if the
        server accepted the update.
        """
        if ttl == None:
            ttl = self.dns_ttl
        
        # add a dot to make sure bind doesn't add the zone name in the end
        fqdn = fqdn + '.'
        
        update = dns.update.Update(zone, keyring=self.dns_keyring, keyalgorithm="hmac-sha256")
        update.delete(fqdn)
        if cname != None:
            update.add(fqdn, ttl, 'cname', cname + '.')
        elif txt != None:
            # quote, so that the whole value becomes one character string
            update.add(fqdn, ttl, 'txt', '"' + txt.replace('\\', '\\\\').replace('"', '\\"') + '"')
        else:
            for a in v4_addrs:
                update.add(fqdn, ttl, 'a', a)
            for a in v6_addrs:
                update.add(fqdn, ttl, 'aaaa', a)
        
        try:
            response = dns.query.tcp(update, self.dns_master, timeout=10)
        except socket.error as e:
            self.log.error("DNS push [%s]: update error, cannot connect to DNS master: %r", logid, e)
            return False
        except dns.tsig.PeerBadKey as e:
            self.log.error("DNS push [%s]: update error, DNS master does not accept our key: %r", logid, e)
            return False
        except Exception as e:
            self.log.error("DNS push [%s]: update error: %r", logid, e)
            return False
        
        rcode = dns.rcode.from_flags(response.flags, response.ednsflags)
        if rcode != dns.rcode.NOERROR:
            self.log.error("DNS push [%s]: Sent %s: %s - update refused: %s / %s", logid, zone, fqdn,
                dns.opcode.to_text(dns.opcode.from_flags(response.flags)), dns.rcode.to_text(rcode))
            return False
        
        self.log.info("DNS push [%s]: Sent %s: %s - response: %s / %s", logid, zone, fqdn,
            dns.opcode.to_text(dns.opcode.from_flags(response.flags)), dns.rcode.to_text(rcode))
        
        return True
    
    def poll(self):
        """
        Do a single polling round
        """
        
        # Fetch full status JSON from all pollers, ignoring
        # pollers which appear to be faulty
        status_set = self.fetch_full_status()
        
        # If no server status is available from any of the pollers, throw
        # in the towel so that we won't CNAME all servers to rotate
        if not status_set:
            self.log.error("Failed to get any server status information - no pollers reachable?")
            return
        
        # Fetch setup from database (maintaned by config manager thread)
        servers = self.red.getServers()
        
        # Merge status JSONs, ignoring old polling results for individual servers,
        # figure out per-server "final score"
        merged_status = self.merge_status(servers, status_set)
        
        # Push current DNS status to the master, if it has changed. With
        # failover configured, the backup instance only does this while the
        # primary's heartbeat is stale, and the primary writes the heartbeat
        # after a successful round.
        if self.failover_this_is_active():
            self.dns_push_attempts = 0
            self.dns_push_failures = 0
            self.update_dns(servers, merged_status)
            if self.failover:
                # The heartbeat goes to the same DNS as the rotates, so it
                # is written as long as at least half of the pushes
                # attempted this round succeeded. With nothing to push, the
                # round counts as successful.
                if self.dns_push_failures * 2 > self.dns_push_attempts:
                    self.log.warning("Failover: %d of %d DNS pushes failed this round, not writing the heartbeat",
                        self.dns_push_failures, self.dns_push_attempts)
                elif self.failover.update_record(update_callback=self.dns_push_txt):
                    self.failover_heartbeat_written()
        
        self.red.sendDnsStatusMessage({ 'reload': 'full' })

    def failover_this_is_active(self):
        """
        Should this instance update DNS on this round? With failover
        configured, the DNS update cache is cleared whenever the other
        instance may have written the records in between: on every
        active/passive transition, and when the previous round ran so long
        ago that the backup may have taken over while this instance was
        stalled. All records are then pushed again. A primary which kept
        running but did not get its heartbeat written is handled in
        failover_heartbeat_written().
        """
        if not self.failover:
            return True
        
        now = time.monotonic()
        if self.failover_last_round != None and now - self.failover_last_round > self.failover_timeout:
            self.log.warning("Failover: previous round was %d seconds ago, clearing the DNS update cache",
                now - self.failover_last_round)
            self.dns_update_cache = {}
        self.failover_last_round = now
        
        active = self.failover.this_is_active()
        if active != self.failover_was_active:
            if self.failover_was_active != None:
                self.log.info("Failover: state changed, clearing the DNS update cache")
            self.dns_update_cache = {}
            self.failover_was_active = active
        
        return active
    
    def failover_heartbeat_written(self):
        """
        The primary wrote the heartbeat successfully. If the previous
        successful write was so long ago that the backup may have taken
        over in between, the backup may have changed records which this
        instance still has in its DNS update cache, even though this
        instance kept running its rounds: the heartbeat is not written
        when most of the pushes of a round fail, or when writing the
        heartbeat itself fails. Clear the cache, so that the next round
        pushes all records again.
        """
        now = time.monotonic()
        if self.failover_last_heartbeat != None and now - self.failover_last_heartbeat >= self.failover_timeout:
            self.log.warning("Failover: previous heartbeat was written %d seconds ago, clearing the DNS update cache",
                now - self.failover_last_heartbeat)
            self.dns_update_cache = {}
        self.failover_last_heartbeat = now
    
    def loop(self):
        """
        Main DNS driver loop
        """
        
        while True:
            self.poll_round()
            time.sleep(self.poll_interval)
    
    def poll_round(self):
        """
        Do a single polling round, surviving whatever goes wrong in it. A
        failed round is logged and the next one runs as usual: exiting
        would only make the driver start again with an empty DNS update
        cache, and push every record again.
        """
        try:
            self.poll()
        except Exception:
            self.log.exception("Polling round failed")


if __name__ == '__main__':
    cfgfile = 'poller.conf'
    if len(sys.argv) > 1:
        cfgfile = sys.argv[1]
    
    driver = DNSDriver(cfgfile)
    driver.loop()


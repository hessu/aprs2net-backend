
import ipaddress

import CloudFlare
import requests

CF_COMMENT = "aprs2-dynamic"

# Timeout for a single Cloudflare API request, seconds: (connect, read).
CF_REQUEST_TIMEOUT = (10, 20)

class TimeoutSession(requests.Session):
    """
    A requests session which applies a default timeout to requests made
    without one. The Cloudflare client only got a request timeout option in
    2.12, and the distribution packages are older than that: without a
    timeout a stalled API connection blocks the DNS driver forever.
    """
    def request(self, method, url, **kwargs):
        if kwargs.get('timeout') is None:
            kwargs['timeout'] = CF_REQUEST_TIMEOUT
        return super().request(method, url, **kwargs)

def normalize_addr(addr):
    """
    The canonical text form of an IP address, for comparing addresses: the
    API returns IPv6 addresses in lower case with zeros compressed, however
    they were written when the record was created. Something which is not
    an IP address is returned as it is.
    """
    try:
        return str(ipaddress.ip_address(addr.strip()))
    except (ValueError, AttributeError):
        return addr

def api_error_str(e):
    """
    Describe a failed API call for the log. Any exception counts as a failed
    call, not only CloudFlareAPIError: depending on its version, the client
    lets others through, such as a requests HTTPError for a 5xx response.
    A failed API call must never take the DNS driver down.
    """
    if isinstance(e, CloudFlare.exceptions.CloudFlareAPIError):
        return "%d %s" % (int(e), e)
    return repr(e)

class aprs2cf:
    def __init__(self, log, token, zones):
        self.log = log
        self.zones = zones
        
        # the token is a secret, keep it out of the log
        self.log.info("Cloudflare init")
        self.cf = CloudFlare.CloudFlare(token=token)
        
        # Give the client a session which has a timeout, instead of letting
        # it create its own on the first request. This works with all 2.x
        # client versions; refuse to run if the client's internals have
        # changed, rather than silently running without a timeout.
        network = getattr(getattr(self.cf, '_base', None), 'network', None)
        if network is None or getattr(network, 'session', False) is not None:
            raise RuntimeError("Cloudflare client: cannot set up a request timeout, unsupported client version?")
        network.session = TimeoutSession()
        
        self.zone_ids = {
            'aprs.is': 'f49d2d125fdb4eb470041a8d218966ba',
            'aprs2.net': 'd7c9ec1d772da32eefdb89f962788913',
        }
        
    def dns_push(self, logid, zone, fqdn, v4_addrs = [], v6_addrs = [], cname = None, txt = None, ttl = None):
        """
        Make the name hold the given records. Returns True if all API calls
        succeeded, False if any of them failed. With a ttl given, the
        records are created with it, and existing records which have
        another TTL are updated; without one, new records get Cloudflare's
        automatic TTL and the TTLs of existing records are left alone.
        """
        self.push_errors = 0
        
        use_zone = zone
        zone_id = self.zone_ids.get(use_zone)
        if zone_id == None:
            self.log.error("DNS push [%s]: no zone id known for cloudflare zone %s, not updating %s", logid, use_zone, fqdn)
            return False
        
        trim_end = '.' + zone
        if not fqdn.endswith(trim_end):
            # cutting the zone off the end would leave some other name
            self.log.error("DNS push [%s]: FQDN %s does not end with zone %s, not updating", logid, fqdn, trim_end)
            return False
        name = fqdn[0:len(trim_end)*-1]
        self.log.info("Updating %r in zone %r", name, use_zone)

        if cname and (v4_addrs or v6_addrs):
            raise ValueError("CNAME and other data")
        if txt != None and (cname or v4_addrs or v6_addrs):
            raise ValueError("TXT and other data")
        
        # Addresses are compared, and created, in their canonical form.
        # An address given twice, in the same form or in another, is
        # one record.
        v4_addrs = list(dict.fromkeys(normalize_addr(a) for a in v4_addrs))
        v6_addrs = list(dict.fromkeys(normalize_addr(a) for a in v6_addrs))

        fqdn_query = name + "." + use_zone
        old_records = []
        try:
            old_records = self.cf.zones.dns_records.get(zone_id, params={"name": fqdn_query})
        except Exception as e:
            self.log.error("Failed to fetch existing CF DNS record %s: %s", name, api_error_str(e))
            return False

        self.log.info("Existing record: %r", old_records)
        existing_a = {}
        existing_aaaa = {}
        existing_cname = {}
        existing_txt = {}
        existing_ttl = {}
        for r in old_records:
            existing_ttl[r["id"]] = r.get('ttl')
            type = r.get('type')
            if type == 'A':
                existing_a[normalize_addr(r["content"])] = r["id"]
            elif type == 'AAAA':
                existing_aaaa[normalize_addr(r["content"])] = r["id"]
            elif type == 'CNAME':
                existing_cname[r["content"]] = r["id"]
            elif type == 'TXT':
                # the API may return TXT content wrapped in quotes
                existing_txt[r["content"].strip('"')] = r["id"]

        if txt != None:
            self.dns_push_txt(zone_id, fqdn_query, name, txt, ttl, old_records, existing_txt)
            return self.push_errors == 0

        def make_record(type, content):
            record = {'name': name, 'type': type, 'content': content, 'comment': CF_COMMENT}
            if ttl != None:
                record['ttl'] = ttl
            return record
        
        records_required = []
        # existing records which are fine otherwise, but have the wrong TTL: (id, record)
        ttl_updates = []
        
        def check_ttl(type, content, record_id):
            if ttl != None and existing_ttl.get(record_id) != ttl:
                self.log.info("%s %s %s has TTL %r - should be %r", fqdn_query, type, content, existing_ttl.get(record_id), ttl)
                ttl_updates.append((record_id, make_record(type, content)))
        
        for v4_addr in v4_addrs:
            if v4_addr not in existing_a:
                records_required.append(make_record('A', v4_addr))
                self.log.info("%s should add A %s", fqdn_query, v4_addr)
            else:
                self.log.info("%s already has A %s", fqdn_query, v4_addr)
                check_ttl('A', v4_addr, existing_a[v4_addr])
        for v6_addr in v6_addrs:
            if v6_addr not in existing_aaaa:
                records_required.append(make_record('AAAA', v6_addr))
                self.log.info("%s should add AAAA %s", fqdn_query, v6_addr)
            else:
                self.log.info("%s already has AAAA %s", fqdn_query, v6_addr)
                check_ttl('AAAA', v6_addr, existing_aaaa[v6_addr])
        if cname:
            if cname not in existing_cname:
                records_required = [make_record('CNAME', cname)]
                self.log.info("%s should add CNAME %s", fqdn_query, cname)
            else:
                self.log.info("%s already has CNAME %s", fqdn_query, cname)
                check_ttl('CNAME', cname, existing_cname[cname])

        ids_to_delete = []
        if not cname and existing_cname:
            ids_to_delete.extend(existing_cname.values())

        for a in existing_a:
            if a not in v4_addrs:
                self.log.info("%s has %s - should delete", fqdn_query, a)
                ids_to_delete.append(existing_a[a])
                
        for aaaa in existing_aaaa:
            if aaaa not in v6_addrs:
                self.log.info("%s has %s - should delete", fqdn_query, aaaa)
                ids_to_delete.append(existing_aaaa[aaaa])

        if cname and records_required:
            # delete all but one record and replace one with the CNAME:
            record_required = records_required[0]
            if len(old_records) > 1:
                for rec in old_records[1:]:
                    try:
                        r = self.cf.zones.dns_records.delete(zone_id, rec['id'])
                    except Exception as e:
                        self.log.error("Failed to delete CF DNS record %s %s %s: %s", fqdn_query, rec['type'], rec['content'], api_error_str(e))
                        self.push_errors += 1
            if old_records:
                self.log.info("%s: replacing id %s with CNAME %r", fqdn_query, old_records[0]['id'], record_required)
                try:
                    r = self.cf.zones.dns_records.put(zone_id, old_records[0]['id'], data=record_required)
                except Exception as e:
                    self.log.error("Failed to replace record CF DNS %s with CNAME %s: %s", fqdn_query, cname, api_error_str(e))
                    self.push_errors += 1
            else:
                self.log.info("%s: inserting CNAME %r", fqdn_query, record_required)
                try:
                    r = self.cf.zones.dns_records.post(zone_id, data=record_required)
                except Exception as e:
                    self.log.error("Failed to create record CF DNS %s CNAME %s: %s", fqdn_query, cname, api_error_str(e))
                    self.push_errors += 1
            return self.push_errors == 0

        if ids_to_delete:
            self.log.info("%s records to delete: %r", fqdn_query, ids_to_delete)

        for record in records_required:
            if ids_to_delete:
                # replace one of the old records
                id_to_replace = ids_to_delete.pop(0)
                self.log.info("%s: replacing id %s with %r", fqdn_query, id_to_replace, record)
                try:
                    r = self.cf.zones.dns_records.put(zone_id, id_to_replace, data=record)
                except Exception as e:
                    self.log.error("Failed to replace record CF DNS %s: %s", fqdn_query, api_error_str(e))
                    self.push_errors += 1
            else:
                self.log.info("%s: inserting %r", fqdn_query, record)
                try:
                    r = self.cf.zones.dns_records.post(zone_id, data=record)
                except Exception as e:
                    self.log.error("Failed to create record CF DNS %s: %s", fqdn_query, api_error_str(e))
                    self.push_errors += 1
        
        for record_id, record in ttl_updates:
            self.log.info("%s: updating TTL of id %s: %r", fqdn_query, record_id, record)
            try:
                r = self.cf.zones.dns_records.put(zone_id, record_id, data=record)
            except Exception as e:
                self.log.error("Failed to update TTL of CF DNS record %s %s: %s", fqdn_query, record_id, api_error_str(e))
                self.push_errors += 1
        
        for record_id in ids_to_delete:
            self.log.info("%s: deleting %r", fqdn_query, record_id)
            try:
                r = self.cf.zones.dns_records.delete(zone_id, record_id)
            except Exception as e:
                self.log.error("Failed to delete CF DNS record %s %s: %s", fqdn_query, record_id, api_error_str(e))
                self.push_errors += 1
        
        return self.push_errors == 0
    
    def dns_push_txt(self, zone_id, fqdn_query, name, txt, ttl, old_records, existing_txt):
        """
        Make the name hold exactly one TXT record with the given content:
        replace one of the old records with it, or create it, and delete
        the rest.
        """
        record = {'name': name, 'type': 'TXT', 'content': txt, 'comment': CF_COMMENT}
        if ttl != None:
            record['ttl'] = ttl
        
        keep_id = None
        if txt in existing_txt:
            keep_id = existing_txt[txt]
            self.log.info("%s already has TXT %r", fqdn_query, txt)
        elif old_records:
            keep_id = old_records[0]['id']
            self.log.info("%s: replacing id %s with TXT %r", fqdn_query, keep_id, txt)
            try:
                r = self.cf.zones.dns_records.put(zone_id, keep_id, data=record)
            except Exception as e:
                self.log.error("Failed to replace record CF DNS %s with TXT: %s", fqdn_query, api_error_str(e))
                self.push_errors += 1
                return
        else:
            self.log.info("%s: inserting TXT %r", fqdn_query, txt)
            try:
                r = self.cf.zones.dns_records.post(zone_id, data=record)
            except Exception as e:
                self.log.error("Failed to create record CF DNS %s TXT: %s", fqdn_query, api_error_str(e))
                self.push_errors += 1
            return
        
        for rec in old_records:
            if rec['id'] == keep_id:
                continue
            self.log.info("%s: deleting %s %s %r", fqdn_query, rec['id'], rec['type'], rec['content'])
            try:
                r = self.cf.zones.dns_records.delete(zone_id, rec['id'])
            except Exception as e:
                self.log.error("Failed to delete CF DNS record %s %s %s: %s", fqdn_query, rec['type'], rec['content'], api_error_str(e))
                self.push_errors += 1



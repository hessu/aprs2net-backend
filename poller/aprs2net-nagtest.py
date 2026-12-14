#!/usr/bin/python3

"""
Nagios service check for a single aprs2.net server: reports the merged
status the DNS driver has stored for the server in redis.
"""

import sys

import aprs2_redis

RET_OK = 0
RET_WARNING = 1
RET_CRITICAL = 2
RET_UNKNOWN = 3


def dur_str(i):
    """
    A duration of i seconds as days, hours, minutes and seconds: 1d2h3m4s
    """
    # Whole seconds: rounding the seconds left over at the end would print
    # 3599.6 as 59m60s
    i = int(i)
    s = ''
    
    if i >= 86400:
        d = i // 86400
        i -= d * 86400
        s += '%dd' % d
        
    if i >= 3600:
        d = i // 3600
        i -= d * 3600
        s += '%dh' % d
        
    if i >= 60:
        d = i // 60
        i -= d * 60
        s += '%dm' % d
        
    if i > 0 or s == '':
        s += '%ds' % i
    
    return s


class NagiosTest:
    """
    aprs2.net nagios service test
    """
    def __init__(self):
        # redis client
        self.red = aprs2_redis.APRS2Redis(db=1)

    def check(self, id):
        """
        Check the status of a server. Returns the nagios return code and
        the status line to print.
        """
        s = self.red.getServerStatus(id)
        ret = RET_UNKNOWN
        
        result_prefix = 'IS UNKNOWN'
        result_suffix = []
        
        if s == None:
            ret = RET_UNKNOWN
            result_prefix = 'IS server not known'
            result_suffix.append('%s not in redis database' % id)
        elif s.get('status') == 'ok':
            ret = RET_OK
            result_prefix = 'IS OK'
            
            props = s.get('props') or {}
            if 'clients' in props:
                result_suffix.append('%d clients' % props.get('clients', -1))
            if 'uptime' in props:
                result_suffix.append('uptime %s' % dur_str(props.get('uptime', 0)))
            if 'soft' in props:
                result_suffix.append('%s %s' % (props.get('soft'), props.get('vers', '')))
            
        elif s.get('status') == 'fail':
            ret = RET_CRITICAL
            result_prefix = 'IS CRITICAL'
            for e in s.get('errors', []):
                code, msg = e
                result_suffix.append(msg)
        
        return ret, "%s - %s" % (result_prefix, ', '.join(result_suffix))


def main(argv):
    if len(argv) < 2:
        print("Usage: aprs2net-nagtest T2SERVERID")
        return RET_WARNING
    
    try:
        ret, line = NagiosTest().check(argv[1])
    except Exception as e:
        # A check which cannot be done is UNKNOWN for nagios. A traceback
        # would exit with 1, a WARNING.
        ret, line = RET_UNKNOWN, 'IS UNKNOWN - status check failed: %r' % (e,)
    
    print(line)
    return ret


if __name__ == '__main__':
    sys.exit(main(sys.argv))

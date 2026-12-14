#!/usr/bin/python3

import time
import logging
import logging.config
import configparser
import sys
import os

import aprs2_config

# All configuration variables need to be strings originally.
CONFIG_SECTION = 'nagios'
DEFAULT_CONF = {
    # Server polling interval
    'poll_interval': '120',
    
    # Portal URL for downloading configs
    'portal_servers_url': 'https://portal-url.example.com/blah',
    
    # Client certificate and key for the portal, optional
    'client_key': '',
    'client_cert': '',
    # User name and password for logging in to the portal, optional
    'client_user': '',
    'client_pass': '',
    
    # Servers whose ID starts with one of these comma-separated prefixes
    # are left out of the nagios configuration
    'ignored_serverid_prefixes': '',
}

class NagiosDriver:
    """
    aprs2.net nagios configuration driver
    """
    def __init__(self, config_file='poller.conf'):
        # read logging config file
        logging.config.fileConfig(config_file)
        logging.Formatter.converter = time.gmtime
        
        self.log = logging.getLogger('nagios')
        self.log.info("Starting up")
        
        # read configuration
        self.config = configparser.ConfigParser()
        self.config.add_section(CONFIG_SECTION)
        
        for option, value in DEFAULT_CONF.items():
            self.config.set(CONFIG_SECTION, option, value)
            
        self.config.read(config_file)
        
        self.poll_interval = self.config.getint(CONFIG_SECTION, 'poll_interval')
        
        self.client_key = self.config.get(CONFIG_SECTION, 'client_key') or None
        self.client_cert = self.config.get(CONFIG_SECTION, 'client_cert') or None
        self.client_user = self.config.get(CONFIG_SECTION, 'client_user') or None
        self.client_pass = self.config.get(CONFIG_SECTION, 'client_pass') or None
        
        # The file to write, required
        self.write_nagios_config = self.config.get(CONFIG_SECTION, 'write_nagios_config')
        
        # An empty prefix would match, and ignore, every server
        self.ignored_serverid_prefixes = [p.strip()
            for p in self.config.get(CONFIG_SECTION, 'ignored_serverid_prefixes').split(',') if p.strip()]
        
        credentials = None
        if self.client_cert:
            credentials = (self.client_cert, self.client_key) if self.client_key else self.client_cert
        
        self.config_manager = aprs2_config.ConfigManager(logging.getLogger('config'),
            None,
            self.config.get(CONFIG_SECTION, 'portal_servers_url'),
            None,
            None,
            credentials = credentials)
        
    def poll(self):
        """
        Do a single polling round. Returns True if a new nagios
        configuration was written.
        """
        
        session = None
        if self.client_user and self.client_pass:
            session = self.config_manager.login(self.client_user, self.client_pass)
            if session == None:
                return False
        
        self.log.info("Fetching current server list from portal...")
        
        j, new_etag = self.config_manager.fetch_config(self.config_manager.portal_servers_url, session=session)
        if j == False:
            return False
        
        if not self.process_config(j):
            return False
        
        # Only remember the etag once the configuration has been written,
        # so that a config which failed to get written is downloaded and
        # processed again on the next round.
        self.config_manager.config_etag = new_etag
        
        return True
    
    def process_config(self, conf):
        """
        Update nagios config. Returns True if it was written.
        """
        
        if not isinstance(conf, dict):
            self.log.error("Portal: server list JSON is not an object, ignoring it")
            return False
        
        host_defs = []
        ids = []
        alert_recipients = {}
        
        for id in conf:
            ign = False
            for i in self.ignored_serverid_prefixes:
                if id.startswith(i):
                    ign = True
            if ign:
                continue
            
            s = conf.get(id)
            ipv4 = s.get('ipv4')
            if ipv4 == None:
                continue
            
            if s.get('deleted') == True:
                continue
                
            contact_groups = [ 't2-obsessed' ]
            
            if s.get('email_alerts'):
                em = s.get('email')
                if em:
                    alert_recipients[id] = (em)
                    st = "define contact {\n" \
                       + "    contact_name sysop_%s\n" \
                       + "    alias Sysop of %s\n" \
                       + "    service_notification_period 24x7\n" \
                       + "    host_notification_period        24x7\n" \
                       + "    service_notification_options    w,u,c,r,f\n" \
                       + "    host_notification_options       d,r,f\n" \
                       + "    service_notification_commands   notify-service-by-email\n" \
                       + "    host_notification_commands      notify-host-by-email\n" \
                       + "    email %s\n" \
                       + "}\n"
                       
                    st += "define contactgroup {\n" \
                       + "    contactgroup_name sysops_%s\n" \
                       + "    alias Sysops of %s\n" \
                       + "    members sysop_%s\n" \
                       + "}\n"
                       
                    st = st % (id, id, em, id, id, id)
                    host_defs.append(st)
                    contact_groups.append('sysops_%s' % id)
            
            st = "define host {\n" \
                + "    use t2server-host\n" \
                + "    host_name %s\n" \
                + "    address %s\n" \
                + "    contact_groups %s\n" \
                + "}\n"
            st = st % (id, ipv4, ",".join(contact_groups))
            
            host_defs.append(st)
            ids.append(id)
        
        s = "define hostgroup {\n" \
          + "    hostgroup_name t2-is-servers\n" \
          + "    alias T2 APRS-IS servers\n" \
          + "    members %s\n" \
          + "}\n"
        
        host_defs.append(s % ",".join(ids))
        
        return self.write_out(host_defs, alert_recipients)
        
    def write_out(self, host_defs, alert_recipients):
        """
        Write a nagios configuration: to a temporary file first, which then
        replaces the old configuration. Returns True if it was written.
        """
        
        self.log.info("Writing out a new configuration: %s", self.write_nagios_config)
        
        tmpf = "%s.tmp" % self.write_nagios_config
        
        try:
            with open(tmpf, 'w', encoding='UTF-8') as f:
                f.write("\n".join(host_defs))
        except IOError as e:
            self.log.error("Failed to write to %s: %s", tmpf, e)
            return False
        
        try:
            os.rename(tmpf, self.write_nagios_config)
        except IOError as e:
            self.log.error("Failed to rename %s to %s: %s", tmpf, self.write_nagios_config, e)
            return False
        
        return True
        
    def loop(self):
        """
        Main Nagios driver loop
        """
        
        while True:
            self.poll_round()
            time.sleep(self.poll_interval)
    
    def poll_round(self):
        """
        Do a single polling round, surviving whatever goes wrong in it,
        such as a server list of an unexpected shape. The old nagios
        configuration stays in effect, and the next round runs as usual.
        """
        try:
            self.poll()
        except Exception:
            self.log.exception("Polling round failed")


if __name__ == '__main__':
    cfgfile = 'poller.conf'
    if len(sys.argv) > 1:
        cfgfile = sys.argv[1]
    
    driver = NagiosDriver(cfgfile)
    driver.loop()

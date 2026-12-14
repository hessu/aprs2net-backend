
import queue
import threading
import time

import graphitesend

# don't hold a massive backlog, just momentary spikes
max_queue_size = 500

# minimum interval between connection attempts, seconds
reconnect_interval = 30

# How long a sender waits for room in a full queue, seconds
queue_put_timeout = 0.1

# After the queue has been found full, metrics are dropped without waiting
# for this long, seconds. If the connection has stalled, waiting for room
# for every metric would slow the sender down by minutes.
queue_full_holdoff = 30

g_thread = None
# Senders are made in the polling threads: only one of them gets to
# start the graphite thread, which connects before it returns.
g_thread_lock = threading.Lock()

class GraphiteThread(object):
    def __init__(self, log):
        self.log = log
        self.graphite = None
        self.thr = None
        self.last_connect_attempt = None
        # metrics are dropped without queueing until this time
        self.drop_until = None
        
        self.queue = queue.Queue(max_queue_size)
        self.stopping = threading.Event()
        
        self.check_connect()
        
        t = threading.Thread(target = self.__consume)
        t.daemon = True
        t.start()
        
    def check_connect(self):
        if self.graphite == None or self.graphite.socket == None:
            # Do not hammer the server, or stall on every queued item
            # while it is down.
            now = time.monotonic()
            if self.last_connect_attempt != None and now - self.last_connect_attempt < reconnect_interval:
                return
            self.last_connect_attempt = now
            
            # drop a client which has lost its socket, so that senders
            # see that we are disconnected
            self.graphite = None
            try:
                self.log.info("Connecting to Graphite")
                self.graphite = graphitesend.GraphiteClient(fqdn_squash=True, graphite_server='t2graph.aprs2.net', graphite_port=2003)
            except Exception as e:
                self.log.error("Failed to connect to Graphite: %r" % e)
                return
    
    def __consume(self):
        while not self.stopping.is_set():
            try:
                item = self.queue.get(block = True, timeout = 1)
                self.check_connect()
                
                metric, value = item
                self.transmit(metric, value)
                
                self.queue.task_done()
            except queue.Empty:
                # Senders do not queue anything while disconnected, so
                # the reconnect has to be driven from here.
                try:
                    self.check_connect()
                except Exception as e:
                    self.log.error("GraphiteThread: reconnect failed: %r", e)
            except Exception as e:
                import traceback
                self.log.error("GraphiteThread: %s", traceback.format_exc())
                self.queue.task_done()
                
        self.log.debug("GraphiteThread stopping")

    def transmit(self, metric, value):
        if self.graphite == None:
            return
            
        try:
            self.graphite.send(metric, value)
        except graphitesend.GraphiteSendException:
            self.log.exception("Graphite send failed")
            try:
                self.graphite.disconnect()
            except Exception:
                pass
            self.graphite = None

class GraphiteSender(object):
    def __init__(self, log, fqdn):
        self.log = log
        
        global g_thread
        with g_thread_lock:
            if g_thread == None:
                g_thread = GraphiteThread(log)
        
        # remove domain from fqdn
        hostname = fqdn
        #i = hostname.find('.')
        #if i >= 0:
        #    hostname = hostname[0:i]
        
        self.hostname = hostname

    def send(self, metric, value):
        global g_thread
        if g_thread.graphite == None:
            # don't even queue
            return

        # The queue was full a moment ago: do not wait for room again
        now = time.monotonic()
        if g_thread.drop_until != None:
            if now < g_thread.drop_until:
                return False
            g_thread.drop_until = None

        try:
            g_thread.queue.put(('aprs2.%s.%s' % (self.hostname, metric), value), block = True, timeout = queue_put_timeout)
            return True
        except queue.Full:
            self.log.error("GraphiteSender: queue full, dropping metrics for %d seconds", queue_full_holdoff)
            g_thread.drop_until = now + queue_full_holdoff
            return False


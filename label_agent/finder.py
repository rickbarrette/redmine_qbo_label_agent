"""Finds the printer on this network, so nobody has to know its address.

The only printer of the right kind there is used. When there are several, nothing prints until someone picks one in
Redmine (Administration » Label printers), which also remembers the one in use: the agent keeps nothing. It follows
that printer when its address changes, and never moves to another by itself.

Brother label printers announce themselves (Bonjour/mDNS). Star receipt printers don't: they're known by their network
card's address (MAC), which starts with Star's number.
"""

import ipaddress
import logging
import re
import socket
import threading
import time

log = logging.getLogger(__name__)

PORT = 9100
RAW = '_pdl-datastream._tcp.local.'
SERVICES = (RAW, '_printer._tcp.local.', '_ipp._tcp.local.')
LISTEN_SECONDS = 4
STAR_MAC = '00:11:62'                 # Star Micronics
NOT_THE_SHOP = re.compile(r'^(lo|docker|br-|veth|tailscale|tun|wg|zt)')
SEARCH_EVERY = 300
SEARCH_SOON = 15                      # while there's no printer
SEARCH_AGAIN = 1                      # to be sure of the first one


def search_brother(seconds=LISTEN_SECONDS):
    """The Brother QL printers on this network: {id: {'id', 'name', 'host', 'port'}}. The id is the name the printer
    gives itself on the network, which has its hardware number in it and doesn't change."""
    from zeroconf import IPVersion, ServiceBrowser, Zeroconf

    seen = set()

    class Listener:
        def add_service(self, zc, type_, name):
            seen.add((type_, name))

        def update_service(self, *args):
            pass

        def remove_service(self, *args):
            pass

    found = {}
    zc = Zeroconf(ip_version=IPVersion.V4Only)
    try:
        browser = ServiceBrowser(zc, list(SERVICES), Listener())
        time.sleep(seconds)
        browser.cancel()
        for type_, name in sorted(seen, key=lambda s: (SERVICES.index(s[0]), s[1])):
            info = zc.get_service_info(type_, name, timeout=2000)
            hosts = info.parsed_addresses(IPVersion.V4Only) if info else []
            if not hosts or not info.server:
                continue
            about = {k.decode(errors='ignore').lower(): (v or b'').decode(errors='ignore')
                     for k, v in info.properties.items()}
            label = about.get('ty') or about.get('product', '').strip('()') or name.split('._')[0]
            if 'QL' not in (label + name).upper():
                continue
            hosts.sort(key=lambda host: host.startswith('169.254.'))
            printer_id = info.server.rstrip('.').removesuffix('.local').lower()[:100]
            found.setdefault(printer_id, {'id': printer_id, 'name': label.replace('Brother ', '').strip()[:100],
                                          'host': hosts[0], 'port': (type_ == RAW and info.port) or PORT})
    finally:
        zc.close()
    return found


def shop_networks():
    """The networks this computer is on, without Docker's and VPNs: at most 254 addresses of each"""
    import ifaddr

    networks = set()
    for adapter in ifaddr.get_adapters():
        if NOT_THE_SHOP.match(adapter.name):
            continue
        for ip in adapter.ips:
            if ip.is_IPv4 and ipaddress.ip_address(ip.ip).is_private and ip.network_prefix <= 30:
                networks.add(ipaddress.ip_network(f'{ip.ip}/{max(ip.network_prefix, 24)}', strict=False))
    return sorted(networks)


def neighbors(path='/proc/net/arp'):
    """The devices this computer has heard from: [(IP address, MAC)]"""
    with open(path) as file:
        rows = [line.split() for line in file.readlines()[1:]]
    return [(row[0], row[3].lower()) for row in rows if len(row) >= 4 and int(row[2], 16) & 2]


def answers(host):
    try:
        socket.create_connection((host, PORT), timeout=2).close()
        return True
    except OSError:
        return False


def search_star(seconds=2):
    """The Star printers on this network, as search_brother gives them. An empty packet to each address makes the
    computer ask who has it, and the answers have the MACs. Only Star's own printers are connected to."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        for network in shop_networks():
            for host in network.hosts():
                try:
                    sock.sendto(b'', (str(host), 9))
                except OSError:
                    pass
            time.sleep(seconds)
    places = {}
    for host, mac in neighbors():
        if mac.startswith(STAR_MAC):
            places.setdefault(mac, []).append(host)
    # After a move, the old address is remembered for a while too
    return {mac: {'id': mac, 'name': f'Star printer {mac}', 'port': PORT,
                  'host': hosts[0] if len(hosts) == 1 else next(filter(answers, hosts), hosts[0])}
            for mac, hosts in places.items()}


class PrinterFinder:
    def __init__(self, search, model='', on_change=None):
        self.search = search
        self.model = model.upper()
        self.on_change = on_change or (lambda: None)
        self.lock = threading.RLock()
        self.searching = threading.Lock()
        self.wake = threading.Event()
        self.stopping = False
        self.found = {}
        self.sure = False          # the last two searches found the same printers
        self.searches = 0
        self.heard = False         # Redmine has said which printer it knows
        self.can_pick = True       # older Redmine plugins can't: then the best match is used
        self.picked = None         # the printer picked (or last used) according to Redmine
        self.current = None
        self.said = None

    def redmine_says(self, answer):
        """What a poll's answer says about the printer"""
        with self.lock:
            news = (True, 'printer' in answer, answer.get('printer') or None)
            if news == (self.heard, self.can_pick, self.picked):
                return
            self.heard, self.can_pick, self.picked = news
            self._settle()
            if self.picked and not self.current:
                self.wake.set()

    def report(self):
        """For Redmine: the printers here, and the one this agent prints on"""
        with self.lock:
            printers = sorted(self.found.values(), key=lambda p: (p['name'], p['id']))
            return {'printer_fixed': False, 'printer': self.current['id'] if self.current else None,
                    'printers': [{key: p[key] for key in ('id', 'name', 'host')} for p in printers]}

    def starting(self):
        """The first searches aren't done: too early to say there's no printer"""
        return self.current is None and self.searches < 2

    def problem(self):
        """Why there's no printer"""
        with self.lock:
            if self.picked and self.found:
                return 'The picked printer is not on the network'
            if len(self.found) > 1:
                return 'Several printers found: pick one in Redmine (edit it under Administration » Label printers)'
            return 'Not found on the network'

    def start(self):
        threading.Thread(target=self.run, name='finder', daemon=True).start()

    def stop(self):
        self.stopping = True
        self.wake.set()

    def run(self):
        while not self.stopping:
            self.wake.clear()
            self.look()
            pause = SEARCH_EVERY if self.current else SEARCH_SOON
            if self.searches < 2 or (self.found and not self.sure):
                pause = SEARCH_AGAIN
            self.wake.wait(pause)

    def look(self):
        """Searches the network now (a few seconds)"""
        with self.searching:
            try:
                found = self.search()
            except Exception as error:
                log.warning('Network search failed: %s', error)
                return
            finally:
                self.searches += 1
            with self.lock:
                self.sure = set(found) == set(self.found)
                self.found = found
                self._settle()

    def _settle(self):
        """Decides which printer to use"""
        before = self.current
        target = self.picked or (self.current and self.current['id'])
        if target:
            if target in self.found:
                self.current = self.found[target]
            elif self.current and self.current['id'] != target:
                self.current = None
        elif self.heard and self.found:
            right = [p for p in self.found.values() if self.model and self.model in p['name'].upper()]
            if not self.can_pick:
                self.current = sorted(self.found.values(), key=lambda p: (p not in right, p['host']))[0]
            elif self.sure and (len(self.found) == 1 or len(right) == 1):
                self.current = right[0] if len(right) == 1 else next(iter(self.found.values()))
        if self.current != before:
            if self.current:
                log.info('Found %s at %s:%s', self.current['name'], self.current['host'], self.current['port'])
            self.said = None
            self.on_change()
        if not self.current and self.heard and (self.sure or not self.found) and self.problem() != self.said:
            self.said = self.problem()
            log.warning('%s%s', self.said, ''.join(f"; {p['name']} at {p['host']}" for p in self.found.values()))

import ipaddress
import socket

import pytest

from label_agent import finder as module
from label_agent.__main__ import Agent
from label_agent.finder import PrinterFinder

from .test_agent import FakeRedmine, run_agent


def printer(printer_id, host='10.0.0.5', name='QL-820NWB', port=9100):
    return {printer_id: {'id': printer_id, 'name': name, 'host': host, 'port': port}}


class Network:
    def __init__(self, **printers):
        self.printers = printers

    def __call__(self):
        return dict(self.printers)


def finder(printers, model='QL-820NWB'):
    network = Network(**printers)
    return PrinterFinder(network, model), network


def host(found):
    return found.current and found.current['host']


def test_uses_the_only_printer_once_sure_and_redmine_answered():
    found, _ = finder(printer('a'))
    found.look()
    found.look()
    assert host(found) is None  # Redmine may remember another one
    found.redmine_says({'printer': None})
    assert host(found) == '10.0.0.5'


def test_a_slow_second_printer_means_no_guess():
    found, network = finder(printer('a'))
    found.redmine_says({'printer': None})
    found.look()
    network.printers.update(printer('b', '10.0.0.6'))
    found.look()
    found.look()
    assert host(found) is None
    assert 'pick one' in found.problem()
    found.redmine_says({'printer': 'b'})
    assert host(found) == '10.0.0.6'
    found.redmine_says({'printer': 'a'})
    assert host(found) == '10.0.0.5'


def test_the_model_decides_between_different_printers():
    found, _ = finder(printer('a', name='QL-1110NWB') | printer('b', '10.0.0.6'))
    found.redmine_says({'printer': None})
    found.look()
    found.look()
    assert host(found) == '10.0.0.6'


def test_follows_a_new_address_and_never_moves_to_another_printer():
    found, network = finder(printer('a'))
    changes = []
    found.on_change = lambda: changes.append(1)
    found.redmine_says({'printer': 'a'})
    found.look()
    network.printers = printer('a', '10.0.0.77')
    found.look()
    found.look()
    assert (host(found), len(changes)) == ('10.0.0.77', 2)
    network.printers = printer('b', '10.0.0.6')
    found.look()
    found.look()
    assert host(found) == '10.0.0.77'


def test_a_remembered_printer_that_is_gone():
    found, _ = finder(printer('b'))
    found.redmine_says({'printer': 'a'})
    found.look()
    found.look()
    assert host(found) is None
    assert found.problem() == 'The picked printer is not on the network'


def test_an_older_redmine_plugin_gets_the_best_match():
    found, _ = finder(printer('a', name='QL-710W') | printer('b', '10.0.0.6') | printer('c', '10.0.0.7'))
    found.look()
    found.redmine_says({})
    assert host(found) == '10.0.0.6'


def test_a_failed_search_changes_nothing():
    found, _ = finder(printer('a'))
    found.redmine_says({'printer': 'a'})
    found.look()
    found.search = lambda: 1 / 0
    found.look()
    assert host(found) == '10.0.0.5'


def test_agent_waits_for_the_pick_then_prints(fake_printer):
    real = fake_printer()
    redmine = FakeRedmine([])
    redmine.says = {'printer': None}
    agent = Agent({'REDMINE_URL': redmine.url, 'AGENT_TOKEN': 'qbl_test'})
    agent.finder.search = Network(**printer('a', '127.0.0.1', port=1), **printer('b', '127.0.0.1', port=real.port))

    def pick():
        last = next((p['agent'] for p in reversed(redmine.polls) if p.get('agent')), {})
        if len(last.get('printers', [])) == 2 and not redmine.says['printer']:
            assert last['printer'] is None
            assert 'pick one' in last['printer_status']
            redmine.says = {'printer': 'b'}
            redmine.jobs.append({'id': 7, 'lines': ['SMITH'], 'copies': 1})
        return 7 in redmine.results and last.get('printer') == 'b'
    run_agent(agent, pick)
    redmine.close()
    assert redmine.results[7]['status'] == 'printed'
    assert redmine.polls[-1].get('agent', {}).get('printer', 'b') == 'b'


def test_says_its_searching_until_its_sure():
    redmine = FakeRedmine([])
    redmine.says = {'printer': None}
    agent = Agent({'REDMINE_URL': redmine.url, 'AGENT_TOKEN': 'qbl_test'})
    agent.finder.search = Network()
    run_agent(agent, lambda: redmine.polls and not redmine.polls[-1].get('agent', {}).get('searching'))
    redmine.close()
    assert redmine.polls[0]['agent']['searching'] is True
    assert agent.finder.searches >= 2
    assert not agent.finder.starting()


def test_star_printers_are_known_by_their_mac(monkeypatch, tmp_path):
    table = tmp_path / 'arp'
    table.write_text('IP address       HW type     Flags       HW address            Mask     Device\n'
                     '127.0.0.1        0x1         0x2         00:11:62:AA:BB:CC     *        eth0\n'
                     '10.0.0.9         0x1         0x2         3c:22:fb:00:00:01     *        eth0\n'
                     '10.0.0.10        0x1         0x0         00:00:00:00:00:00     *        eth0\n')
    real = module.neighbors
    monkeypatch.setattr(module, 'neighbors', lambda: real(table))
    monkeypatch.setattr(module, 'shop_networks', lambda: [ipaddress.ip_network('127.0.0.0/30')])
    assert module.search_star(0) == {'00:11:62:aa:bb:cc': {
        'id': '00:11:62:aa:bb:cc', 'name': 'Star printer 00:11:62:aa:bb:cc', 'host': '127.0.0.1', 'port': 9100}}


def test_star_printer_that_moved_is_at_the_address_that_answers(monkeypatch):
    monkeypatch.setattr(module, 'shop_networks', lambda: [])
    monkeypatch.setattr(module, 'neighbors', lambda: [('10.0.0.1', '00:11:62:00:00:01'), ('10.0.0.2', '00:11:62:00:00:01')])
    monkeypatch.setattr(module, 'answers', lambda host: host == '10.0.0.2')
    assert module.search_star(0)['00:11:62:00:00:01']['host'] == '10.0.0.2'


def test_shop_networks_leave_out_docker_and_vpns(monkeypatch):
    import ifaddr

    def adapter(name, ip, prefix):
        return ifaddr.Adapter(name, name, [ifaddr.IP(ip, prefix, name)])
    monkeypatch.setattr(ifaddr, 'get_adapters', lambda: [
        adapter('lo', '127.0.0.1', 8), adapter('docker0', '172.17.0.1', 16), adapter('tailscale0', '100.100.1.1', 32),
        adapter('eth0', '192.168.0.20', 24), adapter('wlan0', '10.1.2.3', 8)])
    assert [str(n) for n in module.shop_networks()] == ['10.1.2.0/24', '192.168.0.0/24']


def test_brother_search_reads_what_printers_announce(monkeypatch):
    import zeroconf

    zc = zeroconf.Zeroconf(interfaces=['127.0.0.1'])
    for kind, name, server, about in (('_pdl-datastream', 'Labels', 'BRWDDEEFF', {'ty': 'Brother QL-820NWB'}),
                                      ('_pdl-datastream', 'Laser', 'BRWAABBCC', {'ty': 'Brother HL-3170CDW series'})):
        zc.register_service(zeroconf.ServiceInfo(
            f'{kind}._tcp.local.', f'{name}.{kind}._tcp.local.', 9100, properties=about, server=f'{server}.local.',
            addresses=[socket.inet_aton('127.0.0.1')]))
    real = zeroconf.Zeroconf
    monkeypatch.setattr(zeroconf, 'Zeroconf', lambda **options: real(interfaces=['127.0.0.1'], **options))
    try:
        assert module.search_brother(2) == printer('brwddeeff', '127.0.0.1')
    finally:
        zc.close()

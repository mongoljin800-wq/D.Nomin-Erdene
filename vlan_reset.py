#!/usr/bin/env python3
"""Lab-only targeted VLAN reset. Default: read-only preview. Requires scripts/vlan.py."""
import argparse
import os
import re
from getpass import getpass
from time import perf_counter

from nornir import InitNornir
from nornir.core.task import Result
import vlan as v

IDS = {10, 20, 30}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def interfaces(raw):
    blocks = {}
    current = None
    for line in raw.splitlines():
        if line.startswith('interface '):
            current = line.split(maxsplit=1)[1]
            blocks[current] = set()
        elif line.startswith(' ') and current:
            blocks[current].add(line.strip())
        else:
            current = None
    return blocks


def collect(task):
    host = task.host.name
    raw = v.show(task, 'show running-config')
    require(re.search(r'(?m)^end\s*$', raw), 'Running-config дутуу')
    blocks = interfaces(raw)
    vlans = v.read_vlans(task)
    v.validate_vlans(vlans)
    allowed, native = v.read_trunks(task)
    v.validate_trunks(host, allowed, native)
    require(not IDS.intersection(native.values()), 'Хэрэглэгчийн VLAN нь native VLAN болсон')
    require('Vlan99' in blocks, 'Management SVI олдсонгүй') if host in v.GATEWAY_DEVICES else None
    plan = [[] for _ in range(6)]
    ports = v.ACCESS_PORTS.get(host, {})
    for interface, config in blocks.items():
        for line in config:
            match = re.fullmatch(r'switchport (?:access|voice|trunk native) vlan (\d+)', line)
            if match and int(match[1]) in IDS:
                require(interface in ports and line == f'switchport access vlan {ports[interface]}',
                        f'{interface}: төлөвлөөгүй VLAN хамаарал: {line}')
            match = re.match(r'encapsulation dot1[qQ] (\d+)\b', line)
            if match and int(match[1]) in IDS:
                raise ValueError(f'{interface}: VLAN subinterface илэрсэн')
        if interface.lower() in {f'vlan{i}' for i in IDS}:
            require(host in v.GATEWAY_DEVICES, f'{interface}: төлөвлөөгүй SVI')
    for interface, vid in ports.items():
        require(interface in blocks, f'{interface}: порт олдсонгүй')
        config = blocks[interface]
        v.validate_access(interface, vid, config, allowed)
        require('switchport mode access' in config, f'{interface}: access горим баталгаажаагүй')
        if f'switchport access vlan {vid}' in config:
            plan[3] += [f'interface {interface}', 'no switchport access vlan', 'exit']
    for port, vids in allowed.items():
        if vids & IDS:
            require(port in v.TRUNK_PORTS[host], f'{port}: төлөвлөөгүй trunk VLAN')
            remove = ','.join(map(str, sorted(vids & IDS)))
            plan[4] += [f'interface {port}', f'switchport trunk allowed vlan remove {remove}', 'exit']
    # Refuse to delete VLANs referenced by configured, non-operational trunks.
    for interface, config in blocks.items():
        if 'switchport mode trunk' in config and v.short_port(interface) not in allowed:
            raise ValueError(f'{interface}: operational бус trunk; гараар шалгана уу')
    ospf_expected = None
    if host in v.GATEWAY_DEVICES:
        exclusions, pools, disabled = v.read_dhcp(task)
        v.validate_dhcp(task, (exclusions, pools, disabled))
        for name in sorted(pools):
            plan[0].append(f'no ip dhcp pool {name}')
        plan[0] += ['no ' + command for command in sorted(exclusions)]
        ospf = v.read_ospf(task)
        ospf_expected = ospf - v.NETWORKS
        networks = ospf & v.NETWORKS
        if networks:
            plan[1] = ['router ospf 1', *['no ' + x for x in sorted(networks)], 'exit']
        for vid in sorted(IDS):
            interface = f'Vlan{vid}'
            if interface in blocks:
                config = blocks[interface]
                v.verify_svi(task, vid, config)
                require(config <= v.desired_config(host, vid),
                        f'{interface}: нэмэлт тохиргоотой тул автоматаар устгахгүй')
                plan[2].append(f'no interface {interface}')
    else:
        require(not re.search(r'(?m)^ip dhcp pool (?:IT|HR|STAFF)\s*$', raw), 'Access switch дээр DHCP pool илэрсэн')
    plan[5] = [f'no vlan {vid}' for vid in sorted(IDS & set(vlans))]
    # Expected remaining configuration; preserve other interfaces and access descriptions.
    expected_blocks = {name: set(lines) for name, lines in blocks.items()
                       if name not in {f'Vlan{i}' for i in IDS}}
    for interface, vid in ports.items():
        expected_blocks[interface].discard(f'switchport access vlan {vid}')
        expected_blocks[interface].discard('switchport access vlan 1')
    # Compare operational trunk sets rather than IOS textual range formatting.
    for name, lines in expected_blocks.items():
        if v.short_port(name) in allowed:
            expected_blocks[name] = {line for line in lines if not line.startswith('switchport trunk allowed vlan ')}
    protected = {
        'vlans': {i: x for i, x in vlans.items() if i not in IDS},
        'allowed': {p: vids - IDS for p, vids in allowed.items()},
        'native': native,
        'interfaces': expected_blocks,
        'ospf': ospf_expected,
    }
    return {'plan': plan, 'protected': protected}


def preview(task):
    return Result(host=task.host, result=collect(task))


def reset(task, baseline):
    old = baseline[task.host.name]
    require(collect(task) == old, 'Урьдчилсан шалгалтаас хойш тохиргоо өөрчлөгдсөн')
    for commands in old['plan']:
        if commands:
            v.apply(task, commands)
    after = collect(task)
    require(not any(after['plan']), 'Буцаах тохиргоо үлдсэн')
    require(after['protected'] == old['protected'], 'Хамгаалсан тохиргооны эцсийн шалгалт зөрсөн')
    return Result(host=task.host, changed=any(old['plan']), result='PASS')


def main():
    parser = argparse.ArgumentParser(description='Хэрэглэгчийн VLAN тохиргоог цэвэрлэх (лабораторийн туршилт)')
    parser.add_argument('--apply', action='store_true', help='Бодитоор хэрэгжүүлэх; анхдагч горим зөвхөн шалгана')
    args = parser.parse_args()
    os.chdir(v.BASE_DIR)
    require(set(v.VLANS) == IDS and not IDS & v.PROTECTED_VLANS, 'VLAN жагсаалт зөрчилтэй')
    require(all(set(ports.values()) <= IDS for ports in v.ACCESS_PORTS.values()), 'Access VLAN жагсаалт зөрчилтэй')
    nr = InitNornir(config_file=str(v.BASE_DIR / 'config.yaml'))
    switches = nr.filter(vendor='Cisco')
    expected = set(v.TRUNK_PORTS)
    failures = {}
    start = perf_counter()
    try:
        require(set(switches.inventory.hosts) == expected, 'Inventory зөрчилтэй')
        require(all(h.platform == 'cisco_ios' for h in switches.inventory.hosts.values()), 'Платформ зөрчилтэй')
        nr.inventory.defaults.password = getpass('Төхөөрөмжийн SSH нууц үг: ')
        start = perf_counter()
        print('='*75 + '\nVLAN тохиргоог буцаах\n' + '='*75)
        baseline = v.run_stage(switches, 'УРЬДЧИЛСАН ШАЛГАЛТ', preview, expected, failures)
        titles = ['DHCP', 'OSPF', 'SVI ба HSRP', 'Access порт', 'Trunk порт', 'VLAN']
        for host, data in sorted(baseline.items()):
            print(f'\n{host}:')
            for index, (title, commands) in enumerate(zip(titles, data['plan']), 1):
                print(f'{index}: {title}')
                print('\n'.join('  ' + c for c in commands) if commands else '  Алгассан')
        if not args.apply:
            print('\nЗөвхөн шалгалт. Тохиргоо өөрчлөөгүй.')
            return int(bool(failures))
        if not baseline:
            print('Хэрэгжүүлэх боломжтой төхөөрөмж алга.')
            return 1
        if input('\nХэрэглэгчийн холболт тасарна. Батлах бол RESET: ') != 'RESET':
            print('Цуцалсан. Тохиргоо өөрчлөөгүй.')
            return 1
        v.run_stage(switches, 'ТОХИРГОО БУЦААХ БА БАТАЛГААЖУУЛАХ', reset,
                    expected, failures, baseline=baseline)
        print('\n' + '='*75 + '\nVLAN БУЦААЛТЫН ҮР ДҮН\n' + '='*75)
        for host in sorted(expected):
            if host in failures:
                print(f'{host:8} | АМЖИЛТГҮЙ | {failures[host][1]}')
            else:
                print(f'{host:8} | АМЖИЛТТАЙ')
        print(f'Нийт switch: {len(expected)}\nАмжилттай: {len(expected)-len(failures)}\nАмжилтгүй: {len(failures)}')
        print('Автоматжуулалтын төлөв: ' + ('АМЖИЛТГҮЙ (хэсэгчилсэн үр дүн)' if failures else 'АМЖИЛТТАЙ'))
        if failures:
            print('Хэсэгчилсэн өөрчлөлт байж болно. Дахин ажиллуулахын өмнө шалгана уу.')
        print('Startup-config хадгалаагүй.')
        return int(bool(failures))
    finally:
        print(f'Гүйцэтгэлийн хугацаа: {perf_counter()-start:.3f} секунд')
        nr.close_connections()


if __name__ == '__main__':
    raise SystemExit(main())

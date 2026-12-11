import os
import re
from pathlib import Path
from getpass import getpass
from time import perf_counter

from nornir import InitNornir
from nornir.core.task import Result
from nornir_netmiko.tasks import netmiko_send_command, netmiko_send_config

BASE_DIR = Path(__file__).resolve().parent.parent
VLANS = {10: 'IT', 20: 'HR', 30: 'STAFF'}
PROTECTED_VLANS = {1, 99, 100, 101, 102, 103, 104, 999, 1002, 1003, 1004, 1005}
TRUNK_PORTS = {
    'L3-S1': ['Et0/0', 'Et0/1', 'Et0/2', 'Et0/3'],
    'L3-S2': ['Et0/0', 'Et0/1', 'Et0/2', 'Et0/3'],
    'S1': ['Et1/0', 'Et2/0'],
    'S2': ['Et1/0', 'Et2/0'],
    'S3': ['Et1/0', 'Et2/0'],
}
ACCESS_SWITCHES = {'S1', 'S2', 'S3'}
ACCESS_PORTS = {
    'S1': {'Ethernet0/0': 10, 'Ethernet0/1': 20, 'Ethernet0/2': 30},
    'S2': {'Ethernet0/0': 10, 'Ethernet0/1': 20, 'Ethernet0/2': 30},
    'S3': {'Ethernet0/0': 10, 'Ethernet0/1': 20, 'Ethernet0/2': 30},
}
ERROR_PATTERN = r'% Invalid input|% Incomplete command|% Ambiguous command|%Error|% Error|% Command rejected'


def show(task, command):
    output = task.run(task=netmiko_send_command, command_string=command)[0].result
    if re.search(ERROR_PATTERN, output):
        raise ValueError(f'Команд амжилтгүй: {command}')
    return output


def apply(task, commands):
    if commands:
        task.run(task=netmiko_send_config, config_commands=commands,
                 error_pattern=ERROR_PATTERN)


def read_vlans(task):
    vlans = {}
    for line in show(task, 'show vlan brief').splitlines():
        match = re.match(r'^\s*(\d+)\s+(\S+)\s+(\S+)', line)
        if match:
            vlans[int(match[1])] = {'name': match[2], 'status': match[3]}
    if not {1, 99}.issubset(vlans):
        raise ValueError('VLAN хүснэгт буруу эсвэл удирдлагын VLAN байхгүй')
    return vlans


def expected_vlan(name):
    return {'name': name, 'status': 'active'}


def validate_vlans(vlans, require_all=False):
    for vid, name in VLANS.items():
        if vid in vlans or require_all:
            if vlans.get(vid) != expected_vlan(name):
                raise ValueError(f'VLAN {vid}: байхгүй, идэвхгүй эсвэл нэрийн зөрчилтэй')


def parse_vlan_list(value):
    if value == 'none':
        return set()
    result = set()
    for part in value.split(','):
        if '-' in part:
            first, last = map(int, part.split('-'))
            if not 1 <= first <= last <= 4094:
                raise ValueError('VLAN-ийн муж буруу')
            result.update(range(first, last + 1))
        else:
            number = int(part)
            if not 1 <= number <= 4094:
                raise ValueError('VLAN ID буруу')
            result.add(number)
    return result


def short_port(port):
    return re.sub(r'^Ethernet', 'Et', port)


def read_trunks(task):
    allowed, native = {}, {}
    section = ''
    for line in show(task, 'show interfaces trunk').splitlines():
        if 'Native vlan' in line:
            section = 'native'
            continue
        if 'Vlans allowed on trunk' in line:
            section = 'allowed'
            continue
        if 'Vlans allowed and active' in line or 'Vlans in spanning tree' in line:
            section = ''
            continue
        if section == 'native':
            fields = line.split()
            if len(fields) >= 5 and fields[0].startswith('Et') and fields[3] == 'trunking':
                native[short_port(fields[0])] = int(fields[4])
        elif section == 'allowed':
            match = re.match(r'^\s*(Et\S+)\s+([\d,-]+|none)\s*$', line)
            if match:
                allowed[short_port(match[1])] = parse_vlan_list(match[2])
    if not allowed or set(allowed) != set(native):
        raise ValueError('Trunk гаралт буруу эсвэл дутуу')
    return allowed, native


def validate_trunks(host, allowed, native):
    for port in TRUNK_PORTS[host]:
        required = {99} | ({100} if port == 'Et0/3' else set())
        if port not in allowed or port not in native:
            raise ValueError(f'{port}: Ажиллаж буй Trunk порт байхгүй')
        if not required.issubset(allowed[port]):
            raise ValueError(f'{port}: Хамгаалагдсан VLAN байхгүй')


def read_interface(task, interface):
    lines = {line.strip() for line in show(task, f'show running-config interface {interface}').splitlines()}
    if f'interface {interface}' not in lines:
        raise ValueError(f'{interface}: Интерфэйсийн гаралт буруу')
    return lines


def desired_access(vid):
    return ['switchport mode access', f'switchport access vlan {vid}',
            'spanning-tree portfast', 'spanning-tree bpduguard enable']


def validate_access(interface, vid, config, trunks):
    if short_port(interface) in trunks or 'switchport mode trunk' in config:
        raise ValueError(f'{interface}: Trunk порт илэрсэн')
    if 'no switchport' in config or any(x.startswith('channel-group ') for x in config):
        raise ValueError(f'{interface}: Чиглүүлэлтийн порт эсвэл EtherChannel-ийн гишүүн')
    for line in config:
        if line.startswith('switchport access vlan ') and int(line.split()[-1]) not in {1, vid}:
            raise ValueError(f'{interface}: VLAN зөрчилтэй')


def snapshot(task):
    host = task.host.name
    vlans = read_vlans(task)
    validate_vlans(vlans)
    allowed, native = read_trunks(task)
    validate_trunks(host, allowed, native)
    access = {}
    if host in ACCESS_SWITCHES:
        for interface, vid in ACCESS_PORTS[task.host.name].items():
            config = read_interface(task, interface)
            validate_access(interface, vid, config, allowed)
            # Ignore volatile show-command headers; retain configuration lines.
            access[interface] = {x for x in config if x and not x.startswith(('Building configuration', 'Current configuration'))}
    return {'vlans': vlans, 'allowed': allowed, 'native': native, 'access': access}


def precheck(task):
    return Result(host=task.host, result=snapshot(task))


def expected_trunks(host, before):
    return {port: vlans | (set(VLANS) if port in TRUNK_PORTS[host] else set())
            for port, vlans in before['allowed'].items()}


def verify_vlan_table(current, before):
    validate_vlans(current, require_all=True)
    expected = dict(before['vlans'])
    expected.update({vid: expected_vlan(name) for vid, name in VLANS.items()})
    if current != expected:
        raise ValueError('Одоо байгаа VLAN хүснэгт төлөвлөөгүй байдлаар өөрчлөгдсөн')


def verify_trunks(host, allowed, native, before):
    validate_trunks(host, allowed, native)
    if allowed != expected_trunks(host, before) or native != before['native']:
        raise ValueError('Trunk шалгалт амжилтгүй; төлөвлөөгүй өөрчлөлт илэрсэн')


def configure_vlan(task, baseline):
    old = baseline[task.host.name]
    if snapshot(task) != old:
        raise ValueError('Нэгдсэн урьдчилсан шалгалтын дараа тохиргоо өөрчлөгдсөн')
    created = [vid for vid in VLANS if vid not in old['vlans']]
    commands = []
    for vid in created:
        commands += [f'vlan {vid}', f'name {VLANS[vid]}', 'exit']
    apply(task, commands)
    verify_vlan_table(read_vlans(task), old)
    return Result(host=task.host, changed=bool(created), result={
        'changed': len(created), 'skipped': len(VLANS)-len(created), 'verified': len(VLANS)})


def configure_trunks(task, baseline):
    host = task.host.name
    old = baseline[host]
    verify_vlan_table(read_vlans(task), old)
    allowed, native = read_trunks(task)
    if allowed != old['allowed'] or native != old['native']:
        raise ValueError('Урьдчилсан шалгалтын дараа Trunk тохиргоо өөрчлөгдсөн')
    commands, changed = [], 0
    for port in TRUNK_PORTS[host]:
        missing = set(VLANS) - allowed[port]
        if missing:
            ids = ','.join(map(str, sorted(missing)))
            commands += [f'interface {port}', f'switchport trunk allowed vlan add {ids}', 'exit']
            changed += 1
    apply(task, commands)
    verify_trunks(host, *read_trunks(task), old)
    total = len(TRUNK_PORTS[host])
    return Result(host=task.host, changed=bool(changed), result={
        'changed': changed, 'skipped': total-changed, 'verified': total})


def configure_access(task, baseline):
    host = task.host.name
    old = baseline[host]
    current = snapshot(task)
    verify_vlan_table(current['vlans'], old)
    verify_trunks(host, current['allowed'], current['native'], old)
    if current['access'] != old['access']:
        raise ValueError('Урьдчилсан шалгалтын дараа Access тохиргоо өөрчлөгдсөн')
    commands, changed = [], 0
    for interface, vid in ACCESS_PORTS[task.host.name].items():
        config = current['access'][interface]
        missing = [x for x in desired_access(vid) if x not in config]
        if 'shutdown' in config:
            missing.append('no shutdown')
        if missing:
            commands += [f'interface {interface}', *missing, 'exit']
            changed += 1
    apply(task, commands)
    verify_access(task, current['allowed'])
    return Result(host=task.host, changed=bool(changed), result={
        'changed': changed, 'skipped': len(ACCESS_PORTS[task.host.name])-changed, 'verified': len(ACCESS_PORTS[task.host.name])})


def verify_access(task, allowed):
    for interface, vid in ACCESS_PORTS[task.host.name].items():
        config = read_interface(task, interface)
        validate_access(interface, vid, config, allowed)
        if not set(desired_access(vid)).issubset(config) or 'shutdown' in config:
            raise ValueError(f'{interface}: Access портын шалгалт амжилтгүй')


def postcheck(task, baseline):
    host = task.host.name
    old = baseline[host]
    verify_vlan_table(read_vlans(task), old)
    allowed, native = read_trunks(task)
    verify_trunks(host, allowed, native, old)
    if host in ACCESS_SWITCHES:
        verify_access(task, allowed)
    return Result(host=task.host, result='PASS')


def run_stage(nr, title, task, expected, failures, **kwargs):
    print(f'\n{title}')
    active = set(expected) - set(failures)
    for host in sorted(set(expected) - active):
        print(f'{host:8} | АЛГАСАВ (өмнөх алдаа)')
    if not active:
        return {}
    # Keep Nornir parallel execution, but exclude failed hosts explicitly.
    selected = nr.filter(filter_func=lambda host: host.name in active)
    results = selected.run(task=task, **kwargs)
    successful = {}
    for host in sorted(active):
        result = results.get(host)
        if result is None or result.failed:
            reasons = ([str(item.exception) for item in result if item.exception]
                       if result is not None else [])
            reason = '; '.join(reasons) or 'Даалгаврын үр дүн ирээгүй эсвэл амжилтгүй'
            failures[host] = (title, reason)
            print(f'{host:8} | АМЖИЛТГҮЙ | {reason}')
            continue
        data = result[0].result
        successful[host] = data
        if isinstance(data, dict) and 'verified' in data:
            print(f'{host:8} | АМЖИЛТТАЙ | Өөрчилсөн: {data["changed"]} | Алгассан: {data["skipped"]} | Баталгаажуулсан: {data["verified"]}')
        else:
            print(f'{host:8} | ШАЛГАЛТ АМЖИЛТТАЙ')
    return successful


GATEWAY_DEVICES = {'L3-S1': {'host_id': 1, 'priority': 110},
           'L3-S2': {'host_id': 2, 'priority': 100}}
NETWORKS = {f'network 192.168.{v}.0 0.0.0.255 area 0' for v in VLANS}
ERROR = r'% Invalid input|% Incomplete command|% Ambiguous command|%Error'


def desired_config(host, vlan):
    d = GATEWAY_DEVICES[host]
    return {f"ip address 192.168.{vlan}.{d['host_id']} 255.255.255.0",
            f'standby {vlan} ip 192.168.{vlan}.254',
            f"standby {vlan} priority {d['priority']}",
            f'standby {vlan} preempt'}


def read_svi(task, vlan):
    output = show(task, f'show running-config interface Vlan{vlan}')
    lines = output.splitlines()
    for i, line in enumerate(lines):
        if line.strip().lower() == f'interface vlan{vlan}':
            return {x.strip() for x in lines[i+1:] if x.startswith(' ') and x.strip()}
    raise ValueError(f'Vlan{vlan}: Интерфэйсийн тохиргоо олдсонгүй')


def verify_svi(task, vlan, current):
    expected = desired_config(task.host.name, vlan)
    priority = f'standby {vlan} priority '
    if GATEWAY_DEVICES[task.host.name]['priority'] == 100 and not any(
            line.startswith(priority) for line in current):
        expected.discard(priority + '100')
    if not expected <= current or 'shutdown' in current:
        raise ValueError(f'Vlan{vlan}: SVI тохиргооны зөрчил эсвэл шалгалт амжилтгүй')


def read_ospf(task):
    output = show(task, 'show running-config | section router ospf')
    config = {line.strip() for line in output.splitlines() if line.strip()}
    if {x for x in config if x.startswith('router ospf ')} != {'router ospf 1'}:
        raise ValueError('Зөвхөн OSPF process 1 байх ёстой')
    if 'passive-interface default' not in config:
        raise ValueError('Passive-interface default тохиргоо байхгүй')
    for vlan in VLANS:
        if any(x.lower() == f'no passive-interface vlan{vlan}' for x in config):
            raise ValueError(f'Vlan{vlan}: Төлөвлөөгүй идэвхтэй OSPF интерфэйс')
    return config


def read_snapshot(task, require_vlans=True):
    vlan_output = show(task, 'show vlan brief')
    interfaces = show(task, 'show ip interface brief')
    sv = {}
    for vlan, name in VLANS.items():
        if require_vlans and not re.search(rf'(?m)^\s*{vlan}\s+{re.escape(name)}\s+active\b', vlan_output):
            raise ValueError(f'VLAN {vlan} идэвхгүй байна')
        if re.search(rf'(?mi)^Vlan{vlan}\s+', interfaces):
            sv[vlan] = read_svi(task, vlan)
            verify_svi(task, vlan, sv[vlan])
    return {'svi': sv, 'management': read_svi(task, 99), 'ospf': read_ospf(task)}


def check_routes(task, vlans):
    output = show(task, 'show ip route connected')
    for vlan in vlans:
        if not re.search(rf'(?mi)^C\s+192\.168\.{vlan}\.0/24\s+is directly connected,\s+Vlan{vlan}\s*$', output):
            raise ValueError(f'VLAN {vlan}: Шууд холбогдсон маршрут байхгүй')


def gateway_precheck(task):
    if task.host.name not in GATEWAY_DEVICES or task.host.platform != 'cisco_ios':
        raise ValueError('Төлөвлөөгүй төхөөрөмж эсвэл платформ')
    snapshot = read_snapshot(task, require_vlans=False)
    check_routes(task, snapshot['svi'])
    return Result(host=task.host, result=snapshot)


def configure_gateway(task, baseline):
    old = baseline[task.host.name]
    if read_snapshot(task) != old:
        raise ValueError('Урьдчилсан шалгалтын дараа тохиргоо өөрчлөгдсөн')
    commands = []
    missing = set(VLANS) - set(old['svi'])
    for vlan in sorted(missing):
        d = GATEWAY_DEVICES[task.host.name]
        commands += [f'interface Vlan{vlan}',
                     f"ip address 192.168.{vlan}.{d['host_id']} 255.255.255.0",
                     f'standby {vlan} ip 192.168.{vlan}.254',
                     f"standby {vlan} priority {d['priority']}",
                     f'standby {vlan} preempt', 'no shutdown', 'exit']
    apply(task, commands)
    after = read_snapshot(task)
    if set(after['svi']) != set(VLANS) or after['management'] != old['management'] or after['ospf'] != old['ospf']:
        raise ValueError('Үндсэн гарцын дараах шалгалт амжилтгүй')
    for vlan, config in old['svi'].items():
        if after['svi'][vlan] != config:
            raise ValueError(f'Одоо байгаа Vlan{vlan} өөрчлөгдсөн')
    return Result(host=task.host, changed=bool(missing), result={
        'changed': len(missing), 'skipped': len(VLANS)-len(missing),
        'verified': len(VLANS), 'snapshot': after})


def ospf_precheck(task, baseline):
    if read_snapshot(task) != baseline[task.host.name]:
        raise ValueError('OSPF үе шатны өмнө тохиргоо өөрчлөгдсөн')
    check_routes(task, VLANS)
    return Result(host=task.host, result='PASS')


def configure_ospf(task, baseline):
    old = baseline[task.host.name]
    before = read_snapshot(task)
    if before != old:
        raise ValueError('OSPF урьдчилсан шалгалтын дараа тохиргоо өөрчлөгдсөн')
    check_routes(task, VLANS)
    missing = NETWORKS - before['ospf']
    if missing:
        apply(task, ['router ospf 1', *sorted(missing), 'exit'])
    after = read_snapshot(task)
    if after['ospf'] != old['ospf'] | NETWORKS or after['svi'] != old['svi'] or after['management'] != old['management']:
        raise ValueError('OSPF-ийн дараах шалгалт амжилтгүй')
    return Result(host=task.host, changed=bool(missing), result={
        'changed': len(missing), 'skipped': len(NETWORKS)-len(missing),
        'verified': len(NETWORKS)})


def gateway_final_check(task, baseline):
    old = baseline[task.host.name]
    after = read_snapshot(task)
    if after['svi'] != old['svi'] or after['management'] != old['management'] or after['ospf'] != old['ospf'] | NETWORKS:
        raise ValueError('Суурь тохиргоог хадгалсан эсэхийн эцсийн шалгалт амжилтгүй')
    check_routes(task, VLANS)
    return Result(host=task.host, result='PASS')




DHCP_RANGES = {
    "L3-S1": (100, 149),
    "L3-S2": (150, 199)
}

DNS = "192.0.2.53 192.0.2.54"  # Documentation placeholders; replace for the lab


def excluded_commands(hostname, vlan_id):

    first, last = DHCP_RANGES[hostname]
    subnet = f"192.168.{vlan_id}"

    return [
        f"ip dhcp excluded-address "
        f"{subnet}.1 {subnet}.{first - 1}",

        f"ip dhcp excluded-address "
        f"{subnet}.{last + 1} {subnet}.254"
    ]


# Generate DHCP pool commands
def pool_commands(vlan_id):

    return [
        f"network 192.168.{vlan_id}.0 255.255.255.0",
        f"default-router 192.168.{vlan_id}.254",
        f"dns-server {DNS}"
    ]


# Read DHCP configuration
def read_dhcp(task):

    output = show(
        task,
        "show running-config"
    )

    if not re.search(r"(?m)^end\s*$", output):
        raise ValueError("Running-config гаралт дутуу")

    exclusions = set()
    pools = {}
    current_pool = None

    for line in output.splitlines():

        if line.startswith("ip dhcp excluded-address "):
            exclusions.add(line.strip())

        if line.startswith("ip dhcp pool "):

            current_pool = line.split(
                "ip dhcp pool ", 1
            )[1].strip()

            pools[current_pool] = set()

        elif current_pool:

            if line.startswith(" "):
                pools[current_pool].add(line.strip())
            else:
                current_pool = None

    disabled = "no service dhcp" in output.splitlines()

    return exclusions, pools, disabled


# Expected DHCP configuration
def expected_exclusions(hostname):

    return {
        command
        for vlan_id in VLANS
        for command in excluded_commands(
            hostname, vlan_id
        )
    }


def verify_pool(vlan_id, current):

    expected = set(pool_commands(vlan_id))

    # Default lease is one day
    current = set(current)

    current.discard("lease 1")
    current.discard("lease 1 0 0")

    return current == expected





def validate_dhcp(task, state, complete=False):
    exclusions, pools, disabled = state
    if disabled:
        raise ValueError('DHCP үйлчилгээ идэвхгүй')
    expected = expected_exclusions(task.host.name)
    if set(pools) - set(VLANS.values()) or exclusions - expected:
        raise ValueError('Төлөвлөөгүй DHCP хаягийн сан эсвэл хасалтын муж')
    for vlan, name in VLANS.items():
        if name in pools:
            if not verify_pool(vlan, pools[name]):
                raise ValueError(f'{name}: DHCP хаягийн сан зөрчилтэй')
            if not set(excluded_commands(task.host.name, vlan)) <= exclusions:
                raise ValueError(f'{name}: DHCP хасалтын муж аюулгүй бус')
    if complete and (exclusions != expected or set(pools) != set(VLANS.values())):
        raise ValueError('DHCP тохиргоо дутуу')


def dhcp_precheck(task):
    state = read_dhcp(task)
    validate_dhcp(task, state)
    return Result(host=task.host, result=state)


def check_svi_up(task):
    output = show(task, 'show ip interface brief')
    host_id = GATEWAY_DEVICES[task.host.name]['host_id']
    for vlan in VLANS:
        if not re.search(rf'(?m)^Vlan{vlan}\s+192\.168\.{vlan}\.{host_id}\s+.*\bup\s+up\s*$', output):
            raise ValueError(f'Vlan{vlan}: SVI up/up төлөвт биш')


def dhcp_ready(task, baseline, gateway_baseline):
    gateway_final_check(task, gateway_baseline)
    check_svi_up(task)
    state = read_dhcp(task)
    validate_dhcp(task, state)
    if state != baseline[task.host.name]:
        raise ValueError('Нэгдсэн урьдчилсан шалгалтын дараа DHCP тохиргоо өөрчлөгдсөн')
    return Result(host=task.host, result='PASS')


def configure_dhcp(task, baseline, gateway_baseline):
    dhcp_ready(task, baseline, gateway_baseline)
    exclusions, pools, _ = baseline[task.host.name]
    commands = sorted(expected_exclusions(task.host.name) - exclusions)
    changed = 0
    for vlan, name in VLANS.items():
        if name not in pools:
            commands += [f'ip dhcp pool {name}', *pool_commands(vlan), 'lease 1', 'exit']
            changed += 1
    apply(task, commands)
    validate_dhcp(task, read_dhcp(task), complete=True)
    return Result(host=task.host, changed=bool(commands), result={
        'changed': changed, 'skipped': len(VLANS)-changed, 'verified': len(VLANS)})


def final_distribution(task, baseline):
    gateway_final_check(task, baseline)
    check_svi_up(task)
    validate_dhcp(task, read_dhcp(task), complete=True)
    return Result(host=task.host, result='PASS')


def main():
    os.chdir(BASE_DIR)
    if (set(VLANS) & PROTECTED_VLANS
            or set(ACCESS_PORTS) != ACCESS_SWITCHES
            or any(not set(ports.values()) <= set(VLANS)
                   for ports in ACCESS_PORTS.values())):
        raise ValueError('Төлөвлөсөн VLAN тохиргоо буруу')
    nr = InitNornir(config_file=str(BASE_DIR / 'config.yaml'))
    switches = nr.filter(vendor='Cisco')
    access = switches.filter(role='access')
    distribution = switches.filter(role='distribution')
    expected = set(TRUNK_PORTS)
    dist = set(GATEWAY_DEVICES)
    started = False
    failures = {}
    start = perf_counter()
    try:
        if (set(switches.inventory.hosts) != expected or
                set(access.inventory.hosts) != ACCESS_SWITCHES or
                set(distribution.inventory.hosts) != dist):
            raise ValueError('Inventory бүртгэл зөрчилтэй')
        if any(h.platform != 'cisco_ios' for h in switches.inventory.hosts.values()):
            raise ValueError('Дэмжигдээгүй платформ')
        nr.inventory.defaults.password = getpass('Төхөөрөмжийн SSH нууц үг: ')
        start = perf_counter()
        print('='*75 + '\nХЭРЭГЛЭГЧИЙН VLAN-ИЙН НЭГДСЭН АВТОМАТЖУУЛАЛТ\n' + '='*75)
        def stage(nr, title, task, expected, **kwargs):
            return run_stage(nr, title, task, expected, failures, **kwargs)

        l2 = stage(switches, 'НЭГДСЭН УРЬДЧИЛСАН ШАЛГАЛТ: LAYER 2', precheck, expected)
        l3 = stage(distribution, 'НЭГДСЭН УРЬДЧИЛСАН ШАЛГАЛТ: ҮНДСЭН ГАРЦ БА OSPF', gateway_precheck, dist)
        dhcp_base = stage(distribution, 'НЭГДСЭН УРЬДЧИЛСАН ШАЛГАЛТ: DHCP', dhcp_precheck, dist)
        started = True
        vlan = stage(switches, 'ҮЕ ШАТ 1: VLAN ҮҮСГЭХ', configure_vlan, expected, baseline=l2)
        trunk = stage(switches, 'ҮЕ ШАТ 2: TRUNK ТОХИРГОО', configure_trunks, expected, baseline=l2)
        ports = stage(access, 'ҮЕ ШАТ 3: ACCESS ПОРТЫН ТОХИРГОО', configure_access, ACCESS_SWITCHES, baseline=l2)
        gateway = stage(distribution, 'ҮЕ ШАТ 4: SVI БА HSRP ТОХИРГОО', configure_gateway, dist, baseline=l3)
        post_gateway = {host: data['snapshot'] for host, data in gateway.items()}
        stage(distribution, 'OSPF-ИЙН УРЬДЧИЛСАН ШАЛГАЛТ', ospf_precheck, dist, baseline=post_gateway)
        ospf = stage(distribution, 'ҮЕ ШАТ 5: OSPF-Д СҮЛЖЭЭ ЗАРЛАХ', configure_ospf, dist, baseline=post_gateway)
        stage(distribution, 'DHCP-ИЙН УРЬДЧИЛСАН ШАЛГАЛТ', dhcp_ready, dist, baseline=dhcp_base, gateway_baseline=post_gateway)
        dhcp = stage(distribution, 'ҮЕ ШАТ 6: DHCP ХАЯГ ХУВААРИЛАХ', configure_dhcp, dist, baseline=dhcp_base, gateway_baseline=post_gateway)
        stage(switches, 'ЭЦСИЙН БАТАЛГААЖУУЛАЛТ: LAYER 2', postcheck, expected, baseline=l2)
        stage(distribution, 'ЭЦСИЙН БАТАЛГААЖУУЛАЛТ: LAYER 3 БА DHCP', final_distribution, dist, baseline=post_gateway)
        print('\n' + '='*75 + '\nVLAN АВТОМАТЖУУЛАЛТЫН НЭГДСЭН ҮР ДҮН\n' + '='*75)
        print(f"{'Ажиллагаа':<20} | {'Өөрчилсөн':>10} | {'Алгассан':>10} | {'Баталгаажуулсан':>16}")
        totals = [0, 0, 0]
        for label, data in [('VLAN', vlan), ('Trunk порт', trunk), ('Access порт', ports), ('SVI ба HSRP', gateway), ('OSPF сүлжээ', ospf), ('DHCP хаягийн сан', dhcp)]:
            counts = [sum(d[k] for d in data.values()) for k in ('changed', 'skipped', 'verified')]
            totals = [a+b for a,b in zip(totals, counts)]
            print(f'{label:<20} | {counts[0]:10} | {counts[1]:10} | {counts[2]:16}')
        print('-'*75)
        print(f'{"НИЙТ":<20} | {totals[0]:10} | {totals[1]:10} | {totals[2]:16}')
        healthy = expected - set(failures)
        print(f'Нийт switch: {len(expected)}')
        print(f'Амжилттай: {len(healthy)}')
        print(f'Амжилтгүй: {len(failures)}')
        for host in sorted(expected):
            if host in failures:
                title, reason = failures[host]
                print(f'{host:8} | АМЖИЛТГҮЙ | {title} | {reason}')
            else:
                print(f'{host:8} | АМЖИЛТТАЙ')
        print(f'Баталгаажуулсан объект (үе шатны нийлбэр): {totals[2]}/56')
        if failures:
            print('Автоматжуулалтын төлөв: АМЖИЛТГҮЙ (хэсэгчилсэн үр дүн)')
            print('Алдаатай төхөөрөмжид хэсэгчилсэн тохиргоо үлдсэн байж болно.')
            print('Бүх сүлжээний тохиргоо бүрэн баталгаажаагүй.')
            return 1
        print('Суурь VLAN ба Trunk тохиргоо хадгалагдсан: ТИЙМ')
        print('Удирдлагын VLAN 99 хадгалагдсан: ТИЙМ')
        print('Өмнөх OSPF тохиргоо хадгалагдсан: ТИЙМ')
        print('DHCP хаягийн мужийн шалгалт: АМЖИЛТТАЙ')
        print('Автоматжуулалтын төлөв: АМЖИЛТТАЙ')
        return 0
    except Exception as exc:
        print(f'Автоматжуулалтын төлөв: АМЖИЛТГҮЙ\nАлдаа: {exc}')
        print('Тохиргоо хэсэгчлэн хэрэгжсэн байж болзошгүй; дахин ажиллуулахын өмнө шалгана уу.' if started else 'Тохиргоо хэрэгжүүлээгүй.')
        return 1
    finally:
        print(f'Гүйцэтгэлийн хугацаа: {perf_counter()-start:.3f} секунд')
        nr.close_connections()


if __name__ == '__main__':
    raise SystemExit(main())

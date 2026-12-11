"""EVE-NG лабораторийн Access VLAN өөрчлөлт; RFC-г гараар баталгаажуулна."""
import argparse
import fcntl
import re
import subprocess
from getpass import getpass
from time import perf_counter
from nornir.core.task import Result
from nornir_netmiko.tasks import netmiko_send_command, netmiko_send_config
import backup as b

PORTS = {'Ethernet0/0', 'Ethernet0/1', 'Ethernet0/2'}
VLANS = {10: 'IT', 20: 'HR', 30: 'STAFF'}
ERROR = r'% Invalid input|% Incomplete command|% Ambiguous command|%\s*Error|% Command rejected'


def show(task, command):
    result = task.run(task=netmiko_send_command, command_string=command)[0].result
    if not isinstance(result, str) or re.search(ERROR, result):
        raise ValueError(f'Шалгах команд амжилтгүй: {command}')
    return result


def interface_state(task, port):
    output = show(task, f'show running-config interface {port}')
    lines = output.splitlines()
    if f'interface {port}' not in lines or not any(x.strip() == 'end' for x in lines):
        raise ValueError('Интерфэйсийн тохиргоо бүрэн бус')
    config = {x.strip() for x in lines if x.startswith(' ') and x.strip()}
    if ('switchport mode access' not in config or 'shutdown' in config
            or 'no switchport' in config or any(x.startswith('channel-group ') for x in config)):
        raise ValueError('Өөрчлөх боломжтой access порт биш')
    entries = [x for x in config if x.startswith('switchport access vlan ')]
    if len(entries) != 1:
        raise ValueError('Access VLAN тодорхойгүй эсвэл бүртгэлгүй')
    vlan = int(entries[0].split()[-1])
    if vlan not in VLANS:
        raise ValueError('Хамгаалагдсан эсвэл дэмжигдээгүй VLAN')
    operational = show(task, f'show interfaces {port} switchport')
    if not re.search(r'(?m)^Operational Mode:\s*static access\s*$', operational):
        raise ValueError('Access горим баталгаажаагүй')
    if not re.search(rf'(?m)^Access Mode VLAN:\s*{vlan}\s*\(', operational):
        raise ValueError('Бодит VLAN тохиргоотой зөрүүтэй')
    return vlan, config - set(entries)


def change(task, args):
    if task.host.platform != 'cisco_ios' or task.host.get('role') != 'access':
        raise ValueError('Зөвхөн Cisco access switch дэмжинэ')
    filename = task.host.name + '.cfg'
    state = b.load_state()[filename]
    running = show(task, 'show running-config')
    if running.strip().splitlines()[-1].strip() != 'end':
        raise ValueError('Running-config бүрэн бус')
    normalized = b.sha256(b.normalize_config(filename, (running.rstrip()+'\n').encode()))
    if b.previous_change_status(filename, normalized, state) != 'UNCHANGED':
        raise ValueError('Одоогийн тохиргоотой тохирох баталгаажсан нөөц байхгүй; эхлээд backup.py ажиллуулна уу')
    path = state['archive_path']
    committed = subprocess.check_output(['git', 'show', f'HEAD:{path}'], cwd=b.BASE_DIR)
    if b.sha256(committed) != state['encrypted_sha256']:
        raise ValueError('Local Git архивын хэш утга зөрүүтэй')
    print(f'Нөөц хуулбарын баталгаажуулалт: АМЖИЛТТАЙ | {path}')
    print('Нөөцийн commit:', b.run_command(['git', 'rev-parse', 'HEAD']))
    old, unchanged = interface_state(task, args.interface)
    if old != args.current_vlan:
        raise ValueError(f'Хүлээгдэж буй VLAN: {args.current_vlan}; бодит VLAN: {old}')
    table = show(task, 'show vlan brief')
    for vlan in {args.apply_vlan}:
        if not re.search(rf'(?m)^\s*{vlan}\s+{VLANS[vlan]}\s+active\b', table):
            raise ValueError(f'VLAN {vlan} идэвхгүй')
    print('Урьдчилсан шалгалт: АМЖИЛТТАЙ')
    print(f'Одоогийн VLAN: {old}')
    print(f'Зорилтот VLAN: {args.apply_vlan}')
    task.run(task=netmiko_send_config, config_commands=[
        f'interface {args.interface}', f'switchport access vlan {args.apply_vlan}', 'exit'], error_pattern=ERROR)
    actual, after = interface_state(task, args.interface)
    if after != unchanged:
        raise ValueError('Интерфэйсийн бусад тохиргоо санамсаргүй өөрчлөгдсөн')
    print(f'Бодит VLAN: {actual}')
    print('Интерфэйсийн бусад тохиргоо: ХЭВЭЭР')
    if actual != args.apply_vlan:
        raise ValueError('Шинэ VLAN баталгаажаагүй')
    print('Тохиргооны баталгаажуулалт: АМЖИЛТТАЙ')
    return Result(host=task.host, changed=(old != actual), result=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--device', choices=['S1', 'S2', 'S3'], required=True)
    parser.add_argument('--interface', choices=sorted(PORTS), required=True)
    for flag in ['current-vlan', 'apply-vlan']:
        parser.add_argument('--'+flag, type=int, choices=sorted(VLANS), required=True)
    args = parser.parse_args()
    if args.current_vlan == args.apply_vlan:
        parser.error('Өөрчлөх VLAN ижил байна')
    print('ТОХИРГООНЫ ӨӨРЧЛӨЛТИЙН УДИРДЛАГА')
    print(f'{args.device} / {args.interface} | {args.current_vlan} -> {args.apply_vlan}')
    print('Өөрчлөлтийн хүсэлт (RFC): ГАРААР ХЯНАХ ШААРДЛАГАТАЙ')
    if input('Өөрчлөлтийг баталгаажуулах уу? (y/n): ').strip().lower() != 'y':
        print('ЦУЦАЛСАН; тохиргоо өөрчлөгдөөгүй')
        return 1
    start = perf_counter()
    nr = None
    try:
        with b.LOCK_FILE.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            b.git_precheck()
            nr = b.initialize_nornir(getpass('Төхөөрөмжийн SSH нууц үг: '))
            target = nr.filter(name=args.device)
            if set(target.inventory.hosts) != {args.device}:
                raise ValueError('Зорилтот төхөөрөмжийн Inventory зөрүүтэй')
            result = target.run(task=change, args=args)
            if result.failed:
                for item in result[args.device]:
                    if item.exception:
                        print(f'Алдаа: {item.exception}')
                print('Өөрчлөлт: АМЖИЛТГҮЙ; дахин оролдохын өмнө бодит тохиргоог шалгана уу')
                return 1
            print('Тохиргооны өөрчлөлт: АМЖИЛТТАЙ')
            print('Өөрчлөлтийн хүсэлт (RFC): ГАРААР БАТАЛГААЖУУЛАХ ХҮЛЭЭЛТТЭЙ')
            print('Startup-config: ХАДГАЛААГҮЙ')
            return 0
    except Exception as exc:
        print(f'Өөрчлөлт: АМЖИЛТГҮЙ | {exc}')
        print('Дахин оролдохын өмнө төхөөрөмжийн төлөвийг шалгана уу')
        return 1
    finally:
        if nr is not None:
            nr.close_connections()
        print(f'Гүйцэтгэлийн хугацаа: {perf_counter()-start:.3f} секунд')


if __name__ == '__main__':
    raise SystemExit(main())

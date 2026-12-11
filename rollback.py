"""Local Git-ийн шифрлэсэн нөөцөөс Access VLAN тохиргоог сэргээх."""
import argparse
import fcntl
import os
import hashlib
import re
import subprocess
import sys
from pathlib import Path
from getpass import getpass
from time import perf_counter
from nornir.core.task import Result
from nornir_netmiko.tasks import netmiko_send_config
import backup as b
from change import PORTS, VLANS, ERROR, show, interface_state


def archived_interface(raw, port):
    text = raw.decode('utf-8')
    if not text.strip().endswith('\nend'):
        raise ValueError('Архивын тохиргоо бүрэн бус')
    blocks = re.findall(rf'(?m)^interface {re.escape(port)}\s*\n((?:[ \t]+[^\n]*\n)+)', text)
    if len(blocks) != 1:
        raise ValueError('Архив дахь интерфэйс олдсонгүй эсвэл давхардсан')
    config = {x.strip() for x in blocks[0].splitlines() if x.strip()}
    entries = [x for x in config if re.fullmatch(r'switchport access vlan \d+', x)]
    if len(entries) != 1 or 'switchport mode access' not in config:
        raise ValueError('Архивын Access тохиргоо буруу')
    vlan = int(entries[0].split()[-1])
    if vlan not in VLANS:
        raise ValueError('Хамгаалагдсан эсвэл дэмжигдээгүй VLAN')
    return vlan, config - set(entries)


def normalized(filename, raw):
    return b.sha256(b.normalize_config(filename, raw))


def restore(task, args, raw):
    if task.host.platform != 'cisco_ios' or task.host.get('role') != 'access':
        raise ValueError('Зөвхөн Cisco Access Switch дэмжинэ')
    filename = task.host.name + '.cfg'
    desired, archived_other = archived_interface(raw, args.interface)
    current, other = interface_state(task, args.interface)
    if current != args.current_vlan or current == desired:
        raise ValueError('Одоогийн VLAN зөрүүтэй эсвэл сэргээх шаардлагагүй')
    if other != archived_other:
        raise ValueError('Интерфэйсийн бусад тохиргоо зөрүүтэй; гараар шалгана уу')
    running = show(task, 'show running-config')
    if running.strip().splitlines()[-1].strip() != 'end':
        raise ValueError('Одоогийн тохиргоо бүрэн бус')
    current_raw = (running.rstrip()+'\n').encode()
    state = b.load_state()[filename]
    if b.previous_change_status(filename, normalized(filename, current_raw), state) != 'UNCHANGED':
        raise ValueError('Одоогийн нөөц хуулбар баталгаажаагүй')
    committed = subprocess.check_output(['git','show',f"HEAD:{state['archive_path']}"], cwd=b.BASE_DIR)
    if b.sha256(committed) != state['encrypted_sha256']:
        raise ValueError('Одоогийн Git нөөцийн хэш зөрүүтэй')
    pattern = rf'(?m)(^interface {re.escape(args.interface)}\s*\n(?:[ \t]+[^\n]*\n)*?[ \t]+switchport access vlan ){current}(?=\s*$)'
    projected, count = re.subn(pattern, lambda m: m[1]+str(desired), running)
    if count != 1 or normalized(filename, (projected.rstrip()+'\n').encode()) != normalized(filename, raw):
        raise ValueError('Сэргээхээр тооцсон бүрэн тохиргоо архивтай зөрүүтэй; өөрчлөлт хийгдээгүй')
    if not re.search(rf'(?m)^\s*{desired}\s+{VLANS[desired]}\s+active\b', show(task,'show vlan brief')):
        raise ValueError('Архивын VLAN идэвхгүй байна')
    print('Одоогийн нөөц хуулбарын баталгаажуулалт: АМЖИЛТТАЙ')
    print('Сэргээхээр тооцсон тохиргоо архивтай: ТОХИРСОН')
    print('Урьдчилсан шалгалт: АМЖИЛТТАЙ')
    print(f'Одоогийн VLAN: {current}\nАрхивын VLAN: {desired}\nСэргээх VLAN: {desired}')
    task.run(task=netmiko_send_config, config_commands=[f'interface {args.interface}', f'switchport access vlan {desired}', 'exit'], error_pattern=ERROR)
    actual, after = interface_state(task, args.interface)
    restored = show(task, 'show running-config')
    if actual != desired or after != archived_other or normalized(filename,(restored.rstrip()+'\n').encode()) != normalized(filename,raw):
        raise ValueError('Сэргээсний дараах баталгаажуулалт амжилтгүй; бодит тохиргоог шалгана уу')
    print(f'Бодит VLAN: {actual}\nИнтерфэйсийн бусад тохиргоо: ХЭВЭЭР')
    print('Нормчилсон бүрэн тохиргоо архивтай: ТОХИРСОН')
    print('Тохиргооны баталгаажуулалт: АМЖИЛТТАЙ')
    return Result(host=task.host, changed=True, result=True)


def recover_from_git(args):
    def git(*argv):
        return subprocess.check_output(['git', *argv], cwd=b.BASE_DIR)
    if not re.fullmatch(r'[0-9a-fA-F]{7,40}', args.commit):
        raise ValueError('Git commit-ийн хэш утгыг оруулна уу')
    commit = git('rev-parse', '--verify', args.commit + '^{commit}').decode().strip()
    paths = git('ls-tree', '-r', '--name-only', commit, '--', 'archive/').decode().splitlines()
    pattern = rf'archive/{re.escape(args.device)}_running_DATE_\d{{4}}\.\d{{2}}\.\d{{2}}_TIME_\d{{2}}\.\d{{2}}\.\d{{2}}_Asia-UB\.cfg\.gpg'
    candidates = sorted(x for x in paths if re.fullmatch(pattern, x))
    if not candidates:
        raise ValueError('Сонгосон Local commit-д төхөөрөмжийн огноотой архив байхгүй')
    path = args.archive or candidates[-1]
    if path not in candidates:
        raise ValueError('Архив сонгосон төхөөрөмж болон commit-той тохирохгүй')
    encrypted = git('show', f'{commit}:{path}')
    digest = hashlib.sha256(encrypted).hexdigest()
    # Автомат түүхэн бүртгэлээс өмнө хадгалсан хэшийг уншина.
    records = b.load_archive_hashes()
    expected = records.get(path)
    if expected is not None:
        if expected != digest:
            raise ValueError('Архивын SHA-256 хэш автомат бүртгэлтэй зөрүүтэй')
    elif args.manifest is not None:
        # Өмнөх туршилтын гараар үүсгэсэн бүртгэлтэй нийцтэй байдал.
        manifest = args.manifest.read_text(encoding='utf-8').splitlines()
        hashes = [line.split(maxsplit=1)[0] for line in manifest
                  if len(line.split(maxsplit=1)) == 2 and line.split(maxsplit=1)[1].lstrip(' *') == path]
        if hashes != [digest]:
            raise ValueError('Архивын SHA-256 хэш өмнөх бүртгэлтэй зөрүүтэй')
    else:
        raise ValueError('Архивын өмнө бүртгэсэн SHA-256 утга байхгүй')
    print(f'Local Git commit: {commit}\nӨмнөх нөөц хуулбар: {path}\nSHA-256 баталгаажуулалт: ТОХИРСОН', flush=True)
    decrypted = subprocess.run(['gpg', '--decrypt'], input=encrypted, stdout=subprocess.PIPE, cwd=b.BASE_DIR, check=True).stdout
    if not decrypted:
        raise ValueError('GPG шифр тайлсан тохиргоо хоосон байна')
    print('GPG шифр тайлалт: АМЖИЛТТАЙ (санах ойд)')
    return decrypted


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--device', required=True, choices=['S1','S2','S3'], help='Төхөөрөмж')
    p.add_argument('--interface', required=True, choices=sorted(PORTS), help='Интерфэйс')
    p.add_argument('--current-vlan', required=True, type=int, choices=sorted(VLANS), help='Одоогийн VLAN')
    p.add_argument('--commit', required=True, help='Өмнөх Git commit')
    p.add_argument('--archive', help='Архивын зам; өгөөгүй бол commit дахь хамгийн сүүлийн огноотой архив')
    p.add_argument('--manifest', type=Path, help='Хуучин SHA-256 бүртгэл (зөвхөн шаардлагатай үед)')
    args = p.parse_args()
    nr = None
    start = perf_counter()
    try:
        os.umask(0o077)
        raw = recover_from_git(args)
        desired, _ = archived_interface(raw,args.interface)
        print('ROLLBACK AUTOMATION')
        print(f'{args.device} / {args.interface} | {args.current_vlan} -> {desired}')
        print('Нөөцийн эх үүсвэр: LOCAL GIT (GitHub-ээс татахгүй)')
        print('Сэргээх тохиргоог баталгаажуулах уу? (y/n): ', end='', flush=True)
        if sys.stdin.buffer.readline().strip().lower() != b'y':
            print('ЦУЦАЛСАН; тохиргоо өөрчлөгдөөгүй')
            return 1
        with b.LOCK_FILE.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            b.git_precheck()
            nr = b.initialize_nornir(getpass('Төхөөрөмжийн SSH нууц үг: '))
            target = nr.filter(name=args.device)
            if set(target.inventory.hosts) != {args.device}:
                raise ValueError('Inventory дахь төхөөрөмжийн бүртгэл зөрүүтэй')
            result = target.run(task=restore,args=args,raw=raw)
            if result.failed:
                for item in result[args.device]:
                    if item.exception:
                        print(f'Алдаа: {item.exception}')
                raise ValueError('Сэргээх ажиллагаа амжилтгүй')
            print('Тохиргоо сэргээх: АМЖИЛТТАЙ\nStartup-config: ХАДГАЛААГҮЙ\nХэрэглэгчийн холболт: ГАРААР ШАЛГАНА')
            return 0
    except Exception as exc:
        print(f'Тохиргоо сэргээх: АМЖИЛТГҮЙ | {exc}\nБодит тохиргоог шалгана уу')
        return 1
    finally:
        if nr is not None:
            nr.close_connections()
        print(f'Гүйцэтгэлийн хугацаа: {perf_counter()-start:.3f} секунд')


if __name__ == '__main__':
    raise SystemExit(main())

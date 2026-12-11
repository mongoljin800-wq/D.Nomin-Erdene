import os
import re
from pathlib import Path
from getpass import getpass
from time import perf_counter

from nornir import InitNornir
from nornir.core.task import Result
from nornir_netmiko.tasks import (
    netmiko_send_command,
    netmiko_send_config
)


BASE_DIR = Path(__file__).resolve().parent.parent
os.chdir(BASE_DIR)

nr = InitNornir(
    config_file=str(BASE_DIR / "config.yaml")
)

nr.inventory.defaults.password = getpass(
    "Төхөөрөмжийн SSH нууц үг: "
)

EXPECTED_HOSTS = {
    "L3-S1", "L3-S2",
    "S1", "S2", "S3",
    "R1", "R2"
}


def read_command(task, command):

    response = task.run(
        task=netmiko_send_command,
        command_string=command
    )

    return response[0].result


# Интерфэйсийн одоогийн тайлбарыг унших
def read_descriptions(task):

    desired = task.host["interface_descriptions"]
    current = {}

    if task.host.platform == "cisco_ios":

        output = read_command(
            task,
            "show interfaces description"
        )

        interfaces = {}

        for line in output.splitlines():

            match = re.match(
                r"^\s*(Et\d+/\d+)\s+"
                r"(?:administratively down|up|down)"
                r"\s+(?:up|down)"
                r"(?:\s+(.*))?\s*$",
                line
            )

            if match:

                name = match.group(1)
                description = (
                    match.group(2) or ""
                ).strip()

                interfaces[name] = description

        for interface in desired:

            short_name = interface.replace(
                "Ethernet", "Et", 1
            )

            if short_name not in interfaces:
                raise ValueError(
                    f"{interface}: Интерфэйс олдсонгүй"
                )

            current[interface] = interfaces[short_name]

    elif task.host.platform == "mikrotik_routeros":

        for interface in desired:

            command = (
                ':put ("DESC-BEGIN" . '
                f'[/interface ethernet get '
                f'[find where name="{interface}"] comment] '
                '. "DESC-END")'
            )

            output = read_command(task, command)

            match = re.search(
                r"(?m)^\s*DESC-BEGIN(.*?)DESC-END\s*$",
                output
            )

            if not match:
                raise ValueError(
                    f"{interface}: Тайлбарыг уншиж чадсангүй"
                )

            current[interface] = match.group(1)

    else:
        raise ValueError("Дэмжигдээгүй төхөөрөмжийн платформ")

    return current


# Inventory болон одоогийн тайлбарыг шалгах
def precheck(task):

    desired = task.host["interface_descriptions"]

    if not isinstance(desired, dict) or not desired:
        raise ValueError("Интерфэйсийн тайлбарын бүртгэл буруу")

    for interface, description in desired.items():

        if task.host.platform == "cisco_ios":
            pattern = r"Ethernet\d+/\d+"

        elif task.host.platform == "mikrotik_routeros":
            pattern = r"ether\d+"

        else:
            raise ValueError("Дэмжигдээгүй төхөөрөмжийн платформ")

        if not re.fullmatch(pattern, interface):
            raise ValueError(
                f"Интерфэйсийн нэр буруу: {interface}"
            )

        if not re.fullmatch(
            r"[A-Za-z0-9_-]{1,64}",
            description
        ):
            raise ValueError(
                f"Интерфэйсийн тайлбар буруу: {description}"
            )

    current = read_descriptions(task)

    for interface, description in desired.items():

        allowed = {
            "",
            description
        }

        # Өмнөх зөвшөөрөгдсөн тайлбар
        if (
            task.host.name in {"S1", "S2", "S3"}
            and interface == "Ethernet0/0"
        ):
            allowed.add("FUTURE-VPC1")

        if current[interface] not in allowed:
            raise ValueError(
                f"{interface}: Одоогийн тайлбар зөрчилтэй: "
                f"{current[interface]}"
            )

    return Result(
        host=task.host,
        result=current
    )


# Олон үйлдвэрлэгчийн төхөөрөмжийн тайлбар тохируулах
def configure_description(task, snapshots):

    desired = task.host["interface_descriptions"]
    before = read_descriptions(task)

    if before != snapshots[task.host.name]:
        raise ValueError(
            "Урьдчилсан шалгалтын дараа тайлбар өөрчлөгдсөн"
        )

    changes = {
        interface: description
        for interface, description in desired.items()
        if before[interface] != description
    }

    skipped = len(desired) - len(changes)

    # Cisco төхөөрөмжийн тохиргоо
    if task.host.platform == "cisco_ios":

        commands = []

        for interface, description in changes.items():

            commands.extend([
                f"interface {interface}",
                f"description {description}",
                "exit"
            ])

        if commands:

            task.run(
                task=netmiko_send_config,
                config_commands=commands,
                error_pattern=(
                    r"% Invalid input|"
                    r"% Incomplete command|"
                    r"% Ambiguous command|"
                    r"%Error"
                )
            )

    # MikroTik төхөөрөмжийн тохиргоо
    elif task.host.platform == "mikrotik_routeros":

        for interface, description in changes.items():

            command = (
                f'/interface ethernet set '
                f'[find where name="{interface}"] '
                f'comment="{description}"'
            )

            output = read_command(task, command)

            if output.strip():
                raise ValueError(
                    f"{interface}: Тодорхойгүй хариу: "
                    f"{output}"
                )

    # Тохиргооны дараах баталгаажуулалт
    after = read_descriptions(task)

    if after != desired:

        mismatches = [
            interface
            for interface in desired
            if after.get(interface) != desired[interface]
        ]

        raise ValueError(
            f"Баталгаажуулалт амжилтгүй: {mismatches}"
        )

    return Result(
        host=task.host,
        changed=bool(changes),
        result={
            "before": before,
            "after": after,
            "changed": len(changes),
            "skipped": skipped,
            "verified": len(after)
        }
    )


start = perf_counter()

try:

    print("\n" + "=" * 75)
    print("ИНТЕРФЭЙСИЙН ТАЙЛБАРЫН АВТОМАТЖУУЛАЛТ")
    print("=" * 75)

    if set(nr.inventory.hosts) != EXPECTED_HOSTS:
        raise SystemExit("Inventory дахь төхөөрөмжийн бүртгэл зөрүүтэй")

    print("\n1: УРЬДЧИЛСАН ШАЛГАЛТ")
    print("-" * 75)

    checks = nr.run(task=precheck)

    for name, result in checks.items():

        status = (
            "АМЖИЛТГҮЙ"
            if result.failed
            else "АМЖИЛТТАЙ"
        )

        print(f"{name:8} | {status}")

        if result.failed:
            for item in result:
                if item.exception:
                    print(f"Алдаа: {item.exception}")

    if checks.failed or set(checks) != EXPECTED_HOSTS:
        raise SystemExit(
            "Урьдчилсан шалгалт амжилтгүй. Тохиргоо хийгдээгүй."
        )

    snapshots = {
        name: result[0].result
        for name, result in checks.items()
    }

    results = nr.run(
        task=configure_description,
        snapshots=snapshots
    )

    elapsed = perf_counter() - start

    print("\n2: ТОХИРГОО БА БАТАЛГААЖУУЛАЛТ")
    print("-" * 75)

    successful = 0
    total_changed = 0
    total_skipped = 0
    total_verified = 0

    for name, result in results.items():

        if result.failed:

            print(f"\n{name:8} | АМЖИЛТГҮЙ")

            for item in result:
                if item.exception:
                    print(f"Алдаа: {item.exception}")

        else:

            successful += 1
            data = result[0].result

            total_changed += data["changed"]
            total_skipped += data["skipped"]
            total_verified += data["verified"]

            status = (
                "ӨӨРЧЛӨГДСӨН"
                if data["changed"]
                else "ӨӨРЧЛӨЛТГҮЙ"
            )

            print(
                f"\n{name:8} | АМЖИЛТТАЙ | {status}"
            )

            for interface, description in data["after"].items():

                old = data["before"][interface]

                action = (
                    "ШИНЭЧИЛСЭН"
                    if old != description
                    else "АЛГАСАН"
                )

                print(
                    f"  {interface:15} | "
                    f"{description:24} | {action}"
                )

            print(f"  Өөрчилсөн: {data['changed']}")
            print(f"  Алгассан: {data['skipped']}")
            print(f"  Баталгаажуулсан: {data['verified']}")

    print("\n" + "=" * 75)
    print("ИНТЕРФЭЙСИЙН ТАЙЛБАРЫН АВТОМАТЖУУЛАЛТЫН ҮР ДҮН")
    print("=" * 75)

    print(f"Нийт төхөөрөмж: {len(results)}")
    print(f"Амжилттай: {successful}")
    print(f"Амжилтгүй: {len(results) - successful}")
    print(f"Өөрчилсөн тохиргоо: {total_changed}")
    print(f"Алгассан тохиргоо: {total_skipped}")
    print(f"Баталгаажуулсан тохиргоо: {total_verified}")
    print(f"Гүйцэтгэлийн хугацаа: {elapsed:.3f} секунд")

    print(
        "Автоматжуулалт: "
        + (
            "АМЖИЛТГҮЙ"
            if results.failed or successful != len(EXPECTED_HOSTS)
            else "АМЖИЛТТАЙ"
        )
    )

    print("=" * 75)

    if results.failed or successful != len(EXPECTED_HOSTS):
        raise SystemExit(1)

finally:
    nr.close_connections()

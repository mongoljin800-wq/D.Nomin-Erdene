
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

VLANS = [10, 20, 30]

PRIORITIES = {
    "L3-S1": 4096,
    "L3-S2": 8192
}

nr = InitNornir(
    config_file=str(BASE_DIR / "config.yaml")
)

nr.inventory.defaults.password = getpass(
    "Төхөөрөмжийн SSH нууц үг: "
)

distribution = nr.filter(role="distribution")


# STP-ийн Root болон Bridge Priority утгыг унших
def read_stp(task, vlan_id):

    response = task.run(
        task=netmiko_send_command,
        command_string=f"show spanning-tree vlan {vlan_id}"
    )

    output = response[0].result

    root = re.search(
        r"Root ID\s+Priority\s+(\d+)",
        output
    )

    bridge = re.search(
        r"Bridge ID\s+Priority\s+(\d+)",
        output
    )

    if not root or not bridge:
        raise ValueError(
            f"VLAN {vlan_id}: STP мэдээлэл буруу эсвэл дутуу"
        )

    return {
        "root_priority": int(root.group(1)),
        "bridge_priority": int(bridge.group(1))
    }


# Төхөөрөмж болон VLAN-уудыг урьдчилан шалгах
def precheck(task):

    if task.host.name not in PRIORITIES:
        raise ValueError("Төлөвлөөгүй төхөөрөмж")

    if task.host.platform != "cisco_ios":
        raise ValueError("Дэмжигдээгүй платформ")

    for vlan_id in VLANS + [99]:
        read_stp(task, vlan_id)

    return Result(
        host=task.host,
        result="Урьдчилсан шалгалт амжилттай"
    )


# STP тохиргоог хэрэгжүүлж баталгаажуулах
def configure_stp(task):

    priority = PRIORITIES[task.host.name]

    management_before = read_stp(task, 99)

    commands = []
    changed = []
    skipped = []

    for vlan_id in VLANS:

        current = read_stp(task, vlan_id)

        expected = priority + vlan_id

        if current["bridge_priority"] != expected:

            commands.append(
                f"spanning-tree vlan {vlan_id} "
                f"priority {priority}"
            )

            changed.append(vlan_id)

        else:
            skipped.append(vlan_id)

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

    verified = {}

    for vlan_id in VLANS:

        current = read_stp(task, vlan_id)

        expected = priority + vlan_id

        if current["bridge_priority"] != expected:
            raise ValueError(
                f"VLAN {vlan_id}: Priority баталгаажуулалт амжилтгүй"
            )

        verified[vlan_id] = current["bridge_priority"]

    management_after = read_stp(task, 99)

    if management_before != management_after:
        raise ValueError(
            "Management VLAN 99-ийн STP Priority өөрчлөгдсөн"
        )

    return Result(
        host=task.host,
        changed=bool(changed),
        result={
            "priority": priority,
            "changed": changed,
            "skipped": skipped,
            "verified": verified,
            "management": "ӨӨРЧЛӨЛТГҮЙ"
        }
    )


start = perf_counter()

try:

    print("\n" + "=" * 75)
    print("STP АВТОМАТЖУУЛАЛТ")
    print("=" * 75)
    print("\n1: УРЬДЧИЛСАН ШАЛГАЛТ")
    print("-" * 75)

    checks = distribution.run(task=precheck)

    for name, result in checks.items():

        status = "АМЖИЛТГҮЙ" if result.failed else "АМЖИЛТТАЙ"

        print(f"{name:8} | {status}")

        if result.failed:
            for item in result:
                if item.exception:
                    print(item.exception)

    if checks.failed or set(checks) != set(PRIORITIES):
        raise SystemExit(
            "Урьдчилсан шалгалт амжилтгүй. Тохиргоо хийгдээгүй."
        )

    print("\n2: STP ТОХИРГОО БА БАТАЛГААЖУУЛАЛТ")
    print("-" * 75)
    results = distribution.run(task=configure_stp)

    elapsed = perf_counter() - start


    success = 0
    total_changed = 0
    total_skipped = 0
    total_verified = 0

    for name, result in results.items():

        if result.failed:

            print(f"{name:8} | АМЖИЛТГҮЙ")

            for item in result:
                if item.exception:
                    print(f"Алдаа: {item.exception}")

        else:

            success += 1

            data = result[0].result

            total_changed += len(data["changed"])
            total_skipped += len(data["skipped"])
            total_verified += len(data["verified"])

            status = (
                "ӨӨРЧЛӨГДСӨН"
                if data["changed"]
                else "ӨӨРЧЛӨЛТГҮЙ"
            )

            print(f"{name:8} | АМЖИЛТТАЙ | {status}")

            print(f"  Bridge Priority: {data['priority']}")

            for vlan_id, priority in data["verified"].items():
                print(
                    f"  VLAN {vlan_id}: "
                    f"Priority {priority}"
                )

            print(f"  Management VLAN 99: {data['management']}")

    print("\n" + "=" * 75)
    print("STP АВТОМАТЖУУЛАЛТЫН ҮР ДҮН")
    print("=" * 75)
    print(f"Нийт төхөөрөмж: {len(results)}")
    print(f"Амжилттай: {success}")
    print(f"Амжилтгүй: {len(results) - success}")
    print(f"Өөрчилсөн тохиргоо: {total_changed}")
    print(f"Алгассан тохиргоо: {total_skipped}")
    print(f"Баталгаажуулсан тохиргоо: {total_verified}")
    print(f"Гүйцэтгэлийн хугацаа: {elapsed:.3f} секунд")
    print("Автоматжуулалт: " + ("АМЖИЛТГҮЙ" if results.failed else "АМЖИЛТТАЙ"))
    print("=" * 75)

    if results.failed:
        raise SystemExit(1)

finally:
    distribution.close_connections()

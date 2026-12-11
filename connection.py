
import os
from pathlib import Path
from getpass import getpass
from time import perf_counter

from nornir import InitNornir
from nornir_netmiko.tasks import netmiko_send_command


# Төслийн үндсэн хавтас
BASE_DIR = Path(__file__).resolve().parent.parent
os.chdir(BASE_DIR)

# Nornir эхлүүлэх
nr = InitNornir(config_file=str(BASE_DIR / "config.yaml"))

# SSH нууц үг
nr.inventory.defaults.password = getpass(
    "Төхөөрөмжийн SSH нууц үг: "
)


# SSH холболтыг шалгах
def connection_test(task):
    if task.host.platform == "cisco_ios":
        command = "show version"

    elif task.host.platform == "mikrotik_routeros":
        command = "/system resource print"

    else:
        raise ValueError("Дэмжигдээгүй платформ")

    task.run(
        task=netmiko_send_command,
        command_string=command
    )


# Гүйцэтгэлийн хугацааг хэмжих
start = perf_counter()

try:
    results = nr.run(task=connection_test)

    elapsed = perf_counter() - start

    print("\n" + "=" * 70)
    print("SSH ХОЛБОЛТЫН ҮР ДҮН")
    print("=" * 70)

    print(f"{'Төхөөрөмж':8} | {'IP хаяг':15} | Үр дүн")
    print("-" * 70)

    success = 0

    for hostname, result in results.items():
        host = nr.inventory.hosts[hostname]

        if result.failed:
            print(
                f"{hostname:8} | "
                f"{host.hostname:15} | АМЖИЛТГҮЙ"
            )

            for item in result:
                if item.exception:
                    print(f"Алдаа: {item.exception}")

        else:
            success += 1

            print(
                f"{hostname:8} | "
                f"{host.hostname:15} | АМЖИЛТТАЙ"
            )

    print("-" * 70)
    print(f"Нийт төхөөрөмж: {len(results)}")
    print(f"Амжилттай: {success}")
    print(f"Амжилтгүй: {len(results) - success}")
    print(f"Гүйцэтгэлийн хугацаа: {elapsed:.3f} секунд")
    print("=" * 70)

finally:
    nr.close_connections()

import os
import re
import json
import stat
import fcntl
import hashlib
import subprocess

from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import datetime
from zoneinfo import ZoneInfo
from time import perf_counter

from nornir import InitNornir
from nornir.core.task import Result
from nornir.core.inventory import ConnectionOptions
from nornir_netmiko.tasks import netmiko_send_command


# ==================================================
# ТӨСЛИЙН ТОХИРГОО
# ==================================================

BASE_DIR = Path(__file__).resolve().parent.parent

os.chdir(BASE_DIR)
os.umask(0o077)

BACKUP_DIR = BASE_DIR / "backups"
BASELINE_DIR = BACKUP_DIR / "baseline"
ARCHIVE_DIR = BASE_DIR / "archive"

CREDENTIAL_FILE = BASE_DIR / ".env"
STATE_FILE = BACKUP_DIR / ".backup-state.json"
ARCHIVE_HASH_FILE = BACKUP_DIR / ".archive-sha256.json"
LOCK_FILE = BACKUP_DIR / ".backup.lock"

GPG_RECIPIENT = (
    "REPLACE_WITH_GPG_FINGERPRINT"
)

GIT_REMOTE = "github-backup"
GIT_BRANCH = "main"
BACKUP_TIMEZONE = ZoneInfo("Asia/Ulaanbaatar")

# Дэлгэцэд харуулах төлөвийн Монгол нэршил
status_mn = {
    "CHANGED": "ӨӨРЧЛӨЛТТЭЙ",
    "UNCHANGED": "ӨӨРЧЛӨЛТГҮЙ",
    "UNVERIFIED": "БАТАЛГААЖААГҮЙ"
}

EXPECTED_DEVICES = {
    "L3-S1": "cisco_ios",
    "L3-S2": "cisco_ios",
    "S1": "cisco_ios",
    "S2": "cisco_ios",
    "S3": "cisco_ios",
    "R1": "mikrotik_routeros",
    "R2": "mikrotik_routeros"
}

EXPECTED_FILES = {
    name + (
        ".cfg" if platform == "cisco_ios"
        else ".rsc"
    )
    for name, platform in EXPECTED_DEVICES.items()
}


# Огноо, цаг агуулсан шифрлэгдсэн архивын файлын нэр.
def archive_name(filename, timestamp):
    if filename not in EXPECTED_FILES:
        raise ValueError("Нөөц файлын нэр зөвшөөрөгдөөгүй")
    host = Path(filename).stem
    extension = Path(filename).suffix
    config_type = "running" if extension == ".cfg" else "export"
    stamp = timestamp.strftime("DATE_%Y.%m.%d_TIME_%H.%M.%S_Asia-UB")
    return f"{host}_{config_type}_{stamp}{extension}.gpg"


def is_snapshot_path(relative, filename):
    if filename not in EXPECTED_FILES:
        return False
    host = Path(filename).stem
    extension = Path(filename).suffix
    config_type = "running" if extension == ".cfg" else "export"
    pattern = (rf"archive/{re.escape(host)}_{config_type}_"
               rf"(DATE_[0-9]{{4}}\.[0-9]{{2}}\.[0-9]{{2}}_TIME_[0-9]{{2}}\.[0-9]{{2}}\.[0-9]{{2}}_Asia-UB)"
               rf"{re.escape(extension)}\.gpg")
    match = re.fullmatch(pattern, relative)
    if not match:
        return False
    try:
        datetime.strptime(match[1], "DATE_%Y.%m.%d_TIME_%H.%M.%S_Asia-UB")
    except ValueError:
        return False
    return True


def allowed_archive_path(relative):
    return any(
        relative == f"archive/baseline/{filename}.gpg"
        or is_snapshot_path(relative, filename)
        for filename in EXPECTED_FILES
    )


# ==================================================
# ЕРӨНХИЙ ФУНКЦҮҮД
# ==================================================

def run_command(args, timeout=120):

    result = subprocess.run(
        args,
        cwd=BASE_DIR,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout
    )

    if result.returncode != 0:

        raise RuntimeError(
            f"{args[0]} команд амжилтгүй болсон "
            f"(гаралтын код {result.returncode})"
        )

    return result.stdout.strip()


def sha256(data):

    return hashlib.sha256(data).hexdigest()


def file_sha256(path):

    return sha256(path.read_bytes())


def atomic_write(path, data):

    temporary = path.with_name(
        path.name + ".tmp"
    )

    try:

        temporary.write_bytes(data)
        temporary.chmod(0o600)
        temporary.replace(path)

    finally:

        if temporary.exists():
            temporary.unlink()


def prepare_directory(path):

    if path.is_symlink():
        raise RuntimeError("Хавтас буруу")

    path.mkdir(mode=0o700, exist_ok=True)
    path.chmod(0o700)


# ==================================================
# НЭВТРЭХ МЭДЭЭЛЭЛ УНШИХ
# ==================================================

def load_credentials():

    if CREDENTIAL_FILE.is_symlink():

        raise RuntimeError(
            "Нэвтрэх мэдээллийн файл буруу"
        )

    if not CREDENTIAL_FILE.is_file():

        raise RuntimeError(
            "Нэвтрэх мэдээллийн файл олдсонгүй"
        )

    info = CREDENTIAL_FILE.stat()

    if stat.S_IMODE(info.st_mode) != 0o600:

        raise RuntimeError(
            "Нэвтрэх мэдээллийн файлын эрх 600 байх ёстой"
        )

    if info.st_uid != os.getuid():

        raise RuntimeError(
            "Нэвтрэх мэдээллийн файл эзэмшигч буруу"
        )

    with CREDENTIAL_FILE.open(
        "r", encoding="utf-8"
    ) as file:

        credentials = json.load(file)

    password = credentials.get(
        "DEVICE_SSH_PASSWORD"
    )

    if not isinstance(password, str) or not password:

        raise RuntimeError(
            "SSH нэвтрэх мэдээлэл буруу"
        )

    print("Нэвтрэх мэдээлэл: АМЖИЛТТАЙ")

    return password


# ==================================================
# GIT УРЬДЧИЛСАН ШАЛГАЛТ
# ==================================================

def git_precheck():

    branch = run_command([
        "git",
        "branch",
        "--show-current"
    ])

    if branch != GIT_BRANCH:

        raise RuntimeError(
            "Git салбар буруу"
        )

    remote = run_command([
        "git",
        "remote",
        "get-url",
        GIT_REMOTE
    ])

    expected_remote = (
        "git@github.com:"
        "YOUR_USERNAME/PRIVATE_BACKUP_REPOSITORY.git"
    )

    push_remote = run_command(["git", "remote", "get-url", "--push", GIT_REMOTE])
    if remote != expected_remote or push_remote != expected_remote:

        raise RuntimeError(
            "Git алсын repository хаяг буруу"
        )

    staged = run_command([
        "git",
        "diff",
        "--cached",
        "--name-only"
    ])

    if staged:

        raise RuntimeError(
            "Git staging хэсэг хоосон биш"
        )

    archive_changes = run_command([
        "git",
        "status",
        "--porcelain",
        "--",
        "archive/"
    ])

    if archive_changes:

        raise RuntimeError(
            "Commit хийгдээгүй архивын өөрчлөлт илэрсэн"
        )

    tracked = run_command([
        "git",
        "ls-files"
    ]).splitlines()

    for name in tracked:

        if (
            name.startswith("backups/")
            or name.startswith("logs/")
            or name.startswith(".venv/")
            or Path(name).name == ".env"
        ):

            raise RuntimeError(
                "Хамгаалагдсан файл Git-д бүртгэгдсэн"
            )

    for name in tracked:
        if name.startswith("archive/"):
            if not allowed_archive_path(name):
                raise RuntimeError("Зөвшөөрөгдөөгүй архивын файл Git-д бүртгэгдсэн")
            path = BASE_DIR / name
            if path.is_symlink() or path.parent.is_symlink() or ARCHIVE_DIR.is_symlink():
                raise RuntimeError("Архивт зөвшөөрөгдөөгүй симбол холбоос байна")

    print("Git урьдчилсан шалгалт: АМЖИЛТТАЙ")


# ==================================================
# NORNIR ЭХЛҮҮЛЭХ
# ==================================================

def initialize_nornir(password):

    nr = InitNornir(
        config_file=str(BASE_DIR / "config.yaml")
    )

    if set(nr.inventory.hosts) != set(
        EXPECTED_DEVICES
    ):

        raise RuntimeError(
            "Inventory дахь төхөөрөмжийн бүртгэл зөрүүтэй"
        )

    nr.inventory.defaults.password = password

    for name, host in nr.inventory.hosts.items():

        if host.platform != EXPECTED_DEVICES[name]:

            raise RuntimeError(
                f"{name}: Төхөөрөмжийн платформ зөрүүтэй"
            )

        existing = host.get_connection_parameters(
            "netmiko"
        )

        extras = dict(existing.extras or {})

        extras.update({
            "ssh_strict": True,
            "system_host_keys": True,
            "conn_timeout": 10,
            "auth_timeout": 20,
            "banner_timeout": 20
        })

        host.connection_options["netmiko"] = (
            ConnectionOptions(
                hostname=existing.hostname,
                port=existing.port,
                username=existing.username,
                password=password,
                platform=existing.platform,
                extras=extras
            )
        )

    print("Inventory шалгалт: АМЖИЛТТАЙ")
    print("SSH түлхүүрийн баталгаажуулалт: ИДЭВХТЭЙ")

    return nr


# ==================================================
# ТОХИРГОО НӨӨЦЛӨХ ҮЙЛДЭЛ
# ==================================================

def backup_config(task):

    if task.host.platform == "cisco_ios":

        command = "show running-config"
        extension = ".cfg"

    elif task.host.platform == "mikrotik_routeros":

        command = "/export"
        extension = ".rsc"

    else:

        raise ValueError("Дэмжигдээгүй платформ")

    response = task.run(
        task=netmiko_send_command,
        command_string=command,
        read_timeout=60
    )

    config = response[0].result

    if not isinstance(config, str):

        raise ValueError(
            "Тохиргооны гаралт буруу"
        )

    if not config.strip():

        raise ValueError(
            "Тохиргоо хоосон"
        )

    if extension == ".cfg":

        if config.strip().splitlines()[-1].strip() != "end":

            raise ValueError(
                "Cisco тохиргоо бүрэн бус"
            )

    if extension == ".rsc":

        if "#error exporting" in config.lower():

            raise ValueError(
                "RouterOS export үйлдлийн алдаа"
            )

        if not any(
            line.startswith("/")
            for line in config.splitlines()
        ):

            raise ValueError(
                "RouterOS export гаралт буруу"
            )

    content = (
        config.rstrip() + "\n"
    ).encode("utf-8")

    return Result(
        host=task.host,
        result={
            "filename": task.host.name + extension,
            "content": content,
            "size": len(content)
        }
    )


def collect_backups(nr):

    start = perf_counter()

    try:

        results = nr.run(
            task=backup_config
        )

    finally:

        nr.close_connections()

    elapsed = perf_counter() - start

    collected = {}

    print("\n" + "=" * 75)
    print("1. НӨӨЦ ХУУЛБАРЛАЛТ")
    print("=" * 75)

    for hostname, result in results.items():

        if result.failed:

            print(f"{hostname:8} | АМЖИЛТГҮЙ")

            for item in result:

                if item.exception:

                    print(
                        "Алдааны төрөл:",
                        type(item.exception).__name__
                    )

            continue

        data = result[0].result

        collected[data["filename"]] = (
            data["content"]
        )

        print(
            f"{hostname:8} | АМЖИЛТТАЙ | "
            f"{data['size']} байт"
        )

    print("-" * 75)
    print(f"Нийт төхөөрөмж: {len(EXPECTED_DEVICES)}")
    print(f"Амжилттай: {len(collected)}")
    print(
        f"Амжилтгүй: "
        f"{len(EXPECTED_DEVICES) - len(collected)}"
    )
    print(f"Нөөцлөлтийн хугацаа: {elapsed:.3f} секунд")

    if not set(collected).issubset(EXPECTED_FILES):
        raise RuntimeError("Танигдаагүй нөөц файл илэрсэн")

    if not collected:
        raise RuntimeError("Нэг ч төхөөрөмж нөөцлөгдөөгүй; архив шинэчлэгдээгүй")

    for filename in sorted(EXPECTED_FILES - set(collected)):
        print(f"{Path(filename).stem:8} | Өмнөх нөөцийг хэвээр хадгална")

    print("Нөөцийн баталгаажуулалт: АМЖИЛТТАЙ" if set(collected) == EXPECTED_FILES
          else "Нөөцийн баталгаажуулалт: ХЭСЭГЧЛЭН АМЖИЛТТАЙ")

    return collected


# ==================================================
# ТОХИРГООНЫ ӨӨРЧЛӨЛТ ИЛРҮҮЛЭХ
# ==================================================

def normalize_config(filename, content):

    output = []

    text = content.decode("utf-8")

    for line in text.splitlines():

        stripped = line.strip()

        if filename.endswith(".cfg"):

            if stripped.startswith((
                "Building configuration",
                "Current configuration",
                "! Last configuration change",
                "! NVRAM config last updated"
            )):

                continue

        elif filename.endswith(".rsc"):

            if re.match(
                r"^# .+ by RouterOS ",
                stripped
            ):

                continue

        output.append(line.rstrip())

    return (
        "\n".join(output).strip() + "\n"
    ).encode("utf-8")


def load_state():

    if not STATE_FILE.exists():

        return {}

    with STATE_FILE.open(
        "r", encoding="utf-8"
    ) as file:

        state = json.load(file)

    if not isinstance(state, dict):

        raise RuntimeError(
            "Нөөцийн төлөв буруу"
        )

    return state


# ==================================================
# GPG ШИФРЛЭЛТ
# ==================================================

def encrypt_file(source, destination):

    run_command([
        "gpg",
        "--batch",
        "--yes",
        "--no-tty",
        "--trust-model", "always",
        "--recipient", GPG_RECIPIENT,
        "--cipher-algo", "AES256",
        "--output", str(destination),
        "--encrypt", str(source)
    ])

    if not destination.is_file():

        raise RuntimeError(
            "Шифрлэгдсэн файл олдсонгүй"
        )

    if destination.stat().st_size == 0:

        raise RuntimeError(
            "Шифрлэгдсэн файл хоосон"
        )

    destination.chmod(0o600)


def previous_change_status(filename, normalized_hash, previous):
    # Тохиргоог харьцуулахын өмнө сүүлийн архивыг баталгаажуулах.
    if not isinstance(previous, dict):
        return "UNVERIFIED"
    relative = previous.get("archive_path")
    if not isinstance(relative, str) or not (
        is_snapshot_path(relative, filename)
    ):
        return "UNVERIFIED"
    path = BASE_DIR / relative
    previous_hash = previous.get("config_sha256")
    if (not isinstance(previous_hash, str)
            or not re.fullmatch(r"[0-9a-f]{64}", previous_hash)
            or not path.is_file() or path.is_symlink()
            or path.parent.is_symlink() or ARCHIVE_DIR.is_symlink()
            or previous.get("encrypted_sha256") != file_sha256(path)):
        return "UNVERIFIED"
    return "UNCHANGED" if previous_hash == normalized_hash else "CHANGED"


# Огноотой архивын SHA-256 хэшийн түүхэн бүртгэл.
# Зөвхөн өмнө бүртгэгдсэн backup-state-ийн утгыг баталгаажуулж хадгална.
# Хуучин архивыг дахин хэшлээд өмнөх бүртгэл мэт нөхөж үүсгэхгүй.
def load_archive_hashes():
    if ARCHIVE_HASH_FILE.is_symlink():
        raise RuntimeError("SHA-256 бүртгэлийн файл буруу")
    if not ARCHIVE_HASH_FILE.exists():
        return {}
    info = ARCHIVE_HASH_FILE.stat()
    if (not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.getuid()):
        raise RuntimeError("SHA-256 бүртгэлийн файлын эрх эсвэл эзэмшигч буруу")
    with ARCHIVE_HASH_FILE.open("r", encoding="utf-8") as file:
        records = json.load(file)
    if not isinstance(records, dict):
        raise RuntimeError("SHA-256 бүртгэлийн бүтэц буруу")
    for relative, digest in records.items():
        if (not any(is_snapshot_path(relative, name) for name in EXPECTED_FILES)
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise RuntimeError("SHA-256 бүртгэлийн утга буруу")
    return records


def register_archive_hashes(state, filenames):
    # Энэ функц backup.py-ийн file lock дотор дуудагдана.
    # Хэш нь state-аас авсан утга; архивын одоогийн хэшийг шинээр
    # итгэмжлэгдсэн утга гэж бүртгэхгүй.
    records = load_archive_hashes()
    added = 0
    for filename in sorted(filenames):
        entry = state[filename]
        relative = entry.get("archive_path")
        digest = entry.get("encrypted_sha256")
        if (not isinstance(relative, str)
                or not is_snapshot_path(relative, filename)
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise RuntimeError(f"{filename}: Архивын SHA-256 мэдээлэл буруу")
        if previous_change_status(filename, entry.get("config_sha256"), entry) != "UNCHANGED":
            raise RuntimeError(f"{filename}: Өмнөх архив баталгаажаагүй")
        committed = subprocess.check_output(
            ["git", "show", f"HEAD:{relative}"], cwd=BASE_DIR, timeout=120
        )
        if sha256(committed) != digest:
            raise RuntimeError(f"{filename}: Local Git архивын SHA-256 зөрүүтэй")
        if relative in records:
            if records[relative] != digest:
                raise RuntimeError(f"{filename}: Түүхэн SHA-256 бүртгэл зөрүүтэй")
        else:
            records[relative] = digest
            added += 1
    if added:
        atomic_write(
            ARCHIVE_HASH_FILE,
            (json.dumps(records, indent=2, sort_keys=True) + "\n").encode("utf-8")
        )
    return added


def prepare_archive(collected, temporary_dir, timestamp):
    state = load_state()
    # Холбогдоогүй төхөөрөмжийн өмнөх төлөвийг хадгална.
    new_state = dict(state)
    prepared = {}

    print("\n" + "=" * 75)
    print("2. ӨӨРЧЛӨЛТ ИЛРҮҮЛЭЛТ БА GPG ШИФРЛЭЛТ")
    print("=" * 75)
    print(f"Архивын огноо, цаг: {timestamp.isoformat(timespec='seconds')}")

    # Төлөв баталгаажаагүй бол зогсоож, зөвхөн өөрчлөлттэй үед архив үүсгэх.
    if set(state) != EXPECTED_FILES:
        raise RuntimeError("Нөөцийн төлөв бүрэн бус; нөөцлөхөөс өмнө шалгаж эсвэл сэргээнэ үү")
    for filename, content in sorted(collected.items()):
        if previous_change_status(filename, sha256(normalize_config(filename, content)), state[filename]) == "UNVERIFIED":
            raise RuntimeError(f"{filename}: Өмнөх архив эсвэл төлөвийг баталгаажуулж чадсангүй")

    for filename, content in sorted(collected.items()):
        host = Path(filename).stem
        normalized_hash = sha256(normalize_config(filename, content))
        previous = state.get(filename, {})
        status = previous_change_status(filename, normalized_hash, previous)
        if status == "UNVERIFIED":
            raise RuntimeError(f"{host}: Өмнөх архив эсвэл төлөвийг баталгаажуулж чадсангүй")
        if status == "UNCHANGED":
            new_state[filename] = dict(previous, change_status=status)
            print(f"{host:8} | ӨӨРЧЛӨЛТГҮЙ | АЛГАСАН")
            continue

        destination = ARCHIVE_DIR / archive_name(filename, timestamp)
        if destination.parent.is_symlink():
            raise RuntimeError(f"Архивын хавтас буруу: {host}")
        if destination.exists() or destination.is_symlink():
            raise RuntimeError(f"Архивын файл аль хэдийн байна: {destination.name}")

        source = temporary_dir / destination.name.removesuffix(".gpg")
        source.write_bytes(content)
        source.chmod(0o600)
        encrypted = temporary_dir / destination.name
        encrypt_file(source, encrypted)
        prepared[destination] = encrypted

        new_state[filename] = {
            "config_sha256": normalized_hash,
            "encrypted_sha256": file_sha256(encrypted),
            "archive_path": destination.relative_to(BASE_DIR).as_posix(),
            "timestamp": timestamp.isoformat(timespec="seconds"),
            "change_status": status,
        }
        print(f"{host:8} | {status_mn[status]:13} | ШИФРЛЭСЭН | АМЖИЛТТАЙ")
        print(f"  {destination.relative_to(BASE_DIR)}")

    return prepared, new_state


# ==================================================
# АНХНЫ НӨӨЦИЙН АРХИВ
# ==================================================

def prepare_baseline(temporary_dir):

    destination_dir = ARCHIVE_DIR / "baseline"

    existing = {
        path.name
        for path in destination_dir.glob("*")
        if path.is_file()
    }

    expected = {
        name + ".gpg"
        for name in EXPECTED_FILES
    }

    if existing == expected:

        print("Анхны нөөцийн архив: ӨМНӨ НЬ ҮҮССЭН")

        return {}

    if existing:

        raise RuntimeError(
            "Анхны нөөцийн архив дутуу байна"
        )

    files = {
        path.name
        for path in BASELINE_DIR.iterdir()
        if path.is_file()
    }

    if files != EXPECTED_FILES:

        raise RuntimeError(
            "Анхны нөөцийн файлууд бүрэн бус"
        )

    prepared = {}

    for filename in sorted(EXPECTED_FILES):

        source = BASELINE_DIR / filename

        encrypted = temporary_dir / (
            "baseline-" + filename + ".gpg"
        )

        encrypt_file(source, encrypted)

        destination = destination_dir / (
            filename + ".gpg"
        )

        prepared[destination] = encrypted

        print(
            f"Анхны нөөц {filename:12} | ШИФРЛЭСЭН"
        )

    return prepared


# ==================================================
# GIT COMMIT БА PUSH
# ==================================================

def git_commit(paths):

    if not paths:

        print("Git commit: ШИНЭ ӨӨРЧЛӨЛТГҮЙ")

        return

    relative_paths = [
        str(path.relative_to(BASE_DIR))
        for path in paths
    ]

    run_command([
        "git",
        "add",
        "--",
        *relative_paths
    ])

    staged = set(
        run_command([
            "git",
            "diff",
            "--cached",
            "--name-only"
        ]).splitlines()
    )

    if staged != set(relative_paths):

        raise RuntimeError(
            "Git staging дахь файлын бүртгэл зөрүүтэй"
        )

    timestamp = datetime.now().astimezone().isoformat(
        timespec="seconds"
    )

    message = (
        f"Тохиргооны автомат нөөц хуулбар: "
        f"{timestamp}"
    )

    run_command([
        "git",
        "commit",
        "-m",
        message
    ])

    commit_id = run_command([
        "git",
        "rev-parse",
        "--short",
        "HEAD"
    ])

    print(f"Git commit: АМЖИЛТТАЙ | {commit_id}")


def git_push():

    print("\n" + "=" * 75)
    print("3. GITHUB-Д НӨӨЦ ХУУЛБАР ХАДГАЛАХ")
    print("=" * 75)

    run_command([
        "git",
        "push",
        GIT_REMOTE,
        GIT_BRANCH
    ], timeout=180)

    local_hash = run_command([
        "git",
        "rev-parse",
        "HEAD"
    ])

    remote_output = run_command([
        "git",
        "ls-remote",
        GIT_REMOTE,
        f"refs/heads/{GIT_BRANCH}"
    ])

    remote_hash = remote_output.split()[0]

    if local_hash != remote_hash:

        raise RuntimeError(
            "Дотоод болон алсын commit зөрүүтэй"
        )

    print(f"Local commit: {local_hash}")
    print(f"Remote commit: {remote_hash}")
    print("Commit баталгаажуулалт: ТОХИРСОН")
    print("GitHub push: АМЖИЛТТАЙ")


# ==================================================
# НӨӨЦ ХУУЛБАРЛАЛТЫН ҮНДСЭН ҮЙЛ АЖИЛЛАГАА
# ==================================================

def main():

    start = perf_counter()

    prepare_directory(BACKUP_DIR)

    with LOCK_FILE.open("a") as lock:

        try:

            fcntl.flock(
                lock,
                fcntl.LOCK_EX | fcntl.LOCK_NB
            )

        except BlockingIOError:

            raise RuntimeError(
                "Өөр нөөц хуулбарлалтын процесс ажиллаж байна"
            )

        print("=" * 75)
        print("СҮЛЖЭЭНИЙ ТӨХӨӨРӨМЖҮҮДИЙН НӨӨЦ ХУУЛБАРЛАЛТ")
        print("=" * 75)

        git_precheck()

        password = load_credentials()

        nr = initialize_nornir(password)

        del password

        timestamp = datetime.now(BACKUP_TIMEZONE)
        collected = collect_backups(nr)

        prepare_directory(ARCHIVE_DIR)

        with TemporaryDirectory(
            prefix=".work-",
            dir=BACKUP_DIR
        ) as work:

            temporary_dir = Path(work)

            prepared, new_state = prepare_archive(
                collected,
                temporary_dir,
                timestamp
            )

            baseline_prepared = prepare_baseline(
                temporary_dir
            )

            prepared.update(baseline_prepared)

            # Өмнөх төлөвийн хэшийг шинэ төлөвөөр солихоос өмнө хадгална.
            registered_before = register_archive_hashes(load_state(), collected)

            # Шаардлагатай бүх шифрлэлт
            # архив шинэчлэхээс өмнө амжилттай дууссан байх ёстой.

            for filename, content in collected.items():

                atomic_write(
                    BACKUP_DIR / filename,
                    content
                )

            for destination, encrypted in prepared.items():

                prepare_directory(destination.parent)

                relative = destination.relative_to(BASE_DIR).as_posix()
                if not allowed_archive_path(relative):
                    raise RuntimeError("Архив хадгалах зам буруу")
                if destination.exists() or destination.is_symlink():
                    raise RuntimeError(f"Архив аль хэдийн байна: {relative}")
                atomic_write(destination, encrypted.read_bytes())

            git_commit(list(prepared))

            # Git-д амжилттай хадгалсан шинэ архивын хэшийг бүртгэнэ.
            registered_after = register_archive_hashes(new_state, collected)
            print(f"SHA-256 бүртгэл: АМЖИЛТТАЙ | Шинэ бүртгэл: {registered_before + registered_after}")

            atomic_write(
                STATE_FILE,
                json.dumps(
                    new_state,
                    indent=2
                ).encode("utf-8")
            )

        # Шинэ архив үүсээгүй ч өмнөх push үйлдлийг дахин оролдох.

        git_push()

        elapsed = perf_counter() - start

        print("\n" + "=" * 75)
        print("НӨӨЦ ХУУЛБАРЛАЛТЫН ҮР ДҮН")
        print("=" * 75)

        failed_files = EXPECTED_FILES - set(collected)
        print(f"Нөөцлөгдсөн төхөөрөмж: {len(collected)}/{len(EXPECTED_DEVICES)}")
        print(f"Амжилттай: {len(collected)}")
        print(f"Амжилтгүй: {len(failed_files)}")
        if failed_files:
            print("Амжилтгүй төхөөрөмж: " + ", ".join(
                Path(name).stem for name in sorted(failed_files)
            ))
        print(
            f"Шинээр үүсгэсэн архив: "
            f"{len(prepared) - len(baseline_prepared)}"
        )
        print(
            f"Анхны нөөцийн архив: "
            f"{len(baseline_prepared)}"
        )
        for status in ("CHANGED", "UNCHANGED", "UNVERIFIED"):
            count = sum(new_state[name]["change_status"] == status for name in collected)
            print(f"{status_mn[status]} тохиргоо: {count}")
        print("GPG шифрлэлт: АМЖИЛТТАЙ" if prepared else "GPG шифрлэлт: АЛГАСАН (шинэ архивгүй)")
        print("GitHub-д хадгалсан төлөв: АМЖИЛТТАЙ")
        print(f"Нийт гүйцэтгэлийн хугацаа: {elapsed:.3f} секунд")
        print("Автоматжуулалт: ХЭСЭГЧЛЭН АМЖИЛТТАЙ" if failed_files
              else "Автоматжуулалт: АМЖИЛТТАЙ")
        print("=" * 75)
        # Cron болон бусад хяналтад хэсэгчилсэн амжилтыг ялгаж мэдээлнэ.
        if failed_files:
            raise SystemExit(2)


if __name__ == "__main__":

    try:

        main()

    except Exception as error:

        print(f"\nАвтоматжуулалт: АМЖИЛТГҮЙ")
        print(f"Алдаа: {error}")

        raise SystemExit(1)

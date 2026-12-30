"""
Menjalankan perintah baca atau menerapkan config ke banyak MikroTik lewat SSH.

Instalasi (paramiko 5 membuang algoritma SSH lama yang bisa dibutuhkan RouterOS v6):
     pip install "paramiko==3.5.1" pymongo
     
run .env kalau tidak jalankan dengan docker:
#bash
chmod 600 .env
set -a; source .env; set +a

1. Baca saja, sekaligus mendaftarkan host key saat pertama kali:
     python mikrotik_config.py --command "/system identity print" --trust-new
2. Terapkan config ke satu router dulu:
     python mikrotik_config.py --file config.rsc --only 10.10.0.5
3. Terapkan ke semua router di ROUTER_NAMES (atau --all untuk seluruh collection):
     python mikrotik_config.py --file config.rsc
4. Ubah satu baris saja, tanpa file .rsc:
     python mikrotik_config.py --set "/ip dns set servers=8.8.8.8" --only 10.10.0.5

Environment variable wajib : MONGO_HOST, MONGO_USER, MONGO_PASS, MONGO_DB,
                             ROUTER_USER, ROUTER_PASS
Environment variable opsional: MONGO_PORT (27017), MONGO_COLLECTION (routerdetail),
                             KNOWN_HOSTS (./known_hosts), BACKUP_DIR (./backup)
"""
from getpass import getpass
#from pymongo import MongoClient
import argparse
import io
import ipaddress
import paramiko
import json
import re
import socket
import time
import sys
import os

# Router yang diproses. Samakan dengan field "name" di MongoDB.
ROUTER_NAMES = [
    "votrrocoffeeandbar",
    "kafeten1",
    "rekheadquarters_bekasi",
    "janjiancoffeehousepoint",
    "HuluHilir_Jaksel",
    "JCH_TanahAbang",
    "jchcipete",
    "Griya Oetami_Koffie Oetami",
]

routers = [
  {
    "name": "MT_0_PlungePizza_JKT_KebayoranBaru",
    "service": "any",
    "local-address": "10.8.0.1",
    "ip_address": "10.8.0.2",
    "disabled": "false"
  }
  ]

SSH_PORT = 22
CONNECT_TIMEOUT = 10      # detik, untuk koneksi, banner, dan login
COMMAND_TIMEOUT = 30      # detik tanpa output sebelum dianggap macet
LONG_TIMEOUT = 120        # untuk export dan import

UPLOAD_NAME = "paramiko-config.rsc"
SET_OK = "PARAMIKO-SET-OK"  # dicetak router hanya jika perintah --set selesai tanpa error

# --command hanya untuk membaca. Perubahan harus lewat --set atau --file.
READ_ONLY = re.compile(r"^/[\w /-]+ print(?: [^;\[\]{}\r\n]*)?$")

ROUTEROS_ERROR = re.compile(
    r"bad command name|syntax error|expected end of command|expected command name|"
    r"failure:|no such item|invalid value|input does not match|"
    r"not enough permissions|script error|ambiguous value",
    re.IGNORECASE,
)


class RouterError(Exception):
    """Kesalahan yang membuat satu router dianggap gagal."""


def env(name, default=None):
    value = os.environ.get(name, default)
    if not value:
        sys.exit("Environment variable {} belum diisi.".format(name))
    return value


# ---------------------------------------------------------------- Data router

def load_routers(args):
    '''
    conn = MongoClient(
        env("MONGO_HOST"),
        port=int(env("MONGO_PORT", "27017")),
        username=env("MONGO_USER"),
        password=env("MONGO_PASS"),
        authSource="admin",
        serverSelectionTimeoutMS=10000,
    )
    try:
        collection = conn[env("MONGO_DB")][env("MONGO_COLLECTION", "routerdetail")]
        if args.only:
            query = {"ip_address": {"$in": args.only}}
        elif args.all:
            query = {}
        else:
            query = {"name": {"$in": ROUTER_NAMES}}
        # Langsung dijadikan list agar cursor tidak terbuka selama proses SSH.
        routers = list(collection.find(query))
    finally:
        conn.close()
        '''

    # IP adalah satu-satunya penanda router, jadi harus valid dan unik.
    seen = {}
    for router in routers:
        name = router.get("name", "(tanpa nama)")
        ip = str(router.get("ip_address") or "").strip()
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            sys.exit("IP tidak valid di database: {} -> {!r}".format(name, ip))
        if ip in seen:
            sys.exit("IP {} dipakai oleh {} dan {}. Perbaiki database dulu.".format(
                ip, seen[ip], name))
        seen[ip] = name
        router["ip_address"] = ip

    if args.only:
        missing = set(args.only) - set(seen)
    elif args.all:
        missing = set()
    else:
        missing = set(ROUTER_NAMES) - set(seen.values())
    if missing:
        print("PERINGATAN, tidak ada di database: " + ", ".join(sorted(missing)))
    return routers


def ssh_port_open(ip):
    try:
        with socket.create_connection((ip, SSH_PORT), timeout=5):
            return True
    except OSError:
        return False


# ------------------------------------------------------------------------ SSH

def connect(ip, trust_new=False):
    known_hosts = os.environ.get("KNOWN_HOSTS", "known_hosts")
    if not os.path.exists(known_hosts):
        open(known_hosts, "a").close()

    client = paramiko.SSHClient()
    # Host key yang berubah selalu ditolak, termasuk saat trust_new aktif.
    client.load_host_keys(known_hosts)
    client.set_missing_host_key_policy(
        paramiko.AutoAddPolicy() if trust_new else paramiko.RejectPolicy())
    try:
        client.connect(
            hostname=ip,
            port=SSH_PORT,
            username=env("ROUTER_USER"),
            password=env("ROUTER_PASS"),
            look_for_keys=False,
            allow_agent=False,
            timeout=CONNECT_TIMEOUT,
            banner_timeout=CONNECT_TIMEOUT,
            auth_timeout=CONNECT_TIMEOUT,
        )
    except paramiko.BadHostKeyException:
        client.close()
        raise RouterError(
            "host key berubah. IP ini mungkin sekarang milik router lain, "
            "atau router pernah di-reset. Periksa sebelum menghapus key lama.")
    except Exception as e:
        client.close()
        if "not found in known_hosts" in str(e):
            raise RouterError(
                "host key belum terdaftar. Jalankan --command dengan --trust-new dulu.")
        raise
    return client


def run(client, command, timeout=COMMAND_TIMEOUT, check=True):
    stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
    output = stdout.read().decode("utf-8", "replace").strip()
    error = stderr.read().decode("utf-8", "replace").strip()
    text = "\n".join(part for part in (output, error) if part)
    # RouterOS sering menulis error sebagai output biasa.
    if check and (error or ROUTEROS_ERROR.search(output)):
        raise RouterError("RouterOS menolak perintah: " + text)
    return text


# ---------------------------------------------------------- Penerapan config

def save_export(client, ip):
    """Menyimpan config lama sebagai teks. Bisa berisi password."""
    text = run(client, "/export", timeout=LONG_TIMEOUT, check=False)
    if len(text.splitlines()) < 2:
        raise RouterError("hasil /export kosong, config tidak diterapkan")
    folder = os.environ.get("BACKUP_DIR", "backup")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = os.path.join(folder, "{}_{}.rsc".format(
        ip.replace(":", "-"), time.strftime("%Y%m%d-%H%M%S")))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(text + "\n")
    print("Config lama disimpan: " + path)


def apply_set(ip, command):
    """Menjalankan satu baris perubahan langsung, tanpa unggah file."""
    sending = False
    client = connect(ip)
    try:
        print(run(client, "/system identity print"))
        save_export(client, ip)

        sending = True
        # RouterOS berhenti di error pertama, jadi penanda tidak tercetak jika gagal.
        result = run(client, '{}; :put "{}"'.format(command, SET_OK),
                     timeout=LONG_TIMEOUT, check=False)
        lines = result.splitlines()
        if not lines or lines[-1].strip() != SET_OK or ROUTEROS_ERROR.search(result):
            raise RouterError("perintah gagal: {}".format(result or "tanpa output"))
        if lines[:-1]:
            print("\n".join(lines[:-1]))
    except Exception as e:
        message = str(e) or type(e).__name__
        if sending:
            message += " (perubahan mungkin sudah masuk, periksa router ini)"
        raise RouterError(message)
    finally:
        client.close()


def apply_config(ip, config):
    importing = False
    client = connect(ip)
    try:
        print(run(client, "/system identity print"))
        save_export(client, ip)
        with client.open_sftp() as sftp:
            sftp.get_channel().settimeout(COMMAND_TIMEOUT)
            sftp.putfo(io.BytesIO(config.encode("utf-8")), UPLOAD_NAME, confirm=False)

        importing = True
        result = run(client, "/import file-name={}".format(UPLOAD_NAME),
                     timeout=LONG_TIMEOUT, check=False)
        print(result)
        if "executed successfully" not in result.lower():
            raise RouterError("import gagal: {}".format(result or "tanpa output"))
        importing = False

        try:
            run(client, '/file remove [/file find name="{}"]'.format(UPLOAD_NAME))
        except Exception as e:
            print("Config aktif, tetapi file {} gagal dihapus: {}".format(UPLOAD_NAME, e))
    except Exception as e:
        message = str(e) or type(e).__name__
        if importing:
            message += " (config mungkin sudah masuk sebagian, periksa router ini)"
        raise RouterError(message)
    finally:
        client.close()


# ---------------------------------------------------------------------- Utama

def parse_args():
    parser = argparse.ArgumentParser(description="Config banyak MikroTik lewat SSH")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--command", help='perintah baca, misalnya "/system identity print"')
    action.add_argument("--set", metavar="PERINTAH", dest="set_command",
                        help="satu baris perintah perubahan, tanpa file .rsc")
    action.add_argument("--file", help="file .rsc yang akan diterapkan")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--only", nargs="+", metavar="IP", help="hanya IP ini")
    target.add_argument("--all", action="store_true", help="semua router di collection")
    parser.add_argument("--trust-new", action="store_true",
                        help="daftarkan host key baru, hanya dengan --command")
    args = parser.parse_args()
    if args.command and not READ_ONLY.match(args.command.strip()):
        parser.error("--command hanya menerima perintah print. Gunakan --set atau --file untuk perubahan.")
    if args.set_command is not None:
        args.set_command = args.set_command.strip()
        if not args.set_command.startswith("/") or len(args.set_command.splitlines()) != 1:
            parser.error("--set hanya menerima satu baris yang diawali '/'. "
                         "Gunakan --file untuk banyak baris.")
    if (args.file or args.set_command) and args.trust_new:
        parser.error("--trust-new hanya boleh dipakai dengan --command.")
    return args


def main():
    args = parse_args()
    env("ROUTER_USER")
    env("ROUTER_PASS")

    config = None
    if args.file:
        with open(args.file, "r", encoding="utf-8-sig") as file:
            config = file.read().strip() + "\n"
        if not config.strip():
            sys.exit("File config kosong.")

    changing = bool(config or args.set_command)
    results = {}
    current = None
    try:
        routers = load_routers(args)
        if not routers:
            sys.exit("Tidak ada router yang cocok.")

        ok_router_list = []
        for router_info in routers:
            ip = router_info["ip_address"]
            if ssh_port_open(ip):
                print(router_info)
                ok_router_list.append(router_info)
                results[ip] = "BELUM DIPROSES"
            else:
                results[ip] = "TIDAK TERJANGKAU (port {})".format(SSH_PORT)

        if changing and ok_router_list:
            print("\n{} akan diterapkan ke {} router:".format(
                args.set_command or "Config " + args.file, len(ok_router_list)))
            for router in ok_router_list:
                print("  {}  {}".format(router["ip_address"], router.get("name", "")))
            if input("Ketik 'ya' untuk melanjutkan: ").strip().lower() != "ya":
                sys.exit("Dibatalkan, tidak ada yang diubah.")

        for ok_router in ok_router_list:
            ip = current = ok_router["ip_address"]
            print("\n=== {}  {}".format(ip, ok_router.get("name", "")))
            try:
                if config:
                    apply_config(ip, config)
                elif args.set_command:
                    apply_set(ip, args.set_command)
                else:
                    client = connect(ip, trust_new=args.trust_new)
                    try:
                        print(run(client, args.command.strip()))
                    finally:
                        client.close()
                results[ip] = "OK"
            except Exception as e:
                results[ip] = "GAGAL: {}".format(str(e) or type(e).__name__)
                print(results[ip])
                if changing:
                    print("Proses dihentikan agar kesalahan tidak menyebar.")
                    break
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n\nProgram Cancelled by user, Exiting...\n")
        if current and results.get(current) == "BELUM DIPROSES":
            results[current] = "DIBATALKAN, periksa router ini"

    print("\n=== RINGKASAN")
    for ip, status in results.items():
        print("{:<16} {}".format(ip, status))
    return 0 if results and all(s == "OK" for s in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())

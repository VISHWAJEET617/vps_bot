"""
DARK VPS Telegram Bot
Stack: aiogram v3 + SQLite + Docker + lxcfs
"""

import asyncio
import json
import logging
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand, CallbackQuery, InlineKeyboardButton,
    InlineKeyboardMarkup, Message, FSInputFile
)
from dotenv import load_dotenv

import db

load_dotenv()

# ─── Config ───────────────────────────────────────────────────────────────────

TOKEN          = os.getenv("TOKEN", "")
OWNER_ID       = int(os.getenv("ADMIN_ID", 0))
DEFAULT_RAM    = os.getenv("DEFAULT_RAM", "1g")
DEFAULT_CPU    = os.getenv("DEFAULT_CPU", "1")
DEFAULT_DISK   = os.getenv("DEFAULT_DISK", "10G")
TRIAL_HOURS    = int(os.getenv("TRIAL_DURATION_HOURS", 24))
SERVER_LIMIT   = int(os.getenv("SERVER_LIMIT_PER_USER", 1))
TOTAL_LIMIT    = int(os.getenv("TOTAL_SERVER_LIMIT", 500))
VPS_PREFIX     = os.getenv("VPS_HOSTNAME_PREFIX", "dark-vps")
QR_PATH        = os.getenv("QR_PATH", "payment.png")
BOT_NAME       = os.getenv("BOT_NAME", "DARK VPS")
MAX_SESSIONS   = int(os.getenv("MAX_SESSIONS_PER_VPS", 8))
VOLUMES_DIR    = os.getenv("VOLUMES_DIR", "/opt/vps_volumes")

# lxcfs mounts — set to empty list if lxcfs not installed on host
LXCFS_MOUNTS = [
    "/var/lib/lxcfs/proc/cpuinfo:/proc/cpuinfo:rw",
    "/var/lib/lxcfs/proc/stat:/proc/stat:rw",
    "/var/lib/lxcfs/proc/meminfo:/proc/meminfo:rw",
    "/var/lib/lxcfs/proc/uptime:/proc/uptime:rw",
]

# ─── Plans ────────────────────────────────────────────────────────────────────

PLANS = {
    "trial":   {"label": "🆓 Free Trial",  "ram": "1g",  "cpu": "1",  "disk": "10G",  "sessions": 1, "days": 0,  "price": 0},
    "starter": {"label": "🥉 Starter",     "ram": "1g",  "cpu": "1",  "disk": "20G",  "sessions": 1, "days": 30, "price": 130},
    "basic":   {"label": "🥈 Basic",       "ram": "2g",  "cpu": "2",  "disk": "40G",  "sessions": 1, "days": 30, "price": 260},
    "pro":     {"label": "🥇 Pro",         "ram": "4g",  "cpu": "4",  "disk": "80G",  "sessions": 1, "days": 30, "price": 520},
    "elite":   {"label": "💎 Elite",       "ram": "8g",  "cpu": "8",  "disk": "160G", "sessions": 1, "days": 30, "price": 1040},
    "ultra":   {"label": "🔥 Ultra",       "ram": "16g", "cpu": "16", "disk": "320G", "sessions": 1, "days": 30, "price": 2080},
}

# Deployment pipeline stages (7 steps): (pct_threshold, display_label)
DEPLOY_STAGES = [
    (5,  "System pre-checks"),
    (15, "Resource validation"),
    (30, "Disk volume allocated"),
    (45, "Container deployed"),
    (63, "SSH server setup"),
    (80, "Package installation"),
    (93, "Credential generation"),
]

def fmt_now() -> str:
    """Current date/time formatted for receipts."""
    return datetime.now().strftime("%d %b %Y · %H:%M")

def ram_to_mb(ram_str: str) -> str:
    """Convert '2g' → '2048 MB', '512m' → '512 MB'."""
    s = ram_str.lower().strip()
    if s.endswith("g"):
        return f"{int(s[:-1]) * 1024} MB RAM"
    if s.endswith("m"):
        return f"{s[:-1]} MB RAM"
    return ram_str.upper()

def gen_order_id() -> str:
    """Generate order ID like VPS-20250321-A1B2."""
    date_str = datetime.now().strftime("%Y%m%d")
    suffix   = "".join(random.choices("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", k=4))
    return f"VPS-{date_str}-{suffix}"

# ─── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler("vps_bot.log")]
)
log = logging.getLogger(__name__)

# ─── Bot & Router ─────────────────────────────────────────────────────────────

bot    = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp     = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)

# ─── FSM States ───────────────────────────────────────────────────────────────

class CalcStates(StatesGroup):
    ram     = State()
    cpu     = State()
    disk    = State()
    days    = State()
    confirm = State()

class CustomVPSStates(StatesGroup):
    cpu        = State()
    cpu_custom = State()
    ram        = State()
    ram_custom = State()
    disk       = State()
    disk_custom = State()
    days       = State()
    confirm    = State()

class PayStates(StatesGroup):
    waiting_proof = State()
    waiting_utr   = State()

class AdminStates(StatesGroup):
    pricing_value = State()
    create_user   = State()

# ─── Helpers ──────────────────────────────────────────────────────────────────

def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row]
        for row in rows
    ])

def parse_gb(s: str) -> float:
    m = re.match(r"(\d+(?:\.\d+)?)([mgMG])?", str(s))
    if not m: return 0.0
    num, unit = float(m.group(1)), (m.group(2) or "g").lower()
    return num if unit == "g" else num / 1024

def progress_bar(pct: int, width: int = 16) -> str:
    filled = int(width * pct / 100)
    return "█" * filled + "░" * (width - filled)

def now_utc():
    return datetime.now(timezone.utc)

def fmt_time(dt_str: str) -> str:
    if not dt_str: return "Never"
    try:
        dt   = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
        diff = dt - now_utc()
        if diff.total_seconds() < 0: return "⚠️ Expired"
        h, r = divmod(int(diff.total_seconds()), 3600)
        m    = r // 60
        if h > 48: return f"{h//24}d {h%24}h"
        return f"{h}h {m}m"
    except:
        return dt_str

def gen_invoice_id() -> str:
    import uuid
    return f"INV-{uuid.uuid4().hex[:8].upper()}"

def calc_price(ram_gb: float, cpu: float, disk_gb: float, days: int) -> int:
    p     = db.get_pricing()
    daily = (ram_gb * p["ram_per_gb"]) + (cpu * p["cpu_per_core"]) + (disk_gb * p["disk_per_gb"])
    return int(daily * days)

def is_admin(user_id: int) -> bool:
    return db.is_admin(user_id, OWNER_ID)

# ─── Disk Volume Helpers ──────────────────────────────────────────────────────

async def create_disk_volume(container_name: str, disk: str) -> str | None:
    """
    Create a fixed-size ext4 image, attach it to a loop device,
    and mount it to a directory. Returns mount_dir or None on failure.
    """
    try:
        os.makedirs(VOLUMES_DIR, exist_ok=True)
        _d = str(disk).strip()
        _num = int(re.sub(r"[gGmM]", "", _d))
        size_mb = _num * 1024 if _d[-1].lower() == "g" else _num
        img_path  = f"{VOLUMES_DIR}/{container_name}.img"
        mnt_dir   = f"{VOLUMES_DIR}/{container_name}_mnt"

        # Create sparse image
        cmd_create = f"dd if=/dev/zero of={img_path} bs=1M count={size_mb} status=none && mkfs.ext4 -F {img_path} -q"
        p = await asyncio.create_subprocess_exec(
            "bash", "-c", cmd_create,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE
        )
        _, err = await asyncio.wait_for(p.communicate(), timeout=300)
        if p.returncode != 0:
            log.error(f"Volume create failed: {err.decode()}")
            return None

        # Mount image to directory via loop
        os.makedirs(mnt_dir, exist_ok=True)
        p2 = await asyncio.create_subprocess_exec(
            "mount", "-o", "loop", img_path, mnt_dir,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE
        )
        _, err2 = await asyncio.wait_for(p2.communicate(), timeout=30)
        if p2.returncode != 0:
            log.error(f"Volume mount failed: {err2.decode()}")
            os.remove(img_path)
            return None

        log.info(f"Volume created and mounted: {mnt_dir} ({disk})")
        return mnt_dir
    except asyncio.TimeoutError:
        log.error(f"Volume create timeout for {container_name}")
        return None
    except Exception as e:
        log.error(f"Volume create error: {e}")
        return None

def delete_disk_volume(container_name: str):
    img_path = f"{VOLUMES_DIR}/{container_name}.img"
    mnt_dir  = f"{VOLUMES_DIR}/{container_name}_mnt"
    try:
        # Unmount first
        subprocess.run(["umount", "-lf", mnt_dir],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.path.exists(mnt_dir):
            os.rmdir(mnt_dir)
        if os.path.exists(img_path):
            os.remove(img_path)
        log.info(f"Volume deleted: {container_name}")
    except Exception as e:
        log.warning(f"Volume delete error: {e}")

def lxcfs_available() -> bool:
    return os.path.exists("/var/lib/lxcfs/proc/cpuinfo")

# ─── Docker Helpers ───────────────────────────────────────────────────────────

async def docker_run(container_name: str, hostname: str, ram: str, cpu: str,
                     disk: str = "10G", port: int = 0) -> str | None:
    # Create fixed-size ext4 loop volume — hard limit on /home usage
    vol_path = await create_disk_volume(container_name, disk)
    if not vol_path:
        log.error(f"Could not create volume for {container_name}")
        return None

    # Normalize disk string for --storage-opt (e.g. "10g" -> "10G")
    disk_upper = re.sub(r"[a-z]", lambda m: m.group().upper(), disk)

    def _build_cmd(use_storage_opt: bool) -> list:
        cmd = [
            "docker", "run", "-d",
            "--restart", "unless-stopped",
            f"--memory={ram}",
            f"--memory-swap={ram}",       # no swap beyond RAM limit
            f"--cpus={cpu}",
            f"-p={port}:22",
            f"--hostname={hostname}",
            f"--name={container_name}",
            # Hard limit on /home — ext4 loop image of exact plan size
            "-v", f"{vol_path}:/home",
            # Limit /tmp so users can't dump data there either
            "--tmpfs", "/.tmp_limit:size=256m,rw,nosuid,nodev",
        ]
        if use_storage_opt:
            # Limit overlay2 writable layer (root /) to plan disk size
            # Requires Docker storage driver overlay2 with d_type/quota support
            cmd += ["--storage-opt", f"size={disk_upper}"]
        if lxcfs_available():
            for mount in LXCFS_MOUNTS:
                cmd += ["-v", mount]
        cmd += ["ubuntu:24.04", "tail", "-f", "/dev/null"]
        return cmd

    # Try with --storage-opt first (full root-fs enforcement).
    # If the host doesn't support it, retry without it — /home is still enforced.
    for use_opt in (True, False):
        cmd = _build_cmd(use_opt)
        try:
            p = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            out, err = await asyncio.wait_for(p.communicate(), timeout=60)
            if p.returncode == 0:
                if not use_opt:
                    log.warning(f"[{container_name}] storage-opt unsupported — "
                                f"disk limit enforced only on /home ({disk_upper})")
                else:
                    log.info(f"[{container_name}] disk fully enforced via storage-opt ({disk_upper})")
                return out.decode().strip()
            err_str = err.decode()
            # Detect storage-opt specific errors and fall back gracefully
            if use_opt and any(k in err_str.lower() for k in
                               ("storage", "quota", "xfs", "overlay", "size")):
                log.warning(f"storage-opt not supported, retrying without: {err_str.strip()}")
                continue
            log.error(f"docker run failed: {err_str}")
            delete_disk_volume(container_name)
            return None
        except asyncio.TimeoutError:
            log.error("docker run timed out")
            delete_disk_volume(container_name)
            return None
        except Exception as e:
            log.error(f"docker run error: {e}")
            delete_disk_volume(container_name)
            return None

    delete_disk_volume(container_name)
    return None

async def restart_sshd(container_id: str) -> bool:
    """Start sshd inside a running container without touching credentials."""
    return await docker_exec(container_id, "/usr/sbin/sshd")

async def docker_exec(container_id: str, *args) -> bool:
    try:
        p = await asyncio.create_subprocess_exec(
            "docker", "exec", container_id, *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )
        await asyncio.wait_for(p.communicate(), timeout=30)
        return p.returncode == 0
    except Exception as e:
        log.warning(f"docker exec error: {e}")
        return False

async def docker_action(container_id: str, action: str) -> bool:
    try:
        p = await asyncio.create_subprocess_exec(
            "docker", action, container_id,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )
        await asyncio.wait_for(p.communicate(), timeout=30)
        return p.returncode == 0
    except Exception as e:
        log.warning(f"docker {action} error: {e}")
        return False

async def docker_rm(container_id: str):
    # Get container name first for volume cleanup
    try:
        p = await asyncio.create_subprocess_exec(
            "docker", "inspect", "--format", "{{.Name}}", container_id,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await asyncio.wait_for(p.communicate(), timeout=10)
        name = out.decode().strip().lstrip("/")
        if name:
            delete_disk_volume(name)
    except Exception as e:
        log.warning(f"docker_rm volume cleanup error: {e}")

    await asyncio.create_subprocess_exec(
        "docker", "rm", "-f", container_id,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL
    )

_HOST_IP_CACHE: str | None = None

def get_host_ip() -> str:
    global _HOST_IP_CACHE
    if _HOST_IP_CACHE:
        return _HOST_IP_CACHE
    try:
        import urllib.request
        _HOST_IP_CACHE = urllib.request.urlopen("https://api.ipify.org", timeout=5).read().decode().strip()
        return _HOST_IP_CACHE
    except:
        try:
            import socket
            _HOST_IP_CACHE = socket.gethostbyname(socket.gethostname())
            return _HOST_IP_CACHE
        except:
            return "YOUR_SERVER_IP"

def gen_ssh_password(length: int = 16) -> str:
    import secrets, string
    chars = string.ascii_letters + string.digits + "!@#$%^&*"
    return "".join(secrets.choice(chars) for _ in range(length))

def get_free_port() -> int:
    used = set()
    try:
        out = subprocess.check_output(
            ["docker", "ps", "--format", "{{.Ports}}"],
            stderr=subprocess.DEVNULL
        ).decode()
        for part in out.split():
            used.update(int(x) for x in re.findall(r':(\d+)->', part))
    except Exception as e:
        log.warning(f"get_free_port docker error: {e}")
    import socket as _s
    while True:
        port = random.randint(30000, 60000)
        if port not in used:
            try:
                s = _s.socket()
                s.bind(("0.0.0.0", port))
                s.close()
                return port
            except:
                continue

async def setup_ssh(container_id: str, username: str, password: str,
                    ram: str = "1g", cpu: str = "1", disk: str = "10G",
                    hostname: str = "vps") -> bool:
    # Use stdin pipe for chpasswd — avoids password in shell args/logs
    disk_display = disk.upper().replace("G", " GB")
    ram_display  = ram.upper().replace("G", " GB").replace("M", " MB")
    cpu_display  = f"{cpu} Core{'s' if str(cpu) != '1' else ''}"
    cmds = [
        "apt-get update -qq",
        "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-server sudo curl wget neofetch htop nano vim tree",
        f"useradd -m -d /home/{username} -s /bin/bash {username}",
        f"usermod -aG sudo {username}",
        "echo '%sudo ALL=(ALL) NOPASSWD:ALL' >> /etc/sudoers",
        "mkdir -p /run/sshd",
        "sed -i 's/#PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config",
        "sed -i 's/#PasswordAuthentication.*/PasswordAuthentication yes/' /etc/ssh/sshd_config",
        "sed -i 's/PasswordAuthentication no/PasswordAuthentication yes/' /etc/ssh/sshd_config",
        # Custom MOTD showing correct VPS specs
        "echo '' > /etc/motd",
        f"echo '  ┌─────────────────────────────────────┐' >> /etc/motd",
        f"echo '  │         DARK VPS | Ubuntu 24.04     │' >> /etc/motd",
        f"echo '  │  RAM: {ram_display:<8} CPU: {cpu_display:<12}  │' >> /etc/motd",
        f"echo '  │  Disk: {disk_display:<31}  │' >> /etc/motd",
        f"echo '  └─────────────────────────────────────┘' >> /etc/motd",
        # Configure neofetch: show /home disk (= the allocated loop-mounted volume)
        f"mkdir -p /home/{username}/.config/neofetch",
        f"neofetch --print_config > /home/{username}/.config/neofetch/config.conf 2>/dev/null || true",
        # Override disk_show to point at /home (allocated volume, not host root)
        f"grep -q 'disk_show' /home/{username}/.config/neofetch/config.conf && "
        f"sed -i \"s|disk_show=.*|disk_show=('/home')|\" /home/{username}/.config/neofetch/config.conf || "
        f"echo \"disk_show=('/home')\" >> /home/{username}/.config/neofetch/config.conf",
        # df alias so plain 'df' shows only the allocated /home volume
        f"echo \"alias df='df -h /home'\" >> /home/{username}/.bashrc",
        f"echo \"alias disk='df -h /home'\" >> /home/{username}/.bashrc",
        f"chown -R {username}:{username} /home/{username}/.config /home/{username}/.bashrc",
        "/usr/sbin/sshd",
    ]
    full_cmd = " && ".join(cmds)
    try:
        # First run setup commands
        p = await asyncio.create_subprocess_exec(
            "docker", "exec", container_id, "bash", "-c", full_cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE
        )
        _, err = await asyncio.wait_for(p.communicate(), timeout=120)
        if p.returncode != 0:
            log.error(f"SSH setup error: {err.decode()}")
            return False

        # Set password via stdin pipe (safe — not in shell args)
        p2 = await asyncio.create_subprocess_exec(
            "docker", "exec", "-i", container_id, "chpasswd",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE
        )
        _, err2 = await asyncio.wait_for(
            p2.communicate(input=f"{username}:{password}\n".encode()),
            timeout=15
        )
        if p2.returncode != 0:
            log.error(f"chpasswd error: {err2.decode()}")
            return False

        return True
    except asyncio.TimeoutError:
        log.error(f"SSH setup timeout: {container_id}")
        return False
    except Exception as e:
        log.error(f"SSH setup error: {e}")
        return False

async def get_ssh_credentials(container_id: str, port: int, count: int = 1,
                               ram: str = "1g", cpu: str = "1", disk: str = "10G",
                               hostname: str = "vps") -> list[str]:
    host_ip  = get_host_ip()
    username = f"vps{container_id[:8]}"
    password = gen_ssh_password()
    ok       = await setup_ssh(container_id, username, password, ram, cpu, disk, hostname)
    if not ok:
        return []
    cred = (
        f"🌐 <b>Host</b>  : <code>{host_ip}</code>\n"
        f"🔌 <b>Port</b>  : <code>{port}</code>\n"
        f"👤 <b>User</b>  : <code>{username}</code>\n"
        f"🔑 <b>Pass</b>  : <code>{password}</code>\n\n"
        f"📋 <b>Connect:</b>\n"
        f"<code>ssh {username}@{host_ip} -p {port}</code>"
    )
    # Return count copies (each session gets same credentials for now)
    return [cred] * max(1, min(count, MAX_SESSIONS))

def get_docker_stats(container_id: str) -> dict:
    try:
        out = subprocess.check_output(
            ["docker", "stats", "--no-stream", "--format",
             "{{.CPUPerc}}\t{{.MemUsage}}\t{{.NetIO}}", container_id],
            stderr=subprocess.STDOUT
        ).decode().strip()
        parts = out.split("\t")
        if len(parts) == 3:
            return {"cpu": parts[0], "mem": parts[1], "net": parts[2]}
    except Exception as e:
        log.warning(f"docker stats error: {e}")
    return {"cpu": "N/A", "mem": "N/A", "net": "N/A"}

def check_host_resources(ram: str, cpu: str, disk: str) -> dict:
    """
    Returns {"ok": True} or {"ok": False}.
    NEVER expose actual available numbers to users.
    """
    try:
        import docker as _dk
        _cli     = _dk.from_env()
        _info    = _cli.info()
        host_ram = _info["MemTotal"] / (1024 ** 3)
        host_cpu = _info["NCPU"]

        stats     = db.get_stats()
        used_ram  = stats["allocated_ram"]
        used_cpu  = stats["allocated_cpu"]

        avail_ram = round(host_ram * 0.92 - used_ram, 1)
        avail_cpu = round(host_cpu * 0.92 - used_cpu, 1)

        req_ram = parse_gb(ram)
        req_cpu = float(cpu)

        if req_ram > avail_ram:
            log.info(f"Resource check: RAM requested={req_ram}GB available={avail_ram}GB")
            return {"ok": False}
        if req_cpu > avail_cpu:
            log.info(f"Resource check: CPU requested={req_cpu} available={avail_cpu}")
            return {"ok": False}
        return {"ok": True}
    except Exception as e:
        log.warning(f"Resource check error: {e}")
        return {"ok": True}   # fail open

def get_uptime(container_id: str) -> str:
    try:
        out   = subprocess.check_output(
            ["docker", "inspect", "-f", "{{.State.StartedAt}}", container_id],
            stderr=subprocess.STDOUT
        ).decode().strip()
        start = datetime.fromisoformat(out.replace("Z", "+00:00"))
        diff  = now_utc() - start
        h, r  = divmod(int(diff.total_seconds()), 3600)
        return f"{h}h {r//60}m"
    except:
        return "N/A"

def get_docker_logs(container_id: str, lines: int = 50) -> str:
    try:
        return subprocess.check_output(
            ["docker", "logs", "--tail", str(lines), container_id],
            stderr=subprocess.STDOUT
        ).decode()[-3000:]
    except:
        return "Failed to fetch logs."

def sync_docker_status(container_id: str) -> str:
    try:
        return subprocess.check_output(
            ["docker", "inspect", "-f", "{{.State.Status}}", container_id],
            stderr=subprocess.STDOUT
        ).decode().strip()
    except:
        return "stopped"

# ─── Guard Middleware ─────────────────────────────────────────────────────────

async def check_user(message_or_cb, state: FSMContext = None):
    uid   = message_or_cb.from_user.id
    uname = message_or_cb.from_user.username or str(uid)
    db.upsert_user(uid, uname)
    if db.is_banned(uid):
        txt = "🚫 You are banned from using this bot."
        if isinstance(message_or_cb, CallbackQuery):
            await message_or_cb.answer(txt, show_alert=True)
        else:
            await message_or_cb.answer(txt)
        return False
    return True

# ─── T&C ──────────────────────────────────────────────────────────────────────

TC_TEXT = """📜 <b>TERMS &amp; CONDITIONS — DARK VPS</b>
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

<b>1. Service</b>: We provide Linux VPS containers via Docker.

<b>2. Trial</b>: Free 24h trial. One trial per user, ever.

<b>3. Payment</b>: UPI only. Non-refundable after VPS is deployed.

<b>4. Prohibited Uses</b>:
  ❌ DDoS / Network attacks
  ❌ Crypto mining
  ❌ Illegal content / activities
  ❌ Spamming / Phishing

<b>5. Admin Access</b>: Admins can inspect containers for abuse.

<b>6. SSH Access</b>: Direct SSH with username and password.

<b>7. Termination</b>: We can suspend/delete VPS for ToS violations without refund.

<b>8. Liability</b>: We are not responsible for data loss. Keep backups.

<b>9. Expiry</b>: VPS is auto-deleted after plan expires.

<b>10. Changes</b>: These terms may change with notice.

By clicking <b>Accept</b>, you agree to all terms above."""

# ─── Deploy Core ──────────────────────────────────────────────────────────────

async def deploy_vps_flow(
    message: Message, user_id: int, username: str,
    ram: str, cpu: str, disk: str,
    plan_name: str, expires_at, max_sessions: int
):
    _start_time = time.time()
    _order_id   = gen_order_id()
    _plan_info  = PLANS.get(plan_name, {})
    _plan_label = _plan_info.get("label", plan_name.capitalize())
    _amount     = _plan_info.get("price", 0)
    _days       = _plan_info.get("days", 0)
    _total      = len(DEPLOY_STAGES)

    def build_progress_msg(pct, stage_text):
        bar     = progress_bar(pct, 20)
        elapsed = int(time.time() - _start_time)
        el_m, el_s = divmod(elapsed, 60)

        # ETA estimation
        if 0 < pct < 100:
            total_est = elapsed * 100 / pct
            remaining = max(0, int(total_est - elapsed))
            rem_m, rem_s = divmod(remaining, 60)
            eta_str = f"~{rem_m}m {rem_s:02d}s remaining"
        elif pct >= 100:
            eta_str = "Done!"
        else:
            eta_str = "Calculating..."

        # Build step list with [Step X/7] format
        steps_text = ""
        current_num = 1
        for i, (threshold, label) in enumerate(DEPLOY_STAGES):
            step_num = i + 1
            if pct > threshold:
                icon     = "✅"
                live_tag = ""
            elif (i == 0 and pct <= threshold) or \
                 (i > 0 and pct > DEPLOY_STAGES[i-1][0] and pct <= threshold):
                icon     = "⏳"
                live_tag = " ◀ NOW"
                current_num = step_num
            else:
                icon     = "⬜"
                live_tag = ""
            steps_text += f" {icon}  [Step {step_num}/{_total}]  {label}{live_tag}\n"

        amount_str = f"₹{_amount} / {_days} Days" if _amount else "Free Trial / 24 Hours"

        return (
            f"╔══════════════════════════════════════╗\n"
            f"║       🖥   DARK VPS MANAGER          ║\n"
            f"║        Automated Provisioning         ║\n"
            f"╚══════════════════════════════════════╝\n\n"
            f"📋 <b>ORDER SUMMARY</b>\n"
            f"──────────────────────────────────────\n"
            f" 👤 Customer  : @{username}\n"
            f" 🆔 Order ID  : <code>{_order_id}</code>\n"
            f" 📦 Plan      : {_plan_label}\n"
            f" 💰 Amount    : {amount_str}\n"
            f" 🌐 Region    : India — Server IN-01\n"
            f"──────────────────────────────────────\n\n"
            f"💻 <b>INSTANCE CONFIGURATION</b>\n"
            f"──────────────────────────────────────\n"
            f" 🐧 OS        : Ubuntu 24.04 LTS\n"
            f" 🧠 Memory    : {ram_to_mb(ram)}\n"
            f" ⚙️ Processor : {cpu} vCPU Core(s)\n"
            f" 💾 Storage   : {disk} (ext4 quota)\n"
            f" 🔌 Network   : Shared / 100Mbps\n"
            f" 🔒 Access    : SSH Password Auth\n"
            f"──────────────────────────────────────\n\n"
            f"⚙️ <b>PROVISIONING STEPS</b>\n"
            f"──────────────────────────────────────\n"
            f"{steps_text}"
            f"──────────────────────────────────────\n\n"
            f"📊 <b>PROGRESS</b>\n"
            f" [{bar}] <b>{pct}%</b>\n\n"
            f" 🔄 Current : {stage_text}\n"
            f" ⏱ Elapsed  : {el_m}m {el_s:02d}s\n"
            f" ⌛ ETA      : {eta_str}\n"
            f"──────────────────────────────────────\n"
            f"💬 Credentials will be sent to your DM"
        )

    prog_msg = await message.answer(build_progress_msg(0, "Initializing..."))

    async def update(pct, text):
        try:
            await prog_msg.edit_text(build_progress_msg(pct, text), parse_mode=ParseMode.HTML)
        except Exception:
            pass

    # Pre-flight checks
    await update(5, "Running pre-flight checks...")
    if db.is_banned(user_id):
        await prog_msg.edit_text("🚫 You are banned.")
        return
    if db.count_user_vps(user_id) >= SERVER_LIMIT:
        await prog_msg.edit_text(f"❌ VPS limit reached ({SERVER_LIMIT}).")
        return
    if db.count_running_vps() >= TOTAL_LIMIT:
        await prog_msg.edit_text("❌ Server capacity full. Try again later.")
        return

    suffix         = random.randint(1000, 9999)
    container_name = f"ubuntu-vps-{user_id}-{suffix}"
    hostname       = f"{VPS_PREFIX}-{user_id}"
    _ssh_port      = get_free_port()

    await update(15, "Resource validation...")
    await asyncio.sleep(1)

    await update(30, f"Allocating {disk} disk volume...")

    await update(45, "Launching container...")
    container_id = await docker_run(container_name, hostname, ram, cpu, disk, _ssh_port)
    if not container_id:
        await prog_msg.edit_text("❌ Failed to create container. Contact admin.")
        return

    await update(63, "SSH server setup in progress...")
    await asyncio.sleep(2)

    await update(80, "Installing packages & configuring...")

    await update(93, "Generating SSH credentials...")
    sessions = await get_ssh_credentials(container_id, _ssh_port, max_sessions,
                                         ram=ram, cpu=cpu, disk=disk, hostname=hostname)

    if not sessions:
        await docker_rm(container_id)
        await prog_msg.edit_text("❌ SSH setup failed. Contact admin.")
        return

    # Save to DB
    db.add_vps(user_id, container_id, container_name, "ubuntu", hostname,
               sessions, ram, cpu, disk,
               expires_at.isoformat() if expires_at else None)

    if plan_name == "trial":
        db.mark_trial_used(user_id)
    else:
        db.set_user_plan(user_id, plan_name, expires_at, max_sessions)

    await update(100, "VPS Ready! SSH sent to your DM 👇")

    vps_row = db.get_vps(container_id)
    vps_id  = vps_row["id"] if vps_row else 0
    markup  = kb(
        [("ℹ️ Info", f"vi:{vps_id}"), ("⏹ Stop", f"vx:{vps_id}"), ("🗑 Delete", f"vd:{vps_id}")],
    )
    await prog_msg.edit_reply_markup(reply_markup=markup)

    expires_str = fmt_time(expires_at.isoformat()) if expires_at else "Never"
    ssh_text    = "\n\n".join(sessions)
    dm_text = (
        f"╔══════════════════════════╗\n"
        f"║   🖥️  VPS IS READY!      ║\n"
        f"╚══════════════════════════╝\n\n"
        f"💻 <b>OS</b>      : Ubuntu 24.04\n"
        f"🧠 <b>RAM</b>     : {ram.upper()}\n"
        f"⚙️ <b>CPU</b>     : {cpu} Core(s)\n"
        f"💾 <b>Disk</b>    : {disk}\n"
        f"⏰ <b>Expires</b> : {expires_str}\n\n"
        f"━━━━━━ 🔑 SSH ACCESS ━━━━━━\n\n"
        f"{ssh_text}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ <b>Save these credentials safely!</b>\n"
        f"💡 Use <code>/myplan</code> to manage your VPS."
    )
    try:
        await bot.send_message(user_id, dm_text)
    except Exception as e:
        log.warning(f"DM failed for {user_id}: {e}")
        await message.answer(dm_text)

# ─── /start ───────────────────────────────────────────────────────────────────

@router.message(CommandStart())
async def cmd_start(message: Message):
    uid   = message.from_user.id
    uname = message.from_user.username or str(uid)
    db.upsert_user(uid, uname)

    if db.is_banned(uid):
        await message.answer("🚫 You are banned from using this bot.")
        return

    if not db.has_accepted_tc(uid):
        await message.answer(
            TC_TEXT,
            reply_markup=kb(
                [("✅ Accept & Continue", "tc_accept"), ("❌ Decline", "tc_decline")]
            )
        )
        return

    await show_main_menu(message)

async def show_main_menu(message: Message):
    user = db.get_user(message.from_user.id)
    plan = user["plan_name"] if user else "trial"
    text = (
        f"💠 <b>Welcome to {BOT_NAME} VPS Bot!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🆓 Free 24hr trial available!\n"
        f"💰 Plans from just ₹130/month\n"
        f"🚀 5× cheaper than DigitalOcean!\n\n"
        f"📦 Your plan: <b>{plan.upper()}</b>"
    )
    markup = kb(
        [("🚀 Deploy Free Trial", "deploy_trial"), ("📦 View Plans", "show_plans")],
        [("⚙️ Customize VPS", "custom_vps_start"), ("🧮 Price Calculator", "calc_start")],
        [("🖥️ My VPS", "my_vps"), ("👤 My Plan", "my_plan")],
        [("❓ Help", "show_help")],
    )
    await message.answer(text, reply_markup=markup)

@router.callback_query(F.data == "tc_accept")
async def cb_tc_accept(cb: CallbackQuery):
    db.accept_tc(cb.from_user.id)
    await cb.message.edit_text("✅ Terms accepted! Welcome to DARK VPS!")
    await show_main_menu(cb.message)

@router.callback_query(F.data == "tc_decline")
async def cb_tc_decline(cb: CallbackQuery):
    await cb.message.edit_text("❌ You must accept the terms to use this bot.")

# ─── /plans ───────────────────────────────────────────────────────────────────

@router.message(Command("plans"))
@router.callback_query(F.data == "show_plans")
async def show_plans(event):
    p    = db.get_pricing()
    text = (
        f"📦 <b>{BOT_NAME} VPS PLANS</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🆓 <b>FREE TRIAL (24h)</b>\n"
        f"  🧠 1GB | ⚙️ 1 Core | 💾 10GB | 🔑 1 SSH\n\n"
        f"🥉 <b>STARTER ₹130/mo</b>\n"
        f"  🧠 1GB | ⚙️ 1 Core | 💾 20GB | 🔑 1 SSH\n\n"
        f"🥈 <b>BASIC ₹260/mo</b>\n"
        f"  🧠 2GB | ⚙️ 2 Core | 💾 40GB | 🔑 1 SSH\n\n"
        f"🥇 <b>PRO ₹520/mo</b>\n"
        f"  🧠 4GB | ⚙️ 4 Core | 💾 80GB | 🔑 1 SSH\n\n"
        f"💎 <b>ELITE ₹1040/mo</b>\n"
        f"  🧠 8GB | ⚙️ 8 Core | 💾 160GB | 🔑 1 SSH\n\n"
        f"🔥 <b>ULTRA ₹2080/mo</b>\n"
        f"  🧠 16GB | ⚙️ 16 Core | 💾 320GB | 🔑 1 SSH\n\n"
        f"<i>Pricing: ₹{p['ram_per_gb']}/GB RAM · ₹{p['cpu_per_core']}/Core · ₹{p['disk_per_gb']}/GB Disk</i>"
    )
    markup = kb(
        [("🆓 Trial", "plan_buy:trial"), ("🥉 Starter", "plan_buy:starter"), ("🥈 Basic", "plan_buy:basic")],
        [("🥇 Pro", "plan_buy:pro"), ("💎 Elite", "plan_buy:elite"), ("🔥 Ultra", "plan_buy:ultra")],
        [("⚙️ Customize VPS", "custom_vps_start"), ("🧮 Calculator", "calc_start")],
        [("🔙 Back", "back_main")],
    )
    if isinstance(event, CallbackQuery):
        await event.message.edit_text(text, reply_markup=markup)
        await event.answer()
    else:
        await event.answer(text, reply_markup=markup)

# ─── Deploy Trial ─────────────────────────────────────────────────────────────

@router.callback_query(F.data == "deploy_trial")
async def cb_deploy_trial(cb: CallbackQuery):
    if not await check_user(cb): return
    uid  = cb.from_user.id
    user = db.get_user(uid)

    # Admins can trial unlimited times; normal users only once ever
    if not is_admin(uid) and db.has_used_trial(uid):
        await cb.answer("❌ You have already used your free trial.", show_alert=True)
        return

    # Also block if user already has an active paid plan
    if user and user["plan_name"] != "trial":
        await cb.answer("You already have an active plan!", show_alert=True)
        return

    text = (
        f"🆓 <b>FREE TRIAL — Ubuntu 24.04</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🧠 1GB RAM | ⚙️ 1 CPU | 💾 10GB\n"
        f"⏰ Expires: 24 hours\n"
        f"💰 Price: FREE\n\n"
        f"One trial per account. Ready to deploy?"
    )
    markup = kb([("✅ Deploy Now", "confirm_trial"), ("❌ Cancel", "back_main")])
    await cb.message.edit_text(text, reply_markup=markup)
    await cb.answer()

@router.callback_query(F.data == "confirm_trial")
async def cb_confirm_trial(cb: CallbackQuery):
    if not await check_user(cb): return
    uid   = cb.from_user.id
    uname = cb.from_user.username or str(uid)

    # Double-check trial eligibility
    if not is_admin(uid) and db.has_used_trial(uid):
        await cb.answer("❌ Trial already used.", show_alert=True)
        return

    chk = check_host_resources(DEFAULT_RAM, DEFAULT_CPU, DEFAULT_DISK)
    if not chk["ok"]:
        markup = kb([("🔙 Back", "back_main")])
        await cb.message.edit_text(
            "❌ <b>Resources unavailable right now.</b>\nPlease try again later.",
            reply_markup=markup
        )
        await cb.answer()
        return

    await cb.message.delete()
    expires = now_utc() + timedelta(hours=TRIAL_HOURS)
    await deploy_vps_flow(cb.message, uid, uname,
                          DEFAULT_RAM, DEFAULT_CPU, DEFAULT_DISK,
                          "trial", expires, 1)

# ─── Plan Buy (Invoice) ───────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("plan_buy:"))
async def cb_plan_buy(cb: CallbackQuery, state: FSMContext):
    if not await check_user(cb): return
    plan_key = cb.data.split(":")[1]
    if plan_key not in PLANS:
        await cb.answer("Unknown plan", show_alert=True); return

    if plan_key == "trial":
        await cb.answer()
        await cb_deploy_trial(cb)
        return

    plan = PLANS[plan_key]
    p    = db.get_pricing()

    chk = check_host_resources(plan["ram"], plan["cpu"], plan["disk"])
    if not chk["ok"]:
        markup = kb([("⚙️ Customize VPS", "custom_vps_start"), ("🔙 Plans", "show_plans")])
        await cb.message.edit_text(
            "❌ <b>This plan is currently unavailable.</b>\nTry a smaller plan or customize your specs.",
            reply_markup=markup
        )
        await cb.answer()
        return

    invoice_id = gen_invoice_id()
    uid        = cb.from_user.id
    uname      = cb.from_user.username or str(uid)

    db.create_payment(uid, invoice_id, plan_key, plan["price"],
                      plan["ram"], plan["cpu"], plan["disk"], plan["days"])
    await state.update_data(invoice_id=invoice_id, plan_key=plan_key)

    text = (
        f"💳 <b>DARK VPS — PAYMENT INVOICE</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🔖 <b>Invoice ID</b>  : <code>{invoice_id}</code>\n"
        f"📅 <b>Date</b>        : {fmt_now()}\n"
        f"👤 <b>Customer</b>    : @{uname}\n\n"
        f"━━━━━━━━ ORDER DETAILS ━━━━━━━━\n\n"
        f"📦 <b>Plan</b>        : {plan['label']}\n"
        f"🐧 <b>OS</b>          : Ubuntu 24.04 LTS\n"
        f"🧠 <b>RAM</b>         : {plan['ram'].upper()}\n"
        f"⚙️ <b>CPU</b>         : {plan['cpu']} Core(s)\n"
        f"💾 <b>Storage</b>     : {plan['disk']} (Hard Quota)\n"
        f"🔑 <b>SSH Access</b>  : 1 Connection\n"
        f"📅 <b>Validity</b>    : {plan['days']} Days\n\n"
        f"━━━━━━━━ PAYMENT INFO ━━━━━━━━\n\n"
        f"💰 <b>Total Amount</b> : ₹{plan['price']}\n"
        f"🏦 <b>UPI ID</b>       : <code>{p['upi_id']}</code>\n"
        f"👤 <b>Payee Name</b>   : {p['payee_name']}\n"
        f"📝 <b>Remark</b>       : <code>{plan_key.upper()}-{plan['days']}D @{uname}</code>\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️  Pay <b>exact amount</b> & add remark\n"
        f"✅  After payment tap <b>Submit Proof</b> below"
    )
    markup = kb(
        [("📱 Show QR", f"show_qr:{invoice_id}"), ("✅ I Paid — Submit Proof", f"submit_proof:{invoice_id}")],
        [("◀️ Back", "show_plans"), ("❌ Close", "close_msg")],
    )
    await cb.message.edit_text(text, reply_markup=markup)
    await cb.answer()

@router.callback_query(F.data.startswith("show_qr:"))
async def cb_show_qr(cb: CallbackQuery):
    if os.path.exists(QR_PATH):
        await cb.message.answer_photo(FSInputFile(QR_PATH), caption="📱 Scan to pay via UPI")
    else:
        p = db.get_pricing()
        await cb.answer(f"UPI: {p['upi_id']}", show_alert=True)

@router.callback_query(F.data.startswith("submit_proof:"))
async def cb_submit_proof(cb: CallbackQuery, state: FSMContext):
    invoice_id = cb.data.split(":")[1]
    await state.update_data(invoice_id=invoice_id)
    markup = kb(
        [("📋 Enter UTR Number", f"proof_utr:{invoice_id}"),
         ("🖼 Send Screenshot",  f"proof_ss:{invoice_id}")],
        [("❌ Cancel", "close_msg")],
    )
    await cb.message.edit_text(
        "📎 <b>Choose Proof Type:</b>\n\n"
        "• <b>UTR Number</b>: 12-digit transaction ID\n"
        "• <b>Screenshot</b>: Payment screenshot",
        reply_markup=markup
    )
    await cb.answer()

@router.callback_query(F.data.startswith("proof_utr:"))
async def cb_proof_utr(cb: CallbackQuery, state: FSMContext):
    invoice_id = cb.data.split(":")[1]
    await state.set_state(PayStates.waiting_utr)
    await state.update_data(invoice_id=invoice_id)
    await cb.message.edit_text("📋 <b>Enter your 12-digit UTR number:</b>")
    await cb.answer()

@router.message(PayStates.waiting_utr)
async def handle_utr(message: Message, state: FSMContext):
    utr = message.text.strip() if message.text else ""
    if not re.fullmatch(r"\d{12}", utr):
        await message.answer("❌ Invalid UTR. Must be exactly 12 digits. Try again:")
        return
    data       = await state.get_data()
    invoice_id = data.get("invoice_id")
    db.submit_payment_proof(invoice_id, "utr", utr)
    await state.clear()
    await notify_admin_payment(invoice_id)
    pay = db.get_payment(invoice_id)
    await message.answer(
        f"✅ <b>PROOF RECEIVED</b> — <code>{invoice_id}</code>\n\n"
        f"📦 {pay['plan_name'].upper() if pay else 'N/A'}  ·  "
        f"₹{pay['amount'] if pay else 'N/A'}  ·  "
        f"{pay['days'] if pay else '?'} Days\n"
        f"📎 UTR: <code>{utr}</code>  ·  {fmt_now()}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"   <b>PROVISIONING PIPELINE</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"✅  1. Proof submitted\n"
        f"⏳  2. Admin verification  <i>(1–2 hrs)</i>\n"
        f"⬜  3. Payment confirmed\n"
        f"⬜  4. VPS provisioning\n"
        f"⬜  5. SSH credentials delivered\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📩 You will be notified at each step."
    )

@router.callback_query(F.data.startswith("proof_ss:"))
async def cb_proof_ss(cb: CallbackQuery, state: FSMContext):
    invoice_id = cb.data.split(":")[1]
    await state.set_state(PayStates.waiting_proof)
    await state.update_data(invoice_id=invoice_id)
    await cb.message.edit_text("🖼 <b>Send your payment screenshot now:</b>")
    await cb.answer()

@router.message(PayStates.waiting_proof, F.photo)
async def handle_ss(message: Message, state: FSMContext):
    data       = await state.get_data()
    invoice_id = data.get("invoice_id")
    photo_id   = message.photo[-1].file_id
    db.submit_payment_proof(invoice_id, "screenshot", photo_id)
    await state.clear()
    await notify_admin_payment(invoice_id)
    pay = db.get_payment(invoice_id)
    await message.answer(
        f"✅ <b>PROOF RECEIVED</b> — <code>{invoice_id}</code>\n\n"
        f"📦 {pay['plan_name'].upper() if pay else 'N/A'}  ·  "
        f"₹{pay['amount'] if pay else 'N/A'}  ·  "
        f"{pay['days'] if pay else '?'} Days\n"
        f"🖼 Screenshot received  ·  {fmt_now()}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"   <b>PROVISIONING PIPELINE</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"✅  1. Proof submitted\n"
        f"⏳  2. Admin verification  <i>(1–2 hrs)</i>\n"
        f"⬜  3. Payment confirmed\n"
        f"⬜  4. VPS provisioning\n"
        f"⬜  5. SSH credentials delivered\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📩 You will be notified at each step."
    )

async def notify_admin_payment(invoice_id: str):
    pay   = db.get_payment(invoice_id)
    if not pay: return
    uid   = pay["user_id"]
    user  = db.get_user(uid)
    uname = user["username"] if user else str(uid)
    proof = f"UTR: <code>{pay['proof_data']}</code>" if pay["proof_type"] == "utr" else "📷 Screenshot (tap View Proof)"
    text  = (
        f"⚠️ <b>NEW PAYMENT — ACTION REQUIRED</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🔖 <b>Invoice</b>   : <code>{invoice_id}</code>\n"
        f"📅 <b>Received</b>  : {fmt_now()}\n"
        f"👤 <b>Customer</b>  : @{uname} (<code>{uid}</code>)\n\n"
        f"━━━━━━━━ ORDER INFO ━━━━━━━━\n\n"
        f"📦 <b>Plan</b>      : {pay['plan_name'].upper()}\n"
        f"💰 <b>Amount</b>    : ₹{pay['amount']}\n"
        f"📅 <b>Validity</b>  : {pay['days']} Days\n\n"
        f"━━━━━━━━ INSTANCE SPECS ━━━━━━━━\n\n"
        f"🐧 Ubuntu 24.04 LTS\n"
        f"🧠 RAM: {pay['ram']}  ⚙️ CPU: {pay['cpu']}  💾 Disk: {pay['disk']}\n\n"
        f"━━━━━━━━ PAYMENT PROOF ━━━━━━━━\n\n"
        f"📎 {proof}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ Approve to deploy VPS automatically"
    )
    markup = kb(
        [("✅ Approve", f"pay_approve:{invoice_id}"), ("❌ Reject", f"pay_reject:{invoice_id}")],
        [("👁 View Proof", f"pay_view:{invoice_id}")],
    )
    try:
        await bot.send_message(OWNER_ID, text, reply_markup=markup)
    except Exception as e:
        log.error(f"Admin notify failed: {e}")

# ─── Customize VPS Flow ───────────────────────────────────────────────────────

@router.callback_query(F.data == "custom_vps_start")
async def cb_custom_vps_start(cb: CallbackQuery, state: FSMContext):
    if not await check_user(cb): return
    await state.clear()
    await state.set_state(CustomVPSStates.cpu)
    markup = kb(
        [("1 Core", "cvc:1"), ("2 Cores", "cvc:2"), ("4 Cores", "cvc:4"), ("8 Cores", "cvc:8")],
        [("12 Cores", "cvc:12"), ("16 Cores", "cvc:16"), ("✏️ Custom", "cvc:custom")],
        [("🔙 Back", "back_main")],
    )
    await cb.message.edit_text(
        "⚙️ <b>CUSTOMIZE VPS</b>\n━━━━━━━━━━━━━━━━━\n<b>Step 1/4 — CPU Cores:</b>",
        reply_markup=markup
    )
    await cb.answer()

@router.callback_query(F.data.startswith("cvc:"), CustomVPSStates.cpu)
async def cvps_cpu(cb: CallbackQuery, state: FSMContext):
    val = cb.data.split(":")[1]
    if val == "custom":
        await state.set_state(CustomVPSStates.cpu_custom)
        await cb.message.edit_text("✏️ <b>Enter CPU cores</b> (e.g. 3, 6, 10):")
        await cb.answer()
        return
    await state.update_data(cpu=int(val))
    await _cvps_ask_ram(cb, state)

@router.message(CustomVPSStates.cpu_custom)
async def cvps_cpu_custom(message: Message, state: FSMContext):
    try:
        val = int(message.text.strip())
        if val < 1 or val > 64:
            await message.answer("❌ Enter a value between 1 and 64.")
            return
    except ValueError:
        await message.answer("❌ Invalid input. Enter a number.")
        return
    await state.update_data(cpu=val)
    await state.set_state(CustomVPSStates.ram)
    markup = kb(
        [("512MB", "cvr:0.5"), ("1GB", "cvr:1"), ("2GB", "cvr:2"), ("4GB", "cvr:4")],
        [("8GB", "cvr:8"), ("16GB", "cvr:16"), ("✏️ Custom", "cvr:custom")],
    )
    await message.answer(
        "⚙️ <b>CUSTOMIZE VPS</b>\n━━━━━━━━━━━━━━━━━\n<b>Step 2/4 — RAM:</b>",
        reply_markup=markup
    )

async def _cvps_ask_ram(cb: CallbackQuery, state: FSMContext):
    await state.set_state(CustomVPSStates.ram)
    markup = kb(
        [("512MB", "cvr:0.5"), ("1GB", "cvr:1"), ("2GB", "cvr:2"), ("4GB", "cvr:4")],
        [("8GB", "cvr:8"), ("16GB", "cvr:16"), ("✏️ Custom", "cvr:custom")],
    )
    await cb.message.edit_text(
        "⚙️ <b>CUSTOMIZE VPS</b>\n━━━━━━━━━━━━━━━━━\n<b>Step 2/4 — RAM:</b>",
        reply_markup=markup
    )
    await cb.answer()

@router.callback_query(F.data.startswith("cvr:"), CustomVPSStates.ram)
async def cvps_ram(cb: CallbackQuery, state: FSMContext):
    val = cb.data.split(":")[1]
    if val == "custom":
        await state.set_state(CustomVPSStates.ram_custom)
        await cb.message.edit_text("✏️ <b>Enter RAM in GB</b> (e.g. 3, 6):")
        await cb.answer()
        return
    await state.update_data(ram=float(val))
    await _cvps_ask_disk(cb, state)

@router.message(CustomVPSStates.ram_custom)
async def cvps_ram_custom(message: Message, state: FSMContext):
    try:
        val = float(message.text.strip())
        if val < 0.5 or val > 128:
            await message.answer("❌ Enter a value between 0.5 and 128.")
            return
    except ValueError:
        await message.answer("❌ Invalid input. Enter a number.")
        return
    await state.update_data(ram=val)
    await state.set_state(CustomVPSStates.disk)
    markup = kb(
        [("10GB", "cvd:10"), ("20GB", "cvd:20"), ("40GB", "cvd:40"), ("80GB", "cvd:80")],
        [("160GB", "cvd:160"), ("320GB", "cvd:320"), ("✏️ Custom", "cvd:custom")],
    )
    await message.answer(
        "⚙️ <b>CUSTOMIZE VPS</b>\n━━━━━━━━━━━━━━━━━\n<b>Step 3/4 — Disk:</b>",
        reply_markup=markup
    )

async def _cvps_ask_disk(cb: CallbackQuery, state: FSMContext):
    await state.set_state(CustomVPSStates.disk)
    markup = kb(
        [("10GB", "cvd:10"), ("20GB", "cvd:20"), ("40GB", "cvd:40"), ("80GB", "cvd:80")],
        [("160GB", "cvd:160"), ("320GB", "cvd:320"), ("✏️ Custom", "cvd:custom")],
    )
    await cb.message.edit_text(
        "⚙️ <b>CUSTOMIZE VPS</b>\n━━━━━━━━━━━━━━━━━\n<b>Step 3/4 — Disk:</b>",
        reply_markup=markup
    )
    await cb.answer()

@router.callback_query(F.data.startswith("cvd:"), CustomVPSStates.disk)
async def cvps_disk(cb: CallbackQuery, state: FSMContext):
    val = cb.data.split(":")[1]
    if val == "custom":
        await state.set_state(CustomVPSStates.disk_custom)
        await cb.message.edit_text("✏️ <b>Enter Disk size in GB</b> (e.g. 50, 100):")
        await cb.answer()
        return
    await state.update_data(disk=int(val))
    await _cvps_ask_days(cb, state)

@router.message(CustomVPSStates.disk_custom)
async def cvps_disk_custom(message: Message, state: FSMContext):
    try:
        val = int(message.text.strip())
        if val < 5 or val > 1000:
            await message.answer("❌ Enter a value between 5 and 1000.")
            return
    except ValueError:
        await message.answer("❌ Invalid input. Enter a number.")
        return
    await state.update_data(disk=val)
    await state.set_state(CustomVPSStates.days)
    markup = kb(
        [("7 Days", "cvdy:7"), ("15 Days", "cvdy:15"), ("30 Days", "cvdy:30")],
        [("60 Days", "cvdy:60"), ("90 Days", "cvdy:90"), ("180 Days", "cvdy:180")],
    )
    await message.answer(
        "⚙️ <b>CUSTOMIZE VPS</b>\n━━━━━━━━━━━━━━━━━\n<b>Step 4/4 — Duration:</b>",
        reply_markup=markup
    )

async def _cvps_ask_days(cb: CallbackQuery, state: FSMContext):
    await state.set_state(CustomVPSStates.days)
    markup = kb(
        [("7 Days", "cvdy:7"), ("15 Days", "cvdy:15"), ("30 Days", "cvdy:30")],
        [("60 Days", "cvdy:60"), ("90 Days", "cvdy:90"), ("180 Days", "cvdy:180")],
    )
    await cb.message.edit_text(
        "⚙️ <b>CUSTOMIZE VPS</b>\n━━━━━━━━━━━━━━━━━\n<b>Step 4/4 — Duration:</b>",
        reply_markup=markup
    )
    await cb.answer()

@router.callback_query(F.data.startswith("cvdy:"), CustomVPSStates.days)
async def cvps_days(cb: CallbackQuery, state: FSMContext):
    days = int(cb.data.split(":")[1])
    await state.update_data(days=days)
    data = await state.get_data()

    cpu_val  = data["cpu"]
    ram_val  = data["ram"]
    disk_val = data["disk"]

    # Format for display and docker
    ram_str  = f"{int(ram_val)}g" if ram_val >= 1 else f"{int(ram_val * 1024)}m"
    cpu_str  = str(cpu_val)
    disk_str = f"{disk_val}G"

    total = calc_price(ram_val, cpu_val, disk_val, days)

    chk = check_host_resources(ram_str, cpu_str, disk_str)
    if not chk["ok"]:
        markup = kb(
            [("🔄 Try Again", "custom_vps_start"), ("🔙 Back", "back_main")]
        )
        await cb.message.edit_text(
            "❌ <b>Selected specs are currently unavailable.</b>\n"
            "Please choose lower specs and try again.",
            reply_markup=markup
        )
        await cb.answer()
        await state.clear()
        return

    await state.update_data(ram_str=ram_str, cpu_str=cpu_str, disk_str=disk_str, total=total)
    await state.set_state(CustomVPSStates.confirm)

    p = db.get_pricing()
    text = (
        f"⚙️ <b>CUSTOM VPS — SUMMARY</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🧠 RAM: {ram_str} | ⚙️ CPU: {cpu_str} Core | 💾 Disk: {disk_str}\n"
        f"📅 Duration: {days} days\n\n"
        f"🧠 {ram_val}GB × ₹{p['ram_per_gb']}/GB = ₹{ram_val * p['ram_per_gb']:.0f}/day\n"
        f"⚙️ {cpu_val} Core × ₹{p['cpu_per_core']}/Core = ₹{cpu_val * p['cpu_per_core']:.0f}/day\n"
        f"💾 {disk_val}GB × ₹{p['disk_per_gb']}/GB = ₹{disk_val * p['disk_per_gb']:.0f}/day\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>TOTAL: ₹{total}</b>"
    )
    markup = kb(
        [("🛒 Proceed to Pay", "cvps_buy"), ("🔄 Reconfigure", "custom_vps_start")],
        [("🔙 Back", "back_main")],
    )
    await cb.message.edit_text(text, reply_markup=markup)
    await cb.answer()

@router.callback_query(F.data == "cvps_buy", CustomVPSStates.confirm)
async def cvps_buy(cb: CallbackQuery, state: FSMContext):
    if not await check_user(cb): return
    data       = await state.get_data()
    uid        = cb.from_user.id
    uname      = cb.from_user.username or str(uid)
    invoice_id = gen_invoice_id()
    p          = db.get_pricing()

    db.create_payment(uid, invoice_id, "custom", data["total"],
                      data["ram_str"], data["cpu_str"], data["disk_str"], data["days"])
    await state.clear()

    text = (
        f"💳 <b>DARK VPS — PAYMENT INVOICE</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🔖 <b>Invoice ID</b>  : <code>{invoice_id}</code>\n"
        f"📅 <b>Date</b>        : {fmt_now()}\n"
        f"👤 <b>Customer</b>    : @{uname}\n\n"
        f"━━━━━━━━ ORDER DETAILS ━━━━━━━━\n\n"
        f"📦 <b>Plan</b>        : ⚙️ Custom VPS\n"
        f"🐧 <b>OS</b>          : Ubuntu 24.04 LTS\n"
        f"🧠 <b>RAM</b>         : {data['ram_str'].upper()}\n"
        f"⚙️ <b>CPU</b>         : {data['cpu_str']} Core(s)\n"
        f"💾 <b>Storage</b>     : {data['disk_str']} (Hard Quota)\n"
        f"🔑 <b>SSH Access</b>  : 1 Connection\n"
        f"📅 <b>Validity</b>    : {data['days']} Days\n\n"
        f"━━━━━━━━ PAYMENT INFO ━━━━━━━━\n\n"
        f"💰 <b>Total Amount</b> : ₹{data['total']}\n"
        f"🏦 <b>UPI ID</b>       : <code>{p['upi_id']}</code>\n"
        f"👤 <b>Payee Name</b>   : {p['payee_name']}\n"
        f"📝 <b>Remark</b>       : <code>CUSTOM-{data['days']}D @{uname}</code>\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️  Pay <b>exact amount</b> & add remark\n"
        f"✅  After payment tap <b>Submit Proof</b> below"
    )
    markup = kb(
        [("📱 Show QR", f"show_qr:{invoice_id}"), ("✅ I Paid — Submit Proof", f"submit_proof:{invoice_id}")],
        [("◀️ Back", "custom_vps_start"), ("❌ Close", "close_msg")],
    )
    await cb.message.edit_text(text, reply_markup=markup)
    await cb.answer()

# ─── Price Calculator ─────────────────────────────────────────────────────────

@router.callback_query(F.data == "calc_start")
async def cb_calc_start(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(CalcStates.ram)
    markup = kb(
        [("1GB", "cr:1"), ("2GB", "cr:2"), ("4GB", "cr:4"), ("8GB", "cr:8")],
        [("16GB", "cr:16"), ("32GB", "cr:32"), ("64GB", "cr:64")],
    )
    await cb.message.edit_text(
        "🧮 <b>PRICE CALCULATOR</b>\n━━━━━━━━━━━━━━━━━\nStep 1/4 — Select RAM:",
        reply_markup=markup
    )
    await cb.answer()

@router.callback_query(F.data.startswith("cr:"), CalcStates.ram)
async def calc_ram(cb: CallbackQuery, state: FSMContext):
    await state.update_data(ram=int(cb.data.split(":")[1]))
    await state.set_state(CalcStates.cpu)
    markup = kb(
        [("1", "cc:1"), ("2", "cc:2"), ("4", "cc:4"), ("8", "cc:8")],
        [("12", "cc:12"), ("16", "cc:16"), ("32", "cc:32")],
    )
    await cb.message.edit_text(
        "🧮 <b>PRICE CALCULATOR</b>\n━━━━━━━━━━━━━━━━━\nStep 2/4 — Select CPU:",
        reply_markup=markup
    )
    await cb.answer()

@router.callback_query(F.data.startswith("cc:"), CalcStates.cpu)
async def calc_cpu(cb: CallbackQuery, state: FSMContext):
    await state.update_data(cpu=int(cb.data.split(":")[1]))
    await state.set_state(CalcStates.disk)
    markup = kb(
        [("10G", "cd:10"), ("20G", "cd:20"), ("40G", "cd:40"), ("80G", "cd:80")],
        [("160G", "cd:160"), ("320G", "cd:320"), ("500G", "cd:500")],
    )
    await cb.message.edit_text(
        "🧮 <b>PRICE CALCULATOR</b>\n━━━━━━━━━━━━━━━━━\nStep 3/4 — Select Disk:",
        reply_markup=markup
    )
    await cb.answer()

@router.callback_query(F.data.startswith("cd:"), CalcStates.disk)
async def calc_disk(cb: CallbackQuery, state: FSMContext):
    await state.update_data(disk=int(cb.data.split(":")[1]))
    await state.set_state(CalcStates.days)
    markup = kb(
        [("1 Day", "cdy:1"), ("7 Days", "cdy:7"), ("15 Days", "cdy:15"), ("30 Days", "cdy:30")],
        [("60 Days", "cdy:60"), ("90 Days", "cdy:90"), ("180 Days", "cdy:180")],
    )
    await cb.message.edit_text(
        "🧮 <b>PRICE CALCULATOR</b>\n━━━━━━━━━━━━━━━━━\nStep 4/4 — Select Duration:",
        reply_markup=markup
    )
    await cb.answer()

@router.callback_query(F.data.startswith("cdy:"), CalcStates.days)
async def calc_result(cb: CallbackQuery, state: FSMContext):
    days = int(cb.data.split(":")[1])
    data = await state.get_data()
    ram_gb, cpu, disk_gb = data["ram"], data["cpu"], data["disk"]
    p         = db.get_pricing()
    ram_cost  = ram_gb  * p["ram_per_gb"]
    cpu_cost  = cpu     * p["cpu_per_core"]
    disk_cost = disk_gb * p["disk_per_gb"]
    total     = int((ram_cost + cpu_cost + disk_cost) * days)

    text = (
        f"🧮 <b>PRICE CALCULATOR RESULT</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🧠 {ram_gb}GB × ₹{p['ram_per_gb']} = ₹{ram_cost}/day\n"
        f"⚙️ {cpu} Core × ₹{p['cpu_per_core']} = ₹{cpu_cost}/day\n"
        f"💾 {disk_gb}GB × ₹{p['disk_per_gb']} = ₹{disk_cost}/day\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>TOTAL: ₹{total} ({days} days)</b>"
    )
    markup = kb(
        [("⚙️ Buy This Config", "custom_vps_start"), ("🔄 Recalculate", "calc_start")],
        [("🔙 Back", "back_main")],
    )
    await state.clear()
    await cb.message.edit_text(text, reply_markup=markup)
    await cb.answer()

# ─── My VPS ───────────────────────────────────────────────────────────────────

@router.message(Command("list"))
@router.callback_query(F.data == "my_vps")
async def show_my_vps(event):
    uid      = event.from_user.id
    vps_list = db.get_user_vps(uid)

    if not vps_list:
        text   = "🖥️ <b>Your VPS</b>\n\nYou have no VPS instances yet."
        markup = kb([("🚀 Deploy Trial", "deploy_trial"), ("📦 Plans", "show_plans")])
        if isinstance(event, CallbackQuery):
            await event.message.edit_text(text, reply_markup=markup)
            await event.answer()
        else:
            await event.answer(text, reply_markup=markup)
        return

    text    = f"🖥️ <b>YOUR VPS ({len(vps_list)})</b>\n━━━━━━━━━━━━━━━━━━━━━━━\n\n"
    buttons = []
    for v in vps_list:
        emoji  = "🟢" if v["status"] == "running" else "🔴"
        sus    = " (Suspended)" if v["suspended"] else ""
        remain = fmt_time(v["expires_at"]) if v["expires_at"] else "No expiry"
        text  += (
            f"{emoji} <b>{v['container_name']}{sus}</b>\n"
            f"  🧠{v['ram']} ⚙️{v['cpu']} 💾{v['disk']}\n"
            f"  ⏰ {remain}\n\n"
        )
        vid = v["id"]
        buttons.append([
            InlineKeyboardButton(text="ℹ️",  callback_data=f"vi:{vid}"),
            InlineKeyboardButton(text="▶️",  callback_data=f"vs:{vid}"),
            InlineKeyboardButton(text="⏹",   callback_data=f"vx:{vid}"),
            InlineKeyboardButton(text="🔄",  callback_data=f"vr:{vid}"),
            InlineKeyboardButton(text="🗑",  callback_data=f"vd:{vid}"),
        ])
    buttons.append([InlineKeyboardButton(text="🔙 Back", callback_data="back_main")])
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    if isinstance(event, CallbackQuery):
        await event.message.edit_text(text, reply_markup=markup)
        await event.answer()
    else:
        await event.answer(text, reply_markup=markup)

# ─── VPS Actions ──────────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("vi:"))
async def cb_vps_info(cb: CallbackQuery):
    vps_id = int(cb.data.split(":")[1])
    v      = db.get_vps_by_id(vps_id)
    if not v or v["user_id"] != cb.from_user.id:
        await cb.answer("VPS not found.", show_alert=True); return

    cid      = v["container_id"]
    stats    = get_docker_stats(cid)
    uptime   = get_uptime(cid)
    remain   = fmt_time(v["expires_at"]) if v["expires_at"] else "No expiry"
    sus      = "Yes ⚠️" if v["suspended"] else "No ✅"
    emoji    = "🟢" if v["status"] == "running" else "🔴"
    sessions = json.loads(v["ssh_sessions"] or "[]")
    ssh_text = "\n\n".join(sessions) if sessions else "No sessions. Use 🔑 Regen SSH"

    text = (
        f"🖥️ <b>VPS: {v['container_name']}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"💻 OS: Ubuntu 24.04 | 🏠 {v['hostname']}\n"
        f"📊 Status: {emoji} {v['status'].title()} | Suspended: {sus}\n"
        f"📦 {v['ram']} RAM | {v['cpu']} CPU | {v['disk']} Disk\n"
        f"📈 CPU: {stats['cpu']} | RAM: {stats['mem']}\n"
        f"🌐 Net: {stats['net']}\n"
        f"⏱ Uptime: {uptime} | ⏰ Expires: {remain}\n\n"
        f"🔑 <b>SSH Sessions:</b>\n{ssh_text}"
    )
    markup = kb(
        [("▶️ Start", f"vs:{v['id']}"), ("⏹ Stop", f"vx:{v['id']}"), ("🔄 Restart", f"vr:{v['id']}")],
        [("🔑 Regen SSH", f"vrg:{v['id']}"), ("💿 Reinstall", f"vri:{v['id']}"), ("🗑 Delete", f"vd:{v['id']}")],
        [("📜 Logs", f"vl:{v['id']}"), ("🔙 My VPS", "my_vps")],
    )
    await cb.message.edit_text(text, reply_markup=markup)
    await cb.answer()

@router.callback_query(F.data.startswith("vs:"))
async def cb_vps_start(cb: CallbackQuery):
    vps_id = int(cb.data.split(":")[1])
    v      = db.get_vps_by_id(vps_id)
    if not v or v["user_id"] != cb.from_user.id:
        await cb.answer("Not found.", show_alert=True); return
    cid = v["container_id"]
    await cb.answer("▶️ Starting...")
    ok = await docker_action(cid, "start")
    if ok:
        db.update_vps_status(cid, "running")
        await restart_sshd(cid)
        # Send the original stored credentials — no regeneration
        stored = json.loads(v["ssh_sessions"] or "[]")
        msg_text = "✅ VPS started!\n\n🔑 <b>Your SSH credentials:</b>\n" + (stored[0] if stored else "Use 🔑 Regen SSH to get credentials.")
        await cb.message.edit_text(msg_text)
        try:
            await bot.send_message(cb.from_user.id, f"▶️ VPS Started!\n\n🔑 SSH:\n{stored[0] if stored else 'No credentials found.'}")
        except Exception:
            pass
    else:
        await cb.answer("❌ Failed to start VPS.", show_alert=True)

@router.callback_query(F.data.startswith("vx:"))
async def cb_vps_stop(cb: CallbackQuery):
    vps_id = int(cb.data.split(":")[1])
    v      = db.get_vps_by_id(vps_id)
    if not v or v["user_id"] != cb.from_user.id:
        await cb.answer("Not found.", show_alert=True); return
    await cb.answer("⏹ Stopping...")
    ok = await docker_action(v["container_id"], "stop")
    if ok:
        db.update_vps_status(v["container_id"], "stopped")
        await cb.message.edit_text("✅ VPS stopped.")
    else:
        await cb.answer("❌ Failed to stop.", show_alert=True)

@router.callback_query(F.data.startswith("vr:"))
async def cb_vps_restart(cb: CallbackQuery):
    vps_id = int(cb.data.split(":")[1])
    v      = db.get_vps_by_id(vps_id)
    if not v or v["user_id"] != cb.from_user.id:
        await cb.answer("Not found.", show_alert=True); return
    await cb.answer("🔄 Restarting...")
    ok = await docker_action(v["container_id"], "restart")
    if ok:
        db.update_vps_status(v["container_id"], "running")
        await restart_sshd(v["container_id"])
        # Send the original stored credentials — no regeneration
        stored = json.loads(v["ssh_sessions"] or "[]")
        await cb.message.edit_text("✅ VPS restarted!")
        try:
            await bot.send_message(cb.from_user.id,
                f"🔄 VPS Restarted!\n\n🔑 SSH (unchanged):\n{stored[0] if stored else 'Use 🔑 Regen SSH.'}")
        except Exception:
            pass
    else:
        await cb.answer("❌ Restart failed.", show_alert=True)

@router.callback_query(F.data.startswith("vrg:"))
async def cb_vps_regen(cb: CallbackQuery):
    vps_id = int(cb.data.split(":")[1])
    v      = db.get_vps_by_id(vps_id)
    if not v or v["user_id"] != cb.from_user.id:
        await cb.answer("Not found.", show_alert=True); return
    if v["status"] != "running":
        await cb.answer("VPS must be running.", show_alert=True); return
    await cb.answer("🔑 Regenerating SSH...")
    user     = db.get_user(cb.from_user.id)
    count    = user["max_sessions"] if user else 1
    sessions = await get_ssh_credentials(v["container_id"], 0, count,
                                         ram=v["ram"], cpu=v["cpu"],
                                         disk=v["disk"], hostname=v["hostname"])
    if sessions:
        db.update_vps_ssh(v["container_id"], sessions)
        ssh_text = "\n\n".join(sessions)
        try:
            await bot.send_message(cb.from_user.id,
                f"╔══════════════════════════╗\n"
                f"║  🔑  SSH REGENERATED!    ║\n"
                f"╚══════════════════════════╝\n\n"
                f"{ssh_text}\n\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"⚠️ <b>Save these credentials safely!</b>"
            )
        except Exception:
            pass
        await cb.answer("✅ New SSH sessions sent to DM!", show_alert=True)
    else:
        await cb.answer("❌ Failed to generate SSH.", show_alert=True)

@router.callback_query(F.data.startswith("vd:"))
async def cb_vps_del(cb: CallbackQuery):
    vps_id = int(cb.data.split(":")[1])
    v      = db.get_vps_by_id(vps_id)
    if not v or v["user_id"] != cb.from_user.id:
        await cb.answer("Not found.", show_alert=True); return
    markup = kb([("🗑 Yes, Delete", f"vdc:{v['id']}"), ("❌ Cancel", "my_vps")])
    await cb.message.edit_text(
        f"⚠️ <b>Delete VPS: {v['container_name']}?</b>\n\nThis cannot be undone!",
        reply_markup=markup
    )
    await cb.answer()

@router.callback_query(F.data.startswith("vdc:"))
async def cb_vps_del_confirm(cb: CallbackQuery):
    vps_id = int(cb.data.split(":")[1])
    v      = db.get_vps_by_id(vps_id)
    if not v or v["user_id"] != cb.from_user.id:
        await cb.answer("Not found.", show_alert=True); return
    await cb.answer("🗑 Deleting...")
    await docker_action(v["container_id"], "stop")
    await asyncio.sleep(1)
    await docker_rm(v["container_id"])
    db.delete_vps(v["container_id"])
    await cb.message.edit_text("✅ VPS deleted successfully.")

@router.callback_query(F.data.startswith("vri:"))
async def cb_vps_reinstall(cb: CallbackQuery):
    vps_id = int(cb.data.split(":")[1])
    v      = db.get_vps_by_id(vps_id)
    if not v or v["user_id"] != cb.from_user.id:
        await cb.answer("Not found.", show_alert=True); return
    markup = kb(
        [("✅ Reinstall Ubuntu 24.04", f"vrc:{v['id']}")],
        [("❌ Cancel", f"vi:{v['id']}")],
    )
    await cb.message.edit_text(
        "💿 <b>Reinstall VPS?</b>\n\n⚠️ All data will be wiped!\nResources remain the same.",
        reply_markup=markup
    )
    await cb.answer()

@router.callback_query(F.data.startswith("vrc:"))
async def cb_reinstall_confirm(cb: CallbackQuery):
    vps_id  = int(cb.data.split(":")[1])
    v       = db.get_vps_by_id(vps_id)
    old_cid = v["container_id"] if v else None
    if not v or v["user_id"] != cb.from_user.id:
        await cb.answer("Not found.", show_alert=True); return
    uid     = v["user_id"]
    uname   = cb.from_user.username or str(uid)
    ram, cpu, disk = v["ram"], v["cpu"], v["disk"]
    expires = v["expires_at"]
    user    = db.get_user(uid)
    max_s   = user["max_sessions"] if user else 1

    await docker_action(old_cid, "stop")
    await asyncio.sleep(1)
    await docker_rm(old_cid)
    db.delete_vps(old_cid)

    await cb.message.edit_text("💿 Reinstalling...")
    await deploy_vps_flow(
        cb.message, uid, uname, ram, cpu, disk,
        v["os_type"], datetime.fromisoformat(expires) if expires else None, max_s
    )

@router.callback_query(F.data.startswith("vl:"))
async def cb_vps_logs(cb: CallbackQuery):
    vps_id = int(cb.data.split(":")[1])
    v      = db.get_vps_by_id(vps_id)
    if not v or v["user_id"] != cb.from_user.id:
        await cb.answer("Not found.", show_alert=True); return
    logs = get_docker_logs(v["container_id"], 30)
    await cb.message.answer(f"📜 <b>Logs: {v['container_name']}</b>\n\n<pre>{logs}</pre>")
    await cb.answer()

# ─── My Plan ──────────────────────────────────────────────────────────────────

@router.message(Command("myplan"))
@router.callback_query(F.data == "my_plan")
async def show_my_plan(event):
    uid      = event.from_user.id
    user     = db.get_user(uid)
    if not user: return
    plan_key = user["plan_name"] or "trial"
    plan     = PLANS.get(plan_key, PLANS["trial"])
    expires  = fmt_time(user["plan_expires_at"]) if user["plan_expires_at"] else "No expiry"
    vps_cnt  = db.count_user_vps(uid)
    text = (
        f"👤 <b>YOUR PLAN: {plan['label']}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🧠 {plan['ram']} RAM | ⚙️ {plan['cpu']} CPU | 💾 {plan['disk']}\n"
        f"🔑 {user['max_sessions']} Sessions | ⏰ Expires: {expires}\n"
        f"🖥️ Active VPS: {vps_cnt}/{SERVER_LIMIT}\n"
    )
    markup = kb(
        [("🔄 Renew", "show_plans"), ("⬆️ Upgrade", "show_plans")],
        [("📜 Invoices", "my_invoices"), ("🔙 Back", "back_main")],
    )
    if isinstance(event, CallbackQuery):
        await event.message.edit_text(text, reply_markup=markup)
        await event.answer()
    else:
        await event.answer(text, reply_markup=markup)

@router.callback_query(F.data == "my_invoices")
async def cb_my_invoices(cb: CallbackQuery):
    pays = db.get_user_payments(cb.from_user.id)
    if not pays:
        await cb.answer("No invoices found.", show_alert=True); return
    status_map = {"pending": "⏳ Pending", "approved": "✅ Approved", "rejected": "❌ Rejected"}
    text = (
        f"📜 <b>YOUR PAYMENT HISTORY</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
    )
    for p in pays[:5]:
        st   = status_map.get(p["status"], "❓ Unknown")
        text += (
            f"🔖 <code>{p['invoice_id']}</code>\n"
            f"   📦 {p['plan_name'].upper()}  💰 ₹{p['amount']}  📅 {p['days']} Days\n"
            f"   {st}\n\n"
        )
    text += f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
    text += f"📊 Showing {min(5, len(pays))} of {len(pays)} invoice(s)"
    await cb.message.edit_text(text, reply_markup=kb([("🔙 Back", "my_plan")]))
    await cb.answer()

# ─── Help ─────────────────────────────────────────────────────────────────────

@router.callback_query(F.data == "show_help")
async def cb_show_help(cb: CallbackQuery):
    text = (
        f"❓ <b>{BOT_NAME} — HELP</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"<b>Commands:</b>\n"
        f"/start — Main menu\n"
        f"/plans — View all plans\n"
        f"/list — My VPS instances\n"
        f"/myplan — Current plan info\n"
        f"/regensh — Regen SSH sessions\n"
        f"/help — This message\n\n"
        f"<b>VPS Controls:</b>\n"
        f"▶️ Start | ⏹ Stop | 🔄 Restart\n"
        f"🔑 SSH | 💿 Reinstall | 🗑 Delete\n\n"
        f"<b>Support:</b> Contact admin for issues."
    )
    await cb.message.edit_text(text, reply_markup=kb([("🔙 Back", "back_main")]))
    await cb.answer()

@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer("❓ Use /start to open the main menu.\nCommands: /plans /list /myplan /regensh")

@router.message(Command("regensh"))
async def cmd_regensh(message: Message):
    uid      = message.from_user.id
    vps_list = db.get_user_vps(uid)
    if not vps_list:
        await message.answer("❌ No VPS found."); return
    v = vps_list[0]
    if v["status"] != "running":
        await message.answer("❌ VPS is not running."); return
    msg      = await message.answer("🔑 Regenerating SSH sessions...")
    user     = db.get_user(uid)
    count    = user["max_sessions"] if user else 1
    sessions = await get_ssh_credentials(v["container_id"], 0, count,
                                         ram=v["ram"], cpu=v["cpu"],
                                         disk=v["disk"], hostname=v["hostname"])
    if sessions:
        db.update_vps_ssh(v["container_id"], sessions)
        ssh_text = "\n\n".join(sessions)
        await msg.edit_text(
            f"╔══════════════════════════╗\n"
            f"║  🔑  SSH REGENERATED!    ║\n"
            f"╚══════════════════════════╝\n\n"
            f"{ssh_text}\n\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⚠️ <b>Save these credentials safely!</b>"
        )
    else:
        await msg.edit_text("❌ Failed to generate SSH sessions.")

# ─── Misc Callbacks ───────────────────────────────────────────────────────────

@router.callback_query(F.data == "back_main")
async def cb_back_main(cb: CallbackQuery):
    await show_main_menu(cb.message)
    await cb.answer()

@router.callback_query(F.data == "close_msg")
async def cb_close(cb: CallbackQuery):
    await cb.message.delete()
    await cb.answer()

# ─── Admin Panel ──────────────────────────────────────────────────────────────

def admin_guard(cb: CallbackQuery) -> bool:
    return is_admin(cb.from_user.id)

@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("🚫 Admin only."); return
    await show_admin_panel(message)

async def show_admin_panel(event):
    stats  = db.get_stats()
    text   = (
        f"🛠️ <b>ADMIN PANEL</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🖥️ Total VPS: {stats['total_vps']} | 🟢 Running: {stats['running_vps']}\n"
        f"👥 Users: {stats['total_users']} | 🚫 Banned: {stats['banned']}\n"
        f"💰 Pending Payments: {stats['pending_payments']}\n"
        f"📊 RAM: {stats['allocated_ram']:.1f}GB | CPU: {stats['allocated_cpu']:.0f} cores"
    )
    markup = kb(
        [("📋 All VPS", "adm_vps_list"), ("👥 Users", "adm_users"), ("📊 Stats", "adm_stats")],
        [("💰 Payments", "adm_payments"), ("➕ Create VPS", "adm_create"), ("🚫 Bans", "adm_bans")],
        [("☠️ Kill All", "adm_kill_all"), ("💲 Pricing", "adm_pricing"), ("👮 Admins", "adm_admins")],
    )
    if isinstance(event, Message):
        await event.answer(text, reply_markup=markup)
    else:
        await event.message.edit_text(text, reply_markup=markup)

@router.callback_query(F.data == "adm_panel")
async def cb_adm_panel(cb: CallbackQuery):
    if not admin_guard(cb): await cb.answer("🚫 Admin only.", show_alert=True); return
    await show_admin_panel(cb)
    await cb.answer()

@router.callback_query(F.data == "adm_stats")
async def cb_adm_stats(cb: CallbackQuery):
    if not admin_guard(cb): await cb.answer("🚫", show_alert=True); return
    stats = db.get_stats()
    text  = (
        f"📊 <b>BOT STATISTICS</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Total Users: {stats['total_users']}\n"
        f"🚫 Banned: {stats['banned']}\n"
        f"🖥️ Total VPS: {stats['total_vps']}\n"
        f"🟢 Running VPS: {stats['running_vps']}\n"
        f"⚙️ CPU Allocated: {stats['allocated_cpu']:.0f} cores\n"
        f"🧠 RAM Allocated: {stats['allocated_ram']:.1f} GB\n"
        f"💰 Pending Payments: {stats['pending_payments']}"
    )
    await cb.message.edit_text(text, reply_markup=kb([("🔙 Admin", "adm_panel")]))
    await cb.answer()

@router.callback_query(F.data == "adm_vps_list")
async def cb_adm_vps_list(cb: CallbackQuery):
    if not admin_guard(cb): await cb.answer("🚫", show_alert=True); return
    all_vps = db.get_all_vps()
    if not all_vps:
        await cb.answer("No VPS found.", show_alert=True); return
    text = f"📋 <b>ALL VPS ({len(all_vps)})</b>\n━━━━━━━━━━━━━━━━━━━━━━━\n\n"
    for v in all_vps[:20]:
        emoji = "🟢" if v["status"] == "running" else "🔴"
        sus   = "⚠️" if v["suspended"] else ""
        text += f"{emoji}{sus} @{v['username']} — {v['container_name']}\n  {v['ram']} | {v['cpu']} CPU | {v['status']}\n\n"
    if len(all_vps) > 20:
        text += f"<i>...and {len(all_vps)-20} more</i>"
    await cb.message.edit_text(text, reply_markup=kb([("🔙 Admin", "adm_panel")]))
    await cb.answer()

@router.callback_query(F.data == "adm_payments")
async def cb_adm_payments(cb: CallbackQuery):
    if not admin_guard(cb): await cb.answer("🚫", show_alert=True); return
    pending = db.get_pending_payments()
    if not pending:
        await cb.message.edit_text("💰 No pending payments.", reply_markup=kb([("🔙 Admin", "adm_panel")]))
        await cb.answer(); return
    for pay in pending[:5]:
        proof  = f"UTR: <code>{pay['proof_data']}</code>" if pay["proof_type"] == "utr" else "📷 Screenshot (View Proof)"
        text   = (
            f"⚠️ <b>PENDING PAYMENT — REVIEW</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"🔖 <b>Invoice</b>  : <code>{pay['invoice_id']}</code>\n"
            f"👤 <b>Customer</b> : @{pay['username']}\n\n"
            f"📦 <b>Plan</b>     : {pay['plan_name'].upper()}\n"
            f"💰 <b>Amount</b>   : ₹{pay['amount']}\n"
            f"📅 <b>Validity</b> : {pay['days']} Days\n\n"
            f"🐧 Ubuntu 24.04 LTS\n"
            f"🧠 {pay['ram']}  ⚙️ {pay['cpu']} Core  💾 {pay['disk']}\n\n"
            f"📎 <b>Proof</b>    : {proof}\n\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"✅ Approve → VPS deploys automatically"
        )
        markup = kb(
            [("✅ Approve", f"pay_approve:{pay['invoice_id']}"),
             ("❌ Reject",  f"pay_reject:{pay['invoice_id']}")],
            [("👁 View Proof", f"pay_view:{pay['invoice_id']}")],
        )
        await cb.message.answer(text, reply_markup=markup)
    await cb.answer()

@router.callback_query(F.data.startswith("pay_approve:"))
async def cb_pay_approve(cb: CallbackQuery):
    if not admin_guard(cb): await cb.answer("🚫", show_alert=True); return
    invoice_id = cb.data.split(":")[1]
    pay        = db.get_payment(invoice_id)
    if not pay:
        await cb.answer("Invoice not found.", show_alert=True); return

    plan_key = pay["plan_name"]
    plan     = PLANS.get(plan_key, None)
    uid      = pay["user_id"]
    user     = db.get_user(uid)
    uname    = user["username"] if user else str(uid)
    ram      = pay["ram"] or (plan["ram"] if plan else DEFAULT_RAM)
    cpu      = pay["cpu"] or (plan["cpu"] if plan else DEFAULT_CPU)
    disk     = pay["disk"] or (plan["disk"] if plan else DEFAULT_DISK)
    days     = pay["days"] or 30
    sessions = plan["sessions"] if plan else 1
    expires  = now_utc() + timedelta(days=days)

    db.update_payment_status(invoice_id, "approved", "Approved by admin")
    await cb.message.edit_text(f"✅ Approved! Deploying VPS for @{uname}...")
    try:
        await bot.send_message(uid,
            f"✅ <b>Payment Approved!</b>\n"
            f"🔖 {invoice_id}\n"
            f"📦 {plan_key.upper()} — {days} days\n"
            f"🚀 Deploying your VPS now..."
        )
    except Exception:
        pass
    asyncio.create_task(deploy_approved_vps(uid, uname, ram, cpu, disk, plan_key, expires, sessions))
    await cb.answer("✅ Approved! Deploying VPS.")

async def deploy_approved_vps(uid, uname, ram, cpu, disk, plan_key, expires, max_sessions):
    suffix         = random.randint(1000, 9999)
    container_name = f"ubuntu-vps-{uid}-{suffix}"
    hostname       = f"{VPS_PREFIX}-{uid}"
    _ssh_port      = get_free_port()
    container_id   = await docker_run(container_name, hostname, ram, cpu, disk, _ssh_port)
    if not container_id:
        await bot.send_message(uid, "❌ VPS deployment failed. Contact admin.")
        return
    await asyncio.sleep(3)
    sessions = await get_ssh_credentials(container_id, _ssh_port, max_sessions,
                                         ram=ram, cpu=cpu, disk=disk, hostname=hostname)
    if not sessions:
        await docker_rm(container_id)
        await bot.send_message(uid, "❌ SSH setup failed. Contact admin.")
        return
    db.add_vps(uid, container_id, container_name, "ubuntu", hostname,
               sessions, ram, cpu, disk, expires.isoformat())
    db.set_user_plan(uid, plan_key, expires, max_sessions)
    order_id = gen_order_id()
    ssh_text = "\n\n".join(sessions)
    try:
        await bot.send_message(uid,
            f"╔══════════════════════════════════════╗\n"
            f"║      🟢   YOUR VPS IS LIVE!          ║\n"
            f"╚══════════════════════════════════════╝\n\n"
            f"🔖 <b>Order</b>    : <code>{order_id}</code>\n"
            f"📅 <b>Deployed</b> : {fmt_now()}\n"
            f"⏰ <b>Expires</b>  : {fmt_time(expires.isoformat())}\n\n"
            f"━━━━━━━━ INSTANCE SPECS ━━━━━━━━\n\n"
            f"🐧 <b>OS</b>       : Ubuntu 24.04 LTS\n"
            f"🧠 <b>RAM</b>      : {ram_to_mb(ram)}\n"
            f"⚙️ <b>CPU</b>      : {cpu} Core(s)\n"
            f"💾 <b>Storage</b>  : {disk} (Hard Quota)\n"
            f"📦 <b>Plan</b>     : {plan_key.upper()}\n\n"
            f"━━━━━━━━ 🔑 SSH ACCESS ━━━━━━━━\n\n"
            f"{ssh_text}\n\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"⚠️ <b>Save credentials — not stored again!</b>\n"
            f"💡 Use <code>/myplan</code> to manage your VPS"
        )
    except Exception:
        pass

@router.callback_query(F.data.startswith("pay_reject:"))
async def cb_pay_reject(cb: CallbackQuery):
    if not admin_guard(cb): await cb.answer("🚫", show_alert=True); return
    invoice_id = cb.data.split(":")[1]
    pay        = db.get_payment(invoice_id)
    if not pay: await cb.answer("Not found.", show_alert=True); return
    db.update_payment_status(invoice_id, "rejected", "Rejected by admin")
    try:
        await bot.send_message(pay["user_id"],
            f"❌ <b>Payment Rejected</b>\n🔖 {invoice_id}\nContact admin for details.")
    except Exception:
        pass
    await cb.message.edit_text(f"❌ Rejected: {invoice_id}")
    await cb.answer()

@router.callback_query(F.data.startswith("pay_view:"))
async def cb_pay_view(cb: CallbackQuery):
    if not admin_guard(cb): await cb.answer("🚫", show_alert=True); return
    invoice_id = cb.data.split(":")[1]
    pay        = db.get_payment(invoice_id)
    if not pay: await cb.answer("Not found.", show_alert=True); return
    if pay["proof_type"] == "screenshot" and pay["proof_data"]:
        await cb.message.answer_photo(pay["proof_data"], caption=f"📷 Proof for {invoice_id}")
    else:
        await cb.answer(f"UTR: {pay['proof_data']}", show_alert=True)

@router.callback_query(F.data == "adm_kill_all")
async def cb_adm_kill_all(cb: CallbackQuery):
    if not admin_guard(cb): await cb.answer("🚫", show_alert=True); return
    markup = kb([("☠️ Yes, Kill All", "adm_kill_all_confirm"), ("❌ Cancel", "adm_panel")])
    await cb.message.edit_text("⚠️ Kill ALL running VPS?", reply_markup=markup)
    await cb.answer()

@router.callback_query(F.data == "adm_kill_all_confirm")
async def cb_adm_kill_all_confirm(cb: CallbackQuery):
    if not admin_guard(cb): await cb.answer("🚫", show_alert=True); return
    all_vps = db.get_all_vps()
    stopped = 0
    for v in all_vps:
        if v["status"] == "running":
            await docker_action(v["container_id"], "stop")
            db.update_vps_status(v["container_id"], "stopped")
            stopped += 1
    await cb.message.edit_text(f"☠️ Killed {stopped} running VPS instances.")
    await cb.answer()

@router.callback_query(F.data == "adm_bans")
async def cb_adm_bans(cb: CallbackQuery):
    if not admin_guard(cb): await cb.answer("🚫", show_alert=True); return
    bans = db.get_all_bans()
    text = f"🚫 <b>BANNED USERS ({len(bans)})</b>\n\n"
    text += "\n".join(f"• <code>{b['user_id']}</code>" for b in bans) or "No banned users."
    await cb.message.edit_text(
        text,
        reply_markup=kb([("➕ Ban User", "adm_ban_prompt"), ("🔙 Admin", "adm_panel")])
    )
    await cb.answer()

@router.callback_query(F.data == "adm_pricing")
async def cb_adm_pricing(cb: CallbackQuery):
    if not admin_guard(cb): await cb.answer("🚫", show_alert=True); return
    p    = db.get_pricing()
    text = (
        f"💲 <b>CURRENT PRICING</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🧠 RAM: ₹{p['ram_per_gb']}/GB\n"
        f"⚙️ CPU: ₹{p['cpu_per_core']}/Core\n"
        f"💾 Disk: ₹{p['disk_per_gb']}/GB\n"
        f"🏦 UPI: {p['upi_id']}\n"
        f"👤 Payee: {p['payee_name']}"
    )
    markup = kb(
        [("✏️ RAM/GB", "adm_set_price:ram_per_gb"), ("✏️ CPU/Core", "adm_set_price:cpu_per_core")],
        [("✏️ Disk/GB", "adm_set_price:disk_per_gb"), ("✏️ UPI ID", "adm_set_price:upi_id")],
        [("🔙 Admin", "adm_panel")],
    )
    await cb.message.edit_text(text, reply_markup=markup)
    await cb.answer()

@router.callback_query(F.data.startswith("adm_set_price:"))
async def cb_adm_set_price(cb: CallbackQuery, state: FSMContext):
    if not admin_guard(cb): await cb.answer("🚫", show_alert=True); return
    field = cb.data.split(":")[1]
    await state.set_state(AdminStates.pricing_value)
    await state.update_data(field=field)
    label = {"ram_per_gb": "RAM per GB (₹)", "cpu_per_core": "CPU per Core (₹)",
             "disk_per_gb": "Disk per GB (₹)", "upi_id": "UPI ID"}.get(field, field)
    await cb.message.edit_text(f"✏️ Enter new value for <b>{label}</b>:")
    await cb.answer()

@router.message(AdminStates.pricing_value)
async def handle_pricing_value(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear(); return
    data  = await state.get_data()
    field = data.get("field")
    val   = message.text.strip()
    try:
        if field != "upi_id":
            val = int(val)
        db.update_pricing(field, val)
        await message.answer(f"✅ Updated <b>{field}</b> = {val}")
    except Exception as e:
        await message.answer(f"❌ Error: {e}")
    await state.clear()

@router.callback_query(F.data == "adm_admins")
async def cb_adm_admins(cb: CallbackQuery):
    if not is_admin(cb.from_user.id): await cb.answer("🚫", show_alert=True); return
    admins = db.get_all_admins()
    text   = f"👮 <b>ADMINS</b>\n\nOwner: <code>{OWNER_ID}</code>\n\nAdded admins:\n"
    text  += "\n".join(f"• <code>{a['user_id']}</code>" for a in admins) or "None"
    await cb.message.edit_text(
        text,
        reply_markup=kb([
            ("➕ Add Admin", "adm_add_admin"), ("➖ Remove Admin", "adm_rm_admin"),
            ("🔙 Admin", "adm_panel")
        ])
    )
    await cb.answer()

@router.message(Command("addadmin"))
async def cmd_addadmin(message: Message):
    if message.from_user.id != OWNER_ID:
        await message.answer("🚫 Owner only."); return
    parts = message.text.split()
    if len(parts) < 2:
        await message.answer("Usage: /addadmin <user_id>"); return
    try:
        uid = int(parts[1])
        db.add_admin(uid)
        await message.answer(f"✅ Admin added: <code>{uid}</code>")
    except Exception:
        await message.answer("❌ Invalid user ID.")

@router.message(Command("removeadmin"))
async def cmd_removeadmin(message: Message):
    if message.from_user.id != OWNER_ID:
        await message.answer("🚫 Owner only."); return
    parts = message.text.split()
    if len(parts) < 2:
        await message.answer("Usage: /removeadmin <user_id>"); return
    try:
        uid = int(parts[1])
        db.remove_admin(uid)
        await message.answer(f"✅ Admin removed: <code>{uid}</code>")
    except Exception:
        await message.answer("❌ Invalid user ID.")

@router.message(Command("ban"))
async def cmd_ban(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("🚫 Admin only."); return
    parts = message.text.split()
    if len(parts) < 2: await message.answer("Usage: /ban <user_id>"); return
    try:
        uid = int(parts[1])
        db.ban_user(uid)
        await message.answer(f"✅ Banned: <code>{uid}</code>")
    except Exception:
        await message.answer("❌ Invalid user ID.")

@router.message(Command("unban"))
async def cmd_unban(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("🚫 Admin only."); return
    parts = message.text.split()
    if len(parts) < 2: await message.answer("Usage: /unban <user_id>"); return
    try:
        uid = int(parts[1])
        db.unban_user(uid)
        await message.answer(f"✅ Unbanned: <code>{uid}</code>")
    except Exception:
        await message.answer("❌ Invalid user ID.")

@router.callback_query(F.data == "adm_users")
async def cb_adm_users(cb: CallbackQuery):
    if not admin_guard(cb): await cb.answer("🚫", show_alert=True); return
    with db.get_conn() as conn:
        rows = conn.execute("""
            SELECT u.user_id, u.username, u.plan_name,
                   COUNT(v.id) as total,
                   SUM(CASE WHEN v.status='running' THEN 1 ELSE 0 END) as running
            FROM users u LEFT JOIN vps v ON u.user_id=v.user_id
            GROUP BY u.user_id ORDER BY total DESC LIMIT 20
        """).fetchall()
    text = f"👥 <b>USERS ({len(rows)})</b>\n━━━━━━━━━━━━━━━━━━━━━━━\n\n"
    for r in rows:
        running = r["running"] or 0
        text   += f"@{r['username']} [{r['plan_name']}] — {r['total']} VPS ({running} running)\n"
    await cb.message.edit_text(text, reply_markup=kb([("🔙 Admin", "adm_panel")]))
    await cb.answer()

# ─── Background Tasks ─────────────────────────────────────────────────────────

async def bg_status_sync():
    while True:
        await asyncio.sleep(300)
        all_vps = db.get_all_vps()
        for v in all_vps:
            real = sync_docker_status(v["container_id"])
            if real != v["status"]:
                db.update_vps_status(v["container_id"], real)
                log.info(f"Status sync: {v['container_id']} → {real}")

async def bg_expiry_check():
    while True:
        await asyncio.sleep(600)
        for v in db.get_expired_vps():
            log.info(f"Auto-deleting expired VPS: {v['container_id']}")
            await docker_action(v["container_id"], "stop")
            await asyncio.sleep(1)
            await docker_rm(v["container_id"])
            db.delete_vps(v["container_id"])
            try:
                await bot.send_message(v["user_id"],
                    f"⚠️ Your VPS <b>{v['container_name']}</b> has expired and been deleted.\n"
                    f"Renew at /plans to get a new one!")
            except Exception:
                pass
        for v in db.get_expiring_soon_vps(2):
            try:
                await bot.send_message(v["user_id"],
                    f"⏰ <b>VPS Expiry Warning!</b>\n"
                    f"{v['container_name']} expires in ~2 hours.\n"
                    f"Renew now → /plans")
            except Exception:
                pass

async def bg_bot_status():
    while True:
        await asyncio.sleep(300)   # 5 min — safe for Telegram rate limits
        count = db.count_running_vps()
        try:
            await bot.set_my_description(f"{BOT_NAME} | {count} VPS Active")
        except Exception:
            pass

# ─── Startup ──────────────────────────────────────────────────────────────────

async def set_commands():
    cmds = [
        BotCommand(command="start",       description="Main menu"),
        BotCommand(command="plans",       description="View VPS plans"),
        BotCommand(command="list",        description="My VPS instances"),
        BotCommand(command="myplan",      description="My current plan"),
        BotCommand(command="regensh",     description="Regenerate SSH sessions"),
        BotCommand(command="help",        description="Help & commands"),
        BotCommand(command="admin",       description="Admin panel (admin only)"),
    ]
    await bot.set_my_commands(cmds)

async def main():
    db.init_db()
    log.info("DB initialized")

    if not lxcfs_available():
        log.debug("lxcfs not found — CPU/mem virtualization disabled (install lxcfs on host to enable)")

    await set_commands()
    asyncio.create_task(bg_status_sync())
    asyncio.create_task(bg_expiry_check())
    asyncio.create_task(bg_bot_status())

    log.info(f"Starting {BOT_NAME} Bot...")
    await dp.start_polling(bot, skip_updates=True)


if __name__ == "__main__":
    if not TOKEN:
        log.error("TOKEN not set in .env")
        sys.exit(1)
    asyncio.run(main())
    
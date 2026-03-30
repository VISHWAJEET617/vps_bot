import sqlite3
import json
import re
from datetime import datetime, timezone, timedelta
from contextlib import contextmanager
import os

DB_FILE = os.getenv("DATABASE_FILE", "vps_bot.db")


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                user_id         INTEGER PRIMARY KEY,
                username        TEXT NOT NULL,
                plan_name       TEXT DEFAULT 'trial',
                plan_expires_at TIMESTAMP,
                max_sessions    INTEGER DEFAULT 1,
                tc_accepted     INTEGER DEFAULT 0,
                trial_used      INTEGER DEFAULT 0,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS vps (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id         INTEGER NOT NULL,
                container_id    TEXT UNIQUE NOT NULL,
                container_name  TEXT NOT NULL,
                os_type         TEXT NOT NULL DEFAULT 'ubuntu',
                hostname        TEXT NOT NULL,
                status          TEXT DEFAULT 'stopped',
                ssh_sessions    TEXT DEFAULT '[]',
                ram             TEXT DEFAULT '1g',
                cpu             TEXT DEFAULT '1',
                disk            TEXT DEFAULT '10G',
                expires_at      TIMESTAMP,
                suspended       INTEGER DEFAULT 0,
                created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );

            CREATE TABLE IF NOT EXISTS payments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                invoice_id  TEXT UNIQUE NOT NULL,
                plan_name   TEXT,
                amount      INTEGER NOT NULL,
                ram         TEXT,
                cpu         TEXT,
                disk        TEXT,
                days        INTEGER DEFAULT 30,
                proof_type  TEXT,
                proof_data  TEXT,
                status      TEXT DEFAULT 'pending',
                admin_note  TEXT,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS bans (
                user_id INTEGER PRIMARY KEY
            );

            CREATE TABLE IF NOT EXISTS admins (
                user_id  INTEGER PRIMARY KEY,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS pricing (
                id           INTEGER PRIMARY KEY DEFAULT 1,
                ram_per_gb   INTEGER DEFAULT 40,
                cpu_per_core INTEGER DEFAULT 50,
                disk_per_gb  INTEGER DEFAULT 2,
                upi_id       TEXT DEFAULT 'yourupi@paytm',
                payee_name   TEXT DEFAULT 'DARK VPS'
            );

            INSERT OR IGNORE INTO pricing (id) VALUES (1);
        """)

    # Migrate existing DB — add trial_used if missing
    with get_conn() as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "trial_used" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN trial_used INTEGER DEFAULT 0")


# ─── Users ────────────────────────────────────────────────────────────────────

def upsert_user(user_id: int, username: str):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id, username) VALUES (?, ?)",
            (user_id, username)
        )

def get_user(user_id: int):
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE user_id=?", (user_id,)
        ).fetchone()

def accept_tc(user_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE users SET tc_accepted=1 WHERE user_id=?", (user_id,))

def has_accepted_tc(user_id: int) -> bool:
    u = get_user(user_id)
    return bool(u and u["tc_accepted"])

def has_used_trial(user_id: int) -> bool:
    u = get_user(user_id)
    return bool(u and u["trial_used"])

def mark_trial_used(user_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE users SET trial_used=1 WHERE user_id=?", (user_id,))

def set_user_plan(user_id: int, plan_name: str, expires_at, max_sessions: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET plan_name=?, plan_expires_at=?, max_sessions=? WHERE user_id=?",
            (plan_name, expires_at, max_sessions, user_id)
        )


# ─── VPS ──────────────────────────────────────────────────────────────────────

def add_vps(user_id, container_id, container_name, os_type, hostname,
            ssh_sessions, ram, cpu, disk, expires_at):
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO vps
              (user_id, container_id, container_name, os_type, hostname,
               status, ssh_sessions, ram, cpu, disk, expires_at, suspended)
            VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, 0)
        """, (user_id, container_id, container_name, os_type, hostname,
              json.dumps(ssh_sessions), ram, cpu, disk, expires_at))

def get_user_vps(user_id: int):
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM vps WHERE user_id=? ORDER BY created_at DESC", (user_id,)
        ).fetchall()

def get_vps(container_id: str):
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM vps WHERE container_id=?", (container_id,)
        ).fetchone()

def get_vps_by_id(vps_id: int):
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM vps WHERE id=?", (vps_id,)
        ).fetchone()

def count_user_vps(user_id: int) -> int:
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM vps WHERE user_id=?", (user_id,)
        ).fetchone()[0]

def count_running_vps() -> int:
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM vps WHERE status='running'"
        ).fetchone()[0]

def count_all_vps() -> int:
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM vps").fetchone()[0]

def update_vps_status(container_id: str, status: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE vps SET status=? WHERE container_id=?", (status, container_id)
        )

def update_vps_ssh(container_id: str, ssh_sessions: list):
    with get_conn() as conn:
        conn.execute(
            "UPDATE vps SET ssh_sessions=? WHERE container_id=?",
            (json.dumps(ssh_sessions), container_id)
        )

def update_vps_suspended(container_id: str, suspended: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE vps SET suspended=? WHERE container_id=?", (suspended, container_id)
        )

def delete_vps(container_id: str):
    with get_conn() as conn:
        conn.execute("DELETE FROM vps WHERE container_id=?", (container_id,))

def get_all_vps():
    with get_conn() as conn:
        return conn.execute("""
            SELECT v.*, u.username FROM vps v
            JOIN users u ON v.user_id = u.user_id
            ORDER BY v.created_at DESC
        """).fetchall()

def get_expired_vps():
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM vps WHERE expires_at IS NOT NULL AND expires_at < ? AND status != 'stopped'",
            (now,)
        ).fetchall()

def get_expiring_soon_vps(hours: int):
    now    = datetime.now(timezone.utc)
    cutoff = (now + timedelta(hours=hours)).isoformat()
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM vps WHERE expires_at IS NOT NULL AND expires_at BETWEEN ? AND ?",
            (now.isoformat(), cutoff)
        ).fetchall()


# ─── Payments ─────────────────────────────────────────────────────────────────

def create_payment(user_id, invoice_id, plan_name, amount, ram, cpu, disk, days):
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO payments (user_id, invoice_id, plan_name, amount, ram, cpu, disk, days)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (user_id, invoice_id, plan_name, amount, ram, cpu, disk, days))

def submit_payment_proof(invoice_id, proof_type, proof_data):
    with get_conn() as conn:
        conn.execute(
            "UPDATE payments SET proof_type=?, proof_data=?, status='pending' WHERE invoice_id=?",
            (proof_type, proof_data, invoice_id)
        )

def get_payment(invoice_id: str):
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM payments WHERE invoice_id=?", (invoice_id,)
        ).fetchone()

def get_pending_payments():
    with get_conn() as conn:
        return conn.execute(
            "SELECT p.*, u.username FROM payments p JOIN users u ON p.user_id=u.user_id "
            "WHERE p.status='pending' ORDER BY p.created_at"
        ).fetchall()

def update_payment_status(invoice_id: str, status: str, note: str = None):
    with get_conn() as conn:
        conn.execute(
            "UPDATE payments SET status=?, admin_note=? WHERE invoice_id=?",
            (status, note, invoice_id)
        )

def get_user_payments(user_id: int):
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM payments WHERE user_id=? ORDER BY created_at DESC LIMIT 10",
            (user_id,)
        ).fetchall()


# ─── Bans ─────────────────────────────────────────────────────────────────────

def ban_user(user_id: int):
    with get_conn() as conn:
        conn.execute("INSERT OR IGNORE INTO bans (user_id) VALUES (?)", (user_id,))

def unban_user(user_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM bans WHERE user_id=?", (user_id,))

def is_banned(user_id: int) -> bool:
    with get_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM bans WHERE user_id=?", (user_id,)
        ).fetchone() is not None

def get_all_bans():
    with get_conn() as conn:
        return conn.execute("SELECT user_id FROM bans").fetchall()


# ─── Admins ───────────────────────────────────────────────────────────────────

def add_admin(user_id: int):
    with get_conn() as conn:
        conn.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (user_id,))

def remove_admin(user_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM admins WHERE user_id=?", (user_id,))

def is_admin(user_id: int, owner_id: int) -> bool:
    if user_id == owner_id:
        return True
    with get_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM admins WHERE user_id=?", (user_id,)
        ).fetchone() is not None

def get_all_admins():
    with get_conn() as conn:
        return conn.execute("SELECT user_id FROM admins").fetchall()


# ─── Pricing ──────────────────────────────────────────────────────────────────

def get_pricing():
    with get_conn() as conn:
        return conn.execute("SELECT * FROM pricing WHERE id=1").fetchone()

def update_pricing(field: str, value):
    allowed = {"ram_per_gb", "cpu_per_core", "disk_per_gb", "upi_id", "payee_name"}
    if field not in allowed:
        raise ValueError(f"Invalid pricing field: {field}")
    with get_conn() as conn:
        conn.execute(f"UPDATE pricing SET {field}=? WHERE id=1", (value,))


# ─── Stats ────────────────────────────────────────────────────────────────────

def get_stats():
    with get_conn() as conn:
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        total_vps   = conn.execute("SELECT COUNT(*) FROM vps").fetchone()[0]
        running_vps = conn.execute("SELECT COUNT(*) FROM vps WHERE status='running'").fetchone()[0]
        banned      = conn.execute("SELECT COUNT(*) FROM bans").fetchone()[0]
        pending_pay = conn.execute("SELECT COUNT(*) FROM payments WHERE status='pending'").fetchone()[0]
        rows        = conn.execute("SELECT ram, cpu FROM vps WHERE status='running'").fetchall()
        total_cpu   = sum(float(r["cpu"]) for r in rows)
        total_ram   = sum(_parse_gb(r["ram"]) for r in rows)
        return {
            "total_users":      total_users,
            "total_vps":        total_vps,
            "running_vps":      running_vps,
            "banned":           banned,
            "pending_payments": pending_pay,
            "allocated_cpu":    total_cpu,
            "allocated_ram":    total_ram,
        }

def _parse_gb(s: str) -> float:
    m = re.match(r"(\d+(?:\.\d+)?)([mgMG])?", str(s))
    if not m:
        return 0.0
    num, unit = float(m.group(1)), (m.group(2) or "g").lower()
    return num if unit == "g" else num / 1024
#!/usr/bin/env python3
"""Small multi-user manager for sing-box Hysteria2/TUIC deployments.

Each managed user receives a dedicated UDP port for each installed protocol.
Linux firewall counters on those ports provide persistent per-user accounting without
depending on the optional sing-box v2ray_api build tag.
"""

from __future__ import annotations

import argparse
import copy
import contextlib
import datetime as dt
import decimal
import hashlib
import hmac
import http.cookies
import http.server
import io
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import uuid
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows unit tests; deployed targets are Linux.
    fcntl = None


WORK_DIR = Path(os.environ.get("SB_WORK_DIR", "/etc/sing-box"))
CONF_DIR = WORK_DIR / "conf"
SUBSCRIBE_DIR = WORK_DIR / "subscribe"
USERS_DIR = WORK_DIR / "users"
DB_PATH = WORK_DIR / "users.db"
SING_BOX = WORK_DIR / "sing-box"
ADMIN_PAGE_PATH = WORK_DIR / "admin-page.html"
SUB_HUB_PAGE_PATH = WORK_DIR / "sub-hub.html"
RULES_HUB_PAGE_PATH = WORK_DIR / "rules-hub.html"
PROFILES_HUB_PAGE_PATH = WORK_DIR / "profiles-hub.html"
WEB_HOST = "127.0.0.1"
WEB_PORT = int(os.environ.get("SB_USER_WEB_PORT", "18081"))
DRY_RUN = os.environ.get("SB_USER_DRY_RUN") == "1"
GIB = 1024 ** 3
TIB = 1024 ** 4
DEFAULT_SERVER_MONTHLY_QUOTA = 4 * TIB
SERVER_QUOTA_META_KEY = "server_monthly_quota_bytes"
TRAFFIC_MONTH_META_KEY = "traffic_cycle_month"
ADMIN_WEB_USER_META_KEY = "admin_web_username"
ADMIN_WEB_PASS_META_KEY = "admin_web_password_hash"
ADMIN_SESSION_COOKIE = "sb_admin_session"
ADMIN_SESSION_TTL_SECONDS = 30 * 60
ADMIN_PASSWORD_MIN_LEN = 6
ADMIN_PASSWORD_MAX_LEN = 128
PBKDF2_ITERATIONS = 200_000
PORT_MIN = 30000
PORT_MAX = 39999
TUIC_PORT_MIN = 40000
TUIC_PORT_MAX = 49999
COUNTER_IN = "SBU_IN"
COUNTER_OUT = "SBU_OUT"
COUNTER_PREFIX = "SBU"
MANAGED_CONF_GLOBS = (
    "30_sbuser_*_hysteria2_inbounds.json",
    "31_sbuser_*_tuic_inbounds.json",
)
USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
TOKEN_RE = re.compile(r"^[a-f0-9]{64}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# user id -> combined upload+download bytes at the previous admin poll
_speed_sample: tuple[float, dict[int, int]] | None = None
# user id -> {"v4": bytes, "v6": bytes} from previous read_counters()
_stack_prev: dict[int, dict[str, int]] = {}
# user id -> {"v4_ts": float, "v6_ts": float, "last": str}
_stack_activity: dict[int, dict[str, object]] = {}
# (total_ticks, idle_ticks) from previous /proc/stat read
_cpu_sample: tuple[int, int] | None = None


class ManagerError(RuntimeError):
    pass


class WebRequestError(ManagerError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def run(cmd: list[str], *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess[str]:
    if DRY_RUN:
        return subprocess.CompletedProcess(cmd, 0, "", "")
    return subprocess.run(
        cmd,
        check=check,
        text=True,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
    )


def command_exists(name: str) -> bool:
    return shutil.which(name) is not None


def connect() -> sqlite3.Connection:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(WORK_DIR, 0o755)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            is_admin INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
            token TEXT NOT NULL UNIQUE,
            password TEXT NOT NULL,
            port INTEGER NOT NULL UNIQUE,
            quota_bytes INTEGER NOT NULL DEFAULT 0 CHECK (quota_bytes >= 0),
            upload_bytes INTEGER NOT NULL DEFAULT 0 CHECK (upload_bytes >= 0),
            download_bytes INTEGER NOT NULL DEFAULT 0 CHECK (download_bytes >= 0),
            last_upload_counter INTEGER NOT NULL DEFAULT 0,
            last_download_counter INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS web_sessions (
            session_id TEXT PRIMARY KEY,
            admin_token TEXT NOT NULL,
            username TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sub_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            url TEXT NOT NULL,
            nodes_json TEXT NOT NULL DEFAULT '[]',
            userinfo TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rule_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL,
            category TEXT NOT NULL,
            priority INTEGER NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
            is_builtin INTEGER NOT NULL DEFAULT 0 CHECK (is_builtin IN (0, 1)),
            ruleset_url TEXT NOT NULL DEFAULT '',
            ruleset_format TEXT NOT NULL DEFAULT '',
            no_resolve INTEGER NOT NULL DEFAULT 0 CHECK (no_resolve IN (0, 1)),
            description TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rule_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL REFERENCES rule_groups(id) ON DELETE CASCADE,
            rule_type TEXT NOT NULL,
            value TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
            created_at TEXT NOT NULL,
            UNIQUE(group_id, rule_type, value)
        );
        CREATE TABLE IF NOT EXISTS rule_group_urls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL REFERENCES rule_groups(id) ON DELETE CASCADE,
            name TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL,
            format TEXT NOT NULL DEFAULT 'yaml',
            enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
            created_at TEXT NOT NULL,
            UNIQUE(group_id, url)
        );
        CREATE TABLE IF NOT EXISTS sub_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            token TEXT NOT NULL UNIQUE,
            device TEXT NOT NULL DEFAULT 'pc',
            vps_username TEXT NOT NULL DEFAULT '',
            source_ids_json TEXT NOT NULL DEFAULT '[0]',
            bindings_json TEXT NOT NULL DEFAULT '{}',
            enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS daily_traffic (
            day TEXT NOT NULL,
            username TEXT NOT NULL,
            upload_bytes INTEGER NOT NULL DEFAULT 0,
            download_bytes INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (day, username)
        );
        """
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    if "tuic_port" not in columns:
        conn.execute(
            "ALTER TABLE users ADD COLUMN tuic_port INTEGER NOT NULL DEFAULT 0 CHECK (tuic_port >= 0)"
        )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_tuic_port "
        "ON users(tuic_port) WHERE tuic_port > 0"
    )
    url_columns = {row[1] for row in conn.execute("PRAGMA table_info(rule_group_urls)")}
    if "cached_items_json" not in url_columns:
        conn.execute("ALTER TABLE rule_group_urls ADD COLUMN cached_items_json TEXT NOT NULL DEFAULT '[]'")
    if "last_error" not in url_columns:
        conn.execute("ALTER TABLE rule_group_urls ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")
    if "updated_at" not in url_columns:
        conn.execute("ALTER TABLE rule_group_urls ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''")
    sub_columns = {row[1] for row in conn.execute("PRAGMA table_info(sub_sources)")}
    if "raw_proxies_json" not in sub_columns:
        conn.execute("ALTER TABLE sub_sources ADD COLUMN raw_proxies_json TEXT NOT NULL DEFAULT '[]'")
    conn.execute(
        "INSERT OR IGNORE INTO meta(key,value) VALUES (?,?)",
        (SERVER_QUOTA_META_KEY, str(DEFAULT_SERVER_MONTHLY_QUOTA)),
    )
    conn.execute(
        "INSERT OR IGNORE INTO meta(key,value) VALUES (?,?)",
        (TRAFFIC_MONTH_META_KEY, current_traffic_month()),
    )
    ensure_default_rule_groups(conn)
    ensure_default_sub_profiles(conn)
    conn.commit()
    try:
        os.chmod(DB_PATH, 0o600)
    except FileNotFoundError:
        pass
    return conn


@contextlib.contextmanager
def process_lock():
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = WORK_DIR / "sb-user.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        os.chmod(lock_path, 0o600)
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        yield


def parse_quota_gb(value: str) -> int:
    try:
        amount = decimal.Decimal(value)
    except decimal.InvalidOperation as exc:
        raise ManagerError("流量额度必须是数字，单位为 GB；0 表示不限量。") from exc
    if not amount.is_finite():
        raise ManagerError("流量额度必须是有限数字，单位为 GB；0 表示不限量。")
    if amount < 0:
        raise ManagerError("流量额度不能小于 0。")
    quota_bytes = int(amount * GIB)
    if quota_bytes > 2 ** 63 - 1:
        raise ManagerError("流量额度过大。")
    return quota_bytes


def parse_server_quota_tb(value: str) -> int:
    try:
        amount = decimal.Decimal(value)
    except decimal.InvalidOperation as exc:
        raise ManagerError("服务器月流量必须是数字，单位为 TB。") from exc
    if not amount.is_finite() or amount <= 0:
        raise ManagerError("服务器月流量必须是大于 0 的有限数字，单位为 TB。")
    quota_bytes = int(amount * TIB)
    if quota_bytes > 2 ** 63 - 1:
        raise ManagerError("服务器月流量上限过大。")
    return quota_bytes


def fmt_gb(value: int) -> str:
    return f"{value / GIB:.2f} GB"


def fmt_traffic(value: int) -> str:
    if value >= TIB:
        return f"{value / TIB:.2f} TB"
    return fmt_gb(value)


def current_traffic_month() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")


def server_monthly_quota(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (SERVER_QUOTA_META_KEY,)).fetchone()
    try:
        value = int(row["value"]) if row is not None else DEFAULT_SERVER_MONTHLY_QUOTA
    except (TypeError, ValueError):
        value = DEFAULT_SERVER_MONTHLY_QUOTA
    if value <= 0 or value > 2 ** 63 - 1:
        value = DEFAULT_SERVER_MONTHLY_QUOTA
    conn.execute(
        "INSERT INTO meta(key,value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (SERVER_QUOTA_META_KEY, str(value)),
    )
    conn.commit()
    return value


def set_server_monthly_quota(conn: sqlite3.Connection, quota_bytes: int) -> None:
    conn.execute(
        "INSERT INTO meta(key,value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (SERVER_QUOTA_META_KEY, str(quota_bytes)),
    )
    conn.commit()


def server_usage(everyone: list[sqlite3.Row], server_quota: int) -> dict[str, int]:
    upload = sum(item["upload_bytes"] for item in everyone)
    download = sum(item["download_bytes"] for item in everyone)
    used = upload + download
    return {
        "upload_bytes": upload,
        "download_bytes": download,
        "used_bytes": used,
        "total_bytes": server_quota,
        "remaining_bytes": max(server_quota - used, 0),
    }


def subscription_usage(row: sqlite3.Row, everyone: list[sqlite3.Row], server_quota: int) -> dict[str, object]:
    upload = row["upload_bytes"]
    download = row["download_bytes"]
    used = upload + download
    shared = row["quota_bytes"] == 0
    if shared:
        total = server_quota
        remaining = server_usage(everyone, server_quota)["remaining_bytes"]
    else:
        total = row["quota_bytes"]
        remaining = max(total - used, 0)
    return {
        "upload_bytes": upload,
        "download_bytes": download,
        "used_bytes": used,
        "total_bytes": total,
        "remaining_bytes": remaining,
        "uses_server_quota": shared,
    }


def subscription_userinfo_header(row: sqlite3.Row, everyone: list[sqlite3.Row], server_quota: int) -> str:
    usage = subscription_usage(row, everyone, server_quota)
    return (
        f"upload={usage['upload_bytes']}; download={usage['download_bytes']}; "
        f"total={usage['total_bytes']}"
    )


def usage_status(row: sqlite3.Row, *, compact: bool = False) -> str:
    used = row["upload_bytes"] + row["download_bytes"]
    if not row["enabled"]:
        return f"{row['username']} 已停用 已用{fmt_gb(used)}"
    quota = row["quota_bytes"]
    if quota == 0:
        return f"{row['username']} 已用{fmt_gb(used)} 可用不限量"
    remaining = max(quota - used, 0)
    prefix = "⚠️超额 " if used >= quota else ""
    if compact:
        return f"{prefix}{row['username']} 已用{fmt_gb(used)} 可用{fmt_gb(remaining)} 限额{fmt_gb(quota)}"
    return f"{prefix}{row['username']} 已用{fmt_gb(used)} 剩余{fmt_gb(remaining)} 限额{fmt_gb(quota)}"


def active_users(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM users WHERE enabled=1 ORDER BY id").fetchall()


def all_users(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM users ORDER BY id").fetchall()


def find_base_hy2_config() -> tuple[Path, dict]:
    preferred = CONF_DIR / "12_hysteria2_inbounds.json"
    candidates = [preferred] if preferred.exists() else []
    candidates.extend(
        p for p in sorted(CONF_DIR.glob("*hysteria2_inbounds.json"))
        if p != preferred and not p.name.startswith("30_sbuser_")
    )
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            inbound = data.get("inbounds", [])[0]
            if inbound.get("type") == "hysteria2":
                return path, inbound
        except (OSError, json.JSONDecodeError, IndexError, TypeError):
            continue
    raise ManagerError("未找到基础 Hysteria2 入站配置，请先用主脚本安装 Hysteria2。")


def find_base_tuic_config() -> tuple[Path, dict] | None:
    preferred = CONF_DIR / "13_tuic_inbounds.json"
    candidates = [preferred] if preferred.exists() else []
    candidates.extend(
        p for p in sorted(CONF_DIR.glob("*tuic_inbounds.json"))
        if p != preferred and not p.name.startswith("31_sbuser_")
    )
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            inbound = data.get("inbounds", [])[0]
            if inbound.get("type") == "tuic":
                return path, inbound
        except (OSError, json.JSONDecodeError, IndexError, TypeError):
            continue
    return None


def base_proxy_lines() -> list[str]:
    path = SUBSCRIBE_DIR / "proxies"
    if not path.exists():
        raise ManagerError("未找到 subscribe/proxies，请先启用订阅并生成节点信息。")
    result = [
        line for line in path.read_text(encoding="utf-8").splitlines()
        if ("type: hysteria2" in line or "type: tuic" in line)
        and line.lstrip().startswith("-")
    ]
    if not any("type: hysteria2" in line for line in result):
        raise ManagerError("基础订阅中没有 Hysteria2 节点。")
    if find_base_tuic_config() is not None and not any("type: tuic" in line for line in result):
        raise ManagerError("已安装 TUIC，但基础订阅中没有 TUIC 节点。")

    # Clash 会默认选中 select 组里的第一个节点。无论安装时网卡地址的
    # 原始顺序如何，都把双协议的 IPv6 节点放在 IPv4 节点前面；同一
    # 地址族内仍保持 Hysteria2/TUIC 和各地址原有的稳定顺序。
    def is_ipv6_proxy(line: str) -> bool:
        match = re.search(r"(?:^|,\s*)server:\s*(\"[^\"]*\"|'[^']*'|[^,}\s]+)", line)
        if match is None:
            return False
        server = match.group(1).strip("\"'[]")
        return ":" in server

    return (
        [line for line in result if is_ipv6_proxy(line)]
        + [line for line in result if not is_ipv6_proxy(line)]
    )


def base_hy2_proxy_lines() -> list[str]:
    return [line for line in base_proxy_lines() if "type: hysteria2" in line]


def subscription_base_url_state_path() -> Path:
    """Return the root-only state file written by the installer.

    Strict multi-user installations intentionally have no public subscription
    URL, so the manager must not try to reconstruct its own address from an
    externally reachable subscription path.
    """
    return USERS_DIR / "subscription-base-url"


def subscription_base_url() -> str:
    state_path = subscription_base_url_state_path()
    if state_path.exists():
        value = state_path.read_text(encoding="utf-8", errors="strict").strip().rstrip("/")
        if re.fullmatch(r"https?://(?:\[[^]/\s]+\]|[A-Za-z0-9.-]+)(?::[0-9]{1,5})?", value):
            return value
        raise ManagerError(f"订阅服务器地址状态文件无效：{state_path}")

    # Compatibility with installations created before strict multi-user mode.
    sources = [WORK_DIR / "list", SUBSCRIBE_DIR / "clash-campus-free", SUBSCRIBE_DIR / "clash"]
    patterns = [
        re.compile(r"(https?://(?:\[[^]]+\]|[^/\s]+?)(?::\d+)?)/[^/\s]+/clash-campus-free"),
        re.compile(r"url:\s*(https?://(?:\[[^]]+\]|[^/\s]+?)(?::\d+)?)/[^/\s]+/proxies"),
    ]
    for path in sources:
        if not path.exists():
            continue
        text = ANSI_RE.sub("", path.read_text(encoding="utf-8", errors="ignore"))
        for pattern in patterns:
            match = pattern.search(text)
            if match:
                return match.group(1).rstrip("/")
    raise ManagerError("无法从现有订阅文件确定订阅服务器地址。请先运行主脚本查看节点信息。")


def atomic_write(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(content, encoding="utf-8")
    os.chmod(temp, mode)
    os.replace(temp, path)


def yaml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def tuic_uuid(row: sqlite3.Row) -> str:
    """Derive a stable non-secret TUIC UUID from the rotatable user password."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"sb-user-tuic:{row['password']}"))


def customize_proxy_line(line: str, row: sqlite3.Row, name: str) -> str:
    updated = re.sub(r'name:\s*"[^"]*"', f"name: {yaml_quote(name)}", line, count=1)
    if "type: tuic" in line:
        if not row["tuic_port"]:
            raise ManagerError(f"用户 {row['username']} 尚未分配 TUIC 端口。")
        updated = re.sub(r"port:\s*[0-9]+", f"port: {row['tuic_port']}", updated, count=1)
        updated = re.sub(r"uuid:\s*[^,}]+", f"uuid: {yaml_quote(tuic_uuid(row))}", updated, count=1)
    else:
        updated = re.sub(r"port:\s*[0-9]+", f"port: {row['port']}", updated, count=1)
    updated = re.sub(r"password:\s*[^,}]+", f"password: {yaml_quote(row['password'])}", updated, count=1)
    updated = re.sub(r",?\s*ports:\s*[^,]+,\s*hop-interval:\s*[^,]+", "", updated, count=1)
    updated = re.sub(r",\s*realm-opts:\s*\{.*\}(?=\})", "", updated, count=1)
    return updated


def user_proxy_lines(row: sqlite3.Row, everyone: list[sqlite3.Row]) -> list[str]:
    base_lines = base_proxy_lines()
    result = []
    for index, line in enumerate(base_lines, 1):
        match = re.search(r'name:\s*"([^"]*)"', line)
        protocol = "TUIC" if "type: tuic" in line else "Hysteria2"
        original_name = match.group(1) if match else f"{protocol} #{index}"
        # 真实节点只保留正常名称。流量信息单独放入一个不参与测速或分流的代理组。
        result.append(customize_proxy_line(line, row, original_name))
    return result


def usage_proxy_name(row: sqlite3.Row, server_quota: int, server_remaining: int) -> str:
    """Return one display-only proxy name for one visible user's usage."""
    role = "管理员" if row["is_admin"] else "用户"
    if row["quota_bytes"] == 0:
        used = row["upload_bytes"] + row["download_bytes"]
        state = "已停用 " if not row["enabled"] else ""
        return (
            f"📊 {role} {row['username']} {state}已用{fmt_traffic(used)} "
            f"共享可用{fmt_traffic(server_remaining)} 月上限{fmt_traffic(server_quota)}"
        )
    return f"📊 {role} {usage_status(row, compact=True)}"


def subscription_summary_proxy_name(
    row: sqlite3.Row, everyone: list[sqlite3.Row], server_quota: int
) -> str:
    totals = server_usage(everyone, server_quota)
    if row["is_admin"]:
        return (
            f"📊 月流量总计 已用{fmt_traffic(totals['used_bytes'])} "
            f"可用{fmt_traffic(totals['remaining_bytes'])} 上限{fmt_traffic(totals['total_bytes'])}"
        )
    return usage_proxy_name(row, server_quota, totals["remaining_bytes"])


def add_usage_proxy_group(
    config: str, row: sqlite3.Row, everyone: list[sqlite3.Row], server_quota: int
) -> str:
    """Insert one fixed usage group backed only by local direct display items."""
    totals = server_usage(everyone, server_quota)
    if row["is_admin"]:
        names = [subscription_summary_proxy_name(row, everyone, server_quota)]
        names.extend(
            usage_proxy_name(item, server_quota, totals["remaining_bytes"])
            for item in everyone
        )
    else:
        names = [subscription_summary_proxy_name(row, everyone, server_quota)]
    display_proxies = "".join(
        f"  - name: {yaml_quote(name)}\n"
        "    type: direct\n"
        "    udp: true\n"
        for name in names
    )
    group = (
        f"  - name: {yaml_quote('📊 整体流量检测')}\n"
        "    type: select\n"
        "    proxies:\n"
        + "".join(f"      - {yaml_quote(name)}\n" for name in names)
    )
    updated, proxies_count = re.subn(
        r"(?m)^proxies:[ \t]*$", f"proxies:\n{display_proxies}", config, count=1
    )
    if proxies_count != 1:
        raise ManagerError("订阅模板缺少 proxies，无法加入流量信息展示项。")
    updated, groups_count = re.subn(
        r"(?m)^proxy-groups:[ \t]*$", f"proxy-groups:\n{group}", updated, count=1
    )
    if groups_count != 1:
        raise ManagerError("订阅模板缺少 proxy-groups，无法加入流量信息代理组。")
    return updated


def render_subscriptions(conn: sqlite3.Connection) -> None:
    template_path = SUBSCRIBE_DIR / "clash-campus-free"
    if not template_path.exists():
        raise ManagerError("未找到 clash-campus-free 模板，请先启用订阅。")
    ensure_tuic_ports(conn)
    template = template_path.read_text(encoding="utf-8")
    base_url = subscription_base_url()
    everyone = all_users(conn)
    monthly_quota = server_monthly_quota(conn)
    USERS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(USERS_DIR, 0o700)
    valid_tokens = {row["token"] for row in everyone}

    for entry in USERS_DIR.iterdir():
        if entry.is_dir() and TOKEN_RE.fullmatch(entry.name) and entry.name not in valid_tokens:
            shutil.rmtree(entry)

    for row in everyone:
        user_dir = USERS_DIR / row["token"]
        user_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(user_dir, 0o700)
        provider_url = f"{base_url}/user/{row['token']}/proxies"
        config = re.sub(
            r"(?m)^(\s*url:\s*)\S+/proxies\s*$",
            lambda match: f"{match.group(1)}{provider_url}",
            template,
        )
        config = re.sub(r"(?m)^(\s*interval:)\s*3600\s*$", r"\1 300", config)
        config = add_usage_proxy_group(config, row, everyone, monthly_quota)
        proxies = "proxies:\n" + "\n".join(user_proxy_lines(row, everyone)) + "\n"
        atomic_write(user_dir / "clash-campus-free", config)
        atomic_write(user_dir / "proxies", proxies)


def render_inbounds(conn: sqlite3.Connection) -> None:
    _, base = find_base_hy2_config()
    tuic_base_result = find_base_tuic_config()
    tuic_base = tuic_base_result[1] if tuic_base_result is not None else None
    expected: set[Path] = set()
    for row in active_users(conn):
        inbound = copy.deepcopy(base)
        inbound["tag"] = f"sb-user-{row['id']}-{row['username']}"
        # The base inbound is kept on loopback as an internal template in
        # strict mode.  Managed users must explicitly listen on the public
        # dual-stack address; omitting `listen` makes sing-box use loopback.
        inbound["listen"] = "::"
        inbound["listen_port"] = row["port"]
        inbound["users"] = [{"name": row["username"], "password": row["password"]}]
        inbound.pop("realm", None)
        target = CONF_DIR / f"30_sbuser_{row['id']}_hysteria2_inbounds.json"
        expected.add(target)
        atomic_write(target, json.dumps({"inbounds": [inbound]}, ensure_ascii=False, indent=2) + "\n")
        if tuic_base is not None:
            tuic_inbound = copy.deepcopy(tuic_base)
            tuic_inbound["tag"] = f"sb-user-tuic-{row['id']}-{row['username']}"
            tuic_inbound["listen"] = "::"
            tuic_inbound["listen_port"] = row["tuic_port"]
            tuic_inbound["users"] = [{
                "name": row["username"],
                "uuid": tuic_uuid(row),
                "password": row["password"],
            }]
            tuic_target = CONF_DIR / f"31_sbuser_{row['id']}_tuic_inbounds.json"
            expected.add(tuic_target)
            atomic_write(
                tuic_target,
                json.dumps({"inbounds": [tuic_inbound]}, ensure_ascii=False, indent=2) + "\n",
            )
    for pattern in MANAGED_CONF_GLOBS:
        for path in CONF_DIR.glob(pattern):
            if path not in expected:
                path.unlink(missing_ok=True)


def lock_base_inbound(protocol: str) -> None:
    """Make an original protocol inbound an internal-only template.

    This invalidates cached legacy public nodes: user-specific inbounds are
    the only managed protocol endpoints reachable from the Internet.
    """
    if protocol == "hysteria2":
        path, inbound = find_base_hy2_config()
    else:
        result = find_base_tuic_config()
        if result is None:
            return
        path, inbound = result
    if inbound.get("listen") == "127.0.0.1":
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    for candidate in data.get("inbounds", []):
        if candidate.get("type") == protocol and candidate.get("tag") == inbound.get("tag"):
            candidate["listen"] = "127.0.0.1"
            atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            return
    raise ManagerError(f"无法锁定基础 {protocol} 入站：{path}")


def lock_base_hy2_inbound() -> None:
    lock_base_inbound("hysteria2")


def lock_base_tuic_inbound() -> None:
    lock_base_inbound("tuic")


def is_port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
        try:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            sock.bind(("::", port))
            return True
        except OSError:
            return False


def allocate_port(conn: sqlite3.Connection) -> int:
    used = {
        value
        for row in conn.execute("SELECT port,tuic_port FROM users")
        for value in row
        if value
    }
    for port in range(PORT_MIN, PORT_MAX + 1):
        if port not in used and is_port_available(port):
            return port
    raise ManagerError(f"{PORT_MIN}-{PORT_MAX} 范围内没有可用 UDP 端口。")


def allocate_tuic_port(conn: sqlite3.Connection) -> int:
    used = {
        value
        for row in conn.execute("SELECT port,tuic_port FROM users")
        for value in row
        if value
    }
    for port in range(TUIC_PORT_MIN, TUIC_PORT_MAX + 1):
        if port not in used and is_port_available(port):
            return port
    raise ManagerError(f"{TUIC_PORT_MIN}-{TUIC_PORT_MAX} 范围内没有可用 TUIC UDP 端口。")


def ensure_tuic_ports(conn: sqlite3.Connection) -> bool:
    """Allocate TUIC ports lazily so existing Hysteria2-only databases migrate safely."""
    if find_base_tuic_config() is None:
        return False
    changed = False
    for row in conn.execute("SELECT * FROM users WHERE tuic_port=0 ORDER BY id").fetchall():
        conn.execute(
            "UPDATE users SET tuic_port=?,updated_at=? WHERE id=?",
            (allocate_tuic_port(conn), now_iso(), row["id"]),
        )
        changed = True
    if changed:
        conn.commit()
    return True


def user_ports(row: sqlite3.Row, *, include_stale_tuic: bool = False) -> list[int]:
    ports = [row["port"]]
    if row["tuic_port"] and (include_stale_tuic or find_base_tuic_config() is not None):
        ports.append(row["tuic_port"])
    return ports


def firewall_backend() -> str:
    if command_exists("ufw"):
        result = run(["ufw", "status"], check=False, capture=True)
        if re.search(r"^Status:\s+active", result.stdout, re.MULTILINE | re.IGNORECASE):
            return "ufw"
    if command_exists("firewall-cmd"):
        result = run(["firewall-cmd", "--state"], check=False, capture=True)
        if result.returncode == 0:
            return "firewalld"
    return "iptables"


def firewall_open(port: int) -> None:
    if DRY_RUN:
        return
    backend = firewall_backend()
    if backend == "ufw":
        run(["ufw", "allow", f"{port}/udp", "comment", f"Sing-box multi-user {port}"], check=False)
    elif backend == "firewalld":
        run(["firewall-cmd", "--zone=public", f"--add-port={port}/udp", "--permanent"], check=False)
        run(["firewall-cmd", "--reload"], check=False)
    else:
        for tool in ("iptables", "ip6tables"):
            if not command_exists(tool):
                continue
            comment = f"Sing-box multi-user {port}"
            rule = ["INPUT", "-p", "udp", "--dport", str(port), "-m", "comment", "--comment", comment, "-j", "ACCEPT"]
            if run([tool, "-C", *rule], check=False).returncode != 0:
                run([tool, "-A", *rule], check=False)


def firewall_close(port: int) -> None:
    if DRY_RUN:
        return
    backend = firewall_backend()
    if backend == "ufw":
        run(["ufw", "--force", "delete", "allow", f"{port}/udp"], check=False)
    elif backend == "firewalld":
        run(["firewall-cmd", "--zone=public", f"--remove-port={port}/udp", "--permanent"], check=False)
        run(["firewall-cmd", "--reload"], check=False)
    else:
        for tool in ("iptables", "ip6tables"):
            if not command_exists(tool):
                continue
            comment = f"Sing-box multi-user {port}"
            rule = ["INPUT", "-p", "udp", "--dport", str(port), "-m", "comment", "--comment", comment, "-j", "ACCEPT"]
            while run([tool, "-C", *rule], check=False).returncode == 0:
                run([tool, "-D", *rule], check=False)


def ensure_chain(tool: str, chain: str, hook: str) -> None:
    if not command_exists(tool):
        return
    if run([tool, "-nL", chain], check=False).returncode != 0:
        run([tool, "-N", chain])
    if run([tool, "-C", hook, "-j", chain], check=False).returncode != 0:
        run([tool, "-I", hook, "1", "-j", chain])
    run([tool, "-F", chain])


def sync_counter_rules(conn: sqlite3.Connection) -> None:
    users = active_users(conn)
    for tool in ("iptables", "ip6tables"):
        if not command_exists(tool):
            continue
        ensure_chain(tool, COUNTER_IN, "INPUT")
        ensure_chain(tool, COUNTER_OUT, "OUTPUT")
        for row in users:
            for port in user_ports(row):
                run([
                    tool, "-A", COUNTER_IN, "-p", "udp", "--dport", str(port),
                    "-m", "comment", "--comment", f"{COUNTER_PREFIX}:{row['id']}:up", "-j", "RETURN",
                ])
                run([
                    tool, "-A", COUNTER_OUT, "-p", "udp", "--sport", str(port),
                    "-m", "comment", "--comment", f"{COUNTER_PREFIX}:{row['id']}:down", "-j", "RETURN",
                ])
    conn.execute("UPDATE users SET last_upload_counter=0, last_download_counter=0 WHERE enabled=1")
    conn.commit()


def remove_counter_rules() -> None:
    for tool in ("iptables", "ip6tables"):
        if not command_exists(tool):
            continue
        for hook, chain in (("INPUT", COUNTER_IN), ("OUTPUT", COUNTER_OUT)):
            while run([tool, "-C", hook, "-j", chain], check=False).returncode == 0:
                run([tool, "-D", hook, "-j", chain], check=False)
            run([tool, "-F", chain], check=False)
            run([tool, "-X", chain], check=False)


def read_counters() -> tuple[dict[int, dict[str, int]], set[tuple[int, str]]]:
    totals: dict[int, dict[str, int]] = {}
    per_stack: dict[int, dict[str, int]] = {}
    seen: set[tuple[int, str]] = set()
    pattern = re.compile(r"^\[[0-9]+:([0-9]+)\].*--comment\s+\"?SBU:([0-9]+):(up|down)\"?")
    for tool, stack_key in (("iptables-save", "v4"), ("ip6tables-save", "v6")):
        if not command_exists(tool):
            continue
        result = run([tool, "-c", "-t", "filter"], check=False, capture=True)
        for line in result.stdout.splitlines():
            match = pattern.search(line)
            if not match:
                continue
            count, user_id, direction = int(match.group(1)), int(match.group(2)), match.group(3)
            totals.setdefault(user_id, {"up": 0, "down": 0})[direction] += count
            per_stack.setdefault(user_id, {"v4": 0, "v6": 0})[stack_key] += count
            seen.add((user_id, direction))

    now_mono = time.monotonic()
    for user_id, cur in per_stack.items():
        prev = _stack_prev.get(user_id)
        if prev is not None:
            v4_inc = cur["v4"] > prev["v4"]
            v6_inc = cur["v6"] > prev["v6"]
            if v4_inc or v6_inc:
                act = _stack_activity.setdefault(user_id, {"v4_ts": 0.0, "v6_ts": 0.0, "last": ""})
                if v4_inc:
                    act["v4_ts"] = now_mono
                if v6_inc:
                    act["v6_ts"] = now_mono
                v4_recent = (now_mono - float(act["v4_ts"])) <= 60.0
                v6_recent = (now_mono - float(act["v6_ts"])) <= 60.0
                if v4_recent and v6_recent:
                    act["last"] = "dual"
                elif v6_recent:
                    act["last"] = "ipv6"
                elif v4_recent:
                    act["last"] = "ipv4"
        _stack_prev[user_id] = cur
    return totals, seen


def get_user_net_stack(user_id: int) -> tuple[str, str]:
    act = _stack_activity.get(user_id)
    if not act:
        return "idle", ""
    now_mono = time.monotonic()
    v4_recent = float(act.get("v4_ts", 0.0)) > 0 and (now_mono - float(act["v4_ts"])) <= 60.0
    v6_recent = float(act.get("v6_ts", 0.0)) > 0 and (now_mono - float(act["v6_ts"])) <= 60.0
    last = str(act.get("last") or "")
    if v4_recent and v6_recent:
        return "dual", "dual"
    if v6_recent:
        return "ipv6", "ipv6"
    if v4_recent:
        return "ipv4", "ipv4"
    return "idle", last


def today_bj_str() -> str:
    tz_bj = dt.timezone(dt.timedelta(hours=8))
    return dt.datetime.now(tz_bj).strftime("%Y-%m-%d")


def record_daily_traffic(conn: sqlite3.Connection, username: str, delta_up: int, delta_down: int) -> None:
    if delta_up <= 0 and delta_down <= 0:
        return
    day = today_bj_str()
    conn.execute(
        """INSERT INTO daily_traffic (day, username, upload_bytes, download_bytes)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(day, username) DO UPDATE SET
             upload_bytes = upload_bytes + excluded.upload_bytes,
             download_bytes = download_bytes + excluded.download_bytes""",
        (day, username, delta_up, delta_down),
    )


def build_daily_traffic_payload(conn: sqlite3.Connection, usernames: list[str]) -> dict[str, object]:
    tz_bj = dt.timezone(dt.timedelta(hours=8))
    today = dt.datetime.now(tz_bj).date()
    days = [(today - dt.timedelta(days=offset)).strftime("%Y-%m-%d") for offset in range(29, -1, -1)]
    cutoff = (today - dt.timedelta(days=40)).strftime("%Y-%m-%d")
    conn.execute("DELETE FROM daily_traffic WHERE day < ?", (cutoff,))
    rows = conn.execute(
        "SELECT day, username, upload_bytes, download_bytes FROM daily_traffic WHERE day >= ?",
        (days[0],),
    ).fetchall()
    by_user_map: dict[str, dict[str, tuple[int, int]]] = {u: {} for u in usernames}
    all_map: dict[str, list[int]] = {d: [0, 0] for d in days}
    for r in rows:
        d, uname = r["day"], r["username"]
        up, down = int(r["upload_bytes"]), int(r["download_bytes"])
        if d in all_map:
            all_map[d][0] += up
            all_map[d][1] += down
        if uname in by_user_map:
            by_user_map[uname][d] = (up, down)

    def _series(src: dict[str, tuple[int, int]] | dict[str, list[int]]) -> list[dict[str, int]]:
        out = []
        for d in days:
            pair = src.get(d, (0, 0))
            up, down = int(pair[0]), int(pair[1])
            out.append({"up": up, "down": down, "total": up + down})
        return out

    return {
        "days": days,
        "labels": [d[5:] for d in days],
        "all": _series(all_map),
        "by_user": {u: _series(by_user_map[u]) for u in usernames},
    }


def read_system_health() -> dict[str, object]:
    global _cpu_sample
    cpu_pct = 0.0
    try:
        parts = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0].split()[1:]
        vals = [int(x) for x in parts[:8]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        if _cpu_sample is not None:
            dt_total = total - _cpu_sample[0]
            dt_idle = idle - _cpu_sample[1]
            if dt_total > 0:
                cpu_pct = round(max(0.0, min(100.0, (1.0 - dt_idle / dt_total) * 100.0)), 1)
        _cpu_sample = (total, idle)
    except Exception:
        pass

    mem_total = mem_avail = swap_total = swap_free = 0
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                mem_total = int(line.split()[1]) * 1024
            elif line.startswith("MemAvailable:"):
                mem_avail = int(line.split()[1]) * 1024
            elif line.startswith("SwapTotal:"):
                swap_total = int(line.split()[1]) * 1024
            elif line.startswith("SwapFree:"):
                swap_free = int(line.split()[1]) * 1024
    except Exception:
        pass
    mem_used = max(0, mem_total - mem_avail)
    mem_pct = round((mem_used / mem_total) * 100.0, 1) if mem_total else 0.0

    disk_total = disk_used = 0
    disk_pct = 0.0
    try:
        du = shutil.disk_usage("/etc" if Path("/etc").exists() else "/")
        disk_total, disk_used = du.total, du.used
        disk_pct = round((disk_used / disk_total) * 100.0, 1) if disk_total else 0.0
    except Exception:
        pass

    sb_active = False
    sb_uptime_sec = 0
    try:
        if command_exists("systemctl"):
            res = run(
                ["systemctl", "show", "sing-box", "-p", "ActiveState", "-p", "ActiveEnterTimestampMonotonic"],
                check=False,
                capture=True,
            )
            kv = {}
            for ln in res.stdout.splitlines():
                if "=" in ln:
                    k, v = ln.split("=", 1)
                    kv[k.strip()] = v.strip()
            sb_active = kv.get("ActiveState") == "active"
            enter_us = int(kv.get("ActiveEnterTimestampMonotonic") or "0")
            if sb_active and enter_us > 0:
                sb_uptime_sec = max(0, int(time.monotonic() - enter_us / 1_000_000.0))
    except Exception:
        pass

    return {
        "cpu_percent": cpu_pct,
        "mem_total_bytes": mem_total,
        "mem_used_bytes": mem_used,
        "mem_percent": mem_pct,
        "swap_total_bytes": swap_total,
        "swap_used_bytes": max(0, swap_total - swap_free),
        "disk_total_bytes": disk_total,
        "disk_used_bytes": disk_used,
        "disk_percent": disk_pct,
        "sing_box_active": sb_active,
        "sing_box_uptime_seconds": sb_uptime_sec,
    }


def rollover_monthly_usage(conn: sqlite3.Connection) -> bool:
    """Reset monthly usage once when the UTC calendar month changes."""
    current = current_traffic_month()
    row = conn.execute("SELECT value FROM meta WHERE key=?", (TRAFFIC_MONTH_META_KEY,)).fetchone()
    previous = row["value"] if row is not None else current
    if previous == current:
        return False
    conn.execute(
        """UPDATE users SET upload_bytes=0,download_bytes=0,
           last_upload_counter=0,last_download_counter=0,updated_at=?""",
        (now_iso(),),
    )
    conn.execute(
        "INSERT INTO meta(key,value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (TRAFFIC_MONTH_META_KEY, current),
    )
    conn.commit()
    sync_counter_rules(conn)
    return True


def collect_usage(conn: sqlite3.Connection, *, render: bool = True) -> None:
    rollover_monthly_usage(conn)
    counters, seen = read_counters()
    users = active_users(conn)
    for row in users:
        current = counters.get(row["id"], {"up": 0, "down": 0})
        old_up = row["last_upload_counter"]
        old_down = row["last_download_counter"]
        delta_up = current["up"] - old_up if current["up"] >= old_up else current["up"]
        delta_down = current["down"] - old_down if current["down"] >= old_down else current["down"]
        conn.execute(
            """UPDATE users SET upload_bytes=upload_bytes+?, download_bytes=download_bytes+?,
               last_upload_counter=?, last_download_counter=?, updated_at=? WHERE id=?""",
            (delta_up, delta_down, current["up"], current["down"], now_iso(), row["id"]),
        )
        record_daily_traffic(conn, row["username"], delta_up, delta_down)
    conn.commit()
    expected = {(row["id"], direction) for row in users for direction in ("up", "down")}
    if not expected.issubset(seen):
        for row in users:
            for port in user_ports(row):
                firewall_open(port)
        sync_counter_rules(conn)
    if render and all_users(conn):
        render_subscriptions(conn)


def validate_and_reload() -> None:
    if DRY_RUN:
        return
    result = run([str(SING_BOX), "check", "-C", str(CONF_DIR)], check=False, capture=True)
    if result.returncode != 0:
        raise ManagerError(f"sing-box 配置检查失败：\n{result.stderr.strip()}")
    if command_exists("systemctl"):
        result = run(["systemctl", "reload", "sing-box"], check=False)
        if result.returncode != 0:
            run(["systemctl", "restart", "sing-box"])
    else:
        result = run(["rc-service", "sing-box", "reload"], check=False)
        if result.returncode != 0:
            run(["rc-service", "sing-box", "restart"])


def apply_runtime(conn: sqlite3.Connection, removed_ports: list[int] | None = None) -> None:
    ensure_tuic_ports(conn)
    render_inbounds(conn)
    render_subscriptions(conn)
    validate_and_reload()
    for port in removed_ports or []:
        firewall_close(port)
    for row in active_users(conn):
        for port in user_ports(row):
            firewall_open(port)
    sync_counter_rules(conn)


def get_user(conn: sqlite3.Connection, username: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if row is None:
        raise ManagerError(f"用户不存在：{username}")
    return row


def user_link(row: sqlite3.Row) -> str:
    return f"{subscription_base_url()}/user/{row['token']}/clash-campus-free"


def admin_page_link(row: sqlite3.Row) -> str:
    return f"{subscription_base_url()}/user/{row['token']}/page"


def cmd_init(conn: sqlite3.Connection, _args: argparse.Namespace) -> None:
    find_base_hy2_config()
    base_proxy_lines()
    subscription_base_url()
    ensure_tuic_ports(conn)
    lock_base_hy2_inbound()
    lock_base_tuic_inbound()
    if not DRY_RUN and not command_exists("iptables-save"):
        raise ManagerError("未找到 iptables-save，无法进行按用户流量统计。")
    USERS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(USERS_DIR, 0o700)
    if all_users(conn):
        render_inbounds(conn)
        render_subscriptions(conn)
    for row in active_users(conn):
        for port in user_ports(row):
            firewall_open(port)
    sync_counter_rules(conn)
    validate_and_reload()
    print(f"多用户数据库已就绪：{DB_PATH}")


def cmd_add(conn: sqlite3.Connection, args: argparse.Namespace) -> None:
    if not USERNAME_RE.fullmatch(args.username):
        raise ManagerError("用户名只能包含字母、数字、下划线和连字符，长度 1-32。")
    collect_usage(conn)
    is_admin = 1 if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0 else 0
    stamp = now_iso()
    try:
        conn.execute(
            """INSERT INTO users
               (username,is_admin,token,password,port,quota_bytes,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                args.username,
                is_admin,
                secrets.token_hex(32),
                secrets.token_hex(32),
                allocate_port(conn),
                parse_quota_gb(args.quota_gb),
                stamp,
                stamp,
            ),
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        raise ManagerError(f"用户已存在或随机凭据发生冲突：{args.username}") from exc
    apply_runtime(conn)
    row = get_user(conn, args.username)
    print(f"用户：{row['username']} ({'管理员' if row['is_admin'] else '普通用户'})")
    print(f"Hysteria2 端口：{row['port']}/udp")
    if row["tuic_port"]:
        print(f"TUIC 端口：{row['tuic_port']}/udp")
        print(f"TUIC UUID：{tuic_uuid(row)}")
    print(f"协议密码：{row['password']}")
    print(f"额度：{'不限量' if row['quota_bytes'] == 0 else fmt_gb(row['quota_bytes'])}")
    print(f"订阅：{user_link(row)}")
    if row["is_admin"]:
        base_admin = f"{subscription_base_url()}/user/{row['token']}"
        print(f"管理网页：{base_admin}/page")
        print(f"订阅节点台：{base_admin}/hub")
        print(f"规则控制台：{base_admin}/rules")
        print(f"聚合订阅台：{base_admin}/profiles")


def print_user(row: sqlite3.Row, *, include_secret: bool = False) -> None:
    used = row["upload_bytes"] + row["download_bytes"]
    quota = "不限量" if row["quota_bytes"] == 0 else fmt_gb(row["quota_bytes"])
    remaining = "不限量" if row["quota_bytes"] == 0 else fmt_gb(max(row["quota_bytes"] - used, 0))
    state = "启用"
    if not row["enabled"]:
        state = "停用"
    elif row["quota_bytes"] and used >= row["quota_bytes"]:
        state = "已超额（仅提示）"
    protocol_ports = f"Hysteria2 {row['port']}"
    if row["tuic_port"] and find_base_tuic_config() is not None:
        protocol_ports += f" / TUIC {row['tuic_port']}"
    print(
        f"{row['id']:>3}  {row['username']:<16}  {'管理员' if row['is_admin'] else '用户':<4}  "
        f"{state:<12}  端口 {protocol_ports}  上传 {fmt_gb(row['upload_bytes'])}  "
        f"下载 {fmt_gb(row['download_bytes'])}  已用 {fmt_gb(used)}  可用 {remaining}  限额 {quota}"
    )
    if include_secret:
        print(f"     协议密码：{row['password']}")
        if row["tuic_port"] and find_base_tuic_config() is not None:
            print(f"     TUIC UUID：{tuic_uuid(row)}")
        print(f"     订阅：{user_link(row)}")
        if row["is_admin"]:
            print(f"     管理网页：{admin_page_link(row)}")


def cmd_list(conn: sqlite3.Connection, _args: argparse.Namespace) -> None:
    collect_usage(conn)
    rows = all_users(conn)
    if not rows:
        print("还没有用户。第一个创建的用户将成为管理员。")
        return
    for row in rows:
        print_user(row)
    total_up = sum(row["upload_bytes"] for row in rows)
    total_down = sum(row["download_bytes"] for row in rows)
    print(f"总计：用户 {len(rows)}，上传 {fmt_gb(total_up)}，下载 {fmt_gb(total_down)}，已用 {fmt_gb(total_up + total_down)}")


def cmd_show(conn: sqlite3.Connection, args: argparse.Namespace) -> None:
    collect_usage(conn)
    print_user(get_user(conn, args.username), include_secret=True)


def cmd_quota(conn: sqlite3.Connection, args: argparse.Namespace) -> None:
    collect_usage(conn)
    row = get_user(conn, args.username)
    conn.execute("UPDATE users SET quota_bytes=?,updated_at=? WHERE id=?", (parse_quota_gb(args.quota_gb), now_iso(), row["id"]))
    conn.commit()
    render_subscriptions(conn)
    print_user(get_user(conn, args.username))


def cmd_reset(conn: sqlite3.Connection, args: argparse.Namespace) -> None:
    collect_usage(conn, render=False)
    row = get_user(conn, args.username)
    conn.execute(
        """UPDATE users SET upload_bytes=0,download_bytes=0,
           last_upload_counter=0,last_download_counter=0,updated_at=? WHERE id=?""",
        (now_iso(), row["id"]),
    )
    conn.commit()
    sync_counter_rules(conn)
    render_subscriptions(conn)
    print(f"已清零用户 {args.username} 的上传和下载累计流量。")


def cmd_toggle(conn: sqlite3.Connection, args: argparse.Namespace, enabled: bool) -> None:
    collect_usage(conn, render=False)
    row = get_user(conn, args.username)
    conn.execute("UPDATE users SET enabled=?,updated_at=? WHERE id=?", (1 if enabled else 0, now_iso(), row["id"]))
    conn.commit()
    apply_runtime(conn, removed_ports=None if enabled else user_ports(row, include_stale_tuic=True))
    print(f"用户 {args.username} 已{'启用' if enabled else '停用'}。")


def cmd_delete(conn: sqlite3.Connection, args: argparse.Namespace) -> None:
    if not args.yes:
        raise ManagerError("删除用户会使其凭据和订阅失效；请追加 --yes 确认。")
    collect_usage(conn, render=False)
    row = get_user(conn, args.username)
    if row["is_admin"]:
        successor = conn.execute("SELECT id FROM users WHERE id<>? ORDER BY id LIMIT 1", (row["id"],)).fetchone()
        if successor is not None:
            conn.execute("UPDATE users SET is_admin=1,updated_at=? WHERE id=?", (now_iso(), successor["id"]))
    conn.execute("DELETE FROM users WHERE id=?", (row["id"],))
    conn.commit()
    apply_runtime(conn, removed_ports=user_ports(row, include_stale_tuic=True))
    print(f"用户 {args.username} 已删除。")


def cmd_rotate(conn: sqlite3.Connection, args: argparse.Namespace, field: str) -> None:
    collect_usage(conn, render=False)
    row = get_user(conn, args.username)
    value = secrets.token_hex(32)
    conn.execute(f"UPDATE users SET {field}=?,updated_at=? WHERE id=?", (value, now_iso(), row["id"]))
    conn.commit()
    if field == "password":
        apply_runtime(conn)
        print(f"用户 {args.username} 的 Hysteria2/TUIC 密码已轮换，旧节点立即失效。")
    else:
        render_subscriptions(conn)
        print(f"用户 {args.username} 的订阅令牌已轮换，旧订阅 URL 立即失效。")
    print_user(get_user(conn, args.username), include_secret=True)


def cmd_collect(conn: sqlite3.Connection, _args: argparse.Namespace) -> None:
    collect_usage(conn)


def cmd_render(conn: sqlite3.Connection, _args: argparse.Namespace) -> None:
    collect_usage(conn, render=False)
    apply_runtime(conn)
    print("用户配置、订阅、端口和计数规则已重新生成。")


def cmd_cleanup(conn: sqlite3.Connection, _args: argparse.Namespace) -> None:
    collect_usage(conn, render=False)
    for row in all_users(conn):
        for port in user_ports(row, include_stale_tuic=True):
            firewall_close(port)
    remove_counter_rules()


def measure_speeds(
    rows: list[sqlite3.Row], now: float | None = None
) -> tuple[int | None, dict[int, int | None]]:
    """Bytes per second of upload plus download since the previous sample."""
    global _speed_sample
    moment = time.monotonic() if now is None else now
    current = {
        int(row["id"]): int(row["upload_bytes"]) + int(row["download_bytes"]) for row in rows
    }
    per_user: dict[int, int | None] = {user_id: None for user_id in current}
    total: int | None = None
    if _speed_sample is not None:
        previous_at, previous = _speed_sample
        elapsed = moment - previous_at
        common = [user_id for user_id in current if user_id in previous]
        if elapsed >= 0.2 and common:
            deltas = [max(0, current[user_id] - previous[user_id]) for user_id in common]
            total = int(sum(deltas) / elapsed)
            for user_id, delta in zip(common, deltas):
                per_user[user_id] = int(delta / elapsed)
    _speed_sample = (moment, current)
    return total, per_user


def web_user_payload(
    row: sqlite3.Row,
    everyone: list[sqlite3.Row],
    monthly_quota: int,
    speed_bps: int | None = None,
) -> dict[str, object]:
    used = row["upload_bytes"] + row["download_bytes"]
    quota = row["quota_bytes"]
    display = subscription_usage(row, everyone, monthly_quota)
    net_stack, last_net_stack = get_user_net_stack(int(row["id"]))
    return {
        "username": row["username"],
        "is_admin": bool(row["is_admin"]),
        "enabled": bool(row["enabled"]),
        "hysteria2_port": row["port"],
        "tuic_port": row["tuic_port"],
        "upload_bytes": row["upload_bytes"],
        "download_bytes": row["download_bytes"],
        "used_bytes": used,
        "quota_bytes": quota,
        "remaining_bytes": max(quota - used, 0) if quota else 0,
        "quota_gb": round(quota / GIB, 6),
        "display_used_bytes": display["used_bytes"],
        "display_total_bytes": display["total_bytes"],
        "display_remaining_bytes": display["remaining_bytes"],
        "uses_server_quota": display["uses_server_quota"],
        "speed_bps": speed_bps,
        "net_stack": net_stack,
        "last_net_stack": last_net_stack,
        "subscription": user_link(row),
    }


def web_users_payload(conn: sqlite3.Connection, admin: sqlite3.Row) -> dict[str, object]:
    # The page polls once a second. Keep counters current without rewriting
    # every subscription file; the collect timer still renders those.
    collect_usage(conn, render=False)
    rows = all_users(conn)
    total_speed, speeds = measure_speeds(rows)
    monthly_quota = server_monthly_quota(conn)
    total_up = sum(row["upload_bytes"] for row in rows)
    total_down = sum(row["download_bytes"] for row in rows)
    total_used = total_up + total_down
    now_utc = dt.datetime.now(dt.timezone.utc)
    if now_utc.month == 12:
        next_month = dt.datetime(now_utc.year + 1, 1, 1, tzinfo=dt.timezone.utc)
    else:
        next_month = dt.datetime(now_utc.year, now_utc.month + 1, 1, tzinfo=dt.timezone.utc)
    days_until_reset = max(1, (next_month.date() - now_utc.date()).days)
    return {
        "admin": admin["username"],
        "refreshed_at": now_iso(),
        "traffic_month": current_traffic_month(),
        "days_until_reset": days_until_reset,
        "server_monthly_quota_bytes": monthly_quota,
        "server_monthly_quota_tb": round(monthly_quota / TIB, 6),
        "server_monthly_remaining_bytes": max(monthly_quota - total_used, 0),
        "daily_traffic": build_daily_traffic_payload(conn, [r["username"] for r in rows]),
        "totals": {
            "user_count": len(rows),
            "upload_bytes": total_up,
            "download_bytes": total_down,
            "used_bytes": total_used,
            "speed_bps": total_speed,
        },
        "users": [
            web_user_payload(row, rows, monthly_quota, speeds.get(int(row["id"])))
            for row in rows
        ],
    }


def hash_web_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_web_password(password: str, stored: str) -> bool:
    parts = stored.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    if iterations < 10_000:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def validate_web_credentials(username: object, password: object) -> tuple[str, str]:
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username.strip()):
        raise WebRequestError(400, "管理员账号只能包含字母、数字、下划线和连字符，长度 1-32。")
    if not isinstance(password, str) or not (ADMIN_PASSWORD_MIN_LEN <= len(password) <= ADMIN_PASSWORD_MAX_LEN):
        raise WebRequestError(
            400,
            f"管理员密码长度需在 {ADMIN_PASSWORD_MIN_LEN}-{ADMIN_PASSWORD_MAX_LEN} 个字符之间。",
        )
    return username.strip(), password


def get_web_admin_credentials(conn: sqlite3.Connection) -> tuple[str, str] | None:
    user_row = conn.execute(
        "SELECT value FROM meta WHERE key=?", (ADMIN_WEB_USER_META_KEY,)
    ).fetchone()
    pass_row = conn.execute(
        "SELECT value FROM meta WHERE key=?", (ADMIN_WEB_PASS_META_KEY,)
    ).fetchone()
    if user_row is None or pass_row is None or not user_row["value"] or not pass_row["value"]:
        return None
    return str(user_row["value"]), str(pass_row["value"])


def set_web_admin_credentials(conn: sqlite3.Connection, username: str, password: str) -> None:
    password_hash = hash_web_password(password)
    conn.execute(
        "INSERT INTO meta(key,value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (ADMIN_WEB_USER_META_KEY, username),
    )
    conn.execute(
        "INSERT INTO meta(key,value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (ADMIN_WEB_PASS_META_KEY, password_hash),
    )
    conn.commit()


def clear_web_admin_credentials(conn: sqlite3.Connection) -> None:
    conn.execute(
        "DELETE FROM meta WHERE key IN (?,?)",
        (ADMIN_WEB_USER_META_KEY, ADMIN_WEB_PASS_META_KEY),
    )
    conn.execute("DELETE FROM web_sessions")
    conn.commit()


def create_web_session(conn: sqlite3.Connection, admin_token: str, username: str) -> str:
    now = int(time.time())
    conn.execute("DELETE FROM web_sessions WHERE expires_at <= ?", (now,))
    session_id = secrets.token_hex(32)
    conn.execute(
        "INSERT INTO web_sessions(session_id, admin_token, username, created_at, expires_at) "
        "VALUES (?,?,?,?,?)",
        (session_id, admin_token, username, now, now + ADMIN_SESSION_TTL_SECONDS),
    )
    conn.commit()
    return session_id


def verify_web_session(
    conn: sqlite3.Connection, session_id: str, admin_token: str
) -> sqlite3.Row | None:
    if not session_id or not TOKEN_RE.fullmatch(session_id):
        return None
    now = int(time.time())
    row = conn.execute(
        "SELECT * FROM web_sessions WHERE session_id=? AND admin_token=? AND expires_at > ?",
        (session_id, admin_token, now),
    ).fetchone()
    if row is None:
        return None
    creds = get_web_admin_credentials(conn)
    if creds is None or not hmac.compare_digest(str(row["username"]), creds[0]):
        return None
    return row


def delete_web_session(conn: sqlite3.Connection, session_id: str) -> None:
    if session_id:
        conn.execute("DELETE FROM web_sessions WHERE session_id=?", (session_id,))
        conn.commit()


def delete_all_web_sessions(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM web_sessions")
    conn.commit()


def cmd_reset_web_password(conn: sqlite3.Connection, _args: argparse.Namespace) -> None:
    clear_web_admin_credentials(conn)
    print("已清除管理网页账号和密码，下次打开管理网页时将要求重新设置。")


def _load_sub_hub_module():
    import importlib.util

    for candidate in (WORK_DIR / "sub_hub.py", Path(__file__).resolve().parent / "sub_hub.py"):
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("sub_hub", candidate)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise WebRequestError(503, "订阅节点模块 sub_hub.py 尚未安装。")


def build_admin_builtin_group(conn: sqlite3.Connection, admin: sqlite3.Row, sub_hub_mod) -> dict[str, object]:
    proxies_path = USERS_DIR / admin["token"] / "proxies"
    nodes: list[dict[str, object]] = []
    last_error = ""
    updated_at = admin["updated_at"]
    if proxies_path.is_file():
        try:
            text = proxies_path.read_text(encoding="utf-8", errors="replace")
            nodes = sub_hub_mod.parse_subscription_content(text)
            updated_at = dt.datetime.fromtimestamp(
                proxies_path.stat().st_mtime, tz=dt.timezone.utc
            ).replace(microsecond=0).isoformat()
        except OSError as exc:
            last_error = str(exc)
    else:
        last_error = "未找到本机 admin 节点文件，请运行 sb-user render。"

    everyone = all_users(conn)
    monthly_quota = server_monthly_quota(conn)
    userinfo_raw = subscription_userinfo_header(admin, everyone, monthly_quota)
    local_url = f"{subscription_base_url()}/user/{admin['token']}/proxies"
    return {
        "id": 0,
        "builtin": True,
        "name": f"VPS-{admin['username']}（本机默认）",
        "url_masked": f"本机 VPS ({admin['username']})",
        "url": local_url,
        "nodes": nodes,
        "node_count": len(nodes),
        "userinfo": sub_hub_mod.parse_userinfo_header(userinfo_raw),
        "last_error": last_error,
        "updated_at": updated_at,
    }


def serialize_sub_source_row(row: sqlite3.Row, sub_hub_mod) -> dict[str, object]:
    try:
        nodes = json.loads(row["nodes_json"] or "[]")
        if not isinstance(nodes, list):
            nodes = []
    except json.JSONDecodeError:
        nodes = []
    return {
        "id": int(row["id"]),
        "builtin": False,
        "name": row["name"],
        "url_masked": sub_hub_mod.mask_sub_url(row["url"]),
        "url": row["url"],
        "nodes": nodes,
        "node_count": len(nodes),
        "userinfo": sub_hub_mod.parse_userinfo_header(row["userinfo"] or ""),
        "last_error": row["last_error"] or "",
        "updated_at": row["updated_at"] or row["created_at"],
    }


VALID_RULE_TYPES = {
    "DOMAIN",
    "DOMAIN-SUFFIX",
    "DOMAIN-KEYWORD",
    "PROCESS-NAME",
    "IP-CIDR",
    "IP-CIDR6",
}

DEFAULT_RULE_GROUPS = (
    (
        "fakeip-filter",
        "Fake-IP-Filter（DNS 过滤）",
        "dns_ruleset",
        "dns",
        0,
        "https://cdn.jsdelivr.net/gh/DustinWin/ruleset_geodata@mihomo-ruleset/fakeip-filter.mrs",
        "mrs",
        0,
        "DNS 层防 Fake-IP 冲突规则集（校园网认证、NTP、局域网、STUN 等返回真实 IP）",
    ),
    (
        "private-ip",
        "私有 / 内网 IP (private_ip)",
        "ruleset",
        "direct",
        10,
        "https://cdn.jsdelivr.net/gh/MetaCubeX/meta-rules-dat@meta/geo/geoip/private.mrs",
        "mrs",
        1,
        "局域网、NAS、本地回环及内网段（带 no-resolve，不触发域名 DNS）",
    ),
    (
        "direct-manual",
        "校内网站",
        "manual",
        "direct",
        20,
        "",
        "",
        0,
        "校内网站、校园网段与高优先级直连规则（默认包含 school.list，可继续添加规则订阅链接或手动规则）",
    ),
    (
        "reject-ads",
        "广告屏蔽 (reject)",
        "ruleset",
        "reject",
        30,
        "https://cdn.jsdelivr.net/gh/Loyalsoldier/clash-rules@release/reject.txt",
        "yaml",
        0,
        "Loyalsoldier 广告与追踪域名拦截规则集",
    ),
    (
        "direct-after-reject",
        "直接连接",
        "manual",
        "direct",
        35,
        "",
        "",
        0,
        "排在广告屏蔽之后的直接连接规则组（如通讯、网盘、银行、游戏本体等，支持添加规则订阅链接和手动规则）",
    ),
    (
        "specific-proxy",
        "必须走特定代理",
        "manual",
        "specific",
        40,
        "",
        "",
        0,
        "必须使用第三方订阅特定地区节点的规则（例如 x.com / Twitter 等，可继续新增更多特定代理组）",
    ),
    (
        "default-proxy",
        "必须走本机默认代理",
        "manual",
        "default_proxy",
        50,
        "",
        "",
        0,
        "除上述规则外必须走本机 VPS 默认代理的海外常用网站与 App",
    ),
    (
        "optional-proxy",
        "自定义可选代理",
        "manual",
        "optional",
        60,
        "",
        "",
        0,
        "可走代理也可直连的自定义规则（如 B 站、Steam 下载、夸克等按需切换）",
    ),
    (
        "cn-domain",
        "国内域名 (cn_domain)",
        "ruleset",
        "cn",
        70,
        "https://cdn.jsdelivr.net/gh/MetaCubeX/meta-rules-dat@meta/geo/geosite/cn.mrs",
        "mrs",
        0,
        "MetaCubeX 国内常见域名规则集",
    ),
    (
        "cn-ip",
        "国内 IP (cn_ip)",
        "ruleset",
        "cn",
        75,
        "https://cdn.jsdelivr.net/gh/MetaCubeX/meta-rules-dat@meta/geo/geoip/cn.mrs",
        "mrs",
        1,
        "MetaCubeX 国内 IP 段规则集（排在域名后并带 no-resolve）",
    ),
    (
        "match-foreign",
        "其余国外网站 (MATCH 兜底)",
        "match",
        "match",
        90,
        "",
        "",
        0,
        "不属于以上任何规则的其余国外网站与流量最终命中此处",
    ),
)


DEFAULT_GROUP_RULE_URLS = (
    (
        "direct-manual",
        "NEU 校内直连 (school.list)",
        "https://raw.githubusercontent.com/SkYFly2233/NEU-campus-free/main/rules/school.list",
        "text",
    ),
    (
        "direct-after-reject",
        "direct.list",
        "https://raw.githubusercontent.com/SkYFly2233/NEU-campus-free/main/rules/direct.list",
        "text",
    ),
    (
        "specific-proxy",
        "sub2.list",
        "https://raw.githubusercontent.com/SkYFly2233/NEU-campus-free/main/rules/sub2.list",
        "text",
    ),
    (
        "default-proxy",
        "sub1.list",
        "https://raw.githubusercontent.com/SkYFly2233/NEU-campus-free/main/rules/sub1.list",
        "text",
    ),
)


def normalize_rule_sub_url(raw_url: str) -> str:
    url = raw_url.strip()
    # Automatically convert GitHub blob URLs to raw.githubusercontent.com
    m = re.fullmatch(r"https?://github\.com/([^/]+)/([^/]+)/blob/(.+)", url)
    if m:
        return f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{m.group(3)}"
    return url


def infer_rule_url_format(url: str) -> str:
    path = urllib.parse.urlsplit(url).path.lower()
    if path.endswith(".mrs"):
        return "mrs"
    if path.endswith(".list") or path.endswith(".txt"):
        return "text"
    return "yaml"


def fetch_rule_url_items(url: str, timeout: float = 12.0) -> tuple[list[dict[str, str]], str]:
    """Fetch a remote .list / .yaml / .txt rule file and parse its rule entries."""
    import gzip
    import ssl
    import urllib.error
    import urllib.request

    fmt = infer_rule_url_format(url)
    if fmt == "mrs":
        return [], "二进制 .mrs 文件不支持直接明文展开，可改用同源 .list 链接查看"

    candidates = [url]
    if url.startswith("https://raw.githubusercontent.com/"):
        candidates.append("https://hub.glowp.xyz/" + url)
        candidates.append("https://proxy.vvvv.ee/" + url)

    ctx = ssl.create_default_context()
    last_err = ""
    text = ""
    for candidate in candidates:
        req = urllib.request.Request(
            candidate,
            headers={
                "User-Agent": "NEU-campus-free/1.0",
                "Accept": "text/plain, text/yaml, */*",
                "Accept-Encoding": "gzip, identity",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                raw = resp.read(4 * 1024 * 1024)
                if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                text = raw.decode("utf-8", errors="replace")
                last_err = ""
                break
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
            if exc.code == 404:
                break
        except Exception as exc:
            last_err = str(exc)

    if last_err:
        return [], f"拉取失败：{last_err}"

    items: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    current_section = ""
    for raw_line in text.splitlines():
        s = raw_line.strip()
        if not s:
            continue
        if s.startswith("#"):
            cleaned_comment = s.lstrip("#").strip(" =-")
            if cleaned_comment and len(cleaned_comment) <= 48 and not cleaned_comment.startswith("【"):
                current_section = cleaned_comment
            continue
        parsed = parse_rule_line(s)
        if parsed is None:
            continue
        rtype, val, inline_note = parsed
        key = (rtype, val)
        if key in seen:
            continue
        seen.add(key)
        items.append(
            {
                "rule_type": rtype,
                "value": val,
                "note": inline_note or current_section,
            }
        )
    if not items:
        return [], "未从该链接中解析出有效规则条目"
    return items, ""


def ensure_default_rule_groups(conn: sqlite3.Connection) -> None:
    stamp = now_iso()
    for slug, name, kind, category, priority, url, fmt, no_res, desc in DEFAULT_RULE_GROUPS:
        conn.execute(
            """INSERT OR IGNORE INTO rule_groups
               (slug, name, kind, category, priority, enabled, is_builtin,
                ruleset_url, ruleset_format, no_resolve, description, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 1, 1, ?, ?, ?, ?, ?, ?)""",
            (slug, name, kind, category, priority, url, fmt, no_res, desc, stamp, stamp),
        )
    # Migrate previously seeded '必须走直连' -> '校内网站'
    conn.execute(
        """UPDATE rule_groups
           SET name='校内网站',
               description='校内网站、校园网段与高优先级直连规则（默认包含 direct.yaml，可继续添加规则订阅链接或手动规则）',
               updated_at=?
           WHERE slug='direct-manual' AND name='必须走直连'""",
        (stamp,),
    )
    # Seed the 4 public GitHub default rule subscription links once (users can freely delete/disable them)
    seeded_flag = conn.execute(
        "SELECT 1 FROM meta WHERE key='default_rule_urls_v2_seeded'"
    ).fetchone()
    if seeded_flag is None:
        for slug, link_name, link_url, link_fmt in DEFAULT_GROUP_RULE_URLS:
            row = conn.execute(
                "SELECT id FROM rule_groups WHERE slug=?", (slug,)
            ).fetchone()
            if row is not None:
                conn.execute(
                    """INSERT OR IGNORE INTO rule_group_urls
                       (group_id, name, url, format, enabled, created_at)
                       VALUES (?, ?, ?, ?, 1, ?)""",
                    (int(row["id"]), link_name, link_url, link_fmt, stamp),
                )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('default_rule_urls_v2_seeded', '1')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('campus_direct_url_seeded', '1')"
        )


def parse_rule_line(raw: str) -> tuple[str, str, str] | None:
    line = raw.strip()
    if not line or line.startswith("#") or line.startswith("//"):
        return None
    if line.startswith("- "):
        line = line[2:].strip()
    note = ""
    if " #" in line:
        line, note = line.split(" #", 1)
        line = line.strip()
        note = note.strip()
    parts = [p.strip() for p in line.split(",")]
    if len(parts) < 2:
        return None
    rtype = parts[0].upper()
    val = parts[1].strip().strip("'\"")
    if rtype not in VALID_RULE_TYPES or not val:
        return None
    return rtype, val, note


def serialize_rule_groups(conn: sqlite3.Connection) -> list[dict[str, object]]:
    groups = conn.execute(
        "SELECT * FROM rule_groups ORDER BY priority ASC, id ASC"
    ).fetchall()
    items = conn.execute(
        "SELECT * FROM rule_items ORDER BY id DESC"
    ).fetchall()
    url_rows = conn.execute(
        "SELECT * FROM rule_group_urls ORDER BY id ASC"
    ).fetchall()
    items_by_group: dict[int, list[dict[str, object]]] = {}
    for it in items:
        gid = int(it["group_id"])
        items_by_group.setdefault(gid, []).append(
            {
                "id": int(it["id"]),
                "group_id": gid,
                "rule_type": it["rule_type"],
                "value": it["value"],
                "note": it["note"],
                "enabled": bool(it["enabled"]),
                "created_at": it["created_at"],
            }
        )
    urls_by_group: dict[int, list[dict[str, object]]] = {}
    for u in url_rows:
        gid = int(u["group_id"])
        try:
            cached = json.loads(u["cached_items_json"] or "[]")
            if not isinstance(cached, list):
                cached = []
        except json.JSONDecodeError:
            cached = []
        urls_by_group.setdefault(gid, []).append(
            {
                "id": int(u["id"]),
                "group_id": gid,
                "name": u["name"],
                "url": u["url"],
                "format": u["format"],
                "enabled": bool(u["enabled"]),
                "items": cached,
                "item_count": len(cached),
                "last_error": u["last_error"] or "",
                "updated_at": u["updated_at"] or "",
                "created_at": u["created_at"],
            }
        )
    result: list[dict[str, object]] = []
    for g in groups:
        gid = int(g["id"])
        g_items = items_by_group.get(gid, [])
        g_urls = urls_by_group.get(gid, [])
        result.append(
            {
                "id": gid,
                "slug": g["slug"],
                "name": g["name"],
                "kind": g["kind"],
                "category": g["category"],
                "priority": int(g["priority"]),
                "enabled": bool(g["enabled"]),
                "is_builtin": bool(g["is_builtin"]),
                "ruleset_url": g["ruleset_url"],
                "ruleset_format": g["ruleset_format"],
                "no_resolve": bool(g["no_resolve"]),
                "description": g["description"],
                "items": g_items,
                "item_count": len(g_items),
                "urls": g_urls,
                "url_count": len(g_urls),
                "updated_at": g["updated_at"],
            }
        )
    return result


def ensure_default_sub_profiles(conn: sqlite3.Connection) -> None:
    seeded = conn.execute("SELECT 1 FROM meta WHERE key='default_sub_profiles_seeded'").fetchone()
    if seeded is not None:
        return
    stamp = now_iso()
    ext_ids = [int(r["id"]) for r in conn.execute("SELECT id FROM sub_sources ORDER BY id ASC").fetchall()]
    default_sources = json.dumps([0] + ext_ids)
    defaults = (
        ("电脑端 (Clash Verge)", "pc"),
        ("安卓端 (手机 / 平板)", "android"),
        ("软路由 (OpenClash)", "router"),
    )
    for name, device in defaults:
        conn.execute(
            """INSERT OR IGNORE INTO sub_profiles
               (name, token, device, vps_username, source_ids_json, bindings_json, enabled, created_at, updated_at)
               VALUES (?, ?, ?, '', ?, '{}', 1, ?, ?)""",
            (name, secrets.token_hex(32), device, default_sources, stamp, stamp),
        )
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('default_sub_profiles_seeded', '1')")


def serialize_sub_profile(row: sqlite3.Row) -> dict[str, object]:
    try:
        source_ids = [int(x) for x in json.loads(row["source_ids_json"] or "[0]")]
    except (json.JSONDecodeError, ValueError, TypeError):
        source_ids = [0]
    try:
        bindings = json.loads(row["bindings_json"] or "{}")
        if not isinstance(bindings, dict):
            bindings = {}
    except json.JSONDecodeError:
        bindings = {}
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "token": row["token"],
        "sub_url": f"{subscription_base_url()}/sub/{row['token']}",
        "device": row["device"],
        "vps_username": row["vps_username"] or "",
        "source_ids": source_ids,
        "bindings": bindings,
        "enabled": bool(row["enabled"]),
        "updated_at": row["updated_at"],
        "created_at": row["created_at"],
    }


def _is_stale_iso(iso_str: str, max_age_seconds: int = 6 * 3600) -> bool:
    if not iso_str:
        return True
    try:
        ts = dt.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=dt.timezone.utc)
        return (dt.datetime.now(dt.timezone.utc) - ts).total_seconds() > max_age_seconds
    except ValueError:
        return True


def compile_profile_yaml(
    conn: sqlite3.Connection,
    profile_row: sqlite3.Row,
    sub_hub_mod,
    *,
    allow_auto_refresh: bool = True,
) -> tuple[str, str]:
    """Compile a sub_profiles row into (mihomo_yaml, subscription_userinfo_header)."""
    profile = serialize_sub_profile(profile_row)
    vps_username = str(profile["vps_username"] or "").strip()
    target_user = None
    if vps_username:
        target_user = conn.execute(
            "SELECT * FROM users WHERE username=? AND enabled=1", (vps_username,)
        ).fetchone()
    if target_user is None:
        target_user = conn.execute(
            "SELECT * FROM users WHERE is_admin=1 ORDER BY id ASC LIMIT 1"
        ).fetchone()
    if target_user is None:
        target_user = conn.execute(
            "SELECT * FROM users WHERE enabled=1 ORDER BY id ASC LIMIT 1"
        ).fetchone()

    sources_by_id: dict[int, dict[str, object]] = {}
    userinfo_header = ""

    if target_user is not None:
        proxies_path = USERS_DIR / target_user["token"] / "proxies"
        local_raw: list[dict[str, object]] = []
        if proxies_path.is_file():
            local_raw = sub_hub_mod.parse_raw_proxies(proxies_path.read_text(encoding="utf-8", errors="replace"))
        sources_by_id[0] = {
            "id": 0,
            "name": f"VPS-{target_user['username']}",
            "raw_proxies": local_raw,
        }
        everyone = all_users(conn)
        monthly_quota = server_monthly_quota(conn)
        userinfo_header = subscription_userinfo_header(target_user, everyone, monthly_quota)

    selected_ids = set(profile["source_ids"])
    for srow in conn.execute("SELECT * FROM sub_sources ORDER BY id ASC").fetchall():
        sid = int(srow["id"])
        try:
            raw_list = json.loads(srow["raw_proxies_json"] or "[]")
            if not isinstance(raw_list, list):
                raw_list = []
        except json.JSONDecodeError:
            raw_list = []
        need_refresh = sid in selected_ids and (
            not raw_list or (allow_auto_refresh and _is_stale_iso(srow["updated_at"] or "", 6 * 3600))
        )
        if need_refresh:
            try:
                nodes, fetched_raw, userinfo = sub_hub_mod.fetch_subscription_full(srow["url"])
                if fetched_raw:
                    raw_list = fetched_raw
                    stamp = now_iso()
                    conn.execute(
                        "UPDATE sub_sources SET nodes_json=?, raw_proxies_json=?, userinfo=?, last_error='', updated_at=? WHERE id=?",
                        (
                            json.dumps(nodes, ensure_ascii=False),
                            json.dumps(fetched_raw, ensure_ascii=False),
                            userinfo,
                            stamp,
                            sid,
                        ),
                    )
                    conn.commit()
            except Exception:
                pass
        sources_by_id[sid] = {
            "id": sid,
            "name": srow["name"],
            "raw_proxies": raw_list,
        }

    rule_groups = serialize_rule_groups(conn)
    yaml_text = sub_hub_mod.compile_mihomo_profile(profile, sources_by_id, rule_groups)
    return yaml_text, userinfo_header


def build_subhub_groups_payload(conn: sqlite3.Connection, admin: sqlite3.Row, sub_hub_mod) -> list[dict[str, object]]:
    groups = [build_admin_builtin_group(conn, admin, sub_hub_mod)]
    rows = conn.execute("SELECT * FROM sub_sources ORDER BY id ASC").fetchall()
    for row in rows:
        groups.append(serialize_sub_source_row(row, sub_hub_mod))
    return groups


class SbUserWebServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class AdminWebHandler(http.server.BaseHTTPRequestHandler):
    server_version = "sb-user-admin"
    sys_version = ""
    max_body_bytes = 65536
    route_re = re.compile(
        r"^/user/([a-f0-9]{64})/(page|hub|rules|profiles|clash-campus-free|proxies|api(?:/.*)?)$"
    )
    public_sub_re = re.compile(r"^/sub/([a-f0-9]{64})$")

    def log_message(self, _format: str, *_args: object) -> None:
        # URL paths contain administrator credentials. Never copy them to logs.
        return

    def _security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; "
            "frame-ancestors 'none'",
        )

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self._security_headers()
        self.send_header("Content-Type", content_type)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: dict[str, object],
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", headers)

    def _error(self, status: int, message: str) -> None:
        self._send_json(status, {"error": message})

    def _session_cookie_value(self) -> str:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return ""
        jar: http.cookies.SimpleCookie = http.cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except http.cookies.CookieError:
            return ""
        morsel = jar.get(ADMIN_SESSION_COOKIE)
        if morsel is None:
            return ""
        return morsel.value.strip()

    def _session_cookie_header(self, token: str, session_id: str, max_age: int) -> str:
        parts = [
            f"{ADMIN_SESSION_COOKIE}={session_id}",
            f"Path=/user/{token}/",
            f"Max-Age={max_age}",
            "HttpOnly",
            "SameSite=Strict",
        ]
        if self.headers.get("X-Forwarded-Proto", "").lower() == "https":
            parts.append("Secure")
        return "; ".join(parts)

    def _require_web_session(self, conn: sqlite3.Connection, token: str) -> str:
        creds = get_web_admin_credentials(conn)
        if creds is None:
            raise WebRequestError(401, "尚未设置管理员账号和密码，请先完成首次设置。")
        session = verify_web_session(conn, self._session_cookie_value(), token)
        if session is None:
            raise WebRequestError(401, "请先登录管理员账号。")
        return str(session["username"])

    def _route(self) -> tuple[str, str]:
        path = urllib.parse.urlsplit(self.path).path
        match = self.route_re.fullmatch(path)
        if match is None:
            raise WebRequestError(404, "页面或接口不存在。")
        return match.group(1), match.group(2)

    def _authenticate(self, conn: sqlite3.Connection, token: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM users WHERE token=?", (token,)).fetchone()
        if row is None or not row["is_admin"]:
            raise WebRequestError(403, "管理员令牌无效或无权访问。")
        return row

    def _authenticate_subscription(self, conn: sqlite3.Connection, token: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM users WHERE token=?", (token,)).fetchone()
        if row is None or not row["enabled"]:
            raise WebRequestError(403, "订阅令牌无效或用户已停用。")
        return row

    def _json_body(self) -> dict[str, object]:
        self._require_write_headers()
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length or "")
        except ValueError as exc:
            raise WebRequestError(400, "请求长度无效。") from exc
        if length < 0 or length > self.max_body_bytes:
            raise WebRequestError(413, "请求内容过大。")
        try:
            data = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise WebRequestError(400, "JSON 内容无效。") from exc
        if not isinstance(data, dict):
            raise WebRequestError(400, "JSON 顶层必须是对象。")
        return data

    def _require_write_headers(self) -> None:
        if self.headers.get("X-SB-Admin") != "1":
            raise WebRequestError(403, "缺少管理操作确认标头。")
        if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
            raise WebRequestError(415, "请求内容必须是 JSON。")

    @contextlib.contextmanager
    def _admin_connection(self, token: str):
        with process_lock():
            with contextlib.closing(connect()) as conn:
                yield conn, self._authenticate(conn, token)

    @staticmethod
    def _quiet_call(function, conn: sqlite3.Connection, args: argparse.Namespace, *extra: object) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            function(conn, args, *extra)

    @staticmethod
    def _web_user(conn: sqlite3.Connection, username: str) -> sqlite3.Row:
        if not USERNAME_RE.fullmatch(username):
            raise WebRequestError(400, "用户名格式无效。")
        row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if row is None:
            raise WebRequestError(404, "用户不存在。")
        return row

    def _dispatch(self) -> None:
        raw_path = urllib.parse.urlsplit(self.path).path
        pub_match = self.public_sub_re.fullmatch(raw_path)
        if pub_match is not None:
            if self.command != "GET":
                raise WebRequestError(405, "仅支持 GET 请求。")
            sub_token = pub_match.group(1)
            sub_hub_mod = _load_sub_hub_module()
            with process_lock():
                with contextlib.closing(connect()) as conn:
                    prow = conn.execute(
                        "SELECT * FROM sub_profiles WHERE token=? AND enabled=1", (sub_token,)
                    ).fetchone()
                    if prow is None:
                        raise WebRequestError(404, "聚合订阅不存在或已停用。")
                    collect_usage(conn)
                    yaml_text, userinfo_hdr = compile_profile_yaml(
                        conn, prow, sub_hub_mod, allow_auto_refresh=True
                    )
                    encoded_name = urllib.parse.quote(prow["name"], safe="")
                    headers: dict[str, str] = {
                        "Profile-Update-Interval": "6",
                        "Content-Disposition": f"attachment; filename=\"neu-profile.yaml\"; filename*=UTF-8''{encoded_name}.yaml",
                    }
                    if userinfo_hdr:
                        headers["Subscription-Userinfo"] = userinfo_hdr
                    self._send_bytes(200, yaml_text.encode("utf-8"), "text/yaml; charset=utf-8", headers)
            return

        token, resource = self._route()
        if self.command == "GET" and resource in {"clash-campus-free", "proxies"}:
            with process_lock():
                with contextlib.closing(connect()) as conn:
                    row = self._authenticate_subscription(conn, token)
                    collect_usage(conn)
                    row = conn.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone()
                    everyone = all_users(conn)
                    monthly_quota = server_monthly_quota(conn)
                    target = USERS_DIR / token / resource
                    if not target.is_file():
                        raise WebRequestError(404, "订阅文件不存在，请运行 sb-user render。")
                    self._send_bytes(
                        200,
                        target.read_bytes(),
                        "text/yaml; charset=utf-8",
                        {
                            "Subscription-Userinfo": subscription_userinfo_header(
                                row, everyone, monthly_quota
                            ),
                            "Profile-Update-Interval": "1",
                        },
                    )
            return

        if self.command == "GET" and resource == "page":
            with self._admin_connection(token):
                if not ADMIN_PAGE_PATH.is_file():
                    raise WebRequestError(503, "管理员页面尚未安装。")
                self._send_bytes(200, ADMIN_PAGE_PATH.read_bytes(), "text/html; charset=utf-8")
            return

        if self.command == "GET" and resource == "hub":
            with self._admin_connection(token):
                if not SUB_HUB_PAGE_PATH.is_file():
                    raise WebRequestError(503, "订阅节点页面尚未安装。")
                self._send_bytes(200, SUB_HUB_PAGE_PATH.read_bytes(), "text/html; charset=utf-8")
            return

        if self.command == "GET" and resource == "rules":
            with self._admin_connection(token):
                if not RULES_HUB_PAGE_PATH.is_file():
                    raise WebRequestError(503, "规则控制台页面尚未安装。")
                self._send_bytes(200, RULES_HUB_PAGE_PATH.read_bytes(), "text/html; charset=utf-8")
            return

        if self.command == "GET" and resource == "profiles":
            with self._admin_connection(token):
                if not PROFILES_HUB_PAGE_PATH.is_file():
                    raise WebRequestError(503, "聚合订阅页面尚未安装。")
                self._send_bytes(200, PROFILES_HUB_PAGE_PATH.read_bytes(), "text/html; charset=utf-8")
            return

        if resource == "api/auth/status" and self.command == "GET":
            with self._admin_connection(token) as (conn, admin):
                creds = get_web_admin_credentials(conn)
                if creds is None:
                    self._send_json(
                        200,
                        {
                            "configured": False,
                            "authenticated": False,
                            "suggested_username": admin["username"],
                        },
                    )
                    return
                session = verify_web_session(conn, self._session_cookie_value(), token)
                payload: dict[str, object] = {
                    "configured": True,
                    "authenticated": session is not None,
                }
                if session is not None:
                    payload["username"] = creds[0]
                self._send_json(200, payload)
            return

        if resource == "api/auth/setup" and self.command == "POST":
            data = self._json_body()
            username, password = validate_web_credentials(data.get("username"), data.get("password"))
            confirm_password = data.get("confirm_password")
            if not isinstance(confirm_password, str) or not hmac.compare_digest(password, confirm_password):
                raise WebRequestError(400, "两次输入的密码不一致。")
            with self._admin_connection(token) as (conn, _admin):
                if get_web_admin_credentials(conn) is not None:
                    raise WebRequestError(409, "管理员密码已设置，请直接登录。")
                set_web_admin_credentials(conn, username, password)
                session_id = create_web_session(conn, token, username)
            self._send_json(
                201,
                {"ok": True, "username": username},
                {"Set-Cookie": self._session_cookie_header(token, session_id, ADMIN_SESSION_TTL_SECONDS)},
            )
            return

        if resource == "api/auth/login" and self.command == "POST":
            data = self._json_body()
            raw_username = data.get("username")
            raw_password = data.get("password")
            if not isinstance(raw_username, str) or not isinstance(raw_password, str):
                raise WebRequestError(400, "请输入管理员账号和密码。")
            username = raw_username.strip()
            with self._admin_connection(token) as (conn, _admin):
                creds = get_web_admin_credentials(conn)
                if creds is None:
                    raise WebRequestError(409, "尚未设置管理员账号和密码，请先完成首次设置。")
                user_ok = hmac.compare_digest(username, creds[0])
                pass_ok = verify_web_password(raw_password, creds[1])
                if not (user_ok and pass_ok):
                    raise WebRequestError(401, "管理员账号或密码错误。")
                session_id = create_web_session(conn, token, creds[0])
            self._send_json(
                200,
                {"ok": True, "username": creds[0]},
                {"Set-Cookie": self._session_cookie_header(token, session_id, ADMIN_SESSION_TTL_SECONDS)},
            )
            return

        if resource == "api/auth/logout" and self.command == "POST":
            self._require_write_headers()
            with self._admin_connection(token) as (conn, _admin):
                delete_web_session(conn, self._session_cookie_value())
            self._send_json(
                200,
                {"ok": True},
                {"Set-Cookie": self._session_cookie_header(token, "", 0)},
            )
            return

        if resource == "api/auth/password" and self.command == "POST":
            data = self._json_body()
            current_password = data.get("current_password")
            if not isinstance(current_password, str) or not current_password:
                raise WebRequestError(400, "请输入当前密码。")
            with self._admin_connection(token) as (conn, _admin):
                current_user = self._require_web_session(conn, token)
                creds = get_web_admin_credentials(conn)
                if creds is None or not verify_web_password(current_password, creds[1]):
                    raise WebRequestError(401, "当前密码不正确。")
                raw_new_user = data.get("username")
                target_user = current_user if raw_new_user in (None, "") else raw_new_user
                new_username, new_password = validate_web_credentials(target_user, data.get("new_password"))
                confirm_password = data.get("confirm_password")
                if not isinstance(confirm_password, str) or not hmac.compare_digest(new_password, confirm_password):
                    raise WebRequestError(400, "两次输入的新密码不一致。")
                set_web_admin_credentials(conn, new_username, new_password)
                delete_all_web_sessions(conn)
                session_id = create_web_session(conn, token, new_username)
            self._send_json(
                200,
                {"ok": True, "username": new_username},
                {"Set-Cookie": self._session_cookie_header(token, session_id, ADMIN_SESSION_TTL_SECONDS)},
            )
            return

        if resource == "api/users" and self.command == "GET":
            with self._admin_connection(token) as (conn, admin):
                web_admin = self._require_web_session(conn, token)
                payload = web_users_payload(conn, admin)
                payload["web_admin"] = web_admin
                self._send_json(200, payload)
            return

        if resource == "api/users" and self.command == "POST":
            data = self._json_body()
            username = data.get("username")
            quota_gb = data.get("quota_gb")
            if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
                raise WebRequestError(400, "用户名只能包含字母、数字、下划线和连字符，长度 1-32。")
            if isinstance(quota_gb, bool) or not isinstance(quota_gb, (str, int, float)):
                raise WebRequestError(400, "流量额度必须是数字，单位为 GB。")
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                    raise WebRequestError(409, "用户已存在。")
                self._quiet_call(cmd_add, conn, argparse.Namespace(username=username, quota_gb=str(quota_gb)))
            self._send_json(201, {"ok": True})
            return

        if resource == "api/server-quota" and self.command == "PATCH":
            data = self._json_body()
            quota_tb = data.get("quota_tb")
            if isinstance(quota_tb, bool) or not isinstance(quota_tb, (str, int, float)):
                raise WebRequestError(400, "服务器月流量必须是数字，单位为 TB。")
            quota_bytes = parse_server_quota_tb(str(quota_tb))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                set_server_monthly_quota(conn, quota_bytes)
                render_subscriptions(conn)
            self._send_json(200, {"ok": True})
            return

        match = re.fullmatch(r"api/users/([^/]+)/(quota|status)", resource)
        if match and self.command == "PATCH":
            username = urllib.parse.unquote(match.group(1))
            operation = match.group(2)
            data = self._json_body()
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = self._web_user(conn, username)
                if operation == "quota":
                    quota_gb = data.get("quota_gb")
                    if isinstance(quota_gb, bool) or not isinstance(quota_gb, (str, int, float)):
                        raise WebRequestError(400, "流量额度必须是数字，单位为 GB。")
                    self._quiet_call(cmd_quota, conn, argparse.Namespace(username=username, quota_gb=str(quota_gb)))
                else:
                    enabled = data.get("enabled")
                    if not isinstance(enabled, bool):
                        raise WebRequestError(400, "enabled 必须是布尔值。")
                    if row["is_admin"]:
                        raise WebRequestError(403, "不能在网页中停用管理员。")
                    self._quiet_call(cmd_toggle, conn, argparse.Namespace(username=username), enabled)
            self._send_json(200, {"ok": True})
            return

        match = re.fullmatch(r"api/users/([^/]+)", resource)
        if match and self.command == "DELETE":
            self._require_write_headers()
            username = urllib.parse.unquote(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = self._web_user(conn, username)
                if row["is_admin"]:
                    raise WebRequestError(403, "不能删除当前管理员。")
                self._quiet_call(cmd_delete, conn, argparse.Namespace(username=username, yes=True))
            self._send_json(200, {"ok": True})
            return

        if resource == "api/system/health" and self.command == "GET":
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
            self._send_json(200, read_system_health())
            return

        if resource == "api/subhub/groups" and self.command == "GET":
            sub_hub_mod = _load_sub_hub_module()
            with self._admin_connection(token) as (conn, admin):
                self._require_web_session(conn, token)
                groups = build_subhub_groups_payload(conn, admin, sub_hub_mod)
            self._send_json(200, {"groups": groups})
            return

        if resource == "api/subhub/sources" and self.command == "POST":
            data = self._json_body()
            raw_name = data.get("name")
            raw_url = data.get("url")
            if not isinstance(raw_name, str) or not isinstance(raw_url, str):
                raise WebRequestError(400, "请输入订阅名称和订阅链接。")
            name = raw_name.strip()
            url = raw_url.strip()
            if not (1 <= len(name) <= 48):
                raise WebRequestError(400, "订阅名称长度需在 1-48 个字符之间。")
            if not (url.startswith("http://") or url.startswith("https://")):
                raise WebRequestError(400, "订阅链接必须以 http:// 或 https:// 开头。")
            sub_hub_mod = _load_sub_hub_module()
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                exists = conn.execute("SELECT 1 FROM sub_sources WHERE name=?", (name,)).fetchone()
                if exists is not None:
                    raise WebRequestError(409, f"订阅名称已存在：{name}")
            nodes: list[dict[str, object]] = []
            raw_proxies: list[dict[str, object]] = []
            userinfo = ""
            last_error = ""
            try:
                nodes, raw_proxies, userinfo = sub_hub_mod.fetch_subscription_full(url)
            except Exception as exc:
                last_error = str(exc)
            stamp = now_iso()
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                try:
                    cur = conn.execute(
                        "INSERT INTO sub_sources (name, url, nodes_json, raw_proxies_json, userinfo, last_error, updated_at, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            name,
                            url,
                            json.dumps(nodes, ensure_ascii=False),
                            json.dumps(raw_proxies, ensure_ascii=False),
                            userinfo,
                            last_error,
                            stamp,
                            stamp,
                        ),
                    )
                    conn.commit()
                    row = conn.execute("SELECT * FROM sub_sources WHERE id=?", (cur.lastrowid,)).fetchone()
                except sqlite3.IntegrityError as exc:
                    raise WebRequestError(409, f"订阅名称已存在：{name}") from exc
                group = serialize_sub_source_row(row, sub_hub_mod)
            self._send_json(201, {"group": group})
            return

        match = re.fullmatch(r"api/subhub/sources/(\d+)/refresh", resource)
        if match and self.command == "POST":
            self._require_write_headers()
            source_id = int(match.group(1))
            sub_hub_mod = _load_sub_hub_module()
            if source_id == 0:
                with self._admin_connection(token) as (conn, admin):
                    self._require_web_session(conn, token)
                    collect_usage(conn)
                    admin = conn.execute("SELECT * FROM users WHERE id=?", (admin["id"],)).fetchone()
                    group = build_admin_builtin_group(conn, admin, sub_hub_mod)
                self._send_json(200, {"group": group})
                return
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM sub_sources WHERE id=?", (source_id,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "订阅不存在。")
                url = row["url"]
            nodes: list[dict[str, object]] = []
            raw_proxies: list[dict[str, object]] = []
            userinfo = ""
            last_error = ""
            try:
                nodes, raw_proxies, userinfo = sub_hub_mod.fetch_subscription_full(url)
            except Exception as exc:
                last_error = str(exc)
            stamp = now_iso()
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                if last_error:
                    conn.execute(
                        "UPDATE sub_sources SET last_error=?, updated_at=? WHERE id=?",
                        (last_error, stamp, source_id),
                    )
                else:
                    conn.execute(
                        "UPDATE sub_sources SET nodes_json=?, raw_proxies_json=?, userinfo=?, last_error='', updated_at=? WHERE id=?",
                        (
                            json.dumps(nodes, ensure_ascii=False),
                            json.dumps(raw_proxies, ensure_ascii=False),
                            userinfo,
                            stamp,
                            source_id,
                        ),
                    )
                conn.commit()
                row = conn.execute("SELECT * FROM sub_sources WHERE id=?", (source_id,)).fetchone()
                group = serialize_sub_source_row(row, sub_hub_mod)
            self._send_json(200, {"group": group})
            return

        match = re.fullmatch(r"api/subhub/sources/(\d+)", resource)
        if match and self.command == "PATCH":
            data = self._json_body()
            source_id = int(match.group(1))
            if source_id == 0:
                raise WebRequestError(403, "默认 VPS admin 订阅不可改名。")
            raw_name = data.get("name")
            if not isinstance(raw_name, str):
                raise WebRequestError(400, "请输入新的订阅名称。")
            new_name = raw_name.strip()
            if not (1 <= len(new_name) <= 48):
                raise WebRequestError(400, "订阅名称长度需在 1-48 个字符之间。")
            sub_hub_mod = _load_sub_hub_module()
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM sub_sources WHERE id=?", (source_id,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "订阅不存在。")
                try:
                    conn.execute(
                        "UPDATE sub_sources SET name=?, updated_at=? WHERE id=?",
                        (new_name, now_iso(), source_id),
                    )
                    conn.commit()
                except sqlite3.IntegrityError as exc:
                    raise WebRequestError(409, f"订阅名称已存在：{new_name}") from exc
                row = conn.execute("SELECT * FROM sub_sources WHERE id=?", (source_id,)).fetchone()
                group = serialize_sub_source_row(row, sub_hub_mod)
            self._send_json(200, {"group": group})
            return

        if match and self.command == "DELETE":
            self._require_write_headers()
            source_id = int(match.group(1))
            if source_id == 0:
                raise WebRequestError(403, "默认 VPS admin 订阅不可删除。")
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                cur = conn.execute("DELETE FROM sub_sources WHERE id=?", (source_id,))
                conn.commit()
                if cur.rowcount == 0:
                    raise WebRequestError(404, "订阅不存在。")
            self._send_json(200, {"ok": True})
            return

        if resource == "api/subhub/test" and self.command == "POST":
            data = self._json_body()
            source_id = data.get("source_id")
            if isinstance(source_id, bool) or not isinstance(source_id, int):
                raise WebRequestError(400, "缺少有效的 source_id。")
            test_all = bool(data.get("all"))
            node_index = data.get("node_index")
            node_indices = data.get("node_indices")
            sub_hub_mod = _load_sub_hub_module()
            with self._admin_connection(token) as (conn, admin):
                self._require_web_session(conn, token)
                if source_id == 0:
                    group = build_admin_builtin_group(conn, admin, sub_hub_mod)
                    nodes = list(group["nodes"])
                    is_local = True
                else:
                    row = conn.execute("SELECT * FROM sub_sources WHERE id=?", (source_id,)).fetchone()
                    if row is None:
                        raise WebRequestError(404, "订阅不存在。")
                    nodes = json.loads(row["nodes_json"] or "[]")
                    is_local = False
            if test_all:
                results = sub_hub_mod.test_nodes_batch(nodes, is_local_vps=is_local)
            elif isinstance(node_indices, list) and node_indices:
                selected = [
                    nodes[i]
                    for i in node_indices
                    if not isinstance(i, bool) and isinstance(i, int) and 0 <= i < len(nodes)
                ]
                results = sub_hub_mod.test_nodes_batch(selected, is_local_vps=is_local)
            else:
                if isinstance(node_index, bool) or not isinstance(node_index, int) or not (0 <= node_index < len(nodes)):
                    raise WebRequestError(400, "无效的节点索引。")
                results = [sub_hub_mod.test_single_node(nodes[node_index], is_local_vps=is_local)]
            self._send_json(200, {"source_id": source_id, "results": results})
            return

        if resource == "api/rules/groups" and self.command == "GET":
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                groups = serialize_rule_groups(conn)
            self._send_json(200, {"groups": groups})
            return

        if resource == "api/rules/groups" and self.command == "POST":
            data = self._json_body()
            raw_name = data.get("name")
            category = str(data.get("category") or "specific").strip()
            desc = str(data.get("description") or "").strip()[:200]
            if not isinstance(raw_name, str) or not (1 <= len(raw_name.strip()) <= 48):
                raise WebRequestError(400, "规则组名称长度需在 1-48 个字符之间。")
            name = raw_name.strip()
            priority_map = {
                "direct": 25,
                "specific": 45,
                "default_proxy": 55,
                "optional": 65,
            }
            if category not in priority_map:
                raise WebRequestError(400, "不支持的规则组分类。")
            priority = priority_map[category]
            slug = f"custom-{secrets.token_hex(6)}"
            stamp = now_iso()
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                try:
                    conn.execute(
                        """INSERT INTO rule_groups
                           (slug, name, kind, category, priority, enabled, is_builtin, description, created_at, updated_at)
                           VALUES (?, ?, 'manual', ?, ?, 1, 0, ?, ?, ?)""",
                        (slug, name, category, priority, desc, stamp, stamp),
                    )
                    conn.commit()
                except sqlite3.IntegrityError as exc:
                    raise WebRequestError(409, f"规则组名称已存在：{name}") from exc
                groups = serialize_rule_groups(conn)
            self._send_json(201, {"groups": groups})
            return

        match = re.fullmatch(r"api/rules/groups/(\d+)", resource)
        if match and self.command == "PATCH":
            data = self._json_body()
            gid = int(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM rule_groups WHERE id=?", (gid,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "规则组不存在。")
                new_enabled = int(row["enabled"])
                if "enabled" in data:
                    if not isinstance(data["enabled"], bool):
                        raise WebRequestError(400, "enabled 必须是布尔值。")
                    new_enabled = 1 if data["enabled"] else 0
                new_name = row["name"]
                if "name" in data and data["name"] is not None:
                    cand = str(data["name"]).strip()
                    if not (1 <= len(cand) <= 48):
                        raise WebRequestError(400, "规则组名称长度需在 1-48 个字符之间。")
                    new_name = cand
                new_desc = row["description"]
                if "description" in data and data["description"] is not None:
                    new_desc = str(data["description"]).strip()[:200]
                try:
                    conn.execute(
                        "UPDATE rule_groups SET name=?, enabled=?, description=?, updated_at=? WHERE id=?",
                        (new_name, new_enabled, new_desc, now_iso(), gid),
                    )
                    conn.commit()
                except sqlite3.IntegrityError as exc:
                    raise WebRequestError(409, f"规则组名称已存在：{new_name}") from exc
                groups = serialize_rule_groups(conn)
            self._send_json(200, {"groups": groups})
            return

        if match and self.command == "DELETE":
            self._require_write_headers()
            gid = int(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM rule_groups WHERE id=?", (gid,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "规则组不存在。")
                if row["is_builtin"]:
                    raise WebRequestError(403, "默认规则组不可删除，可通过开关关闭。")
                conn.execute("DELETE FROM rule_groups WHERE id=?", (gid,))
                conn.commit()
                groups = serialize_rule_groups(conn)
            self._send_json(200, {"groups": groups})
            return

        match = re.fullmatch(r"api/rules/groups/(\d+)/items", resource)
        if match and self.command == "POST":
            data = self._json_body()
            gid = int(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM rule_groups WHERE id=?", (gid,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "规则组不存在。")
                if row["kind"] != "manual":
                    raise WebRequestError(400, "该规则组为内置规则集，不支持手动添加单条规则。")
                stamp = now_iso()
                added = 0
                skipped = 0
                raw_lines = data.get("lines")
                if isinstance(raw_lines, list):
                    for raw_line in raw_lines:
                        parsed = parse_rule_line(str(raw_line))
                        if parsed is None:
                            continue
                        rtype, val, note = parsed
                        cur = conn.execute(
                            "INSERT OR IGNORE INTO rule_items (group_id, rule_type, value, note, enabled, created_at) "
                            "VALUES (?, ?, ?, ?, 1, ?)",
                            (gid, rtype, val, note[:120], stamp),
                        )
                        if cur.rowcount > 0:
                            added += 1
                        else:
                            skipped += 1
                else:
                    rtype = str(data.get("rule_type") or "").strip().upper()
                    val = str(data.get("value") or "").strip()
                    note = str(data.get("note") or "").strip()[:120]
                    if rtype not in VALID_RULE_TYPES:
                        raise WebRequestError(400, "不支持的规则类型。")
                    if not val or len(val) > 256:
                        raise WebRequestError(400, "请输入有效的匹配值（域名 / 应用名 / 包名 / 网段）。")
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO rule_items (group_id, rule_type, value, note, enabled, created_at) "
                        "VALUES (?, ?, ?, ?, 1, ?)",
                        (gid, rtype, val, note, stamp),
                    )
                    if cur.rowcount == 0:
                        raise WebRequestError(409, f"该规则已存在：{rtype},{val}")
                    added = 1
                conn.execute("UPDATE rule_groups SET updated_at=? WHERE id=?", (stamp, gid))
                conn.commit()
                groups = serialize_rule_groups(conn)
            self._send_json(201, {"groups": groups, "added": added, "skipped": skipped})
            return

        match = re.fullmatch(r"api/rules/groups/(\d+)/urls", resource)
        if match and self.command == "POST":
            data = self._json_body()
            gid = int(match.group(1))
            raw_url = data.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                raise WebRequestError(400, "请输入规则订阅链接。")
            url = normalize_rule_sub_url(raw_url)
            if not (url.startswith("http://") or url.startswith("https://")):
                raise WebRequestError(400, "规则订阅链接必须以 http:// 或 https:// 开头。")
            name = str(data.get("name") or "").strip()[:64]
            if not name:
                name = Path(urllib.parse.urlsplit(url).path).name or "远程规则集"
            fmt = str(data.get("format") or "").strip().lower()
            if fmt not in {"yaml", "text", "mrs"}:
                fmt = infer_rule_url_format(url)
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM rule_groups WHERE id=?", (gid,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "规则组不存在。")
                if row["kind"] != "manual":
                    raise WebRequestError(400, "该规则组不支持添加规则订阅链接。")
            fetched_items, fetch_err = fetch_rule_url_items(url)
            stamp = now_iso()
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                try:
                    conn.execute(
                        """INSERT INTO rule_group_urls
                           (group_id, name, url, format, enabled, cached_items_json, last_error, updated_at, created_at)
                           VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                        (
                            gid,
                            name,
                            url,
                            fmt,
                            json.dumps(fetched_items, ensure_ascii=False),
                            fetch_err,
                            stamp,
                            stamp,
                        ),
                    )
                    conn.execute("UPDATE rule_groups SET updated_at=? WHERE id=?", (stamp, gid))
                    conn.commit()
                except sqlite3.IntegrityError as exc:
                    raise WebRequestError(409, "该规则订阅链接已存在于本组中。") from exc
                groups = serialize_rule_groups(conn)
            self._send_json(201, {"groups": groups, "fetched_count": len(fetched_items), "last_error": fetch_err})
            return

        match = re.fullmatch(r"api/rules/urls/(\d+)/refresh", resource)
        if match and self.command == "POST":
            self._require_write_headers()
            uid = int(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM rule_group_urls WHERE id=?", (uid,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "规则订阅链接不存在。")
                url = row["url"]
                gid = int(row["group_id"])
            fetched_items, fetch_err = fetch_rule_url_items(url)
            stamp = now_iso()
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                if fetch_err:
                    conn.execute(
                        "UPDATE rule_group_urls SET last_error=?, updated_at=? WHERE id=?",
                        (fetch_err, stamp, uid),
                    )
                else:
                    conn.execute(
                        "UPDATE rule_group_urls SET cached_items_json=?, last_error='', updated_at=? WHERE id=?",
                        (json.dumps(fetched_items, ensure_ascii=False), stamp, uid),
                    )
                conn.execute("UPDATE rule_groups SET updated_at=? WHERE id=?", (stamp, gid))
                conn.commit()
                groups = serialize_rule_groups(conn)
            self._send_json(200, {"groups": groups, "fetched_count": len(fetched_items), "last_error": fetch_err})
            return

        match = re.fullmatch(r"api/rules/urls/(\d+)", resource)
        if match and self.command == "PATCH":
            data = self._json_body()
            uid = int(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM rule_group_urls WHERE id=?", (uid,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "规则订阅链接不存在。")
                new_enabled = int(row["enabled"])
                if "enabled" in data:
                    if not isinstance(data["enabled"], bool):
                        raise WebRequestError(400, "enabled 必须是布尔值。")
                    new_enabled = 1 if data["enabled"] else 0
                conn.execute("UPDATE rule_group_urls SET enabled=? WHERE id=?", (new_enabled, uid))
                conn.execute("UPDATE rule_groups SET updated_at=? WHERE id=?", (now_iso(), row["group_id"]))
                conn.commit()
                groups = serialize_rule_groups(conn)
            self._send_json(200, {"groups": groups})
            return

        if match and self.command == "DELETE":
            self._require_write_headers()
            uid = int(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM rule_group_urls WHERE id=?", (uid,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "规则订阅链接不存在。")
                conn.execute("DELETE FROM rule_group_urls WHERE id=?", (uid,))
                conn.execute("UPDATE rule_groups SET updated_at=? WHERE id=?", (now_iso(), row["group_id"]))
                conn.commit()
                groups = serialize_rule_groups(conn)
            self._send_json(200, {"groups": groups})
            return

        match = re.fullmatch(r"api/rules/items/(\d+)", resource)
        if match and self.command == "PATCH":
            data = self._json_body()
            item_id = int(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM rule_items WHERE id=?", (item_id,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "规则条目不存在。")
                new_enabled = int(row["enabled"])
                if "enabled" in data:
                    if not isinstance(data["enabled"], bool):
                        raise WebRequestError(400, "enabled 必须是布尔值。")
                    new_enabled = 1 if data["enabled"] else 0
                new_note = row["note"]
                if "note" in data and data["note"] is not None:
                    new_note = str(data["note"]).strip()[:120]
                conn.execute(
                    "UPDATE rule_items SET enabled=?, note=? WHERE id=?",
                    (new_enabled, new_note, item_id),
                )
                conn.execute("UPDATE rule_groups SET updated_at=? WHERE id=?", (now_iso(), row["group_id"]))
                conn.commit()
                groups = serialize_rule_groups(conn)
            self._send_json(200, {"groups": groups})
            return

        if match and self.command == "DELETE":
            self._require_write_headers()
            item_id = int(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM rule_items WHERE id=?", (item_id,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "规则条目不存在。")
                conn.execute("DELETE FROM rule_items WHERE id=?", (item_id,))
                conn.execute("UPDATE rule_groups SET updated_at=? WHERE id=?", (now_iso(), row["group_id"]))
                conn.commit()
                groups = serialize_rule_groups(conn)
            self._send_json(200, {"groups": groups})
            return

        if resource == "api/profiles" and self.command == "GET":
            sub_hub_mod = _load_sub_hub_module()
            with self._admin_connection(token) as (conn, admin):
                self._require_web_session(conn, token)
                profiles = [
                    serialize_sub_profile(r)
                    for r in conn.execute("SELECT * FROM sub_profiles ORDER BY id ASC").fetchall()
                ]
                sources = []
                for g in build_subhub_groups_payload(conn, admin, sub_hub_mod):
                    reg_codes = []
                    seen_codes = set()
                    for n in (g.get("nodes") or []):
                        code = sub_hub_mod.detect_region_code(str(n.get("name") or ""))
                        if code != "INFO" and code not in seen_codes:
                            seen_codes.add(code)
                            reg_codes.append(code)
                    sources.append(
                        {
                            "id": g["id"],
                            "name": g["name"],
                            "builtin": g["builtin"],
                            "node_count": g["node_count"],
                            "regions": reg_codes,
                        }
                    )
                rule_groups = [
                    {
                        "id": g["id"],
                        "slug": g["slug"],
                        "name": g["name"],
                        "kind": g["kind"],
                        "category": g["category"],
                        "priority": g["priority"],
                        "enabled": g["enabled"],
                        "item_count": g["item_count"],
                        "url_count": g["url_count"],
                        "default_binding": sub_hub_mod.default_binding_for_group(g),
                    }
                    for g in serialize_rule_groups(conn)
                ]
                vps_users = [
                    {"username": u["username"], "is_admin": bool(u["is_admin"])}
                    for u in active_users(conn)
                ]
                regions = [{"code": "ALL", "label": "🌐 全部地区"}] + [
                    {"code": code, "label": label}
                    for code, label, _ in sub_hub_mod.REGION_PATTERNS
                    if code != "INFO"
                ]
            self._send_json(
                200,
                {
                    "profiles": profiles,
                    "sources": sources,
                    "rule_groups": rule_groups,
                    "vps_users": vps_users,
                    "regions": regions,
                },
            )
            return

        if resource == "api/profiles" and self.command == "POST":
            data = self._json_body()
            raw_name = data.get("name")
            if not isinstance(raw_name, str) or not (1 <= len(raw_name.strip()) <= 48):
                raise WebRequestError(400, "方案名称长度需在 1-48 个字符之间。")
            name = raw_name.strip()
            device = str(data.get("device") or "pc").strip().lower()
            if device not in {"pc", "android", "router"}:
                raise WebRequestError(400, "设备类型必须是 pc、android 或 router。")
            vps_username = str(data.get("vps_username") or "").strip()
            raw_sids = data.get("source_ids")
            source_ids = [int(x) for x in raw_sids] if isinstance(raw_sids, list) else [0]
            stamp = now_iso()
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                try:
                    cur = conn.execute(
                        """INSERT INTO sub_profiles
                           (name, token, device, vps_username, source_ids_json, bindings_json, enabled, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, '{}', 1, ?, ?)""",
                        (name, secrets.token_hex(32), device, vps_username, json.dumps(source_ids), stamp, stamp),
                    )
                    conn.commit()
                    row = conn.execute("SELECT * FROM sub_profiles WHERE id=?", (cur.lastrowid,)).fetchone()
                except sqlite3.IntegrityError as exc:
                    raise WebRequestError(409, f"方案名称已存在：{name}") from exc
                profile = serialize_sub_profile(row)
            self._send_json(201, {"profile": profile})
            return

        match = re.fullmatch(r"api/profiles/(\d+)", resource)
        if match and self.command == "PATCH":
            data = self._json_body()
            pid = int(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM sub_profiles WHERE id=?", (pid,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "订阅方案不存在。")
                new_name = row["name"]
                if "name" in data and data["name"] is not None:
                    cand = str(data["name"]).strip()
                    if not (1 <= len(cand) <= 48):
                        raise WebRequestError(400, "方案名称长度需在 1-48 个字符之间。")
                    new_name = cand
                new_device = row["device"]
                if "device" in data and data["device"] is not None:
                    cand_dev = str(data["device"]).strip().lower()
                    if cand_dev not in {"pc", "android", "router"}:
                        raise WebRequestError(400, "设备类型无效。")
                    new_device = cand_dev
                new_vps = row["vps_username"]
                if "vps_username" in data and data["vps_username"] is not None:
                    new_vps = str(data["vps_username"]).strip()
                new_sids_json = row["source_ids_json"]
                if "source_ids" in data and isinstance(data["source_ids"], list):
                    new_sids_json = json.dumps([int(x) for x in data["source_ids"]])
                new_bindings_json = row["bindings_json"]
                if "bindings" in data and isinstance(data["bindings"], dict):
                    new_bindings_json = json.dumps(data["bindings"], ensure_ascii=False)
                new_enabled = int(row["enabled"])
                if "enabled" in data:
                    if not isinstance(data["enabled"], bool):
                        raise WebRequestError(400, "enabled 必须是布尔值。")
                    new_enabled = 1 if data["enabled"] else 0
                try:
                    conn.execute(
                        """UPDATE sub_profiles
                           SET name=?, device=?, vps_username=?, source_ids_json=?, bindings_json=?, enabled=?, updated_at=?
                           WHERE id=?""",
                        (new_name, new_device, new_vps, new_sids_json, new_bindings_json, new_enabled, now_iso(), pid),
                    )
                    conn.commit()
                except sqlite3.IntegrityError as exc:
                    raise WebRequestError(409, f"方案名称已存在：{new_name}") from exc
                row = conn.execute("SELECT * FROM sub_profiles WHERE id=?", (pid,)).fetchone()
                profile = serialize_sub_profile(row)
            self._send_json(200, {"profile": profile})
            return

        if match and self.command == "DELETE":
            self._require_write_headers()
            pid = int(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                cur = conn.execute("DELETE FROM sub_profiles WHERE id=?", (pid,))
                conn.commit()
                if cur.rowcount == 0:
                    raise WebRequestError(404, "订阅方案不存在。")
            self._send_json(200, {"ok": True})
            return

        match = re.fullmatch(r"api/profiles/(\d+)/clone", resource)
        if match and self.command == "POST":
            data = self._json_body()
            pid = int(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM sub_profiles WHERE id=?", (pid,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "订阅方案不存在。")
                raw_name = data.get("name")
                if isinstance(raw_name, str) and raw_name.strip():
                    new_name = raw_name.strip()[:48]
                else:
                    base_name = f"{row['name']} - 副本"[:44]
                    new_name = base_name
                    idx = 2
                    while conn.execute("SELECT 1 FROM sub_profiles WHERE name=?", (new_name,)).fetchone():
                        new_name = f"{base_name}{idx}"[:48]
                        idx += 1
                stamp = now_iso()
                try:
                    cur = conn.execute(
                        """INSERT INTO sub_profiles
                           (name, token, device, vps_username, source_ids_json, bindings_json, enabled, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                        (
                            new_name,
                            secrets.token_hex(32),
                            row["device"],
                            row["vps_username"],
                            row["source_ids_json"],
                            row["bindings_json"],
                            stamp,
                            stamp,
                        ),
                    )
                    conn.commit()
                    new_row = conn.execute("SELECT * FROM sub_profiles WHERE id=?", (cur.lastrowid,)).fetchone()
                except sqlite3.IntegrityError as exc:
                    raise WebRequestError(409, f"方案名称已存在：{new_name}") from exc
                profile = serialize_sub_profile(new_row)
            self._send_json(201, {"profile": profile})
            return

        match = re.fullmatch(r"api/profiles/(\d+)/rotate", resource)
        if match and self.command == "POST":
            self._require_write_headers()
            pid = int(match.group(1))
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM sub_profiles WHERE id=?", (pid,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "订阅方案不存在。")
                conn.execute(
                    "UPDATE sub_profiles SET token=?, updated_at=? WHERE id=?",
                    (secrets.token_hex(32), now_iso(), pid),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM sub_profiles WHERE id=?", (pid,)).fetchone()
                profile = serialize_sub_profile(row)
            self._send_json(200, {"profile": profile})
            return

        match = re.fullmatch(r"api/profiles/(\d+)/preview", resource)
        if match and self.command == "GET":
            pid = int(match.group(1))
            sub_hub_mod = _load_sub_hub_module()
            with self._admin_connection(token) as (conn, _admin):
                self._require_web_session(conn, token)
                row = conn.execute("SELECT * FROM sub_profiles WHERE id=?", (pid,)).fetchone()
                if row is None:
                    raise WebRequestError(404, "订阅方案不存在。")
                yaml_text, _ = compile_profile_yaml(conn, row, sub_hub_mod, allow_auto_refresh=False)
            self._send_json(200, {"yaml": yaml_text})
            return

        raise WebRequestError(404, "页面或接口不存在。")

    def _handle(self) -> None:
        try:
            self._dispatch()
        except WebRequestError as exc:
            self._error(exc.status, str(exc))
        except ManagerError as exc:
            self._error(400, str(exc))
        except (OSError, sqlite3.Error, subprocess.SubprocessError):
            self._error(500, "服务器处理请求失败。请查看 sb-user-web 服务日志。")

    do_GET = _handle
    do_POST = _handle
    do_PATCH = _handle
    do_DELETE = _handle


def create_web_server(port: int = WEB_PORT, host: str = WEB_HOST) -> SbUserWebServer:
    return SbUserWebServer((host, port), AdminWebHandler)


def cmd_web(args: argparse.Namespace) -> None:
    if not 1 <= args.port <= 65535:
        raise ManagerError("网页服务端口必须在 1-65535 之间。")
    if not ADMIN_PAGE_PATH.is_file():
        raise ManagerError(f"管理员页面文件不存在：{ADMIN_PAGE_PATH}")
    with contextlib.closing(connect()):
        pass
    server = create_web_server(args.port)
    print(f"管理员网页服务正在监听 {WEB_HOST}:{args.port}", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sb-user", description="sing-box Hysteria2/TUIC 多用户与流量管理")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="初始化数据库与计数规则")
    add = sub.add_parser("add", help="创建用户；第一个用户自动成为管理员")
    add.add_argument("username")
    add.add_argument("quota_gb", help="流量额度，单位 GB；0 表示不限量")
    sub.add_parser("list", help="列出全部用户和总流量")
    show = sub.add_parser("show", help="查看用户、密码和订阅 URL")
    show.add_argument("username")
    quota = sub.add_parser("quota", help="修改用户流量额度")
    quota.add_argument("username")
    quota.add_argument("quota_gb")
    reset = sub.add_parser("reset", help="清零用户累计流量")
    reset.add_argument("username")
    enable = sub.add_parser("enable", help="启用用户")
    enable.add_argument("username")
    disable = sub.add_parser("disable", help="停用用户")
    disable.add_argument("username")
    delete = sub.add_parser("delete", help="删除用户")
    delete.add_argument("username")
    delete.add_argument("--yes", action="store_true")
    rotate_token = sub.add_parser("rotate-token", help="轮换订阅 URL")
    rotate_token.add_argument("username")
    rotate_password = sub.add_parser("rotate-password", help="轮换 Hysteria2/TUIC 密码")
    rotate_password.add_argument("username")
    sub.add_parser("collect", help=argparse.SUPPRESS)
    sub.add_parser("cleanup", help=argparse.SUPPRESS)
    sub.add_parser("render", help="重建全部用户配置")
    sub.add_parser("reset-web-password", help="重置管理网页的管理员账号和密码")
    web = sub.add_parser("web", help="运行仅限本机访问的管理员网页后端")
    web.add_argument("--port", type=int, default=WEB_PORT)
    return parser


def main() -> int:
    os.umask(0o077)
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "web":
            cmd_web(args)
            return 0
        with process_lock():
            with connect() as conn:
                handlers = {
                    "init": cmd_init,
                    "add": cmd_add,
                    "list": cmd_list,
                    "show": cmd_show,
                    "quota": cmd_quota,
                    "reset": cmd_reset,
                    "enable": lambda c, a: cmd_toggle(c, a, True),
                    "disable": lambda c, a: cmd_toggle(c, a, False),
                    "delete": cmd_delete,
                    "rotate-token": lambda c, a: cmd_rotate(c, a, "token"),
                    "rotate-password": lambda c, a: cmd_rotate(c, a, "password"),
                    "collect": cmd_collect,
                    "cleanup": cmd_cleanup,
                    "render": cmd_render,
                    "reset-web-password": cmd_reset_web_password,
                }
                handlers[args.command](conn, args)
        return 0
    except (ManagerError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

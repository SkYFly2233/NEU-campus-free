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
ADMIN_SESSION_TTL_SECONDS = 7 * 24 * 3600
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
    conn.execute(
        "INSERT OR IGNORE INTO meta(key,value) VALUES (?,?)",
        (SERVER_QUOTA_META_KEY, str(DEFAULT_SERVER_MONTHLY_QUOTA)),
    )
    conn.execute(
        "INSERT OR IGNORE INTO meta(key,value) VALUES (?,?)",
        (TRAFFIC_MONTH_META_KEY, current_traffic_month()),
    )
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
    seen: set[tuple[int, str]] = set()
    pattern = re.compile(r"^\[[0-9]+:([0-9]+)\].*--comment\s+\"?SBU:([0-9]+):(up|down)\"?")
    for tool in ("iptables-save", "ip6tables-save"):
        if not command_exists(tool):
            continue
        result = run([tool, "-c", "-t", "filter"], check=False, capture=True)
        for line in result.stdout.splitlines():
            match = pattern.search(line)
            if not match:
                continue
            count, user_id, direction = int(match.group(1)), int(match.group(2)), match.group(3)
            totals.setdefault(user_id, {"up": 0, "down": 0})[direction] += count
            seen.add((user_id, direction))
    return totals, seen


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
        print(f"管理网页：{admin_page_link(row)}")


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
    return {
        "admin": admin["username"],
        "refreshed_at": now_iso(),
        "traffic_month": current_traffic_month(),
        "server_monthly_quota_bytes": monthly_quota,
        "server_monthly_quota_tb": round(monthly_quota / TIB, 6),
        "server_monthly_remaining_bytes": max(monthly_quota - total_used, 0),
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


class SbUserWebServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class AdminWebHandler(http.server.BaseHTTPRequestHandler):
    server_version = "sb-user-admin"
    sys_version = ""
    max_body_bytes = 4096
    route_re = re.compile(
        r"^/user/([a-f0-9]{64})/(page|clash-campus-free|proxies|api(?:/.*)?)$"
    )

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

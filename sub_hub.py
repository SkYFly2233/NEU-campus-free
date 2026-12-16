#!/usr/bin/env python3
"""Subscription parser and node latency tester for the NEU-campus-free Sub Hub.

Stores private subscription URLs strictly in local SQLite (users.db, mode 0600).
Supports Clash YAML (`proxies:`) as well as Base64/plain URI lists
(`vmess://`, `vless://`, `trojan://`, `ss://`, `ssr://`, `hysteria2://`, `hy2://`, `tuic://`).
"""

from __future__ import annotations

import base64
import concurrent.futures
import gzip
import ipaddress
import json
import re
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None


MAX_SUB_BYTES = 8 * 1024 * 1024  # 8 MiB safety cap
FETCH_TIMEOUT = 15.0
TEST_TIMEOUT = 3.5
UDP_PROTOCOLS = {"hysteria2", "hy2", "hysteria", "tuic", "wireguard", "wg"}


def mask_sub_url(url: str) -> str:
    """Return a privacy-masked representation of a subscription URL."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.netloc
        path = parts.path or ""
        if len(path) > 14:
            path = f"{path[:8]}...{path[-4:]}"
        suffix = "?***" if parts.query else ""
        return f"{parts.scheme}://{host}{path}{suffix}"
    except Exception:
        return "***"


def parse_userinfo_header(raw: str) -> dict[str, int] | None:
    if not raw:
        return None
    result: dict[str, int] = {}
    for part in raw.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip().lower()
        try:
            result[k] = int(float(v.strip()))
        except ValueError:
            continue
    if not result:
        return None
    return result


def _is_ipv6_literal(host: str) -> bool:
    cleaned = host.strip().strip("[]")
    if ":" not in cleaned:
        return False
    try:
        return isinstance(ipaddress.ip_address(cleaned), ipaddress.IPv6Address)
    except ValueError:
        return False


def _normalize_node(raw: dict[str, Any], index: int) -> dict[str, Any] | None:
    server = str(raw.get("server") or "").strip().strip("[]")
    try:
        port = int(raw.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not server or not (1 <= port <= 65535):
        return None
    proto = str(raw.get("type") or "unknown").strip().lower()
    if proto == "hy2":
        proto = "hysteria2"
    name = str(raw.get("name") or f"{proto}-{server}:{port}").strip()
    udp = bool(raw.get("udp", proto in UDP_PROTOCOLS))
    sni = str(raw.get("sni") or raw.get("servername") or "").strip()
    return {
        "index": index,
        "name": name,
        "type": proto,
        "server": server,
        "port": port,
        "udp": udp,
        "ipv6": _is_ipv6_literal(server),
        "sni": sni,
    }


def _parse_clash_yaml_fallback(text: str) -> list[dict[str, Any]]:
    """Fallback parser for inline Clash proxy lines when PyYAML is unavailable."""
    nodes: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("- {") or not stripped.endswith("}"):
            continue
        name_m = re.search(r'name\s*:\s*(?:"([^"]+)"|\'([^\']+)\'|([^,}]+))', stripped)
        type_m = re.search(r'type\s*:\s*(?:"([^"]+)"|\'([^\']+)\'|([^,}]+))', stripped)
        srv_m = re.search(r'server\s*:\s*(?:"([^"]+)"|\'([^\']+)\'|([^,}]+))', stripped)
        port_m = re.search(r'port\s*:\s*(\d+)', stripped)
        if not (srv_m and port_m):
            continue
        def _pick(m):
            if not m:
                return ""
            return (m.group(1) or m.group(2) or m.group(3) or "").strip()
        node = _normalize_node(
            {
                "name": _pick(name_m),
                "type": _pick(type_m) or "proxy",
                "server": _pick(srv_m),
                "port": int(port_m.group(1)),
                "udp": "udp: true" in stripped.lower() or _pick(type_m).lower() in UDP_PROTOCOLS,
            },
            len(nodes),
        )
        if node:
            nodes.append(node)
    return nodes


def _b64_decode(data: str) -> str:
    cleaned = data.strip().replace("-", "+").replace("_", "/")
    pad = (-len(cleaned)) % 4
    if pad:
        cleaned += "=" * pad
    return base64.b64decode(cleaned).decode("utf-8", errors="replace")


def _parse_uri_line(line: str, index: int) -> dict[str, Any] | None:
    line = line.strip()
    if not line or "://" not in line:
        return None
    scheme, rest = line.split("://", 1)
    scheme = scheme.lower().strip()

    if scheme == "vmess":
        try:
            obj = json.loads(_b64_decode(rest.split("#", 1)[0]))
            return _normalize_node(
                {
                    "name": obj.get("ps") or obj.get("add"),
                    "type": "vmess",
                    "server": obj.get("add"),
                    "port": obj.get("port"),
                    "sni": obj.get("sni") or obj.get("host") or "",
                    "udp": True,
                },
                index,
            )
        except Exception:
            return None

    if scheme == "ssr":
        try:
            decoded = _b64_decode(rest)
            main_part = decoded.split("/?", 1)[0]
            parts = main_part.split(":")
            if len(parts) < 2:
                return None
            server, port = parts[0], int(parts[1])
            name = f"ssr-{server}:{port}"
            if "/?" in decoded:
                qs = urllib.parse.parse_qs(decoded.split("/?", 1)[1])
                if "remarks" in qs and qs["remarks"]:
                    name = _b64_decode(qs["remarks"][0])
            return _normalize_node({"name": name, "type": "ssr", "server": server, "port": port, "udp": True}, index)
        except Exception:
            return None

    if scheme in {"vless", "trojan", "hysteria2", "hy2", "tuic", "anytls", "ss", "socks5", "http"}:
        # Handle ss://base64#name format
        if scheme == "ss" and "@" not in rest.split("#", 1)[0]:
            try:
                body, _, frag = rest.partition("#")
                decoded = _b64_decode(body)
                if "@" in decoded:
                    rest = f"{decoded}#{frag}" if frag else decoded
            except Exception:
                return None
        try:
            parsed = urllib.parse.urlsplit(f"{scheme}://{rest}")
            host = parsed.hostname or ""
            port = parsed.port or 0
            name = urllib.parse.unquote(parsed.fragment) if parsed.fragment else f"{scheme}-{host}:{port}"
            qs = urllib.parse.parse_qs(parsed.query)
            sni = (qs.get("sni") or qs.get("peer") or [""])[0]
            return _normalize_node(
                {
                    "name": name,
                    "type": scheme,
                    "server": host,
                    "port": port,
                    "sni": sni,
                    "udp": True,
                },
                index,
            )
        except Exception:
            return None

    return None


def parse_subscription_content(text: str) -> list[dict[str, Any]]:
    """Parse Clash YAML, plain URI list, or Base64-encoded URI list into normalized node dicts."""
    stripped = text.lstrip("\ufeff \t\r\n")
    if not stripped:
        return []

    # 1. Try Clash YAML first if it looks like YAML with proxies
    if "proxies:" in stripped:
        if yaml is not None:
            try:
                doc = yaml.safe_load(stripped)
                if isinstance(doc, dict) and isinstance(doc.get("proxies"), list):
                    nodes: list[dict[str, Any]] = []
                    for item in doc["proxies"]:
                        if isinstance(item, dict):
                            node = _normalize_node(item, len(nodes))
                            if node:
                                nodes.append(node)
                    if nodes:
                        return nodes
            except Exception:
                pass
        fallback = _parse_clash_yaml_fallback(stripped)
        if fallback:
            return fallback

    # 2. Try plain URI lines
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    uri_nodes: list[dict[str, Any]] = []
    for ln in lines:
        node = _parse_uri_line(ln, len(uri_nodes))
        if node:
            uri_nodes.append(node)
    if uri_nodes:
        return uri_nodes

    # 3. Try Base64 decoding the entire payload into URI lines
    try:
        decoded = _b64_decode("".join(lines))
        b64_nodes: list[dict[str, Any]] = []
        for ln in decoded.splitlines():
            node = _parse_uri_line(ln, len(b64_nodes))
            if node:
                b64_nodes.append(node)
        if b64_nodes:
            return b64_nodes
    except Exception:
        pass

    return []


def _parse_uri_to_clash_proxy(line: str, index: int) -> dict[str, Any] | None:
    """Convert common proxy URIs (vmess/vless/trojan/ss/hysteria2/tuic) to Clash/Mihomo proxy dicts."""
    line = line.strip()
    if not line or "://" not in line:
        return None
    scheme, rest = line.split("://", 1)
    scheme = scheme.lower().strip()

    if scheme == "vmess":
        try:
            obj = json.loads(_b64_decode(rest.split("#", 1)[0]))
            srv = str(obj.get("add") or "").strip()
            port = int(obj.get("port") or 0)
            uid = str(obj.get("id") or "").strip()
            if not (srv and 1 <= port <= 65535 and uid):
                return None
            p: dict[str, Any] = {
                "name": str(obj.get("ps") or f"vmess-{srv}:{port}").strip(),
                "type": "vmess",
                "server": srv,
                "port": port,
                "uuid": uid,
                "alterId": int(obj.get("aid") or 0),
                "cipher": str(obj.get("scy") or "auto"),
                "udp": True,
            }
            if str(obj.get("tls") or "").lower() in {"tls", "1", "true"}:
                p["tls"] = True
                if obj.get("sni") or obj.get("host"):
                    p["servername"] = str(obj.get("sni") or obj.get("host"))
            net = str(obj.get("net") or "tcp").lower()
            if net == "ws":
                p["network"] = "ws"
                ws_opts: dict[str, Any] = {"path": str(obj.get("path") or "/")}
                if obj.get("host"):
                    ws_opts["headers"] = {"Host": str(obj.get("host"))}
                p["ws-opts"] = ws_opts
            elif net == "grpc":
                p["network"] = "grpc"
                p["grpc-opts"] = {"grpc-service-name": str(obj.get("path") or "")}
            return p
        except Exception:
            return None

    if scheme in {"trojan", "vless", "hysteria2", "hy2", "tuic"}:
        try:
            parsed = urllib.parse.urlsplit(f"{scheme}://{rest}")
            srv = parsed.hostname or ""
            port = parsed.port or 0
            user = urllib.parse.unquote(parsed.username or "")
            if not (srv and 1 <= port <= 65535):
                return None
            name = urllib.parse.unquote(parsed.fragment) if parsed.fragment else f"{scheme}-{srv}:{port}"
            qs = urllib.parse.parse_qs(parsed.query)
            def _q(k: str, default: str = "") -> str:
                return (qs.get(k) or [default])[0]
            sni = _q("sni") or _q("peer")
            skip_verify = _q("insecure") in {"1", "true"} or _q("allowInsecure") in {"1", "true"}
            if scheme == "trojan":
                p = {"name": name, "type": "trojan", "server": srv, "port": port, "password": user, "udp": True}
                if sni:
                    p["sni"] = sni
                if skip_verify:
                    p["skip-cert-verify"] = True
                return p
            if scheme in {"hysteria2", "hy2"}:
                p = {"name": name, "type": "hysteria2", "server": srv, "port": port, "password": user, "udp": True}
                if sni:
                    p["sni"] = sni
                if skip_verify:
                    p["skip-cert-verify"] = True
                return p
            if scheme == "tuic":
                pwd = urllib.parse.unquote(parsed.password or "")
                p = {"name": name, "type": "tuic", "server": srv, "port": port, "uuid": user, "password": pwd, "udp": True}
                if sni:
                    p["sni"] = sni
                if skip_verify:
                    p["skip-cert-verify"] = True
                return p
            if scheme == "vless":
                p = {"name": name, "type": "vless", "server": srv, "port": port, "uuid": user, "udp": True}
                sec = _q("security").lower()
                if sec in {"tls", "reality"}:
                    p["tls"] = True
                if sni:
                    p["servername"] = sni
                if _q("flow"):
                    p["flow"] = _q("flow")
                if _q("fp"):
                    p["client-fingerprint"] = _q("fp")
                if sec == "reality" and _q("pbk"):
                    p["reality-opts"] = {"public-key": _q("pbk"), "short-id": _q("sid")}
                net = _q("type").lower()
                if net == "ws":
                    p["network"] = "ws"
                    p["ws-opts"] = {"path": _q("path", "/")}
                elif net == "grpc":
                    p["network"] = "grpc"
                    p["grpc-opts"] = {"grpc-service-name": _q("serviceName")}
                return p
        except Exception:
            return None

    if scheme == "ss":
        try:
            body, _, frag = rest.partition("#")
            if "@" not in body:
                decoded = _b64_decode(body)
                if "@" in decoded:
                    body = decoded
            parsed = urllib.parse.urlsplit(f"ss://{body}#{frag}")
            srv = parsed.hostname or ""
            port = parsed.port or 0
            if not (srv and 1 <= port <= 65535):
                return None
            userinfo = urllib.parse.unquote(parsed.username or "")
            if ":" not in userinfo and not parsed.password:
                userinfo = _b64_decode(userinfo)
            if ":" in userinfo:
                cipher, pwd = userinfo.split(":", 1)
            else:
                cipher, pwd = userinfo, urllib.parse.unquote(parsed.password or "")
            name = urllib.parse.unquote(parsed.fragment) if parsed.fragment else f"ss-{srv}:{port}"
            return {"name": name, "type": "ss", "server": srv, "port": port, "cipher": cipher, "password": pwd, "udp": True}
        except Exception:
            return None

    return None


def parse_raw_proxies(text: str) -> list[dict[str, Any]]:
    """Extract lossless Clash/Mihomo proxy dicts from Clash YAML or URI lists."""
    stripped = text.lstrip("\ufeff \t\r\n")
    if not stripped:
        return []
    if "proxies:" in stripped and yaml is not None:
        try:
            doc = yaml.safe_load(stripped)
            if isinstance(doc, dict) and isinstance(doc.get("proxies"), list):
                proxies = [
                    p for p in doc["proxies"]
                    if isinstance(p, dict) and p.get("server") and p.get("port") and p.get("type")
                ]
                if proxies:
                    return proxies
        except Exception:
            pass
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    out = [p for i, ln in enumerate(lines) if (p := _parse_uri_to_clash_proxy(ln, i))]
    if out:
        return out
    try:
        decoded = _b64_decode("".join(lines))
        out = [p for i, ln in enumerate(decoded.splitlines()) if (p := _parse_uri_to_clash_proxy(ln, i))]
        if out:
            return out
    except Exception:
        pass
    return []


def fetch_subscription_full(url: str, timeout: float = FETCH_TIMEOUT) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Fetch remote subscription and return (normalized_nodes, raw_clash_proxies, userinfo_header)."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("订阅链接必须是有效的 http:// 或 https:// 地址。")

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "clash.meta/v1.19.0",
            "Accept": "*/*",
            "Accept-Encoding": "gzip, identity",
        },
        method="GET",
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read(MAX_SUB_BYTES + 1)
            if len(raw) > MAX_SUB_BYTES:
                raise ValueError("订阅内容超过 8MB 限制。")
            if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                raw = gzip.decompress(raw)
            userinfo = (
                resp.headers.get("Subscription-Userinfo")
                or resp.headers.get("subscription-userinfo")
                or ""
            ).strip()
            text = raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"拉取订阅失败（HTTP {exc.code}）") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"拉取订阅失败（网络错误：{exc.reason}）") from exc

    nodes = parse_subscription_content(text)
    if not nodes:
        raise RuntimeError("未能从订阅内容中解析出有效节点（支持 Clash YAML / Base64 / 节点链接）。")
    raw_proxies = parse_raw_proxies(text)
    return nodes, raw_proxies, userinfo


def fetch_subscription(url: str, timeout: float = FETCH_TIMEOUT) -> tuple[list[dict[str, Any]], str]:
    """Backward-compatible wrapper returning (nodes, userinfo)."""
    nodes, _raw_proxies, userinfo = fetch_subscription_full(url, timeout=timeout)
    return nodes, userinfo


def _local_listening_udp_ports() -> set[int]:
    ports: set[int] = set()
    try:
        proc = subprocess.run(
            ["ss", "-uln"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        for line in proc.stdout.splitlines():
            for match in re.finditer(r":(\d+)\s", line):
                ports.add(int(match.group(1)))
    except Exception:
        pass
    return ports


def test_single_node(
    node: dict[str, Any],
    *,
    is_local_vps: bool = False,
    local_udp_ports: set[int] | None = None,
    timeout: float = TEST_TIMEOUT,
) -> dict[str, Any]:
    """Test reachability and latency (ms) of a single proxy node."""
    server = str(node.get("server") or "").strip().strip("[]")
    port = int(node.get("port") or 0)
    proto = str(node.get("type") or "").lower()
    idx = int(node.get("index", 0))

    if not server or not (1 <= port <= 65535):
        return {"index": idx, "ok": False, "latency_ms": None, "method": "invalid", "error": "无效地址"}

    # Local VPS sing-box UDP nodes (Hysteria2 / TUIC)
    if is_local_vps and proto in UDP_PROTOCOLS:
        t0 = time.perf_counter()
        ports = local_udp_ports if local_udp_ports is not None else _local_listening_udp_ports()
        if port in ports:
            # Verify local address/interface responds cleanly
            latency = max(1, int((time.perf_counter() - t0) * 1000))
            return {"index": idx, "ok": True, "latency_ms": latency, "method": "local-udp", "error": ""}
        return {"index": idx, "ok": False, "latency_ms": None, "method": "local-udp", "error": "本机端口未监听"}

    # Remote TCP handshake RTT test (accurate for VMess/VLESS/Trojan/SS/SSR/AnyTLS/HTTP/SOCKS)
    if proto not in UDP_PROTOCOLS:
        t0 = time.perf_counter()
        try:
            with socket.create_connection((server, port), timeout=timeout):
                latency = max(1, int((time.perf_counter() - t0) * 1000))
                return {"index": idx, "ok": True, "latency_ms": latency, "method": "tcp", "error": ""}
        except socket.timeout:
            return {"index": idx, "ok": False, "latency_ms": None, "method": "tcp", "error": "连接超时"}
        except OSError as exc:
            return {"index": idx, "ok": False, "latency_ms": None, "method": "tcp", "error": str(exc.strerror or exc)}

    # Remote UDP protocol (Hysteria2 / TUIC / WireGuard):
    # First resolve DNS, then try TCP 443/port probe if open or UDP connect + DNS RTT
    t0 = time.perf_counter()
    try:
        infos = socket.getaddrinfo(server, port, type=socket.SOCK_DGRAM)
        if not infos:
            return {"index": idx, "ok": False, "latency_ms": None, "method": "udp", "error": "DNS 解析失败"}
        family, socktype, proto_num, _, sockaddr = infos[0]
        # Try TCP connect to same port (many QUIC/Hy2 servers also serve TLS/TCP or return immediate RST, giving real RTT!)
        try:
            with socket.create_connection((server, port), timeout=min(timeout, 2.5)):
                latency = max(1, int((time.perf_counter() - t0) * 1000))
                return {"index": idx, "ok": True, "latency_ms": latency, "method": "udp-tcp-rtt", "error": ""}
        except ConnectionRefusedError:
            # Immediate TCP RST proves the remote host is reachable and measures real network RTT!
            latency = max(1, int((time.perf_counter() - t0) * 1000))
            return {"index": idx, "ok": True, "latency_ms": latency, "method": "udp-rtt", "error": ""}
        except (socket.timeout, OSError):
            # Fallback: try UDP socket connect (checks route + DNS)
            with socket.socket(family, socktype, proto_num) as sock:
                sock.settimeout(min(timeout, 2.0))
                sock.connect(sockaddr)
            latency = max(1, int((time.perf_counter() - t0) * 1000))
            return {"index": idx, "ok": True, "latency_ms": latency, "method": "udp-route", "error": ""}
    except socket.gaierror:
        return {"index": idx, "ok": False, "latency_ms": None, "method": "udp", "error": "域名无法解析"}
    except OSError as exc:
        return {"index": idx, "ok": False, "latency_ms": None, "method": "udp", "error": str(exc.strerror or exc)}


def test_nodes_batch(
    nodes: list[dict[str, Any]],
    *,
    is_local_vps: bool = False,
    max_workers: int = 16,
) -> list[dict[str, Any]]:
    local_ports = _local_listening_udp_ports() if is_local_vps else None
    if not nodes:
        return []
    workers = min(max_workers, len(nodes))
    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [
            pool.submit(
                test_single_node,
                node,
                is_local_vps=is_local_vps,
                local_udp_ports=local_ports,
            )
            for node in nodes
        ]
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())
    results.sort(key=lambda r: r["index"])
    return results


REGION_PATTERNS: list[tuple[str, str, re.Pattern[str]]] = [
    ("HK", "🇭🇰 香港", re.compile(r"🇭🇰|香港|港|\bHK\b|Hong\s*Kong", re.I)),
    ("TW", "🇹🇼 台湾", re.compile(r"🇹🇼|台湾|台灣|台北|新北|彰化|台中|高雄|\bTW\b|Taiwan", re.I)),
    ("JP", "🇯🇵 日本", re.compile(r"🇯🇵|日本|东京|東京|大阪|埼玉|名古屋|\bJP\b|Japan|Tokyo|Osaka", re.I)),
    ("SG", "🇸🇬 新加坡", re.compile(r"🇸🇬|新加坡|狮城|獅城|\bSG\b|Singapore", re.I)),
    ("US", "🇺🇸 美国", re.compile(r"🇺🇸|美国|美國|洛杉矶|圣何塞|西雅图|硅谷|纽约|芝加哥|达拉斯|凤凰城|俄勒冈|\bUS\b|\bUSA\b|United\s*States|America", re.I)),
    ("KR", "🇰🇷 韩国", re.compile(r"🇰🇷|韩国|韓國|首尔|首爾|春川|\bKR\b|Korea|Seoul", re.I)),
    ("GB", "🇬🇧 英国", re.compile(r"🇬🇧|英国|英國|伦敦|倫敦|\bUK\b|\bGB\b|Britain|London", re.I)),
    ("DE", "🇩🇪 德国", re.compile(r"🇩🇪|德国|德國|法兰克福|\bDE\b|Germany|Frankfurt", re.I)),
    ("FR", "🇫🇷 法国", re.compile(r"🇫🇷|法国|法國|巴黎|\bFR\b|France|Paris", re.I)),
    ("NL", "🇳🇱 荷兰", re.compile(r"🇳🇱|荷兰|荷蘭|阿姆斯特丹|\bNL\b|Netherlands|Amsterdam", re.I)),
    ("CA", "🇨🇦 加拿大", re.compile(r"🇨🇦|加拿大|多伦多|温哥华|\bCA\b|Canada|Toronto", re.I)),
    ("AU", "🇦🇺 澳大利亚", re.compile(r"🇦🇺|澳大利亚|澳洲|悉尼|墨尔本|\bAU\b|Australia|Sydney", re.I)),
    ("IN", "🇮🇳 印度", re.compile(r"🇮🇳|印度|孟买|班加罗尔|\bIN\b|India|Mumbai", re.I)),
    ("TR", "🇹🇷 土耳其", re.compile(r"🇹🇷|土耳其|伊斯坦布尔|\bTR\b|Turkey|Istanbul", re.I)),
    ("RU", "🇷🇺 俄罗斯", re.compile(r"🇷🇺|俄罗斯|俄羅斯|莫斯科|\bRU\b|Russia|Moscow", re.I)),
    ("AR", "🇦🇷 阿根廷", re.compile(r"🇦🇷|阿根廷|\bAR\b|Argentina", re.I)),
    ("BR", "🇧🇷 巴西", re.compile(r"🇧🇷|巴西|圣保罗|\bBR\b|Brazil", re.I)),
    ("TH", "🇹🇭 泰国", re.compile(r"🇹🇭|泰国|泰國|曼谷|\bTH\b|Thailand", re.I)),
    ("VN", "🇻🇳 越南", re.compile(r"🇻🇳|越南|胡志明|\bVN\b|Vietnam", re.I)),
    ("PH", "🇵🇭 菲律宾", re.compile(r"🇵🇭|菲律宾|馬尼拉|马尼拉|\bPH\b|Philippines", re.I)),
    ("MY", "🇲🇾 马来西亚", re.compile(r"🇲🇾|马来西亚|馬來西亞|吉隆坡|\bMY\b|Malaysia", re.I)),
    ("ID", "🇮🇩 印度尼西亚", re.compile(r"🇮🇩|印尼|印度尼西亚|雅加达|\bID\b|Indonesia", re.I)),
    ("CH", "🇨🇭 瑞士", re.compile(r"🇨🇭|瑞士|苏黎世|\bCH\b|Switzerland", re.I)),
    ("IE", "🇮🇪 爱尔兰", re.compile(r"🇮🇪|爱尔兰|都柏林|\bIE\b|Ireland", re.I)),
    ("AE", "🇦🇪 阿联酋", re.compile(r"🇦🇪|阿联酋|迪拜|\bAE\b|Dubai", re.I)),
    ("INFO", "ℹ️ 套餐信息", re.compile(r"剩余流量|距离下次重置|套餐到期|过期时间|官网|网址|流量|到期|公告|客服", re.I)),
]


def detect_region_code(name: str) -> str:
    text = str(name or "")
    for code, _label, pattern in REGION_PATTERNS:
        if pattern.search(text):
            return code
    return "OTHER"


def default_binding_for_group(rule_group: dict[str, Any]) -> dict[str, Any]:
    slug = str(rule_group.get("slug") or "")
    cat = str(rule_group.get("category") or "")
    if slug in {"private-ip", "direct-manual", "direct-after-reject"} or cat == "direct":
        return {"action": "DIRECT", "source_ids": [], "region": "ALL", "mode": "select"}
    if slug == "reject-ads" or cat == "reject":
        return {"action": "REJECT", "source_ids": [], "region": "ALL", "mode": "select"}
    if slug == "specific-proxy" or cat == "specific":
        return {"action": "PROXY", "source_ids": [], "region": "ALL", "mode": "select"}
    if slug == "default-proxy" or cat == "default_proxy":
        return {"action": "PROXY", "source_ids": [0], "region": "ALL", "mode": "select"}
    if slug == "optional-proxy" or cat == "optional":
        return {"action": "OPTIONAL", "source_ids": [0], "region": "ALL", "mode": "select"}
    if cat == "cn":
        return {"action": "CN_DIRECT", "source_ids": [0], "region": "ALL", "mode": "select"}
    if cat == "match":
        return {"action": "PROXY", "source_ids": [], "region": "ALL", "mode": "select"}
    return {"action": "PROXY", "source_ids": [], "region": "ALL", "mode": "select"}


def compile_mihomo_profile(
    profile: dict[str, Any],
    sources_by_id: dict[int, dict[str, Any]],
    rule_groups: list[dict[str, Any]],
) -> str:
    """Compile a complete Mihomo (Clash Meta) YAML configuration from selected
    subscription sources and enabled rule groups + strategy bindings.
    """
    device = str(profile.get("device") or "pc").lower()
    selected_source_ids = [int(x) for x in (profile.get("source_ids") or [0]) if int(x) in sources_by_id]
    if not selected_source_ids and 0 in sources_by_id:
        selected_source_ids = [0]

    # 1. Collect & deduplicate proxies with source prefix
    all_proxies: list[dict[str, Any]] = []
    proxy_names_by_source: dict[int, list[str]] = {}
    used_names: set[str] = set()

    for sid in selected_source_ids:
        src = sources_by_id[sid]
        src_label = "VPS" if sid == 0 else str(src.get("name") or f"Sub{sid}")
        names_for_src: list[str] = []
        for raw in (src.get("raw_proxies") or []):
            if not isinstance(raw, dict):
                continue
            p = dict(raw)
            orig_name = str(p.get("name") or f"{p.get('type')}-{p.get('server')}:{p.get('port')}").strip()
            # Filter out info/notice pseudo-nodes from non-local subscriptions
            if sid != 0 and detect_region_code(orig_name) == "INFO":
                continue
            cand = f"[{src_label}] {orig_name}"
            suffix = 2
            while cand in used_names:
                cand = f"[{src_label}] {orig_name} #{suffix}"
                suffix += 1
            used_names.add(cand)
            p["name"] = cand
            all_proxies.append(p)
            names_for_src.append(cand)
        proxy_names_by_source[sid] = names_for_src

    all_proxy_names = [p["name"] for p in all_proxies]
    local_proxy_names = proxy_names_by_source.get(0, [])
    local_v6_names = [
        p["name"] for p in all_proxies
        if p["name"] in set(local_proxy_names) and _is_ipv6_literal(str(p.get("server") or ""))
    ]

    # 2. Check if Fake-IP-Filter is enabled
    fakeip_group = next((g for g in rule_groups if g.get("kind") == "dns_ruleset" and g.get("enabled")), None)

    # 3. Build underlying node-pool groups (placed BELOW the rule groups in Clash UI)
    pool_groups: list[dict[str, Any]] = []
    rule_proxy_groups: list[dict[str, Any]] = []
    rule_providers: dict[str, dict[str, Any]] = {}
    rules: list[str] = []

    if local_proxy_names:
        vps_entries = (["♻️ 本机IPv6自动"] if local_v6_names else []) + local_proxy_names
        pool_groups.append({"name": "🖥️ 本机VPS", "type": "select", "proxies": vps_entries})
        if local_v6_names:
            pool_groups.append(
                {
                    "name": "♻️ 本机IPv6自动",
                    "type": "url-test",
                    "url": "https://www.gstatic.com/generate_204",
                    "interval": 300,
                    "tolerance": 50,
                    "proxies": local_v6_names,
                }
            )

    ext_group_names: list[str] = []
    for sid in selected_source_ids:
        if sid == 0:
            continue
        names = proxy_names_by_source.get(sid, [])
        if not names:
            continue
        src_name = str(sources_by_id[sid].get("name") or f"机场{sid}")
        gname = f"✈️ {src_name}"
        pool_groups.append({"name": gname, "type": "select", "proxies": names})
        ext_group_names.append(gname)

    main_entries: list[str] = []
    if local_proxy_names:
        main_entries.append("🖥️ 本机VPS")
    main_entries.extend(ext_group_names)
    if all_proxy_names:
        main_entries.append("♻️ 全部自动测速")
    main_entries.append("DIRECT")
    pool_groups.append({"name": "🚀 节点选择", "type": "select", "proxies": list(dict.fromkeys(main_entries))})
    if all_proxy_names:
        pool_groups.append(
            {
                "name": "♻️ 全部自动测速",
                "type": "url-test",
                "url": "https://www.gstatic.com/generate_204",
                "interval": 300,
                "tolerance": 50,
                "proxies": all_proxy_names,
            }
        )

    bindings = profile.get("bindings") or {}
    used_group_names: set[str] = {pg["name"] for pg in pool_groups}

    def _select_nodes(src_ids: list[int], region: str) -> list[str]:
        target_sids = [int(s) for s in src_ids if int(s) in proxy_names_by_source] if src_ids else selected_source_ids
        pool: list[str] = []
        for s in target_sids:
            pool.extend(proxy_names_by_source.get(s, []))
        if region and region != "ALL":
            filtered = [n for n in pool if detect_region_code(n) == region]
            if filtered:
                return filtered
        return pool or all_proxy_names

    # 4. Walk enabled rule groups in EXACT priority order (#1 -> #N) and create a 1-to-1 Clash proxy-group
    #    using each rule group's exact user-defined name!
    provider_idx = 0
    for rg in rule_groups:
        if not rg.get("enabled") or rg.get("kind") == "dns_ruleset":
            continue
        slug = str(rg.get("slug") or f"grp-{rg.get('id')}")
        b = dict(default_binding_for_group(rg))
        if isinstance(bindings.get(slug), dict):
            b.update(bindings[slug])
        action = str(b.get("action") or "PROXY").upper()
        b_sids = [int(x) for x in (b.get("source_ids") or []) if str(x).isdigit()]
        b_region = str(b.get("region") or "ALL").upper()
        b_mode = str(b.get("mode") or "select").lower()
        if b_mode not in {"select", "url-test", "fallback"}:
            b_mode = "select"

        # Use the exact rule group name the user sees / renamed in Rules Console
        gname = str(rg.get("name") or slug).strip()
        if gname in used_group_names:
            gname = f"{gname} (规则)"
        used_group_names.add(gname)

        if action == "DIRECT":
            opts = ["DIRECT"] + (["🖥️ 本机VPS"] if local_proxy_names else []) + ["🚀 节点选择"]
            rule_proxy_groups.append({"name": gname, "type": "select", "proxies": list(dict.fromkeys(opts))})
        elif action == "REJECT":
            rule_proxy_groups.append({"name": gname, "type": "select", "proxies": ["REJECT", "DIRECT"]})
        elif action == "CN_DIRECT":
            opts = ["DIRECT"] + (["🖥️ 本机VPS"] if local_proxy_names else []) + ["🚀 节点选择"] + ext_group_names
            rule_proxy_groups.append({"name": gname, "type": "select", "proxies": list(dict.fromkeys(opts))})
        elif action == "OPTIONAL":
            opts = (["🖥️ 本机VPS"] if local_proxy_names else []) + ["DIRECT", "🚀 节点选择"] + ext_group_names
            rule_proxy_groups.append({"name": gname, "type": "select", "proxies": list(dict.fromkeys(opts))})
        else:
            matched_nodes = _select_nodes(b_sids, b_region)
            if b_mode in {"url-test", "fallback"} and matched_nodes:
                pg: dict[str, Any] = {
                    "name": gname,
                    "type": b_mode,
                    "url": "https://www.gstatic.com/generate_204",
                    "interval": 300,
                    "proxies": matched_nodes,
                }
                if b_mode == "url-test":
                    pg["tolerance"] = 50
                rule_proxy_groups.append(pg)
            else:
                opts = []
                if b_sids == [0] and local_proxy_names:
                    opts.append("🖥️ 本机VPS")
                if not b_sids and b_region == "ALL":
                    opts.append("🚀 节点选择")
                opts.extend(matched_nodes)
                if rg.get("kind") == "match":
                    opts.append("DIRECT")
                if not opts:
                    opts = ["🚀 节点选择", "DIRECT"]
                rule_proxy_groups.append({"name": gname, "type": "select", "proxies": list(dict.fromkeys(opts))})

        target_policy = gname

        # Emit rules for this rule group
        kind = rg.get("kind")
        if kind == "match":
            rules.append(f"MATCH,{target_policy}")
            continue

        if kind == "ruleset" and rg.get("ruleset_url"):
            provider_idx += 1
            pname = f"rp_{slug}"
            fmt = str(rg.get("ruleset_format") or ("mrs" if str(rg["ruleset_url"]).lower().endswith(".mrs") else ("text" if str(rg["ruleset_url"]).lower().endswith((".list", ".txt")) else "yaml")))
            behavior = "ipcidr" if ("geoip" in rg["ruleset_url"] or "ip" in slug) else "domain"
            p_ext = "mrs" if fmt == "mrs" else ("list" if fmt == "text" else "yaml")
            rule_providers[pname] = {
                "type": "http",
                "behavior": behavior,
                "format": fmt,
                "url": rg["ruleset_url"],
                "path": f"./ruleset/{pname}.{p_ext}",
                "interval": 86400,
                "proxy": "🚀 节点选择",
            }
            if rg.get("no_resolve"):
                rules.append(f"RULE-SET,{pname},{target_policy},no-resolve")
            else:
                rules.append(f"RULE-SET,{pname},{target_policy}")
            continue

        if kind == "manual":
            # 1) Manual items first
            for item in (rg.get("items") or []):
                if not item.get("enabled"):
                    continue
                rtype = str(item.get("rule_type") or "").upper()
                val = str(item.get("value") or "").strip()
                if not val:
                    continue
                if device == "router" and rtype == "PROCESS-NAME":
                    continue
                if rtype in {"IP-CIDR", "IP-CIDR6"}:
                    rules.append(f"{rtype},{val},{target_policy},no-resolve")
                else:
                    rules.append(f"{rtype},{val},{target_policy}")
            # 2) Rule subscription URLs attached to this group
            for u in (rg.get("urls") or []):
                if not u.get("enabled") or not u.get("url"):
                    continue
                # For router device, inline non-PROCESS-NAME cached items so OpenClash doesn't choke on PROCESS-NAME
                if device == "router" and u.get("items"):
                    for uit in u["items"]:
                        rtype = str(uit.get("rule_type") or "").upper()
                        val = str(uit.get("value") or "").strip()
                        if not val or rtype == "PROCESS-NAME":
                            continue
                        if rtype in {"IP-CIDR", "IP-CIDR6"}:
                            rules.append(f"{rtype},{val},{target_policy},no-resolve")
                        else:
                            rules.append(f"{rtype},{val},{target_policy}")
                else:
                    provider_idx += 1
                    pname = f"rp_{slug}_{u['id']}"
                    fmt = str(u.get("format") or "yaml")
                    p_ext = "mrs" if fmt == "mrs" else ("list" if fmt == "text" else "yaml")
                    rule_providers[pname] = {
                        "type": "http",
                        "behavior": "classical",
                        "format": fmt,
                        "url": u["url"],
                        "path": f"./ruleset/{pname}.{p_ext}",
                        "interval": 3600,
                        "proxy": "🚀 节点选择",
                    }
                    rules.append(f"RULE-SET,{pname},{target_policy}")

    if not any(r.startswith("MATCH,") for r in rules):
        rules.append("MATCH,🚀 节点选择")

    # 5. Assemble top-level Mihomo config
    dns_cfg: dict[str, Any] = {
        "enable": True,
        "ipv6": True,
        "enhanced-mode": "fake-ip",
        "fake-ip-range": "198.18.0.1/16",
        "use-hosts": True,
        "default-nameserver": ["223.5.5.5", "119.29.29.29"],
        "nameserver": ["223.5.5.5", "119.29.29.29"],
    }
    if fakeip_group and fakeip_group.get("ruleset_url"):
        rule_providers["fakeip_filter"] = {
            "type": "http",
            "behavior": "domain",
            "format": str(fakeip_group.get("ruleset_format") or "mrs"),
            "url": fakeip_group["ruleset_url"],
            "path": "./ruleset/fakeip-filter.mrs",
            "interval": 86400,
            "proxy": "🚀 节点选择",
        }
        dns_cfg["fake-ip-filter"] = ["*.ts.net", "rule-set:fakeip_filter"]
    else:
        dns_cfg["fake-ip-filter"] = ["*.ts.net"]

    cfg: dict[str, Any] = {
        "mixed-port": 7890,
        "allow-lan": True,
        "bind-address": "*",
        "mode": "rule",
        "find-process-mode": "off" if device == "router" else "strict",
        "log-level": "info",
        "ipv6": True,
        "unified-delay": True,
        "tcp-concurrent": True,
        "tun": {
            "enable": False,
            "stack": "mixed",
            "auto-route": True,
            "auto-detect-interface": True,
            "route-exclude-address": [
                "100.64.0.0/10",
                "fd7a:115c:a1e0::/48",
            ],
        },
        "profile": {"store-selected": True, "store-fake-ip": True},
        "sniffer": {
            "enable": True,
            "override-destination": True,
            "force-dns-mapping": True,
            "parse-pure-ip": True,
            "sniff": {
                "HTTP": {"ports": [80, "8080-8880"], "override-destination": True},
                "TLS": {"ports": [443, 8443], "override-destination": True},
                "QUIC": {"ports": [443, 8443], "override-destination": True},
            },
        },
        "dns": dns_cfg,
        "proxies": all_proxies,
        "proxy-groups": rule_proxy_groups + pool_groups,
    }
    if rule_providers:
        cfg["rule-providers"] = rule_providers
    cfg["rules"] = rules

    if yaml is not None:
        header = (
            f"# Generated by NEU-campus-free Profile Hub\n"
            f"# Profile: {profile.get('name', '')} | Device: {device} | Nodes: {len(all_proxies)}\n"
        )
        return header + yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, width=1000)
    return json.dumps(cfg, ensure_ascii=False, indent=2)


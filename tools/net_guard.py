"""Centralized outbound network & SSRF protection (defense-in-depth).

Guards all agent-accessible HTTP/RSS/Web/Webhook/Mail calls against:
- Non-HTTP(S) schemes (file://, gopher://, ftp://, data://)
- Loopback, RFC1918 private networks, link-local / Cloud Metadata (169.254.169.254,
  metadata.google.internal, fd00:ec2::254), CGNAT (100.64.0.0/10), multicast, reserved,
  and IPv4-mapped IPv6 bypasses (::ffff:169.254.169.254, ::ffff:127.0.0.1)
- Open-redirect SSRF bypasses (each 3xx hop is re-validated before connecting)
- Arbitrary internal webhook probing for Discord & Slack connectors
"""
from __future__ import annotations

import ipaddress
import os
import socket
from urllib.parse import urljoin, urlparse

_CLOUD_METADATA_HOSTS = {
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
    "instance-data.ec2.internal",
    "169.254.169.254",
    "169.254.170.2",
    "fd00:ec2::254",
}

_LOCAL_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "0.0.0.0",
}

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_METADATA_NET = ipaddress.ip_network("169.254.0.0/16")
_AWS_V6_META = ipaddress.ip_address("fd00:ec2::254")

_DISCORD_WEBHOOK_HOSTS = {
    "discord.com",
    "discordapp.com",
    "canary.discord.com",
    "ptb.discord.com",
}

_SLACK_WEBHOOK_HOSTS = {
    "hooks.slack.com",
    "hooks.gov-slack.com",
}

REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 5


def _allow_private_override() -> bool:
    return (os.getenv("ALLOW_PRIVATE_NETWORK_TOOLS") or "").strip().lower() in ("1", "true", "yes")


def _normalize_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address):
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def is_metadata_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = _normalize_ip(ip_obj)
    if isinstance(ip, ipaddress.IPv4Address):
        return ip in _METADATA_NET
    return ip == _AWS_V6_META or ip.is_link_local


def is_blocked_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IP must NEVER be reached by untrusted public web/HTTP tools."""
    ip = _normalize_ip(ip_obj)
    if is_metadata_ip(ip):
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return True
    return bool(
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _resolve_host_ips(host: str) -> tuple[list[ipaddress.IPv4Address | ipaddress.IPv6Address], str | None]:
    clean = (host or "").strip().strip("[]").rstrip(".").lower()
    if not clean:
        return [], "Thiếu tên miền đích."
    # Literal IP fast-path (also catches IPv4-mapped IPv6 literals)
    try:
        return [ipaddress.ip_address(clean)], None
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(clean, None, type=socket.SOCK_STREAM)
    except OSError:
        return [], f"Không phân giải được tên miền '{clean}'."
    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            ips.append(ipaddress.ip_address(raw_ip))
        except ValueError:
            continue
    if not ips:
        return [], f"Không tìm thấy địa chỉ IP hợp lệ cho '{clean}'."
    return ips, None


def validate_public_host(host: str, *, allow_local: bool = False) -> str | None:
    """Validate a hostname or IP (used for IMAP/SMTP/LLM/URL checks)."""
    clean = (host or "").strip().strip("[]").rstrip(".").lower()
    if not clean:
        return "Thiếu địa chỉ máy chủ đích."
    if any(c in clean for c in ("\r", "\n", " ", "\t")):
        return "Địa chỉ máy chủ chứa ký tự không hợp lệ."
    if clean in _CLOUD_METADATA_HOSTS:
        return "Không được phép kết nối tới địa chỉ metadata cloud."

    effective_allow_local = allow_local or _allow_private_override()
    if clean.endswith(".internal") and not (effective_allow_local and clean == "host.docker.internal"):
        return "Không được phép kết nối tới địa chỉ nội bộ (.internal)."

    if not effective_allow_local and (clean in _LOCAL_HOSTNAMES or clean.endswith(".local") or clean.endswith(".localhost")):
        return "Không được phép gọi tới địa chỉ nội bộ (localhost/LAN)."

    ips, err = _resolve_host_ips(clean)
    if err:
        return err

    for ip in ips:
        if is_metadata_ip(ip):
            return "Không được phép kết nối tới địa chỉ metadata nội bộ (link-local)."
        if not effective_allow_local and is_blocked_public_ip(ip):
            return "Không được phép gọi tới địa chỉ mạng nội bộ hoặc loopback."
    return None


def validate_public_url(url: str, *, allow_local: bool = False) -> str | None:
    """Validate an HTTP(S) URL against SSRF (scheme, credentials, hostname, resolved IPs)."""
    u = (url or "").strip()
    if not u:
        return "Địa chỉ URL không được để trống."
    if any(c in u for c in ("\r", "\n")):
        return "Địa chỉ URL chứa ký tự không hợp lệ."
    parsed = urlparse(u)
    if parsed.scheme.lower() not in ("http", "https"):
        return "Địa chỉ URL phải bắt đầu bằng http:// hoặc https://"
    if not parsed.hostname:
        return "Địa chỉ URL thiếu tên miền hợp lệ."
    return validate_public_host(parsed.hostname, allow_local=allow_local)


def resolve_redirect_url(current_url: str, location: str, *, allow_local: bool = False) -> tuple[str | None, str | None]:
    """Resolve a 3xx Location header and re-validate the target URL against SSRF."""
    nxt = urljoin(current_url, (location or "").strip())
    err = validate_public_url(nxt, allow_local=allow_local)
    if err:
        return None, f"Chuyển hướng (redirect) bị chặn vì lý do an toàn: {err}"
    return nxt, None


def validate_webhook_url(provider: str, url: str) -> str | None:
    """Lock Discord & Slack webhook URLs to official HTTPS domains and webhook paths."""
    u = (url or "").strip()
    if not u or any(c in u for c in ("\r", "\n")):
        return "Thiếu địa chỉ Webhook hợp lệ."
    parsed = urlparse(u)
    if parsed.scheme.lower() != "https":
        return "Webhook URL phải dùng giao thức bảo mật https://"
    host = (parsed.hostname or "").rstrip(".").lower()
    path = parsed.path or ""

    p = (provider or "").strip().lower()
    if p in ("discord", "discord_webhook"):
        if host not in _DISCORD_WEBHOOK_HOSTS or not path.startswith("/api/webhooks/"):
            return (
                "Địa chỉ Discord Webhook không hợp lệ — phải có dạng "
                "https://discord.com/api/webhooks/..."
            )
    elif p in ("slack", "slack_webhook"):
        if host not in _SLACK_WEBHOOK_HOSTS or not path.startswith("/services/"):
            return (
                "Địa chỉ Slack Webhook không hợp lệ — phải có dạng "
                "https://hooks.slack.com/services/..."
            )
    else:
        return validate_public_url(u)
    return None

"""VPN Gate's server list and the safety filter for it, for the download site (make_server_page.py)."""
from __future__ import annotations

import base64
import csv
import io
import re
import urllib.request
from dataclasses import dataclass

SERVER_LIST_URL = "https://www.vpngate.net/api/iphone/"
VPNGATE_URL = "https://www.vpngate.net/en/"
OPENVPN_DOWNLOAD_URL = "https://openvpn.net/community-downloads/"

USER_AGENT = "FreeVPN-site"
MAX_DOWNLOAD = 20 * 1024 * 1024   # refuse absurdly large responses


def http_get(url: str, timeout: float = 20) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(MAX_DOWNLOAD + 1)
    if len(data) > MAX_DOWNLOAD:
        raise ValueError("The download was unexpectedly large.")
    return data


@dataclass
class Server:
    host: str
    ip: str
    score: int
    ping: int | None
    speed_bps: int
    country: str
    country_code: str
    sessions: int
    uptime_ms: int
    operator: str
    config: str               # OpenVPN settings, already passed through sanitize_config
    proto: str = "?"
    address: str = ""         # where it connects to (the config's "remote" line)
    port: int = 0
    my_ping: int | None = None   # ms from this computer (see measure_ping); None: no answer


def _int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


FRIENDLY_COUNTRY_NAMES = {
    "Korea Republic of": "South Korea",
    "Viet Nam": "Vietnam",
    "Russian Federation": "Russia",
    "Iran (Islamic Republic of)": "Iran",
    "Taiwan Province of China": "Taiwan",
    "United Kingdom of Great Britain and Northern Ireland": "United Kingdom",
}


def clean_country(name: str) -> str:
    # "Croatia (LOCAL Name: Hrvatska)" -> "Croatia"
    name = (name or "").split(" (LOCAL Name")[0].strip() or "Unknown"
    return FRIENDLY_COUNTRY_NAMES.get(name, name)


# The only OpenVPN settings a downloaded server config may contain. OpenVPN runs
# with administrator rights, and a config file can normally tell it to run other
# programs (up/down scripts, plugins) or write files. A VPN Gate connection never
# needs any of that, so everything not listed here is thrown away.
ALLOWED_OPTIONS = frozenset((
    "client", "tls-client", "pull", "dev", "dev-type", "proto", "remote",
    "remote-random", "resolv-retry", "nobind", "float", "persist-key", "persist-tun",
    "cipher", "data-ciphers", "data-ciphers-fallback", "ncp-ciphers", "auth",
    "auth-nocache", "remote-cert-tls", "tls-version-min", "key-direction", "keepalive",
    "ping", "ping-restart", "reneg-sec", "tun-mtu", "mssfix", "fragment",
    "explicit-exit-notify", "connect-retry", "verb", "mute",
))
ALLOWED_BLOCKS = frozenset(("ca", "cert", "key", "extra-certs", "tls-auth", "tls-crypt"))
_OPTION_VALUE = re.compile(r"^[A-Za-z0-9._:\- ]*$")       # no quotes, slashes or paths
_BLOCK_LINE = re.compile(r"^[A-Za-z0-9+/=\- ]+$")          # certificates and keys
_DEVICE = re.compile(r"^(tun|tap)\d*$")


def sanitize_config(text: str) -> str:
    """Return a copy of a downloaded OpenVPN config that keeps only harmless,
    connection-related settings. Raises ValueError if it isn't usable."""
    out: list[str] = []
    block = ""            # name of the <block> we're inside, if any
    keep_block = False
    lines: list[str] = []
    has_remote = has_ca = False
    for raw in text.replace("\r", "").split("\n"):
        line = raw.strip()
        if block:
            if line == f"</{block}>":
                if keep_block:
                    out += [f"<{block}>"] + lines + [f"</{block}>"]
                    has_ca = has_ca or block == "ca"
                block = ""
            elif not keep_block or not line or line.startswith("#"):
                continue
            elif _BLOCK_LINE.match(line):
                lines.append(line)
            else:
                raise ValueError("Unexpected text inside a certificate block.")
            continue
        if not line or line[0] in "#;":
            continue
        if line.startswith("<"):
            if not line.endswith(">") or line.startswith("</"):
                raise ValueError("Malformed block in the server config.")
            block, lines = line[1:-1].strip(), []
            keep_block = block in ALLOWED_BLOCKS
            continue
        name, _, value = line.partition(" ")
        value = " ".join(value.split())
        if name not in ALLOWED_OPTIONS or not _OPTION_VALUE.match(value):
            continue
        if name == "dev" and not _DEVICE.match(value):
            continue
        has_remote = has_remote or (name == "remote" and bool(value))
        out.append(f"{name} {value}".strip())
    if block:
        raise ValueError("Unfinished block in the server config.")
    if not (has_remote and has_ca):
        raise ValueError("The server config is missing its address or certificate.")
    return "\n".join(out) + "\n"


def parse_server_list(text: str) -> list[Server]:
    """Parse the CSV that https://www.vpngate.net/api/iphone/ returns."""
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("*")]
    if not lines or "OpenVPN_ConfigData_Base64" not in lines[0]:
        raise ValueError("VPN Gate sent a server list in an unexpected format.")
    lines[0] = lines[0].lstrip("#")
    servers = []
    for row in csv.DictReader(io.StringIO("\n".join(lines))):
        b64 = (row.get("OpenVPN_ConfigData_Base64") or "").strip()
        if not b64:
            continue
        try:
            config = sanitize_config(base64.b64decode(b64).decode("utf-8", "replace"))
        except ValueError:
            continue
        proto, address, port = "?", "", 0
        for line in config.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "proto":
                proto = parts[1].split("-")[0].upper()
            elif len(parts) >= 3 and parts[0] == "remote":
                address, port = parts[1], _int(parts[2])
        servers.append(Server(
            host=(row.get("HostName") or "").strip() or "unknown",
            ip=(row.get("IP") or "").strip(),
            score=_int(row.get("Score")),
            ping=_int(row.get("Ping"), None),
            speed_bps=_int(row.get("Speed")),
            country=clean_country(row.get("CountryLong", "")),
            country_code=(row.get("CountryShort") or "").strip(),
            sessions=_int(row.get("NumVpnSessions")),
            uptime_ms=_int(row.get("Uptime")),
            operator=(row.get("Operator") or "").strip(),
            config=config,
            proto=proto,
            address=address,
            port=port,
        ))
    servers.sort(key=lambda s: s.score, reverse=True)
    return servers


UPDATE_REPO = "PoseidonDream/VPN-Poseidon"
UPDATE_API = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"

RELEASES_PAGE = f"https://github.com/{UPDATE_REPO}/releases/latest"


def fmt_speed(bps: int) -> str:
    mbps = bps / 1_000_000
    return f"{mbps:.0f} Mbps" if mbps >= 10 else f"{mbps:.1f} Mbps"


def fmt_ping(ping: int | None) -> str:
    return "—" if ping is None else f"{ping} ms"

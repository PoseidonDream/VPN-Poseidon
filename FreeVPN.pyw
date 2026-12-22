#!/usr/bin/env python3
"""
Free VPN - a simple Windows app that connects your PC to free public VPN servers.

How it works
  * The list of servers comes from VPN Gate (https://www.vpngate.net), a free
    research project at the University of Tsukuba, Japan. Volunteers around the
    world run the servers.
  * The OpenVPN client (free, official, from
    https://openvpn.net/community-downloads/) makes the encrypted tunnel. Install
    it once.
  * This file uses only Python's standard library, so nothing else needs
    installing. Double-click it, or "Start Free VPN.bat", to run it.
"""
from __future__ import annotations

import base64
import csv
import io
import ipaddress
import json
import math
import os
import queue
import re
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
import webbrowser
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from xml.sax.saxutils import escape as xml_escape

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

IS_WINDOWS = os.name == "nt"
if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

APP_NAME = "Free VPN"
APP_VERSION = "1.9.1"
SERVER_LIST_URL = "https://www.vpngate.net/api/iphone/"
VPNGATE_URL = "https://www.vpngate.net/en/"
OPENVPN_DOWNLOAD_URL = "https://openvpn.net/community-downloads/"
IP_CHECK_URL = "https://api.ipify.org"
USER_AGENT = "FreeVPN/" + APP_VERSION
MAX_DOWNLOAD = 20 * 1024 * 1024   # refuse absurdly large responses
CONNECT_TIMEOUT = 30      # seconds to wait for one server before moving on
MAX_SERVERS_TO_TRY = 5    # how many servers "try the next one" attempts
ANY_COUNTRY = "Closest server"
# Countries that block Discord, or its voice calls: a server there can't open it either, so
# "Discord only" leaves them out (_usable). Checked in December 2026. Blocked: Cambodia, China,
# Iran, North Korea, Russia, Turkey. Voice blocked, or reports differ: Jordan, Oman, United
# Arab Emirates. (Egypt, Nepal and the Philippines blocked it for a while; it's open again.)
# The Android app has the same list (FreeVpn.kt).
DISCORD_BLOCKED = frozenset("AE CN IR JO KH KP OM RU TR".split())
READY_TEXT = "Press Connect, or pick a country on the map first."
RECONNECT_DELAYS = (3, 15, 30, 60, 120)   # seconds to wait before each reconnect round
GOOD_SERVERS_KEPT = 5     # how many servers that worked are remembered
PING_TIMEOUT = 1.5        # seconds; a server slower than this counts as not answering
GOOD_SERVER_BONUS_MS = 30 # a server that worked before counts as this much closer
NO_DISCORD_HOURS = 24     # how long a server that couldn't reach Discord is tried last


# --------------------------------------------------------------------------
# Settings and files
# --------------------------------------------------------------------------

def data_dir() -> str:
    """Folder for settings and the saved server list (%APPDATA%\\FreeVPN)."""
    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    else:
        base = os.path.join(os.path.expanduser("~"), ".config")
    path = os.path.join(base, "FreeVPN")
    os.makedirs(path, exist_ok=True)
    return path


DEFAULT_SETTINGS = {
    "openvpn_path": "",
    "prevent_dns_leaks": True,
    "auto_failover": True,
    "country": ANY_COUNTRY,
    "dark": False,            # the dark look
    "mode": "all",            # "all": everything uses the VPN; "discord": only Discord
    "split_dirty": False,     # Discord-only DNS rule may still be installed (see App)
    "autostart": False,       # start with Windows (a Task Scheduler task)
    "auto_connect": False,    # connect as soon as the app opens
    "auto_reconnect": True,   # reconnect by itself if the connection drops
    "tray": True,             # "Keep running" hides the window next to the clock
    "good_servers": [],       # servers that worked, most recent first ("host|ip")
    "no_discord": {},         # servers that couldn't reach Discord: {"host|ip": when}
    "tray_hint_shown": False,
    "check_updates": True,    # look for a new version on GitHub, and install it by itself
    "update_tried": "",       # the version the last update installed (see App.install_update)
}


def load_settings() -> dict:
    settings = dict(DEFAULT_SETTINGS)
    try:
        with open(os.path.join(data_dir(), "settings.json"), encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            settings.update({k: v for k, v in saved.items() if k in DEFAULT_SETTINGS})
    except (OSError, ValueError):
        pass
    return settings


def save_settings(settings: dict) -> None:
    path = os.path.join(data_dir(), "settings.json")
    try:
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
        os.replace(path + ".tmp", path)
    except OSError:
        pass


def http_get(url: str, timeout: float = 20) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(MAX_DOWNLOAD + 1)
    if len(data) > MAX_DOWNLOAD:
        raise ValueError("The download was unexpectedly large.")
    return data


def short_error(exc: BaseException) -> str:
    text = str(getattr(exc, "reason", "") or exc).strip() or exc.__class__.__name__
    return text if len(text) < 120 else text[:117] + "..."


# --------------------------------------------------------------------------
# VPN Gate server list
# --------------------------------------------------------------------------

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


def load_servers() -> tuple[list[Server], str, bool]:
    """Download the server list: (servers, note, is it fresh?). Falls back to the
    last saved copy if offline."""
    cache = os.path.join(data_dir(), "servers.csv")
    try:
        text = http_get(SERVER_LIST_URL).decode("utf-8", "replace")
        servers = parse_server_list(text)
        if not servers:
            raise ValueError("VPN Gate returned an empty server list.")
        try:
            with open(cache, "w", encoding="utf-8") as f:
                f.write(text)
        except OSError:
            pass
        return servers, f"{len(servers)} servers · updated {time.strftime('%H:%M')}", True
    except Exception:
        if not os.path.exists(cache):
            raise
        with open(cache, encoding="utf-8") as f:
            servers = parse_server_list(f.read())
        when = time.strftime("%d %b %H:%M", time.localtime(os.path.getmtime(cache)))
        return servers, f"Offline · showing the list saved {when}", False


# VPN Gate's own "Ping" column isn't measured from here (most servers show just a few
# ms, even those on the other side of the world). So the app measures it itself: the
# time for one round trip from this computer to the server's VPN port.
OPENVPN_HELLO = bytes([7 << 3])   # P_CONTROL_HARD_RESET_CLIENT_V2: how every OpenVPN
                                  # connection starts; the server answers it


def measure_ping(server: Server, timeout: float = PING_TIMEOUT) -> int | None:
    """Milliseconds for one round trip to the server, or None if it doesn't answer.
    TCP: opening a connection. UDP: OpenVPN's first packet, which the server answers."""
    address = (server.address or server.ip, server.port)
    try:
        if server.proto == "TCP":
            start = time.perf_counter()
            socket.create_connection(address, timeout=timeout).close()
        elif server.proto == "UDP":
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(timeout)
                sock.connect(address)
                start = time.perf_counter()
                # + a random session id, no acknowledgements, packet number 0
                sock.send(OPENVPN_HELLO + os.urandom(8) + bytes(5))
                sock.recv(2048)
        else:
            return None
    except (OSError, ValueError, OverflowError):
        return None
    return max(1, round((time.perf_counter() - start) * 1000))


def measure_pings(servers: list[Server]) -> None:
    """Measure every server's my_ping, all at once (takes up to PING_TIMEOUT)."""
    if not servers:
        return
    with ThreadPoolExecutor(max_workers=min(64, len(servers))) as pool:
        for server, ms in zip(servers, pool.map(measure_ping, servers)):
            server.my_ping = ms


# --------------------------------------------------------------------------
# OpenVPN
# --------------------------------------------------------------------------

def find_openvpn(saved_path: str = "") -> str | None:
    candidates = [os.environ.get("FREEVPN_OPENVPN", ""), saved_path]
    if IS_WINDOWS:
        try:
            import winreg
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\OpenVPN",
                                        0, winreg.KEY_READ | view) as key:
                        for name in ("exe_path", ""):
                            try:
                                value = winreg.QueryValueEx(key, name)[0]
                            except OSError:
                                continue
                            if name == "":
                                value = os.path.join(value, "bin", "openvpn.exe")
                            candidates.append(value)
                except OSError:
                    pass
        except ImportError:
            pass
        for env in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
            root = os.environ.get(env)
            if root:
                candidates.append(os.path.join(root, "OpenVPN", "bin", "openvpn.exe"))
    candidates.append(shutil.which("openvpn") or "")
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def build_config(server: Server, prevent_dns_leaks: bool, discord_only: bool = False) -> str:
    """The server's (sanitized) OpenVPN config, plus a few settings that make it
    work well with current OpenVPN versions and fail fast on dead servers."""
    extra = [
        "# ---- added by Free VPN ----",
        "connect-timeout 10",          # don't wait two minutes on a dead server
        "connect-retry-max 3",
        # VPN Gate uses AES-128-CBC, which OpenVPN's fast "DCO" driver can't do.
        "ignore-unknown-option disable-dco",
        "disable-dco",
    ]
    if discord_only:
        extra += [
            # Leave the PC's normal internet route and DNS exactly as they are...
            'pull-filter ignore "redirect-gateway"',
            'pull-filter ignore "dhcp-option"',
            'pull-filter ignore "block-outside-dns"',
        ]
        # ...and send only Discord's own networks (and the DNS servers used to
        # look Discord up) through the VPN. SplitTunnel adds the rest as needed.
        for network in list(DISCORD_NETWORKS) + [ip + "/32" for ip in SPLIT_DNS_SERVERS]:
            net = ipaddress.ip_network(network)
            extra.append(f"route {net.network_address} {net.netmask}")
    elif prevent_dns_leaks:
        extra += [
            # Look up website names through the tunnel instead of your ISP.
            "dhcp-option DNS 1.1.1.1",
            "dhcp-option DNS 8.8.8.8",
            "ignore-unknown-option block-outside-dns",
            "block-outside-dns",
        ]
    return server.config.rstrip() + "\n" + "\n".join(extra) + "\n"


# (text in OpenVPN's log, what to tell the user, is it a problem on this PC?)
FAILURE_PATTERNS = [
    ("adapters on this system", "OpenVPN's network adapter is missing or busy. Close other "
     "VPN apps, or reinstall OpenVPN.", True),
    ("Cannot open TUN/TAP dev", "OpenVPN couldn't open its network adapter. Close other "
     "VPN apps, or reinstall OpenVPN.", True),
    ("Options error", "OpenVPN didn't accept the settings. Install the latest OpenVPN "
     "and try again.", True),
    ("AUTH_FAILED", "The server refused the connection.", False),
    ("TLS key negotiation failed", "The server didn't answer.", False),
    ("TLS handshake failed", "The server didn't answer.", False),
    ("Connection reset", "The server dropped the connection.", False),
    ("Exiting due to fatal error", "OpenVPN stopped with an error (see the Log).", False),
]


def classify_log_line(line: str):
    """Turn an OpenVPN log line into an event, or None if it's routine."""
    if "Initialization Sequence Completed" in line:
        return ("connected", "with errors" if "With Errors" in line else "")
    if "TCP: connect to" in line and "failed" in line:
        return ("failed", ("Couldn't reach the server.", False))
    for pattern, reason, local in FAILURE_PATTERNS:
        if pattern in line:
            return ("failed", (reason, local))
    if "SIGUSR1[soft" in line or "Restart pause" in line:
        return ("reconnecting", "")
    return None


def free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ProcessGuard:
    """Windows only: puts openvpn.exe in a job object so it closes automatically
    if Free VPN is killed or crashes, instead of leaving the VPN half-running."""

    def __init__(self):
        self.handle = None
        if not IS_WINDOWS:
            return
        try:
            class IoCounters(ctypes.Structure):
                _fields_ = [(name, ctypes.c_ulonglong) for name in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class BasicLimits(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class ExtendedLimits(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", BasicLimits),
                    ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            k32.SetInformationJobObject.restype = wintypes.BOOL
            k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                    ctypes.c_void_p, wintypes.DWORD]
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            job = k32.CreateJobObjectW(None, None)
            if not job:
                return
            info = ExtendedLimits()
            info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            # 9 = JobObjectExtendedLimitInformation
            if k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                self.k32, self.handle = k32, job
        except Exception:
            self.handle = None

    def add(self, proc: subprocess.Popen) -> None:
        if self.handle:
            try:
                self.k32.AssignProcessToJobObject(self.handle, int(proc._handle))
            except Exception:
                pass


PROCESS_GUARD: ProcessGuard | None = None


class VpnConnection:
    """Runs one openvpn process and reports what happens through a queue as
    (connection id, kind, value) tuples."""

    _last_id = 0

    def __init__(self, openvpn_exe: str, server: Server, config: str, events: queue.Queue,
                 discord_only: bool = False):
        VpnConnection._last_id += 1
        self.id = VpnConnection._last_id
        self.server = server
        self.events = events
        self.discord_only = discord_only
        self.gateway: str | None = None     # the VPN's gateway, read from OpenVPN's log
        self.split: SplitTunnel | None = None
        self.split_note: str | None = None  # Discord-only mode is set up (see SplitTunnel.start)
        self.discord_ok: bool | None = None # could Discord be reached through this server?
        self.workdir = tempfile.mkdtemp(prefix="freevpn-")
        self.mgmt_port = free_local_port()
        self.mgmt_password = secrets.token_hex(16)
        config_path = os.path.join(self.workdir, "server.ovpn")
        password_path = os.path.join(self.workdir, "management.txt")
        try:
            with open(config_path, "w", encoding="utf-8") as f:
                f.write(config)
            with open(password_path, "w", encoding="utf-8") as f:
                f.write(self.mgmt_password + "\n")
            command = [openvpn_exe, "--config", config_path,
                       "--management", "127.0.0.1", str(self.mgmt_port), password_path]
            self.proc = subprocess.Popen(
                command, cwd=self.workdir,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0)
        except Exception:
            self._remove_files()
            raise
        if PROCESS_GUARD is not None:
            PROCESS_GUARD.add(self.proc)
        threading.Thread(target=self._read_output, daemon=True).start()

    def _emit(self, kind: str, value=None) -> None:
        self.events.put((self.id, kind, value))

    def _read_output(self) -> None:
        try:
            for line in self.proc.stdout:
                line = line.rstrip()
                if not line:
                    continue
                self._emit("log", line)
                if "PUSH_REPLY" in line:
                    self.gateway = parse_gateway(line) or self.gateway
                event = classify_log_line(line)
                if event:
                    self._emit(*event)
        except (OSError, ValueError):
            pass
        code = self.proc.wait()
        self._remove_files()
        self._emit("exited", code)

    def _remove_files(self) -> None:
        shutil.rmtree(self.workdir, ignore_errors=True)

    def stop(self, timeout: float = 8) -> None:
        """Ask OpenVPN to shut down cleanly (so it removes its routes and DNS
        settings), and force it closed if it doesn't."""
        if self.proc.poll() is None:
            try:
                with socket.create_connection(("127.0.0.1", self.mgmt_port), timeout=3) as s:
                    s.settimeout(3)
                    self._read_until(s, b"PASSWORD")
                    s.sendall(self.mgmt_password.encode() + b"\r\n")
                    self._read_until(s, b"SUCCESS")
                    s.sendall(b"signal SIGTERM\r\n")
                    self._read_until(s, b"SIGTERM")
            except OSError:
                pass
            try:
                self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(5)
                except subprocess.TimeoutExpired:
                    pass
        self._remove_files()

    @staticmethod
    def _read_until(sock: socket.socket, marker: bytes) -> None:
        data = b""
        deadline = time.monotonic() + 3
        while marker not in data and time.monotonic() < deadline:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk


# --------------------------------------------------------------------------
# Discord-only mode ("split tunnelling")
#
# In this mode the PC's normal internet route is left alone, so games and
# everything else stay fast, and only Discord goes through the VPN.
#
# Windows can't route by program without a special driver, so this routes by
# destination instead:
#   * Discord's own networks are routed through the VPN by OpenVPN itself
#     (see build_config).
#   * A Windows DNS rule (NRPT) sends lookups of Discord's names to a tiny DNS
#     relay inside this app. The relay asks a public DNS server through the
#     VPN, routes every address in the answer through the VPN, and only then
#     passes the answer on. That catches voice servers and anything else that
#     isn't in a fixed list.
# --------------------------------------------------------------------------

DISCORD_DOMAINS = (
    "discord.com", "discord.gg", "discord.media", "discordapp.com", "discordapp.net",
    "discord.co", "discord.dev", "discord.new", "discord.gift", "discordstatus.com",
    "discordcdn.com", "discordsays.com", "discordactivities.com", "dis.gd",
    "discord-attachments-uploads-prd.storage.googleapis.com",
)
# Networks that belong to Discord (its Cloudflare front door and its own voice
# servers). Voice also uses shared Google/Cloudflare addresses; those are added
# one by one by the DNS relay, because games use the same shared ranges.
DISCORD_NETWORKS = ("162.159.128.0/20", "66.22.192.0/18", "138.128.136.0/21",
                    "5.200.14.128/25")
# Names looked up straight after connecting, so they're routed before Discord asks.
DISCORD_WARMUP = (
    "discord.com", "gateway.discord.gg", "cdn.discordapp.com", "media.discordapp.net",
    "discordapp.com", "discord.gg", "updates.discord.com", "dl.discordapp.net",
    "status.discord.com", "images-ext-1.discordapp.net", "router.discordapp.net",
    "latency.discord.media",
)
SPLIT_SUPPORTED = IS_WINDOWS
SPLIT_DNS_SERVERS = ("1.0.0.1", "8.8.4.4")   # public DNS, reached through the VPN
SPLIT_DNS_PORT = 53
SPLIT_LISTEN_PORT = 53       # Windows only ever asks DNS servers on port 53
SPLIT_CHECK_PORT = 443       # "is Discord reachable?" test
NRPT_COMMENT = "FreeVPN"     # marks our DNS rule so only ours is ever removed


def _system32(name: str) -> str:
    # Full paths: these run with administrator rights, so never search PATH.
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", name)


ROUTE_EXE = _system32("route.exe")
CMD_EXE = _system32("cmd.exe")
POWERSHELL_EXE = _system32(r"WindowsPowerShell\v1.0\powershell.exe")


def run_hidden(args: list, timeout: float = 30) -> tuple[int, str]:
    """Run a Windows command without flashing a console window.
    Returns (exit code, what it printed)."""
    try:
        done = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout,
                              creationflags=subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0)
        return done.returncode, done.stdout.decode("utf-8", "replace").strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, short_error(exc)


def _powershell(script: str) -> list:
    return [POWERSHELL_EXE, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-Command", script]


_NRPT_REMOVE = ("Get-DnsClientNrptRule | Where-Object { $_.Comment -eq '%s' } | "
                "ForEach-Object { Remove-DnsClientNrptRule -Name $_.Name -Force }; "
                % NRPT_COMMENT)


def add_discord_dns_rule(servers: list) -> tuple[int, str]:
    """Tell Windows to look up Discord's names (and only those) at `servers`."""
    names = ",".join(f"'{n}'" for domain in DISCORD_DOMAINS for n in ("." + domain, domain))
    addresses = ",".join(f"'{server}'" for server in servers)
    return run_hidden(_powershell(
        "$ErrorActionPreference = 'Stop'; " + _NRPT_REMOVE +
        f"Add-DnsClientNrptRule -Namespace {names} -NameServers {addresses} "
        f"-Comment '{NRPT_COMMENT}'; Clear-DnsClientCache"))


def remove_discord_dns_rule() -> tuple[int, str]:
    return run_hidden(_powershell(
        "$ErrorActionPreference = 'SilentlyContinue'; " + _NRPT_REMOVE + "Clear-DnsClientCache"))


_IP = r"(\d{1,3}(?:\.\d{1,3}){3})"


def parse_gateway(push_reply: str) -> str | None:
    """The VPN gateway's address, from the "PUSH_REPLY" line in OpenVPN's log."""
    found = re.search("route-gateway " + _IP, push_reply)
    if not found:
        # Older style: "ifconfig <my address> <gateway>" (not "<my address> <netmask>")
        found = re.search("ifconfig " + _IP + " " + _IP, push_reply)
        if not found or found.group(2).startswith("255."):
            return None
    try:
        return str(ipaddress.ip_address(found.group(found.lastindex)))
    except ValueError:
        return None


def discord_answers(ip: str, timeout: float = 5) -> bool:
    """Does Discord itself answer at this address? Asks its API something harmless. Being able
    to connect isn't enough: some networks let you connect and then block or replace the answer.
    The certificate isn't checked, because Windows only fetches some root certificates when a
    browser needs them; nothing private is sent, and the answer is only used for this check."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    reply, end = b"", time.monotonic() + timeout
    with socket.create_connection((ip, SPLIT_CHECK_PORT), timeout=timeout) as raw:
        with context.wrap_socket(raw, server_hostname="discord.com") as s:
            s.sendall((f"GET /api/v10/gateway HTTP/1.1\r\nHost: discord.com\r\n"
                       f"User-Agent: {USER_AGENT}\r\nConnection: close\r\n\r\n").encode("ascii"))
            while b"\r\n\r\n" not in reply and len(reply) < 65536 and time.monotonic() < end:
                part = s.recv(4096)
                if not part:
                    break
                reply += part
    found = re.match(rb"HTTP/1\.[01] (\d{3})", reply)
    if not found:
        return False
    status = int(found.group(1))
    if status >= 500:
        return True              # Discord has a problem itself: another server won't help
    # Its API answers in JSON. A web page is a block page; 429 means it blocks this server.
    return status != 429 and re.search(rb"(?i)\r\ncontent-type: *application/json", reply) is not None


def is_discord_name(name: str) -> bool:
    return any(name == d or name.endswith("." + d) for d in DISCORD_DOMAINS)


# ---- just enough of the DNS wire format ----

DNS_A, DNS_AAAA, DNS_SVCB, DNS_HTTPS = 1, 28, 64, 65


def dns_query(name: str, record_type: int = DNS_A) -> bytes:
    """A DNS question for `name`."""
    header = struct.pack(">HHHHHH", secrets.randbelow(65536), 0x0100, 1, 0, 0, 0)
    labels = b"".join(bytes((len(part),)) + part.encode("ascii")
                      for part in name.strip(".").split("."))
    return header + labels + b"\x00" + struct.pack(">HH", record_type, 1)


def dns_question(packet: bytes) -> tuple[str, int, int]:
    """(name, record type, where the question ends) of a DNS query.
    Raises ValueError if the packet isn't a well-formed query."""
    if len(packet) < 17 or struct.unpack(">H", packet[4:6])[0] < 1:
        raise ValueError("not a DNS question")
    labels, pos = [], 12
    while True:
        if pos >= len(packet):
            raise ValueError("truncated DNS question")
        length = packet[pos]
        pos += 1
        if length == 0:
            break
        if length > 63 or pos + length > len(packet):
            raise ValueError("bad label in DNS question")
        labels.append(packet[pos:pos + length].decode("ascii", "replace").lower())
        pos += length
    if pos + 4 > len(packet):
        raise ValueError("truncated DNS question")
    return ".".join(labels), struct.unpack(">H", packet[pos:pos + 2])[0], pos + 4


def dns_addresses(packet: bytes) -> list[str]:
    """The IPv4 addresses (A records) in a DNS answer."""
    def skip_name(pos: int) -> int:
        while True:
            length = packet[pos]
            if length == 0:
                return pos + 1
            if length & 0xC0:          # a pointer to a name used earlier
                return pos + 2
            pos += 1 + length

    addresses = []
    try:
        questions, answers = struct.unpack(">HH", packet[4:8])
        pos = 12
        for _ in range(questions):
            pos = skip_name(pos) + 4
        for _ in range(answers):
            pos = skip_name(pos)
            record_type, _cls, _ttl, size = struct.unpack(">HHIH", packet[pos:pos + 10])
            pos += 10
            if record_type == DNS_A and size == 4 and pos + 4 <= len(packet):
                addresses.append(".".join(str(b) for b in packet[pos:pos + 4]))
            pos += size
    except (IndexError, struct.error):
        pass
    return addresses


def dns_empty_answer(query: bytes, question_end: int) -> bytes:
    """A "no such record" reply to `query`."""
    flags = struct.unpack(">H", query[2:4])[0]
    reply_flags = 0x8080 | (flags & 0x7900)    # a reply, recursion available, no error
    return (query[:2] + struct.pack(">HHHHH", reply_flags, 1, 0, 0, 0)
            + query[12:question_end])


class SplitTunnel:
    """Sends only Discord through an already-connected VPN. start() and stop()
    run Windows commands and take a second or two, so call them off the UI thread."""

    def __init__(self, log):
        self.log = log                    # function(text): goes to the Log view
        self.on_check = lambda ok: None   # told whether Discord answered through the VPN
        self.gateway = ""
        self.static = [ipaddress.ip_network(n) for n in DISCORD_NETWORKS]
        self.routed: set[str] = set()     # single addresses we routed ourselves
        self.lock = threading.Lock()
        self.sock: socket.socket | None = None
        self.running = False
        self.stopped = False

    # ---- start / stop ----

    def start(self, gateway: str | None) -> tuple[bool, str]:
        """Returns (it worked, a note). The note is "dns" if routing is set up
        but the Windows DNS rule couldn't be added."""
        self.gateway = gateway or self._find_gateway() or ""
        if not self.gateway:
            return False, "the VPN's gateway address wasn't found."
        self.log(f"Discord-only: the VPN gateway is {self.gateway}")
        relay = self._start_relay()
        servers = ["127.0.0.1"] if relay else list(SPLIT_DNS_SERVERS)
        code, output = add_discord_dns_rule(servers)
        if code == 0:
            self.log("Discord-only: Windows will look up Discord's names at "
                     + ", ".join(servers))
        else:
            self.log(f"Discord-only: couldn't add the Windows DNS rule ({code}): {output}")
        if self.stopped:                  # disconnected while this was being set up
            self._clean_up()
            return False, "cancelled."
        threading.Thread(target=self._warm_up, daemon=True).start()
        return True, "" if code == 0 else "dns"

    def stop(self) -> None:
        self.stopped = True
        self._clean_up()

    def _clean_up(self) -> None:
        self.running = False
        sock, self.sock = self.sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        code, output = remove_discord_dns_rule()
        if code != 0:
            self.log(f"Discord-only: couldn't remove the Windows DNS rule ({code}): {output}")
        with self.lock:
            addresses = sorted(self.routed)
            self.routed.clear()
        for i in range(0, len(addresses), 100):     # several per command: it's quicker
            run_hidden([CMD_EXE, "/c", " & ".join(
                f"{ROUTE_EXE} DELETE {ip}" for ip in addresses[i:i + 100])])
        self.log("Discord-only: switched off")

    def refresh(self, gateway: str | None) -> None:
        """After OpenVPN reconnects: if the gateway changed, re-point our routes."""
        if not gateway or gateway == self.gateway or self.stopped:
            return
        self.gateway = gateway
        with self.lock:
            addresses = sorted(self.routed)
            self.routed.clear()

        def again():
            for ip in addresses:
                run_hidden([ROUTE_EXE, "DELETE", ip])
                self.route(ip)
        threading.Thread(target=again, daemon=True).start()

    def _find_gateway(self) -> str | None:
        """Fallback: read the gateway from the route OpenVPN added for our DNS server."""
        target = SPLIT_DNS_SERVERS[0]
        code, output = run_hidden([ROUTE_EXE, "print", "-4", target])
        for line in output.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[0] == target and parts[1] == "255.255.255.255":
                try:
                    return str(ipaddress.ip_address(parts[2]))
                except ValueError:
                    pass
        return None

    # ---- routing ----

    def route(self, ip: str) -> None:
        """Send one address through the VPN (unless it already goes that way)."""
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            return
        if not address.is_global or any(address in network for network in self.static):
            return
        with self.lock:
            if ip in self.routed or self.stopped:
                return
            self.routed.add(ip)
        code, output = run_hidden([ROUTE_EXE, "ADD", ip, "MASK", "255.255.255.255",
                                   self.gateway, "METRIC", "1"])
        self.log(f"Discord-only: {ip} now goes through the VPN" if code == 0 else
                 f"Discord-only: couldn't route {ip} ({code}): {output}")

    def _warm_up(self) -> None:
        ok = self._reaches_discord()
        self.log("Discord-only: Discord answered through the VPN" if ok else
                 "Discord-only: Discord did NOT answer through the VPN")
        if not self.stopped:
            self.on_check(ok)
        for name in DISCORD_WARMUP:
            if self.stopped:
                return
            self._look_up(name)

    def _look_up(self, name: str) -> list:
        """The addresses of one of Discord's names, now routed through the VPN."""
        reply = self._ask_upstream(dns_query(name))
        addresses = dns_addresses(reply) if reply else []
        for ip in addresses:
            self.route(ip)
        return addresses

    def _reaches_discord(self) -> bool:
        """Can Discord be reached through this server? Asks again once, unless the first try
        already took long: the first packets through a new connection can get lost."""
        began = time.monotonic()
        for _ in range(2):
            for ip in self._look_up("discord.com")[:2]:
                try:
                    if discord_answers(ip):
                        return True
                except (OSError, ValueError):
                    pass
            if self.stopped or time.monotonic() - began > 6:
                break
            time.sleep(1)
        return False

    # ---- the DNS relay ----

    def _start_relay(self) -> bool:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", SPLIT_LISTEN_PORT))
            sock.settimeout(0.5)
        except OSError as exc:
            self.log(f"Discord-only: DNS port {SPLIT_LISTEN_PORT} is taken ({short_error(exc)}); "
                     "using the simpler method (fixed address list only)")
            return False
        self.sock, self.running = sock, True
        threading.Thread(target=self._serve, args=(sock,), daemon=True).start()
        return True

    def _serve(self, sock: socket.socket) -> None:
        while self.running:
            try:
                query, client = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except ConnectionResetError:
                continue      # Windows: an asker stopped listening; harmless
            except OSError:
                if not self.running:
                    break
                time.sleep(0.05)
                continue
            threading.Thread(target=self._answer, args=(sock, query, client),
                             daemon=True).start()

    def _answer(self, sock: socket.socket, query: bytes, client) -> None:
        try:
            name, record_type, question_end = dns_question(query)
        except ValueError:
            return
        ours = is_discord_name(name)
        if ours and record_type in (DNS_AAAA, DNS_SVCB, DNS_HTTPS):
            # The VPN is IPv4-only. Saying "no IPv6 address" keeps Discord on IPv4,
            # so it can't slip past the VPN over IPv6.
            reply = dns_empty_answer(query, question_end)
        else:
            reply = self._ask_upstream(query)
            if reply is None:
                return
            if ours:
                for ip in dns_addresses(reply):
                    self.route(ip)        # route first, answer second
        try:
            sock.sendto(reply, client)
        except OSError:
            pass

    @staticmethod
    def _ask_upstream(query: bytes) -> bytes | None:
        """Ask the public DNS servers (their addresses are routed through the VPN)."""
        for server in SPLIT_DNS_SERVERS:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.settimeout(2.5)
                    s.sendto(query, (server, SPLIT_DNS_PORT))
                    while True:
                        reply, sender = s.recvfrom(4096)
                        if sender[0] == server and reply[:2] == query[:2]:
                            return reply
            except OSError:
                continue
        return None


# --------------------------------------------------------------------------
# Starting with Windows
#
# Free VPN needs administrator rights, and programs in the normal Startup
# folder can't get those without asking every time. So it registers a Windows
# Task Scheduler task instead: "when I sign in, start Free VPN with highest
# privileges". That opens it right after sign-in, without the permission question.
# --------------------------------------------------------------------------

AUTOSTART_TASK = "FreeVPN-Autostart"
AUTOSTART_ARG = "--startup"       # tells the app it was started at sign-in
STARTUP_LIST_RETRIES = 8          # at sign-in, retry the server list for up to ~2 minutes
STARTUP_RETRY_MS = 15000


def gui_python() -> str:
    """The Python that shows no console window (pythonw.exe), if there is one."""
    exe = sys.executable
    pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.basename(exe).lower() == "python.exe" and os.path.exists(pythonw):
        return pythonw
    return exe


def autostart_command() -> tuple[str, str, str]:
    """(program, arguments, folder) that start this copy of Free VPN at sign-in."""
    if getattr(sys, "frozen", False):          # FreeVPN.exe from "Build EXE"
        exe = os.path.abspath(sys.executable)
        return exe, AUTOSTART_ARG, os.path.dirname(exe)
    script = os.path.abspath(sys.argv[0])
    return gui_python(), subprocess.list2cmdline([script, AUTOSTART_ARG]), os.path.dirname(script)


def current_user() -> str:
    """The signed-in account as DOMAIN\\name (what Task Scheduler wants)."""
    if IS_WINDOWS:
        try:
            size = wintypes.ULONG(512)
            buffer = ctypes.create_unicode_buffer(size.value)
            if ctypes.windll.secur32.GetUserNameExW(2, buffer, ctypes.byref(size)):  # 2 = SAM
                return buffer.value
        except Exception:
            pass
    domain = os.environ.get("USERDOMAIN", "")
    name = os.environ.get("USERNAME") or os.environ.get("USER", "")
    return f"{domain}\\{name}" if domain else name


def autostart_task_xml(user: str, command: str, arguments: str, folder: str) -> str:
    """The Task Scheduler definition. Unlike the defaults, it keeps running on
    battery power and never times out (by default a task is stopped when a
    laptop is unplugged, and after 3 days)."""
    e = xml_escape
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Starts {e(APP_NAME)} when you sign in to Windows. Turn this off in {e(APP_NAME)}: Settings, "Start Free VPN when Windows starts".</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{e(user)}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{e(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{e(command)}</Command>
      <Arguments>{e(arguments)}</Arguments>
      <WorkingDirectory>{e(folder)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _ps_quote(text: str) -> str:
    """A PowerShell single-quoted string: nothing inside is special except '."""
    return "'" + text.replace("'", "''") + "'"


def _powershell_encoded(script: str) -> list:
    """Run a script passed as -EncodedCommand, which avoids every quoting problem
    with paths and the task's XML on the command line."""
    wrapped = ("$ErrorActionPreference = 'Stop'\ntry {\n" + script +
               "\n    exit 0\n} catch {\n    Write-Output $_.Exception.Message\n    exit 1\n}\n")
    encoded = base64.b64encode(wrapped.encode("utf-16-le")).decode("ascii")
    return [POWERSHELL_EXE, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-EncodedCommand", encoded]


def set_autostart(enabled: bool) -> tuple[int, str]:
    """Add (or update) or remove the sign-in task. Returns (exit code, message)."""
    name = _ps_quote(AUTOSTART_TASK)
    if enabled:
        command, arguments, folder = autostart_command()
        task = autostart_task_xml(current_user(), command, arguments, folder)
        script = (f"    Register-ScheduledTask -TaskName {name} -Xml {_ps_quote(task)} "
                  "-Force | Out-Null")
    else:
        script = (f"    if (Get-ScheduledTask -TaskName {name} -ErrorAction SilentlyContinue) {{\n"
                  f"        Unregister-ScheduledTask -TaskName {name} -Confirm:$false\n    }}")
    return run_hidden(_powershell_encoded(script), timeout=60)


# --------------------------------------------------------------------------
# Updates
#
# Free VPN asks GitHub for the newest release of this project. If it's newer,
# the window offers it; one click downloads it, checks it, and hands over to a
# small helper that waits for Free VPN to close, puts the new file in place and
# starts it again (reconnecting if you were connected).
# --------------------------------------------------------------------------

UPDATE_REPO = "PoseidonDream/VPN-Poseidon"
UPDATE_API = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
UPDATE_DOWNLOAD_PREFIX = f"https://github.com/{UPDATE_REPO}/releases/download/"
RELEASES_PAGE = f"https://github.com/{UPDATE_REPO}/releases/latest"
UPDATE_CHECK_EVERY = 12 * 3600     # seconds between automatic checks while running
UPDATE_FIRST_CHECK_MS = 8000       # first check, a few seconds after opening
UPDATE_MAX_SIZE = 80 * 1024 * 1024
UPDATE_COUNTDOWN = 15              # seconds of warning before an automatic update installs
UPDATED_ARG, RESUME_ARG, TRAY_ARG = "--updated", "--resume", "--in-tray"


def parse_version(text: str) -> tuple:
    """"v1.10.2" -> (1, 10, 2)."""
    return tuple(int(n) for n in re.findall(r"\d+", text or "")[:3]) or (0,)


def is_newer(candidate: str, current: str) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def update_file_name() -> str:
    """What this copy of Free VPN is made of: FreeVPN.exe or FreeVPN.pyw."""
    return "FreeVPN.exe" if getattr(sys, "frozen", False) else "FreeVPN.pyw"


def this_program_file() -> str:
    return os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)


def check_for_update() -> dict | None:
    """Ask GitHub about the latest release. Returns details of the update, or
    None if this copy is up to date. Raises if GitHub can't be asked."""
    request = urllib.request.Request(UPDATE_API, headers={
        "User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=15) as response:
        release = json.loads(response.read(2 * 1024 * 1024).decode("utf-8"))
    if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
        return None
    version = str(release.get("tag_name") or "").lstrip("vV")
    if not version or not is_newer(version, APP_VERSION):
        return None
    name = update_file_name()
    asset = next((a for a in release.get("assets") or []
                  if isinstance(a, dict) and a.get("name") == name), None)
    url = str((asset or {}).get("browser_download_url") or "")
    if not url.startswith(UPDATE_DOWNLOAD_PREFIX):    # only this project's own releases
        return None
    return {"version": version, "url": url, "size": int(asset.get("size") or 0),
            "page": str(release.get("html_url") or RELEASES_PAGE)}


def download_update(update: dict, folder: str) -> str:
    """Download the new version next to the current one (as "<name>.new"),
    check that it's complete and really is Free VPN, and return its path."""
    request = urllib.request.Request(update["url"], headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=120) as response:
        data = response.read(UPDATE_MAX_SIZE + 1)
    if len(data) > UPDATE_MAX_SIZE:
        raise ValueError("the download was unexpectedly large")
    if update.get("size") and len(data) != update["size"]:
        raise ValueError("the download was incomplete")
    name = update_file_name()
    if name.endswith(".exe"):
        if data[:2] != b"MZ" or len(data) < 1024 * 1024:
            raise ValueError("the download isn't a Windows program")
    else:
        text = data.decode("utf-8")
        compile(text, name, "exec")                  # a SyntaxError if it's damaged
        found = re.search(r'^APP_VERSION = "([^"]+)"', text, re.M)
        if not found or found.group(1) != update["version"]:
            raise ValueError("the download isn't the expected version")
    path = os.path.join(folder, name + ".new")
    with open(path, "wb") as f:
        f.write(data)
    return path


def update_helper_command(new_file: str, target: str, program: str, arguments: str,
                          folder: str, pid: int) -> list:
    """A hidden PowerShell that waits for process `pid` (this app) to close,
    moves `new_file` over `target`, and starts `program arguments`. If the move
    fails it still starts the program, so you're never left without Free VPN."""
    q = _ps_quote
    script = f"""    Wait-Process -Id {int(pid)} -Timeout 90 -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 500
    for ($i = 0; $i -lt 20; $i++) {{
        try {{ Move-Item -LiteralPath {q(new_file)} -Destination {q(target)} -Force; break }}
        catch {{ Start-Sleep -Milliseconds 500 }}
    }}
    Start-Process -FilePath {q(program)} -ArgumentList {q(arguments)} -WorkingDirectory {q(folder)}"""
    return _powershell_encoded(script)


def start_update_helper(command: list) -> None:
    flags = 0x08000000 | 0x01000000            # no window; outlive our job, if we're in one
    try:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=flags if IS_WINDOWS else 0)
    except OSError:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=0x08000000 if IS_WINDOWS else 0)


# ---- one copy at a time: a second start just shows the first copy's window ----

SHOW_REQUEST, SHOW_REPLY = b"FreeVPN show\n", b"FreeVPN ok\n"


def _instance_file() -> str:
    return os.path.join(data_dir(), "instance.port")


def show_running_copy() -> bool:
    """If Free VPN is already running, ask it to show its window. Returns True
    if it did. Works without administrator rights, so it can be done before
    the permission question."""
    try:
        with open(_instance_file(), encoding="ascii") as f:
            port = int(f.read().strip())
    except (OSError, ValueError):
        return False
    if IS_WINDOWS:
        try:   # let the running copy bring its window to the front
            ctypes.windll.user32.AllowSetForegroundWindow(-1)    # -1 = ASFW_ANY
        except Exception:
            pass
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
            s.settimeout(3)
            s.sendall(SHOW_REQUEST)
            return s.recv(64).startswith(SHOW_REPLY.strip())
    except (OSError, ValueError):
        return False


# --------------------------------------------------------------------------
# Drawing
#
# Tk can't draw smooth (antialiased) shapes on Windows, so the power symbol,
# rounded boxes and switches are computed here, pixel by pixel, and handed to
# Tk as PNG images. Shapes are described by a "signed distance" function:
# negative inside the shape, positive outside, in pixels from its edge.
# --------------------------------------------------------------------------

def hex_rgb(color: str) -> tuple[float, float, float]:
    color = color.lstrip("#")
    return (int(color[0:2], 16) / 255.0, int(color[2:4], 16) / 255.0, int(color[4:6], 16) / 255.0)


def mix(a: str, b: str, t: float) -> str:
    """Blend two colors: t=0 gives a, t=1 gives b."""
    pairs = zip(hex_rgb(a), hex_rgb(b))
    return "#%02x%02x%02x" % tuple(int(round(255 * (x + (y - x) * t))) for x, y in pairs)


def _pack(pixel) -> bytes:
    """Premultiplied float RGBA -> 4 bytes of straight RGBA."""
    r, g, b, a = pixel
    if a <= 0.002:
        return b"\x00\x00\x00\x00"
    return bytes((min(255, int(r / a * 255 + 0.5)), min(255, int(g / a * 255 + 0.5)),
                  min(255, int(b / a * 255 + 0.5)), min(255, int(a * 255 + 0.5))))


def png_encode(width: int, height: int, pixels: bytes, channels: int = 4) -> bytes:
    """A PNG picture from RGBA pixels (or RGB, with channels=3)."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)
    stride = width * channels
    raw = b"".join(b"\x00" + pixels[i:i + stride] for i in range(0, len(pixels), stride))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8,
                                         6 if channels == 4 else 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))


def photo_from_rgba(master, width: int, height: int, rgba: bytes) -> tk.PhotoImage:
    data = base64.b64encode(png_encode(width, height, rgba)).decode("ascii")
    return tk.PhotoImage(master=master, data=data, format="png")


def sdf_circle(cx, cy, radius):
    return lambda x, y: math.hypot(x - cx, y - cy) - radius


def sdf_round_rect(x0, y0, x1, y1, radius):
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    hw, hh = (x1 - x0) / 2 - radius, (y1 - y0) / 2 - radius

    def distance(x, y):
        dx, dy = abs(x - cx) - hw, abs(y - cy) - hh
        return math.hypot(max(dx, 0.0), max(dy, 0.0)) + min(max(dx, dy), 0.0) - radius
    return distance


def sdf_capsule(ax, ay, bx, by, radius):
    """A line from A to B with round ends."""
    vx, vy = bx - ax, by - ay
    length2 = vx * vx + vy * vy or 1.0

    def distance(x, y):
        t = min(1.0, max(0.0, ((x - ax) * vx + (y - ay) * vy) / length2))
        return math.hypot(x - ax - t * vx, y - ay - t * vy) - radius
    return distance


class Pixmap:
    """A small transparent drawing surface with antialiased fills."""

    def __init__(self, width: int, height: int):
        self.w, self.h = int(width), int(height)
        self.rows = [[(0.0, 0.0, 0.0, 0.0)] * self.w for _ in range(self.h)]

    def fill(self, sdf, color: str) -> None:
        """Paint a shape."""
        r, g, b = hex_rgb(color)
        for y, row in enumerate(self.rows):
            for x in range(self.w):
                a = min(1.0, max(0.0, 0.5 - sdf(x + 0.5, y + 0.5)))
                if a <= 0.0:
                    continue
                pr, pg, pb, pa = row[x]
                k = 1.0 - a
                row[x] = (r * a + pr * k, g * a + pg * k, b * a + pb * k, a + pa * k)

    def stretched(self, extra_w: int, extra_h: int) -> "Pixmap":
        """A wider/taller copy made by repeating the middle column and row.
        Tk fills a stretched panel by tiling the picture's middle section, one
        draw per tile, so a tiny middle means thousands of slow draws; a wide
        flat middle keeps repainting fast."""
        out = Pixmap(self.w + extra_w, self.h + extra_h)
        mx, my = self.w // 2, self.h // 2
        rows = [row[:mx] + [row[mx]] * extra_w + row[mx:] for row in self.rows]
        out.rows = rows[:my] + [rows[my]] * extra_h + rows[my:]
        return out

    def photo(self, master) -> tk.PhotoImage:
        packed: dict = {}   # most pixels repeat, so convert each distinct one once
        for row in self.rows:
            for pixel in row:
                if pixel not in packed:
                    packed[pixel] = _pack(pixel)
        rgba = b"".join(b"".join([packed[p] for p in row]) for row in self.rows)
        return photo_from_rgba(master, self.w, self.h, rgba)


def panel_pixmap(width, height, radius, fill, border=None, border_width=1.0) -> Pixmap:
    """A rounded rectangle, meant to be stretched into buttons, cards and so on."""
    pm = Pixmap(width, height)
    if border:
        pm.fill(sdf_round_rect(0, 0, pm.w, pm.h, radius), border)
        w = border_width
        pm.fill(sdf_round_rect(w, w, pm.w - w, pm.h - w, max(radius - w, 0.0)), fill)
    else:
        pm.fill(sdf_round_rect(0, 0, pm.w, pm.h, radius), fill)
    return pm


def switch_pixmap(width, height, track, knob, on: bool) -> Pixmap:
    pm = Pixmap(width, height)
    r = pm.h / 2
    pm.fill(sdf_round_rect(0, 0, pm.w, pm.h, r), track)
    pm.fill(sdf_circle(pm.w - r if on else r, r, r - max(2.5, pm.h * 0.14)), knob)
    return pm


def chevron_pixmap(width, height, color, stroke) -> Pixmap:
    """The little "v" at the right of the location box."""
    pm = Pixmap(width, height)
    cx, cy = pm.w / 2 - pm.w * 0.08, pm.h / 2
    dx, dy = pm.h * 0.30, pm.h * 0.16
    left = sdf_capsule(cx - dx, cy - dy, cx, cy + dy, stroke / 2)
    right = sdf_capsule(cx + dx, cy - dy, cx, cy + dy, stroke / 2)
    pm.fill(lambda x, y: min(left(x, y), right(x, y)), color)
    return pm


# Building blocks for the round power button: each returns how opaque a layer is
# at a given distance from the centre.
def disc(radius, alpha=1.0):
    return lambda d: alpha * min(1.0, max(0.0, radius - d + 0.5))


def glow(radius, spread, alpha):
    return lambda d: alpha * max(0.0, 1.0 - max(0.0, d - radius) / spread) ** 2


class PowerArt:
    """Draws the round power button. Its circles depend only on the distance
    from the centre, so they come from a small lookup table, which keeps each
    picture down to a few milliseconds."""

    STEPS = 4   # table entries per pixel of distance

    def __init__(self, size: int, radius: float, icon_scale: float = 0.36):
        self.size = size = int(size)
        c = size / 2
        hyp = math.hypot
        steps = self.STEPS
        self.index = [[int(hyp(x + 0.5 - c, y + 0.5 - c) * steps) for x in range(size)]
                      for y in range(size)]
        self.table_size = max(max(row) for row in self.index) + 1

        # The power symbol: a ring with a gap at the top and a bar through the gap.
        ri = radius * icon_scale
        w = max(2.0, ri * 0.30)
        gap = math.radians(40)
        ex, ey = ri * math.sin(gap), -ri * math.cos(gap)
        bar_top, bar_bottom = -ri * 1.22, -ri * 0.16
        self.icon = []   # (x, y, coverage)
        lo, hi = max(0, int(c - ri - w - 2)), min(size, int(c + ri + w + 3))
        for y in range(max(0, int(c + bar_top - w - 2)), hi):
            for x in range(lo, hi):
                px_, py_ = x + 0.5 - c, y + 0.5 - c
                if math.atan2(abs(px_), -py_) >= gap:
                    d_ring = abs(hyp(px_, py_) - ri)
                else:
                    d_ring = hyp(abs(px_) - ex, py_ - ey)
                d_bar = hyp(px_, py_ - min(max(py_, bar_top), bar_bottom))
                coverage = min(1.0, max(0.0, 0.5 - (min(d_ring, d_bar) - w / 2)))
                if coverage > 0.0:
                    self.icon.append((x, y, coverage))

    def render(self, master, layers, icon_color: str) -> tk.PhotoImage:
        """layers: list of (opacity-by-distance function, color), bottom first."""
        return photo_from_rgba(master, self.size, self.size, self.rgba(layers, icon_color))

    def rgba(self, layers, icon_color: str) -> bytes:
        """The same picture as raw RGBA pixels."""
        steps = self.STEPS
        colors = [(fn, hex_rgb(color)) for fn, color in layers]
        table = []
        for i in range(self.table_size):
            d = (i + 0.5) / steps
            r = g = b = a = 0.0
            for fn, (cr, cg, cb) in colors:
                la = fn(d)
                if la > 0.0:
                    k = 1.0 - la
                    r, g, b, a = cr * la + r * k, cg * la + g * k, cb * la + b * k, la + a * k
            table.append((r, g, b, a))
        packed = [_pack(p) for p in table]
        rows = [bytearray(b"".join([packed[i] for i in row])) for row in self.index]
        ir, ig, ib = hex_rgb(icon_color)
        for x, y, la in self.icon:
            r, g, b, a = table[self.index[y][x]]
            k = 1.0 - la
            rows[y][4 * x:4 * x + 4] = _pack((ir * la + r * k, ig * la + g * k,
                                              ib * la + b * k, la + a * k))
        return b"".join(rows)


# --------------------------------------------------------------------------
# The world map
#
# The coastlines are stored at the end of this file (WORLD_SHAPES) and drawn
# here at exactly the window's size, so the map is sharp on every screen. The
# drawing works row by row: only the pixels an edge runs through are computed,
# everything between them is filled in one go, so a whole map takes a fraction
# of a second.
# --------------------------------------------------------------------------

MAP_X, MAP_Y, MAP_W, MAP_H = 50, -13, 1060, 608      # the part of the map that is always shown


class Raster:
    """Antialiased shapes, drawn in one color at a time."""

    def __init__(self, width: int, height: int):
        self.w, self.h = int(width), int(height)
        # For each row: how much the coverage changes at pixel x ({x: change}).
        self.rows: list[dict] = [{} for _ in range(self.h)]

    def _edge(self, x0, y0, x1, y1) -> None:
        if y0 == y1:
            return
        direction = 1.0
        if y0 > y1:
            direction, x0, y0, x1, y1 = -1.0, x1, y1, x0, y0
        if y1 <= 0 or y0 >= self.h:
            return
        slope = (x1 - x0) / (y1 - y0)
        if y0 < 0:
            x0, y0 = x0 - y0 * slope, 0.0
        y1 = min(y1, self.h)
        x, top, y = x0, y0, int(y0)
        while top < y1:
            bottom = min(y + 1, y1)
            next_x = x + slope * (bottom - top)
            amount = direction * (bottom - top)
            row = self.rows[y]
            left, right = (x, next_x) if x < next_x else (next_x, x)
            left, right = max(left, 0.0), max(right, 0.0)
            if left < self.w:
                first = int(left)
                if right <= first + 1:             # inside one pixel
                    beyond = amount * ((left + right) / 2 - first)
                    row[first] = row.get(first, 0.0) + amount - beyond
                    row[first + 1] = row.get(first + 1, 0.0) + beyond
                else:                              # across several
                    per_pixel = 1.0 / (right - left)
                    covered = 0.0                  # how much is right of the edge so far
                    for i in range(first, math.ceil(right)):
                        a, b = max(left, i), min(right, i + 1)
                        share = (b - a) * per_pixel
                        now = amount * share * (1.0 - ((a + b) / 2 - i))
                        row[i] = row.get(i, 0.0) + now + covered
                        covered = amount * share - now
                    i = math.ceil(right)
                    row[i] = row.get(i, 0.0) + covered
            x, top, y = next_x, bottom, y + 1

    def polygon(self, points) -> None:
        ax, ay = points[-1]
        for bx, by in points:
            self._edge(ax, ay, bx, by)
            ax, ay = bx, by

    def line(self, points, width: float, closed: bool = False) -> None:
        half = width / 2
        ax, ay = points[-1] if closed else points[0]
        for bx, by in (points if closed else points[1:]):
            length = math.hypot(bx - ax, by - ay)
            if length:
                ux, uy = (bx - ax) / length * half, (by - ay) / length * half
                ex, ey = ux / 2, uy / 2            # a little longer, to close the joints
                self.polygon(((ax - ex - uy, ay - ey + ux), (bx + ex - uy, by + ey + ux),
                              (bx + ex + uy, by + ey - ux), (ax - ex + uy, ay - ey - ux)))
            ax, ay = bx, by

    def ribbon(self, points, width: float) -> None:
        """A smooth curve, given as points close together."""
        sides = [], []
        for i, (x, y) in enumerate(points):
            ax, ay = points[max(i - 1, 0)]
            bx, by = points[min(i + 1, len(points) - 1)]
            half = width / 2 / (math.hypot(bx - ax, by - ay) or 1.0)
            sides[0].append((x - (by - ay) * half, y + (bx - ax) * half))
            sides[1].append((x + (by - ay) * half, y - (bx - ax) * half))
        self.polygon(sides[0] + sides[1][::-1])

    def runs(self):
        """(row, from x, to x, coverage 0..1) for everything that was drawn."""
        for y, changes in enumerate(self.rows):
            total, last = 0.0, 0
            for x in sorted(changes):
                if x >= self.w:
                    break
                if x > last and abs(total) > 0.01:
                    yield y, last, x, min(1.0, abs(total))
                total += changes[x]
                last = x
            if abs(total) > 0.01 and last < self.w:
                yield y, last, self.w, min(1.0, abs(total))

    def paint(self, picture: list, color: str) -> None:
        """Put the shapes on a picture: one bytearray of RGB per row."""
        r, g, b = (int(255 * v + 0.5) for v in hex_rgb(color))
        solid = bytes((r, g, b))
        for y, x0, x1, a in self.runs():
            row = picture[y]
            if a > 0.99:
                row[3 * x0:3 * x1] = solid * (x1 - x0)
                continue
            for i in range(3 * x0, 3 * x1, 3):
                row[i] += int((r - row[i]) * a)
                row[i + 1] += int((g - row[i + 1]) * a)
                row[i + 2] += int((b - row[i + 2]) * a)

    def photo(self, master, color: str) -> tk.PhotoImage:
        """The shapes alone, on a transparent background."""
        r, g, b = (int(255 * v + 0.5) for v in hex_rgb(color))
        rows = [bytearray(4 * self.w) for _ in range(self.h)]
        for y, x0, x1, a in self.runs():
            rows[y][4 * x0:4 * x1] = bytes((r, g, b, int(255 * a + 0.5))) * (x1 - x0)
        return photo_from_rgba(master, self.w, self.h, b"".join(rows))


def stored_bytes(text: str) -> bytes:
    """Unpack one of the blocks of data at the end of this file."""
    return zlib.decompress(base64.b85decode("".join(text.split())))


def read_shapes(data: bytes) -> list:
    """The map's layers: wide shallows, shallows, land, borders. Each is a list of
    outlines, stored as steps of 1/8 pixel from one point to the next."""
    position = 0

    def number() -> int:
        nonlocal position
        value = shift = 0
        while True:
            byte = data[position]
            position += 1
            value |= (byte & 127) << shift
            shift += 7
            if byte < 128:
                return (value >> 1) ^ -(value & 1)
    layers = []
    while position < len(data):
        outlines = []
        x = y = 0
        for _ in range(number()):
            points = []
            for _ in range(number()):
                x += number()
                y += number()
                points.append((x / 8, y / 8))
            outlines.append(points)
        layers.append(outlines)
    return layers


def map_view(width: int, height: int) -> tuple[float, float, float]:
    """(scale, x, y) that make the map fill a window of this size."""
    scale = max(width / MAP_W, height / MAP_H)
    return (scale, (width - MAP_W * scale) / 2 - MAP_X * scale,
            (height - MAP_H * scale) / 2 - MAP_Y * scale)


def map_grid() -> tuple[list, list]:
    """Where the lines on the map go, every 30 degrees: x positions and y positions."""
    def north(latitude):
        return 177 * math.log(math.tan(math.pi / 4 + math.radians(latitude) / 2))
    return ([648 + math.radians(d - 18) * 177 for d in range(-180, 181, 30)],
            [273 + north(33) - north(d) for d in range(-60, 61, 30)])


def draw_world(width: int, height: int, c: dict) -> bytes:
    """The map as a PNG picture, in the theme's colors."""
    scale, left, top = map_view(width, height)
    background = bytes(int(255 * v + 0.5) for v in hex_rgb(c["sea"]))
    picture = [bytearray(background * width) for _ in range(height)]

    def draw(shapes, color, line=0.0, closed=True):
        raster = Raster(width, height)
        for points in shapes:
            points = [(x * scale + left, y * scale + top) for x, y in points]
            if line:
                raster.line(points, line * scale, closed)
            else:
                raster.polygon(points)
        raster.paint(picture, color)
    wide, near, land, borders = read_shapes(stored_bytes(WORLD_SHAPES))
    across, down = map_grid()
    draw(wide, c["shallow"])
    draw(near, c["shallow2"])
    draw([[(x, -90), (x, 700)] for x in across]
         + [[(-90, y), (1250, y)] for y in down], c["grid"], 0.6, closed=False)
    draw(land, c["land"])
    draw(land, c["coast"], 0.9)
    draw(borders, c["land_border"], 0.6, closed=False)
    return png_encode(width, height, b"".join(picture), channels=3)


def country_spots() -> dict:
    """Where each country's dot goes on the map: {"JP": (1018, 284), ...}"""
    return {code: (int(x), int(y))
            for code, x, y in re.findall(r"([A-Z]{2})(-?\d+),(-?\d+)", COUNTRY_SPOTS)}


FLAG_W, FLAG_H, FLAG_COLORS = 40, 30, 8


def read_flags() -> dict:
    """{"JP": (its 8 colors, one color number per pixel), ...}"""
    data = stored_bytes(FLAGS)
    entry, pixels = 2 + 3 * FLAG_COLORS, FLAG_W * FLAG_H
    count = len(data) // (entry + pixels)
    flags = {}
    for n in range(count):
        head = data[n * entry:(n + 1) * entry]
        start = count * entry + n * pixels
        colors = [tuple(head[i:i + 3]) for i in range(2, entry, 3)]
        flags[head[:2].decode("ascii")] = (colors, data[start:start + pixels])
    return flags


def flag_rgba(flag: tuple, width: int, height: int, radius: float) -> bytes:
    """A flag at the wanted size, with slightly rounded corners."""
    colors, pixels = flag
    corners = sdf_round_rect(0, 0, width, height, radius)

    def steps(size, full):
        """For each new pixel: which old ones it covers, and how much of each."""
        out = []
        for i in range(size):
            a, b = i * full / size, (i + 1) * full / size
            if b - a < 1.0:                        # enlarging: blend neighbours
                a, b = max(0.0, (a + b) / 2 - 0.5), min(float(full), (a + b) / 2 + 0.5)
            out.append([(k, min(b, k + 1) - max(a, k)) for k in range(int(a), math.ceil(b))])
        return out
    across, down = steps(width, FLAG_W), steps(height, FLAG_H)
    out = bytearray()
    for y, rows in enumerate(down):
        for x, columns in enumerate(across):
            r = g = b = total = 0.0
            for row, share in rows:
                for column, part in columns:
                    weight = share * part
                    pr, pg, pb = colors[pixels[row * FLAG_W + column]]
                    r, g, b = r + pr * weight, g + pg * weight, b + pb * weight
                    total += weight
            alpha = min(1.0, max(0.0, 0.5 - corners(x + 0.5, y + 0.5)))
            out += bytes((int(r / total + 0.5), int(g / total + 0.5), int(b / total + 0.5),
                          int(255 * alpha + 0.5)))
    return bytes(out)


def home_country() -> str:
    """The country set in Windows (Settings > Time & language > Region), such as "JP", or
    "". It is only used to put "You" on the map; nothing is looked up online."""
    code = ""
    if IS_WINDOWS:
        try:
            k32 = ctypes.windll.kernel32
            text = ctypes.create_unicode_buffer(8)
            place = k32.GetUserGeoID(16)                       # GEOCLASS_NATION
            if k32.GetGeoInfoW(place, 4, text, len(text), 0):  # GEO_ISO2
                code = text.value
        except Exception:
            pass
    else:
        found = re.match(r"[a-z]+_([A-Z]{2})", os.environ.get("LANG", ""))
        code = found.group(1) if found else ""
    return code.upper()


# --------------------------------------------------------------------------
# The icon next to the clock (Windows' "notification area")
#
# Python has no built-in way to make one, so this talks to Windows directly.
# Its messages arrive through Tk's own event loop (Tk handles every Windows
# message for this thread), so all of it runs on the main thread. If anything
# here fails, Free VPN carries on without the icon.
# --------------------------------------------------------------------------

TRAY_SUPPORTED = IS_WINDOWS
TRAY_COLORS = {"idle": "#7b8594", "busy": "#e09112", "on": "#1aa550", "error": "#dc3545"}
TRAY_SIZES = (16, 20, 24, 32, 40, 48)       # 100% to 300% display scaling


def ico_file(images: list) -> bytes:
    """A Windows .ico file holding PNG pictures [(size, png bytes)]."""
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries, data = b"", b""
    for size, png in images:
        side = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", side, side, 0, 0, 1, 32, len(png), offset + len(data))
        data += png
    return header + entries + data


def make_tray_icons(folder: str) -> dict:
    """Write one .ico per state (a colored disc with the power symbol) and
    return {state: path}."""
    os.makedirs(folder, exist_ok=True)
    paths = {}
    for kind, color in TRAY_COLORS.items():
        images = []
        for n in TRAY_SIZES:
            art = PowerArt(n, n * 0.47, 0.44)
            images.append((n, png_encode(n, n, art.rgba([(disc(n * 0.47), color)], "#ffffff"))))
        path = os.path.join(folder, f"tray-{kind}.ico")
        with open(path, "wb") as f:
            f.write(ico_file(images))
        paths[kind] = path
    return paths


def _tray_api():
    """Windows functions and structures the tray icon needs, with exact
    argument types (handles are 64-bit; guessing them would corrupt them)."""
    from types import SimpleNamespace
    w = wintypes
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", w.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", w.HINSTANCE),
                    ("hIcon", w.HICON), ("hCursor", w.HANDLE), ("hbrBackground", w.HBRUSH),
                    ("lpszMenuName", w.LPCWSTR), ("lpszClassName", w.LPCWSTR)]

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", w.DWORD), ("Data2", w.WORD), ("Data3", w.WORD),
                    ("Data4", ctypes.c_ubyte * 8)]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT),
                    ("uFlags", w.UINT), ("uCallbackMessage", w.UINT), ("hIcon", w.HICON),
                    ("szTip", w.WCHAR * 128), ("dwState", w.DWORD), ("dwStateMask", w.DWORD),
                    ("szInfo", w.WCHAR * 256), ("uVersion", w.UINT),
                    ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
                    ("guidItem", GUID), ("hBalloonIcon", w.HICON)]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    def sig(fn, restype, *argtypes):
        fn.restype, fn.argtypes = restype, list(argtypes)
        return fn

    return SimpleNamespace(
        WNDPROC=WNDPROC, WNDCLASSW=WNDCLASSW, NOTIFYICONDATAW=NOTIFYICONDATAW,
        GetModuleHandleW=sig(kernel32.GetModuleHandleW, w.HMODULE, w.LPCWSTR),
        RegisterClassW=sig(user32.RegisterClassW, w.ATOM, ctypes.POINTER(WNDCLASSW)),
        UnregisterClassW=sig(user32.UnregisterClassW, w.BOOL, w.LPCWSTR, w.HINSTANCE),
        CreateWindowExW=sig(user32.CreateWindowExW, w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR,
                            w.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                            w.HWND, w.HMENU, w.HINSTANCE, ctypes.c_void_p),
        DestroyWindow=sig(user32.DestroyWindow, w.BOOL, w.HWND),
        DefWindowProcW=sig(user32.DefWindowProcW, LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
        RegisterWindowMessageW=sig(user32.RegisterWindowMessageW, w.UINT, w.LPCWSTR),
        GetSystemMetrics=sig(user32.GetSystemMetrics, ctypes.c_int, ctypes.c_int),
        LoadImageW=sig(user32.LoadImageW, w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT,
                       ctypes.c_int, ctypes.c_int, w.UINT),
        DestroyIcon=sig(user32.DestroyIcon, w.BOOL, w.HICON),
        CreatePopupMenu=sig(user32.CreatePopupMenu, w.HMENU),
        AppendMenuW=sig(user32.AppendMenuW, w.BOOL, w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR),
        SetMenuDefaultItem=sig(user32.SetMenuDefaultItem, w.BOOL, w.HMENU, w.UINT, w.UINT),
        TrackPopupMenu=sig(user32.TrackPopupMenu, ctypes.c_int, w.HMENU, w.UINT, ctypes.c_int,
                           ctypes.c_int, ctypes.c_int, w.HWND, ctypes.c_void_p),
        DestroyMenu=sig(user32.DestroyMenu, w.BOOL, w.HMENU),
        GetCursorPos=sig(user32.GetCursorPos, w.BOOL, ctypes.POINTER(w.POINT)),
        SetForegroundWindow=sig(user32.SetForegroundWindow, w.BOOL, w.HWND),
        PostMessageW=sig(user32.PostMessageW, w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
        Shell_NotifyIconW=sig(shell32.Shell_NotifyIconW, w.BOOL, w.DWORD,
                              ctypes.POINTER(NOTIFYICONDATAW)),
    )


class TrayIcon:
    """The icon next to the clock. on_command("open" | "toggle" | "quit") is called
    when it's clicked or a menu item is chosen; menu_state() gives the label of
    the Connect/Disconnect item and whether it can be used."""

    WM_TRAY = 0x8000 + 1             # WM_APP + 1: "something happened to the icon"
    ID_OPEN, ID_TOGGLE, ID_QUIT = 1, 2, 3
    CLASS_NAME = "FreeVPNTrayWindow"

    def __init__(self, on_command, menu_state, log):
        self.on_command, self.menu_state, self.log = on_command, menu_state, log
        self.api = None
        self.hwnd = None
        self.hinstance = None
        self.icons: dict = {}
        self.kind, self.tooltip = "idle", APP_NAME
        self.taskbar_created = 0
        self.added = False
        self._proc = None                 # must stay alive as long as the window exists

    def start(self, icon_files: dict) -> bool:
        try:
            api = self.api = _tray_api()
            self.hinstance = api.GetModuleHandleW(None)
            self._proc = api.WNDPROC(self._window_proc)
            wc = api.WNDCLASSW()
            wc.lpfnWndProc = self._proc
            wc.hInstance = self.hinstance
            wc.lpszClassName = self.CLASS_NAME
            if not api.RegisterClassW(ctypes.byref(wc)) and ctypes.get_last_error() != 1410:
                raise OSError(f"RegisterClass failed ({ctypes.get_last_error()})")
            # A hidden window (never shown) that receives the icon's messages.
            self.hwnd = api.CreateWindowExW(0, self.CLASS_NAME, "Free VPN tray", 0, 0, 0, 0, 0,
                                            None, None, self.hinstance, None)
            if not self.hwnd:
                raise OSError(f"CreateWindow failed ({ctypes.get_last_error()})")
            self.taskbar_created = api.RegisterWindowMessageW("TaskbarCreated")
            size = api.GetSystemMetrics(49) or 16            # SM_CXSMICON
            for kind, path in icon_files.items():
                handle = api.LoadImageW(None, path, 1, size, size, 0x10)   # icon, from file
                if handle:
                    self.icons[kind] = handle
            if "idle" not in self.icons:
                raise OSError(f"couldn't load the tray icon ({ctypes.get_last_error()})")
            if not self._add():
                raise OSError(f"Shell_NotifyIcon failed ({ctypes.get_last_error()})")
            return True
        except Exception as exc:
            self.log(f"Tray icon: not available ({short_error(exc)})")
            self.stop()
            return False

    def _data(self, flags: int):
        nid = self.api.NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(nid)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = flags
        nid.uCallbackMessage = self.WM_TRAY
        nid.hIcon = self.icons.get(self.kind) or self.icons.get("idle")
        nid.szTip = self.tooltip[:127]
        return nid

    def _add(self) -> bool:
        nid = self._data(0x1 | 0x2 | 0x4)                     # message, icon, tooltip
        self.added = bool(self.api.Shell_NotifyIconW(0, ctypes.byref(nid)))   # NIM_ADD
        return self.added

    def update(self, kind: str, tooltip: str) -> None:
        if not self.added or (kind, tooltip) == (self.kind, self.tooltip):
            return
        self.kind, self.tooltip = kind, tooltip
        try:
            nid = self._data(0x2 | 0x4)
            self.api.Shell_NotifyIconW(1, ctypes.byref(nid))                    # NIM_MODIFY
        except Exception:
            pass

    def notify(self, title: str, text: str, warning: bool = False) -> None:
        """A small pop-up message from the icon (shown as a notification)."""
        if not self.added:
            return
        try:
            nid = self._data(0x10)                                             # NIF_INFO
            nid.szInfoTitle = title[:63]
            nid.szInfo = text[:255]
            nid.dwInfoFlags = (2 if warning else 1) | 0x10       # warning/info, no sound
            self.api.Shell_NotifyIconW(1, ctypes.byref(nid))
        except Exception:
            pass

    def stop(self) -> None:
        api = self.api
        if api is None:
            return
        try:
            if self.added:
                self.api.Shell_NotifyIconW(2, ctypes.byref(self._data(0)))    # NIM_DELETE
            self.added = False
            for handle in self.icons.values():
                api.DestroyIcon(handle)
            self.icons.clear()
            if self.hwnd:
                api.DestroyWindow(self.hwnd)
                self.hwnd = None
            if self.hinstance is not None:
                api.UnregisterClassW(self.CLASS_NAME, self.hinstance)
        except Exception:
            pass

    def _window_proc(self, hwnd, message, wparam, lparam):
        try:
            if message == self.WM_TRAY:
                event = lparam & 0xFFFF
                if event in (0x0202, 0x0203):        # left button up, double-click
                    self.on_command("open")
                elif event in (0x0205, 0x007B):      # right button up, context menu
                    self._show_menu()
                return 0
            if message == self.taskbar_created and self.taskbar_created:
                self._add()                          # Explorer restarted: put the icon back
                return 0
        except Exception:
            pass                                     # never let an error reach Windows
        return self.api.DefWindowProcW(hwnd, message, wparam, lparam)

    def _show_menu(self) -> None:
        api = self.api
        label, enabled = self.menu_state()
        menu = api.CreatePopupMenu()
        if not menu:
            return
        try:
            api.AppendMenuW(menu, 0, self.ID_OPEN, "Open Free VPN")
            api.AppendMenuW(menu, 0 if enabled else 0x1, self.ID_TOGGLE, label)  # 0x1: greyed
            api.AppendMenuW(menu, 0x800, 0, None)                                 # separator
            api.AppendMenuW(menu, 0, self.ID_QUIT, "Quit Free VPN")
            api.SetMenuDefaultItem(menu, self.ID_OPEN, 0)
            point = wintypes.POINT()
            api.GetCursorPos(ctypes.byref(point))
            api.SetForegroundWindow(self.hwnd)       # so the menu closes when you click away
            chosen = api.TrackPopupMenu(menu, 0x100 | 0x2 | 0x80, point.x, point.y, 0,
                                        self.hwnd, None)   # return the choice, right button
            api.PostMessageW(self.hwnd, 0, 0, 0)
        finally:
            api.DestroyMenu(menu)
        command = {self.ID_OPEN: "open", self.ID_TOGGLE: "toggle",
                   self.ID_QUIT: "quit"}.get(chosen)
        if command:
            self.on_command(command)


# --------------------------------------------------------------------------
# Look and feel: colors, fonts and widget styles for the normal and dark looks
# --------------------------------------------------------------------------

THEMES = {
    "light": {
        # The map
        "sea": "#f6f9f8", "shallow": "#d8eaf0", "shallow2": "#bfdde7", "grid": "#8fa9b3",
        "land": "#f3e2ae", "coast": "#a88f4d", "land_border": "#cdb673",
        "pin": "#14294a", "pin_halo": "#f8f3df", "route": "#c44803", "route_fg": "#ffffff",
        # The dark blue cards on it: status, menu, and the dock with the controls
        "panel": "#14294a", "panel_text": "#ffffff", "panel_muted": "#b9cbe2",
        "panel_line": "#2f4a74", "panel_hover": "#24406c", "panel_on": "#35558a",
        "panel_warn": "#ffb46b", "seg": "#0b1b34", "seg_on": "#ffffff", "seg_on_text": "#14294a",
        "go": "#ffb936", "go_hover": "#ffc65c", "go_press": "#eba21a", "on_go": "#2b1500",
        # The sheet with the server list, the log or the settings, and dialogs
        "surface": "#fff8e8", "surface2": "#fbecca", "surface3": "#f5dfae",
        "border": "#ecd7a6", "border_strong": "#c9ae74",
        "text": "#14294a", "muted": "#55617a", "disabled": "#a3a08f",
        "accent": "#b84304", "current": "#b84304",
        "red": "#c5321f", "red_text": "#b02815", "red_tint": "#fbd8c8",
        "sel_bg": "#e3edfb", "sel_fg": "#14294a", "stripe": "#fdf2da",
        "banner_bg": "#ffe1d2", "banner_fg": "#5c1a08", "banner_border": "#e9a287",
        "info_bg": "#dceafb", "info_fg": "#14294a", "info_border": "#9dbbe0",
    },
    "dark": {
        "sea": "#0d212d", "shallow": "#12303f", "shallow2": "#184152", "grid": "#34525f",
        "land": "#62563a", "coast": "#97824d", "land_border": "#7a6b45",
        "pin": "#f7e8c2", "pin_halo": "#22251f", "route": "#ffb936", "route_fg": "#2b1500",
        "panel": "#1d3a63", "panel_text": "#ffffff", "panel_muted": "#b4c8e2",
        "panel_line": "#3a5a8a", "panel_hover": "#2b4d7f", "panel_on": "#3b629c",
        "panel_warn": "#ffb46b", "seg": "#112644", "seg_on": "#ffffff", "seg_on_text": "#14294a",
        "go": "#ffb936", "go_hover": "#ffc65c", "go_press": "#eba21a", "on_go": "#2b1500",
        "surface": "#14263f", "surface2": "#1c3252", "surface3": "#274368",
        "border": "#2b4467", "border_strong": "#4b6890",
        "text": "#eaf1fa", "muted": "#a4b6cf", "disabled": "#64799a",
        "accent": "#ffb936", "current": "#ffb936",
        "red": "#f0705c", "red_text": "#ff9180", "red_tint": "#46272a",
        "sel_bg": "#2d5084", "sel_fg": "#ffffff", "stripe": "#182c48",
        "banner_bg": "#43281f", "banner_fg": "#ffd2bf", "banner_border": "#7c4a38",
        "info_bg": "#1d4470", "info_fg": "#e6f0fc", "info_border": "#4775ab",
    },
}


def paint_title_bar(window, c: dict) -> None:
    """Give the window's title bar the dark blue of the cards (Windows 11), or at least
    make it dark (Windows 10)."""
    if not IS_WINDOWS:
        return

    def colorref(color):
        r, g, b = (int(255 * v + 0.5) for v in hex_rgb(color))
        return r | g << 8 | b << 16
    try:
        window.update_idletasks()
        user32, dwmapi = ctypes.windll.user32, ctypes.windll.dwmapi
        user32.GetParent.restype = wintypes.HWND
        user32.GetParent.argtypes = [wintypes.HWND]
        dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD,
                                                 ctypes.c_void_p, wintypes.DWORD]
        hwnd = user32.GetParent(window.winfo_id())

        def set_attribute(attribute, number) -> bool:
            value = ctypes.c_int(number)
            return dwmapi.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(value),
                                                ctypes.sizeof(value)) == 0
        # DWMWA_USE_IMMERSIVE_DARK_MODE (its new number, or else the old one)
        if not set_attribute(20, 1):
            set_attribute(19, 1)
        set_attribute(35, colorref(c["panel"]))        # DWMWA_CAPTION_COLOR
        set_attribute(36, colorref(c["panel_text"]))   # DWMWA_TEXT_COLOR
    except Exception:
        pass


class Skin:
    """Fonts, generated images and ttk styles. Sizes are in "design pixels" and
    go through px() so the app looks right on high-DPI (125%, 150%...) screens."""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.scale = max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
        self.style = ttk.Style(root)
        self.style.theme_use("clam")
        self.images: dict = {}        # keeps the generated images alive
        self._made: set[str] = set()  # themes whose images already exist
        self._flags: dict | None = None
        self.name = ""
        self.c = THEMES["light"]
        self._make_fonts()
        # Don't leave a focus ring stuck on a button after it's clicked with the
        # mouse; keyboard users still get one when they Tab to it.
        for cls in ("TButton", "TCheckbutton"):
            root.bind_class(cls, "<ButtonRelease-1>", self._drop_focus, add="+")

    def _drop_focus(self, event) -> None:
        try:
            if event.widget.winfo_exists():
                event.widget.winfo_toplevel().focus_set()
        except (tk.TclError, AttributeError):
            pass

    def px(self, n: float) -> int:
        return int(round(n * self.scale))

    def _make_fonts(self) -> None:
        root = self.root
        # Font names, ignoring case (some systems list them in lowercase).
        have = {name.lower(): name for name in tkfont.families(root)}

        def first(*names):
            return next((have[n.lower()] for n in names if n.lower() in have), None)

        default = tkfont.nametofont("TkDefaultFont")
        base = (first("Segoe UI", "Inter", "Helvetica Neue", "Noto Sans", "DejaVu Sans")
                or default.actual("family"))
        semibold = first("Segoe UI Semibold")
        mono = first("Cascadia Mono", "Consolas", "DejaVu Sans Mono", "Liberation Mono") or "Courier"
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(name).configure(family=base, size=10)
            except tk.TclError:
                pass

        def make(size, strong=False):
            """size: in points, or in design pixels if it's negative."""
            size = -self.px(-size) if size < 0 else size
            if strong and semibold:
                return tkfont.Font(root=root, family=semibold, size=size)
            return tkfont.Font(root=root, family=base, size=size,
                               weight="bold" if strong else "normal")

        self.f_base = make(10)
        self.f_small = make(9)
        self.f_strong = make(10, True)
        self.f_small_strong = make(9, True)
        self.f_brand = make(12, True)
        # "Connected", and smaller ones for longer texts
        self.f_status = [make(-size, True) for size in (30, 26, 22)]
        self.f_sheet = make(-20, True)       # "Server list"
        self.f_text = make(-14)
        self.f_text_strong = make(-14, True)
        self.f_place = make(-19, True)       # the country in the dock
        self.f_go = make(-17, True)
        self.f_option = make(-15)
        self.f_option_on = make(-15, True)
        self.f_pin = make(-13, True)         # the pings on the map
        self.f_mono = tkfont.Font(root=root, family=mono, size=9)

    # ---- generated image elements -------------------------------------------

    def _element(self, name: str, default, *states, **options) -> None:
        """Register an image as a ttk element, with other images for states such
        as ("active", image) or ("disabled", "selected", image)."""
        spec = [str(default)]
        for *state, image in states:
            spec += [" ".join(state), str(image)]
        args = []
        for key, value in options.items():
            args += ["-" + key, value]
        self.root.tk.call("ttk::style", "element", "create", name, "image", spec, *args)

    def _make_elements(self, T: str, c: dict) -> None:
        px = self.px
        line = float(max(1, round(self.scale)))   # border thickness

        def keep(key, pixmap):
            image = pixmap.photo(self.root)
            self.images[T, key] = image
            return image

        # Buttons and other rounded parts, by how round they are
        def nine(radius):
            side = 2 * px(radius) + 2
            return dict(border=px(radius) + 1, padding=0, sticky="nsew", width=side, height=side)

        def box(key, fill, border=None, radius=8, middle=48):
            """A rounded box: drawn small, then given a wide flat middle (see
            Pixmap.stretched) so Tk can stretch it cheaply."""
            size = 2 * px(radius) + 2
            small = panel_pixmap(size, size, px(radius), fill, border, line)
            return keep(key, small.stretched(px(middle), px(middle)))

        def clear(key, radius=8):
            side = 2 * px(radius) + 2 + px(48)
            return keep(key, Pixmap(side, side))

        self._element(f"{T}.Inset.bg", box("inset", c["surface2"], middle=160), **nine(8))
        self._element(f"{T}.Btn.bg", box("btn", c["surface2"], c["border"]),
                      ("disabled", box("btn_d", c["surface"], c["border"])),
                      ("pressed", box("btn_p", c["surface3"], c["border_strong"])),
                      ("active", box("btn_a", c["surface3"], c["border_strong"])),
                      ("focus", box("btn_f", c["surface2"], c["accent"])), **nine(8))
        for style in ("Banner", "Info"):          # the buttons on a banner
            key = style.lower()
            back, text, edge = c[key + "_bg"], c[key + "_fg"], c[key + "_border"]
            self._element(f"{T}.{style}.bg", box(key, mix(back, text, 0.06), edge),
                          ("disabled", box(key + "_d", back, edge)),
                          ("pressed", box(key + "_p", mix(back, text, 0.2), edge)),
                          ("active", box(key + "_a", mix(back, text, 0.13), edge)),
                          ("focus", box(key + "_f", mix(back, text, 0.06), text)), **nine(8))
        self._element(f"{T}.Primary.bg", box("pri", c["go"]),
                      ("disabled", box("pri_d", c["surface3"])),
                      ("pressed", box("pri_p", c["go_press"])),
                      ("active", box("pri_a", c["go_hover"])),
                      ("focus", box("pri_f", c["go"], c["text"])), **nine(8))
        self._element(f"{T}.Danger.bg",
                      box("dng", c["surface"], mix(c["red"], c["surface"], 0.5)),
                      ("pressed", box("dng_p", c["red_tint"], c["red"])),
                      ("active", box("dng_a", c["red_tint"], c["red"])),
                      ("focus", box("dng_f", c["surface"], c["red"])), **nine(8))
        self._element(f"{T}.Ghost.bg", clear("ghost"),
                      ("pressed", box("ghost_p", c["surface3"])),
                      ("active", box("ghost_a", c["surface2"])), **nine(8))
        # In the dock: the big button (quieter for "Cancel"), the switch between
        # "Everything" and "Discord only", and the location box
        self._element(f"{T}.Go.bg", box("go", c["go"], radius=10),
                      ("disabled", box("go_d", c["panel_hover"], radius=10)),
                      ("pressed", box("go_p", c["go_press"], radius=10)),
                      ("active", box("go_a", c["go_hover"], radius=10)),
                      ("focus", box("go_f", c["go"], c["panel_text"], radius=10)), **nine(10))
        self._element(f"{T}.Quiet.bg", box("quiet", c["panel_hover"], c["panel_muted"], 10),
                      ("disabled", box("quiet_d", c["panel_hover"], radius=10)),
                      ("pressed", box("quiet_p", c["panel_on"], c["panel_text"], 10)),
                      ("active", box("quiet_a", c["panel_on"], c["panel_muted"], 10)),
                      ("focus", box("quiet_f", c["panel_hover"], c["panel_text"], 10)),
                      **nine(10))
        self._element(f"{T}.Seg.bg", box("seg", c["seg"], radius=11), **nine(11))
        self._element(f"{T}.Option.bg", clear("option"),
                      ("disabled", clear("option_d")),
                      ("active", box("option_a", c["panel_hover"])),
                      ("focus", box("option_f", c["seg"], c["panel_muted"])), **nine(8))
        self._element(f"{T}.OptionOn.bg", box("option_on", c["seg_on"]),
                      ("focus", box("option_on_f", c["seg_on"], c["go"])), **nine(8))
        self._element(f"{T}.Field.bg", clear("field"),
                      ("active", box("field_a", c["panel_hover"])),
                      ("focus", box("field_f", c["panel"], c["panel_muted"])), **nine(8))
        self._element(f"{T}.Combo.arrow",
                      keep("chevron", chevron_pixmap(px(30), px(16), c["panel_text"],
                                                     max(1.6, 2.0 * self.scale))), sticky="")
        # The menu at the top right
        self._element(f"{T}.Nav.bg", clear("nav"),
                      ("pressed", box("nav_p", c["panel_on"])),
                      ("active", box("nav_a", c["panel_hover"])),
                      ("focus", box("nav_f", c["panel"], c["panel_muted"])), **nine(8))
        self._element(f"{T}.NavOn.bg", box("nav_on", c["panel_on"]),
                      ("focus", box("nav_on_f", c["panel_on"], c["panel_text"])), **nine(8))

        # Next to the status: a ring while the VPN is off, filled in while it is on
        d = px(14)
        for key, color, inner in (("idle", c["panel_muted"], 2.0), ("busy", c["go"], 2.0),
                                  ("on", c["go"], 9.0), ("error", c["panel_warn"], 4.5)):
            dot = Pixmap(d, d)
            dot.fill(sdf_circle(d / 2, d / 2, 6.5 * self.scale), color)
            if inner < 6.5:
                dot.fill(sdf_circle(d / 2, d / 2, (6.5 - inner) * self.scale), c["panel"])
            keep("dot_" + key, dot)
        self.images[T, "power"] = PowerArt(px(24), px(24) / 2, 0.68).render(
            self.root, [], c["on_go"])

        # On/off switches
        w, h = px(36), px(20)
        off = keep("sw_off", switch_pixmap(w, h, c["border_strong"], c["surface"], False))
        on = keep("sw_on", switch_pixmap(w, h, c["accent"], c["surface"], True))
        off_d = keep("sw_off_d", switch_pixmap(w, h, c["surface3"], c["disabled"], False))
        on_d = keep("sw_on_d", switch_pixmap(w, h, mix(c["accent"], c["surface"], 0.6),
                                             c["surface"], True))
        self._element(f"{T}.Switch.ind", off, ("disabled", "selected", on_d),
                      ("disabled", off_d), ("selected", on), sticky="")

        # Slim scrollbars: one for the sheet, one for recessed parts
        tw = px(14)
        for key, color in (("trough", c["surface"]), ("trough2", c["surface2"])):
            trough = Pixmap(tw, px(64))
            trough.fill(lambda x, y: -1.0, color)
            self._element(f"{T}.Scroll.{key}", keep(key, trough), border=0,
                          padding=(px(4), px(2)), sticky="ns", height=px(8))
        r = px(3)

        def thumb(key, color):
            small = panel_pixmap(2 * r + 2, 2 * r + 2, r, color)
            return keep(key, small.stretched(0, px(40)))
        self._element(f"{T}.Scroll.thumb", thumb("thumb", c["border_strong"]),
                      ("pressed", thumb("thumb_p", c["muted"])),
                      ("active", thumb("thumb_a", c["muted"])),
                      border=r, padding=0, sticky="nsew", width=2 * r, height=px(28))

    def flag(self, code: str) -> tk.PhotoImage | str:
        """The country's flag for the dock ("" if there is none)."""
        key = "flag", code
        if key not in self.images:
            if self._flags is None:
                self._flags = read_flags()
            w, h = self.px(46), self.px(34.5)
            self.images[key] = photo_from_rgba(
                self.root, w, h, flag_rgba(self._flags[code], w, h, self.px(5))
            ) if code in self._flags else ""
        return self.images[key]

    @staticmethod
    def fit(text: str, font: tkfont.Font, width: int) -> str:
        """The text, cut off with "…" if it's wider than that."""
        if font.measure(text) <= width:
            return text
        while text and font.measure(text + "…") > width:
            text = text[:-1].rstrip()
        return text + "…"

    # ---- styles ---------------------------------------------------------------

    def apply(self, name: str) -> None:
        """Switch every ttk widget to the normal ("light") or dark look."""
        self.name = T = name
        c = self.c = THEMES[name]
        if T not in self._made:
            self._make_elements(T, c)
            self._made.add(T)
        px, st = self.px, self.style
        self.root.configure(background=c["sea"])

        st.configure(".", background=c["surface"], foreground=c["text"], font=self.f_base,
                     bordercolor=c["border"], lightcolor=c["surface"], darkcolor=c["surface"],
                     troughcolor=c["surface"], fieldbackground=c["surface2"],
                     selectbackground=c["sel_bg"], selectforeground=c["sel_fg"],
                     insertcolor=c["text"], focuscolor=c["accent"])
        st.map(".", background=[], foreground=[("disabled", c["disabled"])],
               selectbackground=[], selectforeground=[], bordercolor=[],
               lightcolor=[], darkcolor=[])

        # Frames
        def rounded(element):
            return [("Panel.background", {"sticky": "nsew"}), (element, {"sticky": "nsew"})]
        st.configure("TFrame", background=c["surface"])
        st.configure("Panel.TFrame", background=c["panel"])
        st.configure("PanelLine.TFrame", background=c["panel_line"])
        st.layout("Seg.TFrame", rounded(f"{T}.Seg.bg"))
        st.configure("Seg.TFrame", background=c["panel"])
        st.layout("Inset.TFrame", rounded(f"{T}.Inset.bg"))
        st.configure("Inset.TFrame", background=c["surface"])
        st.configure("Banner.TFrame", background=c["banner_bg"])
        st.configure("Info.TFrame", background=c["info_bg"])

        # Text (without the border that clam draws around labels, so that text lines up
        # with the buttons above and below it)
        st.layout("TLabel", [("Label.fill", {"sticky": "nsew", "children": [
            ("Label.padding", {"sticky": "nsew", "children": [
                ("Label.label", {"sticky": "nsew"})]})]})])
        st.configure("TLabel", background=c["surface"], foreground=c["text"], font=self.f_base)
        st.configure("Muted.TLabel", foreground=c["muted"], font=self.f_small)
        st.configure("Sheet.TLabel", font=self.f_sheet)
        st.configure("Brand.TLabel", font=self.f_brand)
        st.configure("Link.TLabel", foreground=c["accent"], font=self.f_small)
        for style, color, font in (
                ("PanelStatus", c["panel_text"], self.f_status[0]),
                ("PanelText", c["panel_muted"], self.f_text),
                ("PanelValue", c["panel_text"], self.f_text_strong),
                ("PanelWarn", c["panel_warn"], self.f_text_strong)):
            st.configure(f"{style}.TLabel", foreground=color, font=font, background=c["panel"])
        st.configure("Banner.TLabel", background=c["banner_bg"], foreground=c["banner_fg"],
                     font=self.f_small)
        st.configure("BannerTitle.TLabel", background=c["banner_bg"],
                     foreground=c["banner_fg"], font=self.f_strong)
        st.configure("Info.TLabel", background=c["info_bg"], foreground=c["info_fg"],
                     font=self.f_small)
        st.configure("InfoTitle.TLabel", background=c["info_bg"], foreground=c["info_fg"],
                     font=self.f_strong)

        # Buttons
        def button(element):
            return [("Button.background", {"sticky": "nsew"}),
                    (element, {"sticky": "nsew", "children": [
                        ("Button.padding", {"sticky": "nsew", "children": [
                            ("Button.label", {"sticky": "nsew"})]})]})]
        normal, small = (px(14), px(7)), (px(10), px(4))
        st.layout("TButton", button(f"{T}.Btn.bg"))
        st.configure("TButton", background=c["surface"], foreground=c["text"],
                     font=self.f_base, padding=normal, anchor="center", width=-6,
                     relief="flat", borderwidth=0)
        st.map("TButton", background=[], foreground=[("disabled", c["disabled"])],
               bordercolor=[], lightcolor=[], darkcolor=[])
        for style, color in (("Go", c["on_go"]), ("Quiet", c["panel_text"])):
            st.layout(f"{style}.TButton", button(f"{T}.{style}.bg"))
            st.configure(f"{style}.TButton", background=c["panel"], foreground=color,
                         font=self.f_go, padding=(px(14), px(10)), space=px(10))
            st.map(f"{style}.TButton", foreground=[("disabled", c["panel_muted"])])
        for style, color, font in (("Option", c["panel_muted"], self.f_option),
                                   ("OptionOn", c["seg_on_text"], self.f_option_on)):
            st.layout(f"{style}.TButton", button(f"{T}.{style}.bg"))
            st.configure(f"{style}.TButton", background=c["seg"], foreground=color, font=font,
                         padding=(px(17), px(12)), width=0)
            st.map(f"{style}.TButton", foreground=[
                ("disabled", mix(c["panel_muted"], c["seg"], 0.55))])
        for style in ("Nav", "NavOn"):
            st.layout(f"{style}.TButton", button(f"{T}.{style}.bg"))
            st.configure(f"{style}.TButton", background=c["panel"], foreground=c["panel_text"],
                         font=self.f_text_strong, padding=(px(14), px(8)), width=0)
        for style, key in (("Banner", "banner"), ("Info", "info")):
            st.layout(f"{style}.TButton", button(f"{T}.{style}.bg"))
            st.configure(f"{style}.TButton", background=c[key + "_bg"],
                         foreground=c[key + "_fg"])
        st.layout("InfoPrimary.TButton", button(f"{T}.Primary.bg"))
        st.configure("InfoPrimary.TButton", background=c["info_bg"], foreground=c["on_go"],
                     font=self.f_strong)
        st.layout("Ghost.TButton", button(f"{T}.Ghost.bg"))
        st.configure("Ghost.TButton", foreground=c["muted"], font=self.f_small, padding=small)
        # Buttons in the "close?" dialog
        st.layout("SmallPrimary.TButton", button(f"{T}.Primary.bg"))
        st.configure("SmallPrimary.TButton", foreground=c["on_go"], font=self.f_strong)
        st.layout("SmallDanger.TButton", button(f"{T}.Danger.bg"))
        st.configure("SmallDanger.TButton", foreground=c["red_text"], font=self.f_strong)

        # On/off switches (ttk checkbuttons with a different picture)
        st.layout("Switch.TCheckbutton", [
            ("Checkbutton.background", {"sticky": "nsew"}),
            ("Checkbutton.padding", {"sticky": "nsew", "children": [
                (f"{T}.Switch.ind", {"side": "right", "sticky": ""}),
                ("Checkbutton.label", {"side": "left", "sticky": "w"})]})])
        st.configure("Switch.TCheckbutton", background=c["surface"], foreground=c["text"],
                     font=self.f_small, padding=(0, px(4)))
        st.map("Switch.TCheckbutton", background=[],
               foreground=[("disabled", c["disabled"])])
        st.configure("Setting.Switch.TCheckbutton", font=self.f_strong)
        st.configure("Strong.TLabel", font=self.f_strong)

        # Location box
        st.layout("TCombobox", [
            ("Combobox.background", {"sticky": "nsew"}),
            (f"{T}.Field.bg", {"sticky": "nsew", "children": [
                (f"{T}.Combo.arrow", {"side": "right", "sticky": ""}),
                ("Combobox.padding", {"expand": "1", "sticky": "nsew", "children": [
                    ("Combobox.textarea", {"sticky": "nsew"})]})]})])
        st.configure("TCombobox", background=c["panel"], foreground=c["panel_text"],
                     fieldbackground=c["panel"], selectbackground=c["panel"],
                     selectforeground=c["panel_text"], padding=(px(7), px(3), 0, px(3)))
        st.map("TCombobox", background=[], fieldbackground=[], bordercolor=[],
               foreground=[("disabled", c["panel_muted"])], arrowcolor=[],
               selectbackground=[], selectforeground=[])
        st.configure("ComboboxPopdownFrame", background=c["surface"],
                     bordercolor=c["border_strong"], lightcolor=c["surface"],
                     darkcolor=c["surface"], relief="solid", borderwidth=1)
        for option, value in (("background", c["surface"]), ("foreground", c["text"]),
                              ("selectBackground", c["sel_bg"]),
                              ("selectForeground", c["sel_fg"]), ("font", self.f_base)):
            self.root.option_add("*TCombobox*Listbox." + option, value)

        # Server table
        row_height = self.f_base.metrics("linespace") + px(14)
        st.configure("Treeview", background=c["surface"], fieldbackground=c["surface"],
                     foreground=c["text"], font=self.f_base, rowheight=row_height,
                     borderwidth=0, relief="flat", bordercolor=c["surface"],
                     lightcolor=c["surface"], darkcolor=c["surface"])
        st.map("Treeview", background=[("selected", c["sel_bg"])],
               foreground=[("selected", c["sel_fg"])], bordercolor=[],
               lightcolor=[], darkcolor=[])
        # Tk 8.6 insets cell text by 4 pixels on its own; Tk 9 doesn't. Allow for
        # that so the headings line up with the text under them on both.
        builtin_inset = 4 if tk.TkVersion < 9 else 0
        st.configure("Treeview.Cell", padding=(px(8) - builtin_inset, 0))
        st.configure("Treeview.Heading", background=c["surface"], foreground=c["muted"],
                     font=self.f_small_strong, relief="flat", borderwidth=0,
                     padding=(px(8), px(8)), bordercolor=c["surface"],
                     lightcolor=c["surface"], darkcolor=c["surface"])
        st.map("Treeview.Heading", background=[("active", c["surface2"])],
               foreground=[("active", c["text"])])

        # Scrollbars. The "Off" versions keep the space but draw no handle; they
        # are used while everything fits and there is nothing to scroll.
        for style, trough in (("Vertical.TScrollbar", "trough"),
                              ("Inset.Vertical.TScrollbar", "trough2")):
            st.layout(style, [(f"{T}.Scroll.{trough}", {"sticky": "ns", "children": [
                (f"{T}.Scroll.thumb", {"expand": "1", "sticky": "nsew"})]})])
            st.map(style, background=[])
            st.layout("Off." + style, [(f"{T}.Scroll.{trough}", {"sticky": "ns"})])
            st.map("Off." + style, background=[])

    def style_dropdown(self, combobox: ttk.Combobox) -> None:
        """The location box's drop-down list is an old-style Tk listbox; recolor
        it by hand so it matches the theme."""
        c = self.c
        try:
            popdown = self.root.tk.call("ttk::combobox::PopdownWindow", combobox)
            self.root.tk.call(f"{popdown}.f.l", "configure",
                              "-background", c["surface"], "-foreground", c["text"],
                              "-selectbackground", c["sel_bg"],
                              "-selectforeground", c["sel_fg"], "-font", self.f_base,
                              "-borderwidth", self.px(6), "-relief", "flat",
                              "-highlightthickness", 0, "-activestyle", "none")
        except tk.TclError:
            pass


class Chart(tk.Canvas):
    """The map that fills the window: a dot with the lowest ping for every country that
    has servers, and the line from you to the server. The other parts of the window lie
    on it as cards (see put() and App._arrange)."""

    TRAVEL_MS = 1700          # how long the dot takes along the line while connecting

    def __init__(self, parent, skin: "Skin", on_pick):
        super().__init__(parent, highlightthickness=0, bd=0)
        self.skin = skin
        self.on_pick = on_pick                # (country code, double-clicked)
        self.c: dict = {}
        self.spots = country_spots()
        self.home = home_country()
        self.places: dict = {}                # code -> (name, lowest ping or None, servers)
        self.target: tuple | None = None      # (code, name, ping) of the server
        self.kind = "idle"                    # idle, busy, on or error
        self.busy_since = 0.0
        self.windows: dict = {}               # card -> the canvas item with its contents
        self.cards: dict = {}                 # card -> ((x0, y0, x1, y1), color, edge color)
        self.moved = False                    # a card changed since the last refresh()
        self.view: tuple | None = None        # map_view() of the picture that is shown
        self.size = (0, 0)
        self.pictures: dict = {}              # dots and so on, per theme
        self.line_photo = None
        self.pins: dict = {}                  # code -> (x, y) on the canvas
        self.hovered = ""
        self.path: list = []                  # the line, as points at equal distances
        self.travel_job = None
        self.travel_item = None
        self.draw_job = None
        self.drawing = 0                      # number of the newest drawing
        self.map_item = self.create_image(0, 0, anchor="nw")
        self.map_photo = None
        self.bind("<Configure>", self._resized, add="+")
        self.bind("<Motion>", self._hover)
        self.bind("<Leave>", lambda e: self._show_hover(""))
        self.bind("<Button-1>", lambda e: self._click(e, False))
        self.bind("<Double-Button-1>", lambda e: self._click(e, True))

    # ---- the map picture ------------------------------------------------------

    def set_palette(self, c: dict) -> None:
        self.c = c
        self.pictures.clear()
        self.configure(background=c["sea"])
        self._draw_soon(0)

    def _resized(self, event) -> None:
        if (event.width, event.height) != self.size:
            first = self.size == (0, 0)
            self.size = (event.width, event.height)
            self._draw_soon(0 if first else 120)

    def _draw_soon(self, delay: int) -> None:
        """Redraw the map, once the window has stopped changing size."""
        if self.draw_job is not None:
            self.after_cancel(self.draw_job)
        self.draw_job = self.after(delay, self._draw_map)

    def _draw_map(self) -> None:
        self.draw_job = None
        width, height = self.size
        if width < 50 or height < 50 or not self.c:
            return
        self.drawing += 1
        number, colors, done = self.drawing, dict(self.c), []
        threading.Thread(target=lambda: done.append(draw_world(width, height, colors)),
                         daemon=True).start()

        def finish(tries=0):
            if number != self.drawing:
                return                        # a newer one has been started
            if not done:
                if tries < 1000:
                    self.after(15, finish, tries + 1)
                return
            self.map_photo = tk.PhotoImage(
                master=self, data=base64.b64encode(done[0]).decode("ascii"), format="png")
            self.itemconfigure(self.map_item, image=self.map_photo)
            self.view = map_view(width, height)
            self.refresh()
        self.after(15, finish)

    # ---- the cards on the map -----------------------------------------------------

    def put(self, name: str, window, box: tuple | None, color="", edge="") -> int:
        """Show a part of the window on the map, on a card with round corners. box is its
        left, top, width and height (height 0: what the contents need), or None to take it
        away. Returns where the card ends at the bottom."""
        tag = "card-" + name
        if name not in self.windows:
            self.windows[name] = self.create_window(0, 0, window=window, anchor="nw",
                                                    state="hidden")
        item = self.windows[name]
        if box is None:
            if self.cards.pop(name, None):
                self.itemconfigure(item, state="hidden")
                self.delete(tag)
                self.moved = True
            return 0
        # The contents are a plain rectangle, just small enough to fit inside the corners.
        px = self.skin.px
        inset = px(5)
        x, y, width, height = box
        bottom = y + (height or window.winfo_reqheight() + 2 * inset)
        card = ((x, y, x + width, bottom), color, edge)
        if self.cards.get(name) != card:
            self.cards[name] = card
            self.moved = True
            self.delete(tag)
            self._round_box(card[0], px(14), edge or color, ("cards", tag))
            if edge:
                line = max(1, px(1))
                self._round_box((x + line, y + line, x + width - line, bottom - line),
                                px(14) - line, color, ("cards", tag))
        self.coords(item, x + inset, y + inset)
        self.itemconfigure(item, state="normal", width=width - 2 * inset,
                           height=height and height - 2 * inset)
        return bottom

    def settle(self) -> None:
        """After the cards have been placed: move the dots and labels out of their way."""
        if self.moved and self.draw_job is None:      # a new map picture does it as well
            self.refresh()

    def _round_box(self, box, radius: int, color: str, tags) -> None:
        """A filled box with round corners: a disc in every corner, and boxes between."""
        key = ("disc", radius, color)
        if key not in self.pictures:
            pm = Pixmap(2 * radius, 2 * radius)
            pm.fill(sdf_circle(radius, radius, radius), color)
            self.pictures[key] = pm.photo(self)
        x0, y0, x1, y1 = box
        for x in (x0, x1 - 2 * radius):
            for y in (y0, y1 - 2 * radius):
                self.create_image(x, y, image=self.pictures[key], anchor="nw", tags=tags)
        self.create_rectangle(x0 + radius, y0, x1 - radius, y1, width=0, fill=color, tags=tags)
        self.create_rectangle(x0, y0 + radius, x1, y1 - radius, width=0, fill=color, tags=tags)

    # ---- dots, labels and the line ----------------------------------------------

    def show(self, kind: str, target: tuple | None, places: dict | None = None) -> None:
        """What to show: the state, the server's (code, name, ping), and the countries."""
        if places is not None:
            self.places = places
        elif (kind, target) == (self.kind, self.target):
            return
        if kind != self.kind:
            self.busy_since = time.monotonic()
        self.kind, self.target = kind, target
        self.refresh()

    def _spot(self, code: str) -> tuple | None:
        if code not in self.spots or self.view is None:
            return None
        scale, left, top = self.view
        x, y = self.spots[code]
        x, y = x * scale + left, y * scale + top
        width, height = self.size
        edge, away = self.skin.px(20), self.skin.px(13)

        def inside(x, y, box):
            return box[0] - away < x < box[2] + away and box[1] - away < y < box[3] + away
        x, y = min(max(x, edge), width - edge), min(max(y, edge), height - edge)
        # A dot under a card goes to the nearest side of it. (A banner is only there for a
        # while: the dots under that stay where they are.)
        cards = [card[0] for name, card in self.cards.items() if name != "notice"]
        for box in cards:
            if inside(x, y, box):
                sides = [(box[0] - away, y), (box[2] + away, y),
                         (x, box[1] - away), (x, box[3] + away)]
                free = [(math.hypot(a - x, b - y), a, b) for a, b in sides
                        if edge <= a <= width - edge and edge <= b <= height - edge
                        and not any(inside(a, b, other) for other in cards)]
                if free:
                    _, x, y = min(free)
        return x, y

    def _picture(self, key: str) -> tk.PhotoImage:
        if key not in self.pictures:
            c, scale = self.c, self.skin.scale
            radius, ring, fill, edge = {
                "pin": (4.5, 0.0, c["pin"], c["pin"]),
                "target": (8.0, 0.0, c["route"], c["route"]),
                "home": (7.3, 2.6, c["sea"], c["route"]),
                "traveller": (6.0, 2.0, c["route"], c["sea"])}[key]
            size = 2 * math.ceil(radius * scale + 1)
            pm = Pixmap(size, size)
            pm.fill(sdf_circle(size / 2, size / 2, radius * scale), edge)
            if ring:
                pm.fill(sdf_circle(size / 2, size / 2, (radius - ring) * scale), fill)
            self.pictures[key] = pm.photo(self)
        return self.pictures[key]

    def _words(self, x, y, anchor, text, color, halo, font) -> None:
        """Text with a thin edge in another color, so it can be read on the map."""
        d = 1.6 * self.skin.scale
        for k in range(8):
            a = k * math.pi / 4
            self.create_text(x + d * math.cos(a), y + d * math.sin(a), text=text, fill=halo,
                             font=font, anchor=anchor, tags="live")
        self.create_text(x, y, text=text, fill=color, font=font, anchor=anchor, tags="live")

    def refresh(self) -> None:
        """Draw the dots, the labels and the line again."""
        self._stop_travel()
        self.delete("live", "hover")
        self.hovered = ""
        self.moved = False
        self.pins.clear()
        self.path = []
        if self.view is None or "sheet" in self.cards:
            return
        px, c = self.skin.px, self.c
        taken = [card[0] for card in self.cards.values()]       # what labels mustn't cover

        def show(spot, radius):
            """Whether a dot isn't under a banner. If so, labels stay off it as well."""
            x, y = spot
            box = (x - radius, y - radius, x + radius, y + radius)
            free = self._free(box, cards)
            taken.append(box)
            return free
        cards = list(taken)
        code = self.target[0] if self.target else ""
        end, home = self._spot(code), self._spot(self.home)
        for name in self.places:
            spot = self._spot(name)
            if spot is not None and show(spot, px(5)):
                self.pins[name] = spot
        home_free = home is not None and show(home, px(8))
        if end is not None:
            line = (self.kind in ("busy", "on") and home is not None and self.home != code)
            tag = self._place_tag(end, self._tag_text(*self.target[1:]),
                                  leftwards=line and home[0] > end[0])
            taken.append(tag)
            show(end, px(8))
        if end is not None and line:
            self._draw_line(home, end, dashed=self.kind == "busy")
        for name, spot in self.pins.items():
            if name != code:
                self.create_image(*spot, image=self._picture("pin"), tags="live")
        if home_free:
            self.create_image(*home, image=self._picture("home"), tags="live")
            self._label(home, "You", c["route"], c["sea"], taken, px(12))
        # The closest countries get their label first; one that has no room gets none
        # (pointing at its dot shows it).
        for name in sorted(self.pins, key=lambda n: (self.places[n][1] or 9999, n)):
            ping = self.places[name][1]
            if ping is not None and name != code:
                self._label(self.pins[name], str(ping), c["pin"], c["pin_halo"], taken, px(10))
        if end is not None:
            self.create_image(*end, image=self._picture("target"), tags="live")
            self._draw_tag(tag, self._tag_text(*self.target[1:]), c["route"], c["route_fg"],
                           "live")
        if self.kind == "busy":
            self._start_travel(end)
        self.tag_raise("cards")

    @staticmethod
    def _free(box, taken) -> bool:
        return all(box[2] <= t[0] or box[0] >= t[2] or box[3] <= t[1] or box[1] >= t[3]
                   for t in taken)

    def _in_window(self, box, margin) -> bool:
        return (box[0] >= margin and box[1] >= margin and box[2] <= self.size[0] - margin
                and box[3] <= self.size[1] - margin)

    def _label(self, spot, text, color, halo, taken, away) -> None:
        font = self.skin.f_pin
        width, high = font.measure(text), font.metrics("ascent")
        x, y = spot
        for anchor, dx, dy, x0, y0 in (
                ("w", away, 0, away, -high / 2), ("e", -away, 0, -away - width, -high / 2),
                ("s", 0, -away * 0.7, -width / 2, -away * 0.7 - high),
                ("n", 0, away * 0.7, -width / 2, away * 0.7)):
            box = (x + x0 - 1, y + y0, x + x0 + width + 1, y + y0 + high)
            if self._in_window(box, 2) and self._free(box, taken):
                taken.append(box)
                self._words(x + dx, y + dy, anchor, text, color, halo, font)
                return

    @staticmethod
    def _tag_text(name: str, ping: int | None) -> str:
        return name if ping is None else f"{name} {ping} ms"

    def _place_tag(self, spot, text, leftwards=False) -> tuple:
        """Where the colored label of a dot goes: next to it (on the left if possible, with
        leftwards), inside the window and not under a card."""
        px = self.skin.px
        width, height = self.skin.f_pin.measure(text) + px(20), px(28)
        x, y = round(spot[0]), round(spot[1])
        right, left, most = x + px(15), x - px(15) - width, self.size[0] - px(8) - width
        places = [(a, b, a + width, b + height) for b in (y - px(33), y + px(5))
                  for a in ((left, right) if leftwards else (right, left))]
        places += [(min(max(right, px(8)), most), b, min(max(right, px(8)), most) + width,
                    b + height) for b in (y - px(15) - height, y + px(15))]
        cards = [card[0] for card in self.cards.values()]
        return next((box for box in places if self._in_window(box, px(8))
                     and self._free(box, cards)), places[-2])

    def _draw_tag(self, box, text, color, text_color, tag) -> None:
        self._round_box(box, self.skin.px(8), color, tag)
        self.create_text(box[0] + self.skin.px(10), (box[1] + box[3]) / 2, text=text,
                         anchor="w", fill=text_color, font=self.skin.f_pin, tags=tag)

    def _draw_line(self, start, end, dashed: bool) -> None:
        """The curved line from you to the server."""
        px = self.skin.px
        distance = math.hypot(end[0] - start[0], end[1] - start[1])
        middle = ((start[0] + end[0]) / 2,
                  min(start[1], end[1]) - min(46 * self.view[0], distance * 0.25))
        curve = []
        for i in range(101):
            t = i / 100
            curve.append(tuple((1 - t) ** 2 * a + 2 * t * (1 - t) * m + t * t * b
                               for a, m, b in zip(start, middle, end)))
        # The same curve as points at equal distances (for the dashes and the moving dot)
        steps, walked, step = [curve[0]], 0.0, max(1.0, self.skin.scale)
        for (ax, ay), (bx, by) in zip(curve, curve[1:]):
            length = math.hypot(bx - ax, by - ay)
            while length and walked + step <= length:
                walked += step
                steps.append((ax + (bx - ax) * walked / length,
                              ay + (by - ay) * walked / length))
            walked -= length
        self.path = steps
        margin = px(4)
        x0 = int(min(x for x, _ in curve)) - margin
        y0 = int(min(y for _, y in curve)) - margin
        raster = Raster(max(x for x, _ in curve) - x0 + margin,
                        max(y for _, y in curve) - y0 + margin)
        local = [(x - x0, y - y0) for x, y in steps]
        if dashed:
            for i in range(0, len(local) - 1, 16):
                raster.ribbon(local[i:i + 10], 2.6 * self.skin.scale)
        else:
            raster.ribbon(local, 2.6 * self.skin.scale)
        self.line_photo = raster.photo(self, self.c["route"])
        self.create_image(x0, y0, image=self.line_photo, anchor="nw", tags="live")

    # ---- the moving dot while connecting -------------------------------------------

    def _start_travel(self, end) -> None:
        self.travel_item = self.create_image(0, 0, image=self._picture("traveller"),
                                             state="hidden", tags="live")

        def move():
            t = ((time.monotonic() - self.busy_since) * 1000 / self.TRAVEL_MS) % 1.0
            if self.path:                          # along the line, gently in and out
                t = t * t * (3 - 2 * t)
                x, y = self.path[int(t * (len(self.path) - 1))]
            elif end is not None:                  # no line: around the server's dot
                r = self.skin.px(15)
                x = end[0] + r * math.sin(2 * math.pi * t)
                y = end[1] - r * math.cos(2 * math.pi * t)
            else:
                self.travel_job = self.after(40, move)
                return
            self.coords(self.travel_item, x, y)
            self.itemconfigure(self.travel_item, state="normal")
            self.travel_job = self.after(33, move)
        move()

    def _stop_travel(self) -> None:
        if self.travel_job is not None:
            self.after_cancel(self.travel_job)
            self.travel_job = None
        self.travel_item = None

    # ---- the mouse ----------------------------------------------------------------

    def _pin_at(self, x: float, y: float) -> str:
        near = min(((math.hypot(px_ - x, py_ - y), code)
                    for code, (px_, py_) in self.pins.items()), default=(1e9, ""))
        return near[1] if near[0] <= self.skin.px(13) else ""

    def _hover(self, event) -> None:
        self._show_hover(self._pin_at(event.x, event.y))

    def _show_hover(self, code: str) -> None:
        if code == self.hovered:
            return
        self.hovered = code
        self.delete("hover")
        self.configure(cursor="hand2" if code else "")
        if code in self.places and not (self.target and code == self.target[0]):
            name, ping, count = self.places[code]
            text = self._tag_text(name, ping) + f"  ·  {count} server{'s' if count != 1 else ''}"
            if self.kind in ("busy", "on"):
                text += "  ·  double-click to switch"
            self._draw_tag(self._place_tag(self.pins[code], text), text, self.c["pin"],
                           self.c["pin_halo"], "hover")

    def _click(self, event, twice: bool) -> None:
        code = self._pin_at(event.x, event.y)
        if code:
            self._show_hover("")
            self.on_pick(code, twice)


# --------------------------------------------------------------------------
# Window
# --------------------------------------------------------------------------

def with_article(country: str) -> str:
    """The country's name inside a sentence: "the United Kingdom", "Japan"."""
    the = country.startswith("United ") or country in ("Netherlands", "Philippines")
    return f"the {country}" if the else country


def fmt_speed(bps: int) -> str:
    mbps = bps / 1_000_000
    return f"{mbps:.0f} Mbps" if mbps >= 10 else f"{mbps:.1f} Mbps"


def fmt_uptime(ms: int) -> str:
    minutes = ms // 60000
    if minutes >= 1440:
        days = minutes // 1440
        return f"{days} day" + ("s" if days != 1 else "")
    if minutes >= 60:
        return f"{minutes // 60} h"
    return f"{minutes} min"


def fmt_ping(ping: int | None) -> str:
    return "—" if ping is None else f"{ping} ms"


SORT_KEYS = {
    "country": (lambda s: (s.country.lower(), -s.score), False),
    "host": (lambda s: s.host.lower(), False),
    "proto": (lambda s: (s.proto, -s.score), False),
    "ping": (lambda s: s.my_ping if s.my_ping is not None else 10 ** 9, False),
    "speed": (lambda s: s.speed_bps, True),
    "users": (lambda s: s.sessions, False),
    "uptime": (lambda s: s.uptime_ms, True),
}

CARD_WIDTH = 292          # of the status, in design pixels

COLUMNS = [
    # key, heading, width, anchor
    ("country", "Country", 104, "w"),     # these two grow to fill the space
    ("host", "Server", 114, "w"),
    ("proto", "Type", 58, "center"),
    ("ping", "Ping", 70, "e"),
    ("speed", "Speed", 94, "e"),
    ("users", "Users", 86, "e"),
    ("uptime", "Online for", 84, "e"),
]


# Typical widest values, used to size the columns (see App.set_theme).
COLUMN_SAMPLES = {"country": "United Kingdom", "host": "\u2605 public-vpn-000",
                  "proto": "UDP", "ping": "999 ms", "speed": "9999 Mbps", "users": "9999",
                  "uptime": "99 days"}


def auto_scrollbar(scrollbar: ttk.Scrollbar, style: str):
    """A scroll callback that hides the scrollbar's handle while everything
    fits, without changing the layout."""
    def update(first, last):
        fits = float(first) <= 0.0 and float(last) >= 1.0
        wanted = ("Off." if fits else "") + style
        if str(scrollbar.cget("style")) != wanted:
            scrollbar.configure(style=wanted)
        scrollbar.set(first, last)
    return update


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.settings = load_settings()
        self.skin = Skin(root)
        self.events: queue.Queue = queue.Queue()
        self.servers: list[Server] = []
        self.filtered: list[Server] = []   # servers in the chosen country, best first
        self.visible: list[Server] = []    # same, in the table's sort order
        self.best: Server | None = None    # the one Connect tries first
        self.country_labels: dict[str, str] = {}
        self.sort_col: str | None = None
        self.sort_reverse = False
        self.hover_row: str | None = None
        self.tab = "map"                   # or "servers", "log", "settings"
        self.conn: VpnConnection | None = None
        self.state = "idle"
        self.session = 0                   # bumps whenever the user starts/stops
        self.candidates: list[Server] = []
        self.attempt_no = 0
        self.attempt_started = 0.0
        self.connected_at = 0.0
        self._pending_stops = 0            # old openvpn processes still closing
        self._tidying = False              # taking out an old Discord-only DNS rule
        self.mode = self.settings.get("mode", "all")   # "all" or "discord"
        if self.mode not in ("all", "discord") or not SPLIT_SUPPORTED:
            self.mode = "all"
        self.setting_up = False            # Discord-only mode is being switched on
        self.auto_connect_pending = bool(self.settings.get("auto_connect"))
        # Reconnecting by itself: "keep_trying" is on once a connection has worked
        # (or auto-connect started one) and off again when the user disconnects.
        self.keep_trying = False
        self.automatic = False             # the current attempts were started by the app
        self.last_server: Server | None = None
        self.reconnect_round = 0
        self.reconnect_job = None
        self.reconnect_at = 0.0
        self._list_retries = 0
        self._autostart_wanted = False
        self._show_server: socket.socket | None = None
        self.tray: TrayIcon | None = None
        self.update: dict | None = None     # a newer version GitHub told us about
        self.update_busy = False
        self.update_shown = False           # the banner about it
        self.update_job = None
        self.countdown_job = None           # counting down to an automatic update
        self.resuming = RESUME_ARG in sys.argv[1:]   # restarted by an update while connected
        if self.resuming:
            self.auto_connect_pending = True
        self._close_dialog: tk.Toplevel | None = None
        self._close_buttons: dict = {}
        self._closing = False
        self._close_deadline = 0.0
        self.original_ip: str | None = None
        self.openvpn = find_openvpn(self.settings.get("openvpn_path", ""))

        self._build_ui()
        self.set_theme("dark" if self.settings.get("dark") else "light")
        self._set_state("idle", "Not connected", "Loading the list of free servers…")
        self._arrange()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self._poll)
        self.root.after(1000, self._tick)
        self.refresh_servers()
        self._check_ip(initial=True)
        if SPLIT_SUPPORTED and self.settings.get("split_dirty"):
            # Free VPN was killed (or the PC lost power) while Discord-only mode
            # was on. Take its DNS rule out again, or Discord can't be looked up.
            self._tidying = True           # connecting waits: this would remove its rule too
            self._run_in_background(remove_discord_dns_rule, "tidied")
        if IS_WINDOWS and self.settings.get("autostart"):
            # Keep the sign-in task pointing at this copy, in case the folder was
            # moved or Python was updated since it was made.
            self._run_in_background(lambda: set_autostart(True), "autostart_refresh")
        self._start_show_listener()
        self._start_tray()
        if TRAY_ARG in sys.argv[1:] and self.tray is not None:
            self.root.withdraw()      # it was next to the clock when it updated: stay there
        if UPDATED_ARG in sys.argv[1:]:
            tried = str(self.settings.get("update_tried") or "")
            if is_newer(tried, APP_VERSION):
                # The new file couldn't be put in place, so the old version started again.
                self._log(f"Version {tried} couldn't be installed; this is still {APP_VERSION}")
                self._show_update(f"Free VPN {tried} couldn't be installed",
                                  f"You still have version {APP_VERSION}. Free VPN offers the "
                                  "update again in a moment.", busy=False, offer=False)
            else:
                self._log(f"Updated to version {APP_VERSION}")
                self._show_update(f"Free VPN was updated to version {APP_VERSION}",
                                  "\u201cWhat's new\u201d shows what changed.", busy=False,
                                  offer=False)
                self._notify("Free VPN was updated", f"You now have version {APP_VERSION}.")
        self.update_job = self.root.after(UPDATE_FIRST_CHECK_MS, self._auto_check_update)

    # ---- layout -----------------------------------------------------------

    def _build_ui(self) -> None:
        root, sk = self.root, self.skin
        px = sk.px
        root.title(APP_NAME)
        width = min(px(1060), root.winfo_screenwidth() - px(40))
        height = min(px(610), root.winfo_screenheight() - px(110))
        root.geometry(f"{width}x{height}")
        root.minsize(min(px(980), width), min(px(570), height))

        def logo(n):   # the app's icon: a blue disc with the power symbol
            return PowerArt(n, n * 0.48, 0.42).render(
                root, [(disc(n * 0.48), THEMES["light"]["accent"])], "#ffffff")
        sk.images["icons"] = [logo(n) for n in (64, 32, 16)]
        try:
            root.iconphoto(True, *sk.images["icons"])
        except tk.TclError:
            pass

        self.chart = Chart(root, sk, self._pick_country)
        self.chart.pack(fill="both", expand=True)
        self.chart.bind("<Configure>", lambda e: self._arrange(), add="+")

        # ---------------- the dock at the bottom: where, what for, and the button ----
        # (made first, so that the Tab key gets there first)
        dock = self.dock = ttk.Frame(self.chart, style="Panel.TFrame",
                                     padding=(px(19), 0, px(9), 0))
        dock.rowconfigure(0, weight=1)
        dock.columnconfigure(1, weight=1)
        self.place_flag = ttk.Label(dock, style="PanelText.TLabel", cursor="hand2")
        self.place_flag.grid(row=0, column=0)
        place = ttk.Frame(dock, style="Panel.TFrame")
        place.grid(row=0, column=1, sticky="w")
        # The country the VPN goes to. It is the list to choose another one from, as well.
        self.country_var = tk.StringVar(value=ANY_COUNTRY)
        self.place_var = tk.StringVar()
        self.place_box = ttk.Frame(place, style="Panel.TFrame", height=px(34))
        self.place_box.pack_propagate(False)
        self.place_box.pack(anchor="w")
        self.country_box = ttk.Combobox(
            self.place_box, textvariable=self.place_var, height=12, state="readonly",
            values=[ANY_COUNTRY], font=sk.f_place, cursor="hand2",
            postcommand=lambda: root.after_idle(self._mark_country))
        self.country_box.pack(fill="both", expand=True)
        self.country_box.bind("<<ComboboxSelected>>", lambda e: self._choose_country())
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.country_box.bind(sequence, lambda e: "break")   # don't change it by accident
        self.place_detail = tk.StringVar()
        place_label = ttk.Label(place, textvariable=self.place_detail, style="PanelText.TLabel",
                                padding=(px(8), 0, 0, 0), cursor="hand2")
        place_label.pack(anchor="w")
        for label in (self.place_flag, place_label):
            label.bind("<Button-1>", lambda e: self._open_countries())

        modes = ttk.Frame(dock, style="Seg.TFrame", padding=px(5))
        modes.grid(row=0, column=2, padx=(px(12), px(26)))
        self.mode_buttons = {}
        for key, text in (("all", "Everything"), ("discord", "Discord only")):
            button = ttk.Button(modes, text=text, style="Option.TButton", cursor="hand2",
                                command=lambda k=key: self.set_mode(k))
            column = len(self.mode_buttons)
            button.grid(row=0, column=column, sticky="ew")
            modes.columnconfigure(column, minsize=sk.f_option_on.measure(text) + px(40))
            self.mode_buttons[key] = button
        if not SPLIT_SUPPORTED:
            self.mode_buttons["discord"].state(["disabled"])
        self.action_btn = ttk.Button(dock, text="Connect", style="Go.TButton", compound="left",
                                     cursor="hand2", command=self.primary_action)
        self.action_btn.grid(row=0, column=3, sticky="ew", ipady=px(8))
        dock.columnconfigure(3, minsize=px(206))

        # ---------------- the menu at the top right ----------------
        self.menu = ttk.Frame(self.chart, style="Panel.TFrame")
        self.tab_buttons = {}
        for key, text in (("servers", "Server list"), ("log", "Log"), ("settings", "Settings")):
            button = ttk.Button(self.menu, text=text, style="Nav.TButton", cursor="hand2",
                                command=lambda k=key: self.show_tab("map" if self.tab == k else k))
            button.pack(side="left", padx=(px(2) if self.tab_buttons else 0, 0))
            self.tab_buttons[key] = button

        # ---------------- the card at the top left: the status ----------------
        self.card = ttk.Frame(self.chart, style="Panel.TFrame",
                              padding=(px(19), px(15), px(19), px(17)))
        self.card.columnconfigure(1, weight=1)
        self.card.bind("<Configure>", lambda e: self._arrange())
        self.status_dot = ttk.Label(self.card, style="PanelText.TLabel",
                                    padding=(0, px(2), px(11), 0))
        self.status_dot.grid(row=0, column=0)
        self.status_var = tk.StringVar()
        self.status_label = ttk.Label(self.card, textvariable=self.status_var, justify="left",
                                      style="PanelStatus.TLabel", wraplength=px(222))
        self.status_label.grid(row=0, column=1, sticky="w")
        self.detail_var = tk.StringVar()
        ttk.Label(self.card, textvariable=self.detail_var, style="PanelText.TLabel",
                  wraplength=px(CARD_WIDTH - 48), justify="left"
                  ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(px(6), 0))
        ttk.Frame(self.card, style="PanelLine.TFrame", height=max(1, px(1))
                  ).grid(row=2, column=0, columnspan=2, sticky="ew", pady=px(16))
        facts = ttk.Frame(self.card, style="Panel.TFrame")
        facts.grid(row=3, column=0, columnspan=2, sticky="ew")
        facts.columnconfigure(1, weight=1)
        self.ip_var = tk.StringVar(value="Checking…")
        self.clock_var = tk.StringVar(value="—")
        self.fact_labels = {}
        for row, (text, var) in enumerate((("Connected for", self.clock_var),
                                           ("Your IP address", self.ip_var))):
            key = ttk.Label(facts, text=text, style="PanelText.TLabel")
            key.grid(row=row, column=0, sticky="w", pady=(0, px(5)))
            value = ttk.Label(facts, textvariable=var, style="PanelValue.TLabel")
            value.grid(row=row, column=1, sticky="e", pady=(0, px(5)))
            self.fact_labels[text] = (key, value)
        self.ip_label = value

        self.dns_var = tk.BooleanVar(value=bool(self.settings["prevent_dns_leaks"]))
        self.failover_var = tk.BooleanVar(value=bool(self.settings["auto_failover"]))
        self.autostart_var = tk.BooleanVar(value=IS_WINDOWS and bool(self.settings["autostart"]))
        self.auto_connect_var = tk.BooleanVar(value=bool(self.settings["auto_connect"]))
        self.reconnect_var = tk.BooleanVar(value=bool(self.settings["auto_reconnect"]))
        self.tray_var = tk.BooleanVar(value=bool(self.settings["tray"]))

        # ---------------- under the menu: banners (one at a time) ----------------
        self.notices = ttk.Frame(self.chart)
        self.notices.bind("<Configure>", lambda e: self._arrange())

        # "Install OpenVPN" banner (shown only when it's missing)
        self.banner = ttk.Frame(self.notices, style="Banner.TFrame", padding=(px(13), px(9)))
        ttk.Label(self.banner, text="One more step: install OpenVPN",
                  style="BannerTitle.TLabel").pack(anchor="w")
        banner_text = ttk.Label(
            self.banner, style="Banner.TLabel", justify="left",
            text="Free VPN uses the free, official OpenVPN client to make the encrypted "
                 "connection. Install it with the default options, then press "
                 "“Check again”.")
        banner_text.pack(anchor="w", fill="x", pady=(px(2), px(10)))
        banner_buttons = ttk.Frame(self.banner, style="Banner.TFrame")
        banner_buttons.pack(anchor="w")
        for text, command in (
                ("Download OpenVPN", lambda: webbrowser.open(OPENVPN_DOWNLOAD_URL)),
                ("Check again", self.recheck_openvpn),
                ("Locate openvpn.exe…", self.locate_openvpn)):
            ttk.Button(banner_buttons, text=text, style="Banner.TButton",
                       command=command).pack(side="left", padx=(0, px(8)))

        # "A new version is available" banner (shown only then)
        self.update_banner = ttk.Frame(self.notices, style="Info.TFrame", padding=(px(13), px(9)))
        self.update_title = tk.StringVar()
        self.update_text = tk.StringVar()
        ttk.Label(self.update_banner, textvariable=self.update_title,
                  style="InfoTitle.TLabel").pack(anchor="w")
        update_label = ttk.Label(self.update_banner, textvariable=self.update_text,
                                 style="Info.TLabel", justify="left")
        update_label.pack(anchor="w", fill="x", pady=(px(2), px(10)))
        update_buttons = ttk.Frame(self.update_banner, style="Info.TFrame")
        update_buttons.pack(anchor="w")
        self.update_now_btn = ttk.Button(update_buttons, text="Update now",
                                         style="InfoPrimary.TButton", command=self.install_update)
        self.update_now_btn.pack(side="left", padx=(0, px(8)))
        self.whats_new_btn = ttk.Button(
            update_buttons, text="What's new", style="Info.TButton",
            command=lambda: webbrowser.open((self.update or {}).get("page", RELEASES_PAGE)))
        self.whats_new_btn.pack(side="left", padx=(0, px(8)))
        self.update_later_btn = ttk.Button(update_buttons, text="Not now", style="Info.TButton",
                                           command=self._hide_update)
        self.update_later_btn.pack(side="left")

        # ---------------- under them: the sheet with the server list, log or settings ----
        sheet = self.sheet = ttk.Frame(self.chart, padding=(px(15), px(9)))
        head = ttk.Frame(sheet)
        head.pack(fill="x")
        self.sheet_title = ttk.Label(head, style="Sheet.TLabel")
        self.sheet_title.pack(side="left")
        ttk.Button(head, text="Back to map", command=lambda: self.show_tab("map")
                   ).pack(side="right")
        self.refresh_btn = ttk.Button(head, text="Refresh list", command=self.refresh_servers)
        self.list_note = tk.StringVar()
        self.list_note_label = ttk.Label(head, textvariable=self.list_note, style="Muted.TLabel")

        self.stack = ttk.Frame(sheet)
        self.stack.pack(fill="both", expand=True, pady=(px(10), 0))
        self.stack.rowconfigure(0, weight=1)
        self.stack.columnconfigure(0, weight=1)
        servers_view = ttk.Frame(self.stack)
        log_view = ttk.Frame(self.stack)
        settings_view = ttk.Frame(self.stack)
        self.views = {"servers": servers_view, "log": log_view, "settings": settings_view}
        for view in self.views.values():
            view.grid(row=0, column=0, sticky="nsew")

        table = ttk.Frame(servers_view)
        table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(table, columns=[c[0] for c in COLUMNS], show="headings",
                                 selectmode="browse")
        for key, heading, width, anchor in COLUMNS:
            self.tree.heading(key, text=heading, anchor=anchor,
                              command=lambda k=key: self._sort_by(k))
            self.tree.column(key, width=px(width), minwidth=px(56), anchor=anchor,
                             stretch=key in ("country", "host"))
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=auto_scrollbar(scroll, "Vertical.TScrollbar"))
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Double-1>", self._on_double_click)
        self.tree.bind("<Return>", lambda e: self.connect_selected())
        self.tree.bind("<Motion>", lambda e: self._set_hover_row(self.tree.identify_row(e.y)))
        self.tree.bind("<Leave>", lambda e: self._set_hover_row(None))

        below = ttk.Frame(servers_view)
        below.pack(side="bottom", fill="x", pady=(px(10), 0), before=table)
        self.connect_sel_btn = ttk.Button(below, text="Connect to selected server",
                                          command=self.connect_selected)
        self.connect_sel_btn.pack(side="left")
        self.sheet_note = tk.StringVar(value="or double-click a server")
        ttk.Label(below, style="Muted.TLabel", textvariable=self.sheet_note
                  ).pack(side="left", padx=(px(10), 0))

        log_box = ttk.Frame(log_view, style="Inset.TFrame", padding=px(10))
        log_box.pack(fill="both", expand=True)
        self.log_text = tk.Text(log_box, wrap="none", height=5, width=20, state="disabled",
                                font=sk.f_mono, relief="flat", borderwidth=0,
                                highlightthickness=0, padx=px(4), pady=px(2))
        log_scroll = ttk.Scrollbar(log_box, orient="vertical", command=self.log_text.yview,
                                   style="Off.Inset.Vertical.TScrollbar")
        self.log_text.configure(
            yscrollcommand=auto_scrollbar(log_scroll, "Inset.Vertical.TScrollbar"))
        log_scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)
        log_buttons = ttk.Frame(log_view)
        log_buttons.pack(side="bottom", fill="x", pady=(px(10), 0), before=log_box)
        ttk.Button(log_buttons, text="Copy log", command=self.copy_log).pack(side="left")
        ttk.Label(log_buttons, style="Muted.TLabel",
                  text="If something goes wrong, the answer is usually in here."
                  ).pack(side="left", padx=(px(10), 0))

        # Settings: a title (with a switch, where there is something to switch)
        # and a plain-language explanation under it. It scrolls if the window is
        # too small to show it all.
        explanations = []
        canvas = self.settings_canvas = tk.Canvas(settings_view, highlightthickness=0, bd=0,
                                                  yscrollincrement=px(24))
        settings_scroll = ttk.Scrollbar(settings_view, orient="vertical", command=canvas.yview,
                                        style="Off.Vertical.TScrollbar")
        canvas.configure(yscrollcommand=auto_scrollbar(settings_scroll, "Vertical.TScrollbar"))
        settings_scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        settings_body = ttk.Frame(canvas)
        body_item = canvas.create_window(0, 0, window=settings_body, anchor="nw")
        settings_body.bind("<Configure>",
                           lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(body_item, width=e.width))

        def wheel(event):
            if canvas.yview() == (0.0, 1.0):
                return            # everything fits: nothing to scroll
            if getattr(event, "num", 0) in (4, 5):           # Linux
                step = -1 if event.num == 4 else 1
            else:                                            # Windows
                step = -1 if event.delta > 0 else 1
            canvas.yview_scroll(step * 2, "units")
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            settings_view.bind(sequence, wheel)
        self._settings_wheel = wheel

        def setting(title, text, variable=None, enabled=True, command=None, first=False):
            gap = 0 if first else px(10)
            if variable is None:
                ttk.Label(settings_body, text=title, style="Strong.TLabel"
                          ).pack(anchor="w", pady=(gap + px(4), 0))
                switch = None
            else:
                switch = ttk.Checkbutton(settings_body, text=title, variable=variable,
                                         style="Setting.Switch.TCheckbutton",
                                         command=command or self._save_options)
                switch.pack(fill="x", pady=(gap, 0))
                if not enabled:
                    switch.state(["disabled"])
            label = ttk.Label(settings_body, text=text, style="Muted.TLabel", justify="left")
            label.pack(anchor="w", pady=(0, px(2)))
            explanations.append(label)
            return switch

        self.autostart_switch = setting(
            "Start Free VPN when Windows starts",
            "Opens Free VPN as soon as you sign in, without the permission question. To "
            "connect by itself too, also switch on the next one.",
            self.autostart_var, enabled=IS_WINDOWS, command=self._toggle_autostart, first=True)
        setting("Connect automatically when Free VPN opens",
                "Connects to the closest server, in the mode you picked last (Everything or "
                "Discord only), as soon as Free VPN opens and the internet is up. Also when it "
                "starts with Windows.", self.auto_connect_var)
        self.tray_switch = setting(
            "Hide next to the clock when kept running",
            "\u201cKeep running\u201d hides Free VPN in the icons next to the clock. Click the "
            "icon to open it; right-click it to connect, disconnect or quit. With this off, "
            "it stays on the taskbar and in Alt+Tab.", self.tray_var, enabled=TRAY_SUPPORTED)
        setting("Reconnect automatically if the connection drops",
                "Tries the same server again first, then others, waiting a little longer "
                "after each try. Disconnect stops it.", self.reconnect_var)
        setting("Prevent DNS leaks",
                "Looks up website names through the VPN, so your internet provider can't see "
                "which sites you visit. Used in \u201cEverything\u201d mode.",
                self.dns_var, enabled=IS_WINDOWS)
        setting("Try the next server if one fails",
                "Volunteer servers are often busy or offline, and some can't reach Discord. "
                "With this on, Free VPN tries up "
                f"to {MAX_SERVERS_TO_TRY} servers before giving up.", self.failover_var)
        setting("About \u201cDiscord only\u201d",
                "Only Discord uses the VPN; games and everything else keep your normal "
                "connection and IP address. Servers in countries that block Discord, such as "
                "Russia and Turkey, aren't used. If Discord was already open when you connected, "
                "quit it completely (also from the icons next to the clock) and reopen it.")
        setting("Closing the window",
                "The X button asks whether to keep Free VPN running in the background or to "
                "quit. While it is minimized, the VPN stays on.")
        self.check_updates_var = tk.BooleanVar(value=bool(self.settings["check_updates"]))
        setting("Update automatically",
                "Looks for a new version of Free VPN on GitHub when it opens and twice a day, "
                f"and installs it by itself after a {UPDATE_COUNTDOWN}-second warning. Free VPN "
                "closes for a few seconds, then opens again and reconnects.",
                self.check_updates_var)
        self.dark_var = tk.BooleanVar(value=bool(self.settings["dark"]))
        setting("Dark look", "The map at night: dark blue, with orange buttons.",
                self.dark_var, command=lambda: self.toggle_theme(self.dark_var.get()))
        version_row = ttk.Frame(settings_body)
        version_row.pack(fill="x", pady=(px(6), px(4)))
        ttk.Label(version_row, text=f"You have version {APP_VERSION}.", style="Muted.TLabel"
                  ).pack(side="left")
        self.check_now_btn = ttk.Button(version_row, text="Check now", style="Ghost.TButton",
                                        command=lambda: self.check_update(manual=True))
        self.check_now_btn.pack(side="left", padx=(px(8), 0))
        self.update_status = tk.StringVar()
        ttk.Label(version_row, textvariable=self.update_status, style="Muted.TLabel"
                  ).pack(side="left", padx=(px(6), 0))

        # Scroll with the mouse wheel anywhere over the settings, not just the gaps.
        def bind_wheel(widget):
            for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                widget.bind(sequence, self._settings_wheel, add="+")
            for child in widget.winfo_children():
                bind_wheel(child)
        bind_wheel(canvas)

        foot = ttk.Frame(servers_view)
        foot.pack(side="bottom", fill="x", pady=(px(10), 0), before=below)
        link = ttk.Label(foot, text="vpngate.net", style="Link.TLabel", cursor="hand2")
        link.pack(side="right", anchor="s")
        link.bind("<Button-1>", lambda e: webbrowser.open(VPNGATE_URL))
        footer = ttk.Label(
            foot, style="Muted.TLabel", justify="left",
            text="Servers are run by volunteers through VPN Gate, a free research project at "
                 "the University of Tsukuba. Good for unblocking sites and hiding your IP; "
                 "don't rely on it for anything sensitive.")
        footer.pack(side="left", fill="x", expand=True)

        def rewrap(event):
            for label in explanations:
                label.configure(wraplength=max(event.width - px(60), px(200)))
        canvas.bind("<Configure>", rewrap, add="+")
        self.wrapped = [(footer, px(110)), (banner_text, 0), (update_label, 0)]

    def _arrange(self) -> None:
        """Put the status, the menu, the dock, a banner and the sheet in their places on
        the map."""
        px, chart, c = self.skin.px, self.chart, self.skin.c
        width, height = chart.winfo_width(), chart.winfo_height()
        if width < px(400) or height < px(200):
            return                                     # the window isn't there yet
        gap, between, navy = px(20), px(12), c["panel"]
        chart.put("card", self.card, (gap, gap, px(CARD_WIDTH), 0), navy)
        menu = self.menu.winfo_reqwidth() + 2 * px(5)
        top = between + chart.put("menu", self.menu, (width - gap - menu, gap, menu, 0), navy)
        dock = height - gap - px(88)
        chart.put("dock", self.dock, (gap, dock, width - 2 * gap, px(88)), navy)
        left = gap + px(CARD_WIDTH) + px(14)
        inside = width - left - gap
        for label, less in self.wrapped:
            label.configure(wraplength=max(inside - px(36) - less, px(200)))

        notice = (self.update_banner if self.update_shown
                  else self.banner if not self.openvpn else None)
        for banner in (self.update_banner, self.banner):
            if banner is notice and not banner.winfo_manager():
                banner.pack(fill="x")
            elif banner is not notice:
                banner.pack_forget()
        look = "info" if notice is self.update_banner else "banner"
        end = chart.put("notice", self.notices, notice and (left, top, inside, 0),
                        c[look + "_bg"], c[look + "_border"])
        if notice:
            top = end + between
        chart.put("sheet", self.sheet, None if self.tab == "map" else (
            left, top, inside, max(dock - between - top, px(80))), c["surface"], c["border"])
        chart.settle()

    def set_theme(self, name: str) -> None:
        sk = self.skin
        sk.apply(name)
        c = sk.c
        self.chart.set_palette(c)
        self._show_mode()
        self.settings_canvas.configure(background=c["surface"])
        self.log_text.configure(background=c["surface2"], foreground=c["text"],
                                insertbackground=c["text"], selectbackground=c["sel_bg"],
                                selectforeground=c["sel_fg"])
        # Size the columns for this PC's font: wide enough for the heading (plus
        # a sort arrow) and for typical values.
        for key, heading, width, _ in COLUMNS:
            sample = COLUMN_SAMPLES.get(key, "")
            needed = max(sk.f_small_strong.measure(heading + " \u25bc"),
                         sk.f_base.measure(sample)) + 2 * sk.px(8) + 6
            self.tree.column(key, minwidth=needed, width=needed)
        self.tree.tag_configure("current", foreground=c["current"], font=sk.f_strong)
        self.tree.tag_configure("hover", background=c["surface2"])
        self.tree.tag_configure("odd", background=c["stripe"])
        sk.style_dropdown(self.country_box)
        paint_title_bar(self.root, c)
        self._dress_state()
        self.show_tab(self.tab)

    def toggle_theme(self, dark: bool | None = None) -> None:
        dark = self.skin.name != "dark" if dark is None else bool(dark)
        self.dark_var.set(dark)
        self.settings["dark"] = dark
        save_settings(self.settings)
        self.set_theme("dark" if dark else "light")

    def _show_mode(self) -> None:
        for key, button in self.mode_buttons.items():
            button.configure(style="OptionOn.TButton" if key == self.mode else "Option.TButton")

    def _dress_state(self) -> None:
        """The pictures that go with the state: the dot next to it and the button's icon."""
        images, name = self.skin.images, self.skin.name
        self.status_dot.configure(image=images[name, "dot_" + self._tray_look()[0]])
        go = str(self.action_btn.cget("style")) == "Go.TButton"
        self.action_btn.configure(image=images[name, "power"] if go else "")

    def set_mode(self, mode: str) -> None:
        """Switch between "all" (everything through the VPN) and "discord"."""
        if mode == self.mode or (mode == "discord" and not SPLIT_SUPPORTED):
            return
        self.mode = self.settings["mode"] = mode
        save_settings(self.settings)
        self._show_mode()
        if self.last_server is not None and not self._usable([self.last_server]):
            self.last_server = None        # so reconnecting doesn't go back to it
        if self.servers:
            self._fill_countries()
        if self.state in ("connecting", "connected", "reconnecting"):
            # Already on a server: reconnect to it the new way (or to the next best one, if
            # Discord is blocked there).
            now = [self.conn.server] if self.conn is not None else self.candidates[:1]
            self._start(now + [s for s in self._best_first(self.filtered)
                               if not now or s is not now[0]])

    def show_tab(self, key: str) -> None:
        """Show the map, or over it the sheet with "servers", "log" or "settings"."""
        self.tab = key
        for name, button in self.tab_buttons.items():
            button.configure(style="NavOn.TButton" if name == key else "Nav.TButton")
        if key in self.views:
            self.views[key].tkraise()
            self.sheet_title.configure(text=self.tab_buttons[key].cget("text"))
            if key == "servers":
                self.refresh_btn.pack(side="right", padx=(0, self.skin.px(8)))
                self.list_note_label.pack(side="right", padx=(0, self.skin.px(12)))
            else:
                self.refresh_btn.pack_forget()
                self.list_note_label.pack_forget()
        self._arrange()

    # ---- updates ------------------------------------------------------------

    def _auto_check_update(self) -> None:
        self.update_job = self.root.after(UPDATE_CHECK_EVERY * 1000, self._auto_check_update)
        if self.check_updates_var.get():
            self.check_update(manual=False)

    def check_update(self, manual: bool = False) -> None:
        if self.update_busy:
            return
        self.update_busy = True
        self.check_now_btn.state(["disabled"])
        if manual:
            self.update_status.set("Checking\u2026")

        def work():
            try:
                return manual, check_for_update(), ""
            except Exception as exc:
                return manual, None, short_error(exc)
        self._run_in_background(work, "update_checked")

    def _on_update_checked(self, manual: bool, update, error: str) -> None:
        self.update_busy = False
        self.check_now_btn.state(["!disabled"])
        if error:
            self._log(f"Couldn't check for updates: {error}")
            self.update_status.set("Couldn't reach GitHub. Try again later." if manual else "")
            return
        if update is None:
            self.update_status.set("You have the newest version." if manual else "")
            return
        version = update["version"]
        self.update_status.set(f"Version {version} is available (see above).")
        first_time = self.update is None or self.update["version"] != version
        self.update = update
        if self.countdown_job is not None:
            return                    # already counting down to installing it
        if not manual and version != self.settings.get("update_tried"):
            # Install it by itself. Not a version that already failed to install,
            # though, or it would try again at every start.
            self._log(f"Update available: version {version}. It installs in "
                      f"{UPDATE_COUNTDOWN} seconds.")
            self._notify("Free VPN is updating", f"Version {version} installs in "
                         f"{UPDATE_COUNTDOWN} seconds. Free VPN reconnects by itself.")
            self._count_down_to_update(UPDATE_COUNTDOWN)
            return
        self._offer_update()
        if first_time:
            self._log(f"Update available: version {version}")
            self._notify("Update available", f"Free VPN {version} is ready. Open "
                         "Free VPN to update.")

    def _offer_update(self) -> None:
        self._show_update(f"Free VPN {self.update['version']} is available",
                          "Updating takes a few seconds. Free VPN restarts by itself and "
                          "reconnects if you're connected.", busy=False)

    def _count_down_to_update(self, seconds: int) -> None:
        """The warning before an automatic update. At 0 it installs, unless
        "Not now" (or "Update now") stopped the countdown first."""
        self.countdown_job = None
        if seconds <= 0:
            self.install_update()
            return
        self._show_update(f"Free VPN {self.update['version']} installs in {seconds} second"
                          + ("" if seconds == 1 else "s"),
                          "Free VPN closes for a few seconds, then opens again and reconnects "
                          "if you're connected. \u201cNot now\u201d waits until the next check.",
                          busy=False)
        self.countdown_job = self.root.after(1000, self._count_down_to_update, seconds - 1)

    def _stop_countdown(self) -> None:
        if self.countdown_job is not None:
            self.root.after_cancel(self.countdown_job)
            self.countdown_job = None

    def _show_update(self, title: str, text: str, busy: bool, offer: bool = True) -> None:
        """The blue banner. offer=False: just news (no "Update now"; "OK" closes it)."""
        self.update_title.set(title)
        self.update_text.set(text)
        if offer and not self.update_now_btn.winfo_manager():
            self.update_now_btn.pack(side="left", padx=(0, self.skin.px(8)),
                                     before=self.whats_new_btn)
        elif not offer:
            self.update_now_btn.pack_forget()
        self.update_later_btn.configure(text="Not now" if offer else "OK")
        for button in (self.update_now_btn, self.update_later_btn):
            button.state(["disabled"] if busy else ["!disabled"])
        self.update_shown = True
        self._arrange()

    def _hide_update(self) -> None:
        self._stop_countdown()
        self.update_shown = False
        self._arrange()

    def install_update(self) -> None:
        """Download the new version, then restart into it."""
        self._stop_countdown()
        update = self.update
        if update is None or self.update_busy:
            return
        self.update_busy = True
        self._show_update(f"Downloading Free VPN {update['version']}\u2026",
                          "This takes a few seconds.", busy=True)
        target = this_program_file()

        def work():
            try:
                return download_update(update, os.path.dirname(target)), ""
            except Exception as exc:
                return None, short_error(exc)
        self._run_in_background(work, "update_downloaded")

    def _on_update_downloaded(self, new_file, error: str) -> None:
        self.update_busy = False
        update = self.update or {}
        if not new_file:
            self._log(f"The update couldn't be downloaded: {error}")
            self._show_update(f"Free VPN {update.get('version', '')} couldn't be downloaded",
                              f"{error}. Try again, or download it from GitHub "
                              "(\u201cWhat's new\u201d).", busy=False)
            return
        target = this_program_file()
        arguments = [UPDATED_ARG]
        if self.conn is not None or self.state in ("connected", "connecting", "waiting"):
            arguments.append(RESUME_ARG)          # reconnect after the restart
        if self.tray is not None and self.root.state() == "withdrawn":
            arguments.append(TRAY_ARG)            # stay next to the clock
        if getattr(sys, "frozen", False):
            program, args = target, subprocess.list2cmdline(arguments)
        else:
            program, args = gui_python(), subprocess.list2cmdline([target] + arguments)
        self._log(f"Installing version {update.get('version')} and restarting\u2026")
        # Remembered so that if this doesn't work, it isn't tried again at every start.
        self.settings["update_tried"] = update.get("version", "")
        save_settings(self.settings)
        self._show_update(f"Installing Free VPN {update.get('version', '')}\u2026",
                          "Free VPN closes and opens again in a moment.", busy=True)
        try:
            start_update_helper(update_helper_command(new_file, target, program, args,
                                                      os.path.dirname(target), os.getpid()))
        except Exception as exc:
            self._log(f"Couldn't start the updater: {exc}")
            self._show_update("The update couldn't be installed", f"{short_error(exc)}.",
                              busy=False)
            return
        self.quit()

    # ---- state -------------------------------------------------------------

    def _set_state(self, state: str, title: str, detail: str | None = None) -> None:
        self.state = state
        self.setting_up = False
        self.status_var.set(title)
        self.status_label.configure(font=next(
            (font for font in self.skin.f_status if font.measure(title) <= self.skin.px(222)),
            self.skin.f_status[-1]))
        if detail is not None:
            self.detail_var.set(detail)
        self.root.title(APP_NAME if state == "idle" else f"{APP_NAME} – {title}")
        kind = {"idle": "idle", "connected": "on", "error": "error",
                "waiting": "error"}.get(state, "busy")
        if state in ("idle", "error"):
            text = "Connect" if self.servers or state == "idle" else "Try again"
            self.action_btn.configure(text=text, style="Go.TButton", state="normal")
        elif state == "connected":
            self.action_btn.configure(text="Disconnect", style="Go.TButton", state="normal")
        elif state == "stopping":
            self.action_btn.configure(text="Disconnecting…", style="Quiet.TButton",
                                      state="disabled")
        else:
            self.action_btn.configure(text="Cancel", style="Quiet.TButton", state="normal")
        self.connect_sel_btn.configure(state="disabled" if state == "stopping" else "normal")

        if state == "connected":
            self.connected_at = self.connected_at or time.monotonic()
        elif state != "reconnecting":
            self.connected_at = 0.0
        self._dress_state()
        self._update_clock()
        self._refresh_row_tags()
        self._update_tray(kind, title)
        self._show_place()

    def _show_place(self, places: dict | None = None) -> None:
        """The server's country, in the dock and on the map: the one you're on, or else
        the one Connect tries first."""
        server = self.best
        if self.conn is not None:
            server = self.conn.server
        elif self.state == "waiting":
            server = self.last_server or server
        elif self.state == "connecting" and self.candidates:
            server = self.candidates[0]
        kind = "idle" if self.state == "stopping" else self._tray_look()[0]
        sk, flag, name, target = self.skin, "", "No servers yet", None
        facts = []
        if server is not None:
            flag, name = sk.flag(server.country_code), server.country
            target = (server.country_code, name, server.my_ping)
            if server.my_ping is not None:
                facts.append(fmt_ping(server.my_ping))
            if self.conn is not None:
                facts.append(server.host)
            elif self._selected_country() == ANY_COUNTRY:
                facts.insert(0, ANY_COUNTRY)
        self.place_flag.configure(image=flag, padding=(0, 0, sk.px(7) if flag else 0, 0))
        name = sk.fit(name, sk.f_place, sk.px(230))
        self.place_var.set(name)
        # As wide as the name and the arrow need. Its list is wider, and opens upwards.
        width = sk.f_place.measure(name) + sk.px(48)
        self.place_box.configure(width=width)
        sk.style.configure("TCombobox", postoffset=(
            0, -sk.px(8), max(0, sk.px(300) - width), 10000))
        self.place_detail.set(", ".join(facts))
        self.chart.show(kind, target, places)

    def primary_action(self) -> None:
        """The big button: connect, or stop."""
        if self.state in ("idle", "error") and not self.servers:
            self._reload_servers()
        elif self.state in ("idle", "error"):
            self.quick_connect()
        elif self.state != "stopping":
            self.disconnect()

    def _update_clock(self) -> None:
        for label in self.fact_labels["Connected for"]:
            if self.connected_at:
                label.grid()
            else:
                label.grid_remove()
        if not self.connected_at:
            self.clock_var.set("—")
            return
        seconds = int(time.monotonic() - self.connected_at)
        hours, rest = divmod(seconds, 3600)
        self.clock_var.set(f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours
                           else f"{rest // 60:02d}:{rest % 60:02d}")

    def _tick(self) -> None:
        self._update_clock()
        if self.state == "waiting":
            left = max(0, int(self.reconnect_at - time.monotonic() + 0.99))
            self.detail_var.set(f"Trying again in {left} s\u2026  (Cancel stops it.)")
        self.root.after(1000, self._tick)

    def _show_ip(self, text: str, style: str = "PanelValue.TLabel") -> None:
        self.ip_var.set(text)
        self.ip_label.configure(style=style)

    def _save_options(self) -> None:
        self.settings["prevent_dns_leaks"] = bool(self.dns_var.get())
        self.settings["auto_failover"] = bool(self.failover_var.get())
        self.settings["auto_connect"] = bool(self.auto_connect_var.get())
        self.settings["auto_reconnect"] = bool(self.reconnect_var.get())
        self.settings["tray"] = bool(self.tray_var.get())
        self.settings["check_updates"] = bool(self.check_updates_var.get())
        save_settings(self.settings)
        if not self.settings["check_updates"] and self.countdown_job is not None:
            self._stop_countdown()            # switched off while counting down
            self._offer_update()

    def _toggle_autostart(self) -> None:
        """The "Start Free VPN when Windows starts" switch."""
        want = self._autostart_wanted = bool(self.autostart_var.get())
        self.autostart_switch.state(["disabled"])     # one change at a time

        def work():
            try:
                return set_autostart(want)
            except Exception as exc:
                return -1, short_error(exc)
        self._run_in_background(work, "autostart")

    # ---- one copy at a time -----------------------------------------------

    def _start_show_listener(self) -> None:
        """Listen for "show your window" from a second copy (see show_running_copy)."""
        try:
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.bind(("127.0.0.1", 0))
            server.listen(4)
            with open(_instance_file(), "w", encoding="ascii") as f:
                f.write(str(server.getsockname()[1]))
        except OSError:
            return
        self._show_server = server
        events = self.events

        def serve():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return       # closed when the app quits
                with conn:
                    try:
                        conn.settimeout(2)
                        if conn.recv(64).startswith(SHOW_REQUEST.strip()):
                            events.put((0, "show", None))
                            conn.sendall(SHOW_REPLY)
                    except OSError:
                        pass
        threading.Thread(target=serve, daemon=True).start()

    def _stop_show_listener(self) -> None:
        server, self._show_server = self._show_server, None
        if server is None:
            return
        port = str(server.getsockname()[1])
        server.close()
        try:
            with open(_instance_file(), encoding="ascii") as f:
                mine = f.read().strip() == port
            if mine:
                os.remove(_instance_file())
        except OSError:
            pass

    def show_window(self) -> None:
        """Bring the window back (from minimized) and to the front."""
        root = self.root
        root.deiconify()
        root.lift()
        try:
            root.attributes("-topmost", True)
            root.after(400, lambda: root.attributes("-topmost", False))
            root.focus_force()
        except tk.TclError:
            pass

    # ---- the icon next to the clock ---------------------------------------------

    def _start_tray(self) -> None:
        if not TRAY_SUPPORTED:
            return
        events = self.events
        tray = TrayIcon(lambda command: events.put((0, "tray", command)),
                        self._tray_menu_state, self._log)
        try:
            files = make_tray_icons(os.path.join(data_dir(), "icons"))
        except OSError as exc:
            self._log(f"Tray icon: couldn't save its pictures ({short_error(exc)})")
            return
        if tray.start(files):
            self.tray = tray
            self._update_tray(*self._tray_look())
        else:
            self.tray_switch.state(["disabled"])

    def _tray_look(self) -> tuple:
        kind = {"idle": "idle", "connected": "on", "error": "error",
                "waiting": "error"}.get(self.state, "busy")
        return kind, self.status_var.get()

    def _update_tray(self, kind: str, title: str) -> None:
        if self.tray is None:
            return
        tip = f"{APP_NAME}: {title}"
        if self.state == "connected" and self.conn is not None:
            where = "Discord only" if self.conn.discord_only else "everything"
            tip += f" ({self.conn.server.country}, {where})"
        self.tray.update(kind, tip)

    def _tray_menu_state(self) -> tuple:
        if self.state in ("idle", "error"):
            return "Connect", bool(self.openvpn and self.filtered)
        if self.state == "stopping":
            return "Disconnecting\u2026", False
        if self.state == "waiting":
            return "Stop reconnecting", True
        return "Disconnect", True

    def _on_tray(self, command: str) -> None:
        if command == "open":
            self.show_window()
        elif command == "toggle":
            if self.state in ("idle", "error") and not (self.openvpn and self.filtered):
                return
            self.primary_action()
        elif command == "quit":
            self.quit()

    def _window_hidden(self) -> bool:
        try:
            return self.root.state() in ("withdrawn", "iconic")
        except tk.TclError:
            return True

    def _notify(self, title: str, text: str, warning: bool = False) -> None:
        """A pop-up from the tray icon, when the window isn't in view."""
        if self.tray is not None and self._window_hidden():
            self.tray.notify(title, text, warning)

    def _keep_running(self) -> None:
        """The "Keep running" choice in the close question."""
        if self.tray is not None and self.tray_var.get():
            self.root.withdraw()
            if not self.settings.get("tray_hint_shown"):
                self.settings["tray_hint_shown"] = True
                save_settings(self.settings)
                self.tray.notify(APP_NAME, "Still running here. Click the icon to open it, "
                                 "or right-click it for more.")
        else:
            self.root.iconify()       # on the taskbar; Alt+Tab brings it back

    def _maybe_auto_connect(self, online: bool) -> None:
        """After the server list arrives: connect automatically, if that's on.
        Right after sign-in the internet may not be up yet, so wait until it is
        (for up to about two minutes): the list downloads, or servers on the
        saved list answer the ping (VPN Gate's website may be blocked or slow
        while its servers work)."""
        if not self.auto_connect_pending or self.state != "idle":
            return
        if not online and self._list_retries < STARTUP_LIST_RETRIES and not self.resuming:
            self._list_retries += 1
            self.detail_var.set("Waiting for the internet before connecting…")
            self.root.after(STARTUP_RETRY_MS, self._retry_list)
            return
        self.auto_connect_pending = False
        if self.openvpn and self.filtered:
            self._start(self._best_first(self.filtered), automatic=True)

    def _retry_list(self) -> None:
        if self.auto_connect_pending and self.state == "idle":
            self.refresh_servers()

    def _log(self, line: str) -> None:
        text = self.log_text
        at_bottom = text.yview()[1] >= 0.999
        text.configure(state="normal")
        text.insert("end", line + "\n")
        lines = int(text.index("end-1c").split(".")[0])
        if lines > 5000:
            text.delete("1.0", f"{lines - 4000}.0")
        text.configure(state="disabled")
        if at_bottom:
            text.see("end")

    def copy_log(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(self.log_text.get("1.0", "end-1c"))

    # ---- background events -------------------------------------------------

    def _poll(self) -> None:
        try:
            while True:
                try:
                    conn_id, kind, value = self.events.get_nowait()
                except queue.Empty:
                    break
                if conn_id == 0:
                    self._on_app_event(kind, value)
                else:
                    self._on_vpn_event(conn_id, kind, value)
            if (self.state == "connecting" and self.conn is not None and not self.setting_up
                    and time.monotonic() - self.attempt_started > CONNECT_TIMEOUT):
                self._attempt_failed(f"No answer after {CONNECT_TIMEOUT} seconds.")
        finally:
            # Keep polling even if handling one event went wrong.
            self.root.after(120, self._poll)

    def _run_in_background(self, work, kind: str) -> None:
        def runner():
            try:
                result = (True, work())
            except Exception as exc:
                result = (False, exc)
            self.events.put((0, kind, result))
        threading.Thread(target=runner, daemon=True).start()

    def _on_app_event(self, kind: str, value) -> None:
        if kind == "stopped":
            then, had_split = value
            self._pending_stops -= 1
            if had_split and not (self.conn and self.conn.split):
                self._clear_split_flag()      # its DNS rule is gone again
            if then is not None:
                then()
        elif kind == "tidied":
            self._tidying = False
            if not (self.conn and self.conn.split):
                self._clear_split_flag()
        elif kind == "servers":
            ok, result = value
            self.refresh_btn.configure(state="normal")
            if ok:
                servers, note, fresh, measured = result
                if not measured:
                    old = {self._key(s): s.my_ping for s in self.servers}
                    for s in servers:
                        s.my_ping = old.get(self._key(s))
                self.servers = servers
                self.list_note.set(note)
                self._fill_countries()
                if self.state == "idle" and self.detail_var.get().startswith("Loading"):
                    self.detail_var.set(READY_TEXT)
                self._maybe_auto_connect(fresh or any(s.my_ping is not None for s in servers))
            else:
                self.list_note.set("No server list")
                self._log(f"Couldn't load the server list: {short_error(result)}")
                if self.auto_connect_pending and self._list_retries < STARTUP_LIST_RETRIES:
                    self._maybe_auto_connect(False)       # try again shortly
                elif self.state in ("idle", "error") and not self.servers:
                    self.auto_connect_pending = False
                    self._set_state("error", "No servers", "Couldn't load the server list. "
                                    "Check your internet, then try again.")
        elif kind == "show":
            self.show_window()
        elif kind == "update_checked":
            self._on_update_checked(*value[1])
        elif kind == "update_downloaded":
            self._on_update_downloaded(*value[1])
        elif kind == "tray":
            self._on_tray(value)
        elif kind in ("autostart", "autostart_refresh"):
            code, output = value[1]
            if kind == "autostart_refresh":
                if code != 0:
                    self._log(f"Couldn't update the start-with-Windows task ({code}): {output}")
                return
            want = self._autostart_wanted
            if IS_WINDOWS:
                self.autostart_switch.state(["!disabled"])
            if code == 0:
                self.settings["autostart"] = want
                save_settings(self.settings)
                self._log("Start with Windows: " + ("on" if want else "off"))
            else:
                self.autostart_var.set(not want)
                self._log(f"Couldn't change the start-with-Windows task ({code}): {output}")
                messagebox.showerror(APP_NAME, "Windows didn't accept the change to "
                                     "\u201cStart Free VPN when Windows starts\u201d.\n\n"
                                     f"{output or 'No details.'}", parent=self.root)
        elif kind == "ip":
            initial, session, ip = value[1]
            if session != self.session:
                return
            if initial and self.state == "idle":
                self.original_ip = ip
            if ip is None:
                self._show_ip("Unknown")
            elif self.state == "connected" and self.conn and self.conn.discord_only:
                self._show_ip(ip)     # stays the same on purpose: only Discord uses the VPN
            elif self.state == "connected":
                if self.original_ip and ip == self.original_ip:
                    self._show_ip(ip, "PanelWarn.TLabel")
                    self.detail_var.set("Warning: your IP address didn't change, so your "
                                        "traffic may not be going through the VPN.")
                else:
                    self._show_ip(ip)
            else:
                self._show_ip(ip)

    def _check_ip(self, initial: bool = False) -> None:
        session = self.session

        def work():
            try:
                text = http_get(IP_CHECK_URL, timeout=10).decode("ascii", "replace").strip()
                ip = str(ipaddress.ip_address(text))
            except Exception:
                ip = None
            return (initial, session, ip)
        self._show_ip("Checking…")
        self._run_in_background(work, "ip")

    # ---- server list -------------------------------------------------------

    def refresh_servers(self) -> None:
        self.refresh_btn.configure(state="disabled")
        self.list_note.set("Loading servers…")
        # While the VPN carries everything, the pings would go through it too: keep the
        # ones measured before.
        measure = not self._pending_stops and (self.conn is None or self.conn.discord_only)

        def work():
            servers, note, fresh = load_servers()
            if measure:
                measure_pings(servers)
            return servers, note, fresh, measure
        self._run_in_background(work, "servers")

    def _usable(self, servers: list[Server]) -> list[Server]:
        """The servers this mode can use: for "Discord only", not those in a country that
        blocks Discord."""
        if self.mode != "discord":
            return servers
        return [s for s in servers if s.country_code.upper() not in DISCORD_BLOCKED]

    def _fill_countries(self) -> None:
        servers = self._usable(self.servers)
        hidden = len(self.servers) - len(servers)
        self.sheet_note.set("or double-click a server" + (
            f". {hidden} {'is' if hidden == 1 else 'are'} hidden: Discord is blocked there."
            if hidden else ""))
        counts: dict[str, int] = {}
        for s in servers:
            counts[s.country] = counts.get(s.country, 0) + 1
        self.country_labels = {ANY_COUNTRY: ANY_COUNTRY}
        for country in sorted(counts, key=str.lower):
            self.country_labels[f"{country}  ({counts[country]})"] = country
        self.country_box.configure(values=list(self.country_labels))
        wanted = self.settings.get("country", ANY_COUNTRY)
        label = next((lbl for lbl, c in self.country_labels.items() if c == wanted), ANY_COUNTRY)
        self.country_var.set(label)
        self._apply_filter()
        places: dict[str, tuple] = {}
        for s in servers:
            _, ping, count = places.get(s.country_code, ("", None, 0))
            if s.my_ping is not None:
                ping = s.my_ping if ping is None else min(ping, s.my_ping)
            places[s.country_code] = (s.country, ping, count + 1)
        self._show_place(places)
        if self.state == "idle":
            blocked = "Discord is blocked in "
            if wanted not in counts and any(s.country == wanted for s in self.servers):
                self.detail_var.set(f"{blocked}{with_article(wanted)}, so Free VPN uses "
                                    "another country.")
            elif self.detail_var.get().startswith(blocked):
                self.detail_var.set(READY_TEXT)

    def _reload_servers(self) -> None:
        """The big button while there is no server list."""
        if str(self.refresh_btn.cget("state")) != "disabled":
            self._set_state("idle", "Not connected", "Loading the list of free servers…")
            self.refresh_servers()

    def _pick_country(self, code: str, connect: bool) -> None:
        """A dot on the map was clicked (connect: double-clicked)."""
        country = next((s.country for s in self.servers if s.country_code == code), None)
        label = next((lbl for lbl, c in self.country_labels.items() if c == country), None)
        if label is None or self.state == "stopping":
            return
        self.country_var.set(label)
        self._on_country_change()
        if connect and not (self.conn is not None and self.conn.server.country == country):
            self.quick_connect()

    def _open_countries(self) -> None:
        """Open the list of countries (a click next to the country's name)."""
        self.root.tk.call("ttk::combobox::Post", self.country_box)

    def _mark_country(self) -> None:
        """The list of countries just opened: show which one is chosen now."""
        popdown = self.root.tk.call("ttk::combobox::PopdownWindow", self.country_box)
        labels = list(self.country_labels)
        if self.country_var.get() in labels:
            row = labels.index(self.country_var.get())
            for command in (("selection", "clear", 0, "end"), ("selection", "set", row),
                            ("activate", row), ("see", row)):
                self.root.tk.call(f"{popdown}.f.l", *command)

    def _choose_country(self) -> None:
        """A country was chosen from the list. While connected, go there right away."""
        self.country_var.set(self.place_var.get())
        self.root.focus_set()
        self._on_country_change()
        country = self._selected_country()
        if (self.conn is not None and self.state in ("connecting", "connected", "reconnecting")
                and country not in (ANY_COUNTRY, self.conn.server.country)):
            self.quick_connect()

    def _selected_country(self) -> str:
        return self.country_labels.get(self.country_var.get(), ANY_COUNTRY)

    def _on_country_change(self) -> None:
        self.country_box.selection_clear()
        self.settings["country"] = self._selected_country()
        save_settings(self.settings)
        self._apply_filter()
        self._show_place()

    def _apply_filter(self) -> None:
        country = self._selected_country()
        self.filtered = [s for s in self._usable(self.servers)
                         if country in (ANY_COUNTRY, s.country)]
        self._render_table()

    def _sort_by(self, key: str) -> None:
        if self.sort_col == key:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_col, self.sort_reverse = key, SORT_KEYS[key][1]
        self._render_table()

    def _render_table(self) -> None:
        if self.sort_col:
            rows = sorted(self.filtered, key=SORT_KEYS[self.sort_col][0], reverse=self.sort_reverse)
        else:
            rows = self._best_first(self.filtered)     # what Connect tries first on top
        self.visible = rows
        self.best = min(self.filtered, key=self._best_order(), default=None)
        self.hover_row = None
        for key, heading, _, _ in COLUMNS:
            arrow = ""
            if key == self.sort_col:
                arrow = " ▼" if self.sort_reverse else " ▲"   # both are in Segoe UI
            self.tree.heading(key, text=heading + arrow)
        self.tree.delete(*self.tree.get_children())
        good = set(self._good_keys())
        for i, s in enumerate(rows):
            host = ("\u2605 " + s.host) if self._key(s) in good else s.host   # ★ worked before
            self.tree.insert("", "end", iid=str(i), tags=self._row_tags(i), values=(
                s.country, host, s.proto, fmt_ping(s.my_ping), fmt_speed(s.speed_bps),
                s.sessions, fmt_uptime(s.uptime_ms)))

    def _row_tags(self, i: int) -> tuple:
        """Green for the server you're connected to, a highlight under the
        mouse, and a faint stripe on every other row."""
        tags = []
        if self.conn and self.state == "connected" and self.visible[i] is self.conn.server:
            tags.append("current")
        if str(i) == self.hover_row:
            tags.append("hover")
        elif i % 2:
            tags.append("odd")
        return tuple(tags)

    def _refresh_row_tags(self) -> None:
        for i in range(len(self.visible)):
            self.tree.item(str(i), tags=self._row_tags(i))

    def _set_hover_row(self, iid) -> None:
        iid = iid or None
        if iid == self.hover_row:
            return
        previous, self.hover_row = self.hover_row, iid
        for row in (previous, iid):
            if row is not None and self.tree.exists(row):
                self.tree.item(row, tags=self._row_tags(int(row)))

    # ---- OpenVPN location ---------------------------------------------------

    def recheck_openvpn(self) -> bool:
        self.openvpn = find_openvpn(self.settings.get("openvpn_path", ""))
        self._arrange()
        if not self.openvpn:
            messagebox.showinfo(APP_NAME, "OpenVPN still wasn't found. If you've just "
                                "installed it somewhere unusual, use “Locate "
                                "openvpn.exe…”.", parent=self.root)
        return bool(self.openvpn)

    def locate_openvpn(self) -> None:
        kinds = [("openvpn.exe", "openvpn.exe"), ("All files", "*.*")] if IS_WINDOWS else []
        path = filedialog.askopenfilename(parent=self.root, title="Find openvpn.exe",
                                          filetypes=kinds or [("All files", "*")])
        if path:
            self.settings["openvpn_path"] = path
            save_settings(self.settings)
            self.recheck_openvpn()

    # ---- servers that worked --------------------------------------------------

    @staticmethod
    def _key(server: Server) -> str:
        return f"{server.host}|{server.ip}"

    def _good_keys(self) -> list:
        keys = self.settings.get("good_servers")
        return [k for k in keys if isinstance(k, str)] if isinstance(keys, list) else []

    def _is_good(self, server: Server) -> bool:
        return self._key(server) in self._good_keys()

    def _remember(self, server: Server) -> None:
        key = self._key(server)
        keys = [key] + [k for k in self._good_keys() if k != key]
        if keys[:GOOD_SERVERS_KEPT] != self._good_keys():
            self.settings["good_servers"] = keys[:GOOD_SERVERS_KEPT]
            save_settings(self.settings)
            self._render_table()

    def _forget(self, server: Server | None) -> None:
        if server is not None and self._is_good(server):
            self.settings["good_servers"] = [k for k in self._good_keys()
                                             if k != self._key(server)]
            save_settings(self.settings)
            self._render_table()

    def _no_discord(self) -> dict:
        """The servers that couldn't reach Discord in the last NO_DISCORD_HOURS."""
        saved = self.settings.get("no_discord")
        since = time.time() - NO_DISCORD_HOURS * 3600
        return {k: t for k, t in (saved.items() if isinstance(saved, dict) else ())
                if isinstance(t, (int, float)) and since < t <= time.time()}

    def _set_no_discord(self, server: Server, failed: bool) -> None:
        servers = self._no_discord()
        if failed or self._key(server) in servers:
            servers.pop(self._key(server), None)
            if failed:
                servers[self._key(server)] = time.time()
            self.settings["no_discord"] = servers
            save_settings(self.settings)
            self._render_table()

    def _best_first(self, servers: list) -> list:
        """The closest servers first, by the ping from this computer (one that worked
        before counts as GOOD_SERVER_BONUS_MS closer). Then those that didn't answer:
        the ones that worked before first (most recent first), then VPN Gate's own
        quality score. For "Discord only", those that couldn't reach Discord come last."""
        return sorted(servers, key=self._best_order())

    def _best_order(self):
        rank = {key: i for i, key in enumerate(self._good_keys())}
        no_discord = self._no_discord() if self.mode == "discord" else {}

        def order(s: Server) -> tuple:
            if self._key(s) in no_discord:
                return (10 ** 7, no_discord[self._key(s)])      # the longest ago first
            r = rank.get(self._key(s))
            if s.my_ping is None:
                return (10 ** 6 + (len(rank) if r is None else r), -s.score)
            return (s.my_ping - (0 if r is None else GOOD_SERVER_BONUS_MS), -s.score)
        return order

    # ---- connecting ---------------------------------------------------------

    def quick_connect(self) -> None:
        if not self.servers:
            messagebox.showinfo(APP_NAME, "There are no servers to connect to yet. "
                                "Open the Server list, press “Refresh list” and try again.",
                                parent=self.root)
            return
        self._start(self._best_first(self.filtered))

    def _on_double_click(self, event) -> None:
        if self.tree.identify_region(event.x, event.y) == "cell":
            self.connect_selected()

    def connect_selected(self) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo(APP_NAME, "Click a server in the list first.",
                                parent=self.root)
            return
        chosen = self.visible[int(selection[0])]
        self._start([chosen] + [s for s in self._best_first(self.filtered) if s is not chosen])

    def _start(self, pool: list[Server], automatic: bool = False) -> None:
        """Connect to the first server in `pool` that works. `automatic`: started
        by the app (auto-connect or reconnect), so keep trying if all fail."""
        self.auto_connect_pending = False      # the user (or auto-connect) has acted
        if self.state == "stopping":
            return
        if not self.openvpn and not self.recheck_openvpn():
            return
        self._cancel_reconnect()
        if not automatic:
            self.keep_trying = False           # until this connection has worked
            self.reconnect_round = 0
        self.automatic = automatic
        self.session += 1
        pool = self._usable(pool)
        self.candidates = pool[:MAX_SERVERS_TO_TRY] if self.failover_var.get() else pool[:1]
        self.attempt_no = 0
        old, self.conn = self.conn, None
        if old is not None:
            self._set_state("connecting", "Switching…", "Closing the old connection…")
            self._stop_in_background(old)
        if not pool:
            self._set_state("error", "No server for Discord", "Discord is blocked in the "
                            "countries of all the servers on the list. Refresh the list, or "
                            "try again later.")
            return
        self._try_next()

    def _try_next(self) -> None:
        if not self.candidates:
            return
        if self._pending_stops or self._tidying:
            # Wait until the previous openvpn has let go of the network adapter.
            if self.state != "connecting":
                self._set_state("connecting", "Connecting…", "Getting ready…")
            session = self.session
            self.root.after(200, lambda: session == self.session and self._try_next())
            return
        server = self.candidates.pop(0)
        self.attempt_no += 1
        total = self.attempt_no + len(self.candidates)
        attempt = f" (attempt {self.attempt_no} of {total})" if total > 1 else ""
        self._log(f"===== Connecting to {server.host} {server.ip}:{server.port} "
                  f"{server.proto} ({server.country}) =====")
        try:
            discord_only = SPLIT_SUPPORTED and self.mode == "discord"
            config = build_config(server, IS_WINDOWS and bool(self.dns_var.get()), discord_only)
            self.conn = VpnConnection(self.openvpn, server, config, self.events, discord_only)
        except OSError as exc:
            self.conn = None
            self.candidates = []
            self._set_state("error", "Couldn't start OpenVPN", f"{short_error(exc)}. "
                            "Try reinstalling OpenVPN.")
            self._log(f"Couldn't start OpenVPN: {exc}")
            self.openvpn = find_openvpn(self.settings.get("openvpn_path", ""))
            self._arrange()
            return
        self.attempt_started = time.monotonic()
        known = " \u00b7 worked last time" if self._is_good(server) else ""
        self._set_state("connecting", "Reconnecting\u2026" if self.automatic else "Connecting\u2026",
                        f"{server.country}{known}{attempt}")

    def _connected(self, server: Server, detail: str, works: bool = True) -> None:
        """The connection is fully up. `works` is False if Discord can't be reached with it."""
        was_automatic = self.automatic and self.reconnect_round > 0
        self.keep_trying = True
        self.automatic = False
        self.reconnect_round = 0
        self.candidates = []
        self.last_server = server if works else None      # reconnecting goes back to it
        if works:
            self._remember(server)
        else:
            self._forget(server)
        self._set_state("connected", "Connected", detail)
        self._check_ip()
        if was_automatic:
            self._notify("Reconnected", f"Free VPN is connected again ({server.country}).")

    def _cancel_reconnect(self) -> None:
        if self.reconnect_job is not None:
            self.root.after_cancel(self.reconnect_job)
            self.reconnect_job = None

    def _schedule_reconnect(self, title: str) -> None:
        """Wait a while, then try again: the same server first, then others."""
        self._cancel_reconnect()
        delay = RECONNECT_DELAYS[min(self.reconnect_round, len(RECONNECT_DELAYS) - 1)]
        self.reconnect_round += 1
        self.reconnect_at = time.monotonic() + delay
        self._set_state("waiting", title, f"Trying again in {delay} s\u2026  (Cancel stops it.)")
        session = self.session
        self.reconnect_job = self.root.after(
            int(delay * 1000), lambda: session == self.session and self._reconnect_now())

    def _reconnect_now(self) -> None:
        self.reconnect_job = None
        pool = self._best_first(self.filtered or self._usable(self.servers))
        last = self.last_server
        if last is not None:
            same = [s for s in pool if self._key(s) == self._key(last)]
            pool = (same or [last]) + [s for s in pool if self._key(s) != self._key(last)]
        if not pool:
            self._schedule_reconnect("No servers")
            return
        self._start(pool, automatic=True)

    def _on_vpn_event(self, conn_id: int, kind: str, value) -> None:
        if kind == "log":
            self._log(value)
            return
        if self.conn is None or conn_id != self.conn.id:
            return  # from a connection we've already moved on from
        server = self.conn.server
        country = with_article(server.country)
        if kind == "connected":
            if self.conn.discord_only and self.conn.split is None:
                self._begin_discord_only(self.conn)     # both "discord_..." events follow
                return
            if self.conn.discord_only:
                self.conn.split.refresh(self.conn.gateway)
                self._discord_checked(self.conn)        # (it may still be checking)
                return
            detail = f"Your internet now goes through {country}."
            if value == "with errors":
                detail += " OpenVPN reported a setup problem; see the Log."
            self._connected(server, detail)
        elif kind == "discord_ready" and self.state == "connecting":
            worked, note = value
            if not worked:
                self._attempt_failed("Discord-only mode couldn't be set up: " + note, local=True)
                return
            self.conn.split_note = note
            self.detail_var.set("Checking that Discord answers…")
            self._discord_checked(self.conn)
        elif kind == "discord_check" and self.state == "connecting":
            self.conn.discord_ok = value
            self._discord_checked(self.conn)
        elif kind == "reconnecting" and self.state == "connected":
            self._set_state("reconnecting", "Reconnecting…",
                            "The connection dropped. Trying to get it back…")
        elif kind == "failed" and self.state == "connecting":
            reason, local = value
            self._attempt_failed(reason, local)
        elif kind == "exited":
            conn, self.conn = self.conn, None
            if conn.split is not None:
                self._stop_in_background(conn)     # take Discord-only mode down too
            if self.state == "connecting":
                self._attempt_failed("OpenVPN stopped (see the Log).", already_stopped=True,
                                     server=conn.server)
            elif self.state in ("connected", "reconnecting"):
                self._log("===== The connection was lost =====")
                if self.keep_trying and self.reconnect_var.get():
                    self.automatic = True
                    self._notify("Connection lost", "Free VPN is reconnecting\u2026",
                                 warning=True)
                    self._schedule_reconnect("Connection lost")
                else:
                    self._set_state("error", "Disconnected", "The connection to the server "
                                    "was lost. Press Connect to try again.")
                    self._check_ip()

    def _discord_checked(self, conn: VpnConnection) -> None:
        """Once Discord-only mode is set up and Discord was tried (the two can finish in any
        order): connected, or on to the next server if this one can't reach Discord."""
        if conn.split_note is None or conn.discord_ok is None:
            return
        server = conn.server
        self._set_no_discord(server, not conn.discord_ok)
        if conn.discord_ok:
            detail = (f"Only Discord goes through {with_article(server.country)}. Everything "
                      "else uses your normal connection.")
            if conn.split_note == "dns":
                detail = "Connected, but a Windows setting couldn't be changed. See the Log."
            self._connected(server, detail)
        elif self.candidates:
            self._attempt_failed("Discord didn't answer through this server.")
        else:
            self._connected(server, "Connected, but Discord didn't answer through this "
                            "server. Try another country.", works=False)

    def _attempt_failed(self, reason: str, local: bool = False,
                        already_stopped: bool = False, server: Server | None = None) -> None:
        conn, self.conn = self.conn, None
        self._log(f"===== {reason} =====")
        if not local:
            self._forget(server or (conn.server if conn else None))
        if local:
            self.candidates = []
        if conn is not None and not already_stopped:
            self._stop_in_background(conn)
        if self.candidates:
            self.detail_var.set(f"{reason} Trying the next server\u2026")
            self._try_next()
        elif self.automatic and self.reconnect_var.get():
            self._schedule_reconnect("Couldn't reconnect")   # keep trying, more slowly
        else:
            hint = "" if local else " Try another server or country."
            self._set_state("error", "Couldn't connect", reason + hint)

    def _begin_discord_only(self, conn: VpnConnection) -> None:
        """The VPN is up; now point only Discord at it (takes a second or two)."""
        self.setting_up = True
        self.detail_var.set("Setting up Discord-only mode…")
        self.settings["split_dirty"] = True      # so a crash can be tidied up next start
        save_settings(self.settings)
        events = self.events
        conn.split = split = SplitTunnel(lambda text: events.put((conn.id, "log", text)))
        split.on_check = lambda ok: events.put((conn.id, "discord_check", ok))

        def work():
            try:
                result = split.start(conn.gateway)
            except Exception as exc:
                result = (False, short_error(exc))
            events.put((conn.id, "discord_ready", result))
        threading.Thread(target=work, daemon=True).start()

    def _clear_split_flag(self) -> None:
        if self.settings.get("split_dirty"):
            self.settings["split_dirty"] = False
            save_settings(self.settings)

    def _stop_in_background(self, conn: VpnConnection, then=None) -> None:
        self._pending_stops += 1
        split = conn.split

        def work():
            try:
                if split is not None:
                    split.stop()
                conn.stop()
            finally:
                self.events.put((0, "stopped", (then, split is not None)))
        threading.Thread(target=work, daemon=True).start()

    def disconnect(self) -> None:
        """Disconnect, or stop trying to reconnect."""
        self.auto_connect_pending = False
        self.keep_trying = self.automatic = False
        self._cancel_reconnect()
        self.session += 1
        self.candidates = []
        conn, self.conn = self.conn, None
        if conn is None:
            self._set_state("idle", "Not connected", READY_TEXT)
            return
        self._set_state("stopping", "Disconnecting…", "Closing the connection…")
        session = self.session

        def done():
            if session == self.session:
                self._set_state("idle", "Not connected", READY_TEXT)
                self._check_ip()
        self._stop_in_background(conn, done)

    def on_close(self) -> None:
        """The window's X button: ask, instead of closing straight away."""
        if self._closing or self._close_dialog is not None:
            return
        choice = self._ask_close()
        if choice == "minimize":
            self._keep_running()
        elif choice == "quit":
            self.quit()

    def _ask_close(self) -> str:
        """Returns "minimize", "quit" or "cancel"."""
        root, sk = self.root, self.skin
        px, c = sk.px, sk.c
        if root.state() == "iconic":
            root.deiconify()          # closed from the taskbar: show the question's owner
        vpn_on = self.conn is not None
        dialog = tk.Toplevel(root, background=c["surface"])
        self._close_dialog = dialog
        dialog.withdraw()
        dialog.title(APP_NAME)
        dialog.transient(root)
        dialog.resizable(False, False)
        choice = {"value": "cancel"}

        def choose(value):
            choice["value"] = value
            dialog.destroy()

        body = ttk.Frame(dialog, padding=px(22))
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Close Free VPN?", style="Brand.TLabel").pack(anchor="w")
        ttk.Label(body, style="Muted.TLabel", justify="left", wraplength=px(400),
                  text=("Your VPN is on. Keep Free VPN running in the background, or quit and "
                        "disconnect?" if vpn_on else
                        "Keep Free VPN running in the background, or quit?")
                  + (" It will be in the icons next to the clock."
                     if self.tray is not None and self.tray_var.get() else "")
                  ).pack(anchor="w", pady=(px(6), px(20)))
        row = ttk.Frame(body)
        row.pack(fill="x")
        keep = ttk.Button(row, text="Keep running", style="SmallPrimary.TButton",
                          command=lambda: choose("minimize"))
        leave = ttk.Button(row, text="Quit and disconnect" if vpn_on else "Quit",
                           style="SmallDanger.TButton", command=lambda: choose("quit"))
        cancel = ttk.Button(row, text="Cancel", command=lambda: choose("cancel"))
        cancel.pack(side="left", padx=(0, px(28)))
        keep.pack(side="right")
        leave.pack(side="right", padx=(0, px(8)))
        self._close_buttons = {"minimize": keep, "quit": leave, "cancel": cancel}
        dialog.bind("<Escape>", lambda e: choose("cancel"))
        dialog.bind("<Return>", lambda e: choose("minimize"))
        dialog.protocol("WM_DELETE_WINDOW", lambda: choose("cancel"))

        dialog.update_idletasks()     # work out its size, then centre it on the window
        x = root.winfo_rootx() + (root.winfo_width() - dialog.winfo_reqwidth()) // 2
        y = root.winfo_rooty() + (root.winfo_height() - dialog.winfo_reqheight()) // 3
        dialog.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        dialog.deiconify()
        paint_title_bar(dialog, c)
        try:
            dialog.grab_set()         # the main window waits for an answer
        except tk.TclError:
            pass
        keep.focus_set()
        root.wait_window(dialog)
        self._close_dialog = None
        return choice["value"]

    def quit(self) -> None:
        """Disconnect cleanly, then exit."""
        if self._closing:
            return
        self._closing = True
        self._save_options()
        self._cancel_reconnect()
        if self.update_job is not None:
            self.root.after_cancel(self.update_job)
            self.update_job = None
        self._stop_show_listener()
        if self.tray is not None:
            self.tray.stop()
            self.tray = None
        self.session += 1
        self.candidates = []
        conn, self.conn = self.conn, None
        if conn is not None:
            self._set_state("stopping", "Disconnecting…",
                            "Closing the connection before exiting…")
            self._stop_in_background(conn)
        self._close_deadline = time.monotonic() + 15   # never hang on exit
        self._finish_close()

    def _finish_close(self) -> None:
        if self._pending_stops and time.monotonic() < self._close_deadline:
            self.root.after(100, self._finish_close)
        else:
            self.root.destroy()

    def report_error(self, exc_type, exc, tb) -> None:
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        write_crash_log(text)
        try:
            self._log(text)
            messagebox.showerror(APP_NAME, f"Something went wrong:\n\n{exc}\n\nDetails are "
                                 "in the Log.", parent=self.root)
        except tk.TclError:
            pass


# --------------------------------------------------------------------------
# Start-up (Windows: admin rights, one copy at a time)
# --------------------------------------------------------------------------

def write_crash_log(text: str) -> None:
    try:
        with open(os.path.join(data_dir(), "error.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("\n[%Y-%m-%d %H:%M:%S]\n") + text)
    except OSError:
        pass


def is_admin() -> bool:
    if not IS_WINDOWS:
        return True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin() -> bool:
    """Show the Windows "allow this app to make changes?" prompt and restart
    elevated. Returns False if the user said no."""
    if getattr(sys, "frozen", False):
        exe, params = sys.executable, sys.argv[1:]
    else:
        exe, params = gui_python(), [os.path.abspath(sys.argv[0])] + sys.argv[1:]
    result = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", exe, subprocess.list2cmdline(params), None, 1)
    return int(result) > 32


_INSTANCE_MUTEX = None


def another_copy_running() -> bool:
    global _INSTANCE_MUTEX
    if not IS_WINDOWS:
        return False
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        _INSTANCE_MUTEX = k32.CreateMutexW(None, False, "Local\\FreeVPN-one-copy")
        return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return False


def show_message(text: str) -> None:
    root = tk.Tk()
    root.withdraw()
    messagebox.showinfo(APP_NAME, text, parent=root)
    root.destroy()


def main() -> None:
    global PROCESS_GUARD
    if IS_WINDOWS:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text on HiDPI
        except Exception:
            pass
        if show_running_copy():
            return        # already running: its window was brought back instead
        if not is_admin():
            if not relaunch_as_admin():
                show_message("Free VPN needs administrator permission to route your "
                             "internet traffic through the VPN.\n\nStart it again and "
                             "choose “Yes” when Windows asks.")
            return
        if another_copy_running():
            if not show_running_copy():
                show_message("Free VPN is already running. Look for its window on the "
                             "taskbar.")
            return
        try:
            # Show our own icon on the taskbar instead of Python's.
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("FreeVPN.App")
        except Exception:
            pass
        PROCESS_GUARD = ProcessGuard()
    root = tk.Tk()
    app = App(root)
    root.report_callback_exception = app.report_error
    root.mainloop()


# --------------------------------------------------------------------------
# The map's shapes, a dot for each country, and the flags
#
# The coastlines and borders are from Natural Earth (public domain), by way of
# world-atlas. The flags are small versions of the ones from flag-icons:
#   Copyright (c) 2013 Panayiotis Lipiridis, MIT License
#   (https://github.com/lipis/flag-icons/blob/main/LICENSE)
# tests/test_map.py checks that all of it can be read.
# --------------------------------------------------------------------------

COUNTRY_SPOTS = """
AD597,261 AE760,330 AF796,295 AG402,353 AI398,349 AL654,266 AM731,270 AO647,444 AQ849,949 AR392,520
AS65,451 AT636,239 AU1008,463 AW376,367 AX654,172 AZ740,270 BA647,254 BB408,365 BD871,330 BE607,224
BF587,368 BG670,260 BH749,323 BI685,416 BJ600,376 BL398,350 BM392,301 BN946,392 BO393,458 BR428,439
BS351,327 BT872,318 BW666,476 BY679,210 BZ318,352 CA376,187 CD665,415 CF656,386 CG639,409 CH618,242
CI575,382 CK99,473 CL373,519 CM632,389 CN912,284 CO367,394 CR332,375 CU349,338 CV519,359 CW379,368
CY694,291 CZ640,228 DE624,222 DJ724,370 DK621,195 DM403,358 DO375,347 DZ601,316 EC350,411 EE672,181
EG685,321 EH554,329 ER712,358 ES581,270 ET715,379 FI673,145 FJ1142,462 FK411,594 FM1081,385
FO571,159 FR600,243 GA629,408 GB585,208 GD402,368 GE727,262 GG584,230 GH589,381 GL463,69 GM545,364
GN559,374 GQ625,401 GR662,273 GS479,607 GT313,357 GU1040,364 GW546,369 GY410,391 HK945,335
HM820,600 HN325,360 HR643,249 HT368,347 HU652,240 ID945,407 IE567,211 IL701,304 IM578,206 IN838,334
IO816,429 IQ728,298 IR761,300 IS535,139 IT630,257 JE586,231 JM354,349 JO706,304 JP1018,284
KE709,404 KG823,265 KH916,366 KI106,400 KM726,442 KN399,352 KP985,270 KR987,285 KW739,311 KY341,345
KZ800,235 LA913,348 LB703,295 LC404,363 LI622,241 LK842,383 LR564,386 LS680,502 LT666,200 LU611,228
LV669,192 LY648,319 MA565,310 MC615,255 MD680,240 ME652,260 MF398,349 MG737,467 MH1121,384
MK659,265 ML581,352 MM890,339 MN911,241 MO943,336 MP1043,359 MR560,342 MS400,354 MT637,287
MU770,470 MV819,393 MW698,447 MX277,330 MY947,395 MZ702,460 NA646,476 NC1104,474 NE621,351
NF1111,500 NG617,376 NI330,366 NL610,216 NO630,148 NP852,315 NR1108,408 NU68,466 NZ1119,558
OM766,341 PA345,380 PE362,434 PF131,462 PG1038,427 PH967,356 PK806,309 PL652,217 PM418,241
PN196,484 PR387,349 PS701,302 PT568,272 PW1008,383 PY412,480 QA751,325 RO670,246 RS657,254
RU888,133 RW685,412 SA730,329 SB1087,436 SC764,421 SD685,356 SE643,157 SG913,402 SH575,456
SI638,245 SK653,233 SL556,380 SM631,255 SN548,361 SO734,391 SR420,393 SS686,383 ST613,405 SV318,363
SX398,349 SY711,290 SZ690,491 TC371,337 TD650,358 TF807,582 TG595,380 TH904,359 TJ812,277 TL981,433
TM776,275 TN622,294 TO51,473 TR702,275 TT403,374 TW966,331 TZ700,426 UA689,231 UG692,402 US287,272
UY419,513 UZ788,264 VA631,263 VC403,365 VE388,384 VG393,348 VI392,350 VN921,354 VU1108,454 WF42,451
WS60,449 YE739,356 ZA670,500 ZM678,448 ZW685,466
"""

WORLD_SHAPES = """
c-l0&cbIJHUEg`$lXK2F*QuPVy1KeL=iA-4Z{M8rojkf4O`ef7b4N28<xxgLVuS)gfEI-D3QGoog^XnkCdurA)?Oal$iQOB1n+v
+JbNyF{8x8Zoqp>*zxVt5{yyKQj`|Jq-><yh&faQNlr^v+uMJKcRbd7{Chxo#yc@1f&s;wk*Ior`(EkMhJ!PKM9zr+twS4;g)x`
j-7~Xkfnze_)OxQrT<Owk*x7>}!<i<_)0dwo%RWN8SdYjy50CXWn_Q|v9iPqZY)}5{SwSNbG8u>1GAAGR(=+d&$7%x^gjYq*PYZ
+b?=loBDyS>KzjVI!3o14}qw$6V9wA%e($@mmNxAZl)j#nCIp^Ch6<`uwScc-=PJD&P3_;K(FP(8IaZ+#wQ>-eHNm$rJV9|ZCqv
S;k>zXWEzPr*M0Za#VYKZ3Ng`+|Nu+#f7m+gUfZvCn|U6O>);)ZYMW%hK+9z@U4S+&FRQ$l7XUS9@5{hSbJ$ThF`?B;)GOfO<dJ
V0Or3{@U;1(7`uB%dHjf_y{Og^<8LBdD6@e=tc93;Dca(uh_Hq;3MhTd44b0CSC*nlk|2t-#ffe%<GFfi7#Dzs<I{>Lyy_-0rpm
7Hs4;&_PitFn?V0<@Wefkz5(VJ<6bXal-HqcX+2t;><tIKUgz98^)P<JUNlGf(WBR79xS$(jaBL&f&3)^To(Ek6UZCOR%19?OLx
TEg79TfIl%H@wK?*1Cao{m^Y-S}?y$DxuhARWk};_?``*mC-2G)3K7GvF$Na)v58n^a2iN}uK<mn~R*VkRP4<I;TlMDaz4LRzjb
xj9e)#xsd9AVJ?yJ+rhTX@P7OyYv$j6W^qn}~6*uqzd<>YSXg8n+V@nGZ1;P1*6F}u}zhk2@426xnNz;_R43&tw8j4znGwR3yhM
XmD#aBX4m#IFFh2=VoBZ?P!<VpoxJ7u99CVArutZ8@9Ym|uyv_#JG+Iy-#ZW8IV53204T3Makcai<#WXZ@}e_D3uEgx{Pm7MJI1
r%pYXUgNKc4fxsq55V|t)QXOvLRwE2Js<i6h@KA?o4vPfuc%w_ZE5E9o0YLQnfy4o+U&QdCqE4Kht2l>+u~+xE8pjD<6Fg&x`w_
R2%iP#o6TgX%#iEyX<=V7`mX@#D*0g`-t0VAj7QB2(R_5*>v?tK50Q;eg6i3F!K|Md$F^qs!?VMgGkz6(0Mu8!n_z=q3um4FLIs
wtH{11OXq~@)u0N0XbC2q~#66&FR~C=0p3L8(Zct0sxauT*WmZ3Zz5i}d*+||td4b!SH6M9q?M~&WJ@^!O@>t5e4wA>G_rTV(kG
&2~?mn<RK4|9fs@^!9tSj4KQ(jC5z0P`ilz$m8=h{!-{v){kbfweHKLu8o=q2K1FziOtwY53#(du@$v-RN1;2wArT$$-V4&amdP
4O7E<IJ+-TlM47hXIs4_G_U2S)jcFrtj>Yl=iV#0ND(mO3w=$a9}K5yxBils_X1h`>mZ5>@&&>`6Jj{s$U1MfU`T@EiQWG_WEbG
zhgzxim+B0PV3j1HGHG@RBig`Bg@&sTWj^|F>M7|W7qsyZ8%q1wyrUI{AN6AK>vhb<Y^;Wf9%#UUD8+Z-Vd|?2fk9w=dE72Ag;o
P-mPqPT=v7qfx3lll!|YUy%pvy_(u3pKJGOaf>mxE%72u8b^Gkwlb|xumasK){D0sOjDywW@#gNu&B^vNXVyx2Y)DJd;a_v#Md1
1a-vi1@_B#OCk$2LSQU5h?I~4wufDX=?3-l_ssx0n&0yI}=ozb4Wj;;&qrN{<vxiT*IcoJ38Zf};p)7^m9q*>JMKJqHaHok%X_3
j5L;%5N4;jT2s%iU$`31XXG_g_3y4D51I;*7SM%?19W5BewawYlM8w*AQb<WzOBek$u!=Dk&B6<(H~oj)Vb`G@LexJ);Q1N<eh_
>NY?xWtt%C+;u*A<&M24e=k;7His&SRvQU*{RQhr+*H#y7S4hv5nLOvKnp-j`haNm2GVg@@YNjl!aQBR-xBGK^_ZV_$LX3mF>HB
Zg^w=i!l5(P~4K&L1|UZP5O&~I;S2$o6359GrCouM;6`Bfzl#(+fQD;)c{A{rvbSsFUNyH>2I4*&7T*Sp>=6Fn1ARs@T=hNTU#@
HM*K_AUnzxNA3JMa;;cBYfac(#GfVkI4DL3MsP*R8fU#H^bsJNEg?|O0GhysivLUe%JoJcHuRnG53&7YB9^$m6JK$RI?9YPl!hE
9;4;KcDyt{nLUv<9;MhnHEylTG$xKqQ|K!0wfxT<eJ7p48hwfubiz}}8tft_O5`Vd%G8t|dC?9H8jv}+G)`M_SJSD70R<7e#M()
bs|K{y)ZbNV8_Zd|*f&&91)IwubDbcDW`o@s5Ct+w!V*myYKEDHKza^1cMP9533baOA<jXwv7)$F}se6+HjEoeUhDjx&wLus+Oy
0$&eXXZ&Vk+oaZ!w<oK1)pDCda}Q`*1DKi=ZPX(7><~N-bUh0W)ojEZ|t__!ew?F+qBmENBzdcUo#(3>$eE@KV#786KfZvnX)4E
wJ!kdWk8>0uFG4s9r7*34*_<u9Puk*v+*h*uCjgTq<=B}Ec~P3`u<kX&92`54X`$A&a4gQO`so#E{hw3$M);*0XN$dYy45rK08@
Kccd?Y$$tP3-9A>S_V<^Vjc78If|Yi2$^@5BW_@EuOjq6m&R3`7Ujx4jb3-MQcF2pudGjgwxge-W)BgDKN-!N>F9+^z?6Q9IVz$
#?nkmE%7z!2Mxzt>&HqNe=?k`S|v&&2Vn0{gXvmo7})|^SRyJKx(`|`1LWnr=rwWDLly(MmqJl<xODjUa7&rXY5R4J%>DX0}<1N
yJX{We?vZu_Hf`1bw(3TCH`**^v93bZ6lgLeJmTRC2R6xw|FiPpAx>r~olbat=JH9Cj)!2CBrXg3y2T8g-R_~SrxydCw=$lqkh$
$4olna(Jbaoy45qZ_+(KOOwG?62g_PG!zp5cZ&5`CH(^`e^&GaUiaOvO}7?SGU*VWBfj~;cbnZ8z-`Ihf`~f*y{W-@mB)1MPDz?
V6sqMw+^UHdeI%#YIE)~z0O@R7PHZ?b$=F?wq{MM&B@;H@&Ehkr(4X5AP63opa~zO38cwolPd-nfsEa^E9OdXiEXCS&=9@B(3f&
5bU@X;s&~Um5oDU-aT(kW*5G6QNg@Dk#=$Z?kt5f-F$;-9_Wgi_jG#1q!w?)I0$ZM;I8?s^9?(2Z^Oy+A{C(jBUA2>2w_6@2l*o
3q_lWL=MoKN91(HKC>zley*KA$($ry^IbMbBwr`K#Y57wg&!*s!Uyn200a41iCEBBuOS`m}RS{OWi;_&Lx$HCJ-1m6c=f@AN|rI
f3IeBuU$Qo~m9J6?{*;-|smt}Cagxw?MGY?+@1?_fRKiIsxL@%Ms8DB32ge+#?}YSJk@<@0c%!e$m3!EXX3qrCeSsIFCvh^i2$(
W;!;7CxK1NVM@t^e#Mu?Xa2YJ^je%%h}b@UIW3xr03iNL5lk2!m=NqAwwvx-%wmf|Ao>RUoHXl74Q=<y1IK!4DpeT75L{tkC~t+
`QY#c_w8)5FiW)>QNv#Yt(vfa#I!5xwp?=ocmz$vKzBmvOfn+oQMx(*f*HlefVpz|n&nqr>GQzrp^L)~SDddPf#6tDfF<(9jCl{
(NxT!ct-kjrm<+i93DAfQI>-J$1bXl#nCvX-Mfi@70okR?-3qse&?`1q`4IJO_d&Qprsmx{W?byCF_bcQs9f{cHhp^z`7z+9tgo
xCT(zxGNU<0FD`?2u`i&<`YU~gNImlZ=4i!A`=%h9lnrNlAA8~<o{RP1zA}Dg-4d_61E=@xwMcxJIf%p~hU<1A6zYB~))wKB-O|
eu8Puy_Ch>XBPRx@JwL=Mp9O}0RnzXLik@0zL~Zm%!C0hAVe!z|R$FBZiVbx$D$zN)S=ImBDG<(C^w;rD{{hzMbyHhJj(CU<I8@
sS(Oz%vsugEA_yPB!|$BQaX9p*i+0fW?w;*ig)*TDVjQ>xyfs0ngMFcWc+t12%#qA`lEKIz9Xi7_OSn#VfA>Jp!d(q9OSz;2w~F
3H%mV5a+EN#B`|YE+6~v1@HxNzI6|fIg(4U<tj8g0we!^F@5zelv1JOJNi_u&S@-sM8w%LWHR$$F55QT%bhx1fwvYav<0f7#0NZ
QPkM=3MJvR#X+=zljoxqqM~tT_WeZ{v+@{Ex&NtQ{#|to^Q|5}bC#a?_hj@ylm6t%aT@!s<j@1X5<(6&NY}T~nMSc!ynFH}IHjr
9gLxpnMHwSa_$mc@ru6e)iyq<DC(tsM|cDTU)6j(^*z2%sI6E?Ghh8I&Q9MkK?;a*Q3EG))z>}s0h_XTq0^X08$xez;UBxm>zkt
m8$r3|i85i&^Xa|YAJ60O_s+bV0iVkrY6RT_rrh%0OYGGR&tlq0mO`rzmkUxR9T&M(|O3fDWf8H%Ib1GB+5@B_I8hoDpWCP)sVQ
0q{+(W1@>`D9R4&73aK1FR5yW>E<P)1upMhBvW{iZm<mCc=`p0dJi!c7lzQTsspg#O;aaC>d~)#6qe{0zVK>@jz_Pd*VfUAGt4v
zF)_$6VGfJPT67`Wa8GXC1%Cxazm%jOz9yul_yZ0E#1r4MpS5RdpWZ1jR@HwGdYOszEdh}%Yv(nCK!B1mP({fw0AI1sFFL%b>tC
m44+pX=o%JdWm!Lng6YoWdb?|_C|q-L`h?;LQz)S$)pNCw8v#%kH{dBYm6{P;Zon%|I=~`+!>P}9W~5hSe&6iQjay2*Rx5#K0Lg
>(aFvdUGeju4%`_2Dh#3)R-7N*KQjxK=(R_P#%XuIg3f1UG!C3ILr6nz3l1woS&iXi@;aHe68q*`fmtw~bWW(L+E%{Ac@hdiOlP
UK2_+#MokAY|2D6{&rNp3Y(=7Vj11cih<xF-JzkeNeGmE>+3_<h@o@3$-(i?*GQ%n`jRHn7$Djho+vE7vUhm9ib6gj$ONBbg;%0
`ze{u|4kOq;))9npYe6^H{3%Dz%MVxn(SSdEhSHxO}5uylr70zl^Nt6?05SNWgTxW+nx}%K)z~y|X!S)+)aMz)E#1I$2*5Zj#4~
cLTj*N7jtW$gVeL+K;`nvcx6O&|E{i6DUAD!P2VZHTt2}arG&!ir!8GXvpkW9ywVxhHbCQR2<E62*IKP&r8hrlRv}awdb*c05+H
@YH0`)u5DUs!Zv;#{|<1@Dxy_zthH#^ftZjHGIfBuKp%y<Y3C|lbW^9L<-}4~{8QvyUyxGG?ujP1$|xB*`nM=W6Jacozux%*&FW
#D(i%S`KE}XFR14gdVj_2er6abIS7X1YZ$EFvQ{RZ02E<dOfmHGSjSmptpxP@ttu7g<RWcK)UiV<yU|sVHoMIP<kaL&jCvmklYb
B}$>kCjxnRJg%RBwKgawe2o>&pDfW?%L2OpMHEc}30K5(I<_7QkoqihfLt==YLuu$rKuvP=5(pMhsuFynA|9p~RfKa53A6DW-<D
ht`t;3M#NkqIQw9o@FY7%v4O#Fkxmcj6ccQL{`VjYJJ>V?i4LNl?nMg7v33`6cStU{ZxB;E=z~ejfu(C0BX;pS3<3QZ|i}`kMgD
<tk3mVHKl0rKJ$ewNFfbw$<3+tG3t5$SAB%PJ7c5VWR)pQ3E2zeLjq9y6MUdTZaB466kfAk+G5FTV`LiHj~b5km+^22_h_0hKyI
v1|i_K_<G~`;@V<%wD*TB-%@=(2RV~le%H<DF>_|SGhkylCer)sO#C`p;Z6^a9dpJ+Ru(aFowP)O5DmrIacPF`i-GCHQfY~J%y;
tQr}M7~cWQ2lQS5-2_m(Z)6CYtSB;iT~h^T%3n3&yXo}B3X8uf2?F|T?bYf1#9Gg|l@T4q}~b&izKF;@zzyl~P9)QrrKs6>e2+L
M3A{x_5kg6ac*0V+QPcp!Va_Byy7OQnO8G8r?pqdTs)TlpLUx$^VRtNuTLLcH|}pp;WA;$N_V9_qTQA1w|_>WPt*3k~<ND}kDj8
Hl*8I&+Q5wbF$XdP-MIdk>t4UIkKlmWRK=e@B3-LV#50O1Q5EuJL$KLkc#w2TBT=bSv<w5IQ1Lw&Vq$Pm%4$9{vx^uymmke-s>^
2&>4y0R4!w%4taT4MlT)h52Xmwqyu;q-J!byiL!N5-clY0A7(JzbtlnI%KH61Rj6-*(+>~kKKbyXS#ya56TgcU{$ixxNRDtuuJ%
-_bx9xk8jnmg>lTKAf@-hBD^E|s;H(&L0>2ylt)Yq-x|CQdh^AlSxj{Bxyn&eP_Y-6Wa5)Sa39m~Z1l^(-OsMW85`-2uf^0)0Iz
_SUCKft+$)<1Nra1Ql1G)y!A50BfAq7!FJ*8BYzHail6nQ%zym%Q?6_X8)R0yE;Zw-X{~@1PD9W?Ck-i2l^psV+dOZ3p$lnBPa4
&)&nkZ}E9%P4#dihUb`1_#u4zj!xF4p`&*6<R`Q})XM$(16$b^qlomkx#4a1#~1#q`vc{357vIVVCYlN#YG;KdJsCo=WJpjE+_p
7n}{&NyP5J)2`BcFx+i8c9L+5V!p`z?EwR>O*`|N?>K>IOcIX`$p9{d;X)q*kT^)pB5_Q$+FyK;uyRMHYP$qy$a-u;|UWWr7z~U
ANp0eJysH8V`(xW{;YIqDB(P7vU2s~KuGSZTXrs=c1&SGjZ4rv!-R_Y*2m*H^-)j=h11xUL;KV<HKbE?b9Fa|W7btwKVCdlYvl7
6I`0B_DR4sGjoq+Vonu4Y4A~sYg>ypf?0Z3$s|U)XOsu(vi0LKNloXntdiMK(_Mtd0T5Q7%UDK9ZMXH9ZOFzwqWmD94Yi8{3nh#
=maz!&eIiQE|M45oBgdeGOdi!NC=ZVJ_0=jfeq^}_h<xc%fZL*pgmA)Cx2`w$f7t6R(1P#j_+x475gK*NyFAShqT<xeK8H1E4GZ
5NA>?arQK&#@ZTvd0WWx2>p#4q2a;;3e+9vh$+fyV@}LA3p{Tu9%F@C+z~#hw?ZT)+*h|3hwavn@@T4Z99$>jQLN-|mDBIxNS*h
%sTG=#aS1`P3pj;=_t-#7a+y!9qPP<=x{8C}l6KZo)iXW4;Eca*&h^%!X)hE}vgL1D=R;^}@Cux_c#$miGFyV8P{0{epQ8esHip
w@AloQ8u9eym41+UA&VlL<Mvt-IZG0W^-FuQ2fATbjyt79kj~!-H3KniicaooHXh$%pP4@PFBa;#|Hr~EpI&fz-WgrkuR(lpkQL
d@A}FatD&Z3tUV~ClU{btbK^NYE>jt+%7^a#2v=4!4)%;NGE1k1E&fvgYFazaGdE8@CPm&&tgM(Y#@;EP=d4nxmDZMc6STuW1bm
%(3{J`c=ycu(_$jr-A487$$Mau?krS25PlB6S;8nCLRe#IB0a1Uctwr2B?X5DX@3Wa-=eu?gDt0sUfRd0^BoiE?iUmSDkhH24Xi
=rK#3)OC35@&6a5z)%2a(T$@kY>eE(Q;r$cEYqJxyGXt-uj>pHQ6UT3fTY@rhx3#sp}4=Y7E0YCBcR;i`3^UZ2*lPEIpjEh8fOr
nI4-r5_-6s3svOoZ(f2jI)evgUVnlLz8mB@zkgXiLwH1l#@U3H7u&Ooqh(|%)|<e(<e?w8|cN%vrqe5HCjars%FI1#!4rXD`=%m
@{TB_o;k^@ass`uecHbNYNQ2CCIDs76CKldaAR}QVpy(yKgt?XKqLm$zMs;#VbmYq_W(SS1JlqcM4`tP9pM2si-ttSF&v?uQPVE
{n)$Z^aJN(5=yMC7fd4tn$*fH0ppZ6&!Z7DuUpIaEXpUE_zLS^sy*f@QA95+aS|#6Bma^Nu&3MxN5zhXAdmrr7ex;1?jw0on$^K
LFgD4I6B5INWxYPMp=o_d;MMsfa;XedQIz2o_t9**4yv+2lRBO$A>4s1SB6hA5Hj89hW(fShaQ6gJ6A<xVVIM^oi*U`fMv@^JiB
oL9jC>1eN=o6_UD+w>*SLjPS8e+!B%kQ@(!4lTyUV9^>Zg+H;f_>aJ4+;R(z#4Ew;U%L(rZKsABNGdC<}-0*Veu2F=<jE+8zOAM
W$BqEhr%zVN6(N(<MjFC1g__g)O;^gfhmr<968-!6~GNl7AcgszKt0$B>=(SMSZ4*146C2qB-!%W=0kS5DnB;#<p3n&}Vt3MkVl
l1P?UT|*)?S$t3a$&gPP^<1bS16CCaGS*$Prq{yNy)vYi!cao51dj+WVVuhx$>D|>6=-#?87Tpk)&2wVZ+z%2d{=cs%V&JBi{6>
PANk8PF(=f5@L2DnSSj%`u#_Z+zTYfo>55uT@s?1OoDiC3NEgJaRCs<?M$H5ZB+L49kp6wXdOH~2gfHhC=i%YS;GOZyK%e~{fN1
m7>fv1R4KROZ?eP3J0Q(-wgQCGPn_V7EJL+G;zXsj~uH?_Ew~kvUjz30pcBV7rruZ@Bc~@RI!=2mdRmRFi<N@}R*uR5!c8Z;CV>
1;t*`LCKTWH+CYz@E6slQ8o8r=C1*oD_4>?<JKZPFLd9S>LP=6@l70Qw&E*5e}bSunzPw>Ejy$*;i=8y^9+mx=!jT9fyK%`?xQ6
Sw{uXdUaB@-20@77a-HhIi>Ff&aqcF&vxSIr%+cZY2DllP4PM@}jf7#ZBAxS^AfeUx)L&es}*V*-*cMoxjr9`81e>!xzVx_hA5?
w0C;l@D=)X1X_O?>{@GYJ)y6~&(+@2eypUC?fe~VXE4~E)t-6U{TBHqXddlu6K{YMi)}8NKKBCDzoQNxn?F6DU(oo!4*mwlu^P1
9z|?NKM4$PL^(Opyck|TT$;PPoF<`GGKM5LE&mFCYp8@>ir*<!FVv8r(a3u83Yp0VjdAarbAa+((k~%+oOU&(AoA|PEHF=2L0M_
`)={|hAT6-#9c^9}n2<49u-$%X9O0~kT%^LN1HmLb#>ks{Zk22k^G8U~W-JJOPoYN~Q@7X)|z&(H*#36I>HK1O5qCGmnLQg1W6U
i$2Z-a*mzr!PJW+sNB)NzV}tG>?u4R`|yB+uyx1&QY3Z=&A;wh)u5TWxe>%fPDYUy?rob60As3gl%{W*Ah4S~~6iNAPV}s-n_B^
w}0!TkiR4&7zM-f>pN&js1Q0n;Z;CjD;W`L+N>u$7B_t8bUU369%{i!~xBd2ri%$g<%lDu@CZp1YQk5yl3~g2V2+pTwXPH8y^9q
gY^Mhn=I6K<=v&jBwolPdMy@D-2<!F@kbXmxw=5^Ej-y<H#^ko=Gy8x_cb8Yw86n>r8^Fr3s}JwVQ+gxom<$`wo&Xv!#HSx=fej
IRDU<<pPo$6FM#>CuG+oz)h~nk<|P;UAXt55;hb=*b7pWceH;2Iut{(0tDES0vK^P_dHvj)+)ud0_APEO+1ns19k4xNr{{)GN{7
hZZP7fZZ*EGLicXx?7R^C=gpWvKS3DJ8+TF`7_oVeQNa}}`xtTpfrosMnYyP%&Uifhk8>id>T{x|Dagi_1k<cme#Ri|wZTCBmgw
6ci^7C_#EAy+pM(;omZFM_mRUf^yHGkZlEuZ8cl6IgzULDQitsCR@8gqE{&TN-xq|KgqD2|rXBdT`-9)$L^^;oUz4tp5}CTGUS;
UP)t{kVTW=@o<srDCkYh{2199MJ}pu-!60Y%@H&rUnp1a59flt)znp6c7YDW@*S2Y^R4HVztyupR(CnM8zsP&!ebLE(VRh9Ha(p
>6kjq9oHx+jxNNGUO=X~ip(>yfEyTLNKE&9shf=RDs74C+7vJ>j~nB4EJGEN6w6dZ6Qn{&bOI8uPL@!NR{3VFZ8|n(Lpf}ds?;H
JWE-<-pSS5EE@)r12fV5`gdACyLXGv%Iw{25fN8)!#<IXJy*DIjWtrh92qI|+@Pvtyhzz5MP4N^=$s&ysD#;Q&Kv5Fts0oP}j@d
X5XhbJTNThjICRrXq0gK9%jH$pxSx6^vL`T_@+IW&=?S%!vsxXeQtc|FQPsxIf0@Q_dQWRyr+<v5DkU&>m!-r6&z~?j5kWrSUWQ
g@}QHN~JmkS-C6HWrzf`S>cAf_o4y0F-Q2biy?xXZ!Z0$2c5Q8WuQH_5^V1K*D!TZLM+c^an*Fk%Ptphl`PU|si&O~P?jh+?U<P
97}EN51J3_B?mZ-UYkG;#|(xU|F=UC`VSfwi(PP4G!XR^qTa9pc0$?bz-ifGhrXv*AsKdPa4$`Q6qg~j&Y-Ke5=}uY-28nwR{+7
jD<I?2=)TtFAlJpZv(%5xD#LJhZvnx9kQI3U9xRRGQM0+QjL$BdZmV~GkF`zQf|~4bVO-&QVY)2eI@0O;*N$?fuS~i;y{7N&Ui9
w3SGW!bg`F#x-}T@lxQNqZDiUX0FlI<2`KTZ_?%hiX2^yL{Oj>m{Va2qZ(|$&8u?K8p8#^2+Ua_Ta=m|coCR8y7OE@Vi_M#gAtY
Iegra7&#i$7Ej8P=r(`b&U%LM7E0ixJctYCtS0E3lGq!>#K?J@Q8imGA>9ObYa11QO0v{FtAOTidzx*U#?226MuDFI4R5C+pAh{
Xtpp(vaH497^6gaMADP?2I8PQWk<5^#aTSgMjRl2XDiPLL#u5Q2aptOrS$Qif`dvWNg^l%<TvmQdjww4xel!X;F*gy6AJF*wdb`
hsE%JtJT&5kokZgCxm7w9>kV-Kr5)4T>Qni*qcdVj-TVS%_rSr8=x7ngBZjVUjLdlg+dsSrWxn5~5R)r`6CEdu|VQO*rpCq^1%O
7X(3K861>h-lU4*9OrRP0GFL1Yp{`3J#PAp(kHwi(g;j&5J_la421>lS>-guX-YQ4`c^^@!C2_4OYGZ;%fb>D;oPR}uCo#`lcpG
S^;i;|jhr>SJBx_5=@ithpzd({OIz02HntBY&h6{3g5d^vwK=U0ReICG$7($us>E2oJ_<N%X+B!r*i2i^^<mL<nPR`i)h2mFH0`
ci^-r1vH>z};L3@!hll37hr2)BNkH@YcIC0SCVyWHDJqQ`oNsuh5)n;TsldLXJi>W*=h*&QADVax9-%;|q2M<lou2>uVmZP+1Yw
O*|r!|OJco3-^o3@js=6J2@Zk<7vm*};@Mn|}^(xCTF?1kyN?%3!5K41u#BNP}T2~g@NyzebCgeEfizfv#pkVON`JouaBZx>#>|
Af)rBacNt2h^RjFOkr2?&M#A+pS>k<G@{yqgL%5?Ni6rjSFk*c<&4W4PF5+fp<<m48k4jGKD>GscU=z_|m(;owZMb<IUpgxfy?P
<DvLo@mtuGeCSosI<d2M^>;w!cfjl5wtZ_8QLk=Oi#NUqz75`f%lay)H+~cRari@Q{p@!XXu9sKe-;d$U?;x?DqjZh`{9L;fqnA
C`lY+<m%&h8{ycb$o!=D}HrzF6@d;@6`kK{PFP5*VFP?QPlj&LU!STU8fUlFUfEV8l9{mt#4Wa&E?KSYwnFwF;x7_MBbZG4!Kc^
nGzXmq&trIt)_BgnG`rW|TAs$$JOuiV^d!GcmU3Ee~HtsoUU7a?O>*{_B+$v69Z4TRdH7jf5%_`4Ke-+GjpcAivryk&51>`g0Wa
Z?$%kpg8VtyY?AG?fS{swsNAAz^4H(v#}M_<Q(jJzcr@}ph)(Ch6KOWFs3dlNlwyaJ}eL&Wv=`P<fHMLvIrpWD0!H8z=pxmMU&r
ME@-4fy>CJTsXm<Wtx1)<eWl=co^Y?;+#f#!H}?+|3_sy&Jq^>(o~P@#u|qXXWuz>wEb6rD$;N>4nBZ>s{dd@{{Kd{OzX?Na4)s
_k&q?|EVPr+Z?Q~k5oUrD;><d7tU^88!VIgtDyeSY+8=u4}-Tt@dtoht%Rp9fjgW~Ds}leZlctWt=w#eQU7e6$hubJy!?wGc%XX
1sFa1?xc?}a_~+Q?FiZ~eG0rUMTP-Ee)324u0VEGt@$p^h;AnScF+N&4BALUv!=-Z{0tZ#~Ux0q6`^Y%|KaGD4q?Hx6Hpb7(kEA
p?uqD?Y6>}**N{KYBr~8)EZ!fTqUYRUJ2;=14b(lZ*4laNR)l*?smqzp-B)@`soBcMHZ98XPCjJuHJ<*W%IW8C&PMsd^l6X5BP6
bMnD`mW`fs<BKzM3B^$OU3}XTXhMZnu6oz&nq}ynl@k7es7enQBq5tw1MLgA39o75V!9FM`vp4W>A0om^eXD`mhNSo7op|D*bs;
btNdt7<QVc>^jnd>7MvOH*pi!E=7S=9uW(dqHT0qF^_4UFzw=T+HEx*ix1aIAGW*M@^PJB#qj_5EcIzUXV38P3ab}TnV3f?3dj?
f;En5(ne^J^K$jbR{R!mMne=;5x_o`$bSic1xP(yroxiMv5kNX=5hLWk~gprhWR0hDC}Va_B0K`a+}Ec>N!PVBOaC;P{_as{|kH
y;|*NHY=Krx#-wtL#cF5)w`5gqVHeg#$fpr8g>xNa13ZEwWCIU9g$qj5V>}0LassnNNR-NTLF8_J3;Px@Pyr!m1;sdtlv0iWLO>
X(hZwXapi+y>QJFC`Nbv|-@X-c|Q#s`GETB~zK%x$ts-%hsLIK$*$uevPIWVHhe~bW|CHV*zNQZDFoKX?}4g4zz&q0cd(J;s>sO
<i{GvBPKeo(}myJl-%HE;c2=<8tZav^Wdt@?H*P8v~4%elR{JXlw?MiaF>AucHk@vy||bF-%Zt@i(W7>818rKsyfXVMw2xtAXyu
8nsQ`pDhkIrR@@h?bxDG|c<}JQBVK?3}or{RUW>oO&P7|GWJ$<ins&>~A5%SHP#i$?fgl`4{(Y+}ZgAV87~q47u>n;lj)17e4~H
JN);8M82>+dhE*Cemr&dd!OLn&v^WsK;c%-SFzK*2%NuBuBJWxS-_os{DCimm%$f7cIx;ICq5Oe{v5dTNpR&;;HzNkD`5ZgfPNS
Fw({lr=ixIiF4imO^`##JwL8>a3jHPiD%h*DJKI}}Qfq7Dod;UduB~vw>huzv&gs~@Koiz>_55s2xVEEmM_aqnP<zVyI?$i1jp6
EncJ8S&x6d6fJ_@F!ckb<XD{p^i`od3v+QMVzK8<c1<7S<Y1F4)2Z-Rdez7GC1IH1i@M-HnaeDe~#nH?Zkv}cb!D)hbtz5`YY4+
?^n9-&K!rgJ*nv3QD=<bc&g;9{goyKZBbEuc*)Zn71#j$;vB*OpQ$8X647awwn}jH7smB@l*<5XvD8VNFi_p=^7Uk=L!Ls*hV<(
M1j4t`#)w=JH&<VTLdnZpd2P^^MvfR_Fau+<+Q^$ojraw77<aCkvJB=IUB+qcO%kvz+GkhTSKHIS1u3R$CDaa-~)2G3lx2TcKam
uVCk@@i?s1W-Te;qr|Baie>fdS`{KIbqJZOJ`JZKthVTe>-xB9v#9T@F&bhfDx$v3t2H1;a66e~nB_!7MRM?@L_dWvx_!c@95fJ
1XA?8QLx=aj^rn`ydSH)J2k{tjiE3w4T=B4|Uh<nmSejP{s4n;lL(m+iAebCMQx+~Pe=8j>W??smOoOe<2Fm61D%?;y&?yVma$c
<SQmpXJrnaH<1<mP}9ql!@qAvkxiRx~J5w^6XE1WWECLEVls^{tB&<1%~=rdzNTPx!~-F2r@x84?lesatqJxS3WK${33U$A*nj!
jrcR9xnHTqb#>!aF?1i*U$<v`zw;FNjSzPSPZdcnL=l6Ql8(p1W#_`*hrsafr2AiY%oDLh*!+rwFb=fsEJ;>j8y_R713|sKm#Fr
%WKW_2Xte)ld%cbdRpW49xHhO0Y%=%Msu_*daJ7<Ft~D43a`LOydMZu}Yrhs!^g*Q5Q+zz?*8CMM(k5a1O^P)$s`fA_G{$4M1=v
RpVTS&Z@}?1XmaQx%`ami+*E)qTzJDL(<}aqVbWu*oysmzGK_#oy|RyXGNepY_5~KuG&zG8DR~<L}a3Y=$MU}k_^E-;zKqgGovy
lEmwD|qse-=*y%O%;XGA-Vx)4q1Y@b7QehcD7GXD(VV?709++aN_e7f1p#k224@g@`OD+v>HpX)b9pws(q-Gh#V37o1K$KQW=!#
mAr@p45CXXU6S705+tmlf$`A%{ET4wjnGLOh*Pq9PBBNe1;)@e`IU`-Ps%>g7PK#@=pDbNgt)8~?^QlW-SMLG#BVV<H{b!$dNl`
c|20=y}g79%!U%?(5i&k%=`tQku2igCj7aEcI^tlIB(gNoOO1Xf@ZI-v-8jAv405R}GX5Z9FzL}DwT^y?%Ejzd+vLLc*;QoMD}f
FdG*CgjObgStjDt6EXOAc<l*goGuUrzp(*6rm9eM_Bi>6$h0fV7j=bR18TiF`g}3h_~=I*2gT|;;b@DwPj9pfFx#aBvQNwd2$ph
{@6BJSdp1rt<7x7UEB*RJtsBdnV6-JZ?}*EuS2b1#DqpmIYk{|Hr+A?kjlr%$Vy2N)(n^}GrceJ*dQncZbG~()AOp16y&O__gd_
_IdV<Tw3xc+rB+O=vSJz7dAf(Q>MH1n+jcIgLIaCQ-eskN&ta3}6$J1OT_**(ZP$?|Yblm$czBhI;vKRQ4FO|EWC=sCGfN_~8+f
DH9?-j2$c5^has-`eZQJuy4WCa)hiQ6-MM%ohWNcNdDOF4zXV(Klovq-3*@mkw+Azf)LfJ!ht*|&c7-}@rGC1Lwgg8xF%Cqu@4W
7feBg>aMVvgGll@ceYrdCoRfEW*0*i?*DgLNP)qIfnpeTjE{Q-;!}Acg@hj{>M-DP5vkUqU3J%)OR|cxWBh2#UfuMdO-=V>Oj(m
&Qsh8XhJ1r3?(7s8AIXPBB%CTd6%a8Wa#KawP=SVw|N+%d0a=EjE!@L#>g5LS=K%Othg8WejCBD?ut=y&h%4nn6@FgLFa#Z{}B}
EgdW1qS;vD5#5WGk(xSXFiiNQHG|v0(-qUeB!x?wlp<P$g_CV0(=f(BtEvH8bO|w(0W`R+IGf!Cb`=`21#$@675aUke=I3o6B#Z
`N2+kT6F)H(myQBkt39=z)KFR~5L%9_OaR(S8=NN%-f3X6QCOfQ__*z|Oe|2*GFyY=o(lYd;2NXYv}5C-vgmYpRPDfQw(c-H@QO
L<1o>tG#J5Xq5Fx`wXOSC;128x2x6hNO(-XQgZU^jb<FdZg+PM2dY+&8B@#(mIL~ie2xOye|7)ZBUbM?pjy7U>~oSG8O<^&Z^R&
OV-fM|OC@fCfoE#2n+6KHIdS>)PNm%ecSxz(eauY;chk1rjPdoNtT&v~CIe=kNCdflTluY>rXfFA+*B6@1PdOZ9dxSWVb7vMSc+
2uHQ@uAlZ>(6c%PH_5(r&@Tc;h(PVnET1e_kxDII}@SJqOs?&$M4L(0^XM5?W09LZeBsQ$MZ*X=ljR)_D4Wtz46r&#Nv(a7VxH=
xMIBxv@g96gdYcaa1S)-OU;*n-xD8Xz6Iuvv<p|i3g%R`ISTk$ZRYIg=Z6flUwjxWy>RX!<|!MoFDah}16O;?(b9v&g$wmp0rE@
WO!PGQs8P8(_uM>o?fN}niQ{`fDq43Ry8!bSJC~old}?=P?rzLJ-0Hsp(7ShvJ?6pj{LA3MWVC2+HyV-sgx)-GJ_mgE@V9{tzXB
fi51_*f=EL6l;)@3hoj1Y3=BetnPFg?GlaGSctzSVNu3ftap8Pg&ZrQ~G_V8kD)jNk=a_@Yg`9;-inXo8VapFE_@lYtXT72qnvU
?KFQFU@9)7W~1u)~(vP?AbH)J3ev)e(Vp2yJ3$Ge-bMhlKkzrooaMM7@hvrE%Egjar*+Z#Pzv*62X}eex^F77kHUhPG_AKvEpgE
+PLWjHFOYifmjgCkVk9E)f55{4JD-y)#<FYGRo`EUNPFqW=x93Q*lNMuH2os%A3&@}DB#1cU+Fs)!yJ+u?ne<Zzx)#hj}-GErj-
8`rS~7jZ=v(M#{P7&-9jq{W~b&u|PT(@duZ%QDx{Ec;Ku(*_F?4iKJ?0>#TZ5U=uc83)PYM}bBdz8FG4)%1V|n%aYGK*V_$>qs)
^3!)e4j`(%JTIov5jMBi5>@Hczzsvs!zy=y$WsM54r5}%7Gw!@s<ZVUPbA~ix2viD_J%C-IA$1K~OgVGnafxUInxJYRa|uqZUic
yUWjK`!ims~E0u@(mPnK#<9@!NYvTaxo*_w!`5lowz=(O?{WzIDwxD=zUb__bw9wCi&#Y=!8Ok~Lj;3`I}7@SeXs(5q#FOavmYH
KurirBBEx>UHb43n|w=BVj&i{M}gRjW&tvLY2D%hu{ut}12qz^Z0We~4Hiyhk@W=RQWhgeZ^@=>c9bcUYyC<>Def4>}3SRyqmYr
cS_h63ZJ6+qfhkx`JtLU2QEBVq+c(EnX4KYFlMETuB_X9r5TqyzSu{$2aM3!BtA@0aldc#`o}Vfecgd^9rFgLEK(|3spr)`3g!a
mrOa_r5D|?I#%j%A8AtJ-ynD>hDb{y>>YjugCy|;;v=knUUVSYu>mi*KMT+I6qIT(F%U5sm-xP3;iJ4tV;C;5KMEL`M|cHZNm|s
UUv$3>yIv892BGP=oxq-`$ttU}F}cW_m`U)GM~GyO=o||g^>+d9j<TyQSJ=9_5^)aFmg-1GXF3H*W(5rxiwKam=#ha5TuP?+zaf
8K2+bB*Vp@6(1r_l-_Gj0ZvwML2N8r)Q8{n4!cA|0pIrektrHjYdrAz*cgYho^L-@V$ZG|9O8;io`I^HPuzo=oy*$I5x*+<{f%9
M&u`L6+Rs2=uS2U}L~XlEB1lt(y6P5tWk;UR>rnEe65UlzynySW~VsYf5|$ko;T=H?H<pTMzy>#To_*wHHk#=Zazn#<6#)FXYXH
gnIS8|#6F)K9Y$cLMhs!HvK)G`1f|N~I&&S<g$WH>3fpKXOgAavoQmRFN!}O9KgZ?8y8b@S7Y`vk=Tz?eg#gZbnx`33Xjm)cy!8
fH_{yt4bAd&<N<?rgBQ^XA#FTE}!eNs*1QR@WsuTms|;Rd_dEXE%_Eo@O{&QDkYDjLW8ss(jXz!z6ZX5{{<jr{&3(I{dune)x=a
D(P!cdZfv_I=^y#5+eF#85r!id06ix;dZ1(ceYU^IRRYH{>ML56_e4A|dyVLVdZkNo{0!17KF17=>eXrm*=Y)<gfj}HWX4E}A%x
k26t7Mx#wueA>c1oJ!Dh)X7|)@aqy<!lBREfgk5D1gijho?*gqi8C>l)ox++pI|3pZOFr8_RBnc$OKHd`{xlm1lPU^g7mLShdu!
m6utkAE4!vvB7pQT~;@4%k|vc_Q)jB%hsx`#05y8@|ZKMy-xWCTu>VUiBp^1-rge--%+_RmpEqq(Ih0&V9!`b^OTeZS69p=4I!l
BcKyk6<S(?OrzI1Vm6jvlu9{36cW}Ud1A7LPT(&B#@vPSk<W$hHeUdQ!FXhG3uB=NvKD2q=f})h8B8KNT!x6I>O_*;$tMmVlF%o
Y=gJl(gfnVUXq|xCN`bLE3UyRCIxXi4l@ld*KI$9LzHpMip~*??)j39*C=2ll8wczt=4!R^F^0aQJOMM&XrUN##PRiY?LqDTr}m
>=b<ukiY+;oXoog%hp%7;EFeyq7Rs2xI-~^)vc#Kc$l|ar+o%g<xd<guHC4=H8@SEmYy&B6d*rTn2-c6~d6iLhmLTWn2Stl-Kt7
1|4(Jg!H-JN`rVSEbDOrr`DIwFq8nEi9W4LK+wr5uykHRC1t+zIu`(6=bRGadwatMkZQ#WdL+K%u@b&z_c7pPJvGoWDMHSq_)M4
>$ZaWd+5FJ(3%Xp}z`lA#4_sYZ4|MX5rRVP!+5S_a{;5ZO_>3RiWJ?D#*)ypDJvm|%5h0(l|c(N{GeMGqw%8A(#q8GV=hJ<tS!F
+>Q<?JsVGOl;K>KhnFZgeR$|k7A2=Ay@K)p5>}x2G?z-;cWjs>i?ec70a!H@yYRtp9c3i+3I)0_Ncye|FNhxfc`h~?ytMwl!FR%
T~i`fP_j90P6{<zKoR*%0MgjWoM2xrf8s2z1AHm&(vy^dB&t+2L2G8lSCr@a5zb%~2T>G|s8Wb1!C;8;bKrJe72ugtq1#56i4cJ
yN`L_VzoDVt-%<aVk)VXh1kR!=ULXZV78#|)8&$!OI8X2#%aSDRGz6LN0q`$_4U~C?Wk15)!zozu2@FFa+=ZZv5aeqm9?0beNfd
}P$f)5o#zG?fZ~+mv1TYpM>7N5o4VmX5dF~~EDi}r~8V)d_%qHCZ2OMYyp-@WaOr_R%KM(=VkPt9*KyxCEVzvTP<)<+?Ajz_&?=
Oy#gb0go|8^OwLzcyOl&1On-xbHN16%<ViBTA&$%uRRT^OozEG(;titDDUkbz%cP)2<*AQJcflNF&UnkMTG%FM;dw2$O^(Bom-=
061gOHg;XvZoo1g1Zje`Ei&uM403l569RafqxN2T|{L_R)qLv`PboqWNe8SWGv-;8^%qRMpaCOX%=PWWz5CnhKi-Ii^wEpQ!*0M
G0(%SWy&ls@;&@#z#kDd!#ZMF@s!MMUFg{h>TXKNFMJ3N$6A$@2uZfk<FrscLB8WNng{w2^mT9!w(8t7l+uKz0WLYni98ZZX0&J
WWvr@mn5C7mT(g*cl_QR`E9}JAxEUDd6{zn{pdrU-H~lFxl>1>nPB?{@z{Qazk1>viprXCXx`kSwgGttepbO_}<U-NYNwa&Z$Ip
=k(WsK$@;Z~UL(te6jYlg7Gz3`>L-Q1i6e9oMF(5RpCO9n`Eyz`t<u|~)*~~{u!7#K(LORFCx%_GHc|OE?4H@+EB6JJQ<wN<G!N
*0S;guyKOg-fx()Anum3!sC;Q{1Hlth-=Qjjhs1e`|qDRhhT7RwW*5RW&=3KLiYrjXuM@c(yk<uQ_6<^A2Ss$Lzh?z^h*YkGQm?
rYaOyX*BHUbCzZ;b0&v#9RU=Bm$8;24uhl3kM7$A{c^XIYc-jB*F;<a$o}nBBF#Ge;}cNQG$?&ln8PloUi@I^wd;!y?WpGzVCNb
SC4-TGmK3SmnC@V(CM0CxGQ(pSeJ)vc*e-1H89&b>eCrQr4dtd+qhXne%Zx#T-M>bEm7P!G`D@09&{&C$OY*jl)M9@kk>J^Q6(*
b!jhu)<wX0gwi<&^5UPq1wVb1n#RCVMQz~21#*PKTf8x4oAou(r<jw$rkcJ{ow6HU0CE7Dkok>Q7)HpG<s+f%%coSo$GzFk}!nY
Fe=tQ^~4Se0N*4>}Kmd{x)sANJDm2^JuentKQ7k-rL%Qqip7c|w=2}rvPY1Lp1nP&)c6(EG~{20dMLA)+hWnKL%j8xFrAE0w&a|
;D3u_BTv)A0-sQs)q5?~=g29|wLWGF73>?YPaTGk_*$jnPElpRtY*k|d{8DAIS{h#leK+z77ToTM7r(nbd7zM#Yp-cEjm0k$IeQ
6vm&B@`+Uav1TYL!dMre~6Uj0Mv0ePl}yKNnjea#yuCrA~V#}7}<TvH@-x#U|8k9CEv$(*67SYy#qdn5Z_YvXlKnh&-~~#am-w-
Lq>;*bVDoUj?H^xa6gdJ22#<wGIoTCq&q~8<ZOhH=MawrHWANqLRc$PnW%IfE2c`BSP6-+Z;=lZ+hbmmC+X<aSKPphOuN${LsrD
?!~xoo7H(n|O`M62xb`y^vEwJ%llTGL`3!y^MrU6*UCNmklt(F<Ry+$&Oe0mwKaKnTIC_};z$R0{aTtakb(9tJlzEV2fmlo>lM#
2uX2^VtTFKwX*20`OXr$fAzXA&zI<a6CanDZBzhM#rjO-`V@C~HA6DLf|jM=|~f9M=q`>n5krVVrV%lNG>=^rYTmaEU9(x~@EYW
hw~Q+rMMe2n^G&O9ie8FH8Zg;kgQ67WviwxWdA4>*t#6ukkPUVsJ-%oA(7F(cuoU=mGGEck`4`FD{~B`E9k1_hrD1VZ-ec_2WN=
oUBK;X8nWjvaFp^k=A(Dcyn9#gQ)j#NMk6-dJD7pJD^C@H)LB5Fe&L@EwLUG_Z-fyCxo2LobKIt5KQc=r~X96oui2zblj_8z-U*
qjx{OC4LCM`V;tGnCuIZs_BK|Df*l()@&?{Ez&htQHotCZF#*xc5PplW%LC838hU8RcBTyk!G2tBzBB<;x}xkrk*1GH2!0W7peA
wZXz;T<Tj)re03dTZ``HpO>1w;L#v&9g#5Jyv}Dj=JaRf5px+$ik<849CtaO~Au1aW#Y<-($T!oG-8fbJ5l3&a!d$R|H*63l&4g
q@lbDkt=^4NJ--f1_2s+N5#?Rq=OIditBC4~31woc*k_i_grNy=M^eWYymPQRL3_)JQ(c|*7gXoo~_itOKuh}@Y-JTKqm+Mgvp<
2kh?+KkN>*)IT@NJLdVB*a;ar+wf5N`IoH;-?Q4|?Q#^(gndTJ<=Ki)>B+fmi<ps7wx(Ib=@C;^^!@Ky1zG0pU#0XE5#+ZxJsJV
IC9JA(4%k@lEzF?t6|AMwUHtDT)mzFs}kk2_065xRF)0RqA?poNOd{Clwy?jg?egvs#^tGf`f6v!DqEY-G8$K@+i;N4Ca>3h0P+
h~`jL%`6eXD5Ns2WZqd-=TRiQAawl#+GL^vG=e!fE^ash(uS)i<kZV<`AZz~vxXy_j-7b-EgRQldqXtb9CDS{dMN$42HgxxOlu>
?ijhMvgw5IvaeGXdpCW41L^aYbrDwFPo;tM}K8%qsz&IGm+wrIJ*ifd@eb<lr+Q>vF3#v{aeuR6(QreCP3bhpF#24?vm=5fw^9l
MKxRkyX%Q{HQ*h;5EO4F_>que85U#2N^O}NcUHT7#ZR#WRA@e^r_TUi(R!g_{08i9M?s+VII0&QtOg3v>2><nv1!X7i1C=d^HvN
D1RC9Go=bY7ybV&FE{sCGcZ1OuAonFlgPLAC1%X_UKGQ8(26#q^dTj0c9!(y|axdV^n-r&t6?n?h?*?Ib8@nuc2`l;8+O4~s`Th
L<2M3AcbAY;1rCvF>>lZAxNkZvms3_8Lj`bR`-u_$uFUxmzpPpW;-3AW)!EG|v(voUwtE5v`fSH?$1;kcmN7)d3%68BJF4QcGmT
3ULBsW-=$jnGzx~ZC}&9#FECN_(^OPI`In-im}&4Yi5j;_B>T(Pz6a5xj{1r<AJzsS0BRxQcYIKj$#n1DLl;w#rtuExRA`_z;F_
CWm0aMj3-L07?X#NC%FVnH}0cx(lU?%aIzJEmIe+(JP}o*E&G$kj!s;jumt9P4>>j?`|W-7dw980<^z1ykD^ZKqDsMJEXIC}Kc1
Ve#lDEMmc)=wA1>D6fm0Df894X=c@(cczCYAyaFGsyJDhUG*~(H%db)(ltvw#+r4>9z1Om%!S{SYzP>|$z{Xux{+zVbpzKHeGeG
h)Cag^UKwoDNeVmTLA9x$fnW&+p4oi)*qhrw`lCSJ>9Xg)(yX~aRCmY}9Q!JgxVWfx8R`KSgN)<0NJHn77)kn1=)9l>N^y~hmFZ
#Z68hM`%5N6nav3zV;uF71Xb929AbP&f3W^CuhReDqo?4t?Z@O5Fih-l`v@U&B%THMecMQ}S{A8bW;$%2?#wGk%x+XBw;2jun(N
Sk}}{sj@k<8t@sC6Xp4`_7zLxFr>q{70QP44Z&#kg=eQeC{Z)ks{q3?gkM(e!a5*JsP6nsW{NmHZ;jr^W<XoB-VEt?;0LoRLb_J
~H#eie(Ds}DNuYOAXB`+N4N7DAKP(Hpi8A!-KTFK60B2fGR}$Cbi_f#$Nt?w>YJg{p#yGy1mZ<Fy?b9W3{O*{pvf8d~8Xi}XPXW
Buwkj<?A%XA2U59z0*X{$YjyK}m;_+?_HRf#dwK!fiYU#YFx6i$d-TS(?;l**Vd->Mn^7<XUdk^1@7dLKwk?~T9aN^v#-}FA}t}
!Q|lTfZP<pX%CA>Q{l`H+-R%vN08cZQXRTGiq{6vG1Twf4rOq(c~@@pih#?8&mj+_E6i=JzF-PYDg?hkXCgt4-6NLOJdUEdo?@=
hJ`-uZjm8L@*0xC;_vVu|lJB<^Ycj%^NP9(e^1Z{3D}w6%9Uu-$|3iok`c688b(F%VO2=k6-`=yZTcZ0g6vl4|QVkvrpJGm3j2K
XETnWF)<}TjMPL*n6&fap9apvJs03WM<aGFw7fwJFlnWr#T-YJscn5BcfEn@GQ$<b-TnOtZI8BtetgK&xC`BQ(;0x6!a`M`d+4T
Fg)PxzZn%h}pofB|$hC4eHq9_iYpTlv8=i6SK`TJa1eJ^s$)v#}NT)B&ku4kpYuE$(ll&#^4RPtNz2p_A;VRK3$d_r{XqE?_C8M
FCqA=JuMFYNjAi<9O8Hhb2$up-D1s}piPP*FO^DBFT4$_Jom}2l{%d<lY@VWZ3bnGdAE$kwtN*n$d9h&YdK7-S$Z+R{sgjZMsT_
9)vR$as+9>v<*A!6kyMyr?M2^_>E<$fOWzUZeETQ##?)~p_0&&9L`sj71WTbqcReNfO2O>1-YSZbygKCmo|(uv@u4FNR3LORqlV
lY@O522`u3O(pM-zUO{Vh#gODYs3AbB4cz4-k4SocRnx_RIf|-FG^;OxFspc%F&OBO}n@Rbliioq&PdG8esrQ@vs?XDew?G}evf
J^bDHjTgtqUa<FGf7t9sHTE^6LL5886|y_$^Ztej!-1QWp$rw2cX_5P%~Is%It&wmIf`=IM4qW=XgvS*jWR4(ikR=ApQEtxIs7`
(Tw2=SpkEK`O6r()#}0-yY(1x3cWO(j^X)}*s<<Iu@EbdL+0i#14C*oZG(Nc4LG%6z{%!mShLL*XtVK86r^sP<0ez<{WMj*KDVf
1wCkj4_Pt7oU7XKmkiw3=qBp!|JJaS!ngblG|0d|AL9PBRAhj3_phdd|CO)K;+_Iw!I$cm<CKr(}sw>sJgD0rJr)3d4j1^ihIdN
nARA=5s1I`s^Whs2DD=bL1uBEr7MS{cLHx0p~YmJV!F7m1T3I<d*zc-gmEpQv(;LSqj0d*T%b4;#4>{dRLm#+%i?<BjgvnT!2b-
E|c|j_=;-z7XFubJJUxJ-oKN9Gmen?(Zk%pW`|Uf32PO?+*0cJK;%17fbpp*Zkt-+<jle#q{RIrLc07#lVd^CuXsP0v~RT1-?@D
ZlwL+!nwXtE#BM>*a(iaW}05+*RgM0s7qH)uEkx$Y@p&w`|KiK`pBtIQ*$>(?CkO89qiEBIQ{F_e{)9u7em5R(%)>ueK$_T{!gU
C98<ram^lHFWTX~?$N{)k0_G81`nw<zufCV=|1zZc{dl|g+IW~ePQJzIHsI*~nD4fI9@<^p9jw{<8SxZx#dJQ(dfuttndOjYD-M
#rU7yw7EFDa#ss`FxlqZnPzEh$OG|BL6xm~yQ{#tt8SG&x2`1aZUbTrM3&OTw{A!$Xyck#1$zD<WillHy!q#MiLn-bv6WF)O}B&
*Qcm?<O9v`c~?<1h2z%q3v%RN~F`H0-AJ5kj|DTe31NHDD(x*(karXvzVPSm5Dq)bDuVa7o-4r&-Etl{e*%I(ps*tmI(hE^g08K
cuhJ#vs(Tt{Y;QEKTCVrIAbMP84aC@J`udTdNxuRxtY)@_^{{??dKBne(+a-8(#DJIBrb@(@jD-ErxS{p~Ej;vUH5Hk94YCAy3n
-1Mb;vK-wq0kzN;;m$HyRwvEPMpcc(DF8tc^FB*g)TG!PTA0}Ls3RwAh6(5j7-u3E<AeUp9>ht{%k~WS5$o&Rk9HLu?eSB|%K)y
CeFRM8;>;K%50JkgQr|Z4i_@S)x6Q7*-U!#x(SML9SmaECtwCkzYGh4{1N%s@&*^6cSLXmbyBRjFImff~CcASXxGl(w^VgGUb1M
oj9PZwg`nUQUez(59R$orfl4Ex|s{*trv$Z=>@51u1JcZD)$n#QO-aBKjN2k>~s)rlHP4l$1;a+Iv;bFWk_q&_7M~jWUi~c5U``
c)m-a2^cxosOV92zhFgxXGz`d8ehGMDx!pCt1gUJT_$qnq>>w^o~j+roUI3nS@f{lQ^&nOw^bdvSP-E{-?NGseBnJ}JlXnN}W8&
zgtIZ-eXI;|t|<sCMn0pIV)1<@DSNMS8w`lH_+NBztA4>x3rjrMXTvBps%BnEHc3Q%5RlT-ga`Vs1Q!FVSgWpyBFPnBuAJll_sK
tdqQ2$L+~*V9~BNaSVqms(S!3GrZVX@RJ>BZ*?qZe$)&+k__(0-(cBxvF@*<l$Y&PrP>UD?CN2<9+}Dh09R?HR`>Tb>GX&?Ad8*
aH5zRBU@T{BXEMigFR?#_KR~^x6*M2mtJ{BH;&wReLWeWEAo947+4E*|c?v~~)^&oT&Xv~>diF?eMfa0W(!!abC7+d9w6J88B}>
<O5BV-#eH?jWE>~`85+&Vv0LW|i_^CT4NwdwSQS|_Mj9R@;)iFDyNfWwsC#pCf_`&`Gni<xov7Z!{pAohn{R#b+JDDEzd+SLwXR
?2_jE0?w_#k;YW){)zNAbUh+>J$-gjI~GVBhACh4^ns^0Bplwn9I(^Q0V%<^ebSN@g3r_y4gK&GP
"""

FLAGS = """
c-riJ3BXlVwf~-viiR^NYM_V%A~=gPvxp!GVp5uE&Y4>Mt?ZR$gJs#Xa!4&rEi23Fy=>5YnOSNMIFp*9riN)wsW}AP|5<DAbIv~
J><PY$Al~gK-~I0W-L>a^_Fj9f-x@Q1;XJ<R5i;*LBR;gp(PZEc?_6{AovZJ1RKJtQOz3nvuf6_SzfbH;J~DFp=Ie9_xtQdMj+y
w2@0~)vL&*8$(mjV>PsoY*cK-jENsFHU>7|#y@4zW1-@C?UbJiI4hc$-ouU3QaOn%^o>yF(0SU%(!I^;MC{~k?-95;FGX=C=y1u
r7x4MP4($hQeOm5}`iSt<X{)K{(`|N0^M=jB4|a1q(=yAP4oA0TUfaJ|`M_WS!S<ic6xu9b)oH2?mSga{}B9rLcd)QdWuN1u6h%
9rlm^;2_p`P7`zpPIAX$8Q_6e+SZ{H~zEem1iIS<}dHO_a~=)^e2ye@kiH=nUTN0aKVDxfBc<e*4ut(GL_Kd2swt3Bgf3duPj>l
^1p8xwA0ONjJ$dEt#4XwIMnojXC9va{o^h;a=<Z+edSs*l#nwC`3fPYk2&y(e{HbmMK^AL{%zZR`;P7Mf6u>ltBdd5_w!ecd3R?
n`OmF<#tA3VncpKbzW>nZE$-^K<5s($J7)HRd;hZ6w|5x!gU^xQ{+(R?g!rF_{<6oO&uzNn*fFm^^q$*pd%ANQx!?=O_V52~?1b
|PIeYBb&YhcfZW^}erp*@JIP9(;ZZ~q*nPk|hYQy)B9lv0+F)wd9=EdP-zPs0i{zpz_$4(>1??;ZEHg-biu~j+`toq`0gI`*2<V
yobowCaMgz&uG#!l?KL{7by>~IO$_7d`g@$^wb<`MD`A!8@yP4N1{1>##Ll5;;a>BRl!4qNlSVQW6H=^A7AhQ|5Ne_r_Y|IHmeW
zL$=;kU0k<W{l%*vat8!i7J0@FxR*wbPFdm~h9+L;i2&b#G?_$L`aaOFQ?GpZ_-7=4`UrIpplwtIr#<`n-+aF?L`4&Z0Yh_{R^k
{U0O!A0-(fU(efh?9>;Yod44czje=uabF+3&s}Q|zhmv;x2`?>qE)sVJ1zgt8_%Bl#*+hHeRROTA06=8{B`a*fA^8uDr5KS{Ec=
VCC}Zq%4(;MCZE{;!CeR4H+-YxW^Orl|Cb+MZP7pEx33?+*~Q~GzG%Xbize=H#?iwke}C+Zh5uk9@A=(I_sv^r&fJye+^6Q;-~Y
G|K<mu>_Y)U&?jPK_FaO!_jWfr0rmfkTwnk^~eq#^({F965tsQb}=d7=tNp9&d#`Rnnd(h6OPy6w{<L(+TWX`}LbMk)&48DE9;5
*jdXzc8lUw;1Phi?7a<zHB7?CE68SIC~H-@fK%8*hKoxG`poKK|Gv?|IjKBL?3${GEBJ@7}QgxbaWV-Q>ETPhR_r|0Jh&uG@2G^
2yGeHHO@}(#GQ^;&;gZ&O4l4NM?R=zq408>RGZTA)Rq~&yj^4(s_>j_C>PB?S$Myu6P&8r^`6#xz2(GoqO-?oNz)X%Q~EQC`_br
&~u$v=65cjoeN0kJaYas=ac-Kw~=vE=G}DP*)u<T{2J3ZKT43iU5?792qEtux38Wh6A$_E{lho7Z!0MBeVY&Z>6Y7%o4V-10SoS
0cflR&zHsq+<ka_*Qx3Uyi&1y3GIZRu1$SpJPTJ_XAw!?raMR~D*z~zUn?5&i*t2VIHg3PpGo<qrx#E(M&l33{S^ZME4PECfvc_
5Ca0V~xyzuwut{pK&h+jTH$Oq|cLVhvsfJKWIUG<Zj`)~bKGW;B}<$vG0?z(rawfcKDJYd|cH(q@5&Z~cL;8wF&9{ACf;O8URz>
n~?K0NNgSO2+b=e2%c_{I^NPWmJtaVj5vD#?Eae{S4Cx))$HE?W5f{0DFP<yp6%zU4h1rQ>Gnn&xTbd%t%7`h)+n_WJYIT=$gCC
yt-cxr5}BwDTp>q0q!vz$kzfY5YF<7cTk7<+>HWeEG{qp5Gb#+x@=$**nKi0b#GdvGCuo&Yg1DJ!1~~^V-|w3(Sq#u<=u0{M(mz
yYL;WpGj8#Dp~n!<c$5+&c49T7}#(8e!2jUKl11XyB$MD9Cqghqw;BY)cSjkhq5i`EShukAOARL=l%z8Pmb7*9JU>K->3=Wo_PK
P`5?#}^`764x@%a!zmoo2Z*j~{D}7=DtnshE{`!D#b_RSs|5>#1X5;nfoiIt~^YT9*zH__n@*MVFd3Ey%jGasVaOJyaO(LJz?T>
42a6`X!Hd&=#{^5lE?|b~FtN!xxoSUxR{L*RXe`@x%1Gc@647-+WJYmK&zhCRs+sKR8kr%Eb_n))QkG2?a#X5t&r#750vvbps^M
5dM_?dKzudejsHtRh<WZ;V%th>wcCryNrxM1PJzs#FIWS>)4+36%U>Uc8pgJk$I6Zg4#?xROvKmX|Ko;>=xCyxBXQ*$mn=cu3Gd
(jqCCQf;H?)_i=+7G@o<+yCbi2|N7$B-e%?zPtRiBtdn>}!|({_iJz`~IWPn|suGbB{c4?h)tScgWZ8od_+uaN(kB|NOT}$Nmr5
_PlwU5B>g#annYfFmZq1iZp3V=O3gqpS<$8*!429<0a&sU!F~lzm^>LyGdggF6zAY!oTKTbMxst9eVRxqi$Mt%Y)aMOa>h>Y5b!
5*7?`91K)G@c=E~j-Mi%`d86L>j$vnRzw@LCdQ^4(^PkSs`AUCVXXwy;9mxmLq)9kW7yjpo*{}a??U&9v{F&jq{bR!&=V!ww?Y-
!}b@Q3^{GZnC_o3a$aeLme?xwlGcWtxjBr_ZHuf6{0llN^g<<8Z%zjM{??ocBpO?~?5$Bw(`to-r8cQ{JVcYKzdH7Q?5$z%UowR
7tx>;ib}GyCQrVhP}Rddow<9dl8?JuV=lE?DC$2kb;Xa>wIC226t1dFq8%|NEB@Zg#?N`oHgIs~z&QRo?qk@$R2YnsLk3SATN$d
ruv-r&=XnAU;H4nK+V>gD2th6k5A8_lduM^oPIw#CeBJKJU(bzH!~81FpI4|8{%d<-5(kbl2IJojm%)-443+Pjut&tTSQKft|VQ
<TZWejsg9?JBeI0`3w8Pc>G*8aMD4qKYiG@uHJZ;vsWGsKP&BWw%YmZ?1G*8?LB4DtFOL(&F^2F@&12qH0qy&M*efq*3aZWYj3{
yRNr%ZZ+Mn0%-6mJi=KRK!RXr_U;l<j2Hx<<+JAUtZ>Z_Rf4KR>TYPlDfOFT`{5u_`@}~L7Y6tB-^BZS>lMcR^4E`<|eDTWfyx{
KDx4*yNc9*R=W$y#>@BHVD*T#IK-{>>x&S#SE9<b)UJFI)pwrfouZ`P2PUw*3J2J`8f^T`_X$vg6%m<;3KAJ06%F5HJ)Fu8LI>w
JQAK1#@W<0kK`cQtv#J^qhZFa7nChkowvRmc36jQZu|sgFH2_v%j_@$-ReUBlSbl>U~GYY6#eE)DAQ!V52TF50bg{&x3$?~J3**
k#QxW&OV>Cg&r5(flW$x%J9l9R1}ld~n96zP{0v)du8?`RvK>(nb60Q;+_9<c{{NpA2pA@8_PGan&)KT)fxD7w`GI54`I^Lh==O
GVGpaoqW~bjyYzv-OeF9pEq~ojpq&?Oh$fVGW7P7k3Y=5If;B@;+(B^o-=$W^0mEg8#-#A31)>|xNyNM&%SWgg%9jA<<9j+-oEP
4eWotDgS>nr+4eFRhC}u>i)dbgefGQlvH#28`|sf^bqLja#$#~fxzBVn;ukJ@?e9<DvCpyBvaPQrBd#W!PML83@2)xM!#m~U@5o
L1T}#LZC?)uSo-!%l9CW@%Iv*pQ!$@Zu>1;we5*F?$d!K&Vl@D&cC*S&#$HZnYl0lD>P5)=Ly*3(l)|AN$7A$yZ&Ltl><qPx2j-
0>8*7NrmF@LwMW{*F3%G6Hh=6niWa_`qRxp?BRFMc2&!>4U^==Egilxe@XW#fEPwf!aJz=^BfM97~A*_=X^rc7V(*9U(1o4*`;_
%{zY@W1z%^{t!x^}CUfGd9{~idlE^+-|@1j!%E+!>dgG&Ywr@I%uP<rW}}ma_RHGArFlC$Om`K_ivA_yVXFMZ<XnkgC4%;58wFg
7Y^U#!1d@Mgyy|@G(MdVpECQOPwn{adyf3zji+sL)s_6m*OMRLKz{rO@}nE~9rMN;3)UEYve^76viZ>yH=6!v|G{~mU$f@$eaD*
qdFkb6{`{w{e{;gK+l_v1-FH6AR^4~pzvh4Q<a-w!ap$5V?&!SluFhX?-}R8&79D%|h<zs?diZ2I{L^IkXY$ABw8018wFaz6|GW
AY`%dZnjx78Xx$D$^dmlC8vTX;SIe3c?jNIz;>ki*{e?6{WfBf-Bzk1f4>#TDdA%7-hop&6wFYd_~E`0FsPj7bdd&xQD)}MY#KE
>ENAKG_j=bAMaUcJ_<zg}B?a2z>y{GW!6xPG${hfE&5uby-NQI|bJE}8e-$UUCjV)V1ab|l}Ox9==7<^KNEcSnsq|DD@?Yol$?U
2p4r@a%ig%&Sh=<f4h|?l$CUvew7QDuggS-lmSZb?As2Q1<UP8}Yl%M_f8;#Np#c4LNX|spHHHe&ydUZ#?>?^|r}7;-z&)z<0*K
{;>T1=e9m{%pqi(3m+NUKi}HEu(tZ>rZcBbxaWU&``yVS|1@UMAH_<4;_8olr5o}eqNYytJ!PiiGkD%#H$Q6@IdvEE>0K7=zU`v
XTYv4{+fUv5nMdaw^|4ELn|;}?v%j}1{CnvxvoG6W)}>RY<PZ8qkCA6iBY)X|+|9_{gxpEU9eLUEHH19>TEEUs8_;}>zo1&<r%v
s>{zT_ivMB%gGx^>v(+>N_&QEVX`k763m^$r}bM}7f$aj(>e{uZOlO7zr?Sq52d0_B%4-XnOb-(BT{mOq||Kq*R{m3f+^*;LXgU
QF=M?QWC`G4=7I{k^q?*G<hKid72%le)4D{|6x<fLoKNxxnH*h{DG|K2YSAs^T_-<AAz*q*m<xyLQT_t<s+9myd(Or3GgAMZTuY
iGY_^z3ZN5yk27*a>UxH+3fNYTz*O>hmu=_?_?HvCdZc_J7VAn@>HUGlzWVnvFV}Z%Zzo_S|MWeSX-x)_v#kt88@Q)LD}*J&Am2
*Sy8Zr$%pg_|AVEuzkKTKd!c$df>*V?>gl4UAH`K^hRIW?Ul7xdSTs_ztT_U9X|Eln9st;|Mu63|8*!idXhfQ9KFlPsjwS-<H@`
J_Vv?l8$a%*bqD1GbhVWa%Xhz1XLsgJ?%YBa-awAK_JF)aKfC8fd2_B!=(I6c%{hJNOUO=_kg3O?H}bsIZdr59eD0q<Z0xjgciy
)OId6PEqNjdw^JmBGu>a2QAv^qp3_f`ptcf=~dHrfXAO5%Zto7*r>e2n>qtp4mXKgTTVzC=tc+K3awmD<NL8r0xP9p<9L#M$A$>
09r+&^A^-wo_bGs)>Q$mgc!BXQc~j#(5t|9<V&y}tT;den_1|2g7M)8JY1#_MkkpLW*96TdQK;#YpY@zy`xVDlqK9ykqlLT}u9$
CD%W+<32(<(5a~^XH#~wjzTMoi^P(e-<pf{rY<^7&hiEn(t-l@nrb4{onZW)XuN7cOQH19^>Dg4LgYsIg#W)>wR?E0k8e@r}-kg
=wY((Ve;JFhhBfq8TaluZriPnm^S<GbLV~k6X#DJb<*lXKTd|8N``)l4E?XY*LnATQ=u0gcwpzR?MBYp^u>MmetyIj|Jri1hqfI
yeN0)OM{b$-kWyEyvJK}yA>_x?C+IE3zkYhvzpnhn18WX_VD(MzUulE94W>^lzw_9yfAYwt>&_dz`dRP&#KWtS>64!O(Z(llw9b
d5$UE!?Qaxp+=eyfQug(AdnCagmJOA*G0bAvR;I7q&er&_p)2HZ3f5Ux$So7dDRy%0bRS)Xd@1Rxq{%pG0aV>o1-}5$_@X$KDKe
YC453Mm8q)qkB?dj9*x%rBZf9Ci-Mjx^6(36WcIAyN^hfLo;7xn7X&ka8EB{Ka5w%_y5ueH{5gnaFt@1H&+|KyW5e=>gvPW{x{d
BKkm=Bzn==9O1XIQ-<**^#i-x@x;s^u%6}e{vu^=jM?`^XQ_7>0Nj4IPIr*?Q`Ya@jrfeI-YVCEqM9mmxs=}BCqV+QA6{C+p#0x
|1N0jSDtz9-XHzy%J+Ws>l=?dbI|Tz9k}ah+3@}M>pTh4p1)}j-S$GV&9~=m3`^VzLuc<lLywU8ch5QZ==a^Y<8C)?x9i9~j$3(
;kM0kva(>8Bd;E}&zMPD{9L|V&KHD6&|AGIxm+te^3&<s~ULW-7tp^{vJNfQotIZlaW6aNQzWQU|{o-cF>^0!vZP$gLZPqz>)S9
zL%ouys&&JV12|1K(vD0Oo-ABkHgv=%6-WlWa)_LRM_h0<uqsb?Bet5@iAJ}-42L^Av-A*5xG5(d;UnUpkPj;y{z3*m}aOm(E6F
RrUvbXRS`s8)}cR%3-Hsc#)|8J80&Ydx-+@(GLxz9b;zyBkQJ%TEc8GHM7_%qC$`^<^A-A_nfvU>^HlYEho>t;;Rt&<<Q&p6{3{
ia>|+(w)IYvAC|k9zM6y|Y{NYW~=oqw+JN*!#-_kBT#<7N^ife|+q&?SFmGdcS&pz^`7Mamkr8V7LDGW2>+G@u91Jcv!y=58H3d
z-wXK$7bx8XY!{fItTxvv-giWV}8)t>+;U--|y^rNoU6XufF`!XD*#K?lXJt^yxiMJz&pY^&fTBDkJ`vZ82lU#lJZ<`|>FH)h#B
^{$Bq{KT{{p{^*8#5h`ZPTyz&%csn`r*Bh*P<?vOm8b0C&L(ksvoqu}AHZx|K`gC4@_0@lkJN}B*C;cq{=Bg8ZI^*3>+<yHFTkM
=K9rL%?b(c-@L46L{<Qy{atQiO4TD9oDCm*_Uv#ssD<&4=2UODL8bI-Wxq(Rf)|Ghm9x%w9y^#3XEx68J(XO4U0j#GZ|tB+iM*m
0|F^PwF!e;?WWn0%`;W#F`#<2!dl&pmU^26VH-$*>RHxZ21YR~>cOI@4xOeD&XNobX@&_rvWE6~oS@n_%{voGk{OHFHvaDp>R+d
1Ow%4ZlLx_##>L%jEy<t@6H_x%VrtzVYP4kMFwktPxx8^Mj3c`2Kp^e1G7m{fF#1b03@}|NhFA?|JOVd>2XPth7?TNjYL9nYr(4
b9TG+>_NX@fAxMV%UenRTgf~AMEd7dnmKigug@Z<??FDF|LjgazuOf@?fHLuZM*9UJI|b^PyDa_`r7Ab9rlm4ht6kf%_nR9ovbt
y&-DuyymIfokAC*EHw_x}2STnVB=6Rl`{(<N7r*e8CkAZtc)x*<uQK5ARn~nxTl+EEZ|2OWA9>``SqI)F1n1&WQ12K$?92my@Ph
~Y^*cWw>#q_qlzbKytLG5%jhVCOKP$KV(QzdI?0hox<CCQ{E8hWQIuDS}U&x}rkeBaTso%jrrw9Iq<Ua>obHJnpFMY4`6nT9fx$
EE&5075yGn+`k;A;oKtbgjBx%XUl#l<I|e%<&fzus#5T_>No#;{oj98|8ouf6u#_19fC>tjD#ZS0j~yUPzi9m*3=efri1Hu~i*Y
hJg@pdWpOT=1(MKY7}$F?iSo{nvsw-uTZGyX8yQ!*~7m_RBstYuuvO$SW_BmtQ0|J+$(m3(2bI5PHy$$dupAn()B9XY!3e=QeV{
p-0i7pSpYPE%W`s>_G?3n)KkGuRi{i*)xaD7)lSacf_-*XCrLlUU~U}J1)KX%E=!(@zb+lX1#W={M*a{4{g1{gTpp_aMKMR*m%S
H*WYN?0YCrWLFB@T`Ez^1!RtRT5H=L|zhkG(vy~6@?%xiavEzXkP}C~zKICw{9lmXiVb}NH{2+K{y>az#UR;U2sK_?kY;y`VyUy
8TUU=rVSzmuw|BvrOJ~r{OUAEq1<H=;eX@qS&d+PdUl0j#X_0Aw`eU&_Q3fbY)<i=sEt-KPQeIPu19@*ukE7m^c>_LA~;(cqZ4C
=X2R9K1Ur-UjIsiZ2?+Z;y>6uKZHkL4*UkCiEiBNdK>aWY9Bt8grgV<|Xl<7nUOn<}r{xa4+*0iZ##@d8=|Mtbw8+c;?_#l5MA>
n4tQQw=AnH`Q^(n^sU9?XJAUc2=1;^>A+vPT5J?tDLMooqD)#<8T>^;&O-q263Dq6#ft52#4JSkKuR@fmxk{xgVG1>j4%mN98YA
2uB2B^A{nUl`n~u4@AMgJX~Lph1gg->t&2b`%U9|<9S)(vZSPB8cy<tKxO`KyqnLM`nyzRisrwXFv06NQ)+(dxx)NcbzwT8R7+e
9n1fXLBvlQVowKr@xb<8ufvWXzR<<}lFl)fdoK+iE<yr_-%$2V#4uHP>TpgC@?Ai7;a6W-em<QN~Idhf{oJ*h!mZ!!hj0#WUbsY
EMWKAHI!kcWI2qd16YrQH|gi}hcR?a+z(>YTSPbs;YoOudPP*)3sMn*D;2X5H>!Zi((40@+t8Yp*()0ZMH9MwRLV|d`F2y5W9Bt
rDRTDY!;Yz|}nF*Qn5#!YRddxX$xP%+uYx%T`_uoPUz6kB3>f%4^W2LJ2&a;Dp(Xct~gT9uzR^Z(6JUm94|ibe0jkrMxBMgP*OK
kyz7`UAUCi;xP-hk2R))j;T9R-LJ^Afy~7)C`<ltYRq7#^sBMEVX6&6_-M^aQVX&8%u&}!jxXraC-PK(>~04;llY+UPgn<R2WxO
I4CX$nl*%qFwT^aM#MpdBu=gPM9%A?I1@?0q?JJ=!j^+XmXpNvv|}NRo|+7QY7@U93gmE9j^?wU8hA?>;rRj}GB~W{+nIc!P~4>
!0UZWR=q%$rhvhR&Qdib6y+yvS<FKL4_dWUaW5k1l13GSvc;>|sEw9?*=_Se~PuK_kd@~))Hw7oGJ*^ah@>K$r43!U3sipAco3D
c$7BEm!z}C^MsBI*ie)Cl)%O4;aoFLsO%Jcf>YoCNV<R#6eJBJL860@b1`Ag0{+A%%)v^-Y6;m(^;p4S94{@!6~pe!E)oYD9MAy
N{SFq0@tkhVC9QnLIc)k}R!GBKsf<B3W1QlC<4JF~=;KKXm8FR3?jyP0U(5kCE}56DDJ0#GX=;y{gX;+#{}@n*FEE6OuG$mZK6z
5A@`*o(xo{5%T3GD1U2Ri42S6p(-qBB|EMBifJR8kv_a<H1~MzI@@)E(-uNUhPVP`DPS0ay-XGkyyqItIYjbBPi2N$a#{sISu91
KrgE#mo#ZDN<3jMQK$knDzvf+B847=pu}<_g#|;~4T?hBh0@;@nK_zhvl`ymEeX^XVd=^vj8>s#qFyT4)C<7V+Jm%(<M>@T#n9T
xrGd-ygL49$W@+tYRmVYw4EF!66PRk_XlrK=@|rcyBx~*e!5^vBG@1L<)T#-09sV3OcH>C91)XPc+H4sGT|pgZ)2umYvi6CM(q<
2v3ge&(i^G~Uj!~^@XdoN|vGb^}7G_Lm#a54+PUM+$l7RX^>4ln_gSha|U2IFL7yrPVD=L(?i3(3*I2(X=ITI;MLMBDh5+j!EoY
G5gPFmvghaS_h(+Dw!V4Q@N60E>QbQdL#y{Wk5dU)F<wVit-a`{S0whSV^zf=-b)|`bwpn~M61Wyo!TY@AI^~i%OCzGGv@Hpkkx
+pyX!ujdjO4h80lB!myVlT*R_7_qaQI^gYc6WH%@Z@KvX`xgpY#<tqP;G}w<%@-C?6B%Mr>F)Fp6?!zZWN}G%ve3SaXAeB!&afh
n=foVaF42YUfz0`EQ<yWv<tc(U}Z_5ouRs{(ph`^4K`tg#eQ?VG{%8xKN=lZ+7G~qYmU<*rHp&h*Lk!U^KvofdHT9xtwXYx0(;S
T>b4$zS?PDla-O<fkJNTf?YGo%kUFk<Gte_H3F`1b@lL6Jk)LPV?MwwK8Veky`ipHG1*J3BI8H%p%SxEGAJY3e{TV2L^9M72r-E
f*>s-!r%nNZsZ!whh5jPSodpcSvQ?zkGW=VJ670E(ejth*dqD%_&)%H++dAcH8=?i*i`BX8|(XxtH&tcSc!*6QpTR9?_+JIh{V$
-2KfxTu;9W94uOn+wj1HS|MZ}`Xnp)=vYgddds3x9L?wkZGzhT70_nCKTEKLbkvGiacoy1<}+D@w%S5A6M-ley`+eAB?qMXMPix
~jaaY-5xaEm2z{aty2Cyo*TPrGujZvSS!4``dXf!O$lEr-`g*QJy<nSvMzCrgu}B>zQW%S!@lteNj;x&!+OUu#ISbo!UjtD{uB%
jeKDQ)C)rKr`0gL@s}RBil;oVliuViEUa43Q}2P(?9V7oF+yW#pB;yRosWu@kfFt0hKACyJyG6oH1f1#RCh1l<uK{D2GoN<4+I`
C3*=fL-VBB6B84fRh?y*w^^HEQQ`#@RKhRFLyGDkwI;8H0l5cXC(Y`ZvAGWOar|JFG-Tqi?dla|=10&;nl@`2*OT}3yISUuEm$G
odaX?F4<UB|XE;vr{#t3m*{TBA?_1l##Rr|F-zNz&{ZI{$`PVKkF9S6O6)Hhr&EnU0A)bn{(KSt!+9e5^Z(R&j8=#J_vb5x2wjV
ct^2JgqIB6pIIZ4{T9Zx;J}aofe4WzRx$`AVpY%1<8Q4W0mtC9v2~nF!-xY`|ul2PF!8P6JM4A)v-(+9xIeH1Y(Lk_IGd987;2E
Tbs*5#chHIIMG?yAm;ZP)1HYl@a#-1<x#QU=5d{=1IAL4ICHTUB((t2{4$$qd^$wFJlV_Wdy?<5yQbFHOr6cB8>A4GvV6*Il9n^
gJGuX!^|zOJ<Oaq$1oGV{b{3&K^zzliWsgw%tT;cY<FP@XAiS54pg0bn1ygksB)Nz$iCf_kvDLH@M0a~Byjb$V&U*&y<76Qmd7J
Fk_!TM7tm`5m5V@_B01y1t4O#CAh601c&>!<1&bvq2?u-#CqS0OU*US>ApO%N9GW-^xCV;gGVtTeVz|8F7}O&_rA7J|i<mGDbo-
^?gh;``B?y1>$LU)Y_a@lSr-1BVeiZuf>t6v_2F4$F6`il(ULcy(mj>&?N0_5++tCyVR2@Db!YX2y{IwH^7LGRm3q!+4hqyWnfl
h&}g=5lLItPnHOJF-&cgD*OmsXF|c1dn$uxD!an~-ve$3bgcvCsfa8K=qPK6xG`&&%|A-sPm2rNAV0bypA9!}V}I+_J{4(9{WO7
XEo-CE<WNDFKH3G%4A_p(ZKYV8-PG4mq2gw6VHaqBOXJQ&-`d*1o3`LH1y4ShaxmpsT5$XoK&>ZI8*g?fpYbdo+g`Z3U!33)@s2
OEV<p6=PdaAR0a~LuKa2ac$nlbj2ADh$}vX+s9B%xb=d^QLR6g`$T$axw6mhw%v6v_05l<i+*kH2T31!ir#LiaKaK1W`yeTgH!}
jT+E@nVmnB|8AgVLddQ@Dq}P{rwZ4R=);BHR)Os*vk4vquisnnZ-oI)2rq-kD{hQox%c_56>ikWbN9p~BI4QccZp7=G9|;nSg7Q
NG6*2M|xM9{b$yrz!Gj7E+ka?aZH9o_LbZ3rPk^)rA+@{OXSt5p)uP}3<o&=*n^SYE`{9?+?3n!Z5wGmeM0qY7Gau99Qh=z#N91
JR3LP84$8zw}_W>aKYC0a@X9?eoJZEqBcBM-_ehmdPaVfd2^UJ~Njq%l%avCs(4=@;#i$E>`)I8Zwa&9Dr03E;E=3DS&ua12L<&
`||VTRYmN7(TROt#Y(;)o&&LkfYz~<G`4&w#Px*xJn$SspCF*9wpAp)Ont|Zltb54eMJkKSvMuHp7urdG6H2rTKwF0F555hx6lV
XK?F@NlD#hu7~U4dbl2LS>u>~WP)X{ekcMrkz*^y^j$`Q1Je@X_Va@MZ-K*|vGW+rx!E-<rB4gsA@0N(Am9qR01?m&0Is;Na@M0
%q*~U=1zl=I<>AwTHdUgwUbc#PDwK6>Q2z1>rTz3-iPPr=W^hdNGYE}i+6~s=OtWcu`KhDADI2FhGyQ?&QwE3r_wbe}ABrgZ7yg
!5zS1!daa0$n8ZU4zKpZ!WRvM?IR#k)bXTd~>IErkUG(X2Fi@K-zN}&xUTHX>BBEK|8R)SPofdpGVLunk)${=l11}&38gvO8_rP
>Qb2vGFaLB$wiz&IHHkB0&<|GzC$@`XyGr<_N3(#C0ZhDgC_2HkK8YD8}aDT6qp=z&E;#BeA!4F}7GXxA&F4xFQ2#+9w<(BEpU%
ImE}>C30GUNsyBGqm{uY;NK@E-UD7s4Cak5-QpbcEqfXuyj^ZUF_cmS0f)_Rtz9jyGA3*ZZh-&G1qXaap6WA!2>xwk{eJ}H9>W*
)xiu^6(durdTW*EU+pR?%Tr3z_0T>iTTUZc3tF2}feXg^)RW-7qVzw09J;Bp^1*CJSIPo$OPCD}hd8OA(P${9zfuCHKz}6$S>dX
emX&!J{<QhSmXPNp-=wjOMeQgEGC8uCeFZ^kQm}W4z$61xY9_-#(9Oc0C5z+mahD(u1xgt$U}3itZ&4?x7q4iANr{wMGR*c=P~5
@Eh09pDNC~98aKj|S!k8f&35wLhXu)nP1HvGN13Z42j^oFD!dUgpb&2HC+*8>M0<<L(dC42FOzBVqRjYHUujrs`%zExJbE#LvpD
jqvX(On&GUq5QQkM69Wwr&fywT*fV1!oj6cR5pYK1y<;xy96x$-S?H~E@&G>y{28Er?^G`tj9--|TbCECusJ)&CuCR#%wX&ki27
4?m)qH8D#kJDljnQ_m;Q%Q@YEH*V$=Owl}m)%@9Jlu7ZrSUjq`6(wJ(n6Xs86{dVF+ig`!7^HCM5H|-LP$FRX(;pB2o7Z4^k`zi
m>_kLP7YHC&xtF!sZ)}0PGpt{4Dhz3;8ZvBO{=d;YZsE#&PvdPep7<UgmIt(barW@uNr@`sZ?^Hr_7`1Y%_Wb7T4z_2}Au}+MzJ
X$d|GtK0(T57B|cWVhBs`-Eb5rON4%`J{;KbXlQXc;I;v0#RHmy(~Spbd4VudXz8QQ07f+$!wF*y<1Ak#ixi4xKTJmiBsx^Fbkw
z|2XHhXfk9gy*a%?+<5~$F`8uL)x69WEVgsxWvaq)CG%zs?3@Ve3`W9V43g05fJ&D0#2x_Epz|hyqfzxp>pg+-dNPweM1E;-!tc
EZF&qW=Ffw!tkWSXv37qWpfEkR63X=yTV;!K9s_|QS-L}us9HPbbGx9lgg=GpDSk&{{(x(edf*y~wiijfIhTmuJ++N{v*TP1JcC
=<0S0FU_;tO-fH>}fE`dda;ac9}o6+x)w!dX;X+p<Jr`qS2Uj2_Zle)3V|b?zUgn+jL$=$4jApjE*a~H>Pnu%~W~CaWs0*X|$tV
&Nq4h#uyD5<yrh57VpUu>X9YZgD+0|@$TZH^<7L{dif&jpJ^AC#kcucBg%r$jxj^4kJ!4V$3fcq$7t$08Gmji;%Jv~dY-@e`7VQ
ahDF5ZT8IU$`bP5tUtA+@^p4uo0`#WdIgk7I{M?|e#ylHPaC=AHsJR>>Za*k6(I}sHda!ZNg2@V<Ht2RiU(DON>OvV?EyXfCcC|
HwI`%GA#SIr)sW}9Kbs8-#zo?$Ftc}y^RfabP+FT3^($cf&XweuVkQOIHc-_L0;xLG9QUn&H4tqQ+JRvKcUL5&SEApUMUKxJc8s
A#I-0U^H?qjs*H!LaP&gY!zv%)}wwcAhk8zn`fm`Xb|x~Ahyba6(VwJ63_c_XPEmbhm)6QVC4us)Q82DGj+^^bd)N0QMhh^DN~q
t;!SnU_sndbj<%7c+^BdBS%ue>h6JDKGE-A|iQM9#cFj4~8=b%4qE|=D}&R0wonj4%dHq<bi#XDuTcJa7ai3LB*A32l3%Ri3e1*
paIR$RM?5bDC=nI0~U;!w@02TO^qZ{>G^P(D&B^;?p_=i#7bl9p@XV>+7BbGqje=X4*A<pTW?^9_QDs_jiZKt1+8#H;{g6I>GMM
41@?K&EU3}(M^eTgDfOb=nn%m|Ja^(!A|+5At~Y|phoLa`VUjVAAu6uyU`AK`<rAhAseps^-#kFwS(<v7SSKyAl`=~m6|YhfQ@f
B>mdH&7-)qBaS%OU=<pq#h#j9rtAsA&5_c+J-vMh3fJw)Zj+sIPrCnA0V$3a$piI#j?CQHe!&M^Oavb61MWgyFT!#cC{^ra(9Ps
6_DvgEZal_yJdUZBw|QNLz{1+pye-(p!-Q4Pac7PwfJ1{cjzmoJ{BwqL8ypk#fld0<NS8Lqw0bKw|Ek*7K26Y>=nEQDjs$~g6W>
XQdYbo?<FKBZl_NIPGrp2JsEoG<=yYMkU173bsEirx35+7qwnxR8gGt^NwYY8$vj7)yj@iLfjYmL<ZnL|B#x%MxK(A}mXUWr?sX
5tb#wvP4*x2+I;-St2Y;gk_1aED@F^!m>nImI%udVOb(9qiL`#5tb#wmY=kE*Vb`yW}6<-24=z-{e(mE0Zzv@h~u<=C4fWyOo2m
%O{g9k7YZLxhVw*DEmV`bq7m?#WtF}pYlkI}nd2_Zjk9lb%G<y`;8OEVsz++Oq_^|p^jp$6Sln@yFium){j!^veNFaORn+;{G7m
pZ57)!>a6Q~I!NDzR#xs5Wo{0=E!!ws%3p(8!oHo618L#MlqA=I_`pPtOSQ%!<8H})kZIruU3Mn6GfirwEj%39PC~M1Az@OOC5x
Al?Mx&Y9^32`8v5m0g$yWJjyL=q)*LYc9O_0J2TO~X!OJ{#xYTR%;qWLR}>nQvLc^N3ldtKr8jEi8=ABfa~@Li5Kl}b}ZP+s*fv
N7a1FtgE$Vvg2IaARJL7o?qlK$hTSW;DMP-iN4}a07}y^;}8dXW_-LlnVYs))shlb2~Z+hdU9JQ8pnI(`_3CgQ&E~f^Tu>{khEQ
gT^z2@~rGJ<CO<Nz#!_Eg=3kgd{s`;n=KTu5~#D~?(%WndDu+Ki$gJ>^woDl+&#0Zs!;6RkTf$cVM6nW&040kyqGBil3jqCK%8=
cTcDO7hR0;<ErO$oIFf{;#%d@kuYkpHgpy_4eu?(fUc<dqd8zi^9yN8$4nE*a+e>ekR3psE>H#8qxD^IxE`=jFc%&*7$8oJdisy
@4uoRrRwT|JGA+755@7oDie>kZaZv=h}PKPQCRGMJ|@3sApR%1ORwWY9EmdqI36oPdkQ_L%nF$sp#$j<;F%as$!OVT!~3Vuwd#D
ZdvD&z_C`_eN6(v0aQRNk6sGE8MkK|MGQmgi7oINRx_@z9KbwR-*|Avg*!esVvfk3hRB2KU4nk28b#Gp!c@&W0%rBAMceyR9BgQ
!jPH|FV}>?9^@l-(?lIZ}|`6+g;w@x7&Kv?fb@V=bI|8+w-m4^E}o6yr-2|zIeb_lySAJ)`PAmmbOI0p)6_ZpPwl+k#LrP`yjZu
iQ`aYEc23xCkqGIwkUgoW5Q-okx96)$Y#g@nuLSQX%I&v#WWl+lF0Jmu3Ri-Mi?BZsa4F(+0N9_Mva4^eiskQR&WH>l34OA<>&5
NzTAbQB+pygeeEh=-e!=uRFQVk#7!!xofoIy(#C-bj=;qnrz*xgw;1y%abBj)^W=3SaUJSCX}kX5PJ6g#c*h?ned1c1t%BkhN6Q
15V*~q$%#a*{=K@n+zbplLY70!(GN4?NeM#M%hWfWCsW|G#b(?R=moHtydZg~J>~<HGIjjuveMuZEf`dzWE9y%%fPf%}a>VAi29
uA4LkkSxo8TfJU;!M`7lJ(19;Y=NOpbh{amOU#%`YnV<X9?X4<ZSLgwF{$rbBH+874S^2-*oa!;TS0W*FcjOQ<gw;AI^zrM^u|$
QtNvvN#UyQL=>A;o8nCu1`ws<F1XB?w(Up*VARC*GpX|yR9!-QS^W0%}r?ofUzVL2i^!mV?=7mD<mijAOC?cS4kEVM_{oL#3e14
f$Uwdm(HI98N~E+WeGB}!uuY1b(ynr+DX40n8ali1;s}CmCApDa0f~>E{U~3N3M<VQ*bzNG%+Lf2R&x$ss*hH1Sd9k-{t~Up;!l
&V>Fa?cBdw+Rw6u3H~}en#}nPRd20$+%j7uVUgM_lI-H;rCp4)R$9}<cm>@0}BF(1_gU;|-Ibo2MKHLa{5&>PAiP2EfHTx)MF`S
u1k{!ZhNGxDXKZhp9=~}#{pEyff9gq!$rQmpyNNxyLSPCvdWNFMF5owwI2SwWc0U?of=X<}%hL^rqWXqr5BeG4z?-uEz>?aO8Pb
as3G7qzhJKseH615jK93(11Kb|>>%9Dh(ahWepX_Bz!xjPW_G)b6^%fb;<lZ2JHEE<kANtofwO^EF(lY}9qeA?A%)=Pc5Kkv4@o
`p@49ekhf_m}r`V=sByIZ=)5j_&Tl5t52a5gDViY2czF6Bu$DxUk63<(?N85E;2I^x}LX3%c!?$ilajMnqQ8o5Q6nqhZx1EA!~(
vswX_W5ec{`7Fu)Kw$`+7|t7&JV{vdet{+3L->W+xJbP8Bw-~k9(+AXn8qbVa!(Ql&jpqC{IH!aks()P5gmLFw={9JEwaJI_QeJ
l(?1LJV&)>gj|gl8y06eo%Qv+isqK>5&b@KEeBtV92r!tDsD!5~uqdurINSqJ5y4^9x5A0Xt-0Y$N5zxyKU@MkcqGl$sK#U&aKH
+0JbH}DW~Nsr{p&`FG0Jbht&W+h`d{A;$w-pQ)J7`jeR4(7D#M3fa}6)`S7Z%WF9UAeBn5$z%7D?4ktbXAa0NRx_4comGArx{!1
&B>r_alNld{1pP&dxxvh0t>IB4t^sE+Rk<Bz9})3?vObmCg)dZxpd#PljX+?$2dK}>?r8BGih^baZVC7nTX9an`AGA6En!63H@;
TkyuE5zu24QO#N>_fzkn*#N0mf#=YxlU+3)ioa;kJ$lec_}#L>+9i`G7j$HX;R#;<sK(o#~0TLEJdC~hw7NTDx@|I;S9{RQZ%fl
@PeJ{*j8Sg)G%QpL-}x+YrX>%nq4c3leiN3>w!3+zQomlCFGlii{+~l>yg?nwRR?fb~gPcqWxBl14hH+N~Vpg^l_R#?%$g8eCdZ
{wSEOa(6wNd8-()WYDe!pe6i|VdlZjER0I|xnb(g8=*NJ?Pz!>;yyYubE9Si9FF{IM+i*B1a^`_*9Gbtte!wfS#2E@eKQ2?EvLe
fBIBUbi6$W}Qbnb|A*gNtju9mUQ%-FyQ+XA<yYO8P@^Yy9Z(2z^xWEf{CLO@)`J(sx(>HoRTHLnKq;-CTb@B?u^9K=^OJ7px!^T
yZ~dPF0XH%#B!JpM{#il<!o%V=nKVV`T?S}rcUm-=)s-fe%=9<M>)Qn%Zs+x85-)VI{L>{;&leVi<wuKRtL0lY(){t3#XMDI3v#
NHop7-lp9mnzSV^ZB*J+Qp}z^Ek@%cyX3@KAu!RC8<*VnN+IZlT7uGO31s|o}~I)$yC3rNZvNtVe0;hCO$u;NPN!7x=8!4rguAa
!&=WR>jWo=6?C!fFkgrfNd8C@aHJ;PmoF9hq9XcKkHmIKZRf;(OWJ2kk+#2QY3Bfza$b-k?Oc&!SCtD(fpM8=nadK-J*o0ABtoh
^SAx*ChB{^+mdP|+SZE~;&hVh`4B|4WM;P!FIH4v#i7tBjg36h{76yVOIPVIEteb797RMm&uqN#gMVO0v{ZX;Xz)A(Cn=pU0>#u
S7CwWB}`WiAKvUXEx9JC13B>$aBA{zQn6W13)MT3)tsR9%*YpRAZh6cK+OK?;aSSeP+p+6z&xdfC5TSV&8%9<?%hP=YoW9YjHE`
Ml2Q05Dcj-uKR>2}Hgfv{UuyA-0TeUl)%#yLU|4Xc4l90Q<aQ1|?monH+H`Zs2lEFqhs?EM-J1%e<YScvZsD*~dTyok>Hnz$gSt
OwMOMfe!Am?%t1ATTLOLZ$C_-){PiZu7I&-10c{K29oiw%*xr9=XsUMjac5aly5BZBQOJxIAMXl9*QkoppgHF`TpU=|x7x$hM;d
`U%W9D;ba?`xsFe=jW{$s)zO>)-`eFTZEW`7BPI_tS^2$-R7fsyUpL8X1%*9;O$%A{%UTk*tjpl--h)xRy^IHdPs|E#?y7%S(@C
#;sB(}NyFJ9ghn#PY_n*-q-c=@T#<LUVf^jqSw^DwB#0DoKIFw?N$w?E(}@<t7{NBI5$)kzdfN&YzCW_$h3!j9Ttpux%adLBIUU
?$I$TiXo57csnr~`7Qrji9om2a5amPV#9xWM8>W2$@HfTDgOj5_j7(zO#3I{Of1|L5l1rB`(lyVp>Aws*7NTR=!xeS|hku(lq7(
$Br$Cb4FQD`C$nkV1(-kUDDJXiU6b1!D<o41A3INc{&o^=LA9KmKY^3cr%arOy6|63uf=nwn@-{+!6OT|oHW&gt8v<THD_5XmA<
uEZXz;ObmI<M9gzyYJ5QH<$dz*C9FY=z4YkXXS%OK&L|REru*yrLR;X-U)BrE#F8iU8R&;D`zwO>>+?Tt4E%7bEp{@yct|!++*P
wyX?F8O)a|gHwdl;K^Qhsf0MEVO4?RAdkm50&{>;Ji#&tjU#!I`3`4GD}l`&m&ThzNVJS}Jl`<9vMg}W28NET<^BM->P38KgfXW
{n*L13F~;w>ZQ;1kK)kJI+RxRpdTZ|!?fA(J`!bJz3TS14_SNW^XaFaqiF}-ZqlJSB_m>YiR_i!z8qZ98XQtyjV{_GUVBd(%rsb
6r2qX1U4C$=Pr$5vEA@DoU%~A*9t=h$iD8>N_#`3{o3YJHz<q`e;a=f5xD%4kV=}}WHAdSOc90P<&yqkhw7_D3XaKmCQ3OaMUQ#
sZ1jB*+_lB7C@xXTx*W+92OZ>cGM0BB}pp1TN%V+1YhDaLjdUKlhy)!Q#<Ug5`8Ruz7n#1LvGI5}ZKj%=zIb{=cL<lv-6ySR+)O
Z!Aglm=5t!RHjriUj&62I`2o`K7+_j;l9yMD=(SJ&p>Kgqncaa}swx#3PMGdNeP1>rI=`zwHAml_TmRYXkx0c{y7Z!cg#(OFMWW
rOgK7N>4)j+YmMp){Vw{xR_=UT#;|12Wh)wupadq=bH%T=onYKh)9En+Bvn~s&SAO%SEM)tHg0?qHEH431R20Skk<tSyF}H6z(?
r;0XJS$nmm=TSA;|nP_k^JLythM9*b#JZ@KyxD>m3zoM$!&&$+&Q|po1E~)Lj*!|WU_e&L5yX&_gv=MQ+hwI^bxE^j<<9ccN;`3
dCI8#0T-K7|3wC9hroY`L?S7TP$`9ORP(6?3rRY9GRFLDeu5ndcv^a^d|tuKF_I8MR98}pQ?yC&R)L+!Cv#}oKMnRgv$^3*k;wL
dIenWrf}EAwVHPUlIjT5?i|WEHNKP1zivoYgv=0$0z|YE11VQsVL>j14PR850Yp!d3BM-0P6RrP(LScpS>$+i!mIXkI;ZSN0(e+
r{T+ShZ`_&eZ;(yz<3^qo~FK!D-PTU(l*K7`nDR915%fW2RK)xGLUbSv^nuu02kPo;^k0WuEPEUwz-eFi*!kD$A4AzSEwUW!_ev
?s;zH6mtFRh6dKF?p%jV-lZl%=nxgn-;Ns;Vf|Lc-*u$~L|noMyZE`%acYH<Z54>HY@6-hmhDZ%<iETVVIjkgDwL=v^oy~w;Wo}
AQd3vgIWCx6SPRz@S@K}FI5U_-m<y*#{iwbu;|^T)CS2wTRj1yr+K*7nkqj0)?!lG7OfSBf2PcZ0kje&0Y+U7|qO|KU`e!$;stB
Xto8zfRy<O1p&)qJI)y|3imNpI&$5q-mO&s^B^QfGd?%xgNV==#LzuT%#c)$3q7nb686K8^S7m7+L?1iYQ?Bd{)l}TS%zk+1Dfo
pEWY59K*M_alzSb=F1SH4|s-Uax_HF4$Jl{8o(g}y8=aMs(4hr_siI!s?9-{S46RfG<3*udf2)ZP!3uL@k_?N+Oo@*;7ygvPbbo
$c|EIip1{@p&fom=pYZJf+qnwOvx%d9nJ9#mB*7jH_iho)hO~*Vm0?c?GQEu?`!dQqAeD;y9^iO%#`beMCaO;C3ssF3J<>@*KE!
9C3pS>s2gyBqC2b<rTBGn!bpu{;sV<HVp^js=t&Sh+cA0oB0-99JoN+GQ1A-wN)kwm!5CD9;xk;+RjVfZwcd|3*&FOnMbMfJayg
htV2Bw-kZeRlbG7POvqOi(JSLSSw`HSG`^;lWbv@+S>|Mfa{4!Bk+VjjpJTBL01b@73cUu2@pu*1uFdJuri0IG3jd_UeeDCkV=r
~d{%UEYqzfCvOio!C%FG}m;Q-F8<fw-@#{N7><&XkF(tW#FxDKd}Oq{su0~>1F|IHce9bi1GMTn9aC$5kV&0t0l;>bZoM|d;lQC
lFaJ)|A03d7sCLTQPtaXwR-aLjY=(th)H+y|HGQ}erer_^pMF5BlpxH)Mq<~(bwPTS3oP0)ITC~&f<!SdstlCB6-wGl#{;)>>HR
a3P)sK_}7nkd`oD3U3+-B}J4W#e$+gW*s@?hV6$A8_-8ji_#TC1X$6ut{9~VZ59@_g9p(<o8jDaZ9_f#HXa*{dwQ)3YHbmG3%v1
r8=R0ZRXUx5_-5Eu7~U4mNhQbkWnS`kg`OaO2vspToO<Rw@i(Dor+85Qx&Q9iLpa<E8wVSKTvTs*r(i(pF=fHT-t(msMARK>=Gv
B8^O^Mq<`Y=;*{u!*BZ)KrtM>8+J09i?u!%m&x!kNnTC^z`}V~Bed5itT#S2Sfwov8dN!=#0_P|j7dnSlIFa!XAEU;};+3Cqjg#
VLfra+toK>$9?Z;W>?w~f#UFEiuROm3uP+g&4xsN1z*z5KyUb&Lp&O(YL9CTYyuUz#<ga==9sf1ERRMH)L{%)sk$2D5s<MJ%Yxv
U#Jy~+1c+Vl^#gG7f3CR~-YhZdC*T6Ak%hOiQ6&rtk;6!P@bO#?7MU5PD-Hi#yRL5m`7XUa8&NX37uKSpL6ZFpqLh90f0^}rh1m
>Wa^)|NV|q*5w^p%gk`T`FPkZ=8LE8dcym$QVv&<&H4{id?kZ*R;kIaK7^8?SQ1Bg3zp}ui=x?zd5#x%nbK3ObrZchcH^mg9`-B
{mwO`6mFa)Zb#tOpy&?}Nue#El{HT@Hh@B5RsU+`b6!45HRmY@rcMYE&YI%|3Jy5RtD8GCoyl<7gNtswS>U?5g~l9NM@4h^n4zN
bPR|M=X~Y$eK54%wX;>&JaBdZIg~Qr}aSW+vfJn!$-quuO#sJHsRoBCa>q|!5hjQQZ8*Dilaufj%RVKXoidra0zs6kRbtl@TQsy
t7u5mt~fVGKoe|?c!4EdSxcVM9vMv<Q>5!Rd6yF3K-JLgpQDvWT|!!16}tTZex&(K^&aKQGSPhL)fxO^ty|14i9gE(O#6z7Xy5G
M;ua@kEBm{Ub?Iwo_Dq~UgfnS=8u+<ss)iNsqZ)*t$EE!rP6b-XY%Md{6trHSkN#S56{*N=9bR*&BDt$gXtY<{(T_<?0w{tv5d{
xr_EGNc%?OSayu<KP{Av}wLu!x<PsGEM2l<)0~Ioi8%V12{Y%;!`&h_WLzlAx@9|d?O-#IDOpIeP;=5=1Vh6{~|IEj!{`Vz4~zZ
Uv-?P9!nip`MY@PA%gYIfwnw<`_(hHhK#%43jG7+%sUP$fyzG)fG0Dn#L0wl3Y1z2<GwLLobw2e>5RMPQT+fW;n~)B4}GChqH93
Bqm<|xOL%G~iE(s#xTT9L^tW#&&VJ|w<yk7+@V!B)5SHP4hzb|h4^^7u2(GBHOw>2^aBmqL!yy=tm#&b17e{C$4w2qF#DpRpIw4
V^+G^444V52Sn(q@5%)g{!FE^ahDKu*V-9jzX%9=fDQ)uP}wuIL1LK@y1%tAJZ<(pblg$jpOT&NZh93(LGUvr<FIc#i;urCoHLL
KDyF72*L5Qp`S3Nynv46FJj0IPM0w`h$n_KySQ90zuufpJyAJoCilnKbT;qEQ)~N7cL(p?S%DMX%#n+PXpGOU7d9<(DIiPo6|bj
qxf|U<#ZuV(lP6F&-e+F8$Xt%{0P!2+28moS^TC<N;Jx;2`dUTOvmv5>3mYX+GRQB-F*L3)Ik4q$zgG!~07(wwpt+Q=-7jSfbg^
sb&oD6%c_8xX1O)lD{UzaFavfyiLe~mxt*K8ydLP=Gt(c;vFmZ_pv5p#;XYGX_bnX0$GSiP@d8)4PMcNhK3eg$mp918pu|A0l+v
BoQFqh)n<tk`z<&BK@ph&IXNtG`UT~V<0Qr^$VwbW3eUgjxQ7J~4z6*a-^HO<=+W>;pHTE?n(ae>r-I@AQh7g!c_B{d%S>f`#En
GDYN(3mpe5o=Eu=fS^kgBf(#krY71iY?)dplCdAcIpoK2kNQ^ko$hmkS535uE-#0hHZTN$dG+Tdz|O^5OX_L^ntRb1UM{h8?x{7
#PK$OUfXL2bCstLk6)Tdy>gu^iNfmcvB90QpE)z_aq?sSC{ED%F&T^Gt`zQAH<n({pfhXkQp{Q&nD8wlT_zmZ*jF<`Bx!#yNt1m
ulGB_b@micgE$kPz=|3%9_Y}7A5UNE9>Tj()%HrxnhCZf0i*ulwG&1He0arW=mwZK`{b&t@6h9r;#s=fO<hpIFeSgH2%^9S0(7g
oxS1AU<noMJ^$pCw8VTUo@7UiqRkLe)MbyvMZ^8B_J(!Kfli226N4a=oo)1HF?n!99#Z`duzKWj(SRc2`H4=Eg%hMZfFDFcGR#h
__J+G21s{p09=K?<D0rN9MlG8o((r>^7UQ5d16PoBBtKT<KQd^w0ka-r=%DdS0El`Uw5-B_At4;f6RZ*7uVo%13a{Q~zKsi(aw0
Gq@<)USYQ_H{E5E!sz=YJi2zVzZ%0q$>Fe0TSVv$(lNH_9LuLsrgXtW+62u^5ASl^bqS4Xv@EW&rqK$=bd=QY3u{*7e1>|W}nWs
$7yLIS0G9OEVO^O{3D2xKf41xsEa-j40C6V{935f^w4NX&ga!&snTR}gbE*N2<fwx_TcNZro#LcTB8skdW$bNB$3cR!4`TS{%`R
R5H2#~tZ0U9BkhgT1sg_;XU%)8#$RPj4k&v6DT-GFmri5pG`W9<GP$;d;1bg6sBku-nh`tjnnnJbWzCpB<fggYAcJ2-Enn2Z|(8
M3`4GPLVR?<lINAn&T7~5^1)<0m>hHCC^cNY)d~uguY8u60Z51@e106semIf93xo#Siay=hHlg>Tn|PtK2x+^3~8!jGJ$Ou%joD
g2a_s<?@5_Q+{c&E&3nmi&$n*#7k4`z<kCvT!UfiF;e&{#nNnF+_~(OPZ1X#u3GkN9&^;X_qN$z3eH{YRW%_=d=CXy-#*D0)srJ
{`hLf2@2YEc4G+gMpc_vUDK?<20z+|wQH_k(*8O6aiMu34SIPbbjm=#u@OmYZ$$l5S)#AnbD8kZ@7<rGdYcbT`cF$I8U7|nc^E?
gRuQq40ZJUGEKQsD3^&Vw_J!wM@QPfv3l))6U_fIP!H641Oe(+jT@ULF8Zgvo;tW^QY&s<E**V%l6`fGqa76=;|isDm}aU_50}J
u>vLk5{50&)dMwk)0*&8W@*JxKvem-?(>rS9Nbr>cc)ZO(_F@sWO2rA0t}CfkIn^#-5K<K=4UH1?>(_=PRQ5Cf5UL2OYUO6kn7&
-d<MsF1_Sg6}1yJ?yZ5~DSyGV?X~V?bVR|Y6zu*>9Kz758R$!M8O3k>fGNbm7F*(H$cB>{Rvb-EDDuw;+9AOMfuSc7QlWwYqC(4
U)4dGx#(WJdN1&YyLl&+4J;4nLlEzV5v0gF|rGRxr8y`Bo7{KUIY1&cX0%Gk5ux9TK^#7${FMP#$zEtRgWemHyHrX!ko20B5jJO
UHs!<FrDxnzpWMn!>u*3}?8c`OH7GdZb6hyv8gGSi5<o_zzE|$El0zyULnuDL2{($yjT(>_w>0p1VU5+s#lhwcQw?Ys8d_Mz&Ae
R9h3E#(ktkh-09>~j0xUMl;S%aOD&{nHd=mImdXh2^PZK0;uCpcS}&Ib1t90S@@34G4D{+Q@8XJ{#&>49X%5!OXiA5-nTD9mp&M
xkwllDPZ8wS{VnRAGK|Q$~iiVwxBZK8C@?jG|ZX4$W^SSmmTcbeMAV3ee@(_0SHI(h%Hn?U(?c;3Uw$v9LHf%z+2q7FkhHWy&w~
9D|S>7~7;)51}V3#KJASM@{u~RA(4d{(7K?7K_(I7;h?nJ<M-~Zp7_+sCYe;qaMVnNAKQrIZNHX2Wx(fA}^D<r+3TKFsA=UpjVY
dwJ|s~`Ue+|62s#v(Q;e{aFyy66<N%--gKK76vT_}dUWHyvA4fkzEba`7BPVFt?1_cZpZ&1NN!21U&O34r14360>WN4x_;%GTHr
L2(c_jh(3m)blik5li}yCN4(n)*2@5tDwJq^_)d$N)uf1bdcogD>FjLi^_Fui^)_#@Vyc9NI3_Qxij4?gjQpDLIrwUvw9+knx_h
E=jxSt7J9CzD3EH&TMdZe~XYCHGF>GFlMRl;>1pgI#q57)!>a6R0z#=#b=VOmu8YiAgN1-Gh|2@C30aj`431Pmhb8nrqCjS)Z*Y
}wq78yL`TYq-uE;>DmfwpMLmo&W=z9j&jIhV$I81aVD&ZVAaV6tc+M##woq2p9I(N?e&|Wv5fT1zJ~LYFC-C3T}Y3{4U~@Xy$3z
4w<}leOq~wX5JJv=j}YL_!Xw!K==eN1aX@rm3jN}wDT@PHi=L;Z3s~zb#Mt13eRohXvqF5Dc`huRP91Y(JqebSG$j$ecS9eO}g*
yH)|ZQ+IUyBKC$zx-fQJu&$IdEBJbL`uj>|xH6H5o$XPkK*l_3R$h%(8wqCQj9FRz7I@Tda-b#~!My}#3rDxEE*HUu&MH*qn#kL
Pv!c<8a>dzAh6J;4Xy)Cj729Y~pHE{#2JWZ4qXWn+6rR7OWWF^cpOljxc%(DX4^0xAnEvuJOq%%)P-tIgdd3*9~=k3XJv2cm`Ce
|aZT@u?lvELHMLE5-V9H;5yK5ZVw<|Rp*zE$3->qg2t<Yc7v*|W+tq(o+x#JGnEGC^L7Olh1UV@O&0O@@)u@~{jcWz7}SU!%Gsp
T9=D<=)xiaWW)V<$1n<a^XO7C!e4;BX{8HuC^GehPQE8q`Ffs7ox_)Rm1TJuE;8uFMge;)I(HxCbf&VogMw=*2_1?flq&5A6I@o
e-g^zWDKQo{?ga)7yPBK%VQ}KCnQVrD}Sr`ho-sx6o?3t7LJj@TW#323bdAzB5<I|8wrD|p=A~9?5Rf@6`3@iF;ZrNxg~;EO7&0
%pmQ6{Fepil=Y&({5mz_Xb_v9NcLV1;8#E&VdT>pnY?<{9mzr-<JyP4ns08BeoZ4@C9H?R(!1l*8vM8S9FfwL_r#2cIr^xRuMEK
xM4dWJzSaYP#BfULkZ24IxvbR#wW-j)>9voGUmreT@<lhH10w@l^4<z&2(<spTVeBZPg7!2No&AI)O~W0Bqow{o?vH8y3HxbEjf
?Ry<Qsm(sR&S-4QrNwgZg$8my~Z}J-qFb+Rmx{*0|0DTi_hWV}vyM$G{23SQv+5&`Bbl;bz55+1ov7m6nR4^kGD*2nq%j1@r9y(
s&{2VIBZNj2jH-0EXWXRo5pDZUM9<Fj#pC?~xQ@JHu&=3$S$OK3txiFud~lY+_snaL9NsFqF3!2e%L4g$QQkfD-{+UVQM9fEW?J
SoacIMSzBcfun=Bd`g?ALn$TRnD`o6A#Es>4~_NxKE$#-0Z<n0U_B0aWW>P96;bgKXj~`W-ih^6pZvg=m}iUwJ8(**AH3fRC%g`
&Xl=;}^@ocwWWMNYL;ShJX0Y(uAOWV&G)@8DwEgsC%$r_*RJd{Ne0fT?zKm(WYBiK=J?F58!s7Fi^k(3jWB=zc=an)_G;0Ebm;f
POVVdAqll+FFdX-GT@ZbuT&JYHNa<z~=A(WU2`Vn7-!ga0HB!*Na@o}VtHV?BuPMWIoH7omb^q<72Q9y)Y2kq9Or1a<Lmk8}3b#
R?pbZ;e!&er~i82<$u*s}LDZx)|(%N(@zvaW}%)Gf4nY3WAwOMS3l=y_DUL_!VZhM?5E$uuOZ(B>t`DZj^9NzY;Jz{=b$4UqO+v
Q$IWOIj;GX2eWjFq5Mxwe>EP55u`-`hSe<hA(vuv=Dg7s#9xGDELBIQdU|GSdD2Zu2{`_$1b042>YcapIY0Z*2^V1;PFJgJm;yn
G$c<1x@pM0IG&1&A=`JjA-==>6cGU$L57Q+g>V>xi$s8Um%!qs#1D8GE6fYT6@lZyGKe%dE_gWa0$01EcAREh`MM50?RvP6Mn$`
bFf7xTF}!GJ?>WoVk40cv(Gp=)iNo;kNq%x7<*^rkjwT5!a4Ea~6k&+#ZXm?SC8KuOZuoz+D6UBf%aViza41Y=5ge-v^WkvOS6K
wt7Uski!Z4OzrHA(lQ`Kz-Z-;lF#ixpttp^7TZ_DZ(hQb%3-fxZaYr%Lvvri|rZqiey5N4fXoQ(lxG%9O<%UZ$;oKsj)vI-X!rs
Mw_VHm^EEevp_Fwm7Lw=kg{{(0H39${MlZnZxzg|+ne+**Kfd^m*F{jCtyE?EnwyuzCCyPYL#<GjLZxPUMl#{<GDTv%9%iwNuS8
hF!U^YUmWw-{+zsRfY<Fd74D7?UxH%m54%jW;0|U0#O_<3$Ivm93Ya;z96pT>u%#*R*(~=@}N^1XgF^c0s+AOlrX74vE5wanScT
E=$P2;kScYK~jW#gSP*6a)Gqoby<MWrola&tT}V!f$`dH`xB9gtU*HpK0Kmk<pj1q0=y(KcXL!{a7&#*^mJ<Fn!g26j%^i){xUC
udO`;HJ+QN}?OLEP9N(t3Tr+?b%#(10pulyCIkVC?33Fw{j@F9;auJ2k68tMPad3?i)9?<9s$tPC2Z~$M;tHK}%}&SoJT+%OCG8
%ecD4ejCDFl&x(t`H0;RQH#OnrR!O+yrHSN$4%D$O!<jZQrGlk1^vmT~hG*7e@$-L1n(9YPqb%BPrSyaTSRlhO&8l=&0<v2i+ou
absae(8Bi`uy2#kdmHxC)F@UK^+GaZk;-w`PrZ9%VR>n)A}pmAv_7&pdA#uqCe>v2{o#+dU-PN2p{wie!5Wm28)hY`>wB?L3n0K
~%EcNGeVx+RgQFZwgK&oR7jVk%qEx5eu_4RDp}aL>dZlDKL?SN-(4=&QS!HSLEpg1_!FmbK7z87&;;qICvZqCk`JXLgTpM3K!Mg
e`$}&j6E;%p=;HIuuU~fdjXDlA&wb(Tk{b^O3udq+1hVm`3m<cBi<%`E4%=Ji(P0XQ;Bn~B~l6G0fn!cjD5IF-|BJ3>*b@Z@@X9
{Gn*CNCDhczY~*!qDgI}6aHvnwcT?uM3k4S$tNa^KycWVuf8cj$1~|iZS9G_|tLk6)8z0668y;gChgC0e`V<Urlrc86ybPcC$TX
>cVKsyu`a~E?bfK(UWKBOS@Gg!T`uKn~NseQj3iyZmjRgb_H>S53u*dL`?g@+gj}=|w;8LgPQ%|{Ot09bgq|utEBe3*3<(V5dm{
kRvuTvne2+?SuX+(yK%Q8>yjfRdEV21ZLNG1qF3xW|Khp0#~@mYF|$Z4d9VAz&$Du?qOO#tG>B#$%RBdagZmPDSESzC`FHQRCR9
evl)#xY^LDsvNQUbgdPRlcHRY8Oo$tI8+9=R=RoYRPrTlft@@ujLGrp`1{#I$Ag5wN?PjMf1&k$Z_iioo5!%l+Qd%L>*^kZQ8lW
G_%YEphTratKTxb*`wu+dS>gMtbCzOm?&vOK_zZ=ywx9B{wM%DP(%WYwbh|kyXa>I<J!kE7if=<T07^>g3OB?JGeHCYW;@#g8Y9
5Ca=6U+8W~^Uxgt@O~)((<0?OK!xNA;hJo(+`Z&$NqO}>pr0NelDh56zx;2k{^PHv3a}|#CvH0uI+l{Zj%W+2Cq2{CUCQ6U^)(1
Z4b)Mwo9tPI+7G6L2CXOv%xYT;2w~OuR9ElTRnRbQx&9aAEvbfE?`0Ty3I6T{qF)hOb-3rLU67F$y1ar=U_m`BC^8P)1wOR5K1g
=1fOf`-q;X*m%jYnJ}_|n;|3h_$RIMdql8k3%T3fH_7^T<OWY?<^eGppCQWrR|R^6|!-GGdH+=C;?X#+0;wS*gbdzs&gCSsF@Fn
pPS@Rf0&=+^Fv1D9JLy5^4dsgc1@ogi-O*p~Xz3gsj4`1Q-AXOT&e0QtG3FH7Uh~Yhtp+AfTa)3s?+@xFWPsDB}_)12timI3v)V
v4RMYRZt~g#vra1eF<F{o!K_rpxha=mOm76Z2Q{cJOY`+y~;KI-FL#S`Z|>CsgduT6EZoHUJ6RbVTq%_KOMH&G0H#+I8=hBF$;z
y(%Rj(A4qu;uJ&{d%40RUm{8j#)q_{NGZrYE9aAP?^jjMk0j7ZN#+B)vdwOYU*rgS|N5;3y9~FRE6UlG}HN*I!ok$(W90&GHJ9^
nT;f^PtCE{e4<wbB=`E+;U1Vd5+c)<d=43*FYV+m?Dd^lNZ<^_hw3(3Q%fq3H_kcTY63cMwPIBmUC1Qhhu7d7qGaPrElnF9IcWr
gveh6mbDV0|%aGz;MHk{-&H4^S1TM}}rqqA=A8jsu~4S~qh5S8f-xE{?yxkNebl8JOp(>&6oCU-_SJ4P2sr$iFi%pO>eEaQPTdz
@bT>78%S}llWm6%1AwE;TP-on$}(faf7m=7P=;>{gG;?C6erdlKU-5G2NY%s#NGUUq&C|ZO7vab%9@?+xnbt*Q49_2EBdu@|B#2
@}&8Jk)9Lu_b4yse}r^Vz?T(uOwy64<NhE7o&V$E0`-a=0p_3TO$H4DjkypqQZ=gBbX(7~yp~^oyOA|F42#ZR_i?#-4cL0InD>L
d)HlDoUh11aV(N2ial^Ux(vqca@9TQ|gXPN}sh9dT{+5;Bb}#kKPq^DWy}iKceM`L+=gmo}>s7b)7Twm<tSI}_rOqGQOG_p7R_w
l=x0cwhFLifTkatJ6$-sERFwlw&Z>P1c1~vpi-w047DY!6#`@tX%E+d$}@aqaLCEwI~B)5yVom1ygxB16=nwGxpcYCSpDXsB2P_
D<fNn8-6h=>8<ZWQl5c_dGq!7yLLd2^*B6{%RpM8|g~@!D#AdqiGdTd+6CYa9~@3zm!)j|uQ304v&fOKU&FURn|P+k2^Z4t-P4p
*_vqik<v^q{M%2Tw!q3idI0qIA-Ha3|tS67VIH3h-1k(Y61X+aTG{C1pX7p5mMkpOdiDx0O7=GRvjI{T+1Vtz?K!hp}k?q-{ZvL
juShN>hE~#0R#@({7~ck_0TlXRG+Vc?Ob>WhVw-lKQOqAj00uH3+&naxV+s8b{Hk1<GEOj-v;y2kL&V<N?~9bJH-Po{*X4fhQ=*
xzvI9m%Q_F@@P(%QDF1ZeK$6s9wHY+5^+7`(Xj9O42n<7+Po4zElj?LqnG?r>;Sm{@kW`Fo%PA)gSt>!}gTKHMmb-D-Jy4Gf<Dd
j_tnly+;5409u^Rbsj228*_`7O}R(-1gIVeuLaPSwaSfIeO*xeu8M2|6Q4^<Yg)gOu>vlNm_apczYj009Q305h9BPbDDBrpyn*M
yx^Pa6Mth5@L@m9($O+VXIA;3$mG512>p`H?s;)8=`Xx5YJ;qs^U4nDm_&dbl30hwI^%1+Kn_@?VGaa6Q}-<5)a?fWf8tlQ6+k<
@InY7S3MbyuMZ$tGI+zzP0vvWMvjz6a0}0<`Sk#8X+b!ppg-*h17v63tX|S2fMsFtR&dgMJvN_shWoq%gQLe+I7sL@6UKEPmM!i
7EeM^ZKi6ZzQT@p0SX#bHJa_VtFoHw2$a!Optc!StiC-4VhYvBv&1!z>y11$8CNr3raP+cdjouw&GPAvs-e(#*cOOqOWHzd?kBs
Qn`C?}Q<cXxEsl(|PTy6a3=VQO$J9C{Mvf{6gdPY=E5mFQ##9hB9JFlS7FLL7npLta9OP{kjTTjG;h5EEh-!}h)<|=qiu$Uuque
Ns(`U~R3UF1g`%zG`Vx)yo)#zqHln_SE7(pRVSOQAVH9S8T@jQz2bp7vq7IF<VQBH)8*~|5xFhUT<K~2j{%ncm|QJ>?rO4P*WfE
k#-p&;)PsClR?Se_?-3qpicK*-6I!oVOzi7Biy^%gcx=n%X@Ra#l0Fz@`EP!U3)8afxIl&IaV;k%FpR2VpX$~PMKaFDl_hzezZ*
?E?D%o`*juK`H4@+^7x^=r+h3oN)M^Wwr!D$V$>%4t{dnnIrD@q>QQRNGMEHd~=#Q^AgaZ{USrNt>x3321#*=yT9>McV^eYD{|-
GI}5T8PHHmAg*xeYv3CBR`Qzp*6N|EdZ>CmgiL7{8EWUO-p*<LmO2g=Yg{Fc)3kB#pGV4`M~U+?b)KiL8>#D%?NTLbk3gn83;;b
`57)!>aLWX@;#!ua+V$~>@njg+4rGtdnYdjp7sO@W>DC0LSX#w!#%}~Q1x2h~C$4=dBNB8}q1;7+u%^g_+9tq6Qmz4<gD$T4H()
Cd2$h*%0i5|<#{v(D6WWYF18T0!kE=ejUptYGmv4n+E3mTK^x>IDp|u?2s7%3S5|u|WoXm7MtvF6n2}g`rz7Rwn!dIo>AXIc1r*
uqusUkS3W0=LthgRi~Z<d8{&?eISpMp~fxFU5c-&A?s#>r)vuZZCCK_wy17mn57crgLk@`Y@9oaf8c(%Ds6preS&l<2C#WBz#%%
MA1klJihBJR$Q95_*vXH>U`2V&o9egGjW1@xeF)g%eVX=BpR;L{GxlU{Y&IDG)+&DSWo+qQYf<pWj>vFL0d6%-<^798+6s`C6vb
nOV%DZd`*@j=OQq$QBTO!k4ja=j#!NFtY_VzdgX_ZrD2%swj~4SZ|J&t_ZEONUSTa=WZq=;~70#Mcg&jXs6yTd@{xvRmKEp&kP=
hS^Y-+j1j6LBiD}|_a2{D7KhqIk-A7-WpNQl&1DTn`c@7Y+7*LgAJg`ST7Bq%fu2=qu}q<!k+f=qICxhp7;#|Hwm^vaq74m&=BO
1|F<cd7BS-;ddX7*N)-M;B%jT`h=Cvz4VDNOB;hXi04Xz#s3pw#<O=XO=<XRb9Xc;hS40Xv9TDyz%skm6TaZqF=UgpM7!q5$~8V
;8Xw4x~F;c`z&)|7{w%DRBMm-A+UY)P|23gv!rO`ui&tq#`jQe_B$Sq9-EnysP-sUfc|;(0lTfevV2na466);;qMds5lo!zlC2H
A1PiQu-%dWzo+lQ$e;QQ(qogDc~A9V~odnD$Jfgji_nK{mZ(|tI=)Vk0tl-hLe60!4Z%Z$DNox@#!o?;W&pJ1NK{Wn9}becXC#H
tC1ni%8d0wL|xfuL}joxQ_!p6S29I17Y=5>HhR#4GvdI(yR`OpMy2^?9jEfQs~S><U!+cf1Z^eI6ahD7nX6%N=cnvQ^3>TaAQ04
C3cX{9Pn^jaRbpB(mU%lbt76M|GA$$)5$^MH(j?xjC3l+dZv2mK^H6nreSxPpK0WY(l%H}5gXdCPGXzfnS>P0UU^sEeF<-_%#|M
Y2(As~b7LT5Lcp!-#kDhqAUM!-d>Odh|*T}--!!Md-G9FxAk<L{Zr?@I`R{3aEKE&k@?Mz#a<v5Nz3}))Vz_BbZPLZ$K1^})ek3
RpGS2)7U@@a$}j~@D?lt-)bf!7-+W*ktA;8Si^X_+s;>f?o2?NXQzK>5I8K({Ms_a*)^I9B15HY|YWsg$LKK|`MOnFdP3Go9hp3
RV8;VHSVA-S^|9#Z^tYUz{`o(UUPWDZ#A4EG*&4TeP*3@hySkDrqHH3hTwPPA(T{={O`WHm+JXLO8CYPqHWuv_~R>!*K>Ob>?At
`i3qf&#YYBteRe&C}_I%3m*<BOIR7RjR$emaDRt!SiWe!d3%^DnBbz3cHyyhsoGiZ6Z_n6i!lzM1zA_eX%F|7!oA&iySvS^(~HB
~*En%K9%fhSF=qBnKeU3S#DyjE9~^4H%*(qjnz%ZTNy(tm#+4@%iw@Y2<IL<Dwc(i`M{F}PFHT#LrQs~DiN51lTE2EYg7wuvo`5
s$%zgPL_FLLGNE}zH_W(?uxQW|^^i4$=W_=+5^ZnI^DZFC{05yYVVK}MG8y;BAPRR)@^D2mVeFDR2S?Mv~ZYi~$yUiQFta$QQl+
;kZQ`-(+`p%6#TnJ}e-eNeKD$lTRhH(^)bGW{WkK)isB7{RT4;@=Jh|^bGde0HY8FH{F&cqF7k$M#I8)>{A=Jqt!&gQbUo8yJ{=
0~@2t{p|Ho+c6Jv^8*Sl9V^zu|Bw#I8WSW#kH$ZA=Fn74a2)zy?OH7GwT_vv_YxzmQU%B&5D<N=5BdyT%>%U`qtd&p86Vrikls!
ul*F`c6Tf9y}GKmb87#JL|lx2t+Y*X;JUqU>NdY}x9tFyRov!fRld}eday{<%qyj2A}$G-dMi*I!%}(5Wg;#Hv`ueQ`O#&vJ~1B
mkfofpRVHa+;2S=ZSE6MACkY4R#8BQv`K>Ai<Vm~+jpwVURJ0!0DlDO0;#NmCily;hvXI4<4NJ0@O0%nCY4%qv%}y)Lo{Oc~eWj
U*CBkTYc}%e*gAgQfoZYSV+bxuIjHKpMtnqAatmkfFUR>MT)P-vagNfV5wNMbErBx4?FhXdpU5H1RXzEKm!dSh3iBDL49JF^mg)
kfE7FIg7aBs_6!b)63Sb>WP)3~@W#5qxQVS0b%YBSNCUP;0ncAM>zxo{p~O&kalQF~Fpuo^BP%*K&|J3ELA3oCIEVT)n+`c}F^F
ej!Ms`66{`70Sy5WN|Vz(^rf1|0HHUU^(|+m}@A1L5OPS%b1RVO+JahK=#8eS8pS5h`>A7s*#xhPG+-O~a8a^JQBP<5QN;XKl{w
I8J>&4qSIzh7H5LTQW46)jLAMgAw4g!VxbBXv`ws`jrA*o>K3osBfv;eh$v7qNEF@c3=@F%&#J<>tk@`R6Lri!9@g8&0r%1?M}Y
Q^+;_OUpx0A{w-h0asijdzSwk>+rD%;!0FIXQ5=$5#&O`tVt$8kV4IF?tT7zp==dAKp*TEM#BjX0I1A^?jF(eH9x={LJW@WUahd
ShuWMYMZKiQNERW-21%AUpT;**Q#!=t`Eou^$2ieAOjF;XsVH|oE0U?n9M*x4mT&w=k>mh)nEb3=r>Y;rA;II_wH`wFh{aS3?Q?
N=)z;%6I_H8|=v9H$RQgG$DZ0X^8xE`*DTP8TwOMT+m>9!r{lAar>=lzy~1(f(ea}tWPOwnx-_Zpl8&Qg?U??vsE9z1JlFGe0Y+
rs8R@0uu!)`Jy>>!Enj&Ip`K!TzAz<DfSKd+DvP{`KOnFJFFq-PQxAu9H2@aLm3=QGL%uBXg^V>l2PuI2L}cmbeJtS8+cWU)QXA
#Nd7dIB|WUeY1L$fV5qOAD5bMYCTfhCAFPX`>i+b-y9rzTqHcLVI&d4;y9#kjf>3C!!9lof>0TeEG92SB;tUeG7~|OSz%u(!y>c
NTL47*k$@ALO&LW}PZMQQNQQR2GAI&k(Y4=NSxRSp@_e-;udMtUT_VA-0?JooeHF}C-`29ztPS9#u0SoZ#<|hRlPcrU@uF#MGfv
w4h&E0$QfpvH9!KWZ2ryH6oG_t+z)W9}f_69v%rx~Wx=e(CIZpSRkU=1Lz@pB+;QRFear~j9tO^2K1~wj`>E9aRunXw06+$3&`L
Q@2XU&sD@1)k#ueJ6$fz)mP)zo|o8ct!8a{BZ`!pwChg8CsT3bMnPzNm<H7%^Wdo)@+myR-8|kjcI>#w*Gf$yb;N4Ovv}h4F4hl
6Gu4<#yLgo91`KS4z4L?J@_-3Mb)j?({!WG6!Nr1-yp@BT5%Nul@|>5%>;)#gx1J+B6Vwx(rU7y-t_MhJgJ>Ucz$eca;y{hkXRN
I%*d^FAnz`Fr@<WO3O)OBIqlhHX&5HzC`zlyIpj%X&liZ30ye+nduK`N13_HSM;m?4SzfPR~M-oFFDX950(0Oo6lLX(s>Lb3rc>
*!U`kp2VH;FOK-D;j_YuL0yC3ybmI}qr3VHZy%LA&0XGg62L^|KI2rBBc<NbZLISwy@wv&1B2M3fDeEcOj7NvK()O@GRo}53uB&
IfFvR|>BI$STK@3h<Wd64Qc0(T25$djd<+IukV8Zy@Y3>HZ=?zG&rf_wJl(?D*!pJL1q?ldPJOgIJyzBnZp_E}`QAT`#LSp$$bO
h7C@OKf?xMZ*aTn4ns2A416$X6x6iCdJdjRk?DFCKy65DXO*Le+Y#ifD~*n;-;2EqM%-?j@CYhZhT^QjIH?5Me<CgGAKlPErYl6
p7Vc4%&QiBHh40BJ39pmB*-k5u7rC0HZim8G|2n5Qm*ekoYEo(;zCN^#GVs@%lnEaw_8G!?lJ+<(YY@f^Jka^-5dzQlCr$Qjg4*
HZRTYp@&<lIM)@64D!5}XB(Qx2Oq>Cr6h~u;N->4u_~M|D}6b<IEI0*kWmJ--hO!y$0$=k0fQF7{(Kom%`WVG131Pri20=r@Pjz
b-R{MePGhJH)_?S+Kb+hmiT+1UUIW+u)S<U^%5&Z4IVcvK^87dm!;yf4hXyZiRzvx6!DI4h5tPM*@AAr{Cb~tTVD{##JswJhwI2
szLEzyW#zCwA4E923tX*_~yo7eP$lXX6`pp+Zyk|$-!}V}I+*<|rmQJbmX5GFoYa23A=i3ddC^R-g!*JramjXqS0HO)_<+l;dKM
-7jzMq4)uosA7cMMMGK%N0xbY%)CcmM~wDU=zqa5wS_`iTGz>x%+I<<r|^ZC0U*&8kZt-iB~<bHbU|#)cA`mZ~nUX+G*>uWFYP^
IT$HztnNsZ63qrJ*8eKOO|GuD>Et5{2Vex-3vfdo>Z>99XMCs%`t*^mia%_z3|j=a0OP&yFKiTFJ?3E7O?Qyl$lj;$2czJ!M$Wr
Z`Xh~<pY8OTI5|Z)$lqFN(WbywKg}rCl;>I*W^dwT(ICS?lEj<Nu^Qls8*X-ILMP~IQ*{lw_UyrBdCIY56kH8Z<!edpv1df(@5?
9F6vQOr4>H3)Pd6mUD(tmNntbZs^4lVvDR2CaG7kd0XFh3#|xni6<d9*nf`^#l%`v7E$;#+aTv6HhiQBKxtxs4Hm~X-ois~D-ZE
x8Vfs6YgS=@9PUlTn>OO)c?>ADA`c9A~;s|A_`y7_MA7aV-CYHLt@)y&3UI#@MJ0^Y0;71ZmQ&2qJnIBi*1yEo4T6+cNz_s=juC
8?BN@AIYeyx=+l`XRyS3TM{)Q)z+OC2AsY-cK*ml(}{b6%cXxT;_xigOmMjSEI^Psq~5qb_P0zBAMf5-6CJZ%SDCge>*GDW0WO-
+V`$iMJ)rw^MH5gfhRwIDw`UU~V89<GO~!`+t0q@B2jnmod1Ygx^5hCOkL+nr!%u7Xz8_;~*S7e2O8deDc8hkZ_$pa>z?BuB<nl
T16bE?G}7EZBUYNeG~6*m%JVXf#5-{GU3O8_FA*tXQE!=W;?@a)P%6`wzKXKQrdb3aA?7)gL_C39Dm4~pEZX;dpsAM<O$>6HKtd
r`P)lxcfa0l$1Uh~{L8nSo~D=LMk-lNFJHgT?%{g49<GO5);P332Oo9xtbiAk`0d+EoZr43vqJl4LOBW8x0AxY-6$G7_U%dw(Kv
+h%6eC{_lcD|jwzpj+o3jJi)G)ga0@Lk&Xoul5rS(e@Kquyq~`Z^%M);sgjag`YdCuO%7+(DcnShZ;LXI*e2f|#)%8_62$=C(p=
jXCjh;r!qj>LY!Wd(miT~f;l_<uI!ccSn{~xb)fU%8^G;W*D+HI0a=8XV>F$n1iPqQ-lw;%n1r*IJH7Qs&*AYihOx#CJ}>R<G4h
fvz#w9kI<_<6zwimco92QA?g21rec8^221VtAMR+c5!RMu%N=_yT3-dfLQbnD?%;6!D}pLjvX?8I7>PFoyS*;;E~&yxIjqr(o&S
j`fwob|h@kT+-7>*icj-_l!<*m@P4?i@!=e7HWv<8ZiR|zmmR|+=oMr_+|OPQ{=)wvNDZMX0Vi-FG>;)>Ro*1aN9Qr4vZAZES&g
Apm4ptow+2X=!?Tel3|5!{KQx!BhyhZobHRj4vSr;fb4JY!<$9sD7AwKl?VA!Ug?NK^3aOIM@7r7#JaKRc^qdgx{?ZFch}^>#Zf
<@+ypZiOkOFg?SQ#3(>Gl&*kw4p3_WwT9R21V2hMTj8>hZ;@4SzE_oe$jcg`E}Ll_EkaoabF+YVCP_LAbZs}w!?{A^-z+i8^Xd@
<VuCr(5zOhLhkTOz-K3lFx#rx%}|lZ&q}xp@7Oi~ldVcmiFa-}yrV#LwhJFtav0zstwqq7R2poMPZ2MrP-1%EK*M&f5}shUI`q{
!PI}xTh!$!U}j0!2pi$Kp7VSM<JNGv_<&MgbU-A-q!1(jyuZLaIg`=h>IPTwRUuQo7!H8?cTbjpc#4&+0-*EbkH@|>^F+g&rgl3
FO1Xw!TtM>u|AQ1nROuv%`J)V9mSTsq5|89piT;seAyzBr-V%g0&K*`rA;ImY7-2BO%Rvn1d}3D(pelxT-Wf5i`&|f?^kjA6yhp
3L;-hcucW|o)t}^#h}mqqw6uwfUrzHAlhMC45IS9!HnK{quJKoU-tE>rw@0ln_xpSOF@C*O9?Vq+%vJPBbP&acH7)1DZy~MAxr$
?|xL_8W@V~=fB00+4L_Ik5^5*CKH?Na#c9!p}s~dMUap-=RZFv!ByItjmgJkIeoVQ$WJN$a_>G|!Cw?E$gP~wC!&*HIgkEey@i+
gb|?#2Be+*h*dcu@`@(rsspVWEr=PeUfeSmJ*bSnzb352=gVhU6=E0E-VNh@1H#I+w7@BN2(xJg2DRLWC%sRQ4}JUg}>4j(2!AF
4OUpiR(u|o^q4jj_7SiRN65tWn}jzySow}5a_^;d`Ogd190D<{bt<sc!S=*&d>vA(1QmxzP;BQ7xU)3`_lDvJG^>++CKSOa=&+_
KY8JTA$nlb4>em$^6}w#GO@rpbl$cc%#!ixlr4#|;~eFp)3;s0FJzPnU+kKv$IJVKa{IY`i>K|4DE!AS+LI*+Y|+w+XY}q&_)qE
n)G*AxjN~o60IC;>lzoo)WjFNGp@iyCle0KnYegdWpy&_$L%ZSv<B;ED<DXaD-b(U=B2pCe5W-L1<wdAaJQ!f;)w0~dd&?CK@s6
VgY*;4jLiUzN3<^pYy^uEzB=kv8iw2C)@!AYrceL7wbFjjXR)JG_l@C7MUJGgC@y~q#$eHCaxe*gML-rs+8ggp1*4-B2by^3Ig|
Xve?w}>G)ayeqv}CWzT5~Sul6TFQ{;7E9IowcW=sstxg50T+Ge{#YHu9;#ms#-RP8dN)zWwOjw8lXm&4iwdxvgCUI}XfXki-USD
n|=6a7D{`!*s%uR~m75Wa5HPl3H?Sxx`xT^;?Pq{-4B3%VdvQ=nqklzheJR57^8v7pPqgq%^2zyXkMBpi-p2de>j(C`1aaX_U!^
RGE%$n`8xK?8KUNr8iDfcR>*k=cz_3R9Nn}7N`YouKn>Gi5^)u+^zP@{h%o8gi}!iC)ECeGh{JNsr`g=$U>Y86=O9^oXu&vtd6r
}-BM4UEGg$BPZ4)H8J%HKh802F?VME*cYAiM#T5k?HCS1RTO9%~#4XQ?@3<9gis?~cklW`f?hd02Ko@a0SkDu55m(o!fm<qW&N*
}vcTNO+$|N+4n=5zCUo?rE)1ck55*^|W*eVy&zzx_sV^S~n$X1q@&T1@<VG9(8lCZeCL`~r)ByNGagruN2WL?c7hH#jSs%8a)xH
#pkQfPr%<jhe9bx?z7CkMTdmx3r_NT_{*SA@r!iL3w)k#y!_1A9h4tL$#Bw#q)vdvsu!fxdjl(Iu~+HM#O9yY2UWJHPupz<qA;F
z(TIIQ8PxvtrlNQ~9i(ez5;_;B;6!%2Z*^C9LCYShL!B;2gpL=YzF#yg}S7BIOtNYq(>f)p2X{!emP8@(ep`CR|qeD8@N_wC&^S
EqqGN>^sm@ao%#h?eOa5%X&8Y?H%`j5a&B*r9|Y8_&v1JSmArf%1aDLY6}XG{bu5`Rbg<#24t#fU#K=iT*d`Fe3#?Jz+<UkZsM$
vVjwP4z@ir61?58hV1=v{3u*!G7cjwPm5XC<Fx-t0FRSSf?lg1=s(KdR5m4#mttb!q3;Zpf)c5)~FFedh)AEhHJi|5_TvExg5J!
=W1FE|nlNp%SIGhABmWk|WU<+R0pv)3Ec~hCnKI6DdYC$;tGT}y<T>Uu8jx&zR3{xv%X5+FC+^LwM4j@^hqqUAZmpLgjQ~NuP$&
xy38wnHWbZOvbC%)DF%edR0o&LT;;DZ(q@kcKqGGoCjdGTi>y+mPNoBTY7o=<*~!`+q`x{h(M;canoTE%e@Vd&2Ca45tJEOM>Jx
axn4?OY~)b{?l2-95eRQRaQzAD?F!mbti(Mt$1pGxz&)ls%QXzRy`smn+X31Uxr=IS*mkztuhRIdQzPusnR}z^~Py`Q-+j9FV`k
foo12C|kjG(n_Qvt@8SS%HxFB=8nGdVU3N$+<6Z3Km;p|&ydjm57(F6Xk2;heAgS<Y{ff&$n`6m4RL;nCp$?DQP_V_3eU=Ht*bo
R(}8h8969uee(S*DOrAc#(Wv-+?>KaEDi)5|WYO<O$Fc5;M;`b!Svb~<fkUbw-0~M4N92cScv2nW7q8Zi^Vb*Bx-KzHw_g>ie=2
KYm-!<w$vIMD6_V=mPWpKF%6G>8S@9&V-REcJ`SJSwd)I4kM9ufEPqoY8J?$Zc!X(Fb=qJY!iOJ8Y&@jS{)RN)+qnpU|h*A!A#*
%})S#F1yz5?8OAT>%A$*9Qoc%(%?3B3949k|n6dpnDp(yXt2w@alU6pA^>c(k*Q&pQXJD2Wm-l+;ynnZ8ab;=`S)m(bN%q-5cTQ
%i$qzOI)-kb#3DZwj6hDT^k`+L8MTPFr17N?iS+Ypv4?`ZUl(s}kSCi+cnYe7NAm@%-}yj!pG!Qd4lTZ@6O6%jM)0!K`0^jak?n
I3yl1agaGD+BgnlGV3>Gs(#1wU%<TqhtEF(TuOzU&7KV0x$QGSwx2nWAg$;*L&*&S!U&t%_c8XVg*=LdWLh<bK9^$lcQJERofn%
SiLK7H#e=t0QBKYsn3|d;E4OZ7R8^Qqb~Ihpm<Kw-DetEDT?IEuOl)lwOzEE?EqJ!V=BVLzcCO2dPYe(Kfa__y&(oK;KbA*St3T
eXxG=9-j3xNV5Q=3<Vb=hY0j10_O*#oaqfAo$LNMFM50`*#O<{ighOOX;70upMplT(QUp*iE3CBxM<lFw~mzTH#Sn+*09~Xv~HN
(rVaUAG4afV1QxyR)+$%)G%{aSVc`|+-jBKNw^-anAGq#)<xVol~$rE@*Mf%BI8m3EwuP(_?q&*pjh^;A(h4>-eI{AML6DF}V2f
iqAYSE2z6E@6oCpupWKy3SLo^W>^Ifz1hQPGEBan-kcaz;1i>@)T8XT)A-qFqwUiGqL$}Y@7VFy2Qa*8E-G!4Y)!6=0P&qU$(Z8
IEBUamlxCY7DAi?=;&o!;xHX_MbXpCRk>3<-gvoaM}%D$HgkG;mqz<ME_b|K=y_vqpZ;SzmFw&`=QwbVE9W?Mj(g{Q<h(DP_qlW
4@XkZ;3F-IvB7eKzVes+cMS&(y%3H1b0R+khoGs$LkSM!!PAOP8&H!rQI1K%UySlA&TIL%$@%@06yh)UJ#6!*TuI;}y4&FOZ@Ml
QDY4`B~`B>j)M{<bVoWRMYz-PZQL~c%?*OqVzg3@tdZU{PXzUQ>EX|H0Jy>O+7UjHU9zv#+=au(AWyClDxG`pV&@vx&pecdCZ<G
bwUB-k0ZmsuQsL0Ukkr_2*hDRag(BkjAV%z-n??6~SkHSZ}CagH*7J>SH8{jTd5{3647EfS<9OgOKB!g5IjF8wtQ8JAzD<xWHop
V-g$Prsf8;to;xb@p)EhxKsvy8Jq?ufWAEioZ_f68Y)+SGWJ^>o5AVuK)3U{=592A?n54U$R96ZeMvHQ05S5CA#BmVPU6)`2%R!
Ef>zDEfx&Qj1y}A90B$P-u`pnHiFn#;<$6W&%>QuX+vNfAtXc|EZ_=MhiH)LE-vGJDi>zcQjhnE3AodQoZ3N$fA`5?09h|R|8c2
nU|>BLso#3p!RR;Pv=VK5e<^<9Q||K!q{O9?ffjs>1BR?E^t?fg9ODx05LY;O7K7~*a0xy2@^U?h@3CPxB6tlW;D+BKMu#VDT^y
#qUbkb#0sB1eI+#y>_e%Z9@d?@ri-G+c#+Y3~?-J?{+DiH(AQT(VE2s*&(c!(`AFyD8W3@Q1#sEi|mB%>13Zw%^;pTv&_Cee{jh
BsALWlYTRV87_AcQ|AimFSia?52FVHIC-;^UURtAZ1U$`Wx*!yot@Q1Q_y#1@bduW|5X;?quAu`F;GxBr*!m*c((<Q*4{?NjOxB
{PLcG}<tHLvr-kyM@R}=Y;NGU%h!5U)+m(aX%VI89nAbP>_6MU)(ovxGHkskm<&OOYDMv$K})6)_rHt{mbj=%xYn2>8{_$2h+;G
IQMKXM*xN5Vh?e3>@U!=l)?oIO|(M`6}Deh#_jSNk+_8|HTl>T-p2n~J@&(pPUHm&O^LxvZ8|7uNrthT1j^KW-4jQX>JgF9y|_o
;TdgL*0hj&Iu+?g@q{3W5UQ2qQ1@=m9_7QixCrT0nEq$k@O+JTB#g`B5XW}NhGtIB6Z4=R;=qH1FxBiR5SJm#h6V|wPPucJ-T!d
{|bjX|ar|QLuBmOz#APccXzAOCj>uJCBPqAP9wLD@Ep9g#jZ_58IzT&4}pE9nz_tDe-iGOR}crU?N`Rn<P9fKV2g#E+z9YN094w
R?xz$rh2$v}JH>|*Ed-^Q`kIam!DxxIs-7;qI0$yT5+L3y7uugA_edE{bttzj^&f&&TE%^?;Cj*ynj&IWDCJfbFa<V=pOmEKM)+
H$V0b_R;bE6cZpBnGIH$R(2AZj{Bg0~bgl*@6j(*}erNlW~y&Wh(oM9B*9OeMJuUie%v$Pv*%e7kf9glqMan+tI?c5o^74S(cu?
{r07C;2c*`MRgpHX4idW-*3@G_4~ZK<_*s-$vY3RVHWb}l+q#wCCI@*rI2wp;Ep)1!7(GQVP=+;@pw2#K^{un<;6^o)D<u`CLn7
N*MZOUU1(g9W3xL=L{tuWEwFJ)pcb&y429==;7d5N7$gj}4Y{mwWSMQOmmOP{^&5H#%<)u~)k}TVi~W(2#3`=Hz`4Dln<#`Nn3Y
l+5l-AqhP`r_M5hIPk3_g;;ZiGexf-cC?=hkkjMn?tkO!%L;KV>L7hS*_@-i4Wl4rLUPyM;yjP@2+JJ@Jw^v5(#JvggBV&QbIX1
RTw{yE%-2LRfreio*~IFq~)TL3w>`qNcU#RU&Km^t=&S56g%X?8M}j0smHr^Nk%82bYol3x_T)djM<01W-vwjlWVV8%0KqQZbWS
onyzgjv+~CV*el1GoqXv)s{+ptXbaQcS&2cR+^`f2^oy%-u%)M)>cJ0{~XfxN?tE_qhLe;|I^y2r)C>a0d)FF5vitp=8NJoFy+{
VnGa;S8@9S1AN-h2Uf;~jk5(}78+F^jH66e61yGSGwm2r$^4>u;@UR(X1qP0iZ7nTYiE5enD6z*<2;h!!L=FAcuN~FAQMNg20bH
7E&Zw5lw2^0!{>0~N+K|kk2hxFN<ca%)G|@ZxCYIr4V}+d4N7DQY0OtpAu6!dCW-6SO1MY?pZ4295_%}5gUJaWJh$eQv`si}duW
S;sgu0KnILcSuJwa<L9kHL+MBSwkZ|qpEI|ST>aPs_6}dmi@LI(IHuW!dn=%mE7%zHGpoFe9wbf(}Xt<@FL;s)jaR7HRh?xMtG8
MS_f$0Tm@lU@I7(Kw+HWx5?fsnz>1_G=(fDK}>stf3o$m7-m24V{L0n=B3`2{`!T*jX_2o!SUHPUdQVO~%R*J#^FobocRpC41ey
oftU)li@&uOCmV<<7L@Pssa1{ao#J>(AXEm(AZDw<dME<Gx8-{a)|&D}INAkH~}-+aHO-DvN=mQ2J`g17TAry<Ia7XmtoHn1j?I
tme%nY{?O|5H@J{t{pG~$&9!ZR;JKY_6ZU@U>0`4iNa2}O9#xtX56)zv#<lV)LFQV)3wg7<JlBOI9nLtqz<_ADTq2d;iL|@TrOd
k7<^IK^gL394P4QMb)2BHg*;st<65>I*<K6YXJ1eAWBSd9zwAf*Ex-TpULSq6AAWi7%bz};f8GB%O$ip1`2n1{HXFGSZnMP^ooB
Mel~usU^_UWY&=l=la^I=q>UzhOR@Fh#*+#2Dl~+6Er#Y@tS$X$-?zs9lugiE5>G07P7>+3Li(G@#A{@RsrxQ43sVouBZAjuh-8
7;Smzx+l<v|$pZiV*|Q}GMw-P&p$u`2i8UXXw`VwPKLt5vICo9nmAM=+I}Sc6q^iM&|~?=%97{*d*YhIS-9*8_uAXZX<;dR~^>R
{Epy#9#Dl{V_a?Pv^V)Tk(G0c0A1!__UtA?LFeQTtg!CZ&Aq7)A_UWmMnoOQfgqJ6yLI(*X?-3v-8yI0&(Lod|w_&xNurADCLH9
TH?qGIWJ3s3`{djG8~@kmqZ@5o=JgFQPv9xjI5TR;HZXszhUjfbrl(P;;@|msr&M8t=s?BeD(A`{^@)ePxGI8<$ci{5~mk&`t?d
OT3xu!X+GO7!X&fXwy5aRDKolvnNthoavhg<ynG5Dz)!!PwwF9@*LyE1lxeYcbk6r5hnpUg8ZOm?oKC~lY2zj1z|9jjhB_|Q!DO
CPdA0FYxNZin@jMz;T;CI0@-`&VN+FqgiOr#xP+MnYSKFIfrL|JBaNJ%?e~C>ADMfR<%xP>yT!gUnp8V$ld0!aM)AILI?%(nJPm
3+-cKG@J&vAj#bSf+2V8)BbPZ_swtbmaocCHF;f4{)bkV~fDm$(pfL5lGG?UI9t!#|h2A-wcItZ?j@o<Uv=O8rU!mySrAQV|E?{
s4maH%osB+N$d%(uQ@fTMSnJ_O=>0ddtQ^CgLtmEf?PF$>r4Xx8>udh6~>D96tHJd_B;<cm14mob8;2T>>S*B?CH+B-OLYb3}(6
-*L85`E6E4-NZk94fkjH>s}9=?_H2vrR7FJ`we{G<1%9<a<b*NF%DpB+=kgUD9=i!1mJDa>n$?V8YRD>nBjGNBLO)-&c=i2I;gh
A8W`($87lMqapXE`(>c|?n%Qfz<VZ#~pMd}2ydk-880EaKUqu|O-a?m0M<9W5fp6}H;m@ckmWO0jq2u7yUTZ2h_VW<HQ3CeSAE3
j~SYFS*PW1ytO#KTyJ6J!=DLCo}pU=m5Y1F?nj_cQ;J{1h*^aHwy^)k!Lg}a^m2R>P;e%ua{w+?=Vuuj4SmM0k^yU~xL`lLw*G#
nbp#M7dfh0|KrT<nB_S+L&&lf%e$zpF^BUn|FxFDs`3yLt+Zg$#$XT3|2}@HczT{nEtzllU2)xvqyL_us?J|9H;sd!!5==W6?&B
Tj#cu)GiS;ef}7uqS~;Ur51{nIALb_)A2PiPR0~j=qf}Hx#??QqY?{U<^~~-nis`RF1e5{#Yh_?`JaBOu)T_z!HuRr=!_<BB<#H
G6NPSUG!3J2U;UlGbd!f0gnm;XIBJIri?^Xx!iED%0il|T@N(hLA`Rvbpuj?iEy8&0Jr}GBB%}Mpumaz5LfUJ4<0X!gDCNY4kX)
=`>@7DRDU@!F2a;Xq#2NEY>0#K<Gt2UAa)2QM2sjf_q>G-djUV1VrtxRu=(7Gc?;R78v3UfEGKQGm;UtFXm&VytDv8Cx({GzZ8|
y-I-L)WPXiqKZf{%}a{*Rv<q@!9!+4qo``V@0srXF8d+)F!<HlpKK;OgJjR=c$!v)rcaX*LK?WuY?q~Cc?Qhw0obtZ8xzH`q6qo
Z03&4okLg^hzHrjg<VpJx$Qwwe!3<ArGF{1lqQBz?FbNa$=(m&(oYmU(%Z$>*BIun4WmxlIX^W0SR=C!)`$`3&XG8yc)!En%cs%
tmMM^1NBahD541aKM%c?apd;8fqu5C)K1liPQlsA!<YVn>knKEtJbgUd?&;!{gM0-0-pH@!v=;k%@dQO_9jv>k!GlMyANd1i^6T
rHMS;mvoVX2G<Ztm}H9VNqN#CQt(?sF~nay(-_}9u;~AG)KbF1lB`RTo`Y~C2F%VjuF=vtS>-Zu^3e_%nP$C2*-s%IdX7QKlhh_
*QN`)PI?fWtI8zwn9Ktvb(iBEnkcsNp!g+*I{anUdm#|CxAZ5Sp+pseY`ipyUFYd+tZQOLy)qj9}T=M7dHd-BrreU)AYB;tHqcB
z8)-Bv*R~2yGJR7?Gb&U&bjwa`9x!gc+qk-7e%g~J4UVJ-p)^=UbG5GqUCxMr6{SaXr$_Z*ara*d4-g&LEz<GVAy)h==Ig@*@&$
(WY+3yiGJuUC`JpVWI_B|a3^j=DQRJ40$gtr;Maeo>j;}kKc0>cTYAcIR}aEffjClZcfJR*tK&KAj0IS>eZ7J0Y(+(pJ9;jSW;{
Lban94!xYI5kJb<@i*&zIHhE;?wh@-@+o^YB3I$9GA8*@VoH{!}CXnFgnY&g@NOTN7xis8I7Pmm$1`3^ou+!UJpmMXGX&-GH|XT
(yoX~coGsyE<uYc50Dax_Pv8YTmYuheYHTcTyns4M;Q-bV$xa?Inz?oEQzEJT*0cE;b_^=Dg8wC4Q(iT34A&}g|xl67xziH<XoY
`lg8=KRhkdCdCKmrEzW&Zvd&3{Q%TW*lgCGL;3A1MahaV+biNG8H^{ZLaCy^#w1i{7`5>1~Yd!L?za%=n@;E^4z;R-zQo?PB3nn
hWs{Dw~6w9RqA$ikuxRJMV|E}oe<YHv#dE0#b)`!+(<H|cuo#Vb$56^`2zI5K_zInqt5B&$IruY2
"""


if __name__ == "__main__":
    try:
        main()
    except Exception:
        details = traceback.format_exc()
        write_crash_log(details)
        try:
            show_message("Free VPN couldn't start:\n\n" + details[-1500:])
        except Exception:
            pass
        raise

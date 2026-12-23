"""GenieACS Lab
============

A local FastAPI dashboard that provisions and runs a standalone GenieACS
(TR-069 / CWMP) server on an Android / Samsung phone entirely over ADB.

Run:
    python server.py
    then open http://localhost:8080/genieacs

The project directory is self contained:
    tools/            portable ADB + cached scripts/binaries (runtime, git-ignored)
    static/tools/genieacs/  GenieACS Lab UI
"""


from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import io
import ipaddress
import json
import logging
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import urllib.error
import uuid
import webbrowser
import zipfile
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

APP_NAME = "GenieACS Lab"
APP_VERSION = "1.3.2"
BIND_HOST = "127.0.0.1"
BIND_PORT = 8080

BASE_DIR = Path(__file__).resolve().parent
TOOLS_DIR = Path(os.environ.get("OOKLA_TOOLS_DIR", BASE_DIR / "tools")).resolve()
PLATFORM_TOOLS_DIR = TOOLS_DIR / "platform-tools"
OOKLA_CACHE_DIR = TOOLS_DIR / "ookla-cache"
SETTINGS_PATH = TOOLS_DIR / "settings.json"
DB_PATH = Path(os.environ.get("OOKLA_DB_PATH", BASE_DIR / "ookla_results.db")).resolve()
STATIC_DIR = BASE_DIR / "static"

DEVICE_BINARY = "/data/local/tmp/speedtest"
DEVICE_CA_BUNDLE = "/data/local/tmp/cacert.pem"
DEVICE_SUPPORT_MARKER = "/data/local/tmp/ookla-android-support"
# Android has no /etc/resolv.conf and the static Ookla build uses Go's own
# resolver. The deployed copy is patched to read this path instead; it must
# stay exactly as long as "/etc/resolv.conf" (16 bytes) for the swap.
DEVICE_RESOLV_CONF = "/sdcard/res.conf"
OOKLA_RESOLV_PATH = b"/etc/resolv.conf"
ANDROID_CA_DIRS = (
    "/apex/com.android.conscrypt/cacerts",
    "/system/etc/security/cacerts",
    "/product/etc/security/cacerts",
)
ANDROID_NAMESERVERS = ("8.8.8.8", "1.1.1.1")
OOKLA_CLI_VERSION = os.environ.get("OOKLA_CLI_VERSION", "1.2.0")
OOKLA_URL_TEMPLATE = (
    "https://install.speedtest.net/app/cli/"
    "ookla-speedtest-{version}-linux-{arch}.tgz"
)
PLATFORM_TOOLS_URLS = {
    "windows": "https://dl.google.com/android/repository/platform-tools-latest-windows.zip",
    "linux": "https://dl.google.com/android/repository/platform-tools-latest-linux.zip",
    "darwin": "https://dl.google.com/android/repository/platform-tools-latest-darwin.zip",
}
IS_WINDOWS = os.name == "nt"
ADB_BINARY_NAME = "adb.exe" if IS_WINDOWS else "adb"

logger = logging.getLogger("ookla-adb")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
    logger.addHandler(_handler)

LOG_BUFFER: deque[dict[str, str]] = deque(maxlen=400)
SETTINGS_LOCK = threading.RLock()
ACTIVE_PROCS: dict[str, asyncio.subprocess.Process] = {}
START_LOCK = asyncio.Lock()


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            return None
        return result
    except (TypeError, ValueError):
        return None


def _round(value: Any, digits: int = 2) -> float | None:
    number = _safe_float(value)
    return round(number, digits) if number is not None else None


def _subprocess_flags() -> dict[str, Any]:
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _decode(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    return data.decode("utf-8", errors="replace")


def _trim(text: str, limit: int = 1200) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + " ..."


class AdbError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Host / ADB provisioning
# ---------------------------------------------------------------------------


def host_os_key() -> str:
    system = platform.system().strip().lower()
    if system == "windows":
        return "windows"
    if system == "linux":
        return "linux"
    if system == "darwin":
        return "darwin"
    return system or "unknown"


def host_arch() -> str:
    machine = (platform.machine() or "").strip().lower()
    aliases = {
        "amd64": "x86_64",
        "x64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "arm64",
        "aarch64": "arm64",
        "i386": "x86",
        "i686": "x86",
    }
    return aliases.get(machine, machine or "unknown")


def platform_tools_url() -> str | None:
    return PLATFORM_TOOLS_URLS.get(host_os_key())


def portable_adb_path() -> Path:
    return PLATFORM_TOOLS_DIR / ADB_BINARY_NAME


def _is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and (IS_WINDOWS or os.access(path, os.X_OK))
    except OSError:
        return False


def load_settings() -> dict[str, str]:
    with SETTINGS_LOCK:
        if not SETTINGS_PATH.exists():
            return {"adb_path": "", "stun_public_ip": ""}
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {"adb_path": "", "stun_public_ip": ""}
            return {
                "adb_path": str(data.get("adb_path") or ""),
                "stun_public_ip": str(data.get("stun_public_ip") or ""),
            }
        except (OSError, json.JSONDecodeError):
            logger.warning("Could not read settings from %s", SETTINGS_PATH)
            return {"adb_path": "", "stun_public_ip": ""}


def save_settings(values: dict[str, str]) -> dict[str, str]:
    with SETTINGS_LOCK:
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        current = load_settings()
        current.update({key: str(value or "") for key, value in values.items()})
        temporary = SETTINGS_PATH.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, SETTINGS_PATH)
        return current


def _stun_public_ip() -> str:
    """Optional public/WAN IP advertised to CPEs for STUN.

    Empty means "use the phone's LAN IP", which keeps the existing behaviour for
    lab setups where the phone and CPEs share one Wi-Fi network.
    """
    return (load_settings().get("stun_public_ip") or "").strip()


def _candidate_custom_adb() -> tuple[Path | None, list[str]]:
    notes: list[str] = []
    values = [("settings", load_settings().get("adb_path", "")), ("environment", os.environ.get("ADB_PATH", ""))]
    for source, raw in values:
        raw = (raw or "").strip().strip('"').strip("'")
        if not raw:
            continue
        expanded = os.path.expandvars(os.path.expanduser(raw))
        candidate = Path(expanded)
        if candidate.is_file() and (IS_WINDOWS or os.access(candidate, os.X_OK)):
            return candidate.resolve(), notes
        if not candidate.is_absolute() and (found := shutil.which(expanded)):
            return Path(found).resolve(), notes
        notes.append(f"Ignored invalid ADB_PATH from {source}: {raw}")
    return None, notes


def resolve_adb() -> dict[str, Any]:
    """Resolution order: portable -> saved/env override -> system PATH."""
    portable = portable_adb_path()
    if _is_executable_file(portable):
        return {"path": portable.resolve(), "source": "portable", "notes": []}

    custom, notes = _candidate_custom_adb()
    if custom is not None:
        return {"path": custom, "source": "custom", "notes": notes}

    system = shutil.which("adb")
    if system:
        return {"path": Path(system).resolve(), "source": "system", "notes": notes}

    return {"path": None, "source": None, "notes": notes}


def _adb_version_of(path: Path) -> tuple[str | None, str | None]:
    try:
        proc = subprocess.run(
            [str(path), "version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            **_subprocess_flags(),
        )
        output = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            return None, _trim(output or f"adb exited with {proc.returncode}")
        first = next((line.strip() for line in output.splitlines() if line.strip()), "")
        return first or "adb responded", None
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)


def load_settings() -> dict[str, str]:
    with SETTINGS_LOCK:
        if not SETTINGS_PATH.exists():
            return {"adb_path": "", "stun_public_ip": ""}
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {"adb_path": "", "stun_public_ip": ""}
            return {
                "adb_path": str(data.get("adb_path") or ""),
                "stun_public_ip": str(data.get("stun_public_ip") or ""),
            }
        except (OSError, json.JSONDecodeError):
            logger.warning("Could not read settings from %s", SETTINGS_PATH)
            return {"adb_path": "", "stun_public_ip": ""}


def save_settings(values: dict[str, str]) -> dict[str, str]:
    with SETTINGS_LOCK:
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        current = load_settings()
        current.update({key: str(value or "") for key, value in values.items()})
        temporary = SETTINGS_PATH.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, SETTINGS_PATH)
        return current


def _stun_public_ip() -> str:
    """Optional public/WAN IP advertised to CPEs for STUN.

    Empty means "use the phone's LAN IP", which keeps the existing behaviour for
    lab setups where the phone and CPEs share one Wi-Fi network.
    """
    return (load_settings().get("stun_public_ip") or "").strip()


DEVICE_RE = re.compile(r"^[A-Za-z0-9._:\-]+$")
MAC_RE = re.compile(r"^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")
ADDR_RE = re.compile(r"^[\w.\-]+:\d+$")


def _need_device(device_id: str) -> str:
    device_id = str(device_id or "").strip()
    if not device_id or not DEVICE_RE.match(device_id):
        raise HTTPException(status_code=400, detail="Invalid or missing device id")
    return device_id


def _parse_scan_results(text: str) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for raw_line in (text or "").split("\n"):
        line = raw_line.strip()
        m = re.match(r"^([0-9a-fA-F:]{17})\s+(\d+)\s+(-?\d+)(?:\([^)]*\))?\s+[\d.]+\s*(.*)$", line)
        if not m:
            continue
        bssid = m.group(1).lower()
        freq = int(m.group(2))
        rssi = int(m.group(3))
        rest = m.group(4).strip()
        ssid = rest.split("[", 1)[0].strip() if "[" in rest else rest
        if freq >= 5925:
            band = "6GHz"
        elif freq >= 3000:
            band = "5GHz"
        else:
            band = "2.4GHz"
        nodes.append({"bssid": bssid, "frequency": freq, "band": band, "rssi": rssi, "ssid": ssid})
    return nodes


def _adb_text(args: list[str], timeout: int = 30) -> dict[str, Any]:
    proc = run_adb(args, timeout=timeout, check=False)
    return {
        "command": "adb " + " ".join(str(a) for a in args),
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
        "code": proc.returncode,
    }


def _adb_text_device(serial: str, shell_args: list[str], timeout: int = 30) -> dict[str, Any]:
    return _adb_text(["-s", serial, "shell", *shell_args], timeout=timeout)


class WifiPairRequest(BaseModel):
    address: str = Field(..., min_length=1)
    code: str = Field(..., min_length=1)


class WifiConnectWirelessRequest(BaseModel):
    address: str = Field(..., min_length=1)


class WifiDeviceRequest(BaseModel):
    deviceId: str = Field("", min_length=0)


class WifiConnectRequest(BaseModel):
    deviceId: str = ""
    ssid: str = ""
    bssid: str = ""
    security: str = ""
    password: str = ""


# ---------------------------------------------------------------------------
# ADB commands and devices
# ---------------------------------------------------------------------------


def run_adb(
    args: Iterable[str],
    serial: str | None = None,
    timeout: int = 30,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    resolved = resolve_adb()
    adb_path = resolved["path"]
    if not adb_path:
        raise AdbError("ADB is unavailable. Download portable ADB or install platform-tools.")
    command = [str(adb_path)]
    if serial:
        command.extend(["-s", serial])
    command.extend(str(arg) for arg in args)
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **_subprocess_flags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise AdbError(f"ADB command timed out after {timeout}s: {' '.join(args)}") from exc
    except OSError as exc:
        raise AdbError(f"Could not run ADB: {exc}") from exc
    if check and proc.returncode != 0:
        raise AdbError(_trim(proc.stderr or proc.stdout or f"ADB exited with {proc.returncode}"))
    return proc


def adb_shell(serial: str, command: str, timeout: int = 30, check: bool = False) -> subprocess.CompletedProcess[str]:
    return run_adb(["shell", command], serial=serial, timeout=timeout, check=check)





app = FastAPI(title=APP_NAME, version=APP_VERSION)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ---------------------------------------------------------------------------
# GenieACS Lab Backend APIs
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# GenieACS Lab Backend APIs
# ---------------------------------------------------------------------------

GENIEACS_DIR = "/data/local/tmp/adb_toolbox_genieacs"

INSTALL_GENIEACS_SH = r"""#!/data/data/com.termux/files/usr/bin/bash
export PATH=$PREFIX/bin:$PATH
# Termux cannot write /data/local/tmp on many Samsung builds (SELinux), so
# write to Termux HOME; the WebGUI reads it through `run-as com.termux`.
LOG_DIR="$HOME/.adb_toolbox_genieacs"
LOG="$LOG_DIR/install.log"
mkdir -p "$LOG_DIR" 2>/dev/null || true
touch "$LOG" 2>/dev/null || true
chmod 666 "$LOG" 2>/dev/null || true
echo "=== GenieACS Installation Started at $(date) ===" >> "$LOG" 2>/dev/null || true
# Capture to log; also mirror to terminal when running interactively.
if command -v tee >/dev/null 2>&1; then
  exec > >(tee -a "$LOG") 2>&1
else
  exec >> "$LOG" 2>&1
fi
set -u
echo "=== GenieACS Script Execution Initialized ==="
echo "Log file: $LOG"
echo "Device: $(uname -a 2>/dev/null || echo unknown)"

# --- Install-time flags (set by the Python side via string replacement) ---
INSTALL_STUN="__INSTALL_STUN__"
STUN_LISTEN_IP="__STUN_LISTEN_IP__"

# --- Snapshot original state so Revert can remove exactly what this installer added ---
STATE_DIR="$HOME/.adb_toolbox_genieacs/state"
mkdir -p "$STATE_DIR" 2>/dev/null || true
echo '1' > "$STATE_DIR/install_marker" 2>/dev/null || true
if [ ! -s "$STATE_DIR/termux_packages_before.txt" ]; then
  dpkg-query -W -f='${Package}\n' 2>/dev/null | sort -u > "$STATE_DIR/termux_packages_before.txt" || true
  echo "Recorded original Termux package list: $STATE_DIR/termux_packages_before.txt"
fi

# Kill any stale dpkg/apt processes holding the lock before updating/installing
pkill -9 apt apt-get dpkg dpkg-deb 2>/dev/null || true
rm -f /data/data/com.termux/files/usr/var/lib/dpkg/lock* /data/data/com.termux/files/usr/var/lib/apt/lists/lock 2>/dev/null || true
dpkg --configure -a || true
pkg update -y && pkg install -y -o Dpkg::Options::="--force-confnew" proot-distro curl wget git proot nodejs-lts ca-certificates openssl-tool
dpkg-query -W -f='${Package}\n' 2>/dev/null | sort -u > "$STATE_DIR/termux_packages_after.txt" || true
if [ -s "$STATE_DIR/termux_packages_before.txt" ]; then
  comm -13 "$STATE_DIR/termux_packages_before.txt" "$STATE_DIR/termux_packages_after.txt" > "$STATE_DIR/termux_packages_added.txt" 2>/dev/null || true
fi

# Setup Ubuntu ARM64 container if not installed
# proot-distro v5 stores containers at containers/<name>/rootfs and prints bare
# names with `list --quiet`; v4 used installed-rootfs/<name>. Support both.
PD_RUNTIME="${PREFIX:-/data/data/com.termux/files/usr}/var/lib/proot-distro"
has_ubuntu_container() {
  if proot-distro list --quiet 2>/dev/null | grep -qx "ubuntu"; then return 0; fi
  if [ -d "$PD_RUNTIME/containers/ubuntu/rootfs" ]; then return 0; fi
  if [ -d "$PD_RUNTIME/installed-rootfs/ubuntu" ]; then return 0; fi
  return 1
}
if ! has_ubuntu_container; then
  echo "Installing Ubuntu ARM64 via proot-distro..."
  proot-distro install ubuntu
fi

echo "Configuring environment inside Ubuntu PRoot..."
if proot-distro login ubuntu -- bash -lc '
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y curl wget gnupg git build-essential python3 ca-certificates lsb-release procps iproute2

# Install Node.js 20 LTS if needed
if ! command -v node >/dev/null 2>&1 || [[ "$(node -v 2>/dev/null || true)" != v20* ]]; then
  echo "Installing Node.js 20 LTS..."
  curl -fsSL https://deb.nodesource.com/setup_20.x | bash -
  apt-get install -y nodejs
fi

# Install MongoDB (ARM64) if needed
if ! command -v mongod >/dev/null 2>&1; then
  echo "Installing MongoDB (ARM64)..."
  # Strategy 1: distro package names (varies by Ubuntu release)
  apt-get install -y mongodb-server mongodb || apt-get install -y mongodb || true

  # Strategy 2: official MongoDB repo (try jammy ARM64 as compatible fallback for newer releases)
  if ! command -v mongod >/dev/null 2>&1; then
    echo "Trying official MongoDB apt repository (jammy/7.0 arm64 fallback)..."
    install -d -m 0755 /etc/apt/keyrings || true
    curl -fsSL https://www.mongodb.org/static/pgp/server-7.0.asc | gpg --dearmor -o /etc/apt/keyrings/mongodb-server-7.0.gpg || true
    echo "deb [ arch=arm64 signed-by=/etc/apt/keyrings/mongodb-server-7.0.gpg ] https://repo.mongodb.org/apt/ubuntu jammy/mongodb-org/7.0 multiverse" > /etc/apt/sources.list.d/mongodb-org-7.0.list
    apt-get update || true
    apt-get install -y mongodb-org || true
  fi

  # Strategy 3: official tarball fallback (ARM64 Ubuntu 22.04 build)
  if ! command -v mongod >/dev/null 2>&1; then
    echo "Trying MongoDB tarball fallback..."
    MONGO_VER="7.0.14"
    MONGO_TGZ="mongodb-linux-aarch64-ubuntu2204-${MONGO_VER}.tgz"
    MONGO_URL="https://fastdl.mongodb.org/linux/${MONGO_TGZ}"
    cd /tmp
    rm -rf "mongodb-linux-aarch64-ubuntu2204-${MONGO_VER}" "$MONGO_TGZ" || true
    if curl -fL --retry 3 --retry-delay 2 -o "$MONGO_TGZ" "$MONGO_URL"; then
      tar -xzf "$MONGO_TGZ"
      install -m 0755 "mongodb-linux-aarch64-ubuntu2204-${MONGO_VER}/bin/"* /usr/local/bin/
    else
      echo "ERROR: Failed to download MongoDB tarball from $MONGO_URL"
    fi
  fi
fi

if ! command -v mongod >/dev/null 2>&1; then
  echo "ERROR: mongod is not installed. GenieACS requires MongoDB."
  echo "Please install an ARM64-compatible MongoDB in this Ubuntu proot and rerun."
  exit 20
fi
if ! mongod --version >/dev/null 2>&1; then
  echo "ERROR: mongod exists but cannot run (missing shared libraries?)."
  ldd "$(command -v mongod)" 2>/dev/null | grep "not found" || true
  exit 21
fi

mkdir -p /data/db /var/log/genieacs /opt/genieacs/config
echo "mongod installed: $(command -v mongod) ($(mongod --version | head -n1))"

# Install GenieACS globally
echo "Installing GenieACS..."
npm install -g genieacs

# GenieACS native STUN (GENIEACS_STUN_PORT=3478) is configured in genieacs.env
# and started via --stun-port CLI flags in start.sh. No external Python
# STUN server is deployed, so UDP 3478 is free for genieacs-cwmp.

cat << "EOF" > /opt/genieacs/genieacs.env
GENIEACS_CWMP_IP=0.0.0.0
GENIEACS_CWMP_PORT=7547
GENIEACS_NBI_IP=0.0.0.0
GENIEACS_NBI_PORT=7557
GENIEACS_FS_IP=0.0.0.0
GENIEACS_FS_PORT=7567
GENIEACS_UI_IP=0.0.0.0
GENIEACS_UI_PORT=3000
GENIEACS_UI_JWT_SECRET=adb_toolbox_secure_jwt_secret_2026
MONGODB_URI=mongodb://127.0.0.1:27017/genieacs
# Native STUN (TR-069/TR-111) — GenieACS cwmp binds UDP directly so CPEs can
# reach it on 3478/UDP. This replaces the external Python stun_server.py.
GENIEACS_STUN_PORT=3478
GENIEACS_STUN_INTERFACE=0.0.0.0
EOF

cat << "EOF" > /opt/genieacs/start.sh
#!/bin/bash
set -eu

if [ -f /opt/genieacs/genieacs.env ]; then
  set -a
  # shellcheck disable=SC1091
  . /opt/genieacs/genieacs.env
  set +a
fi

mkdir -p /data/db /var/log/genieacs

if ! command -v mongod >/dev/null 2>&1; then
  echo "ERROR: mongod not found. Install MongoDB first." >&2
  exit 10
fi

start_mongo() {
  if pgrep -x mongod >/dev/null 2>&1; then
    echo "mongod already running"
    return 0
  fi
  echo "Starting mongod..."
  mongod --dbpath /data/db --bind_ip 127.0.0.1 --port 27017 --logpath /var/log/mongodb.log --fork
}

wait_mongo() {
  for i in $(seq 1 30); do
    if command -v mongosh >/dev/null 2>&1; then
      mongosh --quiet --host 127.0.0.1 --port 27017 --eval "db.runCommand({ping:1}).ok" >/dev/null 2>&1 && return 0
    elif command -v mongo >/dev/null 2>&1; then
      mongo --quiet --host 127.0.0.1 --port 27017 --eval "db.runCommand({ping:1}).ok" >/dev/null 2>&1 && return 0
    else
      (echo > /dev/tcp/127.0.0.1/27017) >/dev/null 2>&1 && return 0
    fi
    sleep 1
  done
  return 1
}

start_mongo
if ! wait_mongo; then
  echo "ERROR: MongoDB did not become ready on 127.0.0.1:27017" >&2
  tail -n 60 /var/log/mongodb.log >&2 2>/dev/null || true
  exit 11
fi
echo "MongoDB is ready on 127.0.0.1:27017"

for svc in cwmp nbi fs ui; do
  if ! command -v "genieacs-$svc" >/dev/null 2>&1; then
    echo "ERROR: genieacs-$svc not found in PATH" >&2
    exit 12
  fi
  pkill -f "genieacs-$svc" >/dev/null 2>&1 || true
  if [ "$svc" = "cwmp" ]; then
    # GenieACS native STUN: listen on UDP 3478 so CPEs can reach it directly.
    # CLI flags take precedence over env vars for genieacs-cwmp 1.2.16.
    nohup "genieacs-cwmp" --stun-port 3478 --stun-interface 0.0.0.0 > "/var/log/genieacs/cwmp.log" 2>&1 &
  else
    nohup "genieacs-$svc" > "/var/log/genieacs/$svc.log" 2>&1 &
  fi
  started=0
  for i in $(seq 1 10); do
    if pgrep -f "genieacs-$svc" >/dev/null 2>&1; then
      started=1
      break
    fi
    sleep 1
  done
  if [ "$started" != "1" ]; then
    echo "ERROR: genieacs-$svc failed to start" >&2
    tail -n 80 "/var/log/genieacs/$svc.log" >&2 2>/dev/null || true
    exit 13
  fi
  echo "genieacs-$svc: started"
done

echo "GenieACS services started successfully."
EOF
chmod +x /opt/genieacs/start.sh

cat << "EOF" > /opt/genieacs/stop.sh
#!/bin/bash
set -u
pkill -f "genieacs-" >/dev/null 2>&1 || true
pkill -x mongod >/dev/null 2>&1 || true
echo "GenieACS services stopped."
EOF
chmod +x /opt/genieacs/stop.sh

echo "=== GenieACS install completed (MongoDB + GenieACS present) ==="
'; then
  echo "=== Ubuntu/GenieACS install/config completed ==="
else
  rc=$?
  echo "ERROR: Ubuntu/GenieACS install/config failed (exit $rc). See logs above." >&2
  echo "=== Done (with errors) ==="
  exit "$rc"
fi

echo "=== Starting GenieACS services (persistent session) ==="
KEEPER_PID_FILE="$LOG_DIR/genieacs-session.pid"
if [ -f "$KEEPER_PID_FILE" ]; then
  old_pid=$(cat "$KEEPER_PID_FILE" 2>/dev/null || true)
  [ -n "$old_pid" ] && kill "$old_pid" 2>/dev/null || true
  rm -f "$KEEPER_PID_FILE" 2>/dev/null || true
fi
# Stop services left behind by a previous non-persistent login.
proot-distro login ubuntu -- bash -lc 'if [ -x /opt/genieacs/stop.sh ]; then /opt/genieacs/stop.sh; fi' >/dev/null 2>&1 || true
termux-wake-lock >/dev/null 2>&1 || true
# Keep the proot session alive so Android does not tear down mongod/genieacs
# when the install login exits.
if command -v nohup >/dev/null 2>&1; then
  nohup proot-distro login ubuntu -- bash -lc '/opt/genieacs/start.sh && exec sleep 2147483647' >> "$LOG_DIR/genieacs-session.log" 2>&1 &
else
  proot-distro login ubuntu -- bash -lc '/opt/genieacs/start.sh && exec sleep 2147483647' >> "$LOG_DIR/genieacs-session.log" 2>&1 &
fi
echo $! > "$KEEPER_PID_FILE"
wait_port() {
  for i in $(seq 1 20); do
    (echo > /dev/tcp/127.0.0.1/$1) >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}
if wait_port 27017 && wait_port 7547; then
  echo "=== GenieACS services started successfully (keeper PID $(cat "$KEEPER_PID_FILE" 2>/dev/null)) ==="
  echo "=== Done ==="
  exit 0
else
  echo "WARN: GenieACS ports did not become ready; run Health Check for details." >&2
  echo "=== Done ==="
  exit 0
fi
"""

CONTROL_GENIEACS_SH = r"""#!/data/data/com.termux/files/usr/bin/bash
export PATH=$PREFIX/bin:$PATH
ACTION="$1"
# Termux cannot write /data/local/tmp on many Samsung builds (SELinux), so
# write to Termux HOME; the WebGUI reads it through `run-as com.termux`.
LOG_DIR="$HOME/.adb_toolbox_genieacs"
LOG="$LOG_DIR/runtime.log"
mkdir -p "$LOG_DIR" 2>/dev/null || true
touch "$LOG" 2>/dev/null || true
chmod 666 "$LOG" 2>/dev/null || true
echo "=== GenieACS Control Action: $ACTION at $(date) ===" >> "$LOG" 2>/dev/null || true
if command -v tee >/dev/null 2>&1; then
  exec > >(tee -a "$LOG") 2>&1
else
  exec >> "$LOG" 2>&1
fi
echo "Log file: $LOG"
echo "=== GenieACS Control Action: $ACTION ==="
echo "Device: $(uname -a 2>/dev/null || echo unknown)"

termux-wake-lock || true

KEEPER_PID_FILE="$LOG_DIR/genieacs-session.pid"

stop_keeper() {
  if [ -f "$KEEPER_PID_FILE" ]; then
    pid=$(cat "$KEEPER_PID_FILE" 2>/dev/null || true)
    if [ -n "$pid" ]; then
      kill "$pid" 2>/dev/null || true
      sleep 1
      kill -9 "$pid" 2>/dev/null || true
    fi
    rm -f "$KEEPER_PID_FILE" 2>/dev/null || true
  fi
}

stop_services() {
  proot-distro login ubuntu -- bash -lc 'if [ -x /opt/genieacs/stop.sh ]; then /opt/genieacs/stop.sh; else pkill -f "genieacs-" >/dev/null 2>&1 || true; pkill -x mongod >/dev/null 2>&1 || true; fi' 2>/dev/null || true
}

start_keeper() {
  stop_keeper
  stop_services
  termux-wake-lock >/dev/null 2>&1 || true
  if command -v nohup >/dev/null 2>&1; then
    nohup proot-distro login ubuntu -- bash -lc '/opt/genieacs/start.sh && exec sleep 2147483647' >> "$LOG_DIR/genieacs-session.log" 2>&1 &
  else
    proot-distro login ubuntu -- bash -lc '/opt/genieacs/start.sh && exec sleep 2147483647' >> "$LOG_DIR/genieacs-session.log" 2>&1 &
  fi
  echo $! > "$KEEPER_PID_FILE"
}

wait_port() {
  for i in $(seq 1 20); do
    (echo > /dev/tcp/127.0.0.1/$1) >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}

# UDP port check (for STUN) - use /proc/net/udp which is always available
wait_udp_port() {
  local port=$1
  local port_hex=$(printf "%04X" "$port")
  for i in $(seq 1 10); do
    if grep -q ":$port_hex " /proc/net/udp 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}

# STUN-only control actions (Termux-based Python STUN server)
stun_install() {
  # GenieACS native STUN: STUN is handled by genieacs-cwmp (started via
  # start.sh with --stun-port 3478 --stun-interface 0.0.0.0 and
  # GENIEACS_STUN_PORT/GENIEACS_STUN_INTERFACE in genieacs.env). No external
  # Python stun_server.py is deployed, so UDP 3478 is free for GenieACS.
  TERMUX_HOME="/data/data/com.termux/files/home"
  echo "GenieACS native STUN configured on UDP 3478 (GENIEACS_STUN_PORT=3478)"
  if [ -f "$TERMUX_HOME/stun_server.py" ]; then
    echo "WARN: stale stun_server.py found; removing so UDP 3478 is free for GenieACS"
    rm -f "$TERMUX_HOME/stun_server.py"
  fi
  # Verify genieacs-cwmp is running
  if ! pgrep -f "genieacs-cwmp" >/dev/null 2>&1; then
    echo "ERROR: genieacs-cwmp not running (STUN handled by cwmp)" >&2
    exit 1
  fi
  echo "$$" > "$LOG_DIR/stun.pid"
  echo "GenieACS native STUN active"
  exit 0
}

stun_start() {
  # GenieACS native STUN: cwmp handles STUN via env vars and CLI flags.
  TERMUX_HOME="/data/data/com.termux/files/home"
  if [ -f "$TERMUX_HOME/stun_server.py" ]; then
    echo "WARN: stale stun_server.py found; removing so UDP 3478 is free for GenieACS"
    rm -f "$TERMUX_HOME/stun_server.py"
  fi
  if ! pgrep -f "genieacs-cwmp" >/dev/null 2>&1; then
    echo "ERROR: genieacs-cwmp not running (STUN handled by cwmp)" >&2
    return 1
  fi
  echo "$$" > "$LOG_DIR/stun.pid"
  echo "GenieACS native STUN active"
  return 0
}

stun_stop() {
  # GenieACS native STUN: cwmp handles STUN; nothing to stop separately.
  rm -f "$LOG_DIR/stun.pid"
  echo "GenieACS native STUN (cwmp) unchanged"
  return 0
}

set +e
case "$ACTION" in
  start|restart)
    echo "[proot] starting persistent session..."
    start_keeper
    if wait_port 27017 && wait_port 7547; then
      echo "[proot] services are listening (keeper PID $(cat "$KEEPER_PID_FILE" 2>/dev/null))"
      rc=0
    else
      echo "ERROR: GenieACS ports did not become ready" >&2
      rc=1
    fi
    ;;
  stop)
    echo "[proot] stopping..."
    stop_services
    stop_keeper
    echo "[proot] services stopped"
    rc=0
    ;;
  stun-start)
    echo "[proot] starting turnserver (STUN)..."
    if stun_start; then
      echo "STUN server started"
      rc=0
    else
      echo "ERROR: STUN server failed to start" >&2
      rc=1
    fi
    ;;
  stun-stop)
    echo "[proot] stopping turnserver (STUN)..."
    if stun_stop; then
      echo "STUN server stopped"
      rc=0
    else
      echo "ERROR: STUN server failed to stop" >&2
      rc=1
    fi
    ;;
  stun-restart)
    echo "[proot] restarting turnserver (STUN)..."
    stun_stop
    if stun_start; then
      echo "STUN server restarted"
      rc=0
    else
      echo "ERROR: STUN server failed to restart" >&2
      rc=1
    fi
    ;;
  stun-install)
    echo "[proot] installing coturn (STUN)..."
    if stun_install; then
      echo "STUN server installed and started"
      rc=0
    else
      echo "ERROR: STUN server installation failed" >&2
      rc=1
    fi
    ;;
  *)
    echo "Unknown action: $ACTION" >&2
    rc=2
    ;;
esac
set -e
if [ $rc -ne 0 ]; then
  echo "ERROR: Action $ACTION failed (exit $rc)" >&2
  echo "=== Action $ACTION failed ==="
  exit $rc
fi
echo "=== Action $ACTION finished successfully ==="
"""

HEALTH_GENIEACS_SH = r"""#!/data/data/com.termux/files/usr/bin/bash
export PATH=$PREFIX/bin:$PATH
# Termux cannot write /data/local/tmp on many Samsung builds (SELinux), so
# write to Termux HOME; the WebGUI reads it through `run-as com.termux`.
# Optionally mirror to /sdcard/Download when Termux has storage permission.
LOG_DIR="$HOME/.adb_toolbox_genieacs"
LOG="$LOG_DIR/health.log"
mkdir -p "$LOG_DIR" 2>/dev/null || true
: > "$LOG" 2>/dev/null || true
chmod 666 "$LOG" 2>/dev/null || true
MIRROR_LOG=""
mkdir -p /sdcard/Download/adb_toolbox_genieacs 2>/dev/null || true
if (echo __mirror_test__ >> /sdcard/Download/adb_toolbox_genieacs/health.log) 2>/dev/null; then
  MIRROR_LOG=/sdcard/Download/adb_toolbox_genieacs/health.log
  : > "$MIRROR_LOG" 2>/dev/null || true
  chmod 666 "$MIRROR_LOG" 2>/dev/null || true
fi

termux-wake-lock >/dev/null 2>&1 || true
trap 'termux-wake-unlock >/dev/null 2>&1 || true' EXIT

log_write() {
  printf '%s\n' "$1" >> "$LOG" 2>/dev/null || true
  if [ -n "$MIRROR_LOG" ]; then printf '%s\n' "$1" >> "$MIRROR_LOG" 2>/dev/null || true; fi
}

emit() {
  d=$(printf '%s' "$3" | tr '\n' ' ' | tr -s ' ' 2>/dev/null)
  line="CHECK|$1|$2|$d"
  echo "$line"
  log_write "$line"
}

# Run a command with a hard time limit. Uses coreutils timeout when present,
# otherwise a small watchdog so a stuck proot login can never hang the check.
run_bounded() {
  secs="$1"; shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$secs" "$@"
    return $?
  fi
  "$@" &
  pid=$!
  ( sleep "$secs"; kill -TERM "$pid" 2>/dev/null; sleep 3; kill -KILL "$pid" 2>/dev/null ) >/dev/null 2>&1 &
  wd=$!
  wait "$pid"; rc=$?
  kill "$wd" 2>/dev/null || true
  return $rc
}

port_open() {
  if command -v timeout >/dev/null 2>&1; then
    timeout 3 bash -c "echo > /dev/tcp/127.0.0.1/$1" >/dev/null 2>&1
  else
    (echo > /dev/tcp/127.0.0.1/$1) >/dev/null 2>&1
  fi
}

HDR="=== GenieACS Health Check at $(date) ==="
echo "$HDR"
log_write "$HDR"

emit termux ok "Termux shell running on $(uname -m)"
if command -v proot-distro >/dev/null 2>&1; then emit termux_proot_distro ok "$(command -v proot-distro)"; else emit termux_proot_distro fail "proot-distro not installed (pkg install proot-distro)"; fi
if command -v proot >/dev/null 2>&1; then emit termux_proot ok "$(command -v proot)"; else emit termux_proot fail "proot not installed (pkg install proot)"; fi
if command -v node >/dev/null 2>&1; then emit termux_node ok "$(node -v 2>/dev/null)"; else emit termux_node warn "node not found in Termux (only needed during install)"; fi
if command -v curl >/dev/null 2>&1; then emit termux_curl ok "$(command -v curl)"; else emit termux_curl warn "curl not found in Termux (needed for install/public IP detection)"; fi
if command -v wget >/dev/null 2>&1; then emit termux_wget ok "$(command -v wget)"; else emit termux_wget warn "wget not found in Termux (needed during install)"; fi

PD_RUNTIME="${PREFIX:-/data/data/com.termux/files/usr}/var/lib/proot-distro"
has_ubuntu_container() {
  if proot-distro list --quiet 2>/dev/null | grep -qx "ubuntu"; then return 0; fi
  if [ -d "$PD_RUNTIME/containers/ubuntu/rootfs" ]; then return 0; fi
  if [ -d "$PD_RUNTIME/installed-rootfs/ubuntu" ]; then return 0; fi
  return 1
}

if has_ubuntu_container; then
  emit ubuntu_distro ok "Ubuntu PRoot container present ($PD_RUNTIME)"

  # Ports are shared with Termux (proot uses the host network namespace), so
  # check them from here: they still work if an in-distro login is stuck.
  for p in 27017 7547 7557 7567 3000; do
    if port_open "$p"; then
      emit "ubuntu_port_$p" ok "127.0.0.1:$p accepting connections"
    else
      emit "ubuntu_port_$p" fail "127.0.0.1:$p not accepting connections"
    fi
  done

  # UDP port check for STUN (3478) is done by ADB-side check (_pc_service_checks)
  # which runs outside proot and can read /proc/net/udp reliably.
  # Skip this check here since proot-distro login cannot read /proc/net/udp.
  emit ubuntu_port_3478_udp skip "checked via ADB-side scan (see _pc_service_checks)"

  INNER='
BT() {
  if command -v timeout >/dev/null 2>&1; then timeout "$@"; else shift; "$@"; fi
}
emit() {
  d=$(printf "%s" "$3" | tr "\n" " " | tr -s " " 2>/dev/null)
  printf "CHECK|%s|%s|%s\n" "$1" "$2" "$d" >> "$HEALTH_LOG" 2>/dev/null || true
}
for b in mongod node npm; do
  if command -v "$b" >/dev/null 2>&1; then
    v=""
    case "$b" in
      mongod) v=$(BT 10 mongod --version 2>/dev/null | head -n1) ;;
      node) v=$(BT 5 node -v 2>/dev/null) ;;
      npm) v=$(BT 10 npm -v 2>/dev/null) ;;
    esac
    emit "ubuntu_bin_$b" ok "$(command -v "$b") ${v}"
  else
    emit "ubuntu_bin_$b" fail "not found in PATH"
  fi
done
for s in cwmp nbi fs ui; do
  b="genieacs-$s"
  if command -v "$b" >/dev/null 2>&1; then
    emit "ubuntu_bin_$b" ok "$(command -v "$b")"
  else
    emit "ubuntu_bin_$b" fail "not found in PATH"
  fi
done
# Check for GenieACS native STUN (replaces external Python stun_server.py).
# Termux home is at /data/data/com.termux/files/home
TERMUX_HOME="/data/data/com.termux/files/home"
if [ -f "$TERMUX_HOME/stun_server.py" ]; then
  emit termux_stun_script warn "stale stun_server.py present (UDP 3478 may conflict with GenieACS)"
else
  emit termux_stun_script ok "no external stun_server.py (GenieACS native STUN on UDP 3478)"
fi
if [ -f /opt/genieacs/genieacs.env ]; then
  if grep -q "^GENIEACS_STUN_PORT=3478$" /opt/genieacs/genieacs.env 2>/dev/null; then
    emit genieacs_stun_env ok "GENIEACS_STUN_PORT=3478 in genieacs.env"
  else
    emit genieacs_stun_env warn "GENIEACS_STUN_PORT not set in genieacs.env (STUN may not work)"
  fi
  if grep -q "^GENIEACS_STUN_INTERFACE=0.0.0.0$" /opt/genieacs/genieacs.env 2>/dev/null; then
    emit genieacs_stun_interface ok "GENIEACS_STUN_INTERFACE=0.0.0.0 in genieacs.env"
  else
    emit genieacs_stun_interface warn "GENIEACS_STUN_INTERFACE not set in genieacs.env"
  fi
else
  emit genieacs_stun_env fail "genieacs.env missing (STUN env vars unavailable)"
fi
if command -v npm >/dev/null 2>&1; then
  root=$(BT 15 npm root -g 2>/dev/null)
  if [ -n "$root" ] && [ -d "$root/genieacs" ]; then
    emit ubuntu_npm_genieacs ok "$root/genieacs"
  else
    emit ubuntu_npm_genieacs fail "genieacs not installed globally via npm"
  fi
else
  emit ubuntu_npm_genieacs fail "npm not found in PATH"
fi
# NOTE: Do not detect processes with `ps` here. This health script is typed
# into the Termux terminal and then runs `proot-distro login`; if the terminal
# is already inside a proot session the new login is nested and only sees its
# own processes, producing false "not running" results. ADB runs outside every
# proot session, so Host-side `ps` in _pc_service_checks() is authoritative.
if command -v mongosh >/dev/null 2>&1; then
  if BT 10 mongosh --quiet --host 127.0.0.1 --port 27017 --eval "db.runCommand({ping:1}).ok" >/dev/null 2>&1; then
    emit ubuntu_mongo_ping ok "MongoDB ping succeeded (mongosh)"
  else
    emit ubuntu_mongo_ping fail "MongoDB ping failed (mongosh)"
  fi
elif command -v mongo >/dev/null 2>&1; then
  if BT 10 mongo --quiet --host 127.0.0.1 --port 27017 --eval "db.runCommand({ping:1}).ok" >/dev/null 2>&1; then
    emit ubuntu_mongo_ping ok "MongoDB ping succeeded (mongo)"
  else
    emit ubuntu_mongo_ping fail "MongoDB ping failed (mongo)"
  fi
elif BT 3 bash -c "echo > /dev/tcp/127.0.0.1/27017" >/dev/null 2>&1; then
  emit ubuntu_mongo_ping ok "TCP 27017 open (mongo shell unavailable; ping not run)"
else
  emit ubuntu_mongo_ping fail "MongoDB not reachable on 127.0.0.1:27017"
fi
# STUN config in GenieACS Admin > Config: cwmp.udpConnectionRequestPort = 3478
if command -v mongosh >/dev/null 2>&1; then
  stun_port=$(BT 10 mongosh --quiet --host 127.0.0.1 --port 27017 genieacs --eval "var d=db.config.findOne({_id: \"cwmp.udpConnectionRequestPort\"}); print(d ? d.value : \"\")" 2>/dev/null | tr -d "[:space:]")
  if [ "$stun_port" = "3478" ]; then
    emit ubuntu_stun_config ok "cwmp.udpConnectionRequestPort=3478"
  elif [ -n "$stun_port" ]; then
    emit ubuntu_stun_config warn "cwmp.udpConnectionRequestPort=$stun_port (expected 3478)"
  else
    emit ubuntu_stun_config warn "cwmp.udpConnectionRequestPort not set (click Apply GenieACS Config)"
  fi
fi
if [ -x /opt/genieacs/start.sh ]; then emit ubuntu_start_script ok "/opt/genieacs/start.sh"; else emit ubuntu_start_script fail "missing or not executable"; fi
if [ -f /opt/genieacs/genieacs.env ]; then emit ubuntu_env_file ok "/opt/genieacs/genieacs.env"; else emit ubuntu_env_file warn "missing (services may use defaults)"; fi
if [ -d /data/db ]; then emit ubuntu_db_dir ok "/data/db"; else emit ubuntu_db_dir fail "missing MongoDB data directory /data/db"; fi
'

  # Expose the health log to the in-distro checks, then bound the whole login
  # so a stuck proot/lock cannot leave the check INCOMPLETE. Create the bind
  # target in the rootfs so proot always has a real directory to mount onto.
  ROOTFS_DIR="$PD_RUNTIME/containers/ubuntu/rootfs"
  [ -d "$ROOTFS_DIR" ] || ROOTFS_DIR="$PD_RUNTIME/installed-rootfs/ubuntu"
  mkdir -p "$ROOTFS_DIR/tmp/genie-health" 2>/dev/null || true
  run_bounded 60 proot-distro login ubuntu --bind "$LOG_DIR:/tmp/genie-health" -- env HEALTH_LOG=/tmp/genie-health/health.log bash --noprofile --norc -c "$INNER" </dev/null 2>/dev/null
  rc=$?
  if [ "$rc" -eq 0 ]; then
    emit ubuntu_proot_cli ok "in-distro checks completed"
  elif [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ] || [ "$rc" -eq 143 ]; then
    emit ubuntu_proot_cli fail "timed out running checks inside Ubuntu (proot login >60s)"
  else
    emit ubuntu_proot_cli fail "proot login failed (exit $rc)"
  fi
else
  emit ubuntu_distro fail "Ubuntu PRoot container not installed"
fi

echo "HEALTH_DONE"
log_write "HEALTH_DONE"
"""

class GenieDeviceRequest(BaseModel):
    serial: str = Field(..., min_length=1)

class GenieProvisionRequest(BaseModel):
    serial: str = Field(..., min_length=1)

class GenieServiceRequest(BaseModel):
    serial: str = Field(..., min_length=1)
    action: str = Field(..., min_length=1)

class GenieCpeTaskRequest(BaseModel):
    serial: str = Field(..., min_length=1)
    deviceId: str = Field(..., min_length=1)
    task: str = Field(..., min_length=1)

class GenieRevertRequest(BaseModel):
    serial: str = Field(..., min_length=1)
    # Full cleanup is the default: remove everything the installer added.
    remove_forwards: bool = True
    remove_staged_files: bool = True
    stop_services: bool = True
    uninstall_genieacs: bool = True
    uninstall_mode: str = Field("proot", min_length=1)  # 'proot' or 'app'
    revert_bootstrap: bool = True
    revert_device_tweaks: bool = True
    remove_termux_packages: bool = True
    revert_stun: bool = True


def _termux_run(serial: str, script_path: str, log_name: str = "install.log", action_label: str = "", stage_name: str = "script.sh") -> dict[str, Any]:
    # Ensure staging/log directories exist and are accessible.
    # /data/local/tmp is adb-readable but may NOT be writable by Termux app UID on some Samsung builds.
    # /sdcard/Download is adb-readable and Termux-writable when storage permission is granted.
    for cmd in [
        "mkdir -p /data/local/tmp/adb_toolbox_genieacs && chmod 777 /data/local/tmp/adb_toolbox_genieacs",
        "mkdir -p /sdcard/Download/adb_toolbox_genieacs 2>/dev/null || true",
    ]:
        try:
            adb_shell(serial, cmd, timeout=10)
        except Exception:
            pass

    for p in (f"/data/local/tmp/adb_toolbox_genieacs/{log_name}", f"/sdcard/Download/adb_toolbox_genieacs/{log_name}"):
        try:
            adb_shell(serial, f"touch {p} 2>/dev/null || true; chmod 666 {p} 2>/dev/null || true", timeout=10)
        except Exception:
            pass

    label = f" ({action_label})" if action_label else ""
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    marker = f"=== ADB Toolbox: staging script{label} at {ts} ==="

    def _log(msg: str) -> None:
        safe = msg.replace("'", "'\"'\"'")
        for p in (f"/data/local/tmp/adb_toolbox_genieacs/{log_name}", f"/sdcard/Download/adb_toolbox_genieacs/{log_name}"):
            try:
                adb_shell(serial, f"echo '{safe}' >> {p} 2>/dev/null || true", timeout=10)
            except Exception:
                pass

    # Marker includes action label so start/stop are distinguishable even if script fails to launch.
    _log(marker)

    # Verify Termux is installed
    try:
        pkg_check = adb_shell(serial, "pm path com.termux 2>/dev/null || echo NOT_INSTALLED", timeout=10)
    except Exception as e:
        pkg_check = None
        _log(f"WARNING: could not check Termux install: {e}")
    if pkg_check is not None and "NOT_INSTALLED" in (pkg_check.stdout or "") and "package:" not in (pkg_check.stdout or ""):
        msg = "Termux (com.termux) is not installed on the device. Install Termux (F-Droid build) first."
        _log(f"ERROR: {msg}")
        return {"ok": False, "method": "termux-input", "error": msg}

    # Push script under an action-specific name so the one-paste fallback for
    # one action never runs a script staged by a different action.
    remote_script = f"/data/local/tmp/adb_toolbox_genieacs/{stage_name}"
    manual_command = f"bash {remote_script}"
    try:
        run_adb(["push", script_path, remote_script], serial=serial, timeout=30)
        adb_shell(serial, f"chmod 755 {remote_script}", timeout=10)
    except Exception as e:
        _log(f"ERROR: failed to stage script: {e}")
        return {"ok": False, "method": "stage", "error": f"Failed to stage script: {e}", "manual_command": manual_command}

    # Launch Termux and type the command directly into the visible terminal.
    # RunCommandService was removed: it needs extra Termux configuration and
    # executes invisibly. Typing the command lets the user see exactly what is
    # run on the phone, together with its output.
    try:
        try:
            run_adb(["shell", "input", "keyevent", "224"], serial=serial, timeout=5)  # wake
        except Exception:
            pass
        run_adb(["shell", "monkey", "-p", "com.termux", "-c", "android.intent.category.LAUNCHER", "1"], serial=serial, timeout=10)
        time.sleep(2.0)
        # Clear any partial prompt text, then type command.
        # Important: use bash (not sh) because our scripts use bash features.
        for _ in range(8):
            try:
                run_adb(["shell", "input", "keyevent", "67"], serial=serial, timeout=5)
            except Exception:
                break
        try:
            run_adb(["shell", "input", "keyevent", "KEYCODE_MOVE_END"], serial=serial, timeout=5)
        except Exception:
            pass
        # Keep the command in the foreground so the Termux terminal visibly shows
        # the entered command and the script output as it runs.
        typed = f"bash {remote_script}"
        cmd_text = typed.replace(" ", "%s")
        run_adb(["shell", "input", "text", cmd_text], serial=serial, timeout=15)
        time.sleep(0.4)
        run_adb(["shell", "input", "keyevent", "66"], serial=serial, timeout=5)  # Enter
        _log(f"=== ADB Toolbox: typed command sent{label}: {typed} ===")
    except Exception as e:
        _log(f"=== ADB Toolbox: typed command failed{label}: {e} ===")
        return {
            "ok": False,
            "method": "termux-input",
            "error": f"Could not type the command into Termux: {e}",
            "manual_command": manual_command,
        }

    return {
        "ok": True,
        "method": "termux-input",
        "message": f"Command typed into the Termux terminal{label}. Keep Termux open/unlocked with the shell prompt focused.",
        "manual_command": manual_command,
    }

def _is_valid_ipv4(value: str) -> bool:
    parts = (value or "").strip().split(".")
    if len(parts) != 4:
        return False
    for p in parts:
        if not p.isdigit() or not (0 <= int(p) <= 255):
            return False
    return True


def _is_public_ipv4(value: str) -> bool:
    """True only for a globally routable IPv4 address (not LAN/CGNAT/loopback)."""
    if not _is_valid_ipv4(value):
        return False
    try:
        addr = ipaddress.IPv4Address(value.strip())
    except ValueError:
        return False
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


GENIE_STATE_DIR = "/data/local/tmp/adb_toolbox_genieacs/state"


def _capture_device_tweak_state(serial: str) -> dict[str, str]:
    """Record the phone's original settings once, before provisioning changes them."""
    state: dict[str, str] = {}
    try:
        adb_shell(serial, f"mkdir -p {GENIE_STATE_DIR} && chmod 777 {GENIE_STATE_DIR}", timeout=10)
    except Exception:
        return state

    entries = {
        "phantom_procs": "settings get global settings_enable_monitor_phantom_procs",
        "max_phantom": "device_config get activity_manager max_phantom_processes",
        "sync_disabled": "device_config get_sync_disabled_for_tests",
        "termux_whitelisted": "cmd deviceidle whitelist | grep -q com.termux && echo 1 || echo 0",
        "stay_on_while_plugged_in": "settings get global stay_on_while_plugged_in",
    }
    current: dict[str, str] = {}
    for key, cmd in entries.items():
        try:
            proc = adb_shell(serial, f"{cmd} 2>/dev/null | tail -n1", timeout=10)
            current[key] = (proc.stdout or "").strip()
        except Exception:
            current[key] = ""

    # If provisioning is re-run while our tweaks are already active, the live
    # values are not the phone's originals. Store the stock defaults instead so
    # a later revert does not simply re-apply the tweaks.
    looks_tweaked = (
        current.get("phantom_procs") == "false"
        and current.get("max_phantom") == "2147483647"
        and current.get("sync_disabled") == "persistent"
    )
    stock_defaults = {
        "phantom_procs": "null",
        "max_phantom": "32",
        "sync_disabled": "none",
        "termux_whitelisted": "0",
    }

    for key in entries:
        path = f"{GENIE_STATE_DIR}/{key}.txt"
        # Unknown/new keys always capture the live value; only the known legacy
        # tweak keys use hardcoded stock defaults.
        value = stock_defaults[key] if (looks_tweaked and key in stock_defaults) else current.get(key, "")
        safe = value.replace("'", "'\"'\"'")
        # Capture only once: re-provisioning must not overwrite the true original value.
        script = (
            f"if [ ! -f {path} ]; then "
            f"printf '%s\\n' '{safe}' > {path} 2>/dev/null; "
            f"fi; cat {path} 2>/dev/null || echo ''"
        )
        try:
            proc = adb_shell(serial, script, timeout=10)
            lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
            state[key] = lines[-1] if lines else ""
        except Exception:
            state[key] = ""
    return state


def _read_remote_file(serial: str, path: str, timeout: int = 10) -> str:
    """Read a file from the phone, including Termux HOME via run-as when allowed."""
    try:
        proc = adb_shell(serial, f"cat {path} 2>/dev/null || echo ''", timeout=timeout)
        out = (proc.stdout or "").strip()
        if out:
            return out
    except Exception:
        pass
    try:
        proc = run_adb(["shell", "run-as", "com.termux", "cat", path], serial=serial, timeout=timeout)
        out = (proc.stdout or "").strip()
        if out:
            return out
    except Exception:
        pass
    return ""


def _read_log_source(serial: str, log_name: str) -> tuple[str, str]:
    """Return (source, text) for the richest readable copy of a log.

    Termux cannot write to /data/local/tmp on many Samsung builds (SELinux),
    so the scripts log to Termux HOME. Prefer that copy via `run-as`; fall back
    to adb-readable paths, which may only contain WebGUI staging markers.
    """
    home_path = f"/data/data/com.termux/files/home/.adb_toolbox_genieacs/{log_name}"
    try:
        proc = run_adb(["shell", "run-as", "com.termux", "cat", home_path], serial=serial, timeout=10)
        text = (proc.stdout or "").replace("\r\n", "\n")
        if text.strip():
            return home_path, text
    except Exception:
        pass

    for path in (
        f"/data/local/tmp/adb_toolbox_genieacs/{log_name}",
        f"/sdcard/Download/adb_toolbox_genieacs/{log_name}",
    ):
        try:
            proc = adb_shell(serial, f"cat {path} 2>/dev/null || echo ''", timeout=10)
            text = (proc.stdout or "").replace("\r\n", "\n")
            if text.strip():
                return path, text
        except Exception:
            pass
    return "none", ""


def _read_log_text(serial: str, log_name: str) -> str:
    return _read_log_source(serial, log_name)[1]


@app.get("/api/genieacs/status")
async def api_genieacs_status(serial: str) -> dict[str, Any]:
    serial = _need_device(serial)
    def _work() -> dict[str, Any]:
        ip_proc = adb_shell(serial, "ip -4 addr show wlan0 2>/dev/null || ip -4 addr show ap0 2>/dev/null || ip route get 1.1.1.1 2>/dev/null", timeout=10)
        lan_ip = "127.0.0.1"
        for line in (ip_proc.stdout or "").splitlines():
            if "inet " in line:
                parts = line.strip().split()
                for idx, p in enumerate(parts):
                    if p == "inet" and idx + 1 < len(parts):
                        cand = parts[idx + 1].split("/")[0].strip()
                        if _is_valid_ipv4(cand):
                            lan_ip = cand
                            break
            elif "src " in line:
                parts = line.strip().split()
                for idx, p in enumerate(parts):
                    if p == "src" and idx + 1 < len(parts):
                        cand = parts[idx + 1].strip()
                        if _is_valid_ipv4(cand):
                            lan_ip = cand
                            break

        # MAC detection: sysfs and `ip link` are blocked on modern Samsung builds
        # (Permission denied), so prefer `cmd wifi status`, which reports the MAC
        # the router sees (the one a static DHCP reservation must use). Fall back
        # to dumpsys/sysfs/ip-link for older devices.
        wifi_mac = "00:00:00:00:00:00"
        mac_cmd = (
            "cmd wifi status 2>/dev/null | grep -oE 'MAC: ([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}' | head -n1; "
            "dumpsys wifi 2>/dev/null | grep -oE 'mMacAddress[=: ]+([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}' | head -n1; "
            "cat /sys/class/net/wlan0/address 2>/dev/null; "
            "ip link show wlan0 2>/dev/null"
        )
        try:
            mac_proc = adb_shell(serial, mac_cmd, timeout=15)
            for line in (mac_proc.stdout or "").splitlines():
                match = re.search(r"([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", line)
                if not match:
                    continue
                cand = match.group(0).lower()
                if cand != "00:00:00:00:00:00":
                    wifi_mac = cand
                    break
        except Exception:
            pass

        # Detect Samsung's own public/WAN IP (the network the phone is on), not the VM host's.
        # 1) Try adb-shell available tools across several providers: some networks block
        #    individual public-IP services (e.g. api.ipify.org), so never rely on one.
        pub_cmd = (
            "for url in "
            "https://api.ipify.org http://api.ipify.org "
            "https://ifconfig.me/ip http://ifconfig.me/ip "
            "https://icanhazip.com http://icanhazip.com "
            "https://ident.me http://ident.me "
            "https://checkip.amazonaws.com http://checkip.amazonaws.com; do "
            "ip=''; "
            "if command -v curl >/dev/null 2>&1; then "
            "ip=$(curl -s --max-time 2 \"$url\" 2>/dev/null | tr -d '\\r' | tail -n1); "
            "elif command -v wget >/dev/null 2>&1; then "
            "ip=$(wget -qO- -T 2 \"$url\" 2>/dev/null | tr -d '\\r' | tail -n1); "
            "fi; "
            "if echo \"$ip\" | grep -Eq '^[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+$'; then echo \"$ip\"; fi; "
            "done"
        )
        public_ip = ""
        public_ip_source = ""
        try:
            pub_proc = adb_shell(serial, pub_cmd, timeout=20)
            for line in (pub_proc.stdout or "").splitlines():
                candidate = line.strip()
                if _is_public_ipv4(candidate):
                    public_ip = candidate
                    public_ip_source = "detected"
                    break
        except Exception:
            public_ip = ""

        # 2) Fallback: read cached value written by Termux-side detection/manual set.
        # Prefer adb-readable /data/local/tmp; also try Termux HOME via run-as (may be denied).
        if not public_ip:
            cache_cmd = (
                "cat /data/local/tmp/adb_toolbox_genieacs/public_ip.txt 2>/dev/null || "
                "grep -Eo 'PUBLIC_IP=[0-9.]+' /data/local/tmp/adb_toolbox_genieacs/runtime.log 2>/dev/null | tail -n1 | cut -d= -f2 || "
                "grep -Eo 'PUBLIC_IP=[0-9.]+' /data/local/tmp/adb_toolbox_genieacs/install.log 2>/dev/null | tail -n1 | cut -d= -f2 || "
                "echo ''"
            )
            try:
                cache_proc = adb_shell(serial, cache_cmd, timeout=8)
                for line in (cache_proc.stdout or "").splitlines():
                    cand = line.strip().replace('PUBLIC_IP=', '')
                    if _is_valid_ipv4(cand):
                        public_ip = cand
                        public_ip_source = "cached"
                        break
            except Exception:
                pass

        if not public_ip:
            try:
                runas_proc = run_adb(["shell", "run-as", "com.termux", "cat", "/data/data/com.termux/files/home/.adb_toolbox_genieacs/public_ip.txt"], serial=serial, timeout=8)
                for line in ((runas_proc.stdout or "") + "\n" + (runas_proc.stderr or "")).splitlines():
                    cand = line.strip()
                    if _is_valid_ipv4(cand):
                        public_ip = cand
                        public_ip_source = "termux-home-cache"
                        break
            except Exception:
                pass

        if not public_ip:
            public_ip_source = "lan-fallback"
            public_ip = lan_ip
        elif 'public_ip_source' not in locals() or not public_ip_source:
            public_ip_source = "detected"

        ui_ready = False
        try:
            import urllib.request
            req = urllib.request.urlopen("http://127.0.0.1:3000", timeout=1)
            if req.status == 200:
                ui_ready = True
        except Exception:
            pass

        return {
            "lan_ip": lan_ip,
            "lan_acs_url": f"http://{lan_ip}:7547",
            "public_ip": public_ip,
            "public_acs_url": f"http://{public_ip}:7547",
            "wifi_mac": wifi_mac,
            "ui_ready": ui_ready,
            "public_ip_is_lan_fallback": public_ip == lan_ip,
            "public_ip_source": public_ip_source,
        }
    return await asyncio.to_thread(_work)

def _dispatch_public_ip_detection(serial: str) -> dict[str, Any]:
    """Best-effort: run a Termux-side script to detect Samsung WAN IP and cache it to adb-readable paths."""
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    script = r"""#!/data/data/com.termux/files/usr/bin/bash
export PATH=$PREFIX/bin:$PATH
mkdir -p "$HOME/.adb_toolbox_genieacs" 2>/dev/null || true
mkdir -p /data/local/tmp/adb_toolbox_genieacs 2>/dev/null || true

IP=""
for url in https://api.ipify.org http://api.ipify.org https://ifconfig.me/ip http://ifconfig.me/ip https://icanhazip.com http://icanhazip.com https://ident.me http://ident.me https://checkip.amazonaws.com http://checkip.amazonaws.com; do
  if command -v curl >/dev/null 2>&1; then
    IP=$(curl -s --max-time 5 "$url" 2>/dev/null | tr -d '\r' | tail -n1)
  elif command -v wget >/dev/null 2>&1; then
    IP=$(wget -qO- -T 5 "$url" 2>/dev/null | tr -d '\r' | tail -n1)
  fi
  if echo "$IP" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'; then
    break
  fi
  IP=""
done

if echo "$IP" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'; then
  # Primary: Termux-writable home (reliable). Also try adb-readable /data/local/tmp.
  printf '%s\n' "$IP" > "$HOME/.adb_toolbox_genieacs/public_ip.txt" 2>/dev/null || true
  ( printf '%s\n' "$IP" > /data/local/tmp/adb_toolbox_genieacs/public_ip.txt ) 2>/dev/null || true
  echo "PUBLIC_IP=$IP"
else
  echo "PUBLIC_IP="
fi
"""
    script_file = TOOLS_DIR / "detect_public_ip.sh"
    script_file.write_text(script, encoding="utf-8", newline="\n")
    # Run through Termux so it uses the phone's network and Termux's curl/wget.
    return _termux_run(serial, str(script_file), log_name="runtime.log", action_label="detect-public-ip", stage_name="detect_public_ip.sh")


@app.post("/api/genieacs/detect-public-ip")
async def api_genieacs_detect_public_ip(payload: GenieDeviceRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)
    def _work() -> dict[str, Any]:
        res = _dispatch_public_ip_detection(serial)
        # Poll briefly for the cache file written by the Termux-side detection script.
        status = None
        cache_cmd = (
            "cat /data/local/tmp/adb_toolbox_genieacs/public_ip.txt 2>/dev/null || "
            "run-as com.termux cat /data/data/com.termux/files/home/.adb_toolbox_genieacs/public_ip.txt 2>/dev/null || "
            "grep -Eo 'PUBLIC_IP=[0-9.]+' /data/local/tmp/adb_toolbox_genieacs/runtime.log 2>/dev/null | tail -n1 | cut -d= -f2 || "
            "echo ''"
        )
        for _ in range(10):
            try:
                proc = adb_shell(serial, cache_cmd, timeout=8)
                for line in (proc.stdout or "").splitlines():
                    cand = line.strip().replace('PUBLIC_IP=', '')
                    if _is_valid_ipv4(cand):
                        status = cand
                        break
            except Exception:
                status = None
            if status:
                break
            time.sleep(1.0)
        return {
            "ok": True,
            "message": "Public IP detection dispatched in Termux. Refresh IPs in a few seconds." if not status else f"Detected Samsung public IP: {status}",
            "public_ip": status,
            "details": res,
        }
    return await asyncio.to_thread(_work)


_HEALTH_STATIC_LABELS = {
    "termux": "Termux shell",
    "termux_proot_distro": "Termux package: proot-distro",
    "termux_proot": "Termux package: proot",
    "termux_node": "Termux package: Node.js",
    "termux_curl": "Termux package: curl",
    "termux_wget": "Termux package: wget",
    "termux_stun_script": "Termux: STUN server script",
    "ubuntu_distro": "Ubuntu PRoot container",
    "ubuntu_npm_genieacs": "Ubuntu: GenieACS npm package",
    "ubuntu_mongo_ping": "MongoDB ping on 127.0.0.1:27017",
    "ubuntu_start_script": "Ubuntu: /opt/genieacs/start.sh",
    "ubuntu_env_file": "Ubuntu: /opt/genieacs/genieacs.env",
    "ubuntu_db_dir": "Ubuntu: MongoDB data dir /data/db",
    "ubuntu_procps": "Ubuntu: process tools (ps)",
    "ubuntu_proot_cli": "Ubuntu: proot login / in-distro checks",
    "ubuntu_bin_stun_server": "Ubuntu binary: stun_server",
    "ubuntu_run_stun_server": "Ubuntu process: stun_server",
    "ubuntu_port_3478_udp": "Ubuntu port: 3478/UDP (STUN)",
    "ubuntu_stun_config": "Ubuntu: STUN config",
}


def _health_label(cid: str) -> str:
    if cid in _HEALTH_STATIC_LABELS:
        return _HEALTH_STATIC_LABELS[cid]
    if cid.startswith("ubuntu_bin_"):
        return f"Ubuntu binary: {cid[len('ubuntu_bin_'):]}"
    if cid.startswith("ubuntu_run_"):
        return f"Ubuntu process: {cid[len('ubuntu_run_'):]}"
    if cid.startswith("ubuntu_port_"):
        return f"Ubuntu port: {cid[len('ubuntu_port_'):]}"
    if cid.startswith("adb_forward_"):
        return f"ADB tunnel tcp:{cid[len('adb_forward_'):]}"
    return cid.replace("_", " ").strip().title()


def _pc_service_checks(serial: str) -> list[dict[str, Any]]:
    """Best-effort service checks runnable from adb shell.

    These still work if Termux cannot run the health script (for example if the
    Termux app ignores ADB-injected keystrokes). Process detection here is
    authoritative: ADB runs outside every proot session, so it sees the real
    mongod/genieacs/stun_server processes even when a nested in-Termux `proot login` cannot.
    """
    checks: list[dict[str, Any]] = []
    ports = (27017, 7547, 7557, 7567, 3000)
    listening: set[int] = set()
    try:
        proc = adb_shell(serial, "ss -ltn 2>/dev/null || true", timeout=10)
        for line in (proc.stdout or "").splitlines():
            line = line.strip()
            if not line.upper().startswith("LISTEN"):
                continue
            fields = line.split()
            if len(fields) < 4:
                continue
            local = fields[3]
            if ":" not in local:
                continue
            try:
                listening.add(int(local.rsplit(":", 1)[1]))
            except ValueError:
                pass
    except Exception:
        pass
    for port in ports:
        present = port in listening
        checks.append({
            "id": f"ubuntu_port_{port}",
            "label": _health_label(f"ubuntu_port_{port}"),
            "status": "ok" if present else "fail",
            "detail": f"127.0.0.1:{port} accepting connections" if present else f"127.0.0.1:{port} not accepting connections (checked via adb)",
        })

    # UDP port check for STUN (3478) - use /proc/net/udp which is always available
    udp_listening: set[int] = set()
    try:
        proc = adb_shell(serial, "cat /proc/net/udp 2>/dev/null || true", timeout=10)
        for line in (proc.stdout or "").splitlines():
            line = line.strip()
            if not line or line.startswith("sl"):
                continue  # skip header
            fields = line.split()
            if len(fields) < 2:
                continue
            # fields[1] is local_address in format "0100007F:0D96" (little-endian hex IP:port for port 3478)
            local_addr = fields[1]
            if ":" not in local_addr:
                continue
            port_hex = local_addr.split(":")[1]
            try:
                port = int(port_hex, 16)
                udp_listening.add(port)
            except ValueError:
                pass
    except Exception:
        pass
    if 3478 in udp_listening:
        checks.append({
            "id": "ubuntu_port_3478_udp",
            "label": _health_label("ubuntu_port_3478_udp"),
            "status": "ok",
            "detail": "127.0.0.1:3478/UDP listening (STUN)",
        })
    else:
        # STUN is optional; if not listening, mark as skip rather than fail
        checks.append({
            "id": "ubuntu_port_3478_udp",
            "label": _health_label("ubuntu_port_3478_udp"),
            "status": "skip",
            "detail": "STUN not installed or UDP 3478 not listening",
        })

    ps_text = ""
    try:
        proc = adb_shell(serial, "ps -A -o NAME,ARGS 2>/dev/null || ps -A 2>/dev/null || true", timeout=10)
        ps_text = proc.stdout or ""
    except Exception:
        pass
    process_present = {
        "mongod": any("mongod" in ln for ln in ps_text.splitlines()),
        **{svc: any(f"genieacs-{svc}" in ln for ln in ps_text.splitlines()) for svc in ("cwmp", "nbi", "fs", "ui")},
    }
    for name, present in process_present.items():
        cid = "ubuntu_run_mongod" if name == "mongod" else f"ubuntu_run_{name}"
        label_name = "mongod" if name == "mongod" else f"genieacs-{name}"
        checks.append({
            "id": cid,
            "label": _health_label(cid),
            "status": "ok" if present else "fail",
            "detail": f"{label_name} process running" if present else f"{label_name} process not running",
        })
    return checks


def _pc_forward_checks(serial: str) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    try:
        proc = run_adb(["forward", "--list"], serial=serial, timeout=10)
        forward_text = proc.stdout or ""
    except Exception as e:
        return [{"id": "adb_forwards", "label": "ADB port tunnels", "status": "warn", "detail": str(e)}]
    for port in (3000, 7547, 7557, 7567):
        present = any(f"tcp:{port}" in ln for ln in forward_text.splitlines())
        checks.append({
            "id": f"adb_forward_{port}",
            "label": f"ADB tunnel tcp:{port}",
            "status": "ok" if present else "warn",
            "detail": "forward present" if present else "not forwarded (optional; click Enable Tunnels)",
        })
    return checks


_genie_health_lock = threading.Lock()


@app.post("/api/genieacs/health")
async def api_genieacs_health(payload: GenieDeviceRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)

    def _work() -> dict[str, Any]:
        if not _genie_health_lock.acquire(blocking=False):
            return {
                "ok": False,
                "complete": False,
                "status": "incomplete",
                "serial": serial,
                "summary": {"total": 0, "ok": 0, "warn": 0, "fail": 0, "skip": 0},
                "checks": [],
                "message": "A health check is already running. Wait for it to finish, then retry.",
                "dispatch": {"method": "busy"},
            }
        try:
            return _health_work(serial)
        finally:
            _genie_health_lock.release()

    return await asyncio.to_thread(_work)


def _health_work(serial: str) -> dict[str, Any]:
    checks = _pc_forward_checks(serial)
    checks += _pc_service_checks(serial)
    try:
        adb_shell(
            serial,
            "mkdir -p /data/local/tmp/adb_toolbox_genieacs && chmod 777 /data/local/tmp/adb_toolbox_genieacs; "
            ": > /data/local/tmp/adb_toolbox_genieacs/health.log 2>/dev/null || true; "
            "chmod 666 /data/local/tmp/adb_toolbox_genieacs/health.log 2>/dev/null || true",
            timeout=10,
        )
    except Exception:
        pass

    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    script_file = TOOLS_DIR / "health_genieacs.sh"
    script_file.write_text(HEALTH_GENIEACS_SH, encoding="utf-8", newline="\n")
    res = _termux_run(serial, str(script_file), log_name="health.log", action_label="health", stage_name="health.sh")

    text = ""
    complete = False
    header = "=== GenieACS Health Check at"
    if res.get("ok", True):
        started_at = time.time()
        header_seen = False
        # If the script never starts, do not make the user wait the full 90s.
        deadline = started_at + 90
        while time.time() < deadline:
            raw = _read_log_text(serial, "health.log")
            # Ignore stale CHECK/HEALTH_DONE lines from earlier runs; only
            # parse the block written by the current run's header.
            idx = raw.rfind(header)
            if idx >= 0:
                text = raw[idx:]
                if not header_seen:
                    header_seen = True
                    deadline = max(deadline, time.time() + 90)
                if "HEALTH_DONE" in text:
                    complete = True
                    break
            time.sleep(1.5)

    parsed: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("CHECK|"):
            continue
        parts = line.split("|", 3)
        if len(parts) < 4:
            continue
        cid = parts[1].strip()
        cstatus = parts[2].strip().lower()
        detail = parts[3].strip()
        if cstatus not in {"ok", "warn", "fail", "skip"}:
            cstatus = "warn"
        parsed.append({"id": cid, "label": _health_label(cid), "status": cstatus, "detail": detail})

    merged = {c["id"]: c for c in checks}
    for c in parsed:
        # ADB's process/port scans run outside every proot session and are therefore
        # authoritative. Never let a nested in-Termux login's false negative
        # overwrite a process/port that ADB actually saw running.
        existing = merged.get(c["id"])
        if c["id"].startswith(("ubuntu_run_", "ubuntu_port_")) and existing and existing["status"] == "ok":
            continue
        merged[c["id"]] = c
    checks = list(merged.values())
    summary = {
        "total": len(checks),
        "ok": sum(1 for c in checks if c["status"] == "ok"),
        "warn": sum(1 for c in checks if c["status"] == "warn"),
        "fail": sum(1 for c in checks if c["status"] == "fail"),
        "skip": sum(1 for c in checks if c["status"] == "skip"),
    }

    if not complete:
        status = "incomplete"
        message = "Health check did not finish. Keep Termux visible and unlocked with the shell prompt focused, then retry."
        if not res.get("ok", True):
            message = res.get("error") or message
    elif summary["fail"]:
        status = "fail"
        message = f"{summary['fail']} check(s) failed. See the checklist below."
    elif summary["warn"]:
        status = "warn"
        message = f"Required services passed, with {summary['warn']} warning(s)."
    else:
        status = "ok"
        message = "All dependencies and services are installed and running correctly."

    return {
        "ok": complete and summary["fail"] == 0,
        "complete": complete,
        "status": status,
        "serial": serial,
        "summary": summary,
        "checks": checks,
        "message": message,
        "log_tail": "\n".join(text.splitlines()[-120:]),
        "dispatch": res,
    }


@app.post("/api/genieacs/provision")
async def api_genieacs_provision(payload: GenieProvisionRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)
    def _work() -> dict[str, Any]:
        # Record original settings before applying tweaks so Revert can restore them exactly.
        _capture_device_tweak_state(serial)
        # Best-effort device tweaks (do not fail provisioning if OEM blocks them)
        for cmd in [
            "settings put global settings_enable_monitor_phantom_procs false",
            "device_config set_sync_disabled_for_tests persistent",
            "device_config put activity_manager max_phantom_processes 2147483647",
            "cmd deviceidle whitelist +com.termux",
            "settings put global stay_on_while_plugged_in 3",
        ]:
            try:
                adb_shell(serial, cmd, timeout=5)
            except Exception:
                pass

        # Standard GenieACS install without STUN
        install_script = INSTALL_GENIEACS_SH.replace('__INSTALL_STUN__', 'false').replace('__STUN_LISTEN_IP__', '127.0.0.1')

        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        script_file = TOOLS_DIR / "install_genieacs.sh"
        script_file.write_text(install_script, encoding="utf-8", newline="\n")
        
        res = _termux_run(serial, str(script_file), log_name="install.log", action_label="install", stage_name="install.sh")

        for port in ("3000", "7547", "7557", "7567"):
            try:
                run_adb(["forward", f"tcp:{port}", f"tcp:{port}"], serial=serial, timeout=10)
            except Exception:
                pass

        if not res.get("ok", True):
            return {"ok": False, "error": res.get("error", "Failed to start Termux command"), "details": res}
        
        return {"ok": True, "message": "Provisioning command dispatched to Termux. Keep Termux on-screen.", "result": res}
    return await asyncio.to_thread(_work)

@app.post("/api/genieacs/service")
async def api_genieacs_service(payload: GenieServiceRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)
    action = payload.action
    if action not in {"start", "stop", "restart", "stun-start", "stun-stop", "stun-restart", "stun-install"}:
        raise HTTPException(status_code=400, detail="Invalid action")
    def _work() -> dict[str, Any]:
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        script_file = TOOLS_DIR / "control_genieacs.sh"
        full_control = CONTROL_GENIEACS_SH.replace('"$1"', f"'{action}'")
        script_file.write_text(full_control, encoding="utf-8", newline="\n")
        res = _termux_run(serial, str(script_file), log_name="runtime.log", action_label=action, stage_name="control.sh")
        if not res.get("ok", True):
            return {"ok": False, "error": res.get("error", "Failed to start Termux command"), "details": res}
        return {"ok": True, "message": f"Service {action} command dispatched to Termux.", "result": res}
    return await asyncio.to_thread(_work)

@app.post("/api/genieacs/forward")
async def api_genieacs_forward(payload: GenieDeviceRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)
    def _work() -> dict[str, Any]:
        for port in ("3000", "7547", "7557", "7567"):
            run_adb(["forward", f"tcp:{port}", f"tcp:{port}"], serial=serial)
        return {"ok": True}
    return await asyncio.to_thread(_work)


class GenieStunInstallRequest(BaseModel):
    serial: str = Field(..., min_length=1)
    stun_listen_ip: str | None = None  # auto-detect if not provided


@app.post("/api/genieacs/install-stun")
async def api_genieacs_install_stun(payload: GenieStunInstallRequest) -> dict[str, Any]:
    """Enable GenieACS native STUN (GENIEACS_STUN_PORT=3478) instead of
    deploying an external Python stun_server.py. GenieACS cwmp handles STUN
    natively via GENIEACS_STUN_PORT/GENIEACS_STUN_INTERFACE env vars and
    --stun-port/--stun-interface CLI flags, freeing UDP 3478 for GenieACS."""
    serial = _need_device(payload.serial)

    def _work() -> dict[str, Any]:
        # Run the stun-install action through the control script, which now
        # verifies genieacs-cwmp is running (native STUN) and removes any
        # stale stun_server.py so UDP 3478 is free for GenieACS.
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        script_file = TOOLS_DIR / "control_genieacs.sh"
        full_control = CONTROL_GENIEACS_SH.replace('"$1"', "'stun-install'")
        full_control = full_control.replace('__STUN_INSTALL_IP__', '0.0.0.0')
        script_file.write_text(full_control, encoding="utf-8", newline="\n")
        res = _termux_run(serial, str(script_file), log_name="runtime.log", action_label="stun-install", stage_name="control.sh")

        if not res.get("ok", True):
            return {"ok": False, "error": res.get("error", "Failed to start Termux command"), "details": res}

        public_ip = _stun_public_ip()
        advertise_ip = public_ip or "0.0.0.0"
        return {
            "ok": True,
            "message": f"GenieACS native STUN enabled (GENIEACS_STUN_PORT=3478, GENIEACS_STUN_INTERFACE=0.0.0.0). CPEs use {advertise_ip}:3478/UDP.",
            "result": res,
            "stun_listen_ip": "0.0.0.0",
            "stun_public_ip": public_ip,
        }
    return await asyncio.to_thread(_work)


# --- STUN / GenieACS NBI config helpers ---
def _genieacs_nbi_request(
    serial: str,
    method: str,
    path: str,
    body: str | None = None,
    content_type: str = "application/json",
    auth: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Make an HTTP request to GenieACS NBI (port 7557) via host-side urllib.

    Runs inside the Python process using urllib.request against the
    ADB-forwarded port 7557. Returns parsed JSON or raw text with HTTP status.
    """
    # Ensure NBI port is forwarded
    try:
        run_adb(["forward", "tcp:7557", "tcp:7557"], serial=serial, timeout=10)
    except Exception as e:
        return {"ok": False, "error": f"Failed to forward port 7557: {e}"}

    url = f"http://127.0.0.1:7557{path}"

    data = body.encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": content_type})

    if auth:
        import base64

        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode("utf-8")).decode("utf-8")
        req.add_header("Authorization", f"Basic {token}")

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            stdout = resp.read().decode("utf-8")
            try:
                return {"ok": True, "status": status, "data": json.loads(stdout) if stdout else {}}
            except json.JSONDecodeError:
                return {"ok": True, "status": status, "raw": stdout}
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8") if e.fp else ""
        return {"ok": False, "status": e.code, "error": error_body}
    except urllib.error.URLError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _run_genieacs_mongo(
    serial: str,
    js: str,
    timeout: int = 45,
    remote_name: str = "adb_toolbox_mongo.js",
) -> dict[str, Any]:
    """Run a mongosh script inside the Ubuntu proot through Termux `run-as`.

    The script is base64-encoded so quotes, `$set` and other characters survive
    the nested adb -> Termux -> proot -> bash layers intact. `run-as` is needed
    because proot-distro only exists inside Termux, not in the Android shell.
    """
    encoded = base64.b64encode(js.encode("utf-8")).decode("ascii")
    remote = f"/tmp/{remote_name}"
    cmd = (
        "run-as com.termux env "
        "PATH=/data/data/com.termux/files/usr/bin:/system/bin "
        "/data/data/com.termux/files/usr/bin/proot-distro login ubuntu "
        "-- bash --noprofile --norc -c "
        f"\"echo {encoded} | base64 -d > {remote} && mongosh --quiet genieacs {remote}\""
    )
    proc = adb_shell(serial, cmd, timeout=timeout)
    return {
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
        "returncode": proc.returncode,
    }


@app.get("/api/genieacs/stun-status")
async def api_genieacs_stun_status(serial: str) -> dict[str, Any]:
    """Fast STUN status for the dashboard.

    Unlike /api/genieacs/health this never types a script into Termux, so it
    completes in a couple of seconds and cannot collide with a running health
    check. Process/port detection runs from ADB, outside every proot session.
    """
    serial = _need_device(serial)

    def _work() -> dict[str, Any]:
        checks = {c["id"]: c for c in _pc_service_checks(serial)}
        listening = checks.get("ubuntu_port_3478_udp", {}).get("status") == "ok"
        running = checks.get("ubuntu_run_stun_server", {}).get("status") == "ok"

        lan_ip = "127.0.0.1"
        try:
            ip_proc = adb_shell(
                serial,
                "ip -4 addr show wlan0 2>/dev/null || ip route get 1.1.1.1 2>/dev/null",
                timeout=10,
            )
            for line in (ip_proc.stdout or "").splitlines():
                parts = line.strip().split()
                if "inet " in line:
                    for idx, part in enumerate(parts):
                        if part == "inet" and idx + 1 < len(parts):
                            cand = parts[idx + 1].split("/")[0].strip()
                            if _is_valid_ipv4(cand):
                                lan_ip = cand
                                break
                elif "src " in line:
                    for idx, part in enumerate(parts):
                        if part == "src" and idx + 1 < len(parts):
                            cand = parts[idx + 1].strip()
                            if _is_valid_ipv4(cand):
                                lan_ip = cand
                                break
        except Exception:
            pass

        # GenieACS native STUN: check that genieacs-cwmp is running (handles
        # STUN natively) and UDP 3478 is listening.
        cwmp_running = checks.get("ubuntu_run_genieacs-cwmp", {}).get("status") == "ok" or checks.get("genieacs-cwmp", {}).get("status") == "ok"

        # UDP 3478 listening check comes from _pc_service_checks (ADB-side /proc/net/udp).
        listening = checks.get("ubuntu_port_3478_udp", {}).get("status") == "ok"

        # Check genieacs.env for STUN env vars (read from phone via adb).
        stun_env_ok = False
        try:
            proc = adb_shell(
                serial,
                "grep -q '^GENIEACS_STUN_PORT=3478$' /opt/genieacs/genieacs.env 2>/dev/null && echo yes || echo no",
                timeout=10,
            )
            stun_env_ok = "yes" in (proc.stdout or "")
        except Exception:
            pass

        stun_installed = cwmp_running or listening or stun_env_ok

        configured = False
        if stun_installed:
            js = (
                'var d=db.config.findOne({_id: "cwmp.udpConnectionRequestPort"}); '
                'print("CWMP_UDP_PORT=" + (d && d.value !== undefined ? String(d.value) : "MISSING"));'
            )
            try:
                res = _run_genieacs_mongo(
                    serial, js, timeout=20, remote_name="adb_toolbox_stun_status.js"
                )
                configured = "CWMP_UDP_PORT=3478" in res.get("stdout", "")
            except Exception:
                pass

        public_ip = _stun_public_ip()
        return {
            "ok": True,
            "serial": serial,
            "installed": stun_installed,
            "script": stun_env_ok,
            "running": cwmp_running,
            "listening": listening,
            "udp_port": 3478 if listening else None,
            "configured": configured,
            "lan_ip": lan_ip,
            "public_ip": public_ip,
            "advertise_ip": public_ip or lan_ip,
        }

    return await asyncio.to_thread(_work)


@app.post("/api/genieacs/apply-stun-config")
async def api_genieacs_apply_stun_config(payload: GenieDeviceRequest) -> dict[str, Any]:
    """Apply STUN-related configuration to GenieACS via NBI API.

    Upserts provisions and presets via PUT /provisions/<name> and PUT /presets/<name>
    on the GenieACS NBI (http://127.0.0.1:7557). STUNServerAddress is derived
    dynamically from ManagementServer.URL at CPE runtime — no hardcoded IP.

    This is idempotent and safe to run multiple times.
    """
    serial = _need_device(payload.serial)

    def _work() -> dict[str, Any]:
        results: list[dict[str, Any]] = []

        def _record(step: str, ok: bool, output: str | None = None, error: Exception | None = None) -> None:
            if error is not None:
                results.append({"step": step, "ok": False, "error": str(error)})
                return
            results.append({
                "step": step,
                "ok": ok,
                "output": output,
                "error": None if ok else (output or "value not confirmed via NBI"),
            })

        def _nbi_put(path: str, body: str | dict[str, Any], content_type: str = "application/json") -> dict[str, Any]:
            if isinstance(body, dict):
                body = json.dumps(body)
            return _genieacs_nbi_request(serial, "PUT", path, body=body, content_type=content_type)

        # 1. Admin > Config listing: cwmp.udpConnectionRequestPort = 3478
        config_js = (
            'db.config.updateOne('
            '{_id: "cwmp.udpConnectionRequestPort"}, '
            '{$set: {value: "3478"}}, {upsert: true}); '
            'var cfg = db.config.findOne({_id: "cwmp.udpConnectionRequestPort"}); '
            'print("CWMP_UDP_PORT=" + (cfg && cfg.value !== undefined ? String(cfg.value) : "MISSING"));'
        )
        step = "config cwmp.udpConnectionRequestPort=3478"
        try:
            res = _run_genieacs_mongo(serial, config_js)
            ok = "CWMP_UDP_PORT=3478" in (res.get("stdout") or "")
            _record(step, ok, res.get("stdout") if ok else None)
        except Exception as e:
            _record(step, "", error=e)

        # 2. Admin > Provisions: set_stun (derives STUNServerAddress from ManagementServer.URL at CPE runtime)
        set_stun_script = (
            'const now = Date.now();\n'
            'const prefixes = ["Device.ManagementServer", "InternetGatewayDevice.ManagementServer"];\n'
            'for (const p of prefixes) {\n'
            '  const urlParam = declare(p + ".URL", {value: now});\n'
            '  const acsUrl = urlParam.value ? urlParam.value[0] : "";\n'
            '  const match = acsUrl.match(/^https?:\\/\\/([^:/]+)/i);\n'
            '  if (match && match[1]) {\n'
            '    declare(p + ".STUNEnable", {value: now}, {value: true});\n'
            '    declare(p + ".STUNServerAddress", {value: now}, {value: match[1]});\n'
            '    declare(p + ".STUNServerPort", {value: now}, {value: 3478});\n'
            '    declare(p + ".STUNMinimumKeepAlivePeriod", {value: now}, {value: 10});\n'
            '    declare(p + ".STUNMaximumKeepAlivePeriod", {value: now}, {value: 15});\n'
            '  }\n'
            '}\n'
        )
        step = "provision set_stun"
        try:
            res = _nbi_put("/provisions/set_stun", set_stun_script, content_type="text/plain; charset=utf-8")
            ok = res.get("ok", False)
            _record(step, ok, res.get("raw") or str(res.get("data")) if ok else None)
        except Exception as e:
            _record(step, "", error=e)

        # 3. Admin > Provisions: refresh_stun (reads fresh STUN/NAT/connection-request params on every Inform)
        refresh_stun_script = '''// Read fresh values during each TR-069 session.
const now = Date.now();
const prefixes = ["Device.ManagementServer", "InternetGatewayDevice.ManagementServer"];
const fields = [
  "STUNEnable",
  "STUNServerAddress",
  "STUNServerPort",
  "STUNMinimumKeepAlivePeriod",
  "STUNMaximumKeepAlivePeriod",
  "UDPConnectionRequestAddress",
  "NATDetected",
  "ConnectionRequestUsername",
  "ConnectionRequestPassword"
];
for (const p of prefixes) {
  for (const f of fields) {
    declare(p + "." + f, {value: now});
  }
}'''
        step = "provision refresh_stun"
        try:
            res = _nbi_put("/provisions/refresh_stun", refresh_stun_script, content_type="text/plain; charset=utf-8")
            ok = res.get("ok", False)
            _record(step, ok, res.get("raw") or str(res.get("data")) if ok else None)
        except Exception as e:
            _record(step, "", error=e)

        # 4. Admin > Presets: set_stun (weight 10, runs on BOOT and PERIODIC — executes before stun_refresh)
        set_stun_preset_body = {
            "_id": "set_stun",
            "name": "set_stun",
            "weight": 10,
            "channel": "default",
            "events": {"1 BOOT": True, "2 PERIODIC": True},
            "precondition": "",
            "configurations": [{"type": "provision", "name": "set_stun"}],
        }
        step = "preset set_stun"
        try:
            res = _nbi_put("/presets/set_stun", set_stun_preset_body)
            ok = res.get("ok", False)
            _record(step, ok, res.get("raw") or str(res.get("data")) if ok else None)
        except Exception as e:
            _record(step, "", error=e)

        # 5. Admin > Presets: stun_refresh (weight 20, runs on PERIODIC — executes after set_stun)
        stun_refresh_preset_body = {
            "_id": "stun_refresh",
            "name": "stun_refresh",
            "weight": 20,
            "channel": "default",
            "events": {"2 PERIODIC": True},
            "precondition": "",
            "configurations": [{"type": "provision", "name": "refresh_stun"}],
        }
        step = "preset stun_refresh"
        try:
            res = _nbi_put("/presets/stun_refresh", stun_refresh_preset_body)
            ok = res.get("ok", False)
            _record(step, ok, res.get("raw") or str(res.get("data")) if ok else None)
        except Exception as e:
            _record(step, "", error=e)

        failed = [r["step"] for r in results if not r.get("ok")]
        if failed:
            return {
                "ok": False,
                "message": "STUN config applied with errors: " + ", ".join(failed),
                "steps": results,
            }
        return {
            "ok": True,
            "message": "STUN config applied to GenieACS via NBI (provisions set_stun/refresh_stun, presets set_stun(st weight 10)/stun_refresh(weight 20)).",
            "steps": results,
            "applied": {
                "provision_set_stun": next((r for r in results if r["step"] == "provision set_stun"), {}).get("ok", False),
                "provision_refresh_stun": next((r for r in results if r["step"] == "provision refresh_stun"), {}).get("ok", False),
                "preset_set_stun": next((r for r in results if r["step"] == "preset set_stun"), {}).get("ok", False),
                "preset_stun_refresh": next((r for r in results if r["step"] == "preset stun_refresh"), {}).get("ok", False),
            },
        }

    return await asyncio.to_thread(_work)


# STUN binding test from PC side
class GenieStunTestRequest(BaseModel):
    serial: str = Field(..., min_length=1)
    target_ip: str | None = None  # explicit target IP/host for the STUN probe
    ip: str | None = None  # alias for target_ip
    host: str | None = None  # alias for target_ip


@app.post("/api/genieacs/test-stun")
async def api_genieacs_test_stun(payload: GenieStunTestRequest) -> dict[str, Any]:
    """Test STUN binding by sending a real STUN Binding Request to the phone's UDP 3478.
    
    Sends a 20-byte STUN Binding Request (type 0x0001, length 0, magic cookie 0x2112A442,
    random 12-byte transaction id) and expects a Binding Success Response (0x0101)
    with the same transaction id within 2 seconds.
    """
    serial = _need_device(payload.serial)
    
    def _work() -> dict[str, Any]:
        # Prefer the optional public/WAN IP so the probe matches what CPEs use.
        # Accept target_ip / ip / host; fall back to configured public IP,
        # then the phone's detected LAN IP.
        target_ip = payload.target_ip or payload.ip or payload.host
        public_ip = _stun_public_ip()
        using_public = False
        if not target_ip and public_ip:
            target_ip = public_ip
            using_public = True
        # Get phone LAN IP if not provided
        if not target_ip:
            ip_proc = adb_shell(serial, "ip -4 addr show wlan0 2>/dev/null || ip -4 addr show ap0 2>/dev/null || ip route get 1.1.1.1 2>/dev/null", timeout=10)
            for line in (ip_proc.stdout or "").splitlines():
                if "inet " in line:
                    parts = line.strip().split()
                    for idx, p in enumerate(parts):
                        if p == "inet" and idx + 1 < len(parts):
                            cand = parts[idx + 1].split("/")[0].strip()
                            if _is_valid_ipv4(cand):
                                target_ip = cand
                                break
                elif "src " in line:
                    parts = line.strip().split()
                    for idx, p in enumerate(parts):
                        if p == "src" and idx + 1 < len(parts):
                            cand = parts[idx + 1].strip()
                            if _is_valid_ipv4(cand):
                                target_ip = cand
                                break
                if target_ip:
                    break

        if not target_ip:
            return {"ok": False, "error": "Could not determine STUN target IP (set STUN public IP or ensure phone has a LAN IP)"}
        
        # Build STUN Binding Request
        import socket
        import struct
        import random
        import time
        
        # STUN message: 20 bytes header
        # 0-1: Message Type (0x0001 = Binding Request)
        # 2-3: Message Length (0 for binding request)
        # 4-7: Magic Cookie (0x2112A442)
        # 8-19: Transaction ID (12 random bytes)
        msg_type = 0x0001
        msg_length = 0
        magic_cookie = 0x2112A442
        transaction_id = random.randbytes(12)
        
        request = struct.pack("!HHI12s", msg_type, msg_length, magic_cookie, transaction_id)
        
        # Send UDP packet and wait for response
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(2.0)
        
        try:
            sock.sendto(request, (target_ip, 3478))
            response, addr = sock.recvfrom(1024)
            sock.close()
            
            # Parse response
            if len(response) >= 20:
                resp_type, resp_length, resp_magic, resp_tid = struct.unpack("!HHI12s", response[:20])
                
                if resp_tid == transaction_id:
                    if resp_type == 0x0101:  # Binding Success Response
                        # Parse XOR-MAPPED-ADDRESS attribute if present
                        mapped_addr = "unknown"
                        if len(response) > 20:
                            # Simple attribute parsing for XOR-MAPPED-ADDRESS (0x0020)
                            attr_offset = 20
                            while attr_offset + 4 <= len(response):
                                attr_type, attr_len = struct.unpack("!HH", response[attr_offset:attr_offset+4])
                                if attr_type == 0x0020:  # XOR-MAPPED-ADDRESS
                                    if attr_offset + 4 + attr_len <= len(response):
                                        attr_val = response[attr_offset+4:attr_offset+4+attr_len]
                                        if attr_len >= 8:
                                            # family (1), port (2), address (4)
                                            family, port, addr_bytes = struct.unpack("!xBH4s", attr_val[:8])
                                            # XOR with magic cookie
                                            port ^= (magic_cookie >> 16) & 0xFFFF
                                            addr_xor = struct.unpack("!I", addr_bytes)[0] ^ magic_cookie
                                            mapped_ip = socket.inet_ntoa(struct.pack("!I", addr_xor))
                                            mapped_addr = f"{mapped_ip}:{port}"
                                attr_offset += 4 + attr_len
                                # Align to 4 bytes
                                attr_offset = (attr_offset + 3) & ~3
                        
                        return {
                            "ok": True,
                            "message": f"STUN binding response OK (mapped address {mapped_addr})",
                            "target_ip": target_ip, "used_public_ip": using_public,
                            "mapped_address": mapped_addr,
                            "response_type": hex(resp_type),
                        }
                    elif resp_type == 0x0111:  # Binding Error Response
                        return {
                            "ok": False,
                            "error": f"STUN Binding Error Response (type 0x0111) from {addr[0]}:{addr[1]}",
                            "target_ip": target_ip, "used_public_ip": using_public,
                        }
                    else:
                        return {
                            "ok": False,
                            "error": f"Unexpected STUN response type 0x{resp_type:04x} from {addr[0]}:{addr[1]}",
                            "target_ip": target_ip, "used_public_ip": using_public,
                        }
                else:
                    return {
                        "ok": False,
                        "error": f"Transaction ID mismatch (received from {addr[0]}:{addr[1]})",
                        "target_ip": target_ip, "used_public_ip": using_public,
                    }
            else:
                return {
                    "ok": False,
                    "error": f"Response too short ({len(response)} bytes) from {addr[0]}:{addr[1]}",
                    "target_ip": target_ip, "used_public_ip": using_public,
                }
        except socket.timeout:
            if using_public:
                hint = "Public STUN address not reachable on UDP 3478; check WAN port forwarding/firewall or clear the public IP setting."
            else:
                hint = "Phone not reachable on UDP 3478 from this PC; check same Wi-Fi/AP isolation."
            return {
                "ok": False,
                "error": f"STUN test timeout: no response from {target_ip}:3478 within 2s. {hint}",
                "target_ip": target_ip, "used_public_ip": using_public,
            }
        except Exception as e:
            return {
                "ok": False,
                "error": f"STUN test error: {e}",
                "target_ip": target_ip, "used_public_ip": using_public,
            }
    
    return await asyncio.to_thread(_work)


def _build_revert_script(req: GenieRevertRequest) -> str:
    """Generate the Termux-side revert script.

    The installer snapshots the original Termux package list and the bootstrap script
    records whether termux.properties already existed. This script uses that state so
    Revert removes only what ADB Toolbox added.
    """
    lines = [
        "#!/data/data/com.termux/files/usr/bin/bash",
        "export PATH=$PREFIX/bin:$PATH",
        'LOG_DIR="$HOME/.adb_toolbox_genieacs"',
        'LOG="$LOG_DIR/revert.log"',
        'mkdir -p "$LOG_DIR" 2>/dev/null || true',
        'touch "$LOG" 2>/dev/null || true',
        'chmod 666 "$LOG" 2>/dev/null || true',
        'if command -v tee >/dev/null 2>&1; then exec > >(tee -a "$LOG") 2>&1; else exec >> "$LOG" 2>&1; fi',
        'set +e',
        'STATE_DIR="$HOME/.adb_toolbox_genieacs/state"',
        'echo "=== ADB Toolbox Full Revert Started at $(date) ==="',
        'echo "Log file: $LOG"',
        'echo "Releasing Termux wake lock (if held)..."; termux-wake-unlock 2>/dev/null || true',
    ]

    if req.revert_stun:
        # Remove the GenieACS-side STUN config/provision/preset before services
        # are stopped (MongoDB must still be running). The JS is base64-encoded
        # so it cannot be mangled by the nested Termux/proot shell layers.
        stun_cleanup_b64 = (
            "ZGIuY29uZmlnLmRlbGV0ZU9uZSh7X2lkOiAiY3dtcC51ZHBDb25uZWN0aW9uUmVxdWVzdFBvcnQifSk7"
            "IGRiLnByb3Zpc2lvbnMuZGVsZXRlT25lKHtfaWQ6ICJyZWZyZXNoX3N0dW4ifSk7"
            "IGRiLnByZXNldHMuZGVsZXRlT25lKHtfaWQ6ICJzdHVuX3JlZnJlc2gifSk7"
        )
        lines += [
            'echo "Removing GenieACS STUN config/provision/preset (best effort)..."',
            'if command -v proot-distro >/dev/null 2>&1; then',
            f'  proot-distro login ubuntu -- bash -lc "echo {stun_cleanup_b64} | base64 -d > /tmp/adb_toolbox_stun_cleanup.js && mongosh --quiet genieacs /tmp/adb_toolbox_stun_cleanup.js" 2>/dev/null || echo "WARN: could not remove GenieACS STUN config (GenieACS may be stopped/uninstalled)."',
            'fi',
        ]

    if req.stop_services:
        lines += [
            'echo "[1/6] Stopping GenieACS services (best effort)..."',
            'if command -v proot-distro >/dev/null 2>&1; then',
            "  proot-distro login ubuntu -- bash -lc 'if [ -x /opt/genieacs/stop.sh ]; then /opt/genieacs/stop.sh; else pkill -f genieacs-; pkill -x mongod; fi' 2>/dev/null || true",
            'fi',
            'pkill -f "genieacs-" 2>/dev/null || true',
            '# Kill the persistent proot keeper so proot-distro remove does not block on its lock.',
            'KEEPER_PID_FILE="$LOG_DIR/genieacs-session.pid"',
            'if [ -f "$KEEPER_PID_FILE" ]; then',
            '  keeper_pid=$(cat "$KEEPER_PID_FILE" 2>/dev/null || true)',
            '  if [ -n "$keeper_pid" ]; then',
            '    kill "$keeper_pid" 2>/dev/null || true',
            '    sleep 1',
            '    kill -9 "$keeper_pid" 2>/dev/null || true',
            '  fi',
            '  rm -f "$KEEPER_PID_FILE" 2>/dev/null || true',
            'fi',
        ]
    else:
        lines += ['echo "[1/6] Skipping service stop."']

    if req.uninstall_genieacs:
        if req.uninstall_mode == "proot":
            lines += [
                'echo "[2/6] Removing Ubuntu proot distro (removes all apt/npm/MongoDB/GenieACS files)..."',
                'if command -v proot-distro >/dev/null 2>&1; then',
                '  proot-distro remove ubuntu || echo "WARN: failed to remove ubuntu proot distro (it may not exist)."',
                'else',
                '  echo "proot-distro not found; nothing to remove."',
                'fi',
            ]
        else:
            lines += [
                'echo "[2/6] Removing GenieACS app, data and logs from Ubuntu proot (keeping distro)..."',
                'if command -v proot-distro >/dev/null 2>&1; then',
                "  proot-distro login ubuntu -- bash -lc 'npm uninstall -g genieacs >/dev/null 2>&1 || true; rm -rf /opt/genieacs /var/log/genieacs /var/log/mongodb.log /data/db; echo GenieACS app, data and logs removed' 2>/dev/null || echo \"WARN: unable to clean GenieACS inside proot.\"",
                'else',
                '  echo "proot-distro not found; nothing to remove."',
                'fi',
            ]
    else:
        lines += ['echo "[2/6] Skipping GenieACS uninstall."']

    if req.revert_bootstrap:
        lines += [
            'echo "[3/6] Reverting Termux bootstrap (allow-external-apps)..."',
            'PROPS="$HOME/.termux/termux.properties"',
            'PREEXISTING=""',
            'EXISTED=""',
            'if [ -f "$STATE_DIR/bootstrap_line_preexisting" ]; then PREEXISTING=$(cat "$STATE_DIR/bootstrap_line_preexisting" 2>/dev/null); fi',
            'if [ -f "$STATE_DIR/bootstrap_props_existed" ]; then EXISTED=$(cat "$STATE_DIR/bootstrap_props_existed" 2>/dev/null); fi',
            'if [ "$PREEXISTING" = "1" ]; then',
            '  echo "allow-external-apps=true existed before ADB Toolbox; leaving it enabled."',
            'elif [ -f "$PROPS" ]; then',
            '  tmp="$PROPS.adb_toolbox_tmp"',
            '  grep -v "^allow-external-apps=true$" "$PROPS" > "$tmp" 2>/dev/null || true',
            '  mv "$tmp" "$PROPS" 2>/dev/null || true',
            '  if [ "$EXISTED" = "0" ] && [ ! -s "$PROPS" ]; then',
            '    rm -f "$PROPS" 2>/dev/null || true',
            '    rmdir "$HOME/.termux" 2>/dev/null || true',
            '    echo "Removed bootstrap-created termux.properties."',
            '  else',
            '    echo "Removed allow-external-apps=true from termux.properties."',
            '  fi',
            'else',
            '  echo "No termux.properties found; nothing to revert."',
            'fi',
            'termux-reload-settings 2>/dev/null || true',
        ]
    else:
        lines += ['echo "[3/6] Skipping Termux bootstrap revert."']

    if req.revert_stun:
        lines += [
            'echo "[4/6] Reverting STUN (cleanup external stun_server.py if present)..."',
            '# Remove any stale external stun_server.py so UDP 3478 is free for GenieACS cwmp',
            'rm -f "/data/data/com.termux/files/home/stun_server.py"',
            'rm -f "$LOG_DIR/stun.pid" "$LOG_DIR/stun.log"',
            '# GenieACS native STUN (cwmp) is managed by start.sh; do not stop it here.',
            'echo "STUN revert complete (GenieACS native STUN unchanged)"',
        ]
    else:
        lines += ['echo "[4/6] Skipping STUN revert."']

    if req.remove_termux_packages:
        lines += [
            'echo "[4/6] Removing Termux packages that the installer added (only newly-added packages)..."',
            'EXPLICIT="proot-distro proot nodejs-lts curl wget git ca-certificates openssl-tool"',
            'ADDED="$STATE_DIR/termux_packages_added.txt"',
            'if [ ! -s "$ADDED" ] && [ -s "$STATE_DIR/termux_packages_before.txt" ]; then',
            '  dpkg-query -W -f="${Package}\\n" 2>/dev/null | sort -u > /tmp/adb_toolbox_current_pkgs.txt',
            '  comm -13 "$STATE_DIR/termux_packages_before.txt" /tmp/adb_toolbox_current_pkgs.txt > "$ADDED" 2>/dev/null || true',
            'fi',
            'TO_REMOVE=""',
            'for p in $EXPLICIT; do',
            '  if [ -s "$ADDED" ] && grep -qx "$p" "$ADDED"; then TO_REMOVE="$TO_REMOVE $p"; fi',
            'done',
            'if [ -n "$TO_REMOVE" ]; then',
            '  echo "Removing:$TO_REMOVE"',
            '  pkg uninstall -y $TO_REMOVE 2>/dev/null || echo "WARN: some Termux packages could not be removed."',
            'else',
            '  echo "No installer-added Termux packages to remove (snapshot unavailable or nothing new)."',
            'fi',
        ]
    else:
        lines += ['echo "[4/6] Skipping Termux package removal."']

    if req.remove_staged_files:
        lines += [
            'echo "[5/6] Removing Termux cache, state and logs..."',
            'rm -rf "$HOME/.adb_toolbox_genieacs" 2>/dev/null || true',
            'rm -rf /sdcard/Download/adb_toolbox_genieacs 2>/dev/null || true',
            'echo "Removed Termux HOME cache/state and shared-storage staging."',
        ]
    else:
        lines += ['echo "[5/6] Keeping Termux cache/state/logs."']

    lines += [
        'echo "[6/6] Termux-side cleanup complete."',
        'echo "REVERT_DONE"',
        '',
    ]
    return "\n".join(lines)


def _restore_device_tweaks(serial: str) -> tuple[str, list[str]]:
    """Restore the settings captured before provisioning. Falls back to sane defaults."""
    def state(key: str) -> str:
        return _read_remote_file(serial, f"{GENIE_STATE_DIR}/{key}.txt").strip()

    phantom = state("phantom_procs")
    max_phantom = state("max_phantom")
    sync_disabled = state("sync_disabled")
    whitelisted = state("termux_whitelisted")
    stay_on = state("stay_on_while_plugged_in")
    have_state = any([phantom, max_phantom, sync_disabled, whitelisted, stay_on])

    applied: list[str] = []
    tweaked_profile = (
        phantom == "false"
        and max_phantom == "2147483647"
        and sync_disabled == "persistent"
    )
    if not have_state or tweaked_profile:
        # State is missing, or it was captured after our tweaks were applied
        # (older installer). Restore stock defaults rather than the tweaks.
        adb_shell(serial, "cmd deviceidle whitelist -com.termux", timeout=10)
        adb_shell(serial, "settings delete global settings_enable_monitor_phantom_procs", timeout=10)
        adb_shell(serial, "device_config put activity_manager max_phantom_processes 32", timeout=10)
        adb_shell(serial, "device_config set_sync_disabled_for_tests none", timeout=10)
        adb_shell(serial, "settings put global stay_on_while_plugged_in 0", timeout=10)
        reason = "snapshot contained ADB Toolbox tweaks" if tweaked_profile else "original state snapshot was missing"
        return f"ok (best-effort stock defaults; {reason})", applied

    if whitelisted == "0":
        adb_shell(serial, "cmd deviceidle whitelist -com.termux", timeout=10)
        applied.append("deviceidle whitelist")

    if phantom:
        if phantom in {"null", ""}:
            adb_shell(serial, "settings delete global settings_enable_monitor_phantom_procs", timeout=10)
        else:
            adb_shell(serial, f"settings put global settings_enable_monitor_phantom_procs {phantom}", timeout=10)
        applied.append("phantom procs")

    if max_phantom:
        if max_phantom in {"null", ""}:
            adb_shell(serial, "device_config delete activity_manager max_phantom_processes", timeout=10)
        else:
            adb_shell(serial, f"device_config put activity_manager max_phantom_processes {max_phantom}", timeout=10)
        applied.append("max phantom processes")

    if sync_disabled:
        if sync_disabled in {"null", ""}:
            adb_shell(serial, "device_config set_sync_disabled_for_tests none", timeout=10)
        else:
            adb_shell(serial, f"device_config set_sync_disabled_for_tests {sync_disabled}", timeout=10)
        applied.append("sync disabled mode")

    if stay_on:
        if stay_on in {"null", ""}:
            adb_shell(serial, "settings delete global stay_on_while_plugged_in", timeout=10)
        else:
            adb_shell(serial, f"settings put global stay_on_while_plugged_in {stay_on}", timeout=10)
        applied.append("stay on while plugged in")

    return "ok (restored original values: " + (", ".join(applied) if applied else "no changes needed") + ")", applied


@app.post("/api/genieacs/revert")
async def api_genieacs_revert(payload: GenieRevertRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)
    if payload.uninstall_mode not in {"proot", "app"}:
        raise HTTPException(status_code=400, detail="Invalid uninstall_mode")

    def _work() -> dict[str, Any]:
        result: dict[str, Any] = {"ok": True, "steps": {}, "warnings": []}

        if payload.remove_forwards:
            try:
                for port in ("3000", "7547", "7557", "7567"):
                    try:
                        run_adb(["forward", "--remove", f"tcp:{port}"], serial=serial, timeout=10)
                    except Exception:
                        pass
                result["steps"]["remove_forwards"] = "ok"
            except Exception as e:
                result["steps"]["remove_forwards"] = f"error: {e}"
                result["warnings"].append(f"remove_forwards: {e}")

        if payload.revert_device_tweaks:
            try:
                summary, _ = _restore_device_tweaks(serial)
                result["steps"]["revert_device_tweaks"] = summary
            except Exception as e:
                result["steps"]["revert_device_tweaks"] = f"error: {e}"
                result["warnings"].append(f"revert_device_tweaks: {e}")

        needs_termux = any([
            payload.stop_services,
            payload.uninstall_genieacs,
            payload.revert_bootstrap,
            payload.remove_termux_packages,
        ])
        completed = False
        if needs_termux:
            adb_shell(
                serial,
                "mkdir -p /data/local/tmp/adb_toolbox_genieacs && chmod 777 /data/local/tmp/adb_toolbox_genieacs; "
                ": > /data/local/tmp/adb_toolbox_genieacs/revert.log 2>/dev/null || true; "
                "chmod 666 /data/local/tmp/adb_toolbox_genieacs/revert.log 2>/dev/null || true",
                timeout=10,
            )
            script = _build_revert_script(payload)
            script_file = TOOLS_DIR / "revert_genieacs.sh"
            script_file.write_text(script, encoding="utf-8", newline="\n")
            res = _termux_run(serial, str(script_file), log_name="revert.log", action_label="revert", stage_name="revert.sh")
            result["steps"]["termux_revert"] = res
            if not res.get("ok", True):
                result["ok"] = False
                result["error"] = res.get("error", "Failed to start Termux revert command")
            else:
                started_at = time.time()
                deadline = started_at + 180
                text = ""
                started_marker = "=== ADB Toolbox Full Revert Started at"
                run_started = res.get("method") != "termux-input"
                unattended_bail = started_at + 18
                while time.time() < deadline:
                    text = _read_log_text(serial, "revert.log")
                    if started_marker in text:
                        run_started = True
                    if "REVERT_DONE" in text:
                        completed = True
                        break
                    if not run_started and time.time() >= unattended_bail:
                        break
                    time.sleep(2.0)
                result["log_tail"] = "\n".join(text.splitlines()[-200:])
                if not completed:
                    result["ok"] = False
                    if not run_started and res.get("manual_command"):
                        result["error"] = (
                            "Termux could not be driven over ADB. Paste this command in Termux to finish the revert: "
                            + res["manual_command"]
                        )
                    else:
                        result["error"] = "Termux revert did not finish. Keep Termux visible/unlocked and retry."
                    result["warnings"].append(result["error"])
        else:
            completed = True
            adb_shell(serial, "mkdir -p /data/local/tmp/adb_toolbox_genieacs && chmod 777 /data/local/tmp/adb_toolbox_genieacs", timeout=10)
            adb_shell(serial, "echo '=== ADB Toolbox Revert: no Termux-side steps selected ===' >> /data/local/tmp/adb_toolbox_genieacs/revert.log", timeout=10)
            result["steps"]["termux_revert"] = "skipped"

        if payload.remove_staged_files:
            if needs_termux and not completed:
                result["steps"]["remove_staged_files"] = "skipped (Termux revert incomplete; logs kept for retry)"
                result["warnings"].append("Staged files kept because the Termux revert did not finish.")
            else:
                try:
                    adb_shell(serial, "rm -rf /data/local/tmp/adb_toolbox_genieacs /sdcard/Download/adb_toolbox_genieacs", timeout=15)
                    result["steps"]["remove_staged_files"] = "ok"
                except Exception as e:
                    result["steps"]["remove_staged_files"] = f"error: {e}"
                    result["warnings"].append(f"remove_staged_files: {e}")
                # Remove generated PC-side helper scripts too.
                for name in (
                    "install_genieacs.sh",
                    "control_genieacs.sh",
                    "detect_public_ip.sh",
                    "health_genieacs.sh",
                    "revert_genieacs.sh",
                    "bootstrap_termux.sh",
                ):
                    try:
                        (TOOLS_DIR / name).unlink(missing_ok=True)
                    except Exception:
                        pass
        else:
            result["steps"]["remove_staged_files"] = "skipped"

        if result.get("ok", True):
            if result["warnings"]:
                result["message"] = "Full revert completed with warnings. See step details and log tail."
            else:
                result["message"] = "Full revert completed. Everything installed by ADB Toolbox was removed."
        else:
            result["message"] = result.get("error", "Revert incomplete.")
        return result

    return await asyncio.to_thread(_work)


def _parse_local_port_check(output: str, port: int) -> dict[str, Any]:
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    result: dict[str, Any] = {"listening": False, "local_connect": False, "details": lines[-12:]}
    port_token = f":{int(port)}"
    for ln in lines:
        up = ln.upper()
        if ln.startswith("LISTEN_") and str(port) in ln:
            result["listening"] = True
        if ln.startswith("LOCAL_OK_") and ln.endswith(str(port)):
            result["local_connect"] = True
        # Fallback: raw ss/netstat output line showing LISTEN on the port.
        if port_token in ln and ("LISTEN" in up or ln.startswith("tcp") or ln.startswith("udp")):
            # Avoid false positives from unrelated lines; require LISTEN-ish context.
            if "LISTEN" in up or "LISTEN" in ln:
                result["listening"] = True
    return result


@app.get("/api/genieacs/network-check")
async def api_genieacs_netcheck(serial: str, port: int = 7547) -> dict[str, Any]:
    serial = _need_device(serial)
    status = await api_genieacs_status(serial)
    public_ip = status["public_ip"]
    lan_ip = status["lan_ip"]
    wifi_mac = status["wifi_mac"]

    # 1) Check on the Samsung itself (same network as the port-forward target).
    # This answers: "is GenieACS actually listening on the phone LAN IP/port?"
    # It does NOT prove router WAN port-forwarding from the public internet.
    local_cmd = (
        f"PORT={int(port)}; "
        "if command -v ss >/dev/null 2>&1; then ss -ltn 2>/dev/null | grep \":$PORT\" && echo LISTEN_SS_$PORT || true; "
        "elif command -v netstat >/dev/null 2>&1; then netstat -ltn 2>/dev/null | grep \":$PORT\" && echo LISTEN_NETSTAT_$PORT || true; fi; "
        "if command -v curl >/dev/null 2>&1; then curl -s --max-time 2 http://127.0.0.1:$PORT/ >/dev/null 2>&1 && echo LOCAL_OK_$PORT || echo LOCAL_NO_$PORT; "
        "elif command -v wget >/dev/null 2>&1; then wget -qO- -T 2 http://127.0.0.1:$PORT/ >/dev/null 2>&1 && echo LOCAL_OK_$PORT || echo LOCAL_NO_$PORT; "
        "elif command -v nc >/dev/null 2>&1; then nc -z -w2 127.0.0.1 $PORT >/dev/null 2>&1 && echo LOCAL_OK_$PORT || echo LOCAL_NO_$PORT; "
        "else echo LOCAL_UNKNOWN_$PORT; fi"
    )
    try:
        local_proc = await asyncio.to_thread(adb_shell, serial, local_cmd, 12)
        local_out = (local_proc.stdout or "") + "\n" + (local_proc.stderr or "")
    except Exception as e:
        local_out = f"ERROR: {e}"
    local = _parse_local_port_check(local_out, port)
    local_ok = bool(local.get("local_connect") or local.get("listening"))

    # 1b) Reliable fallback on Samsung shells without ss/curl/wget/nc:
    # forward the port over ADB and connect to it from localhost. This still validates the
    # service listening on the phone's own loopback, independent of the VM's LAN/WAN.
    adb_forward_reachable = False
    adb_forward_error = ""
    try:
        await asyncio.to_thread(run_adb, ["forward", f"tcp:{port}", f"tcp:{port}"], serial=serial, timeout=10)
        import socket as _socket
        with _socket.create_connection(("127.0.0.1", port), timeout=3):
            adb_forward_reachable = True
    except Exception as e:
        adb_forward_error = str(e)
    if adb_forward_reachable:
        local_ok = True

    # 2) Optional VM/host-side reachability check for context only.
    # In this user's setup the VM is on a different network (e.g. libvirt NAT), so a failure here
    # does NOT mean the TM router port-forward is broken.
    host_reachable = False
    host_error = ""
    host_target = public_ip
    try:
        import socket
        # Avoid misleading "self-check" when public IP falls back to LAN IP in a different network.
        if host_target and host_target != lan_ip:
            with socket.create_connection((host_target, port), timeout=3):
                host_reachable = True
        else:
            host_error = "Skipped (public IP unavailable or same as LAN fallback)."
    except Exception as e:
        host_error = str(e)

    if local_ok:
        if public_ip and public_ip != lan_ip:
            message = (
                f"GenieACS is reachable on port {port} on the Samsung (LAN {lan_ip}). "
                f"PUBLIC WAN ACS URL: http://{public_ip}:{port}. "
                f"Router port-forward destination: {lan_ip}:{port} (Samsung LAN IP). "
                "The VM/host check to the public IP is cross-WAN context only; test router port-forwarding from an external network."
            )
        else:
            message = (
                f"GenieACS is reachable on port {port} on the Samsung (LAN {lan_ip}), but the phone's public WAN IP could not be detected (showing LAN fallback). "
                f"Router port-forward destination: {lan_ip}:{port} (Samsung LAN IP). "
                "Ensure the phone has internet access, then refresh the status."
            )
    else:
        message = (
            f"GenieACS does not appear to be listening on port {port} on the Samsung (LAN {lan_ip}). "
            f"Router port-forward destination (after it starts): {lan_ip}:{port} (Samsung LAN IP). "
            "Start GenieACS on the phone first, then test router port-forwarding from an external network."
        )

    return {
        "lan_ip": lan_ip,
        "public_ip": public_ip,
        "wifi_mac": wifi_mac,
        "reachable": local_ok,  # backward-compat for existing UI: now means "phone-side/local service reachable"
        "local_service_reachable": local_ok,
        "adb_forward_reachable": adb_forward_reachable,
        "adb_forward_error": adb_forward_error,
        "port_forward_target": f"{lan_ip}:{port}",
        "host_reachable": host_reachable,
        "host_check_target": host_target,
        "host_check_error": host_error,
        "public_ip_is_lan_fallback": bool(status.get("public_ip_is_lan_fallback")),
        "message": message,
        "details": {
            "local_check": local,
            "note": "Host/VM reachability is informational only when VM and phone are on different networks.",
        },
    }

@app.get("/api/genieacs/logs/stream")
async def api_genieacs_logs(serial: str, type: str = "install") -> StreamingResponse:
    serial = _need_device(serial)
    if type not in {"install", "runtime", "revert", "health"}:
        type = "install"
    log_name = f"{type}.log"

    async def generator() -> Any:
        yield f"data: {json.dumps({'line': f'--- Streaming {log_name} from device {serial} ---'})}\n\n"
        last_text = None
        last_source = None
        while True:
            try:
                source, content = await asyncio.to_thread(_read_log_source, serial, log_name)
                if source != last_source:
                    last_source = source
                    if source and source != "none":
                        yield f"data: {json.dumps({'line': f'--- Log source: {source} ---'})}\n\n"

                if content != last_text:
                    # Emit full content on first read or when file was rewritten/truncated.
                    if last_text is None or not content.startswith(last_text):
                        for line in content.splitlines():
                            yield f"data: {json.dumps({'line': line})}\n\n"
                    else:
                        delta = content[len(last_text):]
                        for line in delta.splitlines():
                            yield f"data: {json.dumps({'line': line})}\n\n"
                    last_text = content
            except Exception:
                pass
            await asyncio.sleep(2)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"}
    )

@app.get("/api/genieacs/devices")
async def api_genieacs_cpe_list(serial: str) -> dict[str, Any]:
    serial = _need_device(serial)
    import urllib.request
    devices = []
    try:
        req = urllib.request.urlopen("http://127.0.0.1:7557/devices?projection=_id,_lastInform,Device.DeviceInfo.Manufacturer,Device.DeviceInfo.ProductClass,InternetGatewayDevice.DeviceInfo.Manufacturer,InternetGatewayDevice.DeviceInfo.ProductClass", timeout=3)
        data = json.loads(req.read().decode("utf-8"))
        for d in data:
            dev_id = d.get("_id")
            last_inform = d.get("_lastInform")
            dev_info = d.get("Device", {}).get("DeviceInfo", {}) or d.get("InternetGatewayDevice", {}).get("DeviceInfo", {}) or {}
            devices.append({
                "_id": dev_id,
                "_lastInform": last_inform,
                "Manufacturer": dev_info.get("Manufacturer", {}).get("_value", "Unknown"),
                "ProductClass": dev_info.get("ProductClass", {}).get("_value", "Unknown"),
                "_ip": d.get("_ip", "—")
            })
    except Exception:
        pass
    return {"devices": devices}

@app.post("/api/genieacs/cpe-task")
async def api_genieacs_cpe_task(payload: GenieCpeTaskRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)
    device_id = payload.deviceId
    task = payload.task
    import urllib.request
    try:
        # Query the CPE's UDPConnectionRequestAddress to decide whether a
        # direct UDP connection request (?connection_request) can reach it.
        # Behind CGNAT this is usually empty, so we fall back to a plain
        # task that GenieACS delivers on the next Periodic Inform (CPE
        # initiates TCP to ACS on 7547, which works through CGNAT).
        nbi_path = f"/devices/{urllib.parse.quote(device_id)}?projection=Device.ManagementServer.UDPConnectionRequestAddress"
        nbi = _genieacs_nbi_request(serial, "GET", nbi_path)
        udp_addr = ""
        if nbi.get("ok") and nbi.get("data"):
            devices = nbi["data"] if isinstance(nbi["data"], list) else [nbi["data"]]
            for dev in devices:
                ms = dev.get("Device", {}).get("ManagementServer", {})
                ura = ms.get("UDPConnectionRequestAddress", {})
                if isinstance(ura, dict):
                    udp_addr = ura.get("_value", "") or ""
                break

        use_connection_request = bool(udp_addr.strip())

        if use_connection_request:
            url = f"http://127.0.0.1:7557/devices/{urllib.parse.quote(device_id)}/tasks?connection_request"
        else:
            url = f"http://127.0.0.1:7557/devices/{urllib.parse.quote(device_id)}/tasks"

        if task == "reboot":
            payload_data = json.dumps({"name": "reboot"}).encode("utf-8")
        else:
            payload_data = json.dumps({"name": "refreshObject", "objectName": ""}).encode("utf-8")

        req = urllib.request.Request(url, data=payload_data, headers={"Content-Type": "application/json"}, method="POST")
        try:
            res = urllib.request.urlopen(req, timeout=5)
            return {
                "ok": True,
                "status": res.status,
                "queued": use_connection_request is False,
                "message": "Task sent via connection request" if use_connection_request else "Task queued — will execute on next periodic inform",
                "udp_connection_request_address": udp_addr or None,
            }
        except urllib.error.HTTPError as e:
            # HTTP 202 "Device is offline" means GenieACS accepted the task
            # but the CPE is not currently connected; it will be delivered on
            # the next Periodic Inform.
            if e.code == 202 and not use_connection_request:
                return {
                    "ok": True,
                    "status": 202,
                    "queued": True,
                    "message": "Task queued — will execute on next periodic inform",
                    "udp_connection_request_address": udp_addr or None,
                }
            raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))





@app.get("/genieacs")
async def genieacs_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "tools" / "genieacs" / "index.html")


def main() -> None:
    global BIND_HOST, BIND_PORT
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Port (default: 8080)")
    parser.add_argument("--open", action="store_true", help="Open the dashboard in a browser")
    args = parser.parse_args()
    BIND_HOST = args.host
    BIND_PORT = args.port
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if args.open:
        threading.Timer(1.2, lambda: webbrowser.open(f"http://localhost:{args.port}")).start()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
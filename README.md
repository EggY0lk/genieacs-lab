# genieacs-lab

![Python](https://img.shields.io/badge/python-3776AB?style=flat-square&labelColor=1a1b26&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/fastapi-009688?style=flat-square&labelColor=1a1b26&logo=fastapi&logoColor=white)
![Tailwind](https://img.shields.io/badge/tailwindcss-06B6D4?style=flat-square&labelColor=1a1b26&logo=tailwindcss&logoColor=white)
![Node.js](https://img.shields.io/badge/node.js-339933?style=flat-square&labelColor=1a1b26&logo=nodedotjs&logoColor=white)
![ADB](https://img.shields.io/badge/adb-4285F4?style=flat-square&labelColor=1a1b26&logo=android&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-7aa2f7?style=flat-square&labelColor=1a1b26)

A standalone local dashboard that provisions and runs GenieACS (TR-069 / CWMP) on an Android / Samsung phone entirely over ADB.

The dashboard runs locally at `http://127.0.0.1:8080/genieacs`.

## Features

- **1-Click Install & Provision** — installs PRoot Ubuntu, Node.js 20 LTS, MongoDB 7, and GenieACS on the phone over ADB
- Commands are **typed into the visible Termux terminal**, so you can watch exactly what runs (no root, no hidden shell)
- **Start / Stop / Restart** the GenieACS daemons from the WebGUI
- **Copy cards** for Samsung LAN IP, LAN ACS URL, Public WAN ACS URL, and Wi-Fi MAC (for static DHCP reservations)
- Automatic public WAN IP detection (multiple providers, IPv4-only)
- **ADB port tunnels** for the UI and services (no router changes needed from the laptop)
- **Port 7547 reachability** test for WAN port-forward verification
- **Live logs** for install, runtime, and revert
- **Health check** across Termux packages, Ubuntu PRoot, MongoDB, GenieACS binaries, processes, listening ports, and ADB tunnels
- **Full revert** to the phone's original state
- **Connected CPE table** — list registered routers / ONTs and trigger tasks such as reboot or refresh
- **GenieACS native STUN** (`GENIEACS_STUN_PORT=3478`) — no external `stun_server.py`; UDP 3478 stays free for GenieACS

## Requirements

- Python 3.10+
- Windows, Linux, or macOS
- Android phone(s) with **Developer options → USB debugging** enabled
- **Termux installed from [F-Droid](https://f-droid.org/packages/com.termux/)** (the Google Play build is not supported — it has no usable package repo)
- Internet access on the host for the one-time ADB download, and on the phone for GenieACS provisioning

## Quick start

Run these commands from the project folder (the one containing `server.py`).

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe server.py --open
```

### Linux / macOS

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python server.py --open
```

Open <http://127.0.0.1:8080/genieacs>. Add `--host 0.0.0.0` to expose it on your LAN — **trusted networks only**, there is no authentication.

## Usage

1. Open <http://127.0.0.1:8080/genieacs>.
2. Select the phone → **1-Click Install & Provision** → keep Termux open/unlocked with the shell prompt focused → **Check Health** → **Open GenieACS UI**.

## Security

- Binds to `127.0.0.1` by default, no authentication (`--host 0.0.0.0` for trusted LAN only)
- Inputs validated via Pydantic models
- ADB commands executed via `subprocess` with argument arrays (no shell interpolation)

## License

MIT. See [LICENSE](LICENSE).

#!/usr/bin/env python3
"""Colector de metricas para OLT VSOL.

Se conecta por SSH cada N segundos, ejecuta un set de comandos de diagnostico
y guarda el resultado en CSV para poder ver la evolucion en el tiempo.

Uso:
    cp .env.example .env      # y rellenar credenciales
    pip install -r requirements.txt
    python olt_monitor.py              # corre indefinidamente
    python olt_monitor.py --once       # una sola muestra, imprime en pantalla
    python olt_monitor.py --raw        # guarda ademas la salida cruda
"""

import argparse
import csv
import os
import re
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from netmiko import ConnectHandler
from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException

# Comandos que se intentan para cada metrica. Se prueban en orden y se usa el
# primero que devuelva algo util: la CLI de VSOL varia bastante entre modelos
# (V1600D, V1600G, V2724) y entre versiones de firmware.
COMMAND_CANDIDATES = {
    "cpu": ["show cpu", "show cpu-utilization", "show processes cpu", "show system resource"],
    "memory": ["show memory", "show memory-utilization"],
    "users": ["show users", "show user"],
    "mac_count": ["show mac-address-table count", "show mac address-table count"],
    "onu_state": ["show onu state", "show pon onu-state"],
    "interfaces": ["show interface brief", "show interface counters"],
}

CSV_FIELDS = [
    "timestamp",
    "cpu_pct",
    "mem_pct",
    "sessions",
    "mac_entries",
    "onu_online",
    "onu_offline",
    "collect_ms",
    "error",
]


class Collector:
    def __init__(self, cfg):
        self.cfg = cfg
        self.conn = None
        # Comando que funciono la primera vez, para no reintentar la lista completa.
        self.resolved = {}

    # ---------------------------------------------------------------- conexion

    def connect(self):
        params = {
            "device_type": self.cfg["device_type"],
            "host": self.cfg["host"],
            "port": self.cfg["port"],
            "username": self.cfg["user"],
            "password": self.cfg["password"],
            "fast_cli": False,
            "conn_timeout": 20,
        }
        if self.cfg["enable"]:
            params["secret"] = self.cfg["enable"]

        self.conn = ConnectHandler(**params)
        if self.cfg["enable"]:
            self.conn.enable()
        # Evita que la paginacion corte la salida. No todos los modelos lo aceptan.
        for cmd in ("terminal length 0", "screen-length 0 temporary"):
            try:
                self.conn.send_command_timing(cmd)
                break
            except Exception:
                continue

    def disconnect(self):
        if self.conn:
            try:
                self.conn.disconnect()
            except Exception:
                pass
            self.conn = None

    def run(self, key):
        """Ejecuta el primer comando de la lista que devuelva salida utilizable."""
        if key in self.resolved:
            cmds = [self.resolved[key]] if self.resolved[key] else []
        else:
            cmds = COMMAND_CANDIDATES.get(key, [])

        for cmd in cmds:
            try:
                out = self.conn.send_command(cmd, read_timeout=30)
            except Exception:
                continue
            if out and not _looks_invalid(out):
                self.resolved[key] = cmd
                return out

        # Ningun comando sirvio: se recuerda para no volver a intentarlos.
        self.resolved.setdefault(key, None)
        return ""


def _looks_invalid(out):
    lowered = out.lower()
    markers = ("invalid input", "unknown command", "% error", "syntax error", "incomplete command")
    return any(m in lowered for m in markers)


# ------------------------------------------------------------------- parseo

def parse_cpu(text):
    """Extrae el porcentaje de CPU. Cubre los formatos VSOL mas comunes."""
    if not text:
        return None
    patterns = [
        r"cpu\s*(?:utilization|usage|used)?\s*[:=]?\s*(\d+(?:\.\d+)?)\s*%",
        r"(\d+(?:\.\d+)?)\s*%\s*(?:cpu|utilization|used)",
        r"five\s*seconds\s*[:=]\s*(\d+(?:\.\d+)?)\s*%",
        r"current\s*cpu\s*[:=]?\s*(\d+(?:\.\d+)?)",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return float(m.group(1))
    return None


def parse_mem(text):
    if not text:
        return None
    m = re.search(r"(?:memory|mem)\s*(?:utilization|usage|used)?\s*[:=]?\s*(\d+(?:\.\d+)?)\s*%",
                  text, re.IGNORECASE)
    if m:
        return float(m.group(1))
    # Formato "used: 123456  total: 654321"
    used = re.search(r"used\s*[:=]\s*(\d+)", text, re.IGNORECASE)
    total = re.search(r"total\s*[:=]\s*(\d+)", text, re.IGNORECASE)
    if used and total and int(total.group(1)):
        return round(int(used.group(1)) / int(total.group(1)) * 100, 2)
    return None


def parse_sessions(text):
    """Cuenta sesiones de gestion activas. Util para detectar fuerza bruta."""
    if not text:
        return None
    count = 0
    for line in text.splitlines():
        if re.search(r"\b(?:vty|con|ssh|telnet|web)\b", line, re.IGNORECASE):
            count += 1
    return count


def parse_mac_count(text):
    if not text:
        return None
    m = re.search(r"(\d+)", text.replace(",", ""))
    return int(m.group(1)) if m else None


def parse_onu(text):
    """Devuelve (online, offline) contando estados en la tabla de ONUs."""
    if not text:
        return None, None
    lowered = text.lower()
    online = len(re.findall(r"\b(?:online|up|working|active)\b", lowered))
    offline = len(re.findall(r"\b(?:offline|down|los|dying[- ]?gasp|deregister)\b", lowered))
    if online == 0 and offline == 0:
        return None, None
    return online, offline


# ------------------------------------------------------------------- muestreo

def sample(collector, save_raw=False, outdir=None):
    started = time.monotonic()
    row = {f: "" for f in CSV_FIELDS}
    row["timestamp"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    try:
        if collector.conn is None:
            collector.connect()

        cpu_txt = collector.run("cpu")
        mem_txt = collector.run("memory")
        users_txt = collector.run("users")
        mac_txt = collector.run("mac_count")
        onu_txt = collector.run("onu_state")
        intf_txt = collector.run("interfaces") if save_raw else ""

        row["cpu_pct"] = _fmt(parse_cpu(cpu_txt))
        row["mem_pct"] = _fmt(parse_mem(mem_txt))
        row["sessions"] = _fmt(parse_sessions(users_txt))
        row["mac_entries"] = _fmt(parse_mac_count(mac_txt))
        online, offline = parse_onu(onu_txt)
        row["onu_online"] = _fmt(online)
        row["onu_offline"] = _fmt(offline)

        if save_raw and outdir:
            _write_raw(outdir, row["timestamp"],
                       {"cpu": cpu_txt, "memory": mem_txt, "users": users_txt,
                        "mac": mac_txt, "onu": onu_txt, "interfaces": intf_txt})

    except (NetmikoAuthenticationException, NetmikoTimeoutException) as exc:
        row["error"] = f"{type(exc).__name__}: {exc}".replace("\n", " ")[:200]
        collector.disconnect()
    except Exception as exc:  # la sesion pudo morir a media captura
        row["error"] = f"{type(exc).__name__}: {exc}".replace("\n", " ")[:200]
        collector.disconnect()

    row["collect_ms"] = int((time.monotonic() - started) * 1000)
    return row


def _fmt(value):
    return "" if value is None else value


def _write_raw(outdir, stamp, blocks):
    safe = stamp.replace(":", "").replace("-", "")
    path = Path(outdir) / "raw" / f"{safe}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for name, text in blocks.items():
            fh.write(f"===== {name} =====\n{text}\n\n")


# ---------------------------------------------------------------------- main

def load_config():
    load_dotenv()
    missing = [k for k in ("OLT_HOST", "OLT_USER", "OLT_PASS") if not os.getenv(k)]
    if missing:
        sys.exit(f"Faltan variables en .env: {', '.join(missing)}. "
                 f"Copia .env.example a .env y rellenalo.")
    return {
        "host": os.getenv("OLT_HOST"),
        "port": int(os.getenv("OLT_PORT", "22")),
        "user": os.getenv("OLT_USER"),
        "password": os.getenv("OLT_PASS"),
        "enable": os.getenv("OLT_ENABLE") or "",
        "device_type": os.getenv("OLT_DEVICE_TYPE", "cisco_ios"),
        "interval": int(os.getenv("INTERVAL", "60")),
        "outdir": os.getenv("OUTDIR", "data"),
    }


def main():
    ap = argparse.ArgumentParser(description="Colector de metricas para OLT VSOL")
    ap.add_argument("--once", action="store_true", help="una sola muestra y salir")
    ap.add_argument("--raw", action="store_true", help="guardar tambien la salida cruda")
    ap.add_argument("--interval", type=int, help="segundos entre muestras (pisa el .env)")
    args = ap.parse_args()

    cfg = load_config()
    interval = args.interval or cfg["interval"]
    outdir = Path(cfg["outdir"])
    outdir.mkdir(parents=True, exist_ok=True)
    csv_path = outdir / f"olt_{datetime.now().strftime('%Y%m%d')}.csv"

    collector = Collector(cfg)
    running = {"on": True}

    def stop(signum, frame):
        running["on"] = False
        print("\nDeteniendo...", flush=True)

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    write_header = not csv_path.exists()
    with csv_path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        if write_header:
            writer.writeheader()

        while running["on"]:
            row = sample(collector, save_raw=args.raw, outdir=outdir)
            writer.writerow(row)
            fh.flush()

            status = (f"{row['timestamp']}  cpu={row['cpu_pct'] or '?'}%  "
                      f"mem={row['mem_pct'] or '?'}%  sesiones={row['sessions'] or '?'}  "
                      f"macs={row['mac_entries'] or '?'}  "
                      f"onu={row['onu_online'] or '?'}/{row['onu_offline'] or '?'}")
            if row["error"]:
                status += f"  ERROR: {row['error']}"
            print(status, flush=True)

            if args.once or not running["on"]:
                break
            # Espera troceada para que Ctrl-C responda rapido.
            for _ in range(interval):
                if not running["on"]:
                    break
                time.sleep(1)

    collector.disconnect()
    print(f"Datos en: {csv_path}")


if __name__ == "__main__":
    main()

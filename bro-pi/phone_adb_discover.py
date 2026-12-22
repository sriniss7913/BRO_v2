"""Auto-discover the Galaxy S24 wireless-debugging ADB port.

Android picks a random port (30000-49999) each time Wireless debugging is
toggled. This module scans the phone's Tailscale/LAN IP for open TCP ports,
tries `adb connect` on each, and on success updates .env PHONE_ADB_TARGET.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from pathlib import Path

PORT_MIN = 30000
PORT_MAX = 50000
ENV_PATH = Path(__file__).resolve().parent / ".env"


def _adb_bin() -> str:
    return shutil.which("adb") or "adb"


async def _probe(host: str, port: int, timeout: float = 0.6) -> int | None:
    try:
        fut = asyncio.open_connection(host, port)
        reader, writer = await asyncio.wait_for(fut, timeout=timeout)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return port
    except Exception:
        return None


async def _scan(host: str, lo: int, hi: int, concurrency: int = 600) -> list[int]:
    sem = asyncio.Semaphore(concurrency)
    found: list[int] = []

    async def worker(p: int) -> None:
        async with sem:
            r = await _probe(host, p)
            if r:
                found.append(r)

    await asyncio.gather(*(worker(p) for p in range(lo, hi + 1)))
    return sorted(found)


def _adb_devices() -> list[str]:
    out = subprocess.run([_adb_bin(), "devices"], capture_output=True, text=True, timeout=10).stdout
    return [ln.split("\t")[0].strip() for ln in out.splitlines()[1:] if "\tdevice" in ln]


def _try_connect(host: str, port: int) -> bool:
    ep = f"{host}:{port}"
    subprocess.run([_adb_bin(), "connect", ep], capture_output=True, text=True, timeout=10)
    return ep in _adb_devices()


def _update_env(ep: str) -> None:
    try:
        txt = ENV_PATH.read_text()
        if re.search(r"^PHONE_ADB_TARGET=.*$", txt, flags=re.M):
            txt = re.sub(r"^PHONE_ADB_TARGET=.*$", f"PHONE_ADB_TARGET={ep}", txt, flags=re.M)
        else:
            txt = txt.rstrip("\n") + f"\nPHONE_ADB_TARGET={ep}\n"
        ENV_PATH.write_text(txt)
    except Exception:
        pass


def discover(host: str, lo: int = PORT_MIN, hi: int = PORT_MAX) -> str | None:
    """Scan host for the wireless-debugging port. Returns 'host:port' or None."""
    ports = asyncio.run(_scan(host, lo, hi))
    for p in ports:
        if _try_connect(host, p):
            ep = f"{host}:{p}"
            _update_env(ep)
            return ep
    return None


if __name__ == "__main__":
    import sys
    h = sys.argv[1] if len(sys.argv) > 1 else os.getenv("PHONE_ADB_TARGET", "100.78.190.60:34695").split(":")[0]
    ep = discover(h)
    print("FOUND", ep) if ep else print("NOT_FOUND")

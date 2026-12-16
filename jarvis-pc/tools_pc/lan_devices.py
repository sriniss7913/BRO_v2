"""Local Wi-Fi subnet ARP scan, port check, and optional ONVIF discovery."""

from __future__ import annotations

import re
import socket
import subprocess
from typing import Any


_ARP_LINE_RE = re.compile(
    r"^\s*(\d{1,3}(?:\.\d{1,3}){3})\s+([0-9a-fA-F:-]{11,17})\s+(\w+)"
)


class LanDeviceTools:
    """Discovers local LAN devices, checks ports, and probes ONVIF cameras."""

    def arp_scan(self) -> list[dict[str, str]]:
        """Parse the local Windows ARP table (`arp -a`) for active LAN hosts."""
        proc = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=10, check=False)
        devices: list[dict[str, str]] = []
        for line in proc.stdout.splitlines():
            match = _ARP_LINE_RE.match(line)
            if match:
                ip, mac, kind = match.groups()
                if not ip.startswith("224.") and not ip.startswith("239.") and ip != "255.255.255.255":
                    devices.append({"ip": ip, "mac": mac.replace("-", ":").lower(), "type": kind})
        return devices

    def check_port(self, host: str, port: int, timeout_sec: float = 1.5) -> dict[str, Any]:
        """Check whether a TCP port is open on a LAN host."""
        try:
            with socket.create_connection((host, int(port)), timeout=timeout_sec):
                return {"host": host, "port": int(port), "open": True}
        except OSError:
            return {"host": host, "port": int(port), "open": False}

    def discover_onvif_devices(self, timeout_sec: float = 2.0) -> list[dict[str, str]]:
        """Send a WS-Discovery UDP multicast probe for ONVIF-capable Wi-Fi cameras."""
        probe_payload = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
            'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
            'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
            "<e:Header>"
            "<w:MessageID>uuid:jarvis-onvif-probe</w:MessageID>"
            "<w:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>"
            "<w:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>"
            "</e:Header>"
            "<e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body>"
            "</e:Envelope>"
        ).encode("utf-8")

        results: list[dict[str, str]] = []
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.settimeout(timeout_sec)
        try:
            sock.sendto(probe_payload, ("239.255.255.250", 3702))
            while True:
                try:
                    data, addr = sock.recvfrom(65535)
                except socket.timeout:
                    break
                text = data.decode("utf-8", errors="ignore")
                xaddrs = re.findall(r"<[^:>]*:XAddrs[^>]*>([^<]+)</", text)
                results.append({"ip": addr[0], "xaddrs": xaddrs[0] if xaddrs else ""})
        except OSError:
            pass
        finally:
            sock.close()
        return results

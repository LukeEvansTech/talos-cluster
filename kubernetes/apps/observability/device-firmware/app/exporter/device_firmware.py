"""Firmware versions of LAN devices that publish them without a sign-in.

Serves the results on /metrics, so Firmwatch can read each device's installed
version from Prometheus.

Each sweep asks every address in DEVICE_FIRMWARE_SUBNET for three public pages:
- JetKVM: /metrics, the jetkvm_build_info series. A unit that protects its
  metrics answers 401 and is skipped.
- SMLIGHT coordinators: /ha_info, the JSON Home Assistant's integration reads.
- Sonos: :1400/xml/device_description.xml.

The leases are not reserved, so devices are found by asking, not listed, and named
by a hardware id where the page gives one (SMLIGHT's MAC, Sonos's RINCON id). A
JetKVM's metrics carry none, so a JetKVM is named by its address. It never signs
in to anything.
"""

from __future__ import annotations

import html
import http.server
import ipaddress
import json
import os
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

SUBNET = os.environ["DEVICE_FIRMWARE_SUBNET"]
EVERY_S = int(os.environ.get("DEVICE_FIRMWARE_EVERY_S", "900"))
PORT = int(os.environ.get("METRICS_PORT", "9186"))
TIMEOUT_S = 2
PAGE = b""  # the last sweep's rendering; empty until the first sweep finishes
SWEPT = time.time()  # when PAGE was last refreshed
# A sweep takes about 20 s; past this, the sweeper has died or hung.
STALE_S = 2 * EVERY_S + 300


def get(url: str) -> str:
    """Fetch a page from a LAN device."""
    # Only http:// URLs built below from addresses in SUBNET.
    with urllib.request.urlopen(url, timeout=TIMEOUT_S) as r:  # nosec B310
        return r.read(262144).decode("utf-8", "replace")


def jetkvm(ip: str) -> dict | None:
    """A JetKVM's version from its Prometheus metrics."""
    m = re.search(
        r'^jetkvm_build_info\{[^}]*\bversion="([^"]+)"',
        get(f"http://{ip}/metrics"),
        re.M,
    )
    return m and {"kind": "jetkvm", "device": ip, "model": "JetKVM", "version": m[1]}


def smlight(ip: str) -> dict | None:
    """An SMLIGHT coordinator's model and version from its Home Assistant info."""
    info = json.loads(get(f"http://{ip}/ha_info"))["Info"]
    return {
        "kind": "smlight",
        # Default hostnames are the model name: the MAC keeps units apart.
        "device": f"{info.get('hostname', '')} {info.get('MAC', ip)}".strip(),
        "model": info["model"],
        "version": info["sw_version"],
    }


def sonos(ip: str) -> dict | None:
    """A Sonos player's model and version from its UPnP description."""
    xml = get(f"http://{ip}:1400/xml/device_description.xml")

    def field(tag: str) -> str:
        m = re.search(f"<{tag}>([^<]*)</{tag}>", xml)
        return html.unescape(m[1]) if m else ""

    if not field("displayVersion"):
        return None
    return {
        "kind": "sonos",
        # A stereo pair shares its room name: the RINCON id keeps them apart.
        "device": f"{field('roomName')} {field('UDN').removeprefix('uuid:') or ip}".strip(),
        "model": field("modelName"),
        "version": field("displayVersion"),
    }


def probe(ip: str) -> list[dict]:
    """Every reading one address answers."""
    found = []
    for reader in (jetkvm, smlight, sonos):
        try:
            if row := reader(ip):
                found.append(row)
        except Exception:  # pylint: disable=broad-exception-caught
            pass  # not that kind of device, or not answering
    return found


def escape(v: str) -> str:
    """Escape a Prometheus label value."""
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render(rows: list[dict], now: float) -> str:
    """The metrics page for one sweep."""
    lines = [
        "# HELP device_firmware_info Firmware a LAN device reports without a sign-in.",
        "# TYPE device_firmware_info gauge",
    ]
    for row in sorted(rows, key=lambda r: (r["kind"], r["device"])):
        labels = ",".join(f'{k}="{escape(str(v))}"' for k, v in row.items())
        lines.append(f"device_firmware_info{{{labels}}} 1")
    lines += [
        "# HELP device_firmware_sweep_timestamp_seconds When the last sweep finished.",
        "# TYPE device_firmware_sweep_timestamp_seconds gauge",
        f"device_firmware_sweep_timestamp_seconds {now:.0f}",
    ]
    return "\n".join(lines) + "\n"


def sweep() -> list[dict]:
    """Ask every address in the subnet."""
    hosts = [str(ip) for ip in ipaddress.ip_network(SUBNET).hosts()]
    with ThreadPoolExecutor(64) as pool:
        return [row for rows in pool.map(probe, hosts) for row in rows]


def sweeps() -> None:
    """Sweep forever, publishing each result."""
    global PAGE, SWEPT  # pylint: disable=global-statement
    while True:
        rows = sweep()
        PAGE, SWEPT = render(rows, time.time()).encode(), time.time()
        print(f"device-firmware: {len(rows)} devices", flush=True)
        time.sleep(EVERY_S)


class Handler(http.server.BaseHTTPRequestHandler):
    """Serves the last sweep's metrics page."""

    def do_GET(
        self,
    ):  # pylint: disable=invalid-name  # name is fixed by BaseHTTPRequestHandler
        """Serve the last sweep on /metrics."""
        if self.path != "/metrics":
            self.send_error(404)
            return
        if time.time() - SWEPT > STALE_S:
            # Fails the liveness probe, so the pod restarts rather than serve old versions.
            self.send_error(503, "sweep is stale")
            return
        body = PAGE
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # Scrapes and probes every minute would flood the log.
    def log_message(self, *_args):
        pass


def main() -> None:
    """Start sweeping and serve /metrics."""
    threading.Thread(target=sweeps, daemon=True).start()
    http.server.ThreadingHTTPServer(("", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()

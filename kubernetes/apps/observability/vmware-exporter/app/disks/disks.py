#!/usr/bin/env python3
"""Prometheus exporter for the firmware of every disk in every ESXi host.

pryorda/vmware_exporter reports datastores, not the disks under them, and the
hosts' BMCs list no drive firmware over Redfish. vCenter does: each host's
storage devices carry vendor, model and firmware revision. This reads them
read-only, with the same account as the main exporter, so a firmware watcher
can tell which drives are behind.

Runs beside vmware_exporter in its pod and image (Python 3.7, pyVmomi).
Configuration is by environment variable; see helmrelease.yaml.
"""

import http.server
import os
import socketserver
import ssl
import threading
import time

# pyVmomi ships in the vmware_exporter image this runs in, not in the lint environment.
from pyVim.connect import Disconnect, SmartConnect  # pylint: disable=import-error
from pyVmomi import vim  # pylint: disable=import-error

HOST = os.environ["VSPHERE_HOST"]
USER = os.environ["VSPHERE_USER"]
PASSWORD = os.environ["VSPHERE_PASSWORD"]
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9273"))
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL_SECONDS", "3600"))

STATE = {"disks": [], "last_success": 0.0, "failures": 0}
LOCK = threading.Lock()


def poll_once():
    """Read every host's disks once and store them; raise on any failure."""
    # vCenter presents its own untrusted VMCA certificate, as for the main exporter.
    unverified = ssl._create_unverified_context()  # pylint: disable=protected-access
    conn = SmartConnect(host=HOST, user=USER, pwd=PASSWORD, sslContext=unverified)
    try:
        view = conn.content.viewManager.CreateContainerView(conn.content.rootFolder, [vim.HostSystem], True)
        disks = []
        for host in view.view:
            # A host vCenter cannot reach has no config; skip it rather than fail every host.
            if host.config is None:
                continue
            name = host.name.split(".")[0]
            for lun in host.config.storageDevice.scsiLun:
                if lun.lunType != "disk":
                    continue
                disks.append(
                    {
                        "host": name,
                        "disk": lun.canonicalName,
                        "vendor": (lun.vendor or "").strip(),
                        "model": (lun.model or "").strip(),
                        "firmware": (lun.revision or "").strip(),
                    }
                )
        view.Destroy()
    finally:
        Disconnect(conn)
    with LOCK:
        STATE["disks"] = disks
        STATE["last_success"] = time.time()


def poller():
    """Poll forever. Never raise: a dead loop would look like unchanging firmware."""
    while True:
        try:
            poll_once()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            with LOCK:
                STATE["failures"] += 1
            # The type only: a vCenter fault can echo the host name.
            print("poll failed: " + type(exc).__name__, flush=True)
        time.sleep(POLL_INTERVAL)


def label(value):
    """Escape a label value for the text exposition format."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render():
    """Render the current state as a Prometheus text-format exposition."""
    with LOCK:
        s = dict(STATE)
    lines = [
        "# HELP vsphere_disk_poll_failures_total Failed reads of the hosts' disks from vCenter.",
        "# TYPE vsphere_disk_poll_failures_total counter",
        f"vsphere_disk_poll_failures_total {s['failures']}",
        "# HELP vsphere_disk_last_success_timestamp_seconds Last successful read from vCenter.",
        "# TYPE vsphere_disk_last_success_timestamp_seconds gauge",
        f"vsphere_disk_last_success_timestamp_seconds {s['last_success']}",
        "# HELP vsphere_host_disk_info A disk in an ESXi host, with its firmware revision.",
        "# TYPE vsphere_host_disk_info gauge",
    ]
    for d in s["disks"]:
        labels = ",".join(f'{k}="{label(v)}"' for k, v in sorted(d.items()))
        lines.append("vsphere_host_disk_info{" + labels + "} 1")
    return ("\n".join(lines) + "\n").encode()


class Handler(http.server.BaseHTTPRequestHandler):
    """Serve the exposition on /metrics and nothing else."""

    def do_GET(self):  # pylint: disable=invalid-name  # name is fixed by BaseHTTPRequestHandler
        """Handle a metrics scrape."""
        if self.path != "/metrics":
            self.send_response(404)
            self.end_headers()
            return
        body = render()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """Silence per-request logging."""


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Threaded HTTP server so a slow scrape cannot block the next."""

    daemon_threads = True


if __name__ == "__main__":
    threading.Thread(target=poller, daemon=True).start()
    Server(("", METRICS_PORT), Handler).serve_forever()

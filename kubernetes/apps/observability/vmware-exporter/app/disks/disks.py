#!/usr/bin/env python3
"""Prometheus exporter for what vCenter knows and the main exporter leaves out.

pryorda/vmware_exporter reports datastores, not the disks under them, and the
hosts' BMCs list no drive firmware over Redfish. vCenter does: each host's
storage devices carry vendor, model and firmware revision. This reads them
read-only, with the same account as the main exporter, so a firmware watcher
can tell which drives are behind.

The same read brings vCenter's triggered alarms and configuration issues, and
each host's vSAN health, HA state and NIC link speeds, for a health check.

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
from pyVmomi import vim, vmodl  # pylint: disable=import-error

HOST = os.environ["VSPHERE_HOST"]
USER = os.environ["VSPHERE_USER"]
PASSWORD = os.environ["VSPHERE_PASSWORD"]
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9273"))
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL_SECONDS", "300"))

STATE = {"disks": [], "health": [], "last_success": 0.0, "failures": 0}
LOCK = threading.Lock()


def host_health(host, name):
    """Return one connected host's health as (metric, labels, value) rows."""
    rows = []
    # All three are optional in vSphere, and each access is a fresh read: take them once.
    network, ha_state, vsan_system = host.config.network, host.runtime.dasHostState, host.configManager.vsanSystem
    for nic in network.pnic if network else []:
        speed = nic.linkSpeed.speedMb if nic.linkSpeed else 0
        rows.append(("vsphere_host_nic_link_speed_mbps", {"host": name, "nic": nic.device}, speed))
    if ha_state:
        rows.append(("vsphere_host_ha_state_info", {"host": name, "state": ha_state.state}, 1))
    if not vsan_system:
        return rows
    try:
        vsan = vsan_system.QueryHostStatus()
    except (vim.fault.VimFault, vmodl.RuntimeFault) as exc:
        # No row for this host: a reader must see "not read", never an old or a healthy value.
        print("vSAN status not read: " + type(exc).__name__, flush=True)
        return rows
    rows.append(("vsphere_host_vsan_healthy", {"host": name, "health": vsan.health}, int(vsan.health == "healthy")))
    rows.append(("vsphere_host_vsan_members", {"host": name}, len(vsan.memberUuid)))
    return rows


def alarm_rows(root):
    """Return every alarm vCenter has triggered; the value is when it started."""
    return [
        (
            "vsphere_triggered_alarm_timestamp_seconds",
            {
                "alarm": state.alarm.info.name,
                "entity": state.entity.name,
                "status": state.overallStatus,
                "acknowledged": str(bool(state.acknowledged)).lower(),
            },
            int(state.time.timestamp()),
        )
        for state in root.triggeredAlarmState
    ]


def issue_rows(entity, name):
    """Count an entity's configuration issues by kind."""
    kinds = [type(issue).__name__.split(".")[-1] for issue in entity.configIssue]
    return [("vsphere_config_issues", {"entity": name, "issue": k}, kinds.count(k)) for k in sorted(set(kinds))]


def poll_once():
    """Read the hosts' disks and health once and store them; raise on any failure."""
    # vCenter presents its own untrusted VMCA certificate, as for the main exporter.
    unverified = ssl._create_unverified_context()  # pylint: disable=protected-access
    conn = SmartConnect(host=HOST, user=USER, pwd=PASSWORD, sslContext=unverified)
    try:
        root = conn.content.rootFolder
        health = alarm_rows(root)
        view = conn.content.viewManager.CreateContainerView(root, [vim.ClusterComputeResource], True)
        for cluster in view.view:
            health += issue_rows(cluster, cluster.name)
        view.Destroy()
        view = conn.content.viewManager.CreateContainerView(root, [vim.HostSystem], True)
        disks = []
        for host in view.view:
            name = host.name.split(".")[0]
            health += issue_rows(host, name)
            # A host vCenter cannot reach has no config; skip it rather than fail every host.
            if host.config is None:
                continue
            health += host_health(host, name)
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
        STATE["health"] = health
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


HELP = {
    "vsphere_triggered_alarm_timestamp_seconds": "When an alarm now triggered in vCenter started.",
    "vsphere_config_issues": "Configuration issues vCenter shows on a host or cluster, by kind.",
    "vsphere_host_nic_link_speed_mbps": "Link speed of a host's physical NIC; 0 is down.",
    "vsphere_host_ha_state_info": "A host's vSphere HA state.",
    "vsphere_host_vsan_healthy": "Whether a host reports its vSAN node healthy.",
    "vsphere_host_vsan_members": "vSAN cluster members a host can see.",
}


def health_lines(rows):
    """Render health rows, each metric's samples together under its own header."""
    lines = []
    for metric, text in HELP.items():
        lines += [f"# HELP {metric} {text}", f"# TYPE {metric} gauge"]
        # Two alarms can share every label; one series may appear only once in an exposition.
        series = {}
        for name, labels, value in rows:
            if name == metric:
                key = ",".join(f'{k}="{label(v)}"' for k, v in sorted(labels.items()))
                series[key] = min(value, series.get(key, value))
        lines += [f"{metric}{{{key}}} {value}" for key, value in series.items()]
    return lines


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
    lines += health_lines(s["health"])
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

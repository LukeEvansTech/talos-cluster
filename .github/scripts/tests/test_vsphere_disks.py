"""Tests for the vSphere sidecar's health readings, with stand-ins for pyVmomi.

Run locally:  python3 -m unittest discover -s .github/scripts/tests
"""

from __future__ import annotations

import datetime
import importlib.util
import os
import types
import unittest
from pathlib import Path
from unittest import mock

EXPORTER = Path(__file__).resolve().parents[3] / "kubernetes/apps/observability/vmware-exporter/app/disks/disks.py"


class VimFault(Exception):
    """Stands in for vim.fault.VimFault."""


class RuntimeFault(Exception):
    """Stands in for vmodl.RuntimeFault."""


def load():
    """Import the sidecar without pyVmomi, which the lint and test machines lack."""
    ns = types.SimpleNamespace
    modules = {
        "pyVim": types.ModuleType("pyVim"),
        "pyVim.connect": mock.MagicMock(),
        "pyVmomi": ns(vim=ns(fault=ns(VimFault=VimFault)), vmodl=ns(RuntimeFault=RuntimeFault)),
    }
    env = {"VSPHERE_HOST": "vc", "VSPHERE_USER": "u", "VSPHERE_PASSWORD": "p"}
    with mock.patch.dict("sys.modules", modules), mock.patch.dict(os.environ, env):
        spec = importlib.util.spec_from_file_location("vsphere_disks", EXPORTER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


DISKS = load()


def host(query):
    """A host with one NIC up, one down, and the given vSAN query."""
    ns = types.SimpleNamespace
    nics = [ns(device="vmnic0", linkSpeed=ns(speedMb=100000)), ns(device="vmnic1", linkSpeed=None)]
    return ns(
        config=ns(network=ns(pnic=nics)),
        runtime=ns(dasHostState=ns(state="master")),
        configManager=ns(vsanSystem=ns(QueryHostStatus=query)),
    )


class HealthTest(unittest.TestCase):
    """What the health rows say, and what they leave out."""

    def test_healthy_host(self):
        """A healthy host has vSAN rows, and a NIC without a link reads 0."""
        status = types.SimpleNamespace(health="healthy", memberUuid=["a", "b", "c"])
        rows = {(m, labels.get("nic")): v for m, labels, v in DISKS.host_health(host(lambda: status), "h1")}
        self.assertEqual(rows[("vsphere_host_vsan_healthy", None)], 1)
        self.assertEqual(rows[("vsphere_host_vsan_members", None)], 3)
        self.assertEqual(rows[("vsphere_host_nic_link_speed_mbps", "vmnic1")], 0)

    def test_unread_vsan_is_absent(self):
        """A host whose vSAN state cannot be read gets no vSAN row, and keeps its NIC rows."""
        names = [row[0] for row in DISKS.host_health(host(mock.Mock(side_effect=VimFault)), "h1")]
        self.assertNotIn("vsphere_host_vsan_healthy", names)
        self.assertIn("vsphere_host_nic_link_speed_mbps", names)

    def test_optional_objects_missing(self):
        """A host without its network or vSAN object loses only those rows."""
        bare = host(None)
        bare.config.network = None
        bare.configManager.vsanSystem = None
        self.assertEqual([row[0] for row in DISKS.host_health(bare, "h1")], ["vsphere_host_ha_state_info"])

    def test_one_series_per_label_set(self):
        """Two alarms with the same labels become one series, with the earlier start."""
        metric = "vsphere_triggered_alarm_timestamp_seconds"
        when = datetime.datetime(2026, 12, 16, tzinfo=datetime.timezone.utc)
        ns = types.SimpleNamespace
        states = [
            ns(alarm=ns(info=ns(name='A "b"')), entity=ns(name="h1"), overallStatus="red", acknowledged=None, time=t)
            for t in (when, when + datetime.timedelta(hours=1))
        ]
        lines = DISKS.health_lines(DISKS.alarm_rows(ns(triggeredAlarmState=states)))
        series = [line for line in lines if line.startswith(metric)]
        want = f'{metric}{{acknowledged="false",alarm="A \\"b\\"",entity="h1",status="red"}} {int(when.timestamp())}'
        self.assertEqual(series, [want])


if __name__ == "__main__":
    unittest.main()

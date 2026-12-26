"""Firmware versions of LAN devices: read without a sign-in, or with a read-only token.

Serves the results on /metrics, so Firmwatch can read each device's installed
version from Prometheus.

Each sweep asks every address in DEVICE_FIRMWARE_SUBNET for three public pages:
- JetKVM: /metrics, the jetkvm_build_info series. A unit that protects its
  metrics answers 401; it is read through its API instead when JETKVM_TOKENS
  holds a token for its address, and skipped otherwise.
- SMLIGHT coordinators: /ha_info, the JSON Home Assistant's integration reads. Each
  radio runs firmware of its own, so each is a row of its own (kind smlight-radio).
- Sonos: :1400/xml/device_description.xml.
A redirect is never followed: a device that answers with one is not read.

The leases are not reserved, so devices are found by asking, not listed, and named
by a hardware id where the page gives one (SMLIGHT's MAC, Sonos's RINCON id). A
JetKVM's metrics carry none, so a JetKVM is named by its address. The only
credentials it holds are the JetKVM tokens (view role), each sent to its own
address and nowhere else, redirects included; it signs in to nothing with a
password. A token is chosen by address alone, so give one only to a unit whose
address is reserved: after a lease moves, the token would go to the new holder.

A device that stops answering drops out of the next page without an alert, by
design: what Firmwatch does with a missing series is Firmwatch's concern, the
same for every installed-version source. Only a stale sweep is an error here
(/metrics answers 503).
"""

from __future__ import annotations

import calendar
import html
import http.server
import ipaddress
import json
import os
import re
import threading
import time
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

SUBNET = os.environ["DEVICE_FIRMWARE_SUBNET"]
EVERY_S = int(os.environ.get("DEVICE_FIRMWARE_EVERY_S", "900"))
PORT = int(os.environ.get("METRICS_PORT", "9186"))
TIMEOUT_S = 2
# A device that is restarting when asked answers again by then.
RETRY_S = 300
# Address -> view-role API token, for JetKVMs with a password set. JSON, from the secret.
JETKVM_TOKENS: dict[str, str] = json.loads(os.environ.get("JETKVM_TOKENS") or "{}")


def when(text: str) -> float | None:
    """A date as the vault gives it, seconds since 1970 or YYYY-MM-DD; None when unreadable."""
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return calendar.timegm(time.strptime(text.strip(), "%Y-%m-%d"))
    except ValueError:
        return None


# When those tokens stop working, from the vault item's own expiry date, so it can be alerted on.
JETKVM_TOKENS_EXPIRE = when(os.environ.get("JETKVM_TOKENS_EXPIRE", ""))
PAGE = b""  # the last sweep's rendering; empty until the first sweep finishes
SWEPT = time.time()  # when PAGE was last refreshed
# A sweep takes about 20 s; past this, the sweeper has died or hung.
STALE_S = 2 * EVERY_S + 300


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect: a request reaches only the address it was built for."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def get(url: str) -> str:
    """Fetch a page from a LAN device."""
    with urllib.request.build_opener(NoRedirect).open(url, timeout=TIMEOUT_S) as r:
        return r.read(262144).decode("utf-8", "replace")


def jetkvm_api(ip: str, token: str) -> str:
    """A JetKVM's version from its API, which a unit with a password still answers."""
    req = urllib.request.Request(
        f"http://{ip}/api/rpc",
        data=b'{"jsonrpc":"2.0","id":1,"method":"getLocalVersion","params":{}}',
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.build_opener(NoRedirect).open(req, timeout=TIMEOUT_S) as r:
        return json.loads(r.read(65536))["result"]["appVersion"]


def jetkvm(ip: str) -> Iterator[dict]:
    """A JetKVM's version: from its API where it has a token, else from its metrics."""
    if token := JETKVM_TOKENS.get(ip):
        version = jetkvm_api(ip, token)
    else:
        m = re.search(
            r'^jetkvm_build_info\{[^}]*\bversion="([^"]+)"',
            get(f"http://{ip}/metrics"),
            re.M,
        )
        if not m:
            return
        version = m[1]
    yield {"kind": "jetkvm", "device": ip, "model": "JetKVM", "version": version}


def smlight(ip: str) -> Iterator[dict]:
    """An SMLIGHT coordinator's version, then each of its radios', from its Home Assistant info."""
    info = json.loads(get(f"http://{ip}/ha_info"))["Info"]
    # Default hostnames are the model name: the MAC keeps units apart.
    device = f"{info.get('hostname', '')} {info.get('MAC', ip)}".strip()
    yield {
        "kind": "smlight",
        "device": device,
        "model": info["model"],
        "version": info["sw_version"],
    }
    # Older firmware describes its one radio in Info itself.
    for radio in info.get("radios") or [info]:
        if int(radio.get("zb_version") or 0) > 0:
            yield {
                "kind": "smlight-radio",
                "device": f"{device} radio {radio.get('chip_index', 0)}",
                "model": info["model"],
                # SMLIGHT's number for what the radio runs: 0 is a Zigbee coordinator.
                "type": radio["zb_type"],
                "version": radio["zb_version"],
            }


def sonos(ip: str) -> Iterator[dict]:
    """A Sonos player's model and version from its UPnP description."""
    xml = get(f"http://{ip}:1400/xml/device_description.xml")

    def field(tag: str) -> str:
        m = re.search(f"<{tag}>([^<]*)</{tag}>", xml)
        return html.unescape(m[1]) if m else ""

    if not field("displayVersion"):
        return
    yield {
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
            # One at a time: rows read before a failure are kept.
            for row in reader(ip):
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
        "# HELP device_firmware_info Firmware a LAN device reports.",
        "# TYPE device_firmware_info gauge",
    ]
    for row in sorted(rows, key=lambda r: (r["kind"], r["device"])):
        labels = ",".join(f'{k}="{escape(str(v))}"' for k, v in row.items())
        lines.append(f"device_firmware_info{{{labels}}} 1")
    if JETKVM_TOKENS_EXPIRE is not None:
        lines += [
            "# HELP device_firmware_jetkvm_tokens_expiry_timestamp_seconds When the JetKVM tokens expire.",
            "# TYPE device_firmware_jetkvm_tokens_expiry_timestamp_seconds gauge",
            f"device_firmware_jetkvm_tokens_expiry_timestamp_seconds {JETKVM_TOKENS_EXPIRE:.0f}",
        ]
    lines += [
        "# HELP device_firmware_sweep_timestamp_seconds When the last sweep finished.",
        "# TYPE device_firmware_sweep_timestamp_seconds gauge",
        f"device_firmware_sweep_timestamp_seconds {now:.0f}",
    ]
    return "\n".join(lines) + "\n"


def ask(hosts: list[str]) -> dict[str, list[dict]]:
    """What each of these addresses answers."""
    with ThreadPoolExecutor(64) as pool:
        return dict(zip(hosts, pool.map(probe, hosts)))


def sweep(pause=time.sleep) -> Iterator[list[dict]]:
    """Ask every address in the subnet, then the silent ones once more.

    One missed answer would otherwise hide a device until the next sweep."""
    found = ask([str(ip) for ip in ipaddress.ip_network(SUBNET).hosts()])
    yield [row for rows in found.values() for row in rows]
    pause(RETRY_S)
    found.update(ask([ip for ip, rows in found.items() if not rows]))
    yield [row for rows in found.values() for row in rows]


def sweeps() -> None:
    """Sweep forever, publishing each result."""
    global PAGE, SWEPT  # pylint: disable=global-statement
    while True:
        for rows in sweep():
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

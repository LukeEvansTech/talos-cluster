"""Tests for the device-firmware exporter's JetKVM reader.

A local server stands in for a JetKVM with a password set: its metrics page refuses, and its API
answers only the right token.

Run locally:  python3 -m unittest discover -s .github/scripts/tests
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import threading
import unittest
from pathlib import Path
from unittest import mock

EXPORTER = (
    Path(__file__).resolve().parents[3]
    / "kubernetes/apps/observability/device-firmware/app/exporter/device_firmware.py"
)


class Unit(http.server.BaseHTTPRequestHandler):
    """A JetKVM with a password: metrics refuse, the API wants the token."""

    seen: list[tuple[str, str | None]] = []

    def answer(self, code: int, body: bytes = b"") -> None:
        """Record the request and send a status with an optional body."""
        self.seen.append((self.path, self.headers.get("Authorization")))
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # pylint: disable=invalid-name
        """Every page asks for a sign-in."""
        self.answer(401)

    def do_POST(self):  # pylint: disable=invalid-name
        """The API answers the version to the right token only."""
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Authorization") == "Bearer moved":
            self.seen.append((self.path, "Bearer moved"))
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.headers.get("Authorization") != "Bearer good":
            self.answer(401)
            return
        self.answer(200, json.dumps({"result": {"appVersion": "1.2.3"}}).encode())

    def log_message(self, *_args):
        """Keep the test output quiet."""


class Moved(Unit):
    """A unit whose metrics page redirects to one that would read as a JetKVM."""

    def do_GET(self):  # pylint: disable=invalid-name
        """The metrics page redirects; every other page gives a version."""
        if self.path != "/metrics":
            self.answer(200, b'jetkvm_build_info{version="1.2.3"} 1\n')
            return
        self.seen.append((self.path, self.headers.get("Authorization")))
        self.send_response(302)
        self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", "0")
        self.end_headers()


def load(tokens: dict[str, str]):
    """The exporter module, loaded with these tokens in its environment."""
    env = {"DEVICE_FIRMWARE_SUBNET": "192.0.2.0/30", "JETKVM_TOKENS": json.dumps(tokens)}
    spec = importlib.util.spec_from_file_location("device_firmware", EXPORTER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict("os.environ", env):
        spec.loader.exec_module(module)
    return module


class JetkvmTest(unittest.TestCase):
    """What the exporter reads from, and sends to, a protected JetKVM."""

    def setUp(self):
        Unit.seen.clear()
        self.unit = self.serve(Unit)

    def serve(self, handler: type[Unit]) -> str:
        """Start a local server with this handler; its address."""
        server = http.server.HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"127.0.0.1:{server.server_port}"

    def test_a_unit_with_a_token_is_read_through_its_api(self):
        """The version comes from the API, asked with the unit's own token."""
        rows = load({self.unit: "good"}).probe(self.unit)
        self.assertEqual(
            rows,
            [{"kind": "jetkvm", "device": self.unit, "model": "JetKVM", "version": "1.2.3"}],
        )
        self.assertEqual(Unit.seen[0], ("/api/rpc", "Bearer good"))

    def test_no_token_is_sent_to_an_address_that_has_none(self):
        """Another address's token never reaches this one."""
        self.assertEqual(load({"192.0.2.1": "good"}).probe(self.unit), [])
        self.assertTrue(Unit.seen)
        self.assertTrue(all(auth is None for _, auth in Unit.seen))

    def test_a_token_does_not_follow_a_redirect(self):
        """A unit that redirects is not read, and the token goes no further."""
        self.assertEqual(load({self.unit: "moved"}).probe(self.unit), [])
        self.assertNotIn("/elsewhere", [path for path, _ in Unit.seen])

    def test_a_page_that_redirects_is_not_followed(self):
        """A unit without a token that redirects is asked once per page and not read."""
        moved = self.serve(Moved)
        self.assertEqual(load({}).probe(moved), [])
        paths = [path for path, _ in Unit.seen]
        self.assertIn("/metrics", paths)
        self.assertNotIn("/elsewhere", paths)

    def test_a_refused_token_reads_as_no_device(self):
        """An expired token leaves the unit out; it is never reported with a guess."""
        self.assertEqual(load({self.unit: "expired"}).probe(self.unit), [])


class SweepTest(unittest.TestCase):
    """One sweep: every address, then the silent ones again."""

    def test_a_device_silent_at_first_is_found_on_the_second_ask(self):
        """Only the addresses that gave nothing are asked again, after the pause."""
        exporter = load({})
        asked: list[str] = []
        row = {"kind": "jetkvm", "device": "192.0.2.2", "version": "1.2.3"}

        def probe(ip: str) -> list[dict]:
            asked.append(ip)
            late = ip == "192.0.2.2" and asked.count(ip) == 2
            return [row] if ip == "192.0.2.1" or late else []

        pauses: list[int] = []
        with mock.patch.object(exporter, "probe", probe):
            first, second = exporter.sweep(pauses.append)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 2)
        self.assertEqual(pauses, [exporter.RETRY_S])
        self.assertEqual(sorted(asked), ["192.0.2.1", "192.0.2.2", "192.0.2.2"])


class ExpiryTest(unittest.TestCase):
    """The tokens' expiry date, as the vault may give it."""

    def test_the_expiry_is_published_from_either_date_form(self):
        """Seconds and a plain date both become the metric; nonsense publishes nothing."""
        exporter = load({})
        self.assertEqual(exporter.when("1828569600"), 1828569600)
        self.assertEqual(exporter.when("2027-12-12"), 1828569600)
        self.assertIsNone(exporter.when("soon"))
        self.assertNotIn("expiry", exporter.render([], 0))
        exporter.JETKVM_TOKENS_EXPIRE = exporter.when("2027-12-12")
        self.assertIn(
            "device_firmware_jetkvm_tokens_expiry_timestamp_seconds 1828569600\n",
            exporter.render([], 0),
        )


if __name__ == "__main__":
    unittest.main()

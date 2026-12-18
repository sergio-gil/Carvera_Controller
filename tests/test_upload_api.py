"""Loopback tests without Kivy or a connected machine."""

import json
import socket
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from carveracontroller.upload_api import UploadAPI, trusted_addresses

JOB = {"filename": "Facing.nc", "gcode": "G21\nM2\n"}


class UploadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = SimpleNamespace(
            temp_dir=temp.name,
            uploading=False,
            downloading=False,
            comms_waiting=False,
            decompstatus=False,
            _batch_kind=None,
            _is_popup_open=lambda: False,
            file_popup=SimpleNamespace(firmware_mode=False, machine_dir="/sd/gcodes"),
            uploadLocalFile=Mock(),
            select_file=Mock(),
        )
        self.app = SimpleNamespace(state="Idle", playing=False, root=self.root)
        self.api = UploadAPI(
            self.app, lambda fn, dt: fn(dt), lambda folder: folder == "/sd/gcodes",
            port=0,
        )
        self.addCleanup(self.api.close)
        self.port = self.api.server.server_port
        self.headers = {"Content-Type": "application/json"}

    def post(self, job=JOB, **headers):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request("POST", "/api/upload-and-select", json.dumps(job), {**self.headers, **headers})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_selected(self):
        def upload(path, callback, firmware, on_failure):
            self.assertFalse(firmware)
            self.assertEqual(Path(path).read_bytes(), JOB["gcode"].encode())
            callback("/sd/gcodes/" + Path(path).name, path)

        self.root.uploadLocalFile.side_effect = upload
        status, data = self.post()
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "selected")
        self.assertRegex(data["file"], r"^/sd/gcodes/Facing_[a-f0-9]{10}\.nc$")
        self.root.select_file.assert_called_once_with(data["file"], self.root.uploadLocalFile.call_args.args[0])

    def test_disabled_operation(self):
        self.api.upload_enabled = False
        self.assertEqual(self.post()[0], 403)
        self.root.uploadLocalFile.assert_not_called()
        self.root.select_file.assert_not_called()
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request("GET", "/api/health")
            health = json.loads(conn.getresponse().read())
            self.assertEqual(health["operations"], [])
        finally:
            conn.close()

    def test_operation_disabled_before_dispatch(self):
        def disable(fn, dt):
            self.api.upload_enabled = False
            fn(dt)

        self.api.schedule = disable
        self.assertEqual(self.post()[0], 403)
        self.root.uploadLocalFile.assert_not_called()

    def test_failed(self):
        self.root.uploadLocalFile.side_effect = lambda *a, **kw: kw["on_failure"]()
        self.assertEqual(self.post()[0], 502)
        self.root.select_file.assert_not_called()

    def test_discovery_packet(self):
        self.assertIsNone(self.api.discovery_socket)
        self.api.peers = trusted_addresses("192.168.1.4")
        probe = b"CAM-WORKSHOP/1 DISCOVER " + b"a" * 32
        self.assertIsNone(self.api.discovery_reply(probe, "192.168.1.5"))
        for invalid in (b"", probe[:-1], probe + b"\n", b"OTHER " + probe):
            self.assertIsNone(self.api.discovery_reply(invalid, "192.168.1.4"))
        self.api.upload_enabled = False
        reply = json.loads(self.api.discovery_reply(probe, "192.168.1.4"))
        self.assertEqual(reply["nonce"], "a" * 32)
        self.assertEqual(reply["instance"], self.api.instance)
        self.assertEqual(reply["port"], self.port)
        self.root.uploadLocalFile.assert_not_called()

    def test_discovery_requires_lan(self):
        api = UploadAPI(self.app, Mock(), bool, port=0, discover=True)
        self.addCleanup(api.close)
        self.assertIsNone(api.discovery_socket)

    def test_udp_reply_to_sender(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver, socket.socket(
            socket.AF_INET, socket.SOCK_DGRAM
        ) as sender:
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(0.1)
            sender.settimeout(2)
            worker = threading.Thread(target=self.api.listen, args=(receiver,), daemon=True)
            worker.start()
            try:
                sender.sendto(b"CAM-WORKSHOP/1 DISCOVER " + b"f" * 32, receiver.getsockname())
                packet, addr = sender.recvfrom(1024)
                self.assertEqual(addr, receiver.getsockname())
                self.assertEqual(json.loads(packet)["instance"], self.api.instance)
            finally:
                self.api.closed = True
                worker.join(1)
            self.assertFalse(worker.is_alive())

    def test_wrong_instance_rejected(self):
        self.assertEqual(self.post(**{"X-Controller-Instance": "stale"})[0], 409)
        self.root.uploadLocalFile.assert_not_called()

    def test_busy(self):
        self.app.state = "Run"
        self.assertEqual(self.post()[0], 409)
        self.app.state = "Idle"
        self.root.file_popup.firmware_mode = True
        self.assertEqual(self.post()[0], 409)
        self.root.file_popup.firmware_mode = False
        self.root.decompstatus = True
        self.assertEqual(self.post()[0], 409)
        self.root.uploadLocalFile.assert_not_called()

    def test_validation(self):
        self.assertEqual(self.post(Host="untrusted.example")[0], 403)
        self.assertEqual(self.post(**{"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.post(Origin="https://example.org")[0], 403)
        for name in ("../job.nc", "firmware.bin", "a.nc.lz", "x\n.nc"):
            self.assertEqual(self.post(dict(JOB, filename=name))[0], 400)
        self.assertEqual(self.post(dict(JOB, run=True))[0], 400)
        self.root.uploadLocalFile.assert_not_called()

    def test_lan_restrictions(self):
        for peer in ("::1", "localhost", ",", "10.0.0.1,", "10.0.0.1, invalid", "192.168.0.0/24"):
            with self.assertRaises(ValueError):
                UploadAPI(self.app, Mock(), bool, port=0, trusted_ipv4=peer)
        self.assertEqual(self.api.server.server_address[0], "127.0.0.1")
        self.assertFalse(self.api.server.verify_request(None, ("192.168.1.3", 30000)))
        self.api.peers = trusted_addresses("192.168.1.3, 10.0.0.2, 192.168.1.3")
        self.assertTrue(self.api.server.verify_request(None, ("192.168.1.3", 30000)))
        self.assertTrue(self.api.server.verify_request(None, ("10.0.0.2", 30000)))
        self.assertFalse(self.api.server.verify_request(None, ("192.168.1.4", 30000)))

    def test_blank_lan_list(self):
        for value in ("", "   "):
            self.api.peers = trusted_addresses(value)
            self.assertTrue(self.api.server.verify_request(None, ("192.168.1.4", 30000)))
            self.assertTrue(self.api.server.verify_request(None, ("10.0.0.5", 30000)))

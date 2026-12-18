"""Loopback tests without Kivy or a connected machine."""

import json
import tempfile
import unittest
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from carveracontroller.upload_api import UploadAPI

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
            port=0, token_path=Path(temp.name) / "token",
        )
        self.addCleanup(self.api.close)
        self.port = self.api.server.server_port
        self.auth = {"Authorization": "Bearer " + self.api.token_path.read_text(), "Content-Type": "application/json"}

    def post(self, job=JOB, **headers):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request("POST", "/api/upload-and-select", json.dumps(job), {**self.auth, **headers})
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

    def test_failed(self):
        self.root.uploadLocalFile.side_effect = lambda *a, **kw: kw["on_failure"]()
        self.assertEqual(self.post()[0], 502)
        self.root.select_file.assert_not_called()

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
        self.assertEqual(self.post(Authorization="Bearer invalid")[0], 403)
        self.assertEqual(self.post(Origin="https://example.org")[0], 403)
        for name in ("../job.nc", "firmware.bin", "a.nc.lz", "x\n.nc"):
            self.assertEqual(self.post(dict(JOB, filename=name))[0], 400)
        self.assertEqual(self.post(dict(JOB, run=True))[0], 400)
        self.root.uploadLocalFile.assert_not_called()

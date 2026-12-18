"""Opt-in desktop API. No Kivy imports or direct machine commands."""

import json
import logging
import re
import secrets
import tempfile
import threading
from concurrent.futures import Future, TimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 8766
TOKEN_PATH = Path.home() / ".carvera-controller" / "upload.token"
MAX_BODY = 2 * 1024 * 1024
logger = logging.getLogger(__name__)


class UploadAPI:
    def __init__(self, app, schedule, allowed, port=PORT, token_path=TOKEN_PATH):
        self.app = app
        self.schedule = schedule
        self.allowed = allowed
        self.busy = threading.Lock()
        self.closed = False
        self.token = secrets.token_hex(32)
        self.token_path = token_path
        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.api = self
        try:
            token_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=token_path.parent, delete=False) as f:
                f.write(self.token.encode("ascii"))
            Path(f.name).replace(token_path)
        except OSError:
            self.server.server_close()
            raise
        threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True).start()

    def close(self):
        self.closed = True
        self.server.shutdown()
        self.server.server_close()
        try:
            if self.token_path.read_text() == self.token:
                self.token_path.unlink()
        except OSError:
            logger.warning("Could not remove upload API token")

    def submit(self, name, code):
        if not self.busy.acquire(blocking=False):
            return 409, {"error": "Another API upload is pending."}
        result = Future()
        # A timed-out HTTP request can still be transferring or decompressing.
        # Do not let a second request replace its callback.
        result.add_done_callback(lambda _: self.busy.release())
        filename = f"{name[:-3]}_{secrets.token_hex(5)}.nc"

        def selected(remote, local):
            if self.closed or result.done():
                return
            try:
                self.app.root.select_file(remote, local)
                result.set_result((200, {"file": remote, "status": "selected"}))
            except Exception:
                logger.exception("Could not select API upload")
                result.set_result((500, {"error": "Uploaded but selection failed."}))

        def failed():
            result.set_result((502, {"error": "Transfer failed or was cancelled. Check the controller."}))

        def begin(_dt):
            if not result.set_running_or_notify_cancel():
                return
            try:
                root = self.app.root
                if (
                    self.closed
                    or self.app.state != "Idle"
                    or self.app.playing
                    or root.comms_waiting
                    or getattr(root, "pending_decompress_callback", None)
                    or root.uploading
                    or root.downloading
                    or root.decompstatus
                    or root._batch_kind
                    or root._is_popup_open()
                    or root.file_popup.firmware_mode
                    or not self.allowed(root.file_popup.machine_dir)
                ):
                    result.set_result((409, {"error": "Connect an idle machine, use a G-code folder and close dialogs."}))
                    return
                path = Path(root.temp_dir) / filename
                with path.open("xb") as f:
                    f.write(code.encode("utf-8"))
                root.uploadLocalFile(str(path), selected, firmware=False, on_failure=failed)
            except Exception:
                logger.exception("Could not start API upload")
                result.set_result((500, {"error": "Could not start upload. Check the controller."}))

        try:
            self.schedule(begin, 0)
        except Exception:
            result.cancel()
            logger.exception("Could not schedule API upload")
            return 503, {"error": "Controller unavailable."}
        try:
            return result.result(timeout=90)
        except TimeoutError:
            if result.cancel():
                return 503, {"error": "Controller did not respond. Upload cancelled before dispatch."}
            return 202, {"file": filename, "status": "unconfirmed"}


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        expected = "Bearer " + self.server.api.token
        return (
            self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"
            and "Origin" not in self.headers
            and secrets.compare_digest(self.headers.get("Authorization", "").encode(), expected.encode())
        )

    def do_GET(self):
        if not self.authorized():
            return self.reply(403, {"error": "Access denied."})
        if self.path != "/api/health":
            return self.reply(404, {"error": "Unknown endpoint."})
        self.reply(200, {"service": "carvera-upload", "version": 1})

    def do_POST(self):
        if not self.authorized():
            return self.reply(403, {"error": "Access denied."})
        if self.path != "/api/upload-and-select":
            return self.reply(404, {"error": "Unknown endpoint."})
        if self.headers.get_content_type() != "application/json" or "Transfer-Encoding" in self.headers:
            return self.reply(415, {"error": "Send JSON with Content-Length."})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                return self.reply(413, {"error": "Expected a non-empty body up to 2 MiB."})
            data = json.loads(self.rfile.read(size).decode("utf-8"))
            name, code = data["filename"], data["gcode"]
            if (
                set(data) != {"filename", "gcode"}
                or not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}\.nc", name)
                or not isinstance(code, str)
                or not code.strip()
                or "\x00" in code
            ):
                raise ValueError
            code.encode("utf-8")
        except (KeyError, TypeError, ValueError, RecursionError):
            return self.reply(400, {"error": "Expected a simple .nc filename and nonempty UTF-8 gcode."})
        self.reply(*self.server.api.submit(name, code))

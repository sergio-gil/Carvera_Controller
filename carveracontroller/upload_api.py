"""Opt-in desktop API. No Kivy imports or direct machine commands."""

import json
import logging
import re
import secrets
import socket
import threading
import time
from concurrent.futures import Future, TimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from pathlib import Path

PORT = 8766
GROUP = "239.255.87.67"
DISCOVERY_PORT = 8767
MAX_BODY = 2 * 1024 * 1024
logger = logging.getLogger(__name__)


def trusted_addresses(value):
    """None means local mode. Only an explicitly blank LAN list permits all clients."""
    if value is None:
        return frozenset({"127.0.0.1"})
    if not value.strip():
        return frozenset()
    return frozenset(str(IPv4Address(item.strip())) for item in value.split(","))


class UploadServer(ThreadingHTTPServer):
    def verify_request(self, request, client_address):
        return not self.api.peers or client_address[0] in self.api.peers


class UploadAPI:
    def __init__(self, app, schedule, allowed, port=PORT, trusted_ipv4=None, upload_enabled=True, discover=False):
        self.app = app
        self.upload_enabled = upload_enabled
        self.schedule = schedule
        self.allowed = allowed
        self.busy = threading.Lock()
        self.closed = False
        self.peers = trusted_addresses(trusted_ipv4)
        address = "127.0.0.1" if trusted_ipv4 is None else "0.0.0.0"
        self.server = UploadServer((address, port), Handler)
        self.server.api = self
        self.instance = secrets.token_hex(16)
        self.discovery_error = False
        self.discovery_socket = None
        if discover and trusted_ipv4 is not None:
            try:
                self.start_discovery()
            except OSError:
                self.discovery_error = True
                logger.exception("Could not start multicast discovery")
        threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True).start()

    def start_discovery(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", DISCOVERY_PORT))
            membership = socket.inet_aton(GROUP) + socket.inet_aton("0.0.0.0")
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
            sock.settimeout(0.5)
            self.discovery_socket = sock
            threading.Thread(target=self.listen, args=(sock,), daemon=True).start()
        except OSError:
            sock.close()
            raise

    def discovery_reply(self, packet, peer):
        if self.closed or (self.peers and peer not in self.peers):
            return None
        match = re.fullmatch(rb"CAM-WORKSHOP/1 DISCOVER ([0-9a-f]{32})", packet)
        if not match:
            return None
        return json.dumps({
            "service": "carvera-upload", "version": 1, "nonce": match[1].decode("ascii"),
            "name": socket.gethostname()[:63], "instance": self.instance, "port": self.server.server_port,
        }).encode()

    def listen(self, sock):
        next_reply = 0.0
        while not self.closed:
            try:
                packet, addr = sock.recvfrom(128)
                if time.monotonic() < next_reply:
                    continue
                reply = self.discovery_reply(packet, addr[0])
                if reply:
                    next_reply = time.monotonic() + 0.05
                    sock.sendto(reply, addr)
            except socket.timeout:
                continue
            except OSError:
                if not self.closed:
                    logger.warning("Discovery socket error", exc_info=True)
                    time.sleep(0.5)

    def close(self):
        self.closed = True
        if self.discovery_socket is not None:
            self.discovery_socket.close()
        self.server.shutdown()
        self.server.server_close()

    def submit(self, name, code):
        if not self.upload_enabled:
            return 403, {"error": "Upload and select G-code is disabled in Settings > API > Permissions."}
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
                if not self.upload_enabled:
                    result.set_result((403, {"error": "Upload and select G-code is disabled in Settings > API > Permissions."}))
                    return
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
        return (
            self.headers.get("Host") == "%s:%d" % self.connection.getsockname()[:2]
            and "Origin" not in self.headers
            and "Sec-Fetch-Site" not in self.headers
        )

    def do_GET(self):
        if not self.authorized():
            return self.reply(403, {"error": "Access denied."})
        if self.path != "/api/health":
            return self.reply(404, {"error": "Unknown endpoint."})
        operations = ["upload-and-select"] if self.server.api.upload_enabled else []
        self.reply(200, {"service": "carvera-upload", "version": 1, "operations": operations,
                         "instance": self.server.api.instance})

    def do_POST(self):
        if not self.authorized():
            return self.reply(403, {"error": "Access denied."})
        if self.path != "/api/upload-and-select":
            return self.reply(404, {"error": "Unknown endpoint."})
        if self.headers.get("X-Controller-Instance", self.server.api.instance) != self.server.api.instance:
            return self.reply(409, {"error": "Controller changed. Discover and select it again."})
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

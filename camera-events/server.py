"""Receive camera motion alarms and create bounded Frigate recording events."""
from contextlib import contextmanager
from email.parser import BytesParser
from email.policy import default
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
from pathlib import Path
import re
import signal
import sqlite3
import threading
import time
from typing import Callable
import urllib.error
import urllib.request
from xml.etree import ElementTree


LOG = logging.getLogger("camera-events")
MAX_BODY = 2 * 1024 * 1024
REARM_SECONDS = 45


def parse_notification(body: bytes, content_type: str) -> bool:
    if content_type.lower().startswith("multipart/"):
        message = BytesParser(policy=default).parsebytes(
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
        )
        parts = [part.get_payload(decode=True) for part in message.walk()
                 if part.get_content_type() in ("application/xml", "text/xml")]
        if any(part.defects for part in message.walk()):
            raise ValueError("Malformed or truncated multipart notification")
        if len(parts) != 1:
            raise ValueError("Expected exactly one XML notification")
        body = parts[0]
    elif content_type.split(";")[0].strip().lower() not in ("application/xml", "text/xml"):
        raise ValueError("Unsupported notification content type")
    try:
        text = body.decode("utf-8-sig")
        if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
            raise ValueError("XML entities are not supported")
        root = ElementTree.fromstring(text)
    except (UnicodeDecodeError, ElementTree.ParseError) as error:
        raise ValueError("Invalid UTF-8 XML notification") from error
    values = {}
    for field in ("eventType", "eventState", "channelID"):
        matches = [node.text for node in root.iter() if node.tag.split("}")[-1] == field]
        if len(matches) != 1 or not matches[0]:
            raise ValueError("Missing or ambiguous event fields")
        values[field] = matches[0].strip()
    if values["eventState"] not in ("active", "inactive"):
        raise ValueError("Invalid event state")
    return (values["eventType"].lower() in ("vmd", "motiondetection")
            and values["eventState"] == "active" and values["channelID"] == "1")


class StateStore:
    def __init__(self, path: Path):
        self.path = path
        with self.connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS cameras ("
                "camera TEXT PRIMARY KEY, last_seen REAL NOT NULL, "
                "next_event_at REAL NOT NULL DEFAULT 0)"
            )

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def enqueue(self, camera: str, received_at: float) -> None:
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO cameras (camera, last_seen) VALUES (?, ?) "
                "ON CONFLICT(camera) DO UPDATE SET last_seen = MAX(last_seen, excluded.last_seen)",
                (camera, received_at),
            )

    def pending(self, now: float) -> list[tuple[str, float]]:
        with self.connection() as connection:
            return connection.execute(
                "SELECT camera, last_seen FROM cameras "
                "WHERE last_seen >= next_event_at AND next_event_at <= ? ORDER BY camera",
                (now,),
            ).fetchall()

    def mark_created(self, camera: str, started_at: float) -> None:
        with self.connection() as connection:
            connection.execute(
                "UPDATE cameras SET next_event_at = ? WHERE camera = ?",
                (started_at + REARM_SECONDS, camera),
            )


class FrigateError(Exception):
    pass


class FrigateClient:
    def __init__(self, url: str):
        self.url = url.rstrip("/")

    def create_event(self, camera: str) -> str:
        request = urllib.request.Request(
            f"{self.url}/api/events/{camera}/camera_motion/create",
            data=json.dumps({
                "duration": 60, "include_recording": True, "sub_label": "Camera motion",
            }).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                result = json.load(response)
            if not isinstance(result, dict) or result.get("success") is not True:
                raise ValueError("Unsuccessful response")
            event_id = result.get("event_id")
            if not isinstance(event_id, str) or not event_id:
                raise ValueError("Missing event ID")
            return event_id
        except urllib.error.HTTPError as error:
            error.close()
            raise FrigateError(f"Frigate returned HTTP {error.code}") from error
        except (urllib.error.URLError, OSError, HTTPException, ValueError) as error:
            raise FrigateError(f"Frigate did not confirm event creation: {error}") from error


class Listener:
    def __init__(self, store: StateStore, cameras: dict[str, str],
                 create_event: Callable[[str], str | None]):
        if not isinstance(cameras, dict) or not cameras:
            raise ValueError("Camera configuration must be a nonempty object")
        sources = {}
        for camera, address in cameras.items():
            if not isinstance(camera, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", camera):
                raise ValueError("Invalid Frigate camera name")
            address = str(ipaddress.IPv4Address(address))
            if address in sources:
                raise ValueError("Camera IP addresses must be unique")
            sources[address] = camera
        self.store = store
        self.sources = sources
        self.create_event = create_event
        self.worker = None

    def process_pending(self, now: float) -> int:
        count = 0
        for camera, received_at in self.store.pending(now):
            if now - received_at > 5:
                LOG.warning("Delayed alarm for %s by %.1fs; buffered footage may be unavailable",
                            camera, now - received_at)
            try:
                # shortcut: a lost API response can duplicate a finite event; use API idempotency if supported.
                event_id = self.create_event(camera)
            except FrigateError as error:
                LOG.error("Pending alarm for %s retained for retry: %s", camera, error)
                continue
            self.store.mark_created(camera, now)
            LOG.info("Created recording event camera=%s event_id=%s", camera, event_id)
            count += 1
        return count


def make_handler(listener: Listener):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, *_):
            pass

        def reply(self, status: int, message: str):
            body = message.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def reject(self, status: int, message: str):
            LOG.warning("Rejected notification from %s: %s", self.client_address[0], message)
            self.reply(status, message)

        def do_GET(self):
            if self.path != "/health":
                return self.reject(404, "Unknown path")
            try:
                with listener.store.connection() as connection:
                    connection.execute("SELECT 1")
                if listener.worker is not None and not listener.worker.is_alive():
                    raise RuntimeError("Event worker stopped")
            except (sqlite3.Error, RuntimeError) as error:
                LOG.error("Listener health failed: %s", error)
                return self.reply(503, "Listener unhealthy")
            self.reply(200, "OK")

        def do_POST(self):
            camera = listener.sources.get(self.client_address[0])
            if camera is None:
                return self.reject(403, "Unknown camera")
            if self.path != "/events":
                return self.reject(404, "Unknown path")
            length = self.headers.get("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,10}", length) or self.headers.get("Transfer-Encoding"):
                return self.reject(400, "Expected Content-Length without transfer encoding")
            size = int(length)
            if not 0 < size <= MAX_BODY:
                return self.reject(413, "Notification body size is out of bounds")
            try:
                body = self.rfile.read(size)
                if len(body) != size:
                    return self.reject(400, "Truncated notification")
                active = parse_notification(body, self.headers.get("Content-Type", ""))
            except (ValueError, TimeoutError) as error:
                return self.reject(400, str(error))
            if active:
                try:
                    listener.store.enqueue(camera, time.time())
                except sqlite3.Error as error:
                    LOG.error("Cannot persist camera alarm: %s", error)
                    return self.reply(503, "Alarm was not persisted")
                LOG.info("Accepted motion notification camera=%s", camera)
            self.reply(200, "OK")
    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cameras = json.loads(Path("/config/cameras.json").read_text())
    store = StateStore(Path("/state/events.sqlite3"))
    listener = Listener(store, cameras, FrigateClient("http://frigate:5000").create_event)
    stop = threading.Event()

    def work():
        while not stop.is_set():
            try:
                listener.process_pending(time.time())
            except sqlite3.Error as error:
                LOG.error("Event state unavailable; retrying: %s", error)
            stop.wait(5)

    listener.worker = threading.Thread(target=work, name="frigate-events", daemon=True)
    listener.worker.start()
    server = ThreadingHTTPServer(("0.0.0.0", 8345), make_handler(listener))
    server.daemon_threads = True
    server.timeout = 1
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    LOG.info("Listening on port 8345 for %d configured cameras", len(cameras))
    try:
        while not stop.is_set():
            server.handle_request()
    finally:
        stop.set()
        server.server_close()
        listener.worker.join(timeout=10)


if __name__ == "__main__":
    main()

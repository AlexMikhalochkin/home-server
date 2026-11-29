import importlib.util
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer


SOURCE = Path(__file__).resolve().parents[1] / "camera-events/server.py"
ACTIVE = (
    b'<EventNotificationAlert xmlns="http://www.hikvision.com/ver20/XMLSchema">'
    b"<channelID>1</channelID><eventType>VMD</eventType>"
    b"<eventState>active</eventState></EventNotificationAlert>"
)


class CameraEventTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(SOURCE.exists(), "Permanent camera listener is not implemented")
        spec = importlib.util.spec_from_file_location("camera_events", SOURCE)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "events.sqlite3"
        self.store = self.module.StateStore(self.db)

    def test_camera_xml_and_multipart_ignore_image_attachments(self):
        body = (
            b"--boundary\r\nContent-Type: application/xml\r\n\r\n" + ACTIVE +
            b"\r\n--boundary\r\nContent-Type: image/jpeg\r\n\r\n"
            b"not an XML event\r\n--boundary--\r\n"
        )
        self.assertTrue(self.module.parse_notification(ACTIVE, "application/xml"))
        self.assertTrue(self.module.parse_notification(
            body, "multipart/form-data; boundary=boundary",
        ))
        self.assertFalse(self.module.parse_notification(
            ACTIVE.replace(b"active", b"inactive"), "application/xml",
        ))

    def test_rejects_entities_ambiguous_xml_and_malformed_events(self):
        entity = b'<!DOCTYPE x [<!ENTITY test "active">]>' + ACTIVE
        multipart = (
            b"--b\r\nContent-Type: application/xml\r\n\r\n" + ACTIVE +
            b"\r\n--b\r\nContent-Type: application/xml\r\n\r\n" + ACTIVE +
            b"\r\n--b--\r\n"
        )
        for body, content_type in (
            (entity, "application/xml"),
            (ACTIVE.decode().encode("utf-16"), "application/xml"),
            (b"<EventNotificationAlert/>", "application/xml"),
            (multipart, "multipart/form-data; boundary=b"),
        ):
            with self.subTest(body=body[:30]):
                with self.assertRaises(ValueError):
                    self.module.parse_notification(body, content_type)

    def test_coalesces_repeated_alarms_and_rearms_for_continued_motion(self):
        created = []
        listener = self.module.Listener(
            self.store, {"camera1": "192.0.2.1"}, created.append,
        )
        self.store.enqueue("camera1", 1000)
        self.assertEqual(listener.process_pending(1000), 1)
        self.store.enqueue("camera1", 1008)
        self.assertEqual(listener.process_pending(1045), 0)
        self.store.enqueue("camera1", 1046)
        self.assertEqual(listener.process_pending(1046), 1)
        self.assertEqual(created, ["camera1", "camera1"])
        self.assertEqual(listener.process_pending(1200), 0)

    def test_pending_notifications_and_cooldowns_survive_restart(self):
        self.store.enqueue("camera1", 1000)
        restored = self.module.StateStore(self.db)
        listener = self.module.Listener(restored, {"camera1": "192.0.2.1"}, lambda _: None)
        self.assertEqual(listener.process_pending(1001), 1)
        restored.enqueue("camera1", 1010)
        again = self.module.Listener(
            self.module.StateStore(self.db), {"camera1": "192.0.2.1"}, lambda _: None,
        )
        self.assertEqual(again.process_pending(1050), 0)

    def test_frigate_failure_keeps_alarm_pending_and_does_not_block_other_camera(self):
        def create(camera):
            if camera == "camera1":
                raise self.module.FrigateError("Frigate unavailable")
        listener = self.module.Listener(
            self.store, {"camera1": "192.0.2.1", "camera2": "192.0.2.2"}, create,
        )
        for camera in ("camera1", "camera2"):
            self.store.enqueue(camera, 1000)
        with self.assertLogs(level="ERROR"):
            self.assertEqual(listener.process_pending(1000), 1)
        self.assertEqual([row[0] for row in self.store.pending(1001)], ["camera1"])
        listener.create_event = lambda _: None
        self.assertEqual(listener.process_pending(1001), 1)
        self.assertEqual(self.store.pending(1002), [])

    def http_server(self, listener):
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.module.make_handler(listener))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_http_validates_source_path_body_and_persists_before_acknowledging(self):
        listener = self.module.Listener(
            self.store, {"camera1": "127.0.0.1"}, lambda _: None,
        )
        base = self.http_server(listener)
        request = urllib.request.Request(
            base + "/events", data=ACTIVE, headers={"Content-Type": "application/xml"},
        )
        with patch.object(self.module.time, "time", return_value=1000):
            with urllib.request.urlopen(request) as response:
                self.assertEqual(response.status, 200)
        self.assertEqual([row[0] for row in self.module.StateStore(self.db).pending(1000)], ["camera1"])
        for path, payload, status in (
            ("/unknown", ACTIVE, 404), ("/events", b"invalid XML", 400),
        ):
            request = urllib.request.Request(
                base + path, data=payload, headers={"Content-Type": "application/xml"},
            )
            with self.assertLogs(level="WARNING"):
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(request)
            self.assertEqual(error.exception.code, status)
            error.exception.close()
        listener.sources = {"192.0.2.1": "camera1"}
        with self.assertLogs(level="WARNING"):
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(base + "/events", data=ACTIVE))
        self.assertEqual(error.exception.code, 403)
        error.exception.close()

    def test_http_rejects_invalid_or_oversized_lengths_without_reading_the_body(self):
        listener = self.module.Listener(self.store, {"camera1": "127.0.0.1"}, lambda _: None)
        base = self.http_server(listener)
        for headers, status in (
            ({"Content-Length": "2097153"}, 413),
            ({"Content-Length": "0"}, 413),
            ({"Content-Length": "-1"}, 400),
            ({"Content-Length": "\xb2"}, 400),
            ({"Content-Length": "1" * 100}, 400),
            ({"Content-Length": "3", "Transfer-Encoding": "chunked"}, 400),
        ):
            with self.subTest(headers=headers):
                connection = http.client.HTTPConnection(base.removeprefix("http://"), timeout=2)
                try:
                    with self.assertLogs(level="WARNING"):
                        connection.request("POST", "/events", headers=headers)
                        response = connection.getresponse()
                    self.assertEqual(response.status, status)
                    response.close()
                finally:
                    connection.close()
        self.assertEqual(self.store.pending(1000), [])

    def test_storage_failure_is_not_acknowledged_as_success(self):
        listener = self.module.Listener(self.store, {"camera1": "127.0.0.1"}, lambda _: None)
        base = self.http_server(listener)
        self.db.unlink()
        self.db.mkdir()
        with self.assertLogs(level="ERROR"):
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(
                    base + "/events", data=ACTIVE, headers={"Content-Type": "application/xml"},
                ))
        self.assertEqual(error.exception.code, 503)
        error.exception.close()

    def test_truncated_multipart_is_rejected_without_queuing_an_alarm(self):
        body = (b'--boundary\r\nContent-Type: application/xml\r\n\r\n' + ACTIVE +
                b'\r\n--boundary\r\nContent-Type: image/jpeg\r\n\r\nunfinished-image')
        content_type = "multipart/form-data; boundary=boundary"
        with self.assertRaises(ValueError):
            self.module.parse_notification(body, content_type)
        listener = self.module.Listener(self.store, {"camera1": "127.0.0.1"}, lambda _: None)
        base = self.http_server(listener)
        request = urllib.request.Request(base + "/events", data=body,
                                         headers={"Content-Type": content_type})
        with self.assertLogs(level="WARNING"), self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=2)
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        self.assertEqual(self.store.pending(1000), [])

    def test_frigate_client_sends_bounded_recording_events_and_rejects_bad_responses(self):
        requests = []
        class Frigate(self.module.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_POST(self):
                requests.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                if self.server.reply_status is None:
                    return
                body = json.dumps(self.server.reply_payload).encode()
                self.send_response(self.server.reply_status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Frigate)
        server.reply_payload = {"success": True, "event_id": "test-event"}
        server.reply_status = 200
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        client = self.module.FrigateClient(f"http://127.0.0.1:{server.server_port}")
        self.assertEqual(client.create_event("camera1"), "test-event")
        self.assertEqual(requests, [("/api/events/camera1/camera_motion/create", {
            "duration": 60, "include_recording": True, "sub_label": "Camera motion",
        })])
        for invalid in ({}, {"success": True}, {"success": True, "event_id": ""}):
            server.reply_payload = invalid
            with self.assertRaises(self.module.FrigateError):
                client.create_event("camera1")
        for status in (503, None):
            server.reply_status = status
            with self.assertRaises(self.module.FrigateError):
                client.create_event("camera1")

    def test_duplicate_camera_addresses_are_rejected(self):
        with self.assertRaises(ValueError):
            self.module.Listener(
                self.store, {"camera1": "192.0.2.1", "camera2": "192.0.2.1"}, lambda _: None,
            )


if __name__ == "__main__":
    unittest.main()

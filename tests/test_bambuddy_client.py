import contextlib
import errno
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock

from fakes import FIXTURES, FakeServer, bambuddy_routes

from orca_bambuddy import bambuddy as bb
from orca_bambuddy.bambuddy import BambuddyClient, BambuddyError, Connection, normalize_base_url, parse_extra_headers
from orca_bambuddy.service import test_connection as run_connection_test

KEY = "bb_secret_key_value"
CF_ID, CF_SECRET = "cf-id.access", "cf-secret-value"


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        self.state = bambuddy_routes(self.server)

    def tearDown(self):
        self.server.close()

    def client(self, **kw):
        return BambuddyClient(Connection(self.server.url, api_key=kw.pop("api_key", KEY), timeout=5, **kw))

    def assertNoSecrets(self, text):
        for secret in (KEY, CF_SECRET):
            self.assertNotIn(secret, text)

    # -- URL handling and headers --

    def test_normalize_base_url(self):
        self.assertEqual(normalize_base_url("192.168.1.50:8000/"), "http://192.168.1.50:8000")
        self.assertEqual(normalize_base_url("https://b.example.com/api/v1/"), "https://b.example.com")
        self.assertEqual(normalize_base_url("  "), "")

    def test_api_key_header_and_no_cloudflare_headers_by_default(self):
        self.client().printers()
        headers = self.server.requests[-1]["headers"]
        self.assertEqual(headers.get("X-API-Key"), KEY)
        self.assertNotIn("CF-Access-Client-Id", headers)
        self.assertNotIn("CF-Access-Client-Secret", headers)

    def test_cloudflare_headers_on_every_request_when_configured(self):
        c = self.client(cf_client_id=CF_ID, cf_client_secret=CF_SECRET)
        c.version()  # public endpoint: no API key, but Cloudflare still needs the token
        c.printers()
        public, private = self.server.requests[-2]["headers"], self.server.requests[-1]["headers"]
        self.assertNotIn("X-API-Key", public)
        for h in (public, private):
            self.assertEqual(h.get("CF-Access-Client-Id"), CF_ID)
            self.assertEqual(h.get("CF-Access-Client-Secret"), CF_SECRET)

    def test_extra_headers_on_every_request(self):
        headers = (("X-Proxy-Token", "proxy-secret"), ("Authorization", "Basic dXNlcjpwYXNz"))
        c = self.client(extra_headers=headers)
        c.version()
        c.printers()
        for req in self.server.requests[-2:]:
            self.assertEqual(req["headers"].get("X-Proxy-Token"), "proxy-secret")
            self.assertEqual(req["headers"].get("Authorization"), "Basic dXNlcjpwYXNz")
        self.assertEqual(self.server.requests[-1]["headers"].get("X-API-Key"), KEY)

    def test_parse_extra_headers(self):
        headers, problems = parse_extra_headers("X-Proxy-Token: abc:def\n\n  Remote-User : jan \nbroken line\n"
                                                "X-API-Key: x\nX-Empty:\nBad Name: v\nx-proxy-token: again")
        self.assertEqual(headers, [("X-Proxy-Token", "abc:def"), ("Remote-User", "jan")])
        self.assertEqual(len(problems), 5)
        joined = " ".join(problems)
        self.assertIn("line 4", joined)
        self.assertIn("X-API-Key is set by the plugin", joined)
        self.assertIn("listed twice", joined)
        self.assertNotIn("abc", joined)  # values never appear in messages
        self.assertEqual(parse_extra_headers(""), ([], []))

    def test_proxy_login_page(self):
        self.server.route("GET", "/api/v1/printers/", status=401, body="<html>Authentik login</html>", headers={"Content-Type": "text/html"})
        with self.assertRaises(BambuddyError) as e:
            self.client().printers()
        self.assertEqual(e.exception.kind, "proxy")
        self.assertIn("Extra HTTP headers", e.exception.message)

    def test_proxy_redirect_mentions_extra_headers(self):
        self.server.route("GET", "/api/v1/updates/version", status=302, body="", headers={"Location": "https://auth.example.com/login"})
        with self.assertRaises(BambuddyError) as e:
            self.client().version()
        self.assertEqual(e.exception.kind, "bad_url")
        self.assertIn("Extra HTTP headers", e.exception.message)
        self.assertEqual(len(self.server.requests), 1)

    # -- failures users hit, each with its own message --

    def test_invalid_api_key(self):
        self.server.route("GET", "/api/v1/auth/me", status=401, body={"detail": "Not authenticated"})
        with self.assertRaises(BambuddyError) as e:
            self.client().me()
        self.assertEqual(e.exception.kind, "auth")
        self.assertNoSecrets(e.exception.message)

    def test_missing_permission_names_the_flag(self):
        self.server.route("POST", "/api/v1/queue/", status=403, body={"detail": "API key does not have 'can_queue' permission"})
        with self.assertRaises(BambuddyError) as e:
            self.client().add_to_queue(1, printer_id=1)
        self.assertEqual(e.exception.kind, "permission")
        self.assertIn("can_queue", e.exception.message)

    def test_wrong_url_404(self):
        self.server.routes.clear()
        with self.assertRaises(BambuddyError) as e:
            self.client().version()
        self.assertEqual(e.exception.kind, "bad_url")
        self.assertIn("No Bambuddy API", e.exception.message)

    def test_wrong_url_html_page(self):
        self.server.route("GET", "/api/v1/updates/version", body="<html>router login</html>", headers={"Content-Type": "text/html"})
        with self.assertRaises(BambuddyError) as e:
            self.client().version()
        self.assertEqual(e.exception.kind, "bad_url")

    def test_cloudflare_login_redirect_is_not_followed(self):
        login = "https://team.cloudflareaccess.com/cdn-cgi/access/login/bambuddy.example.com?redirect_url=%2F"
        self.server.route("GET", "/api/v1/updates/version", status=302, body="", headers={"Location": login})
        with self.assertRaises(BambuddyError) as e:
            self.client().version()
        self.assertEqual(e.exception.kind, "cloudflare")
        self.assertIn("service token", e.exception.message)
        self.assertEqual(len(self.server.requests), 1)  # the API key never went to the login host

    def test_cloudflare_rejects_service_token(self):
        page = "<html><title>Forbidden</title>Cloudflare Access denied</html>"
        self.server.route("GET", "/api/v1/printers/", status=403, body=page, headers={"Content-Type": "text/html", "CF-RAY": "8abc-FRA"})
        with self.assertRaises(BambuddyError) as e:
            self.client(cf_client_id=CF_ID, cf_client_secret=CF_SECRET).printers()
        self.assertEqual(e.exception.kind, "cloudflare")
        self.assertIn("rejected the service token", e.exception.message)
        self.assertNoSecrets(e.exception.message)

    def test_http_to_https_redirect_names_the_https_url(self):
        host = self.server.url.split("://", 1)[1]
        self.server.route("GET", "/api/v1/updates/version", status=301, body="",
                          headers={"Location": f"https://{host}/api/v1/updates/version"})
        with self.assertRaises(BambuddyError) as e:
            self.client().version()
        self.assertEqual(e.exception.kind, "bad_url")
        self.assertEqual(e.exception.message, f"The server accepts only HTTPS. Change the Bambuddy URL to https://{host}.")
        self.assertEqual(len(self.server.requests), 1)  # not followed

    def test_other_redirect_suggests_final_address(self):
        self.server.route("GET", "/api/v1/updates/version", status=301, body="", headers={"Location": "https://bambuddy.example.com/api/v1/updates/version"})
        with self.assertRaises(BambuddyError) as e:
            self.client().version()
        self.assertEqual(e.exception.kind, "bad_url")
        self.assertIn("https://bambuddy.example.com", e.exception.message)

    def test_too_large(self):
        self.server.route("POST", "/api/v1/library/files", status=413, body="<html>413 Request Entity Too Large</html>", headers={"Content-Type": "text/html"})
        with self.assertRaises(BambuddyError) as e:
            self.client().upload_library_file(os.path.join(FIXTURES, "cube_x1c.gcode.3mf"))
        self.assertEqual(e.exception.kind, "too_large")
        self.assertIn("100 MB", e.exception.message)

    def test_proxy_bad_gateway_vs_bambuddy_error(self):
        self.server.route("GET", "/api/v1/printers/", status=502, body="<html>Bad gateway</html>", headers={"Content-Type": "text/html"})
        with self.assertRaises(BambuddyError) as e:
            self.client().printers()
        self.assertEqual(e.exception.kind, "unreachable")
        self.server.route("GET", "/api/v1/printers/", status=503, body={"detail": "Failed to capture camera frame."})
        with self.assertRaises(BambuddyError) as e:
            self.client().printers()
        self.assertEqual((e.exception.kind, e.exception.message), ("server", "Failed to capture camera frame."))

    def test_connection_refused(self):
        url = self.server.url
        self.server.close()
        with self.assertRaises(BambuddyError) as e:
            BambuddyClient(Connection(url, timeout=3)).version()
        self.assertEqual(e.exception.kind, "unreachable")
        self.assertIn("refused", e.exception.message)
        self.server = FakeServer()

    def test_unknown_host(self):
        with self.assertRaises(BambuddyError) as e:
            BambuddyClient(Connection("http://no-such-host.invalid:8000", timeout=3)).version()
        self.assertEqual(e.exception.kind, "unreachable")

    def test_timeout(self):
        self.server.routes[("GET", "/api/v1/updates/version")] = lambda req: (time.sleep(2), (200, {}, {"version": "x"}))[1]
        with self.assertRaises(BambuddyError) as e:
            BambuddyClient(Connection(self.server.url, timeout=0.5)).version()
        self.assertEqual(e.exception.kind, "timeout")

    # -- upload and queue --

    def test_upload_is_multipart_with_progress(self):
        path = os.path.join(FIXTURES, "cube_x1c.gcode.3mf")
        seen = []
        resp = self.client().upload_library_file(path, "My plate.gcode.3mf", progress=lambda s, t: seen.append((s, t)), chunk_size=8192)
        self.assertEqual(resp["id"], 1)
        body = self.state["files"][1]
        self.assertIn(b'filename="My plate.gcode.3mf"', body)
        with open(path, "rb") as f:
            self.assertIn(f.read(), body)
        size = os.path.getsize(path)
        self.assertEqual(seen[-1], (size, size))
        self.assertGreater(len(seen), 3)

    def test_upload_can_be_cancelled(self):
        with self.assertRaises(BambuddyError) as e:
            self.client().upload_library_file(os.path.join(FIXTURES, "cube_x1c.gcode.3mf"), cancelled=lambda: True)
        self.assertEqual(e.exception.kind, "cancelled")

    def test_add_to_queue_payload(self):
        self.client().add_to_queue(5, printer_id=2, manual_start=True, plate_id=3, options={"timelapse": True, "ams_mapping": [0, -1]})
        sent = json.loads(self.server.requests[-1]["body"])
        self.assertEqual(sent, {"library_file_id": 5, "printer_id": 2, "manual_start": True, "plate_id": 3, "timelapse": True, "ams_mapping": [0, -1]})
        self.client().add_to_queue(5, target_model="X1C")
        sent = json.loads(self.server.requests[-1]["body"])
        self.assertEqual(sent, {"library_file_id": 5, "target_model": "X1C", "manual_start": False})

    def test_camera_token_is_reused_and_renewed_after_401(self):
        tokens = iter(["t1", "t2"])
        self.server.routes[("POST", "/api/v1/printers/camera/stream-token")] = lambda req: (200, {}, {"token": next(tokens)})
        self.server.route("GET", "/api/v1/printers/1/camera/snapshot", body=b"\xff\xd8jpeg", headers={"Content-Type": "image/jpeg"})
        c = self.client()
        self.assertEqual(c.camera_snapshot(1), b"\xff\xd8jpeg")
        c.camera_snapshot(1)
        snaps = [r["path"] for r in self.server.requests if "snapshot" in r["path"]]
        self.assertEqual(snaps, ["/api/v1/printers/1/camera/snapshot?token=t1"] * 2)
        self.server.route("GET", "/api/v1/printers/1/camera/snapshot", status=401, body={"detail": "Valid camera stream token required"})
        with self.assertRaises(BambuddyError):
            c.camera_snapshot(1)
        self.server.route("GET", "/api/v1/printers/1/camera/snapshot", body=b"ok", headers={"Content-Type": "image/jpeg"})
        c.camera_snapshot(1)
        self.assertTrue(self.server.requests[-1]["path"].endswith("token=t2"))

    MJPEG = "multipart/x-mixed-replace; boundary=frame"

    def test_camera_stream_sends_token_fps_and_proxy_headers(self):
        self.server.route("POST", "/api/v1/printers/camera/stream-token", body={"token": "t1"})
        self.server.route("GET", "/api/v1/printers/1/camera/stream", body=b"--frame\r\n", headers={"Content-Type": self.MJPEG})
        c = self.client(cf_client_id=CF_ID, cf_client_secret=CF_SECRET, extra_headers=(("X-Proxy", "p"),))
        with c.open_camera_stream(1, fps=5) as resp:
            self.assertEqual(resp.read(), b"--frame\r\n")
        req = self.server.requests[-1]
        self.assertEqual(req["path"], "/api/v1/printers/1/camera/stream?token=t1&fps=5")
        self.assertEqual((req["headers"]["CF-Access-Client-Secret"], req["headers"]["X-Proxy"]), (CF_SECRET, "p"))
        self.assertEqual(c._stream_token(), "t1")  # one token for stream and snapshots

    def test_camera_stream_retries_once_with_a_new_token(self):
        tokens = iter(["old", "new", "newer"])
        self.server.routes[("POST", "/api/v1/printers/camera/stream-token")] = lambda req: (200, {}, {"token": next(tokens)})
        self.server.routes[("GET", "/api/v1/printers/1/camera/stream")] = lambda req: (
            (200, {"Content-Type": self.MJPEG}, b"x") if "token=new&" in req["path"] else (401, {}, {"detail": "Valid camera stream token required"})
        )
        self.client().open_camera_stream(1).close()
        streams = [r["path"] for r in self.server.requests if "/stream?" in r["path"]]
        self.assertEqual(len(streams), 2)
        self.server.route("POST", "/api/v1/printers/camera/stream-token", body={"token": "t"})
        self.server.route("GET", "/api/v1/printers/1/camera/stream", status=401, body={"detail": "Valid camera stream token required"})
        with self.assertRaises(BambuddyError) as e:
            self.client().open_camera_stream(1)
        self.assertEqual(e.exception.status, 401)

    def test_camera_stream_errors(self):
        self.server.route("POST", "/api/v1/printers/camera/stream-token", body={"token": "t1"})
        self.server.route("GET", "/api/v1/printers/1/camera/stream", status=503, body={"detail": "Camera not reachable"})
        with self.assertRaises(BambuddyError) as e:
            self.client().open_camera_stream(1)
        self.assertEqual((e.exception.kind, e.exception.message), ("server", "Camera not reachable"))
        self.server.route("GET", "/api/v1/printers/1/camera/stream", body="<html>login</html>", headers={"Content-Type": "text/html"})
        with self.assertRaises(BambuddyError) as e:
            self.client().open_camera_stream(1)
        self.assertIn("text/html", e.exception.message)

    # -- motion --

    def test_jog_and_home_requests(self):
        c = self.client()
        c.xy_jog(1, x=-10.0)
        c.bed_jog(1, 1.0)
        c.home_axes(1)
        reqs = self.server.requests[-3:]
        self.assertEqual([r["method"] for r in reqs], ["POST"] * 3)
        self.assertEqual(
            [r["path"] for r in reqs],
            ["/api/v1/printers/1/xy-jog?x=-10.0&y=0.0", "/api/v1/printers/1/bed-jog?distance=1.0", "/api/v1/printers/1/home-axes"],
        )
        self.assertTrue(all(r["headers"]["X-API-Key"] == KEY for r in reqs))

    def test_jog_without_control_permission(self):
        self.server.route("POST", "/api/v1/printers/1/xy-jog", status=403,
                          body={"detail": "API key does not have 'can_control_printer' permission"})
        with self.assertRaises(BambuddyError) as e:
            self.client().xy_jog(1, y=1.0)
        self.assertEqual(e.exception.kind, "permission")
        self.assertIn("can_control_printer", e.exception.message)

    # -- printer control --

    def test_chamber_light_request(self):
        c = self.client()
        c.set_chamber_light(1, True)
        c.set_chamber_light(1, False)
        reqs = self.server.requests[-2:]
        self.assertEqual([(r["method"], r["path"]) for r in reqs], [
            ("POST", "/api/v1/printers/1/chamber-light?on=true"), ("POST", "/api/v1/printers/1/chamber-light?on=false")])
        self.assertTrue(all(r["headers"]["X-API-Key"] == KEY for r in reqs))

    def test_chamber_light_without_control_permission(self):
        self.server.route("POST", "/api/v1/printers/1/chamber-light", status=403,
                          body={"detail": "API key does not have 'can_control_printer' permission"})
        with self.assertRaises(BambuddyError) as e:
            self.client().set_chamber_light(1, True)
        self.assertEqual(e.exception.kind, "permission")
        self.assertIn("can_control_printer", e.exception.message)

    def test_stop_print_request(self):
        self.client().stop_print(1)
        r = self.server.requests[-1]
        self.assertEqual((r["method"], r["path"]), ("POST", "/api/v1/printers/1/print/stop"))
        self.assertEqual(r["headers"]["X-API-Key"], KEY)

    def test_print_speed_request(self):
        self.client().set_print_speed(1, 4)
        r = self.server.requests[-1]
        self.assertEqual((r["method"], r["path"]), ("POST", "/api/v1/printers/1/print-speed?mode=4"))
        self.assertEqual(r["headers"]["X-API-Key"], KEY)

    def test_temperature_requests(self):
        c = self.client()
        c.set_temperature(1, "nozzle", 220, nozzle=1)
        c.set_temperature(1, "bed", 60)
        c.set_temperature(1, "chamber", 0)
        self.assertEqual([(r["method"], r["path"]) for r in self.server.requests[-3:]], [
            ("POST", "/api/v1/printers/1/temperature/nozzle?target=220&nozzle=1"),
            ("POST", "/api/v1/printers/1/temperature/bed?target=60"),
            ("POST", "/api/v1/printers/1/temperature/chamber?target=0")])

    def test_fan_speed_requests(self):
        c = self.client()
        c.set_fan_speed(1, "part", 50)
        c.set_fan_speed(1, "chamber", 0)
        self.assertEqual([(r["method"], r["path"]) for r in self.server.requests[-2:]], [
            ("POST", "/api/v1/printers/1/fan-speed?fan=part&speed=50"),
            ("POST", "/api/v1/printers/1/fan-speed?fan=chamber&speed=0")])

    def test_temperature_out_of_range(self):
        self.server.route("POST", "/api/v1/printers/1/temperature/bed", status=422, body={"detail": [
            {"type": "less_than_equal", "loc": ["query", "target"], "msg": "Input should be less than or equal to 140"}]})
        with self.assertRaises(BambuddyError) as e:
            self.client().set_temperature(1, "bed", 150)
        self.assertIn("less than or equal to 140", e.exception.message)

    # -- Test connection report --

    def test_connection_report_all_good(self):
        r = run_connection_test(self.client())
        self.assertTrue(r["ok"])
        self.assertIn("1.2.5.7", r["lines"][0][1])
        self.assertTrue(all(level == "ok" for level, _ in r["lines"]))

    def test_connection_report_missing_scopes(self):
        bambuddy_routes(self.server, permissions=["printers:read", "queue:read", "camera:view"])
        r = run_connection_test(self.client())
        self.assertFalse(r["ok"])
        text = " ".join(t for _, t in r["lines"])
        self.assertIn("can_manage_library", text)
        self.assertIn("can_queue", text)

    def test_connection_report_without_control_is_only_a_warning(self):
        bambuddy_routes(self.server, permissions=["printers:read", "queue:read", "camera:view", "library:upload", "queue:create"])
        r = run_connection_test(self.client())
        self.assertTrue(r["ok"])
        warning = [t for level, t in r["lines"] if level == "warn"]
        self.assertEqual(len(warning), 1)
        self.assertIn("'Control Printer' (can_control_printer)", warning[0])

    def test_connection_report_lists_extra_headers_and_skipped_lines(self):
        conn = Connection(self.server.url, api_key=KEY, timeout=5, extra_headers=(("X-Proxy-Token", "s3cret"),),
                          header_problems=("Extra header line 2 is not 'Name: value'.",))
        r = run_connection_test(BambuddyClient(conn))
        self.assertTrue(r["ok"])
        text = " ".join(t for _, t in r["lines"])
        self.assertIn("X-Proxy-Token", text)
        self.assertNotIn("s3cret", text)
        self.assertEqual(r["lines"][0][0], "warn")

    def test_connection_report_without_key_on_open_server(self):
        bambuddy_routes(self.server, auth_enabled=False)
        r = run_connection_test(self.client(api_key=""))
        self.assertTrue(r["ok"])
        self.assertEqual(r["lines"][-1][0], "warn")

    def test_connection_report_without_key_on_protected_server(self):
        r = run_connection_test(self.client(api_key=""))
        self.assertFalse(r["ok"])
        self.assertIn("API key", r["lines"][-1][1])


class TlsTest(unittest.TestCase):
    def test_self_signed_hint(self):
        # A TLS client against a plain-HTTP port fails in the handshake; the message must say
        # what to check rather than leak a raw ssl error string only.
        server = FakeServer()
        try:
            url = server.url.replace("http://", "https://")
            with self.assertRaises(BambuddyError) as e:
                BambuddyClient(Connection(url, timeout=3)).version()
            self.assertIn(e.exception.kind, ("tls", "unreachable"))
        finally:
            server.close()

    def test_ca_file_option_is_used(self):
        with tempfile.NamedTemporaryFile("w", suffix=".pem") as f:
            f.write("not a certificate")
            f.flush()
            with self.assertRaises(Exception):
                BambuddyClient(Connection("https://example.invalid", ca_file=f.name))


if __name__ == "__main__":
    unittest.main()


_AUDIT_EVENTS: list | None = None  # set to a list to record socket events (the hook stays installed)


def _record_audit(event, args):
    if _AUDIT_EVENTS is not None and event in ("socket.getaddrinfo", "socket.connect"):
        _AUDIT_EVENTS.append((event, args[0] if event == "socket.getaddrinfo" else args[1]))


sys.addaudithook(_record_audit)


class _NeverConnects(socket.socket):
    """A stand-in for an address family whose route goes nowhere: a listening socket is never
    reported writable, so the attempt stays pending like an unanswered SYN."""

    def connect_ex(self, address):
        self.bind(("127.0.0.1", 0))
        self.listen()
        return errno.EINPROGRESS


class StaggeredConnectTest(unittest.TestCase):
    """bambuddy._connect: a dead address family must not cost the full timeout (RFC 8305)."""

    def setUp(self):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        bb._last_good.clear()

    def tearDown(self):
        self.listener.close()
        bb._last_good.clear()

    def dead_ipv6(self):
        """getaddrinfo answers IPv6 first (as for a Cloudflare host); IPv6 never connects."""
        v6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", self.port, 0, 0))
        v4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", self.port))
        real = socket.socket

        def make(family=socket.AF_INET, kind=socket.SOCK_STREAM, *args):
            return _NeverConnects(socket.AF_INET, kind) if family == socket.AF_INET6 else real(family, kind, *args)

        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(bb.socket, "getaddrinfo", return_value=[v6, v6, v4, v4]))
        stack.enter_context(mock.patch.object(bb.socket, "socket", side_effect=make))
        return stack

    def test_a_dead_family_costs_only_the_attempt_delay(self):
        with self.dead_ipv6():
            start = time.monotonic()
            sock = bb._connect(("localhost", self.port), timeout=8)
            elapsed = time.monotonic() - start
        with sock:
            self.assertEqual(sock.getpeername(), ("127.0.0.1", self.port))
            self.assertEqual(sock.gettimeout(), 8)  # blocking again, with the request timeout
        self.assertLess(elapsed, 2.0)  # not 2 x 8 s
        self.assertEqual(bb._last_good[("localhost", self.port)], socket.AF_INET)

    def test_the_family_that_worked_is_tried_first(self):
        bb._last_good[("localhost", self.port)] = socket.AF_INET
        with self.dead_ipv6(), mock.patch.object(bb, "CONNECT_ATTEMPT_DELAY_S", 30):
            start = time.monotonic()
            with bb._connect(("localhost", self.port), timeout=8) as sock:
                self.assertEqual(sock.getpeername(), ("127.0.0.1", self.port))
            self.assertLess(time.monotonic() - start, 2.0)  # did not wait for IPv6

    def test_only_dead_families_time_out(self):
        with self.dead_ipv6(), mock.patch.object(bb.socket, "getaddrinfo",
                                                 return_value=[(socket.AF_INET6, 1, 6, "", ("2001:db8::1", 1, 0, 0))]):
            start = time.monotonic()
            with self.assertRaises(TimeoutError):
                bb._connect(("localhost", self.port), timeout=0.5)
            self.assertLess(time.monotonic() - start, 2.0)

    def test_audited_targets_are_the_host_never_an_ip(self):
        # OrcaSlicer 2.5.0-beta and later judge these events from plugin code on their own target;
        # an IP address would ask the user about every address of the host.
        global _AUDIT_EVENTS
        _AUDIT_EVENTS = []
        try:
            with bb._connect(("localhost", self.port), timeout=5):
                pass
            events = list(_AUDIT_EVENTS)
        finally:
            _AUDIT_EVENTS = None
        self.assertIn(("socket.getaddrinfo", "localhost"), events)
        connects = [target for event, target in events if event == "socket.connect"]
        self.assertTrue(connects)
        self.assertTrue(all(target[0] == "localhost" for target in connects), connects)

    def test_refused_everywhere_is_a_refused_connection(self):
        closed = socket.create_server(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        with self.assertRaises(ConnectionRefusedError):
            bb._connect(("127.0.0.1", port), timeout=5)

    def test_family_order(self):
        v6, v4 = (socket.AF_INET6, 1, 6, "", ("2001:db8::1", 443, 0, 0)), (socket.AF_INET, 1, 6, "", ("192.0.2.10", 443))
        self.assertEqual(bb._families([v6, v6, v4, v4]), [socket.AF_INET6, socket.AF_INET])
        self.assertEqual(bb._families([v6, v4], first=socket.AF_INET), [socket.AF_INET, socket.AF_INET6])
        self.assertEqual(bb._families([v4], first=socket.AF_INET6), [socket.AF_INET])

    def test_the_client_uses_it(self):
        server = FakeServer()
        try:
            bambuddy_routes(server)
            client = BambuddyClient(Connection(base_url=server.url, api_key=KEY))
            with mock.patch.object(bb, "_connect", wraps=bb._connect) as connect:
                client.printers()
            connect.assert_called_once()
        finally:
            server.close()

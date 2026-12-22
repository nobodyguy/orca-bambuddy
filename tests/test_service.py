import json
import os
import shutil
import tempfile
import time
import unittest
import zipfile
from types import SimpleNamespace
from unittest import mock

from fakes import FIXTURES, H2D_PRINTER, H2D_STATUS, FakeHost, FakeServer, bambuddy_routes, make_sliced_3mf

from orca_bambuddy import bambu_dialect as bd
from orca_bambuddy import service as svc

X1C_FILE = os.path.join(FIXTURES, "cube_x1c.gcode.3mf")
A1M_FILE = os.path.join(FIXTURES, "cube_a1m.gcode.3mf")


class SettingsTest(unittest.TestCase):
    def test_secrets_are_not_sent_to_pages(self):
        cfg = svc.merge_settings({"base_url": "http://b", "api_key": "k", "cf_client_secret": "s"})
        pub = svc.public_settings(cfg)
        self.assertNotIn("api_key", pub)
        self.assertNotIn("cf_client_secret", pub)
        self.assertTrue(pub["has_api_key"] and pub["has_cf_client_secret"])

    def test_empty_secret_field_keeps_saved_secret(self):
        cfg = svc.merge_settings({"api_key": "old"})
        self.assertEqual(svc.apply_settings_update(cfg, {"api_key": "", "base_url": " http://b "})["api_key"], "old")
        self.assertEqual(svc.apply_settings_update(cfg, {"api_key": "new"})["api_key"], "new")
        self.assertEqual(svc.apply_settings_update(cfg, {"api_key": "", "clear_api_key": True})["api_key"], "")

    def test_types_and_unknown_keys(self):
        cfg = svc.apply_settings_update(svc.merge_settings({}), {"timeout_s": "30", "verify_tls": 0, "evil": 1, "default_action": "x"})
        self.assertEqual((cfg["timeout_s"], cfg["verify_tls"], cfg["default_action"]), (30, False, "print"))
        self.assertNotIn("evil", cfg)

    def test_extra_headers_are_a_secret_setting(self):
        cfg = svc.merge_settings({"extra_headers": "X-Proxy-Token: s3cret\nRemote-User: jan"})
        pub = svc.public_settings(cfg)
        self.assertNotIn("extra_headers", pub)
        self.assertTrue(pub["has_extra_headers"])
        self.assertEqual(pub["extra_header_names"], ["X-Proxy-Token", "Remote-User"])
        self.assertNotIn("s3cret", json.dumps(pub))
        self.assertEqual(svc.apply_settings_update(cfg, {"extra_headers": ""})["extra_headers"], cfg["extra_headers"])
        self.assertEqual(svc.apply_settings_update(cfg, {"extra_headers": "", "clear_extra_headers": True})["extra_headers"], "")
        self.assertEqual(svc.apply_settings_update(cfg, {"extra_headers": "X-A: 1"})["extra_headers"], "X-A: 1")

    def test_malformed_extra_headers_are_refused_on_save(self):
        with self.assertRaises(ValueError) as e:
            svc.apply_settings_update(svc.merge_settings({}), {"extra_headers": "Content-Type: text/plain"})
        self.assertIn("Content-Type", str(e.exception))

    def test_connection_skips_bad_header_lines(self):
        conn = svc.make_connection({"base_url": "http://b", "extra_headers": "X-Ok: 1\nnonsense"})
        self.assertEqual(conn.extra_headers, (("X-Ok", "1"),))
        self.assertEqual(len(conn.header_problems), 1)

    def test_cloudflare_token_only_when_enabled(self):
        cfg = svc.merge_settings({"base_url": "http://b", "cf_client_id": "i", "cf_client_secret": "s"})
        self.assertFalse(svc.make_connection(cfg).uses_cloudflare_access)
        cfg["cf_access_enabled"] = True
        self.assertTrue(svc.make_connection(cfg).uses_cloudflare_access)


class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        self.state = bambuddy_routes(self.server)
        self.host = FakeHost()
        self.storage = tempfile.mkdtemp()
        self.service = svc.Service(self.host, self.storage)
        self.service.configure({"base_url": self.server.url, "api_key": "k"})

    def tearDown(self):
        self.service.stop()
        self.server.close()
        shutil.rmtree(self.storage)

    def queued(self):
        return [json.loads(r["body"]) for r in self.server.requests if r["path"] == "/api/v1/queue/"]


class SendTest(ServiceTestBase):
    def send(self, **kw):
        job = svc.SendJob(**{"path": X1C_FILE, "action": "print", "printer_id": 1, "label": "X1C Office", **kw})
        progress = []
        result = self.service.send(job, lambda pct, text: progress.append(pct))
        return result, progress

    def test_print_now(self):
        result, progress = self.send()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.queued(), [{"library_file_id": 1, "printer_id": 1, "manual_start": False, "plate_id": 1}])
        self.assertIn("starts as soon as the printer is free", result["message"])
        self.assertEqual(progress[-1], 100)
        self.assertEqual(self.host.notes[-1][0], "success")
        self.assertEqual(self.host.last("focus")["printer_id"], 1)

    def test_add_to_queue_is_staged(self):
        result, _ = self.send(action="queue")
        self.assertTrue(result["ok"])
        self.assertTrue(self.queued()[0]["manual_start"])

    def test_store_only_does_not_queue(self):
        result, _ = self.send(action="store", printer_id=None)
        self.assertTrue(result["ok"])
        self.assertEqual(self.queued(), [])
        self.assertIn("library", result["message"])

    def test_any_printer_of_model(self):
        result, _ = self.send(printer_id=None, target_model="X1C", label="Any X1C")
        self.assertTrue(result["ok"])
        self.assertEqual(self.queued()[0]["target_model"], "X1C")

    def test_wrong_model_is_blocked_before_upload(self):
        result, _ = self.send(path=A1M_FILE)
        self.assertFalse(result["ok"])
        self.assertIn("sliced for A1 Mini", result["message"])
        self.assertEqual(self.state["files"], {})
        self.assertEqual(self.host.notes[-1][0], "error")

    def test_all_plates_become_one_queue_item_each(self):
        with tempfile.TemporaryDirectory() as d:
            path = make_sliced_3mf(os.path.join(d, "all.gcode.3mf"), plates=(1, 2, 3))
            result, _ = self.send(path=path)
            self.assertTrue(result["ok"])
            self.assertEqual([q["plate_id"] for q in self.queued()], [1, 2, 3])
            result, _ = self.send(path=path, plate=2, action="queue")
        self.assertEqual(self.queued()[-1]["plate_id"], 2)

    def test_identical_file_is_uploaded_once(self):
        self.send()
        self.server.route("GET", "/api/v1/library/files/1", body={"id": 1, "file_hash": svc.sha256_of(X1C_FILE)})
        self.send()
        self.assertEqual(len(self.state["files"]), 1)
        self.assertEqual([q["library_file_id"] for q in self.queued()], [1, 1])
        # The cache survives a restart: it lives in the plugin's storage folder.
        with open(os.path.join(self.storage, "state.json")) as f:
            self.assertIn(svc.sha256_of(X1C_FILE), json.load(f)["uploads"])

    def test_server_side_duplicate_keeps_the_older_file(self):
        self.server.routes[("POST", "/api/v1/library/files")] = lambda req: (200, {}, {"id": 9, "duplicate_of": 4})
        self.server.route("DELETE", "/api/v1/library/files/9", body={"message": "moved to trash"})
        result, _ = self.send()
        self.assertTrue(result["ok"])
        self.assertEqual(self.queued()[0]["library_file_id"], 4)
        self.assertIn("DELETE", [r["method"] for r in self.server.requests])

    def test_keep_policy_uploads_again(self):
        self.service.configure({"base_url": self.server.url, "duplicate_policy": "keep"})
        self.send()
        self.send()
        self.assertEqual(len(self.state["files"]), 2)

    def test_upload_limit_behind_cloudflare(self):
        self.service.configure({"base_url": self.server.url, "upload_limit_mb": 0, "cf_access_enabled": True,
                                "cf_client_id": "i", "cf_client_secret": "s"})
        with tempfile.TemporaryDirectory() as d, mock.patch.object(svc, "CLOUDFLARE_FREE_UPLOAD_LIMIT_MB", 1):
            big = make_sliced_3mf(os.path.join(d, "big.gcode.3mf"))
            with zipfile.ZipFile(big, "a", zipfile.ZIP_STORED) as zf:
                zf.writestr("Metadata/plate_1.png", os.urandom(2 * 1024 * 1024))
            result, _ = self.send(path=big)
        self.assertFalse(result["ok"])
        self.assertIn("upload limit is 1 MB", result["message"])
        self.assertEqual(self.state["files"], {})

    def test_not_configured(self):
        self.service.configure({})
        result, _ = self.send()
        self.assertFalse(result["ok"])
        self.assertIn("URL", result["message"])


class AgentTest(ServiceTestBase):
    def setUp(self):
        super().setUp()
        self.events = []
        for key in ("ssdp", "local_message", "local_connect", "printer_connected"):
            self.service.agent.callbacks[key] = lambda *a, k=key: self.events.append((k, a))
        self.service.ensure_started()
        self.service.agent.next_push = float("inf")  # the tests push themselves

    def params(self, **kw):
        base = dict(dev_id="bambuddy-00M01", dev_name="", filename=X1C_FILE, project_name="cube", task_name="",
                    plate_index=1, auto_bed_leveling=2, task_bed_leveling=False, auto_flow_cali=2, task_flow_cali=False,
                    auto_offset_cali=2, task_vibration_cali=True, task_layer_inspect=False, task_record_timelapse=False,
                    task_use_ams=True, ams_mapping="[0]")
        base.update(kw)
        return SimpleNamespace(**base)

    def test_discovery_announces_every_active_printer(self):
        self.service.agent_announce()
        recs = [json.loads(a[0]) for k, a in self.events if k == "ssdp"]
        self.assertEqual([r["dev_id"] for r in recs], ["bambuddy-00M01", "bambuddy-00M02", "bambuddy-03A01"])
        self.assertEqual([r["dev_type"] for r in recs], ["BL-P001", "BL-P001", "N1"])

    def test_connect_reports_version_status_then_connected(self):
        self.service.agent_announce()
        self.events.clear()
        self.service.agent.connected = "bambuddy-00M01"
        self.service.agent_connect("bambuddy-00M01", "code")
        kinds = [k for k, _ in self.events]
        self.assertEqual(kinds, ["local_message", "local_message", "local_connect", "printer_connected"])
        self.assertIn("get_version", self.events[0][1][1])
        self.assertIn("push_status", self.events[1][1][1])
        self.assertEqual(self.events[2][1][0], 0)

    def test_connect_to_unknown_printer_fails_cleanly(self):
        self.service.agent_connect("bambuddy-gone", "code")
        self.assertEqual(self.events[-1][0], "local_connect")
        self.assertEqual(self.events[-1][1][0], 1)

    def pushes(self):
        return [json.loads(a[1])["print"] for k, a in self.events if k == "local_message" and "push_status" in a[1]]

    def test_connect_to_a_print_host_device_explains(self):
        # OrcaSlicer makes this device from the preset's print host field.
        self.service.agent_connect("192.168.1.50:8000", "88888888")
        self.assertEqual(self.events[-1][0], "local_connect")
        self.assertEqual(self.events[-1][1][0], 1)
        self.assertIn("print host", self.host.notes[-1][1])

    def test_connect_reports_why_the_printer_list_failed(self):
        self.server.route("GET", "/api/v1/printers/", status=401, body={"detail": "Invalid API key"})
        self.service.agent_connect("bambuddy-00M01", "code")
        self.assertEqual(self.events[-1][1][0], 1)
        self.assertIn("API key", self.events[-1][1][2])
        self.assertEqual(self.host.notes[-1][0], "error")

    def test_status_keeps_coming_while_bambuddy_does_not_answer(self):
        self.service.agent_announce()
        self.service.agent.connected = "bambuddy-00M01"
        self.service.agent_push_status()
        self.server.route("GET", "/api/v1/printers/1/status", status=502, body={"detail": "Bad gateway"})
        self.service.agent_push_status()  # last known status
        self.assertEqual([p["gcode_state"] for p in self.pushes()], ["IDLE", "IDLE"])
        self.assertEqual(self.host.notes, [])
        with mock.patch.object(svc, "STATUS_STALE_S", 0):
            self.service.agent_push_status()
            self.service.agent_push_status()
        self.assertEqual([p["gcode_state"] for p in self.pushes()][2:], ["OFFLINE", "OFFLINE"])
        self.assertEqual([lvl for lvl, _ in self.host.notes], ["warning"])  # once
        self.server.route("GET", "/api/v1/printers/1/status", body={"id": 1, "connected": True, "state": "RUNNING"})
        self.service.agent_push_status()
        self.assertEqual(self.pushes()[-1]["gcode_state"], "RUNNING")
        self.assertEqual(self.host.notes[-1][0], "info")

    def test_status_without_any_answer_is_offline(self):
        self.service.agent_announce()
        self.server.route("GET", "/api/v1/printers/1/status", status=502, body={"detail": "Bad gateway"})
        self.service.agent.connected = "bambuddy-00M01"
        self.service.agent_push_status()
        self.assertEqual(self.pushes()[-1]["gcode_state"], "OFFLINE")

    def test_camera_url_of_the_connected_printer(self):
        self.assertEqual(self.service.camera_url(), "")  # nothing connected
        self.service.agent_announce()
        self.service.agent.connected = "bambuddy-00M02"
        for _ in range(50):  # the relay binds on its own thread
            url = self.service.camera_url()
            if url:
                break
            __import__("time").sleep(0.05)
        self.assertRegex(url, r"^http://127\.0\.0\.1:\d+/[\w-]+/2$")
        self.assertEqual(self.service.camera_url(), url)  # a changed URL would stop playback
        self.assertIn("bambuddy-camera", [t.name for t in __import__("threading").enumerate()])
        self.service.configure({"base_url": ""})
        self.assertEqual(self.service.camera_url(), "")

    def test_camera_failures_notify_once_per_streak(self):
        self.service._camera_failed("Camera not reachable")
        self.service._camera_failed("Camera not reachable")
        self.assertEqual(self.host.notes, [("warning", "Bambuddy camera: Camera not reachable")])
        self.service._camera_opened()
        self.service._camera_failed("Camera not reachable")
        self.assertEqual(len(self.host.notes), 2)

    def test_camera_stream_without_a_client(self):
        self.service.configure({"base_url": ""})
        with self.assertRaises(svc.BambuddyError):
            self.service.open_camera_stream(1)

    def test_device_thread_connects(self):
        self.assertIn("bambuddy-device", [t.name for t in __import__("threading").enumerate()])
        self.service.agent_announce()
        self.events.clear()
        self.service.agent.connected = "bambuddy-00M01"
        self.service.submit_device(self.service.agent_connect, "bambuddy-00M01", "code")
        for _ in range(50):
            if any(k == "printer_connected" for k, _ in self.events):
                break
            __import__("time").sleep(0.1)
        self.assertEqual(self.events[-1][0], "printer_connected")

    def test_commands(self):
        self.assertEqual(self.service.agent_command("d", '{"info":{"command":"get_version"}}'), bd.OK)
        self.assertEqual(self.service.agent_command("d", '{"pushing":{"command":"pushall"}}'), bd.OK)
        self.assertEqual(self.service.agent_command("d", '{"print":{"command":"pause"}}'), bd.ERR_NOT_SUPPORTED)

    # -- Device tab moves and homing --

    def motion_requests(self, count, timeout=5.0):
        """The jog/home requests, once ``count`` of them reached the server (device thread)."""
        deadline = time.monotonic() + timeout
        while True:
            reqs = [r for r in self.server.requests if r["method"] == "POST" and r["path"].startswith("/api/v1/printers/")]
            if len(reqs) >= count or time.monotonic() > deadline:
                return [r["path"].removeprefix("/api/v1/printers/") for r in reqs]
            time.sleep(0.05)

    def test_moves_and_home_go_to_bambuddy_in_click_order(self):
        self.service.agent_announce()
        dev = "bambuddy-00M02"
        self.assertEqual(self.service.agent_move(dev, "X", 10.0), bd.OK)
        self.assertEqual(self.service.agent_move(dev, "Y", -1.0), bd.OK)
        self.assertEqual(self.service.agent_move(dev, "Z", -10.0), bd.OK)
        self.assertEqual(self.service.agent_home(dev, False), bd.OK)
        self.assertEqual(
            self.motion_requests(4),
            ["2/xy-jog?x=10.0&y=0.0", "2/xy-jog?x=0.0&y=-1.0", "2/bed-jog?distance=-10.0", "2/home-axes"],
        )
        self.assertEqual(self.host.notes, [])

    def test_extruder_is_not_supported_and_zero_is_no_move(self):
        self.assertEqual(self.service.agent_move("bambuddy-00M01", "E", 10.0), bd.ERR_NOT_SUPPORTED)
        self.assertEqual(self.service.agent_move("bambuddy-00M01", "X", 0.0), bd.OK)
        time.sleep(0.3)
        self.assertEqual(self.motion_requests(0, timeout=0), [])

    def test_no_homing_while_paused(self):
        # Paused: OrcaSlicer would home X only, Bambuddy would home every axis.
        self.assertEqual(self.service.agent_home("bambuddy-00M01", True), bd.ERR_FAILED)
        self.assertEqual(self.host.notes, [("warning", svc.HOME_WHILE_PAUSED)])
        time.sleep(0.3)
        self.assertEqual(self.motion_requests(0, timeout=0), [])

    def test_move_without_control_permission_is_reported_once(self):
        self.service.agent_announce()
        self.server.route("POST", "/api/v1/printers/1/xy-jog", status=403,
                          body={"detail": "API key does not have 'can_control_printer' permission"})
        for _ in range(3):
            self.service._control("bambuddy-00M01", "move X by +10 mm", lambda c, pid: c.xy_jog(pid, x=10.0))
        self.assertEqual(len(self.host.notes), 1)
        level, text = self.host.notes[0]
        self.assertEqual(level, "error")
        self.assertIn("could not move X by +10 mm (X1C Office)", text)
        self.assertIn("can_control_printer", text)
        self.assertIn("'Control Printer'", text)
        # A success ends the streak; the next failure is reported again.
        self.service._control("bambuddy-00M01", "home the axes", lambda c, pid: c.home_axes(pid))
        self.service._control("bambuddy-00M01", "move X by +10 mm", lambda c, pid: c.xy_jog(pid, x=10.0))
        self.assertEqual(len(self.host.notes), 2)

    def test_move_of_an_unknown_printer_or_without_url(self):
        self.service._control("bambuddy-gone", "home the axes", lambda c, pid: self.fail("sent"))
        self.assertIn("no longer has this printer", self.host.notes[-1][1])
        self.service.configure({"base_url": ""})
        self.service._control("bambuddy-00M01", "home the axes", lambda c, pid: self.fail("sent"))
        self.assertIn("Bambuddy URL not set", self.host.notes[-1][1])

    def test_move_without_threads(self):
        service = svc.Service(self.host, self.storage)
        self.assertEqual(service.agent_move("bambuddy-00M01", "X", 1.0), bd.ERR_FAILED)
        self.assertIn("background threads", self.host.notes[-1][1])

    # -- Device tab Lamp switch --

    def lamp(self, node, mode):
        # DevLampCtrl.cpp: what the Lamp switch publishes, once per node
        return json.dumps({"system": {"command": "ledctrl", "led_node": node, "sequence_id": "1", "led_mode": mode,
                                      "led_on_time": 500, "led_off_time": 500, "loop_times": 0, "interval_time": 0}})

    def light_requests(self, count, timeout=5.0):
        """The chamber-light requests, once ``count`` reached the server (device thread)."""
        deadline = time.monotonic() + timeout
        while True:
            reqs = [r["path"] for r in self.server.requests if "/chamber-light" in r["path"]]
            if len(reqs) >= count or time.monotonic() > deadline:
                return reqs
            time.sleep(0.05)

    def test_lamp_switch_is_one_request_to_bambuddy(self):
        self.service.agent_announce()
        dev = "bambuddy-00M02"
        self.assertEqual(self.service.agent_command(dev, self.lamp("chamber_light", "on")), bd.OK)
        self.assertEqual(self.service.agent_command(dev, self.lamp("chamber_light2", "on")), bd.OK)
        self.assertEqual(self.service.agent_command(dev, self.lamp("chamber_light", "off")), bd.OK)
        self.assertEqual(self.service.agent_command(dev, self.lamp("chamber_light2", "off")), bd.OK)
        time.sleep(0.3)
        self.assertEqual(self.light_requests(2),
                         ["/api/v1/printers/2/chamber-light?on=true", "/api/v1/printers/2/chamber-light?on=false"])
        self.assertEqual(self.host.notes, [])

    def test_other_lights_and_effects_are_not_supported(self):
        self.assertEqual(self.service.agent_command("d", self.lamp("chamber_light", "flashing")), bd.ERR_NOT_SUPPORTED)
        self.assertEqual(self.service.agent_command("d", self.lamp("work_light", "on")), bd.ERR_NOT_SUPPORTED)
        time.sleep(0.3)
        self.assertEqual(self.light_requests(0, timeout=0), [])

    def test_switched_light_is_shown_until_bambuddy_reports_it(self):
        self.service.agent_announce()
        dev = "bambuddy-00M01"
        self.service.agent.connected = dev
        self.server.route("GET", "/api/v1/printers/1/status", body={"connected": True, "state": "IDLE", "chamber_light": False})
        self.assertEqual(self.service.agent_light(dev, "chamber_light", "on"), bd.OK)  # runs on the device thread
        self.light_requests(1)
        for _ in range(50):
            if dev in self.service.agent.requested:
                break
            time.sleep(0.05)

        def light():
            return self.pushes()[-1]["lights_report"][0]["mode"]

        self.service.agent_push_status()
        self.assertEqual(light(), "on")  # Bambuddy still says off: the switch stays on
        self.server.route("GET", "/api/v1/printers/1/status", body={"connected": True, "state": "IDLE", "chamber_light": True})
        self.service.agent_push_status()
        self.assertEqual(light(), "on")
        self.assertNotIn(dev, self.service.agent.requested)  # Bambuddy agrees: done
        self.server.route("GET", "/api/v1/printers/1/status", body={"connected": True, "state": "IDLE", "chamber_light": False})
        self.service.agent_push_status()
        self.assertEqual(light(), "off")  # switched at the printer: follow Bambuddy again

    def test_requested_light_expires(self):
        self.service.agent_announce()
        dev = "bambuddy-00M01"
        self.service.agent.connected = dev
        self.server.route("GET", "/api/v1/printers/1/status", body={"connected": True, "state": "IDLE", "chamber_light": False})
        self.service.agent.requested[dev] = {"chamber_light": (True, time.monotonic() - 1)}  # never switched
        self.service.agent_push_status()
        self.assertEqual(self.pushes()[-1]["lights_report"], [{"node": "chamber_light", "mode": "off"}])
        self.assertEqual(self.service.agent.requested, {})

    def test_light_without_control_permission_is_reported_once(self):
        self.service.agent_announce()
        self.server.route("POST", "/api/v1/printers/1/chamber-light", status=403,
                          body={"detail": "API key does not have 'can_control_printer' permission"})
        call = lambda c, pid: c.set_chamber_light(pid, True)  # noqa: E731
        for _ in range(3):
            self.service._control("bambuddy-00M01", "turn the light on", call)
        self.assertEqual(len(self.host.notes), 1)
        level, text = self.host.notes[0]
        self.assertEqual(level, "error")
        self.assertIn("could not turn the light on (X1C Office)", text)
        self.assertIn("'Control Printer'", text)
        self.assertEqual(self.service.agent.requested, {})
        # A success ends the streak; the next failure is reported again.
        self.server.route("POST", "/api/v1/printers/1/chamber-light", body={"success": True})
        self.service._control("bambuddy-00M01", "turn the light on", call)
        self.server.route("POST", "/api/v1/printers/1/chamber-light", status=400, body={"detail": "Printer not connected"})
        self.service._control("bambuddy-00M01", "turn the light on", call)
        self.assertEqual(len(self.host.notes), 2)
        self.assertIn("Printer not connected", self.host.notes[-1][1])

    def test_control_of_an_unknown_printer_or_without_url(self):
        self.service._control("bambuddy-gone", "turn the light on", lambda c, pid: self.fail("sent"))
        self.assertIn("no longer has this printer", self.host.notes[-1][1])
        self.service.configure({"base_url": ""})
        self.service._control("bambuddy-00M01", "turn the light on", lambda c, pid: self.fail("sent"))
        self.assertIn("Bambuddy URL not set", self.host.notes[-1][1])

    def test_light_without_threads(self):
        service = svc.Service(self.host, self.storage)
        self.assertEqual(service.agent_command("bambuddy-00M01", self.lamp("chamber_light", "on")), bd.ERR_FAILED)
        self.assertIn("background threads", self.host.notes[-1][1])

    # -- Device tab stop button --

    def stop_requests(self, count, timeout=5.0):
        deadline = time.monotonic() + timeout
        while True:
            reqs = [r["path"] for r in self.server.requests if r["path"].endswith("/print/stop")]
            if len(reqs) >= count or time.monotonic() > deadline:
                return reqs
            time.sleep(0.05)

    def test_stop_button_stops_the_print_in_bambuddy(self):
        self.service.agent_announce()
        # MachineObject::command_task_abort, after "Are you sure you want to stop this print?"
        abort = '{"print": {"command": "stop", "param": "", "sequence_id": "20005"}}'
        self.assertEqual(self.service.agent_command("bambuddy-00M02", abort), bd.OK)
        self.assertEqual(self.stop_requests(1), ["/api/v1/printers/2/print/stop"])
        # MachineObject::command_hms_stop: the Stop of an HMS error dialog
        hms = '{"print": {"command": "stop", "err": "0300_0100", "param": "reserve", "job_id": "7", "sequence_id": "20006"}}'
        self.assertEqual(self.service.agent_command("bambuddy-00M02", hms), bd.OK)
        self.assertEqual(len(self.stop_requests(2)), 2)
        self.assertEqual(self.host.notes, [])

    def test_stop_failure_is_reported(self):
        self.service.agent_announce()
        self.server.route("POST", "/api/v1/printers/1/print/stop", status=403,
                          body={"detail": "API key does not have 'can_control_printer' permission"})
        self.service._control("bambuddy-00M01", "stop the print", lambda c, pid: c.stop_print(pid))
        text = self.host.notes[-1][1]
        self.assertIn("could not stop the print (X1C Office)", text)
        self.assertIn("'Control Printer'", text)

    def test_pause_and_resume_are_still_not_supported(self):
        for command in ("pause", "resume"):
            msg = json.dumps({"print": {"command": command, "param": "", "sequence_id": "1"}})
            self.assertEqual(self.service.agent_command("bambuddy-00M01", msg), bd.ERR_NOT_SUPPORTED)

    # -- Device tab speed --

    def speed(self, level):
        # MachineObject::command_set_printing_speed
        return json.dumps({"print": {"command": "print_speed", "sequence_id": "1", "param": str(level)}})

    def speed_requests(self, count, timeout=5.0):
        deadline = time.monotonic() + timeout
        while True:
            reqs = [r["path"] for r in self.server.requests if "/print-speed" in r["path"]]
            if len(reqs) >= count or time.monotonic() > deadline:
                return reqs
            time.sleep(0.05)

    def test_speed_popup_is_one_request_to_bambuddy(self):
        self.service.agent_announce()
        dev = "bambuddy-00M02"
        self.assertEqual(self.service.agent_command(dev, self.speed(3)), bd.OK)
        self.assertEqual(self.service.agent_command(dev, self.speed(1)), bd.OK)
        self.assertEqual(self.speed_requests(2),
                         ["/api/v1/printers/2/print-speed?mode=3", "/api/v1/printers/2/print-speed?mode=1"])
        self.assertEqual(self.host.notes, [])

    def test_unknown_speed_level_is_not_supported(self):
        self.assertEqual(self.service.agent_command("d", self.speed(5)), bd.ERR_NOT_SUPPORTED)
        self.assertEqual(self.service.agent_command("d", '{"print": {"command": "print_speed"}}'), bd.ERR_NOT_SUPPORTED)
        time.sleep(0.3)
        self.assertEqual(self.speed_requests(0, timeout=0), [])

    def test_set_speed_is_shown_until_bambuddy_reports_it(self):
        self.service.agent_announce()
        dev = "bambuddy-00M01"
        self.service.agent.connected = dev
        status = {"connected": True, "state": "RUNNING", "speed_level": 2, "chamber_light": False}
        self.server.route("GET", "/api/v1/printers/1/status", body=status)
        self.service.agent_speed(dev, 4)
        self.speed_requests(1)
        for _ in range(50):
            if dev in self.service.agent.requested:
                break
            time.sleep(0.05)
        self.service.agent_push_status()
        self.assertEqual((self.pushes()[-1]["spd_lvl"], self.pushes()[-1]["spd_mag"]), (4, 166))  # held
        self.server.route("GET", "/api/v1/printers/1/status", body={**status, "speed_level": 4})
        self.service.agent_push_status()
        self.assertNotIn(dev, self.service.agent.requested)  # Bambuddy agrees: done
        self.server.route("GET", "/api/v1/printers/1/status", body=status)
        self.service.agent_push_status()
        self.assertEqual(self.pushes()[-1]["spd_lvl"], 2)  # changed at the printer: follow Bambuddy

    def test_held_controls_are_independent(self):
        self.service.agent_announce()
        dev = "bambuddy-00M01"
        self.service.agent.connected = dev
        now = time.monotonic()
        self.service.agent.requested[dev] = {"chamber_light": (True, now + 60), "speed_level": (3, now - 1)}
        self.server.route("GET", "/api/v1/printers/1/status",
                          body={"connected": True, "state": "RUNNING", "speed_level": 2, "chamber_light": False})
        self.service.agent_push_status()
        p = self.pushes()[-1]
        self.assertEqual((p["lights_report"][0]["mode"], p["spd_lvl"]), ("on", 2))  # light held, speed expired
        self.assertEqual(list(self.service.agent.requested[dev]), ["chamber_light"])

    def test_speed_without_control_permission(self):
        self.service.agent_announce()
        self.server.route("POST", "/api/v1/printers/1/print-speed", status=403,
                          body={"detail": "API key does not have 'can_control_printer' permission"})
        self.service._control("bambuddy-00M01", "set the speed to 166 %", lambda c, pid: c.set_print_speed(pid, 4))
        self.assertIn("could not set the speed to 166 % (X1C Office)", self.host.notes[-1][1])
        self.assertIn("'Control Printer'", self.host.notes[-1][1])
        self.assertEqual(self.service.agent.requested, {})

    # -- Device tab fans --

    def fan_requests(self, count, timeout=5.0):
        deadline = time.monotonic() + timeout
        while True:
            reqs = [r["path"] for r in self.server.requests if "/fan-speed" in r["path"]]
            if len(reqs) >= count or time.monotonic() > deadline:
                return reqs
            time.sleep(0.05)

    def test_fan_popup_sets_the_fans_in_bambuddy(self):
        self.service.agent_announce()
        dev = "bambuddy-00M02"
        # FanControlNew::command_control_fan: M106 for a one-nozzle push, set_fan for a two-nozzle one
        old = '{"print": {"command": "gcode_line", "param": "M106 P1 S255 \\n", "sequence_id": "1"}}'
        self.assertEqual(self.service.agent_command(dev, old), bd.OK)
        new = '{"print": {"command": "set_fan", "sequence_id": "2", "fan_index": 3, "speed": 30}}'
        self.assertEqual(self.service.agent_command(dev, new), bd.OK)
        off = '{"print": {"command": "gcode_line", "param": "M106 P2 S0 \\n", "sequence_id": "3"}}'
        self.assertEqual(self.service.agent_command(dev, off), bd.OK)
        self.assertEqual(self.fan_requests(3), ["/api/v1/printers/2/fan-speed?fan=part&speed=100",
                                                "/api/v1/printers/2/fan-speed?fan=chamber&speed=30",
                                                "/api/v1/printers/2/fan-speed?fan=aux&speed=0"])
        self.assertEqual(self.host.notes, [])

    def test_other_fans_and_gcode_are_not_supported(self):
        for msg in ('{"print": {"command": "gcode_line", "param": "M106 P10 S255 \\n"}}',
                    '{"print": {"command": "set_fan", "fan_index": 6, "speed": 50}}',
                    '{"print": {"command": "gcode_line", "param": "G28 \\n"}}',
                    '{"print": {"command": "set_airduct", "modeId": 1, "submode": -1}}'):
            self.assertEqual(self.service.agent_command("d", msg), bd.ERR_NOT_SUPPORTED, msg)
        time.sleep(0.3)
        self.assertEqual(self.fan_requests(0, timeout=0), [])

    def test_set_fan_is_shown_until_bambuddy_reports_it(self):
        self.service.agent_announce()
        dev = "bambuddy-00M01"
        self.service.agent.connected = dev
        status = {"connected": True, "state": "IDLE", "cooling_fan_speed": 0, "big_fan1_speed": 0, "big_fan2_speed": 0}
        self.server.route("GET", "/api/v1/printers/1/status", body=status)
        self.service.agent_fan(dev, 2, 60)
        self.fan_requests(1)
        for _ in range(50):
            if dev in self.service.agent.requested:
                break
            time.sleep(0.05)
        self.service.agent_push_status()
        self.assertEqual(self.pushes()[-1]["fan_gear"], 153 << 8)  # 60 % of 255, auxiliary byte
        self.server.route("GET", "/api/v1/printers/1/status", body={**status, "big_fan1_speed": 60})
        self.service.agent_push_status()
        self.assertNotIn(dev, self.service.agent.requested)  # Bambuddy agrees: done

    def test_fan_failure_is_reported(self):
        self.service.agent_announce()
        self.server.route("POST", "/api/v1/printers/1/fan-speed", status=403,
                          body={"detail": "API key does not have 'can_control_printer' permission"})
        self.service._control("bambuddy-00M01", "set the part cooling fan to 50 %",
                              lambda c, pid: c.set_fan_speed(pid, "part", 50))
        self.assertIn("could not set the part cooling fan to 50 % (X1C Office)", self.host.notes[-1][1])
        self.assertIn("'Control Printer'", self.host.notes[-1][1])
        self.assertEqual(self.service.agent.requested, {})

    # -- Device tab temperatures --

    def temp_requests(self, count, timeout=5.0):
        deadline = time.monotonic() + timeout
        while True:
            reqs = [r["path"] for r in self.server.requests if "/temperature/" in r["path"]]
            if len(reqs) >= count or time.monotonic() > deadline:
                return reqs
            time.sleep(0.05)

    def test_bed_nozzle_and_chamber_targets_go_to_bambuddy(self):
        self.service.agent_announce()
        dev = "bambuddy-00M02"
        self.assertEqual(self.service.agent_temperature(dev, "bed", 65), bd.OK)  # command_set_bed
        self.assertEqual(self.service.agent_temperature(dev, "nozzle", 230), bd.OK)  # command_set_nozzle
        chamber = '{"print": {"sequence_id": "3", "command": "set_ctt", "ctt_val": 40}}'
        self.assertEqual(self.service.agent_command(dev, chamber), bd.OK)
        self.assertEqual(self.temp_requests(3), ["/api/v1/printers/2/temperature/bed?target=65",
                                                 "/api/v1/printers/2/temperature/nozzle?target=230&nozzle=0",
                                                 "/api/v1/printers/2/temperature/chamber?target=40"])
        self.assertEqual(self.host.notes, [])

    def test_bad_temperature_commands_are_not_supported(self):
        bad = '{"print": {"command": "set_nozzle_temp", "extruder_index": 3, "target_temp": 200}}'
        self.assertEqual(self.service.agent_command("d", bad), bd.ERR_NOT_SUPPORTED)
        self.assertEqual(self.service.agent_temperature("d", "bed", -1), bd.ERR_NOT_SUPPORTED)
        self.assertEqual(self.service.agent_temperature("d", "bed", True), bd.ERR_NOT_SUPPORTED)
        self.assertEqual(self.service.agent_temperature("d", "hotbed", 60), bd.ERR_NOT_SUPPORTED)
        time.sleep(0.3)
        self.assertEqual(self.temp_requests(0, timeout=0), [])

    def test_set_target_is_shown_until_bambuddy_reports_it(self):
        self.service.agent_announce()
        dev = "bambuddy-00M01"
        self.service.agent.connected = dev
        temps = {"nozzle": 30, "nozzle_target": 0, "bed": 25, "bed_target": 0}
        self.server.route("GET", "/api/v1/printers/1/status", body={"connected": True, "state": "IDLE", "temperatures": temps})
        self.service.agent_temperature(dev, "bed", 60)
        self.temp_requests(1)
        for _ in range(50):
            if dev in self.service.agent.requested:
                break
            time.sleep(0.05)
        self.service.agent_push_status()
        p = self.pushes()[-1]
        self.assertEqual((p["bed_target_temper"], p["bed_temper"], p["nozzle_target_temper"]), (60.0, 25.0, 0.0))
        self.assertEqual(self.service.agent.last_status[dev]["temperatures"]["bed_target"], 0)  # not changed in place
        self.server.route("GET", "/api/v1/printers/1/status",
                          body={"connected": True, "state": "IDLE", "temperatures": {**temps, "bed_target": 60.0}})
        self.service.agent_push_status()
        self.assertNotIn(dev, self.service.agent.requested)  # Bambuddy agrees: done

    def test_temperature_failure_is_reported(self):
        self.service.agent_announce()
        self.server.route("POST", "/api/v1/printers/1/temperature/chamber", status=400,
                          body={"detail": "Model X1C does not have an active chamber heater"})
        self.service._control("bambuddy-00M01", "set the chamber to 40 °C",
                              lambda c, pid: c.set_temperature(pid, "chamber", 40))
        self.assertIn("could not set the chamber to 40 °C (X1C Office): Model X1C does not have", self.host.notes[-1][1])

    def run_job(self, kind="print", choose=lambda default: default, **kw):
        self.service.agent_announce()
        updates = []
        code = self.service.agent_job(kind, self.params(**kw), lambda *a: updates.append(a), lambda: False, choose)
        return code, updates

    def test_print_button_queues_with_dialog_options(self):
        code, updates = self.run_job()
        self.assertEqual(code, bd.OK)
        q = self.queued()[0]
        self.assertEqual((q["printer_id"], q["manual_start"], q["plate_id"], q["ams_mapping"]), (1, False, 1, [0]))
        self.assertEqual(updates[0][0], bd.STAGE_CREATE)
        self.assertEqual(updates[-1][0], bd.STAGE_FINISHED)
        self.assertIn(b'filename="cube.gcode.3mf"', self.state["files"][1])

    def test_name_from_print_dialog_wins_over_makerworld_title(self):
        self.service.agent.job_titles["bambuddy-00M01"] = "mesic_maglajz"
        code, _ = self.run_job(project_name="LALuna2")
        self.assertEqual(code, bd.OK)
        self.assertIn(b'filename="mesic_maglajz.gcode.3mf"', self.state["files"][1])
        self.assertNotIn("bambuddy-00M01", self.service.agent.job_titles)

    def test_send_button_never_prints_by_default(self):
        seen = []
        code, _ = self.run_job("send", choose=lambda default: seen.append(default) or default)
        self.assertEqual(code, bd.OK)
        self.assertEqual(seen, ["queue"])
        self.assertTrue(self.queued()[0]["manual_start"])

    def test_user_cancels_the_choice(self):
        code, _ = self.run_job(choose=lambda default: None)
        self.assertEqual(code, bd.ERR_CANCELED)
        self.assertEqual(self.state["files"], {})

    def test_no_question_when_ask_is_off(self):
        self.service.configure({"base_url": self.server.url, "ask_action": False, "default_action": "store"})
        code, _ = self.run_job(choose=lambda default: self.fail("asked"))
        self.assertEqual(code, bd.OK)
        self.assertEqual(self.queued(), [])

    def test_failure_is_reported_to_orcaslicer(self):
        self.server.route("POST", "/api/v1/library/files", status=403, body={"detail": "API key does not have 'can_manage_library' permission"})
        code, updates = self.run_job()
        self.assertEqual(code, bd.ERR_UPLOAD_FAILED)
        self.assertEqual(updates[-1][0], bd.STAGE_ERROR)
        self.assertIn("can_manage_library", updates[-1][2])


class DualHotendAgentTest(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        x1c = {"id": 1, "name": "X1C", "model": "X1C", "serial_number": "00M01", "is_active": True, "nozzle_count": 1}
        bambuddy_routes(self.server, printers=[x1c, H2D_PRINTER],
                        statuses={1: {"id": 1, "connected": True, "state": "IDLE"}, 4: H2D_STATUS})
        self.storage = tempfile.mkdtemp()
        self.service = svc.Service(FakeHost(), self.storage)
        self.service.configure({"base_url": self.server.url, "api_key": "k"})
        self.events = []
        self.service.agent.callbacks["local_message"] = lambda dev, msg: self.events.append(json.loads(msg))

    def tearDown(self):
        self.service.stop()
        self.server.close()
        shutil.rmtree(self.storage)

    def push(self, dev):
        self.service.agent.connected = dev
        self.service.agent_push_status()
        return self.events[-1]["print"]

    def test_only_two_hotend_printers_get_the_device_block(self):
        self.service._fetch_printers(self.service.client)
        h2d = self.push("bambuddy-0948H2D")
        self.assertEqual(h2d["device"]["extruder"]["state"] & 0xF, 2)
        x1c = self.push("bambuddy-00M01")
        self.assertNotIn("device", x1c)
        self.assertNotIn("cfg", x1c)

    def test_two_nozzle_targets(self):
        # StatusPanel on_set_nozzle_temp: both hotends of a two-nozzle printer use set_nozzle_temp.
        self.service._fetch_printers(self.service.client)
        dev = "bambuddy-0948H2D"
        self.push(dev)  # learns that the printer has two hotends
        self.service._submit_control = lambda d, what, call: self.service._control(d, what, call) or bd.OK
        for index, target in ((0, 250), (1, 190)):
            msg = json.dumps({"print": {"sequence_id": "1", "command": "set_nozzle_temp",
                                        "extruder_index": index, "target_temp": target}})
            self.assertEqual(self.service.agent_command(dev, msg), bd.OK)
        paths = [r["path"] for r in self.server.requests if "/temperature/" in r["path"]]
        self.assertEqual(paths, ["/api/v1/printers/4/temperature/nozzle?target=250&nozzle=0",
                                 "/api/v1/printers/4/temperature/nozzle?target=190&nozzle=1"])
        extruders = self.push(dev)["device"]["extruder"]["info"]
        # Bambuddy still reports right 0 / left 220: the new targets are held (temp = target << 16 | current).
        self.assertEqual([e["temp"] >> 16 for e in extruders], [250, 190])
        self.assertEqual(self.service.host.notes, [])

    def test_offline_two_hotend_printer_keeps_two_hotends(self):
        self.service._fetch_printers(self.service.client)
        self.service._printers[1] = dict(H2D_PRINTER, nozzle_count=None)  # known from the status only
        self.push("bambuddy-0948H2D")
        self.server.route("GET", "/api/v1/printers/4/status", body={"id": 4, "connected": False})
        self.assertIn("device", self.push("bambuddy-0948H2D"))


class MilestoneTest(ServiceTestBase):
    def test_start_first_layer_and_error(self):
        self.service._tracked[5] = svc.TrackedJob(5, "cube.gcode.3mf", "X1C Office", False, 1)
        self.server.route("GET", "/api/v1/queue/5", body={"id": 5, "status": "pending", "printer_id": 1})
        self.service.poll_tracked()
        self.assertIn("queued", self.host.notes[-1][1])
        self.server.route("GET", "/api/v1/queue/5", body={"id": 5, "status": "printing", "printer_id": 1})
        self.server.route("GET", "/api/v1/printers/1/status", body={"state": "RUNNING", "layer_num": 1,
                          "hms_errors": [{"code": "0300_0100", "full_code": "03000100000100", "severity": 2, "description": "Nozzle clog"}]})
        self.service.poll_tracked()
        texts = [t for _, t in self.host.notes]
        self.assertTrue(any("started printing" in t for t in texts))
        self.assertTrue(any("Nozzle clog" in t for t in texts))
        self.server.route("GET", "/api/v1/printers/1/status", body={"state": "RUNNING", "layer_num": 2})
        self.service.poll_tracked()
        self.assertIn("first layer finished", self.host.notes[-1][1])
        self.assertNotIn(5, self.service._tracked)
        self.assertEqual(self.host.last("job")["job"]["milestones"], ["first_layer", "queued", "started"])

    def test_failed_queue_item(self):
        self.service._tracked[6] = svc.TrackedJob(6, "cube", "X1C", False, 1)
        self.server.route("GET", "/api/v1/queue/6", body={"id": 6, "status": "failed", "error_message": "Printer offline"})
        self.service.poll_tracked()
        self.assertEqual(self.host.notes[-1], ("error", "cube did not print: Printer offline"))
        self.assertNotIn(6, self.service._tracked)


class PageTest(ServiceTestBase):
    def test_status_table(self):
        self.service.refresh_status()
        msg = self.host.last("printers")
        self.assertIsNone(msg["error"])
        self.assertEqual([p["name"] for p in msg["printers"]], ["X1C Office", "X1C Lab", "A1 mini"])

    def test_status_table_reports_connection_problem(self):
        self.server.route("GET", "/api/v1/printers/", status=401, body={"detail": "Invalid API key"})
        self.service.refresh_status(force_list=True)
        self.assertIn("API key", self.host.last("printers")["error"])

    def test_describe_file_ranks_printers(self):
        self.service.describe_file(X1C_FILE, {"printer_preset": "Bambu Lab X1 Carbon 0.4 nozzle"})
        self.assertEqual(self.host.last("file")["file"]["sliced_model"], "X1C")
        targets = self.host.last("targets")
        self.assertEqual(targets["selected"], "p:2")  # both X1C idle: first by name, "X1C Lab"
        self.assertIn("m:X1C", [t["id"] for t in targets["targets"]])

    def test_page_check_blocks_wrong_printer(self):
        target = {"id": "p:3", "label": "A1 mini", "printer_id": 3, "model": "A1 Mini", "compatible": False}
        self.service.page_check(X1C_FILE, target, "print")
        self.assertEqual(self.host.last("check")["level"], "block")


if __name__ == "__main__":
    unittest.main()

import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from fakes import FIXTURES, make_sliced_3mf

from orca_bambuddy import bambu_dialect as bd
from orca_bambuddy import sliced3mf
from orca_bambuddy.service import job_name_from_params


class SlicedFileTest(unittest.TestCase):
    def test_orcaslicer_export(self):
        info = sliced3mf.inspect(os.path.join(FIXTURES, "cube_x1c.gcode.3mf"))
        self.assertEqual([p.index for p in info.plates], [1])
        self.assertEqual(info.sliced_model, "X1C")
        self.assertEqual(info.printer_preset, "Bambu Lab X1 Carbon 0.4 nozzle")
        self.assertGreater(info.plates[0].prediction_s, 0)
        info = sliced3mf.inspect(os.path.join(FIXTURES, "cube_a1m.gcode.3mf"))
        self.assertEqual(info.sliced_model, "A1 Mini")

    def test_model_id_wins_over_model_name(self):
        with tempfile.TemporaryDirectory() as d:
            info = sliced3mf.inspect(make_sliced_3mf(os.path.join(d, "a.gcode.3mf"), printer_model="Bambu Lab X1 Carbon", model_id="C12"))
        self.assertEqual(info.sliced_model, "P1S")

    def test_all_plates_export(self):
        with tempfile.TemporaryDirectory() as d:
            info = sliced3mf.inspect(make_sliced_3mf(os.path.join(d, "all.gcode.3mf"), plates=(1, 2, 4)))
        self.assertEqual([p.index for p in info.plates], [1, 2, 4])
        self.assertEqual(info.summary()["prediction_s"], 600 + 1200 + 2400)

    def test_rejects_unsliced_and_non_zip(self):
        with tempfile.TemporaryDirectory() as d:
            project = os.path.join(d, "project.3mf")
            with __import__("zipfile").ZipFile(project, "w") as zf:
                zf.writestr("3D/3dmodel.model", "<model/>")
            with self.assertRaises(sliced3mf.NotASlicedFile) as e:
                sliced3mf.inspect(project)
            self.assertIn("Export plate sliced file", str(e.exception))
            text = os.path.join(d, "x.gcode.3mf")
            with open(text, "w") as f:
                f.write("G28")
            with self.assertRaises(sliced3mf.NotASlicedFile):
                sliced3mf.inspect(text)

    def test_filename_rules(self):
        self.assertIsNone(sliced3mf.filename_problem("Benchy v2.gcode.3mf"))
        self.assertIn(":", sliced3mf.filename_problem("a:b.gcode.3mf"))
        self.assertIsNotNone(sliced3mf.filename_problem("name."))

    def test_recent_exports(self):
        with tempfile.TemporaryDirectory() as d:
            old = make_sliced_3mf(os.path.join(d, "old.gcode.3mf"))
            new = make_sliced_3mf(os.path.join(d, "new.gcode.3mf"))
            os.utime(old, (1, 1))
            open(os.path.join(d, "notes.txt"), "w").close()
            self.assertEqual([p for p, _ in sliced3mf.recent_exports(d)], [new, old])
        self.assertEqual(sliced3mf.recent_exports("/no/such/folder"), [])


class DialectTest(unittest.TestCase):
    P = {"id": 7, "name": "X1C Office", "model": "X1C", "serial_number": "00M09A350100123"}

    def test_dev_id_uses_serial(self):
        self.assertEqual(bd.dev_id(self.P), "bambuddy-00M09A350100123")
        self.assertEqual(bd.dev_id({"id": 7, "serial_number": ""}), "bambuddy-id7")
        self.assertIs(bd.find_printer([self.P], "bambuddy-00M09A350100123"), self.P)
        self.assertIsNone(bd.find_printer([self.P], "bambuddy-other"))

    def test_ssdp_record(self):
        rec = json.loads(bd.ssdp_record(self.P, "bambuddy.local:8000"))
        self.assertEqual(rec["dev_type"], "BL-P001")  # what OrcaSlicer's X1C profile calls model_id
        self.assertEqual((rec["connect_type"], rec["bind_state"]), ("lan", "free"))
        self.assertEqual(rec["dev_ip"], "bambuddy.local:8000")

    def test_model_codes_match_orca_profiles(self):
        self.assertEqual(bd.model_code("A1 Mini"), "N1")
        self.assertEqual(bd.model_code("P1S"), "C12")
        self.assertEqual(bd.model_code("H2D"), "O1D")
        self.assertEqual(bd.model_code("O1D"), "O1D")

    def test_push_status_from_bambuddy_status(self):
        st = {
            "connected": True, "state": "RUNNING", "progress": 42.5, "remaining_time": 37, "layer_num": 12,
            "total_layers": 200, "subtask_name": "Benchy", "temperatures": {"nozzle": 220.4, "nozzle_target": 220, "bed": 60, "bed_target": 60},
            "nozzles": [{"nozzle_type": "hardened_steel", "nozzle_diameter": "0.4"}], "tray_now": 2,
            "ams": [{"id": 0, "humidity": 3, "temp": 25.1, "tray": [
                {"id": 0, "tray_type": "PLA", "tray_color": "ff0000ff", "tray_info_idx": "GFA00", "remain": 80},
                {"id": 1, "tray_type": None}, {"id": 2, "tray_type": "PETG", "tray_color": "00FF00FF"}]}],
        }
        p = json.loads(bd.push_status(st, 9))["print"]
        self.assertEqual((p["command"], p["msg"], p["sequence_id"]), ("push_status", 0, "9"))
        self.assertEqual((p["gcode_state"], p["mc_percent"], p["mc_remaining_time"]), ("RUNNING", 42, 37))
        self.assertEqual((p["layer_num"], p["total_layer_num"]), (12, 200))
        self.assertEqual((p["nozzle_temper"], p["bed_target_temper"]), (220.4, 60.0))
        self.assertEqual((p["nozzle_diameter"], p["nozzle_type"]), ("0.4", "hardened_steel"))
        self.assertTrue(p["sdcard"])
        ams = p["ams"]
        self.assertEqual((ams["ams_exist_bits"], ams["tray_exist_bits"], ams["tray_now"]), ("1", "5", "2"))
        self.assertEqual(p["hw_switch_state"], 1)  # tray 2 loaded: OrcaSlicer draws the path to the extruder
        trays = ams["ams"][0]["tray"]
        self.assertEqual(trays[0]["tray_color"], "FF0000FF")
        self.assertEqual(trays[1], {"id": "1"})  # empty slot

    def test_single_hotend_message(self):
        st = {"connected": True, "state": "IDLE", "temperatures": {"nozzle": 25, "bed": 22},
              "nozzles": [{"nozzle_type": "stainless_steel", "nozzle_diameter": "0.4"}, {"nozzle_type": "", "nozzle_diameter": ""}],
              "ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "ffffffff"}]}], "tray_now": 255}
        p = json.loads(bd.push_status(st, 3))["print"]
        self.assertEqual(p, {
            "command": "push_status", "msg": 0, "sequence_id": "3", "gcode_state": "IDLE", "print_type": "local",
            "sdcard": True, "support_send_to_sd": True, "mc_print_error_code": "0", "print_error": 0, "mc_percent": 0,
            "mc_remaining_time": 0, "layer_num": 0, "total_layer_num": 0, "subtask_name": "", "gcode_file": "",
            "stg_cur": -1, "wifi_signal": "", "nozzle_temper": 25.0, "bed_temper": 22.0,
            "nozzle_diameter": "0.4", "nozzle_type": "stainless_steel", "hw_switch_state": 0,
            "ams": {"ams": [{"id": "0", "humidity": "", "temp": "", "tray": [
                {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF", "tray_info_idx": "", "tray_sub_brands": "",
                 "tray_id_name": "", "remain": 0, "nozzle_temp_min": "", "nozzle_temp_max": ""}]}],
                "ams_exist_bits": "1", "tray_exist_bits": "1", "tray_now": "255", "version": 1},
        })

    def test_is_dual(self):
        self.assertTrue(bd.is_dual({"nozzle_count": 2}, {}))
        self.assertTrue(bd.is_dual({}, {"extruder_slots": {"0": {}, "1": {}}}))
        self.assertFalse(bd.is_dual({"nozzle_count": 1}, {"extruder_slots": {}}))
        self.assertFalse(bd.is_dual(None, None))

    def test_two_hotend_message(self):
        from fakes import H2D_STATUS

        p = json.loads(bd.push_status(H2D_STATUS, 1, dual=True))["print"]
        # OrcaSlicer reads print.device only with all four, as hex strings; aux bits 12-13 = 1
        # report the storage present.
        self.assertEqual((p["cfg"], p["fun"], p["stat"]), ("", "", ""))
        self.assertEqual(int(p["aux"], 16) >> 12 & 3, 1)
        ext = p["device"]["extruder"]
        self.assertEqual(ext["state"] & 0xF, 2)  # two extruders
        self.assertEqual((ext["state"] >> 4 & 0xF, ext["state"] >> 8 & 0xF), (1, 1))  # left one active
        right, left = ext["info"]
        required = {"id", "filam_bak", "info", "temp", "spre", "snow", "star", "stat", "hnow"}
        self.assertEqual((set(right), set(left)), (required, required))
        self.assertEqual((right["id"], left["id"], right["hnow"], left["hnow"]), (0, 1, 0, 1))
        self.assertEqual((right["temp"] & 0xFFFF, right["temp"] >> 16), (31, 0))  # nozzle_2 = right
        self.assertEqual((left["temp"] & 0xFFFF, left["temp"] >> 16), (216, 220))  # nozzle = left
        self.assertEqual((right["snow"], left["snow"]), (0xFFFF, 1 << 8 | 2))
        self.assertEqual((right["info"], left["info"]), (8, 10))  # nozzle present; left also loaded
        nozzles = p["device"]["nozzle"]["info"]
        self.assertEqual(nozzles, [{"id": 0, "diameter": 0.6, "type": "HH01"}, {"id": 1, "diameter": 0.4, "type": "HS01"}])
        self.assertEqual([s["id"] for s in p["vir_slot"]], ["255", "254"])
        self.assertEqual(p["vir_slot"][0], {"id": "255"})  # empty right spool
        self.assertEqual((p["vir_slot"][1]["tray_type"], p["vir_slot"][1]["nozzle_temp_max"]), ("TPU", "240"))
        infos = {u["id"]: u["info"] for u in p["ams"]["ams"]}
        self.assertEqual(infos, {"0": "3", "1": "101", "128": "104"})  # type | hotend << 8

    def test_two_hotend_message_without_data(self):
        p = json.loads(bd.push_status({"connected": False}, 1, dual=True))["print"]
        self.assertNotIn("hw_switch_state", p)  # device.extruder carries it
        self.assertEqual(p["gcode_state"], "OFFLINE")
        self.assertEqual([e["snow"] for e in p["device"]["extruder"]["info"]], [0xFFFF, 0xFFFF])
        self.assertEqual(p["device"]["nozzle"]["info"][0], {"id": 0, "diameter": 0.0, "type": ""})
        self.assertEqual(len(p["vir_slot"]), 2)

    def test_offline_printer(self):
        p = json.loads(bd.push_status({"connected": False, "state": "IDLE"}, 1))["print"]
        self.assertEqual(p["gcode_state"], "OFFLINE")
        self.assertEqual(p["hw_switch_state"], 0)

    def test_external_spool_counts_as_loaded(self):
        p = json.loads(bd.push_status({"connected": True, "state": "RUNNING", "tray_now": 254}, 1))["print"]
        self.assertEqual(p["hw_switch_state"], 1)
        self.assertNotIn("vt_tray", p)  # Bambuddy listed none

    def test_filament_ids_translated_to_orca(self):
        # Bambuddy writes Bambu's ids into the slot; OrcaSlicer's presets carry their own
        # (resources/printers/bambu_filament_ids.json), so AMS sync only matches translated ids.
        self.assertEqual(bd.orca_filament_id("GFSNL02"), "OFpW4gdi")  # SUNLU PLA Matte
        self.assertEqual(bd.orca_filament_id("GFA00"), "OFoiVqVM")  # Bambu PLA Basic
        self.assertEqual(bd.orca_filament_id("GFU99"), "OFgbpcy9")  # Generic TPU
        self.assertEqual(bd.orca_filament_id("Pbd31b30"), "Pbd31b30")  # custom preset: unchanged
        self.assertEqual(bd.orca_filament_id(None), "")
        st = {"connected": True, "state": "IDLE", "tray_now": 255,
              "ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_info_idx": "GFSNL02"},
                                         {"id": 1, "tray_type": "PLA", "tray_info_idx": "P1a2b3c4"}]}],
              "vt_tray": [{"id": 254, "tray_type": "TPU", "tray_info_idx": "GFU99"}]}
        p = json.loads(bd.push_status(st, 1))["print"]
        self.assertEqual([t["tray_info_idx"] for t in p["ams"]["ams"][0]["tray"]], ["OFpW4gdi", "P1a2b3c4"])
        self.assertEqual(p["vt_tray"]["tray_info_idx"], "OFgbpcy9")
        dual = json.loads(bd.push_status(st, 1, dual=True))["print"]
        self.assertEqual(dual["vir_slot"][1]["tray_info_idx"], "OFgbpcy9")  # 254, the left spool

    def test_filament_ids_read_from_the_running_orcaslicer(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            for layout, python in (("windows", "python"), ("linux", "lib/python"), ("macos", "Contents/MacOS/python")):
                with self.subTest(layout=layout):
                    resources = Path(root, layout, "Contents/Resources" if layout == "macos" else "resources")
                    (resources / "printers").mkdir(parents=True)
                    (resources / "printers" / "bambu_filament_ids.json").write_text(json.dumps({"filaments": {
                        "OFnewNEW1": {"bambu_id": "GFZ99", "name": "Bambu PLA Future"},
                        "OFoiVqVM": {"bambu_id": "GFA00", "name": "Bambu PLA Basic"},
                        "broken": "x",
                    }}), encoding="utf-8")
                    try:
                        self.assertEqual(bd.load_orca_filament_ids(str(Path(root, layout, python))), 2)
                        self.assertEqual(bd.orca_filament_id("GFZ99"), "OFnewNEW1")  # only in OrcaSlicer's file
                        self.assertEqual(bd.orca_filament_id("GFSNL02"), "OFpW4gdi")  # only in the bundled table
                    finally:
                        bd._FILAMENT_IDS = dict(bd.BAMBU_TO_ORCA)
            self.assertEqual(bd.load_orca_filament_ids(str(Path(root, "nowhere", "python"))), 0)
            self.assertEqual(bd.orca_filament_id("GFZ99"), "GFZ99")
            self.assertEqual(bd.orca_filament_id("GFA00"), "OFoiVqVM")

    # GET /printers/1/slot-presets of a P1S (Bambuddy 1.3.2): A1 set with Configure AMS Slot to an
    # imported preset; the K profile "ELEGOO PLA Standard" put its own filament id in the slot.
    SLOT_PRESETS = {
        "0": {"ams_id": 0, "tray_id": 0, "preset_id": "local_14", "preset_name": "Elegoo PLA", "tray_info_idx": "P9db034c"},
        "1": {"ams_id": 0, "tray_id": 1, "preset_id": "builtin_GFSNL02", "preset_name": "SUNLU PLA Matte", "tray_info_idx": "GFSNL02"},
        "2": {"ams_id": 0, "tray_id": 2, "preset_id": "orca_8a0dceef", "preset_name": "Elegoo PLA Basic @P1S", "tray_info_idx": "GFL99"},
        "3": {"ams_id": 0, "tray_id": 3, "preset_id": "local_15", "preset_name": "Elegoo PLA Basic", "tray_info_idx": "GFL99"},
        "1020": {"ams_id": 255, "tray_id": 0, "preset_id": "local_30", "preset_name": "Elegoo TPU 95A", "tray_info_idx": "GFU99"},
    }

    def test_slots_configured_with_library_presets(self):
        st = {"connected": True, "state": "IDLE",
              "ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_info_idx": "P9db034c"},
                                         {"id": 1, "tray_type": "PLA", "tray_info_idx": "GFSNL02"},
                                         {"id": 2, "tray_type": "PLA", "tray_info_idx": "gfl99"},
                                         {"id": 3, "tray_type": "PLA", "tray_info_idx": "GFA00"}]}],
              "vt_tray": [{"id": 254, "tray_type": "TPU", "tray_info_idx": "GFU99"}]}
        p = json.loads(bd.push_status(st, 1, slot_presets=self.SLOT_PRESETS))["print"]
        self.assertEqual([t["tray_info_idx"] for t in p["ams"]["ams"][0]["tray"]], [
            "OFvgE0Zh",  # Elegoo PLA, although the K profile's id is in the slot
            "OFpW4gdi",  # built-in: translated as before
            "OFm06H6V",  # Orca Cloud copy of Elegoo PLA Basic (case of the id ignored, as Bambuddy does)
            "OFoiVqVM",  # the slot now reports another filament: the row is stale
        ])
        self.assertEqual(p["vt_tray"]["tray_info_idx"], bd.library_filament_id("Elegoo TPU 95A"))  # AMS 255 slot 0
        dual = json.loads(bd.push_status(st, 1, dual=True, slot_presets=self.SLOT_PRESETS))["print"]
        self.assertEqual(dual["vir_slot"][1]["tray_info_idx"], bd.library_filament_id("Elegoo TPU 95A"))  # 254: AMS 255 slot 0
        self.assertEqual(dual["vir_slot"][0], {"id": "255"})

    def test_slot_presets_that_do_not_qualify(self):
        st = {"connected": True, "ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_info_idx": "GFL99"}]}]}
        for row in (
            {"preset_id": "local_3", "preset_name": "My own PLA", "tray_info_idx": "GFL99"},  # not a library name
            {"preset_id": "local_15", "preset_name": "Elegoo PLA Basic", "tray_info_idx": None},  # sent id not recorded
            {"preset_id": "PFUS1234", "preset_name": "Elegoo PLA Basic", "tray_info_idx": "GFL99"},  # Bambu Cloud preset
        ):
            with self.subTest(row=row):
                rows = {"0": {"ams_id": 0, "tray_id": 0, **row}}
                p = json.loads(bd.push_status(st, 1, slot_presets=rows))["print"]
                self.assertEqual(p["ams"]["ams"][0]["tray"][0]["tray_info_idx"], "OFDSrzZ8")  # Generic PLA
        for junk in (None, [], {"0": "x"}, {"0": {"ams_id": None, "tray_id": 0, "preset_id": "local_1",
                                                    "preset_name": "Elegoo PLA", "tray_info_idx": "GFL99"}}):
            json.loads(bd.push_status(st, 1, slot_presets=junk))

    def test_single_hotend_external_spool(self):
        st = {"connected": True, "state": "IDLE", "vt_tray": [
            {"id": 254, "tray_type": "PLA", "tray_color": "8e9089ff", "tray_info_idx": "GFL99", "nozzle_temp_min": 190, "nozzle_temp_max": 230}]}
        p = json.loads(bd.push_status(st, 1))["print"]
        self.assertEqual(p["vt_tray"], {"id": "254", "tray_type": "PLA", "tray_color": "8E9089FF", "tray_info_idx": "OFDSrzZ8",
                                        "tray_sub_brands": "", "nozzle_temp_min": "190", "nozzle_temp_max": "230"})
        self.assertNotIn("vir_slot", p)
        p = json.loads(bd.push_status({"connected": True, "vt_tray": [{"id": 254, "tray_type": ""}]}, 1))["print"]
        self.assertEqual(p["vt_tray"], {"id": "254"})  # empty holder

    def test_command_of(self):
        self.assertEqual(bd.command_of('{"info": {"command": "get_version"}}'), ("info", "get_version"))
        self.assertEqual(bd.command_of('{"print": {"command": "pause", "sequence_id": "1"}}'), ("print", "pause"))
        self.assertEqual(bd.command_of("not json"), ("", ""))

    def test_queue_options_from_print_dialog(self):
        params = SimpleNamespace(auto_bed_leveling=2, task_bed_leveling=False, auto_flow_cali=1, task_flow_cali=True,
                                 auto_offset_cali=0, task_vibration_cali=False, task_layer_inspect=True,
                                 task_record_timelapse=True, task_use_ams=True, ams_mapping="[2,-1,0]")
        self.assertEqual(bd.queue_options(params), {
            "bed_levelling": "auto", "flow_cali": "on", "nozzle_offset_cali": "off", "vibration_cali": False,
            "layer_inspect": True, "timelapse": True, "ams_mapping": [2, -1, 0], "use_ams": True})

    def test_unmapped_ams_is_left_to_bambuddy(self):
        params = SimpleNamespace(ams_mapping="[-1]", task_use_ams=False)
        opts = bd.queue_options(params)
        self.assertNotIn("ams_mapping", opts)
        self.assertNotIn("use_ams", opts)

    def test_external_spools_come_from_ams_mapping2(self):
        # OrcaSlicer writes -1 for an external spool in ams_mapping and names it in ams_mapping2;
        # 255/255 there is an unmapped filament.
        params = SimpleNamespace(
            ams_mapping="[-1,4,-1,-1]", task_use_ams=True,
            ams_mapping2='[{"ams_id":254,"slot_id":0},{"ams_id":1,"slot_id":0},{"ams_id":255,"slot_id":255},{"ams_id":255,"slot_id":0}]',
        )
        self.assertEqual(bd.queue_options(params)["ams_mapping"], [254, 4, -1, 255])
        only_external = SimpleNamespace(ams_mapping="[-1]", ams_mapping2='[{"ams_id":255,"slot_id":0}]', task_use_ams=False)
        self.assertEqual(bd.queue_options(only_external)["ams_mapping"], [255])
        mismatched = SimpleNamespace(ams_mapping="[-1,0]", ams_mapping2='[{"ams_id":254,"slot_id":0}]')
        self.assertEqual(bd.queue_options(mismatched)["ams_mapping"], [-1, 0])

    def test_job_name(self):
        self.assertEqual(job_name_from_params(SimpleNamespace(project_name="cube", filename="/tmp/x/.123.0.3mf")), "cube.gcode.3mf")
        self.assertEqual(job_name_from_params(SimpleNamespace(project_name="a:b/c?", filename="")), "a_b_c_.gcode.3mf")
        self.assertEqual(job_name_from_params(SimpleNamespace(project_name="", task_name="", filename="/t/plate.gcode.3mf")), "plate.gcode.3mf")
        # MakerWorld project: OrcaSlicer puts the MakerWorld title into project_name; the name
        # from the print dialog (PrintJobStarted event) wins.
        mw = SimpleNamespace(project_name="LALuna2", filename="/tmp/x/.1.0.3mf")
        self.assertEqual(job_name_from_params(mw, "mesic_maglajz"), "mesic_maglajz.gcode.3mf")
        self.assertEqual(job_name_from_params(mw, ""), "LALuna2.gcode.3mf")


if __name__ == "__main__":
    unittest.main()

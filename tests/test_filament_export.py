"""Export of the ticked library filaments for Bambuddy's local preset import."""

import importlib
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
import zipfile
from unittest import mock

from fakes import FakeHost
from test_permissions import fake_orca

from orca_bambuddy import filament_export as fe
from orca_bambuddy import service as svc
from orca_bambuddy.filament_library import CONFIG_KINDS, LIBRARY_FILAMENT_IDS


# OrcaSlicer's serialization (Config.cpp escape_string_cstyle / escape_strings_cstyle, and the
# vector options' serialize(): values joined by ","), ported to produce what config_value returns.
def escape_string(s):
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n")


def escape_strings(items):
    out = []
    for s in items:
        quote = (len(items) == 1 and s == "") or any(c in s for c in ' \t;\\"\r\n')
        if quote:
            s = '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n") + '"'
        out.append(s)
    return ";".join(out)


def serialize(key, value):
    kind = CONFIG_KINDS.get(key)
    if kind == "string":
        return escape_string(value)
    if kind == "strings":
        return escape_strings(value)
    if kind == "list":
        return ",".join(value)
    return value


# A resolved library preset as OrcaSlicer holds it (values as save_to_json would write them).
ELEGOO = {
    "inherits": "Elegoo PLA Basic @base",
    "compatible_printers": [],
    "compatible_printers_condition": 'printer_notes=~/.*\\"Bambu\\".*/ and nozzle_diameter[0]!=0.2',
    "filament_type": ["PLA"],
    "filament_vendor": ["Elegoo"],
    "filament_settings_id": ["Elegoo PLA Basic @System"],
    "nozzle_temperature": ["210", "210"],
    "nozzle_temperature_range_low": ["190"],
    "nozzle_temperature_range_high": ["230"],
    "pressure_advance": ["0.02"],
    "default_filament_colour": [""],
    "filament_retraction_length": ["nil"],
    "filament_start_gcode": ['; filament start gcode\n{if  (bed_temperature[current_extruder] >55)}M106 P3 S0\n;"quoted" a;b\\c'],
    "filament_end_gcode": ["; filament end gcode \n"],
    "filament_notes": ["two", ""],
    "filament_density": ["1.24"],
    "filament_cost": ["20"],
    "enable_pressure_advance": ["0"],
    "filament_max_volumetric_speed": ["21"],
}


def candidate(name, values=ELEGOO):
    return fe.Candidate(name, lambda: {k: serialize(k, v) for k, v in values.items()})


class UnescapeTest(unittest.TestCase):
    def test_strings_round_trip(self):
        for items in ([], [""], ["", ""], ["a"], ["a", "b"], ["a b", "c;d", 'e"f', "g\\h", "i\nj\r", ""], ["x", ""]):
            with self.subTest(items=items):
                self.assertEqual(fe.unescape_strings(escape_strings(items)), items)

    def test_string_round_trip(self):
        for s in ("", "plain", 'printer_notes=~/.*"Bambu".*/', "a\\b\nc\rd"):
            self.assertEqual(fe.unescape_string(escape_string(s)), s)

    def test_vectors_split_on_commas(self):
        self.assertEqual(fe.json_value("nozzle_temperature", "210,215"), ["210", "215"])
        self.assertEqual(fe.json_value("filament_retraction_length", "nil"), ["nil"])
        self.assertEqual(fe.json_value("nozzle_temperature", ""), [])
        self.assertEqual(fe.json_value("filament_density", "1.24"), ["1.24"])  # coFloats

    def test_single_values_as_serialized(self):
        self.assertNotIn("filament_shrink", [k for k, v in CONFIG_KINDS.items() if v == "string"])
        self.assertEqual(fe.json_value("no_such_option", "1,2"), "1,2")


class ChooseTest(unittest.TestCase):
    def test_one_per_filament_system_preferred(self):
        chosen, built_in, unknown = fe.choose([
            candidate("Elegoo PLA Basic @BBL X1C"),
            candidate("Elegoo PLA Basic @System"),
            candidate("Elegoo PLA Basic @BBL A1"),
            candidate("Polymaker HT-PLA @BBL P1P"),
            candidate("SUNLU PLA Matte @System"),
            candidate("Bambu PLA Basic @BBL P1P"),
            candidate("Nobody's PLA @System"),
        ])
        self.assertEqual(sorted(chosen), ["Elegoo PLA Basic", "Polymaker HT-PLA"])
        self.assertEqual(chosen["Elegoo PLA Basic"].name, "Elegoo PLA Basic @System")
        self.assertEqual(chosen["Polymaker HT-PLA"].name, "Polymaker HT-PLA @BBL P1P")
        self.assertEqual(built_in, ["Bambu PLA Basic", "SUNLU PLA Matte"])
        self.assertEqual(unknown, ["Nobody's PLA"])

    def test_table_has_the_library(self):
        self.assertEqual(LIBRARY_FILAMENT_IDS["Elegoo PLA Basic"], "OFm06H6V")
        self.assertIn(LIBRARY_FILAMENT_IDS["SUNLU PLA Matte"], fe.BUILT_IN_IDS)


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)

    def read_zip(self, path):
        with zipfile.ZipFile(path) as zf:
            return {n: json.loads(zf.read(n)) for n in zf.namelist()}

    def test_flat_preset_with_library_id(self):
        path = os.path.join(self.dir, fe.ZIP_NAME)
        result = fe.export([candidate("Elegoo PLA Basic @System"), candidate("Generic PLA @System")], path)
        self.assertEqual(result.exported, ["Elegoo PLA Basic"])
        self.assertEqual(result.built_in, ["Generic PLA"])
        entries = self.read_zip(path)
        self.assertEqual(list(entries), ["filament/Elegoo PLA Basic.json"])
        data = entries["filament/Elegoo PLA Basic.json"]
        # What Bambuddy's import reads (orca_profiles._import_single_preset, extract_core_fields,
        # slicer_filament_resolver: the setting's filament_id goes into the AMS slot).
        self.assertEqual(data["type"], "filament")
        self.assertEqual(data["name"], "Elegoo PLA Basic")
        self.assertEqual(data["inherits"], "")
        self.assertEqual(data["filament_id"], "OFm06H6V")
        self.assertEqual(data["filament_settings_id"], ["Elegoo PLA Basic"])
        for key in ELEGOO:
            if key not in ("inherits", "filament_settings_id"):
                self.assertEqual(data[key], ELEGOO[key], key)

    def test_nothing_ticked_writes_an_empty_zip(self):
        path = os.path.join(self.dir, fe.ZIP_NAME)
        with open(path, "wb") as f:
            f.write(b"stale")
        result = fe.export([], path)
        self.assertEqual(result.exported, [])
        self.assertEqual(self.read_zip(path), {})

    def test_file_names_are_safe(self):
        self.assertEqual(fe.zip_entry('A/B: "C"'), "filament/A_B_ _C_.json")


class ServiceExportTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.host = FakeHost()

    def test_writes_to_storage_and_reports(self):
        s = svc.Service(self.host, os.path.join(self.dir, "plugin_data", "key"))
        s.export_filaments(lambda: [candidate("Elegoo PLA Basic @System"), candidate("Nobody's PLA @System")])
        reply = self.host.last("filaments_exported")
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["path"], os.path.join(self.dir, "plugin_data", "key", fe.ZIP_NAME))
        self.assertTrue(os.path.isfile(reply["path"]))
        self.assertEqual((reply["exported"], reply["built_in"], reply["unknown"]), (["Elegoo PLA Basic"], 0, ["Nobody's PLA"]))
        s.show_filament_export()  # 2.5.0-beta and later: on the UI thread
        self.assertEqual(self.host.urls, [])  # network_grant None: handed to the worker (alpha)

    def test_show_on_the_ui_thread_when_audited(self):
        s = svc.Service(self.host, self.dir)
        s.network_grant = ""
        s.show_filament_export()
        self.assertEqual(self.host.urls, [self.dir])

    def test_no_storage(self):
        svc.Service(self.host, None).export_filaments(lambda: [])
        reply = self.host.last("filaments_exported")
        self.assertFalse(reply["ok"])
        self.assertIn("storage folder", reply["error"])

    def test_api_failure_is_reported(self):
        def broken():
            raise RuntimeError("no preset bundle")

        svc.Service(self.host, self.dir).export_filaments(broken)
        self.assertEqual(self.host.last("filaments_exported")["error"], "Export failed: no preset bundle")


class FakePreset:
    def __init__(self, name, system=True, visible=True, compatible=True):
        self.name, self.is_system, self.is_visible, self.is_compatible = name, system, visible, compatible
        self.values = {k: serialize(k, v) for k, v in ELEGOO.items()}

    def config_keys(self):
        return list(self.values)

    def config_value(self, key):
        return self.values.get(key)


class AdapterTest(unittest.TestCase):
    def test_ticked_compatible_system_presets(self):
        presets = [
            FakePreset("Elegoo PLA Basic @System"),
            FakePreset("Elegoo PLA Basic @BBL A1", compatible=False),
            FakePreset("Polymaker HT-PLA @System", visible=False),
            FakePreset("My PLA", system=False),
        ]
        collection = types.SimpleNamespace(size=lambda: len(presets), preset=lambda i: presets[i])
        orca = fake_orca("", lambda **kw: None)
        orca.host.preset_bundle = lambda: types.SimpleNamespace(filaments=collection)
        self.addCleanup(sys.modules.pop, "orca_bambuddy.orca_adapter", None)
        with mock.patch.dict(sys.modules, {"orca": orca}):
            sys.modules.pop("orca_bambuddy.orca_adapter", None)
            adapter = importlib.import_module("orca_bambuddy.orca_adapter")
            found = adapter.library_filament_candidates()
        self.assertEqual([c.name for c in found], ["Elegoo PLA Basic @System"])
        self.assertEqual(found[0].read_config()["filament_vendor"], "Elegoo")


if __name__ == "__main__":
    unittest.main()

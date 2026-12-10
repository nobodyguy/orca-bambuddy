"""Export the filaments ticked in OrcaSlicer as presets Bambuddy can import.

Bambuddy offers only Bambu's own filaments as built-in presets. A filament of OrcaSlicer's
library (Elegoo, FilAr, COEX, ...) reaches its spool form and slot dialog only as a preset
of the user's, and only one that carries the library filament_id makes OrcaSlicer's "Sync
filaments" select the library preset again (PresetBundle::sync_ams_list matches by
filament_id). This writes one flat preset per ticked library filament, with that id, into a
.zip that Bambuddy's Profiles > Local > Import reads (orca_profiles.import_orca_file: one
JSON per entry, the "type" field decides the kind, an existing name is skipped).

Pure functions; orca_adapter.py collects the presets from OrcaSlicer.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from typing import Callable

from .filament_ids import BAMBU_TO_ORCA
from .filament_library import CONFIG_KINDS, LIBRARY_FILAMENT_IDS

ZIP_NAME = "bambuddy-filaments.zip"
# Filaments Bambuddy already has as built-in presets: its list is Bambu's, and these are the
# OrcaSlicer ids of the Bambu filaments (resources/printers/bambu_filament_ids.json).
BUILT_IN_IDS = frozenset(BAMBU_TO_ORCA.values())


@dataclass
class Candidate:
    """A system filament preset OrcaSlicer shows for the selected printer."""

    name: str
    read_config: Callable[[], dict[str, str | None]]  # option -> serialized value


@dataclass
class ExportResult:
    path: str
    exported: list[str] = field(default_factory=list)
    built_in: list[str] = field(default_factory=list)  # Bambuddy has them already
    unknown: list[str] = field(default_factory=list)  # not in this plugin's library table
    unknown_keys: set[str] = field(default_factory=set)  # options written as serialized


def filament_name(preset_name: str) -> str:
    """'Elegoo PLA Basic @System' -> 'Elegoo PLA Basic', as OrcaSlicer's filament list shows it."""
    return preset_name.split(" @")[0].strip()


def library_filament_id(preset_name: str) -> str | None:
    """The filament_id of OrcaSlicer's library filament a preset is named after, if any."""
    return LIBRARY_FILAMENT_IDS.get(filament_name(preset_name))


def unescape_string(text: str) -> str:
    """Inverse of escape_string_cstyle (Config.cpp): \\r, \\n and backslash escapes."""
    out, i = [], 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            i += 1
            c = {"r": "\r", "n": "\n"}.get(text[i], text[i])
        out.append(c)
        i += 1
    return "".join(out)


def unescape_strings(text: str) -> list[str]:
    """Inverse of escape_strings_cstyle (Config.cpp, unescape_strings_cstyle).

    Items are separated by ';'. An item with spaces, tabs, ';', quotes, backslashes or new lines
    is enclosed in double quotes with C-style escapes. An empty text is an empty list; '""' is
    one empty string.
    """
    out: list[str] = []
    i, n = 0, len(text)
    if n == 0:
        return out
    while True:
        while i < n and text[i] in " \t":
            i += 1
        if i == n:
            return out
        buf = []
        if text[i] == '"':
            i += 1
            while i < n and text[i] != '"':
                c = text[i]
                if c == "\\" and i + 1 < n:
                    i += 1
                    c = {"r": "\r", "n": "\n"}.get(text[i], text[i])
                buf.append(c)
                i += 1
            i += 1  # closing quote
        else:
            while i < n and text[i] != ";":
                buf.append(text[i])
                i += 1
        out.append("".join(buf))
        while i < n and text[i] in " \t":
            i += 1
        if i >= n:
            return out
        i += 1  # ';'
        if i == n:
            out.append("")
            return out


def json_value(key: str, serialized: str):
    """A serialized option value as ConfigBase::save_to_json writes it to a preset file."""
    kind = CONFIG_KINDS.get(key)
    if kind == "string":
        return unescape_string(serialized)
    if kind == "strings":
        return unescape_strings(serialized)
    if kind == "list":
        return serialized.split(",") if serialized else []
    return serialized


def preset_json(name: str, filament_id: str, config: dict[str, str | None]) -> tuple[dict, set[str]]:
    """A flat filament preset: OrcaSlicer's resolved settings, no "inherits".

    Bambuddy resolves "inherits" only from OrcaSlicer's BBL folder on GitHub, so a library parent
    would not be found and the preset would lose its settings and its filament_id.
    """
    data, unknown = {}, set()
    for key in sorted(config):
        value = config[key]
        if value is None:
            continue
        if key not in CONFIG_KINDS and key.startswith("filament_"):
            unknown.add(key)  # most filament options are vectors; a newer OrcaSlicer's would be
        data[key] = json_value(key, value)
    data.update(
        {
            "type": "filament",
            "name": name,
            "from": "User",
            "inherits": "",
            "instantiation": "true",
            "filament_id": filament_id,
            "filament_settings_id": [name],
        }
    )
    return data, unknown


def choose(candidates: list[Candidate]) -> tuple[dict[str, Candidate], list[str], list[str]]:
    """(filament name -> the preset to export, built-in names, unknown names).

    One preset per filament: the printer-independent "@System" one where OrcaSlicer offers it,
    otherwise the first by name of the printer-specific ones.
    """
    chosen: dict[str, Candidate] = {}
    built_in, unknown = set(), set()
    for cand in sorted(candidates, key=lambda c: c.name):
        name = filament_name(cand.name)
        filament_id = LIBRARY_FILAMENT_IDS.get(name)
        if filament_id is None:
            unknown.add(name)
        elif filament_id in BUILT_IN_IDS:
            built_in.add(name)
        elif name not in chosen or cand.name.endswith(" @System"):
            chosen[name] = cand
    return chosen, sorted(built_in), sorted(unknown)


def zip_entry(name: str) -> str:
    return "filament/" + re.sub(r'[\\/:*?"<>|]', "_", name) + ".json"


def build_zip(presets: list[dict]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for data in presets:
            zf.writestr(zip_entry(data["name"]), json.dumps(data, indent=1, ensure_ascii=False))
    return buf.getvalue()


def export(candidates: list[Candidate], path: str) -> ExportResult:
    """Write the .zip to ``path`` (also when nothing is exported, so no stale file is left)."""
    result = ExportResult(path=path)
    chosen, result.built_in, result.unknown = choose(candidates)
    presets = []
    for name, cand in sorted(chosen.items()):
        data, unknown = preset_json(name, LIBRARY_FILAMENT_IDS[name], cand.read_config())
        presets.append(data)
        result.unknown_keys |= unknown
        result.exported.append(name)
    with open(path, "wb") as f:
        f.write(build_zip(presets))
    return result

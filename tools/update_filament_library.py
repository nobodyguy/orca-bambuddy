"""Regenerate src/orca_bambuddy/filament_library.py from an OrcaSlicer checkout.

Usage:
    python3 tools/update_filament_library.py PATH_TO_ORCASLICER

PATH_TO_ORCASLICER needs resources/profiles/OrcaFilamentLibrary(.json) and
src/libslic3r/PrintConfig.cpp. A sparse clone is enough:

    git clone --depth 1 --branch v2.5.3 --filter=blob:none --sparse \\
        https://github.com/OrcaSlicer/OrcaSlicer.git orca
    git -C orca sparse-checkout set --no-cone /resources/profiles/OrcaFilamentLibrary \\
        /resources/profiles/OrcaFilamentLibrary.json /src/libslic3r/PrintConfig.cpp

Two tables come out of it, both for the filament export (filament_export.py):

  LIBRARY_FILAMENT_IDS: the filament_id of every filament in OrcaSlicer's filament library, by
  preset name without the printer part ("Elegoo PLA Basic @System" -> "Elegoo PLA Basic"). The
  plugin API has no accessor for a preset's filament_id (it is Preset::filament_id, not a config
  option), and OrcaSlicer 2.5.3 installs its profiles as .opc caches, so the plugin cannot read
  it from the profile files either. The id comes through the "inherits" chain from an "@base"
  preset. The script stops if two filaments share a name.

  CONFIG_KINDS: how each option of PrintConfig.cpp is written in a preset JSON file. The plugin
  API returns option values serialized (ConfigBase::opt_serialize); ConfigBase::save_to_json
  writes a vector option as a list and a single string unescaped. "string" (coString),
  "strings" (coStrings), "list" (any other vector). Single values other than strings are
  omitted: they are written as serialized. Checked against every value in the library files.

Run it when OrcaSlicer's filament library changes, and review the diff.
"""

import json
import pathlib
import re
import sys
from collections import defaultdict

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "src" / "orca_bambuddy" / "filament_library.py"
LIBRARY = "OrcaFilamentLibrary"

ADD = re.compile(r'this->add(?:_nullable)?\("([A-Za-z0-9_]+)",\s*(co[A-Za-z]+)\)')
# for (const char* key : {"a", "b"}) { def = this->add(key, coString); ...
ADD_LOOP = re.compile(r'for \(const char\s*\*\s*key : \{([^}]*)\}\)\s*\{\s*def = this->add\(key, (co[A-Za-z]+)\)')
OVERRIDE_KEYS = re.compile(r"filament_extruder_override_keys = \{(.*?)\};", re.S)


def kind_of(co_type: str) -> str | None:
    if co_type == "coString":
        return "string"
    if co_type == "coStrings":
        return "strings"
    if co_type == "coPointsGroups":
        return None  # printer-only; its serialization is not a plain list
    if co_type.endswith("s"):
        return "list"
    return None


def option_types(print_config: str) -> dict[str, str]:
    """Option -> its ConfigOptionType name (coFloats, ...)."""
    types: dict[str, str] = {}
    for key, co_type in ADD.findall(print_config):
        types[key] = co_type
    for keys, co_type in ADD_LOOP.findall(print_config):
        for key in re.findall(r'"([A-Za-z0-9_]+)"', keys):
            types[key] = co_type
    # The filament overrides of extruder settings take the type of the extruder setting
    # (PrintConfigDef::init_fff_params, filament_extruder_override_keys).
    match = OVERRIDE_KEYS.search(print_config)
    if not match:
        sys.exit("filament_extruder_override_keys not found in PrintConfig.cpp")
    for key in re.findall(r'"([A-Za-z0-9_]+)"', match.group(1)):
        base = key[len("filament_"):]
        if base not in types:
            sys.exit(f"{key}: no option {base} in PrintConfig.cpp")
        types[key] = types[base]
    return types


def library(profiles: pathlib.Path) -> tuple[dict[str, str], dict[str, dict], str]:
    index = json.loads((profiles / f"{LIBRARY}.json").read_text(encoding="utf-8"))
    presets = {}
    for entry in index["filament_list"]:
        path = profiles / LIBRARY / entry["sub_path"]
        presets[entry["name"]] = json.loads(path.read_text(encoding="utf-8"))

    def inherited(name: str, key: str, depth: int = 0):
        data = presets.get(name)
        if data is None or depth > 20:
            return None
        if key in data:
            return data[key]
        return inherited(data.get("inherits") or "", key, depth + 1)

    ids: dict[str, set[str]] = defaultdict(set)
    for name, data in presets.items():
        if str(data.get("instantiation", "")).lower() != "true":
            continue
        filament_id = inherited(name, "filament_id")
        if not filament_id:
            sys.exit(f"{name}: no filament_id")
        ids[name.split(" @")[0].strip()].add(filament_id)
    for name, found in ids.items():
        if len(found) > 1:
            sys.exit(f"{name}: several filament ids {sorted(found)}")
    return {name: found.pop() for name, found in sorted(ids.items())}, presets, index.get("version", "")


def check_kinds(types: dict[str, str], kinds: dict[str, str], presets: dict[str, dict]) -> None:
    """A list in the library files must be a vector option, or the kinds are wrong.

    Keys PrintConfig.cpp does not define (legacy names such as chamber_temperatures) are left
    out: OrcaSlicer drops them when it loads a preset (Preset::remove_invalid_keys).
    """
    for name, data in presets.items():
        for key, value in data.items():
            if key not in types:
                continue
            kind = kinds.get(key)
            # The reverse, a vector written as one string, is valid: OrcaSlicer deserializes it.
            if isinstance(value, list) and kind not in ("strings", "list"):
                sys.exit(f"{name}: {key} is a list in the file, {kind or 'a single value'} in PrintConfig.cpp")


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    orca = pathlib.Path(sys.argv[1])
    types = option_types((orca / "src" / "libslic3r" / "PrintConfig.cpp").read_text(encoding="utf-8"))
    kinds = {key: kind for key, co_type in sorted(types.items()) if (kind := kind_of(co_type))}
    ids, presets, version = library(orca / "resources" / "profiles")
    check_kinds(types, kinds, presets)
    lines = [
        '"""OrcaSlicer\'s filament library and option kinds, for the filament export.',
        "",
        f"Generated by tools/update_filament_library.py from {LIBRARY} {version} and PrintConfig.cpp;",
        "do not edit by hand.",
        '"""',
        "",
        "# Filament name without the printer part -> filament_id.",
        "LIBRARY_FILAMENT_IDS: dict[str, str] = {",
    ]
    lines += [f"    {json.dumps(name, ensure_ascii=False)}: {json.dumps(fid)}," for name, fid in ids.items()]
    lines += [
        "}",
        "",
        '# Option -> "string" (coString), "strings" (coStrings) or "list" (other vectors).',
        "CONFIG_KINDS: dict[str, str] = {",
    ]
    lines += [f'    "{key}": "{kind}",' for key, kind in kinds.items()]
    lines += ["}", ""]
    OUT.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    print(f"{OUT}: {len(ids)} filaments, {len(kinds)} option kinds ({LIBRARY} {version})")


if __name__ == "__main__":
    main()

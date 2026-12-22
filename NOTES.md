# Research and verification notes

## Versions verified against

| Component | Version | Source |
|---|---|---|
| OrcaSlicer | 2.5.0-alpha, git `3880f2c` (2026-10-16, "Bump version to 2.5.0-alpha") | source in `/home/devel/repos/OrcaSlicer` and the release AppImage `OrcaSlicer_Linux_AppImage_Ubuntu2404_V2.5.0-alpha` (embedded CPython 3.12.13, OpenSSL 1.1.1w) |
| OrcaSlicer | 2.5.0-beta, tag `v2.5.0-beta` (2026-10-27, build `345efec6`) | the plugin audit sources at the tag (`PluginAuditManager.cpp`, `PythonPluginBridge.cpp`); see "Audit changes in 2.5.0-beta" |
| OrcaSlicer | 2.5.0-rc, tag `v2.5.0-rc` (2026-11-01, build `af2ffb8c`) | the diff from the beta tag and the release AppImage `OrcaSlicer_Linux_AppImage_Ubuntu2404_V2.5.0-rc`; see "Changes in 2.5.0-rc" |
| Bambuddy (primary) | 1.2.5.7, tag `v1.2.5.7` = `188df76` | source at the tag; Docker image `ghcr.io/maziggy/bambuddy:1.2.5.7` |
| Bambuddy (extra) | 1.3.0b1 | a `demo.bambuddy.cool` session with simulated printers |

The OrcaSlicer wiki (plugin system, plugin development, API reference, audit hook pages) was read
too, but **it describes a newer API than the 2.5.0-alpha release**; see "Gaps" below. Where they
differed, the source and the AppImage won.

## OrcaSlicer plugin API used

Everything below is in `src/orca_bambuddy/orca_adapter.py`.

| API | Use |
|---|---|
| `.whl` plugin, `METADATA` + `top_level.txt` | packaging; `PluginLoader` installs a pure `py3-none-any` wheel and imports the package. The file name is not parsed (`read_wheel_plugin_metadata` reads `.dist-info`), so the wheel ships as `orca_bambuddy_any.whl` (see below) |
| `@orca.plugin`, `orca.base`, `orca.register_capability` | registration of two capabilities |
| `orca.printer_agent.PrinterAgentBase`, `AgentInfo` | the "Bambuddy" printer agent (capability *Bambuddy printer agent*, type `printer-connection`, agent id `bambuddy`) |
| `orca.pages.PagesPluginCapabilityBase` (`get_ui`, `on_message`, `post_message`) | the Bambuddy tab |
| `get_config` / `save_config` / `get_default_config` / `has_config_ui` / `get_config_ui` | settings, stored on the agent capability; custom HTML form in the Plugins dialog |
| `orca.host.plugin.storage()` | folder for `state.json` |
| `orca.host.preset_bundle()` → `current_printer_preset().name`, `full_config_value("print_host")` | remember key and IP hint for matching |
| `orca.host.ui.push_notification(level, text, hyper_text, on_click)` | notifications |
| `orca.host.ui.create_window(html, ..., style=WINDOW_MODAL, on_submit, on_close)` | the per-send action chooser |
| `on_load` / `on_unload` | shared runtime with reference counting |
| `PagesPluginCapabilityBase.get_icon()` | tab icon `assets/bambuddy_tab.svg`, returned as an absolute path. `PluginPages` strips the extension and calls `create_scaled_bitmap(path, …, 20)`. `Slic3r::var()` keeps an existing absolute path, so the file is loaded at 20 px. Drawn like OrcaSlicer's `tab_*_active.svg`: 20×20, white 1 px strokes, because the tab bar is dark in both themes. |

Printer agent methods implemented: `get_agent_info`, all nine `set_*_fn` callback setters,
`start_discovery`, `get/set_user_selected_machine`, `connect_printer`, `disconnect_printer`,
`send_message`, `send_message_to_printer`, `start_send_gcode_to_sdcard` (including OrcaSlicer's
`verify_job` probe), `start_local_print`, `start_local_print_with_record`, `start_print`,
`start_sdcard_print` (not supported), `bind_detect`, `check_cert`, `ping_bind`, `bind`, `unbind`,
`request_bind_ticket`, `get_camera_stream_mode`, `get_camera_url` (see "Device tab camera"),
`command_axis_control`, `command_go_home` (see "Device tab moves and homing").

### How OrcaSlicer drives an agent (read from the source, confirmed in the GUI)

- With `use_printer_agents` on and the preset's `printer_agent` = `bambuddy`,
  `GUI_App::switch_printer_agent` makes the agent live and calls `start_discovery(True, False)` on
  the UI thread. An explicit `printer_agent` overrides the Bambu default even for Bambu Lab presets
  (`GUI_App::resolve_printer_agent_id`).
- Discovery: the agent reports one SSDP-style JSON record per Bambuddy printer through the
  `ssdp` callback. `dev_type` must be the model id of OrcaSlicer's Bambu profiles (`BL-P001`,
  `C12`, `N1`, …) so the print dialog can compare printer and preset.
- `dev_id` is `bambuddy-<serial number>`. OrcaSlicer stores the access code per device id, and an
  earlier `bambuddy-<Bambuddy printer id>` scheme collided between two Bambuddy servers.
- A LAN device is selectable only once it has an access code (`MachineObject::has_access_right`,
  `DeviceManager::get_my_machine_list`), and LAN messages are only routed to such devices. So the
  agent cannot set the code itself; OrcaSlicer asks the user once (`ConnectPrinterDialog`).
- Selecting a device calls `connect_printer`. The agent answers like the built-in Moonraker agent:
  - a `get_version` info message (needed for `MachineObject::is_info_ready`);
  - a full `push_status` (`msg: 0`);
  - the `local_connect(0, dev, "0")` and `printer_connected(dev)` callbacks;
  - after that, a `push_status` every 3 s.
- Device names get a "(LAN)" suffix from OrcaSlicer itself (`SelectMachinePop.cpp`,
  `SelectMachine.cpp`, `SendToPrinter.cpp`) for every LAN-mode device. Plugin agents can only
  report LAN devices: "cloud" devices must come from a cloud account's bound-printer list.
- Preselection in the print dialog (`SelectMachineDialog::update_user_printer` /
  `_collect_sorted_machines`): the selected device first; otherwise devices whose `printer_type`
  equals the preset's model id, available ones first, then sorted by name. Only devices with an
  access code are listed. An agent has no API to select a device; `get_user_selected_machine()` is
  consulted only for cloud machines.
- **Print plate** → `SelectMachineDialog` (Bambu's dialog) → `PrintJob` → `start_local_print`.
  `params.filename` is a temp `.3mf` containing the sliced plate(s), `params.plate_index` is
  1-based, and `params.ams_mapping` is a JSON list of global tray ids. The dialog blocks while the
  printer reports a printing state, and needs `sdcard` true in LAN mode.
- **Send** → `SendToPrinterDialog` → `start_send_gcode_to_sdcard`. Not blocked while printing.
- Progress: `update_fn(stage, percent, text)` with `SendingPrintJobStage` values. A failure shows
  OrcaSlicer's generic message, so the plugin also posts an error notification with the reason.
- `SendToPrinterDialog` refuses with "The printer does not support sending to printer storage"
  unless the push has `support_send_to_sd: true` (`SendToPrinter.cpp:1349`); every push carries
  it since 0.4.0.
- AMS mapping: the flat `params.ams_mapping` has -1 for an external spool
  (`SelectMachine.cpp` `get_ams_mapping_result`); `params.ams_mapping2` names it as
  `{ams_id: 255|254, slot_id: 0}` (unmapped: 255/255). The plugin puts 255/254 into the flat list,
  which is what Bambuddy's queue takes (it rebuilds `ams_mapping2` itself, and uses 254 only on
  two-nozzle printers).

### Device tab connection

Read from `DeviceManager.cpp` (2.5.0-alpha):
- "Connecting..." (`is_connecting()`) lasts until one `push_status` is parsed after the printer was
  selected; "Failed to connect to the printer" follows 30 s without any message
  (`DISCONNECT_TIMEOUT`). OrcaSlicer never reconnects by itself; any message brings it back.
  `local_connect` Lost would deselect the printer, so the plugin never sends it.
- SSDP records do not expire; one announce is enough.
- The plugin therefore sends a status every 3 s even when Bambuddy fails: the last known one for
  `STATUS_STALE_S` (30 s), then `gcode_state` OFFLINE, with one warning notification per failure
  streak and an info when it is back. The status request of the device thread times out after
  8 s (`DEVICE_STATUS_TIMEOUT_S`).
- A preset with a print host makes `GUI_App::select_machine` select a device named after that
  address (`dev_id_from_address`). `connect_printer` refuses it with an explanation.

### Two-nozzle printers (H2D, H2D Pro, H2C)

OrcaSlicer takes the extruder count only from `print.device.extruder.state` bits 0-3, and reads
`print.device` only when `print` also has the hex strings `cfg`, `fun`, `aux` and `stat`
(`DeviceManager.cpp` `check_enable_np`, `parse_new_info`). Without it an H2D shows one nozzle,
and the print dialog maps filaments to any AMS regardless of side. Bambuddy (1.2.5.7 = main for
these fields) reports `nozzle_count` in the printer list, and in the status `temperatures.nozzle`
= left (id 1), `nozzle_2` = right (id 0), `nozzles[]`/`nozzle_rack[]` by id (`nozzle_rack` holds
the printer's own type code such as `HH01`), `extruder_slots`, `active_extruder`,
`ams_extruder_map`, `vt_tray` ids 254 (left) and 255 (right).

`bambu_dialect.dual_fields` sends, only when `is_dual` (nozzle count 2, or two extruder slots;
sticky per device):
- `cfg`, `fun`, `stat` empty (OrcaSlicer keeps its defaults), `aux` `"1000"` (bits 12-13 = 1:
  storage present, otherwise LAN printing is blocked). `fun` bit 60 (H2C rack) stays 0.
- `device.extruder`: `state` = 2 | active << 4 | active << 8; `info` in id order 0, 1, each with
  every key the parser reads without checking (`id`, `filam_bak`, `info`, `temp`, `spre`,
  `snow`, `star`, `stat`, `hnow`): a missing key is undefined behaviour, not an exception.
  `temp` = target << 16 | current; `snow` = ams_id << 8 | slot_id, 0xFFFF for none.
- `device.nozzle.info`: id, `diameter` as a number (a string throws), `type`. A plain material
  name means Standard flow, a 4-character code carries the flow (`H` = high flow); `N/A` would
  mean unknown flow, which blocks printing, so it is never sent.
- `vir_slot` with both spools, 255 then 254: the two-nozzle AMS panel asserts or indexes out of
  range without them (`AMSControl.cpp`).
- `ams[].info`: type in bits 0-3, nozzle in bits 8-11 (never 0xE, which hides the unit).

Single-nozzle printers get the same push as 0.3.1 plus `support_send_to_sd` (checked against the
0.3.1 code) and `hw_switch_state`. OrcaSlicer marks filament in the extruder only from that field
(`DeviceManager.cpp`; `ExtderSystemParser::ParseV1_0` takes the slot from `ams.tray_now` but not
the sensor). Without it `StatusPanel::update_ams` draws the AMS path as unloaded, so the slot in
use is not shown. Bambuddy does not pass the sensor on; the plugin sends 1 unless `tray_now` is
255 (nothing loaded). The external spool of a single-nozzle printer is one `vt_tray` object
(`MachineObject::parse_vt_tray`; two hotends use the `vir_slot` list). Bambuddy keeps it as
`vt_tray` entry id 254, which the plugin sends with the fields of a `vir_slot` entry; without it
the Ext slot shows "?". The AMS controls of the Device tab still answer "not supported".

AMS humidity (both push shapes). Bambu sends two fields per unit and OrcaSlicer reads both as
strings (`DevFilaSystem.cpp`): `humidity`, a 1-5 index where 5 is driest, and `humidity_raw`, the
percentage. Which one is drawn depends on the unit's type (`AMSItem.cpp`
`AMSinfo::get_humidity_display_idx`, the same in all three tags): a classic AMS (type 1, also every
unit of a single-nozzle push, which carries no `info`) shows the index as a letter (5 = A ... 1 = E)
and falls back to 1 for any other value; an AMS 2 Pro or HT shows the percentage and derives the
icon from it (<20 % 5, <40 % 4, <60 % 3, <80 % 2, else 1). Bambuddy 1.2.5.7's status
`ams[].humidity` is the percentage only (`utils/ams_humidity.py`; `None` when the printer sent no
`humidity_raw`). Sent as `humidity` it made every unit show "E". The plugin now sends it as
`humidity_raw` and the index computed with OrcaSlicer's bands as `humidity`; without a reading it
sends neither, and OrcaSlicer keeps its last value (default 5, "A") since it cannot hide the
indicator.

### Device tab camera

Read from the sources of all three tags; the camera code is the same in the alpha, beta and rc
(`MediaPlayCtrl.cpp` differs only in includes, `WebMediaController.cpp` and `wxMediaCtrl3.cpp`
not at all):

- The Python binding (`PrinterAgentPluginCapability.cpp`) exposes `get_camera_stream_mode()` and
  `get_camera_url()` (no device argument: the active machine) and `CameraStreamMode` with
  `None_`, `HTTP`, `HTTPS`, `HTTP_SNAPSHOT`, `RTSP` (`webrtc` exists in C++ only).
  `NetworkAgent::get_local_camera_stream_url` calls `get_camera_url`.
- `MediaPlayCtrl::SetMachineObject` runs on the UI thread at every Monitor update and reads both.
  An empty URL disables the play button. A changed mode or URL stops a playing stream. For a
  plugin agent, playback starts only on the user's click (`TogglePlay`); there is no autoplay.
- HTTP/HTTPS/RTSP play through `wxMediaCtrl3::PlayFfmpeg`: OrcaSlicer's own FFmpeg, multipart
  MJPEG over http(s) (`deps/FFMPEG/FFMPEG.cmake` enables the http, https protocols, the mpjpeg
  demuxer and the mjpeg decoder), `rw_timeout` 5 s, no way to add request headers. A frame
  narrower than 320 px counts as a failure (`onStateChanged`). `HTTP_SNAPSHOT` instead polls the
  URL from a WebView every 200 ms.
- Bambuddy 1.2.5.7: `GET /printers/{id}/camera/stream?token=&fps=` (`routes/camera.py`, fps
  default 10, max 30) answers `multipart/x-mixed-replace; boundary=frame`. The token is the
  60-minute stream token, checked only when the stream opens. Bambuddy sends the 200 before it
  reaches the camera: a camera that fails (or an external camera URL it refuses, such as a
  loopback address) gives an empty body, and the reason is only in Bambuddy's log.

So the agent cannot hand FFmpeg the Bambuddy URL: behind Cloudflare Access or a header-checking
proxy it would get the login page, and renewing the token in the URL would stop a playing stream
every hour. The plugin runs a relay (`camera_relay.py`) on `127.0.0.1`, on a random port, with a
per-session secret path `/<secret>/<printer id>`:

- `get_camera_url()` returns that fixed URL for the connected printer (mode `HTTP`, constant).
  For each viewer the relay opens Bambuddy's stream through the plugin's client (API key,
  Cloudflare Access, extra headers, CA settings, no redirects) with a fresh or cached token, and
  copies it through. A 401 is retried once with a new token (Bambuddy restarted).
- One viewer at a time; a newer connection makes the older one let go. Stopping the video closes
  the upstream, so Bambuddy's fan-out tears the camera feed down.
- Errors before streaming (404, 503, proxy, ...) give FFmpeg a 502, and an upstream that ends
  without any data counts as "no picture". Either way one warning notification per failure
  streak; OrcaSlicer shows *Video Stopped* and retries by itself.
- The relay's thread is started from the first `get_camera_url()` call, and the socket is made on
  that thread: on 2.5.0-alpha a socket made on the UI thread prompted for the target-less
  `socket.__new__` (and `socket.bind` would have followed), while plugin threads are not
  audited. On the beta and
  rc the load-time request now also names `http://127.0.0.1` when it names a Bambuddy host; the
  audit matches the `socket.bind` host against that `scheme://host` grant
  (`PluginAuditManager.cpp` `network_permission_matches`). The URL is empty until the socket is
  bound, which is the next Monitor update.

### Device tab stop button

Read from the sources of all three tags; `StatusPanel::on_subtask_abort` and
`MachineObject::command_task_abort` are the same in each. The stop button asks "Are you sure you
want to stop this print?" and then publishes `{"print": {"command": "stop", "param": ""}}` through
`publish_json`, so `send_message_to_printer` gets it; until now the plugin answered -7010, which
showed "This control is not supported on this printer." The same `print.stop` also comes from the
Stop of an HMS error dialog (`command_hms_stop`: `param` "reserve", `err`, `job_id`), from
`command_task_cancel` (`job_id`) and when a flow calibration is stopped (`command_stop_extrusion_cali`);
all of them mean "stop the current job".

Bambuddy 1.2.5.7: `POST /printers/{id}/print/stop` (`printers:control`) sends `{"print":
{"command": "stop"}}` to the printer (`bambu_mqtt.stop_print`) and marks the printer as stopped by
the user, so the archive records the job as cancelled rather than failed; 400 when the printer is
not connected.

So `Service.agent_command` answers every `print.stop` with one request on the device thread
(`agent_stop`) and 0 at once; a failure is a notification as for the other controls. After a
successful request the next push goes out at once, so the Device tab shows the new state as soon
as Bambuddy has it. Pause and resume still answer -7010.

### Device tab moves and homing

Read from the sources of all three tags. `StatusPanel.cpp` (`on_axis_ctrl_xy`, `on_axis_ctrl_z_*`)
and `MachineObject::command_axis_control` / `command_go_home` are the same in each, and so are
the defaults in `IPrinterAgent.hpp` and the trampoline overrides (`ORCA_PY_AGENT_OVERRIDE_DEFAULT`):

- The X/Y pad sends `command_axis_control(dev, "X"|"Y", 1.0, ±10|±1, 3000, is_core_xy, …)`, the Z
  buttons `("Z", 1.0, ∓10|∓1, 900)` ("bed up" is negative), and the pad's centre
  `command_go_home(dev, is_printing, supports_mqtt_homing, …)`. All on the UI thread; the return
  code goes to `command_with_dialog`, which shows "This control is not supported on this
  printer." only for -7010 (or -7020), and nothing otherwise.
- The default implementation makes `gcode_line` messages: `G91 / G1 <axis><value> F<speed> / G90`
  with `value = input × unit`, inverted for Y and Z unless the printer is CoreXY, formatted `%.1f`;
  homing is `back_to_center` with the `fun` bit 32, else `G28` (`G28 X` while printing). Until
  now these reached `send_message_to_printer` and were answered -7010, which showed the dialog.
- The buttons are enabled unless the printer is printing and cannot resume
  (`show_printing_status`), so also while paused, where `is_printing` is true.
- `is_axis_at_home` treats `home_flag` 0 as homed. The push carries no `home_flag`, so the
  "recenter" dialog never appears; Bambuddy reports no homing state either.

Bambuddy 1.2.5.7 has no G-code route, but `POST /printers/{id}/xy-jog?x=&y=` (F6000),
`/bed-jog?distance=` (F600) and `/home-axes` (always a bare `G28`), each sent as `G91 / G1 … /
G90` over MQTT, with no soft-endstop clamp (`routes/printers.py`, #2579). `bed-jog`'s distance is
the G-code Z value unchanged on every model, and so is `xy-jog`'s. They need `printers:control`,
which an API key gets from `can_control_printer` ("Control Printer").

So the agent overrides both methods. `bambu_dialect.axis_distance` computes the G-code distance
exactly as the default does, and `Service.agent_move` / `agent_home` queue the request on the
device thread (in click order, never on the UI thread) and return 0. E (the extruder buttons)
still answers -7010. Homing with `is_printing` (a paused print) is refused with a notification:
OrcaSlicer asks for X only, `home-axes` would home Z into the print. A failure (403 without
Control Printer, 400 "Printer not connected") is an error notification, repeated only when the
reason changes or after 30 s; OrcaSlicer has no other channel for it. Test connection lists a key
without the flag as a warning.

### How the Device tab's controls reach the agent

Read from the sources of all three tags (2026-12-20). A control reaches a plugin agent by one of
two routes; both run on the UI thread, inside the plugin's audit context:

1. **A dedicated agent method.** `IPrinterAgent.hpp` has overridable `command_*` methods with a
   default that builds Bambu JSON and sends it through `send_message_to_printer` (LAN) or
   `send_message` (cloud). The trampoline (`ORCA_PY_AGENT_OVERRIDE_DEFAULT`) calls the Python
   method when the class defines it, else the default; an exception becomes -1. The methods, with
   their Python argument lists:
   - `command_axis_control(dev_id, axis, unit, input_val, speed, is_core_xy,
     supports_mqtt_axis_control, sequence_id, lan_mode)`: X/Y pad, Z and E buttons
   - `command_go_home(dev_id, is_printing, supports_mqtt_homing, sequence_id, lan_mode)`
   - `command_set_bed(dev_id, temp, supports_mqtt_bed_ctrl, sequence_id, lan_mode)`
   - `command_set_nozzle(dev_id, temp, sequence_id, lan_mode)` (one-nozzle path;
     `MachineObject::command_set_nozzle_new` publishes `set_nozzle_temp` with `extruder_index`)
   - `command_xyz_abs`, `command_auto_leveling` (`dev_id, sequence_id, lan_mode`)
   - `command_ams_refresh_rfid`, `command_ams_calibrate`, `command_ams_select_tray`,
     `command_start_camera` (default: -7010)

   `MachineObject` passes the result to `command_with_dialog`.
2. **A raw Bambu message.** Everything else is JSON built by `MachineObject` or a `DeviceCore`
   class and sent with `publish_json` → `local_publish_json` → `send_message_to_printer` (cloud
   devices: `send_message`); the plugin sees it in `Service.agent_command`. Commands seen:
   `print.pause`, `print.resume`, `print.stop` (`param` ""), `print.print_speed` (`param` level),
   `print.print_option`, `print.set_ctt` (chamber), `print.set_fan` or a `M106 P<fan> S<val>`
   `gcode_line` (`DevFan.cpp`), `print.ams_change_filament`, `print.ams_filament_drying`,
   `print.ams_reset`, `system.ledctrl` (Lamp). The status queries `info.get_version`,
   `pushing.pushall` and `system.get_access_code` take this route too.

Both routes treat -7010 (`ORCA_NETWORK_ERR_CMD_NOT_SUPPORTED`) and -7020
(`ORCA_NETWORK_ERR_CAP_NOT_AVAILABLE`) alike: `show_unsupported_dlg` shows "This control is not
supported on this printer." (-7020: "...not configured with the hardware this control needs"),
at most one dialog at a time. Any other code shows nothing, so an agent that answers 0 at once
and fails later has to say so itself (the plugin: a notification). Nothing reports the result back
to the control; the Device tab shows the printer's state only from the next `push_status` the
agent sends through the `local_message` callback (`set_on_local_message_fn`).

Bambuddy 1.2.5.7 controls that could serve the other buttons (`routes/printers.py`, all
`printers:control`, i.e. the key's "Control Printer"; parameters are query parameters):
`print/pause`, `print/resume`, `print/stop`, `print-speed?mode=` (1 silent, 2 standard, ...),
`temperature/nozzle?target=&nozzle=` (0-320, nozzle 0/1), `temperature/bed?target=` (0-140),
`temperature/chamber?target=`, `fan-speed?fan=&speed=` (part, aux, aux2..., 0-100 %),
`select-extruder?extruder=`, `airduct-mode?mode=`, `chamber-light?on=`, `xy-jog?x=&y=`,
`bed-jog?distance=`, `extruder-jog?distance=`, `home-axes`, `hms/clear`, `print/skip-objects`,
`ams/load?tray_id=&extruder_id=`, `ams/unload`, `print-options`, `calibration`. There is no route
for arbitrary G-code.

### Device tab fans

Read from the sources of all three tags; `DevFan.h`/`DevFan.cpp`, `FanControl.cpp` and the fan
parts of `StatusPanel.cpp` and `DeviceManager.cpp` are the same in each.

- The fan button (`StatusPanel::on_nozzle_fan_switch`, enabled when connected) opens
  `FanControlPopupNew`. Without `device.airduct` (`DevFan::ParseV3_0`) it builds the list with
  `converse_to_duct`: the part cooling fan (id 1) always, the auxiliary (2) and chamber (3) fans
  only with `support_aux_fan`; `converse_to_duct` gates the chamber fan on the aux flag too, and
  `GetSupportChamberFan` returns the aux flag. `support_aux_fan` and `support_chamber_fan` are
  read from `print` (`DevFan::ParseV2_0`, under `!key_field_only`), so each push has to carry
  them; the popup is built anew at every click.
- The popup shows each fan's level (0-10) as `round(speed / 25.5)` of `DevFan`'s 0-255 values,
  which `ParseV1_0` takes from `fan_gear` (byte 0 part, byte 1 aux, byte 2 chamber) or, without
  it, from `cooling_fan_speed`/`big_fan1_speed`/`big_fan2_speed` as strings in 15 steps. Missing
  fields read 0. After a click the popup ignores 6 updates (`m_fan_set_time_out`).
- A click (`FanControlNew::command_control_fan`, level 0-10) publishes, through `publish_json`,
  `{"print": {"command": "gcode_line", "param": "M106 P<id> S<level * 25.5> \n"}}` when
  `is_enable_np` is false (`DevFan::command_control_fan`; the one-nozzle push has no
  `cfg`/`fun`/`aux`/`stat`), and `{"print": {"command": "set_fan", "fan_index": <id>, "speed":
  <level * 10>}}` when it is true (`command_control_fan_new`; the two-nozzle push). Switching on is
  level 10. While printing, OrcaSlicer asks "Changing fan speed during printing may affect print
  quality" once per popup.
- Air duct modes (`set_airduct`) exist only with `device.airduct`; the plugin does not send it.

Bambuddy 1.2.5.7: `POST /printers/{id}/fan-speed?fan=part|aux|chamber|aux2&speed=0-100`
(`printers:control`) sends `M106 P<1|2|3|10> S<speed * 2.55>` (`bambu_mqtt.set_fan_speed`); `aux2`
is refused when the printer reports no airduct part 10. The status has `cooling_fan_speed`,
`big_fan1_speed`, `big_fan2_speed` (0-100 %, `None` when unknown) and `left_aux_fan_speed`; the
printer reports the first three in 15 steps, which Bambuddy turns into percentages. Bambuddy's
printer card shows the chamber fan only for `MODELS_WITH_CHAMBER_FAN` (open-frame models report
0).

So the push carries `fan_gear` from the three percentages while the printer is connected, and
`support_aux_fan` = `support_chamber_fan` = the model is in that list
(`bambu_dialect.ENCLOSED_MODELS`). `Service.agent_command` turns both commands into one
`fan-speed` request on the device thread (`agent_fan`), answers 0, and holds the set percentage
like the other controls. Because of the 15 steps Bambuddy seldom reports exactly the percentage
that was set, so the hold usually runs its full `CONTROL_HOLD_S`; the popup's level is the same
either way. Other G-code in `gcode_line`, ids other than 1-3 and `set_airduct` answer -7010.

### Device tab Lamp switch

Read from the sources of all three tags; `StatusPanel::on_lamp_switch`, `DevLamp.cpp`,
`DevLampCtrl.cpp` and the `lights_report` parser are the same in each:

- The switch calls `DevLamp::CtrlSetChamberLight`, which publishes two messages through
  `publish_json`, so `send_message_to_printer` gets them:
  `{"system": {"command": "ledctrl", "led_node": "chamber_light"|"chamber_light2", "led_mode":
  "on"|"off", ...}}`. `publish_json` shows "This control is not supported on this printer." for
  -7010; before this change every click did.
- The switch's state comes from `print.lights_report` (node `chamber_light`, mode `on`/`off`), or
  from bit 7 of `print.cfg`, but `cfg` is read only when it is not empty (`parse_new_info`), and the
  two-nozzle push sends it empty. After a click the switch keeps its value for 5 Device tab updates
  (`COMMAND_TIMEOUT`), then follows the status. The switch is enabled when connected, also while
  printing; switching off during a print with AI monitoring asks first (`HasLampCloseRecheck`).

Bambuddy 1.2.5.7: `POST /printers/{id}/chamber-light?on=` (`printers:control`, the key's
`can_control_printer` / "Control Printer") sends `ledctrl` for both `chamber_light` and
`chamber_light2` (`bambu_mqtt.set_chamber_light`). The status has `chamber_light` (bool), taken
from the printer's `lights_report`.

So `Service.agent_command` answers `chamber_light` on/off with one request on the device thread,
`chamber_light2` with 0 and no request, and other nodes and modes (`flashing`) with -7010. Every
push carries `lights_report` from `chamber_light` while the printer is connected. Bambuddy knows the
new state only after the printer has reported it, which can take longer than the switch's hold, so
after a successful request the push reports the requested state until Bambuddy's status agrees, at
most `CONTROL_HOLD_S` (10 s), and the next push goes out at once (shared with the speed level and
the temperatures: `Service._hold_requested` / `_with_requested`). A failure (403 without Control
Printer, 400 "Printer not connected") is an error notification, repeated only when the reason
changes or after 30 s. Test connection lists a key without the flag as a warning.

### Device tab temperatures

Read from the sources of all three tags; `StatusPanel::on_set_bed_temp` / `on_set_nozzle_temp` /
`on_set_chamber_temp`, the `MachineObject` commands, `IPrinterAgent.hpp` and `DevChamber.cpp` are
the same in each. A target is sent when the field loses focus or on Enter; OrcaSlicer clamps it to
the field's maximum and holds the field for 5 updates (`COMMAND_TIMEOUT`).

- Bed: agent method `command_set_bed(dev_id, temp, supports_mqtt_bed_ctrl, sequence_id,
  lan_mode)`. The default sends `set_bed_temp` (`fun` bit 39) or `gcode_line` `M140 S<t>`.
- One nozzle (`TEMP_OF_NORMAL_TYPE`): agent method `command_set_nozzle(dev_id, temp, sequence_id,
  lan_mode)`; the default sends `gcode_line` `M104 S<t>`.
- Two nozzles: raw `{"print": {"command": "set_nozzle_temp", "extruder_index": 0|1,
  "target_temp": t}}` (`command_set_nozzle_new`; 0 = `MAIN_EXTRUDER_ID`, the right hotend).
- Chamber: raw `{"print": {"command": "set_ctt", "ctt_val": t}}` (`command_set_chamber`). The field
  is editable only when the printer profile has `support_chamber_temp_edit` (`DevConfig`, read from
  the model's JSON, not from the push). Going over `support_chamber_temp_switch_heating` asks first.
  The target shown comes from `print.ctt` (V1) or `device.ctc.info.temp` bits 16-31 (V2).

Bambuddy 1.2.5.7 (all `printers:control`): `POST /printers/{id}/temperature/nozzle?target=&nozzle=`
(0-320; nozzle 0 = right or only, 1 = left; sends `M104 T<n> S<t>` and tracks the left target
itself), `temperature/bed?target=` (0-140), `temperature/chamber?target=` (0-65; 400 unless the
model has a chamber heater: H2C, H2D, H2D Pro, H2S, X2D). Out of range is a 422 with FastAPI's
message. The status has `chamber_target` next to the other targets.

So the agent overrides `command_set_bed` and `command_set_nozzle` (as for the axis methods, see
"Device tab moves and homing") and `Service.agent_command` takes `set_nozzle_temp` and `set_ctt`;
all go to `Service.agent_temperature`, one request on the device thread, answer 0. The push now
carries `ctt` from `chamber_target`. The requested target is held like the Lamp's state, under the
status path it shows up at (`temperatures.bed_target`, `nozzle_target`, `nozzle_2_target` for the
right hotend of a two-nozzle printer, `chamber_target`).

### Device tab speed level

Read from the sources of all three tags; `StatusPanel::on_switch_speed`,
`MachineObject::command_set_printing_speed` and `DevPrintOptionsParser::Parse` are the same in each:

- The speed button opens a popup with Silent, Standard, Sport, Ludicrous (`DevDefs.h`
  `DevPrintingSpeedLevel` 1-4). Picking one publishes `{"print": {"command": "print_speed",
  "param": "1".."4", "sequence_id": ...}}` through `publish_json`, so `send_message_to_printer`
  gets it. The popup ignores clicks unless `is_in_printing()` ("This only takes effect during
  printing"); the button is enabled whenever the printer is connected.
- The button's label is `print.spd_mag` as "N%" (`printing_speed_mag`, default 100). The popup
  preselects `print.spd_lvl`. `DevPrintOptionsParser::Parse` reads `spd_lvl` and then, whenever
  `cfg` is present, overwrites the level with `cfg` bits 8-10; an empty `cfg` (the two-nozzle
  push, see `dual_fields`) throws inside `DevUtil::get_flag_bits` and gives 0, so the two-nozzle
  popup preselects Standard. A non-empty `cfg` is not an option: `parse_new_info` would then also
  set the AMS settings, camera, AI monitoring, door check and Lamp from its other bits.
- After a pick the button keeps its label for 5 updates (`COMMAND_TIMEOUT`), then follows the
  status.

Bambuddy 1.2.5.7: `POST /printers/{id}/print-speed?mode=1..4` (`printers:control`) sends the
same `print_speed` to the printer (`bambu_mqtt.set_print_speed`), refuses other levels (500) and
answers 400 when the printer is not connected. It does not check that a print is running. The
status has `speed_level` (the printer's `spd_lvl`, default 2) but no `spd_mag`; the percentages
50/100/124/166 are the ones Bambuddy's printer card shows.

So `Service.agent_command` answers `print_speed` 1-4 with one request on the device thread (and
0 at once) and anything else with -7010. The push carries `spd_lvl` and `spd_mag` (from
`SPEED_MAGNITUDES`) while the printer is connected; after a successful request the requested level
is held like the Lamp's state. Failures are reported as for the Lamp.

### Agent not started at startup (2.5.0-alpha)

The plugin loads on a background thread; its printer agent is registered on the UI thread
later. At startup `switch_printer_agent` can run in between ("agent ID 'bambuddy' is
unregistered"), and nothing switches again after the registration, so `start_discovery` is never
called and the Device tab lists no Bambuddy printers until another preset is selected. Seen on
every start of the headless 2.5.0-alpha; the 2.5.0-beta switched again after registering. A
plugin cannot select a preset, so `BambuddyAgent._check_live` posts one warning on the first
NewProject, ProjectOpened, ObjectAdded or PlateSelected event while the selected preset asks for
`bambuddy` and the agent has not started (PresetSelected is skipped: it fires around OrcaSlicer's
own switch).

### Threading and the permission (audit) model

- Agent methods run on the UI thread (selection, discovery, connect) or on OrcaSlicer job threads
  (`start_*`). Page `on_message` runs on the UI thread.
- Every plugin call opens an audit context. Network events are keyed by the full URL
  (`urllib.Request` target = URL incl. path and query), and file events by path. Off the UI
  thread a first-time prompt is posted asynchronously and the event is **denied**
  (`PluginAuditManager.cpp::request_permission`).
- In 2.5.0-alpha, threads the plugin starts are not attributed to it (thread-local audit context;
  2.5.0-beta changed this, see below), and thread creation is a single persisted grant
  (`threading: ["thread"]`).
- Therefore the plugin does all network and file I/O on three long-lived threads: the worker
  (Bambuddy tab, job tracking), the send runner, and the device thread (discovery, connect, the
  Device tab status and replies to OrcaSlicer's queries). The device thread is separate so that a
  page refresh of every printer, each request with the full timeout, cannot delay the status
  OrcaSlicer needs within 30 s (see "Device tab connection"). They are started on the first
  **UI-thread** entry (`start_discovery`, `connect_printer` or a page message), so the one thread
  prompt appears inline. A re-entrancy guard is needed
  because the modal prompt runs a nested event loop that delivers further page messages.
  Previously this showed two prompts; now one.
- Host UI calls are safe from those threads: `post_message` uses `CallAfter`, and
  `push_notification` and `create_window` marshal to the UI thread and release the GIL.

### Audit changes in 2.5.0-beta (GitHub issue #1)

0.2.0 failed on 2.5.0-beta with *Not a 3MF file: .2.0.3mf (Plugin attempted audited operation
"open" without permission: audit permission required)*, and with `[AUDIT BLOCKED] ...
event=urllib.Request` in the debug log. Causes:

- `59e96b71d0` "shim python create thread to audit threads (#16682)" wraps
  `_thread.start_new_thread`, so the plugin's worker and send threads now run in the plugin's audit
  context. Their first access to a path or URL is denied, and the prompt comes afterwards
  (`request_permission`, off the UI thread).
- A Yes at runtime saves the exact target. The sliced file of a Print/Send is
  `<temp>/orcaslicer_<uid>/orcaslicer_model/<date>/<time>#<pid>#<id>/Metadata/.<pid>.<n>.3mf`
  (`Model::get_backup_path`, `Plater` → `get_tmp_gcode_path()` with the extension `3mf`). It is new
  for every session and plate. A runtime URL grant is the full URL, including printer ids, queue ids
  and the camera token. Neither matches the next time.
- Printer-agent calls get no scoped allowed root (only SlicingPipeline does). The host API has no
  temp-dir accessor.

What the beta offers (`b728e79f26`, `2410112046`, `6a0223f055`):
`orca.request_permissions(fs_read, fs_readwrite, network_http, network_socket, process,
threading: bool, network)`, only during `register_capabilities()`. One prompt follows. A No
aborts the load. Already granted targets are not asked for again. `"<dir>/*"` grants a folder tree
(fs only, canonical paths). `network` URLs are reduced to `scheme://host` and cover every port,
path and raw socket of that host.

What the plugin does (`orca_adapter.declare_permissions`):
- It asks for `threading=True`, `fs_read` on the temp tree (`service.orca_model_temp_dir()`, which
  mirrors `per_user_temp_dir(wxFileName::GetTempDir(), getuid())`; not `tempfile.gettempdir()`,
  because that probes by creating files) and on the export folder, and `network` for the saved
  Bambuddy URL.
- Capability settings are not available through the API during load, and neither is
  `orca.host.plugin.storage()` ("must be called from a plugin callback"; seen in the beta).
  `load_permission_targets` finds the folders from the module's own path:
  `<data dir>/orca_plugins/<key>.whl/__whl_extracted__/...`, where the key is the wheel's stem. It
  reads the agent's entry for that key from `orca_plugins/config.json`. The file sits in
  `data_dir()`, which is an allowed root, and its name is not on the denied list. The format is
  internal to OrcaSlicer, so `Service.configure` also keeps a copy in
  `plugin_data/<key>/state.json` (`permission_targets`) as a fallback.
- On 2.5.0-alpha the call raises `TypeError` (fs_read only). `declare_permissions` returns None
  then, and nothing changes.
- On the beta `Service.network_grant` is the granted origin. A URL on another host gets no client:
  every request would only produce a useless per-URL prompt and a denial. The plugin shows "restart
  OrcaSlicer and answer Yes" instead.
- Links to Bambuddy (the tab's button and the notifications) start one process: `xdg-open <url>`,
  `open <url>` or `os.startfile(url)`. They always open the dashboard (`<base URL>/`). The beta
  asks once per exact command line. `webbrowser.open` first ran `xdg-settings get
  default-web-browser` and then tried `xdg-open`, `gio`, `x-www-browser`, `firefox`,
  `google-chrome`, … one by one. That gave about five prompts per click, with the URL in each, so
  every page asked again. `declare_permissions` adds that one command line to the load-time
  request (`process`, matched verbatim against `str(args)`; see `launch_command`), so clicking
  a link never prompts. Without a saved URL at load there is one prompt on the first click,
  remembered after Yes. No `DEVNULL`
  redirects, because opening `os.devnull` is a file access the beta would ask about too. On the
  beta the launch runs on the UI thread, which asks; on a plugin thread it would be refused. On the
  alpha it runs on the worker, as before. The host API (beta and `main`) has no URL opener. A link
  in a plugin page loads inside the page (`PluginPage::on_new_window`).
- Denials still reaching the code are reported as such: `NotASlicedFile` "may not read",
  `BambuddyError` kind `blocked`.
- Lazy stdlib imports must not happen first on a plugin thread. The beta sets `pycache_prefix` to
  `<data dir>/python/pycache` (`d3699dd9f6`). On the AppImage the cached path contains the random
  `/tmp/.mount_OrcaSlXXXX` folder, so stdlib modules are compiled again on every launch.
  `importlib._bootstrap_external._write_atomic` wraps an fd in `FileIO`. That raises an `open`
  event without a path, so OrcaSlicer can only grant it as "any open" (`FsReadWrite:open`). On a
  plugin thread it is denied, and importlib ignores the failure. A target-less prompt is still
  queued on every send. `socket.getaddrinfo` imports `encodings.idna` (and `stringprep`), and
  `zipfile` imports `encodings.cp437`. `orca_adapter` imports these while the plugin loads, where
  compiling raises no prompt.

### Changes in 2.5.0-rc

`git diff v2.5.0-beta v2.5.0-rc` leaves `src/slic3r/plugin` (loader, bridge, audit manager,
printer-agent and pages bindings) and the bundled Python unchanged, so the permission model and the
load-time request work as on the beta. Changes the agent meets:

- The print and send dialogs name a plugin agent's printer `<dev_name> (<dev_ip>)` instead of
  `<dev_name>(LAN)` when the two differ (`get_shown_printer_name`, `SelectMachine.cpp`). The
  plugin's `dev_ip` is the Bambuddy host, so the dialog shows for example
  `X1C Office (bambuddy.example.com)`. The send dialog no longer folds printers that share a name.
- The last selected printer is remembered per agent (`OrcaSlicer.conf` section
  `last_selected_machine`, key `bambuddy`), and kept when OrcaSlicer swaps agents. Opening the
  Device tab reconnects it (`DeviceManager::load_last_machine`). At startup, `select_machine`
  still selects a plugin agent's device only when it has exactly one.
- `SelectMachineDialog` calls `fetch_filament_info` before mapping when the agent reports
  `FilamentSyncMode::pull`. The plugin keeps the default (`none`): the AMS comes with every
  status push.
- `AgentInfo.native_device_tab` (default true) exists on the C++ side only; the Python
  `AgentInfo` binding does not expose it, and the plugin wants the native Device tab anyway.
- AMS units may carry a `display_name` in the push. Not used.
- The agent is registered after the startup switch, and OrcaSlicer switches again afterwards, as
  on the beta.

### Plugin image

The Plugins dialog's thumbnail comes only from an OrcaCloud listing image
(`PluginDescriptor::thumbnail_url`, "empty for local plugins"). A wheel cannot carry one, so
`assets/listing.svg`/`.png` is used only for the OrcaCloud listing. It shows a sliced cube in
OrcaSlicer's teal, an arrow and a printer, with the name. It uses no Bambu Lab or Bambuddy logos,
so the plugin is not presented as an official product of either.

### Plugin key, updates and OrcaCloud

- A local plugin's key is its entry file's stem (`assign_discovered_plugin_key` →
  `make_local_plugin_key`). A cloud plugin's key is its OrcaCloud UUID.
- The key labels the capability settings in `orca_plugins/config.json`, the storage folder
  `plugin_data/<key>`, the permissions in `.install_state.json`, and the reference a printer
  preset stores for its `printer_agent` (`<key>;<uuid>;Bambuddy printer agent`, as logged by
  `Registered printer-agent plugin`).
- A versioned wheel name would therefore reset settings and break preset references on every
  update. The build writes `orca_bambuddy_any.whl`; verified in the AppImage, the plugin loads
  under key `orca_bambuddy_any`.
- Switching between a local install and an OrcaCloud subscription changes the key, which used to
  mean empty settings. (A user who installed 0.3.0 from OrcaCloud next to the local 0.2.0
  lost them.) Now, while an installation has no `config.json` entry of its own,
  `saved_agent_settings` uses another installation's "Bambuddy printer agent" entry: the highest
  `plugin_version`, then the last saved. The load-time permission request uses it, so the host
  is asked for on the first start, and `adopt_settings_of_other_installation` saves it as this
  installation's own in the agent's `on_load`. `plugin_location` finds the key and the storage
  folder from the module path. A cloud plugin is extracted to
  `orca_plugins/_subscribed/<user>/<uuid>/` and stores in `plugin_data/_subscribed/<user>/<uuid>`
  (`PluginManager::get_storage_dir`). Verified: a dry run against a real OrcaCloud install, and a
  switch between two local installs in the 2.5.0-beta AppImage (settings adopted, host in the
  first prompt, no restart). An actual OrcaCloud install needs an OrcaCloud login, so it was not
  run headless.
- OrcaCloud (help guide at cloud.orcaslicer.com/wiki, read 2026-10-27):
  - uploads must be `.py`/`.whl` with a target-OS suffix (`_any`, `_linux_x86_64`, …), at most 20
    files of 100 MB;
  - versions must be `X.Y.Z`;
  - GitHub releases can publish through OIDC trusted publishing
    (`POST https://api.orcaslicer.com/api/v1/plugin-publish/releases`, audience `orcacloud`).
  - The publishing step in `release.yml` is the guide's script.
  - Not exercised: it needs an OrcaCloud account and a connected repository.

## Bambuddy endpoints used (API prefix `/api/v1`, auth `X-API-Key`)

| Endpoint | Permission (API-key flag) | Use |
|---|---|---|
| `GET /updates/version` | public | reachability, "is this Bambuddy", version |
| `GET /auth/status` | public | is authentication enabled |
| `GET /auth/me` | any valid key | key validity and the permissions it can actually exercise |
| `GET /printers/` | printers:read (Read Status) | printer list: id, name, model, location, serial, ip, is_active |
| `GET /printers/{id}/status` | printers:read | state (`gcode_state`), progress, layers, remaining, temperatures, nozzles, AMS, HMS errors |
| `POST /printers/camera/stream-token` | camera:view (Read Status) | 60-minute token for snapshots and the stream |
| `GET /printers/{id}/camera/snapshot?token=` | stream token | JPEG frame |
| `GET /printers/{id}/camera/stream?token=&fps=` | stream token | MJPEG stream for the Device tab camera (through the local relay) |
| `POST /library/files` (multipart `file`) | library:upload (Manage Library) | upload; response has `duplicate_of` |
| `GET /library/files/{id}` | library:read | confirm a cached upload still exists (`file_hash`) |
| `DELETE /library/files/{id}` | library:delete (Manage Library) | drop a just-uploaded duplicate |
| `POST /queue/` | queue:create (Manage Queue) | queue item: `library_file_id`, `printer_id` or `target_model`, `manual_start`, `plate_id`, print options, `ams_mapping` |
| `GET /queue/{id}` | queue:read (Read Status) | milestones: pending / printing / completed / failed / cancelled / skipped |
| `POST /printers/{id}/chamber-light?on=` | printers:control (Control Printer) | Device tab Lamp switch (both chamber lights) |
| `POST /printers/{id}/print-speed?mode=` | printers:control (Control Printer) | Device tab speed level (1-4) |
| `POST /printers/{id}/temperature/{nozzle,bed,chamber}?target=` | printers:control (Control Printer) | Device tab temperature targets (`&nozzle=0/1`) |
| `POST /printers/{id}/xy-jog?x=&y=` | printers:control (Control Printer) | Device tab X/Y moves |
| `POST /printers/{id}/bed-jog?distance=` | printers:control | Device tab Z moves (G-code Z, unchanged) |
| `POST /printers/{id}/home-axes` | printers:control | Device tab home button (full `G28`) |
| `POST /printers/{id}/print/stop` | printers:control | Device tab stop button, Stop of an HMS dialog |
| `POST /printers/{id}/fan-speed?fan=&speed=` | printers:control | Device tab fan popup (part, aux, chamber) |

### Mapping of the three actions

| Plugin action | Bambuddy | Notes |
|---|---|---|
| Print now | upload, then `POST /queue/` with `manual_start=false`, no `scheduled_time` | Bambuddy's "ASAP": the scheduler dispatches when the printer is idle. The direct `POST /library/files/{id}/print` was removed (HTTP 410). |
| Add to queue | upload, then `POST /queue/` with `manual_start=true` | a "staged" item; started in Bambuddy |
| Store only | upload only | lands in the **library** (File Manager). Bambuddy creates an **archive** only when a print runs, so "store" cannot mean archive. |

Other findings:
- **Raw G-code is not an option.** Bambuddy prints by sending `Metadata/plate_N.gcode` of a
  `.gcode.3mf` to the printer, and rejects raw `.gcode` uploads.
- **Plate numbers.** A file cut from a larger project keeps its original plate number, so the
  plugin always sends `plate_id` explicitly.
- **Duplicates.** Bambuddy has no lookup by hash. The plugin caches `sha256 → library id` for its
  own uploads; for the rest it uses the upload response's `duplicate_of` and deletes the new copy
  (policy `reuse`).
- **"Any printer of this model."** Bambuddy's `target_model` matches `Printer.model` exactly, so
  the plugin offers it only for printers whose stored model is already a short name.
- **Model mismatch.** Bambuddy checks the model only for `target_model` items, so the plugin
  checks `printer_id` sends itself, with Bambuddy's own table (`printer_models.py`: id map, name
  map, the X1/P1 G-code family).
- **Sliced model.** Taken the way Bambuddy derives `sliced_for_model`: `slice_info.config`
  `printer_model_id` first, else `project_settings.config` `printer_model`. OrcaSlicer CLI exports
  leave `printer_model_id` empty.
- **Filenames.** Bambuddy rejects names with `<>:"/\|?*`, control characters, or a trailing space
  or dot. The agent derives the name from OrcaSlicer's project name and replaces those characters.
- **Authentication off.** With auth disabled, `GET /printers/` includes `access_code` for
  everybody. That is Bambuddy's documented behaviour; the plugin never displays it.

### Cloudflare Access behaviour handled

- No token, or not accepted: a 302 to `<team>.cloudflareaccess.com/cdn-cgi/access/login/…`. The
  plugin disables urllib's redirect following, which would otherwise resend `X-API-Key` to the
  login host.
- Token rejected: a 403 HTML page with a `CF-RAY` header.
- Upload over the plan limit: 413.

Each produces its own message. `CF-Access-*` headers are sent only when **Cloudflare Access** is
ticked.

### Connecting: one address after another, not one timeout after another

Reported by the user on 2026-12-22: the Device tab updated every 46 s (sometimes 16 s) instead
of every 3 s, while the Bambuddy web UI through the same Cloudflare host and Access was fine.
OrcaSlicer's debug log showed the pushes, with consecutive sequence ids, 46.1 s apart.

Cause: urllib opens every request with `socket.create_connection`, which tries the getaddrinfo
results in order and gives each the full timeout. A Cloudflare host resolves to two IPv6 and then
two IPv4 addresses, and on the user's network (an IPv6 default route on `en15`, IPv6 to the
internet timing out) each request waited 2 x 8 s for a status (`DEVICE_STATUS_TIMEOUT_S`) and
2 x 15 s for the printer list of the 30 s announce, hence 16 s and 16 + 30 = 46 s. Browsers race
the families (Happy Eyeballs) and were not affected.

`bambuddy._connect` replaces `create_connection` for every client request (status, printers,
uploads, camera stream) through `_HTTPConnection` / `_HTTPSConnection`, which urllib's handlers get
in `do_open`. It races the address families (Happy Eyeballs, RFC 8305): one attempt per family in
the resolver's order, the next after `CONNECT_ATTEMPT_DELAY_S` (0.25 s) or as soon as one fails,
the first to connect wins, and the family that connected last is tried first next time.

The audit shapes it (all three tags' `PluginAuditManager.cpp`). Events nested in a granted
`http.client.connect` are covered only while nothing but stdlib frames sit between them and it
(`covered_by_root_frame`: "plugin or library code the operation calls back into acts on its
own"). `_connect` is plugin code, so its events are judged on their own target. A first version
connected to each IP address and OrcaSlicer asked the user about every IPv4 and IPv6 address of
the host. `network_permission_matches` matches a bare host and an address tuple whose first item
is the host (`network_host_from_target`, `('host', 443)`) against the `scheme://host` grant, and a
targetless event such as `socket.__new__` against any network grant. So `_connect` calls
`socket.getaddrinfo(host)` only to learn the families and connects to `(host, port)`, letting
Python pick that family's first address; it never names an IP. The cost: a second address of the
same family is not tried. It runs in the calling thread on non-blocking sockets and `select`,
since a thread per attempt would be audited too.

On the user's Mac, to `one.one.one.one:443` with 8 s: `socket.create_connection` 16.01 s (audited
targets: three IP addresses), `_connect` 0.26 s, then 0.00 s (audited targets: the host only).

Each request still opens a new connection (urllib sends `Connection: close`), so every request
through Cloudflare pays a TCP and TLS handshake; that is a few hundred ms, not seconds.

### Other reverse proxies

The **Extra HTTP headers** setting holds `Name: value` lines, and the plugin sends them with every
request:
- The setting is a secret: pages get only `has_extra_headers` and the header names.
- Names must be RFC 7230 tokens. Values must not be empty or contain CR, LF or NUL. Headers the
  plugin sets itself are refused.
- Saving from the Bambuddy tab rejects bad lines. A connection skips them and Test connection lists
  them, which covers config saved through the Plugins dialog's form.
- A 401, 403 or 407 without Bambuddy's JSON `detail` is reported as a proxy refusal rather than a
  bad API key; Bambuddy always answers auth failures with JSON.
- Non-Cloudflare redirects mention proxy login pages. Redirects are never followed, so these headers
  cannot leak to another host.

Verified in the AppImage against Bambuddy 1.2.5.7:
- a reserved header is refused with its reason, keeping the typed text;
- a valid header is saved, and only its name is shown afterwards;
- Test connection lists it.

On the wire it is checked by the unit tests only; there was no real proxy to test against.

## Gaps and workarounds

| Gap (OrcaSlicer 2.5.0-alpha) | Workaround |
|---|---|
| A plugin cannot trigger or observe the export of a sliced `.gcode.3mf`. `Plater.export_3mf_copy()` writes a project without G-code; `GCodeExportFinished` reports only the raw temp G-code; "Export plate sliced file" fires no event. | Primary path: the printer agent, which receives the packaged file from OrcaSlicer's own Print/Send job. Fallback: the user exports, then sends the file from the Bambuddy tab (recent files in the export folder, or a path). |
| `orca.request_permissions()` accepts only `fs_read` in 2.5.0-alpha. The wiki's `network_http`, `network_socket`, `process` and `threading` parameters do not exist there; calling them raises `TypeError`. | Called with the beta parameters, `TypeError` caught. On the alpha the single runtime prompt is for thread creation, and plugin threads are not audited. On the beta see "Audit changes in 2.5.0-beta". |
| 2.5.0-beta: a changed Bambuddy host can be granted only at the next load. | "Restart OrcaSlicer" message instead of requests. |
| The wiki documents `orca.host.ui.show_dialog`, which the release does not have. | `create_window(style=WINDOW_MODAL, on_submit=...)`. |
| No secret storage for plugins. | Settings in `config.json` in plain text; documented; minimal-scope API key recommended; secrets never echoed back to pages or logged. |
| The access code is required by OrcaSlicer for LAN devices; an agent cannot pre-set it. | One prompt per printer; any value. |
| The bundled Python has an empty CA store (OpenSSL's paths point at the CI build machine). | `bambuddy.SYSTEM_CA_FILES` fallback plus a CA file setting. |
| Notifications of level Regular/PrintInfo fade after 10 s, and after a print OrcaSlicer switches to the Device tab. | Successes and milestones use Important (20 s); errors use Error (stay). |
| Activating the plugin mid-session registers the agent but does not make it live for the already-selected preset. | README: restart, or re-select the preset. |
| 2.5.0-alpha: at startup the preset's agent can be looked up before the plugin registers it, and is not looked up again. | A one-time notification asks to re-select the preset (see "Agent not started at startup"). |

## Verification log

Automated (`python3 -m unittest discover -s tests`): 213 tests, 5 of them live tests that skip
without `BAMBUDDY_TEST_URL`. They cover:
- the REST client against a scripted HTTP server: headers, every error class including Cloudflare
  redirect, 403 and 413, timeouts, refused connections, multipart streaming, cancel, camera token
  reuse, the camera stream and its 401 retry;
- the camera relay: pass-through, secret path, 502 on errors, an empty stream, viewer hand-over,
  stop;
- matching and the Bambuddy compatibility table;
- the sliced-3MF reader (real OrcaSlicer exports for X1C and A1 mini, plus synthetic multi-plate
  files);
- the Bambu dialect conversion;
- the service: the three actions, all plates, mismatch blocking, duplicate reuse, the Cloudflare
  upload limit, the agent job with chooser, cancel and failure, and milestones.

Live tests (`tests/test_live_bambuddy.py`) passed against:
- **Bambuddy 1.2.5.7** (Docker, auth on), with a minimal key and a read-only key: connection
  report, permission errors, upload, a staged queue item;
- **1.3.0b1** (demo, auth off).

In the real OrcaSlicer 2.5.0-alpha AppImage, run headless (Xvfb) and driven through XTest:

| Check | Bambuddy 1.2.5.7 | 1.3.0b1 demo |
|---|---|---|
| Plugin installs from the wheel and activates; thread prompt shown once | ✓ | |
| Settings form saves; secrets not shown again; Test connection report | ✓ | ✓ |
| Bambuddy tab status table | ✓ (offline printers) | ✓ (live printing printer) |
| Camera error shown | | ✓ (demo has no camera frames) |
| Printers in the Device tab, access-code prompt, connect | ✓ | ✓ |
| Live status in the Device tab: job, %, layer, time, temperatures, AMS | | ✓ |
| Print plate → OrcaSlicer dialog → chooser → **Print now** → queue item with dialog options | ✓ | ✓ (AMS tray `[0]` mapped by OrcaSlicer) |
| **Add to queue** (staged item) and **Store only** (library, no queue item), with notifications | | ✓ |
| OrcaSlicer's own model-mismatch warning (X1C plate → P1S) | | ✓ |
| Connect failure (stale device) shown by OrcaSlicer with the plugin's reason | ✓ | |
| Bambuddy tab *Send a sliced file*: model detection, preselection, offline warning, Store only | ✓ | |

On a real installation (Bambuddy 1.2.5.7 with an A1 mini and a P1S): the Bambuddy tab
status table and a real camera snapshot.

Issue #1 fix (2026-10-28), against Bambuddy 1.2.5.7 in Docker (auth on, one offline X1C added
through Bambuddy's models, because 1.2.5.7 requires an MQTT connection to create a printer). The
AppImages ran on Xvfb with a separate `--datadir`.

| Check | 2.5.0-beta | 2.5.0-alpha |
|---|---|---|
| 0.2.0 fails as reported: `[AUDIT BLOCKED] ... urllib.Request` on the worker | ✓ (user's log) | |
| One load prompt: both folder trees, `http://127.0.0.1`, threads; saved as tree and host grants | ✓ | |
| Only the thread prompt; plugin loads (`TypeError` fallback) | | ✓ |
| Discovery, connect, status table, Test connection, camera request, job tracking | ✓ | ✓ (connect) |
| Print plate → chooser → Print now → queue item | ✓ (×6) | |
| Print plate → chooser → Add to queue → staged item | | ✓ |
| No audit denial and no prompt during a send (after the codec pre-import) | ✓ | ✓ |
| Restart: no prompt | ✓ | |
| Bambuddy tab: file in `~/Downloads` read on the worker | ✓ | |
| File outside the granted folders: "may not read" message, path prompt; Yes, then Load works; Store only | ✓ | |
| URL moved to another host: "restart" notice, no requests; after restart only that host is asked for, and it works | ✓ | |

Not verified:
- Real printers: "started", "first layer finished" and HMS milestones were checked only with
  simulated responses (the demo scheduler does not dispatch queue items).
- Cloudflare Access against a real Cloudflare tunnel (only simulated responses).
- Windows and macOS; HTTPS with the system CA fallback on a real server.
- Print all plates from OrcaSlicer's dialog.
- "Open in Bambuddy" links in a real browser. In the headless test a stand-in `xdg-open` on `PATH`
  logged the launches. Beta: `['xdg-open', 'http://localhost:18001/']` is part of the startup
  prompt; the first click and a notification link open it with no prompt. Alpha: no prompt.

0.4.0 (2026-11-01), for two OrcaCloud reports: an H2D shown badly in the Device tab, and a
connection that stayed "waiting". Against a scripted Bambuddy (an X1C, and an H2D with the
status shape of Bambuddy 1.2.5.7: two AMS on different sides, an AMS HT, both external spools,
0.4 left / 0.6 high-flow right), in both AppImages on Xvfb with a separate `--datadir`. Dropdowns
and the printer popup render once a window manager runs on the test display (`xfwm4` on `:99`).

| Check | 2.5.0-alpha | 2.5.0-beta |
|---|---|---|
| H2D in the Device tab: both nozzle temperatures, active nozzle, AMS on the left and right sides, no assert | ✓ | ✓ |
| X1C afterwards: unchanged single-nozzle view | ✓ | |
| Nozzle sync into the preset: 0.4 left, 0.6 high flow right, AMS per nozzle | ✓ (on connect) | ✓ (sync button) |
| Print dialog for the H2D: no blocking message, filament mapped to the right-side AMS; queue item with `ams_mapping` [0] | ✓ | ✓ |
| Send dialog (send to printer storage) opens and queues a staged item | ✓ | |
| `/status` stalled for 45 s: last status, then offline, still connected; one warning; recovers | ✓ | |
| Agent not started at startup: one notification; re-selecting the preset starts it | ✓ (every start) | not seen |
| No audit denial with the third thread | | ✓ |

Not verified: a real H2D, H2D Pro or H2C (the field mapping comes from Bambuddy's and
OrcaSlicer's sources); the print-host case in the GUI (unit-tested).

2.5.0-rc (2026-11-01), plugin 0.4.0, no code change needed. The release AppImage on Xvfb with a
fresh `--datadir` (plugin installed locally, permissions not yet granted), against a scripted
Bambuddy 1.2.5.7 with an X1C and an H2D.

| Check | 2.5.0-rc |
|---|---|
| One load prompt: both folder trees, `http://127.0.0.1`, the `xdg-open` command, threads; plugin loads | ✓ |
| Agent unregistered at the first switch, then registered and switched to | ✓ |
| Device tab: both printers listed; H2D with both nozzles and AMS sides; X1C single-nozzle view | ✓ |
| Print plate → dialog (`X1C Office (127.0.0.1:18001)`) → chooser → Print now → queue item with `ams_mapping` [0] and the dialog options | ✓ |
| Send → send dialog → chooser → Add to queue → staged item | ✓ |
| No audit denial during the session | ✓ |
| Restart: no prompt; opening the Device tab reconnects the remembered X1C | ✓ |
| Bambuddy tab status table | ✓ |

Device tab camera (2026-11-02), against a scripted Bambuddy on `127.0.0.2:18001` whose
`/camera/stream` mirrors 1.2.5.7 (token check, `multipart/x-mixed-replace; boundary=frame`,
chunked, 640×480 JPEG test frames at 10 fps). Bambuddy is on another host than the relay, so the
load-time grant for `127.0.0.1` is tested on its own. Each AppImage on Xvfb with a fresh
`--datadir`.

| Check | 2.5.0-alpha | 2.5.0-beta | 2.5.0-rc |
|---|---|---|---|
| Load prompt lists `http://127.0.0.2` and `http://127.0.0.1` | (no load prompt) | ✓ | ✓ |
| Play button enabled for the connected X1C; video plays ("Playing...") | ✓ | ✓ | ✓ |
| Stop ends the upstream request at once | ✓ | ✓ | ✓ |
| No `[AUDIT BLOCKED]`, no prompt while streaming | ✓ (after the fix below) | ✓ | ✓ |
| Camera failing (503): *Video Stopped [0:2]*, one notification with the reason; play again after recovery works | | | ✓ |
| Restart: no prompt, plays | | | ✓ |

The first build bound the relay on the UI thread: the alpha then asked about `socket.__new__`
(answering No left the camera off, with a log line). Binding moved to the relay's thread; all
three were run again with that build. The "no picture" report was added afterwards and checked
against the real Bambuddy only (below) and in the unit tests.

Against a real **Bambuddy 1.2.5.7** (Docker, auth on, a key with only Read Status, printers added
to its database with an external MJPEG camera, since 1.2.5.7 needs MQTT to add one): the stream
token is minted with that key; the stream opens in 0.03 s with three frames after 0.3 s; through
the relay the same; an unknown printer is a 404 ("Printer not found", relay 502); a stale token
recovers through the 401 retry; a camera Bambuddy refuses (loopback URL) gives a 200 with an
empty body, reported as "no picture".

On the user's real P1S through Bambuddy 1.2.5.7 the camera played (2026-11-02). Not verified: a
printer camera that is slow to deliver its first frame (FFmpeg's 5 s `rw_timeout`), a stream
longer than the token's 60 minutes (Bambuddy checks the token only when the stream opens),
switching between printers in the GUI (unit-tested: one URL per printer), Cloudflare Access in
front of the stream, Windows and macOS.

Slot in use (2026-11-02), reported by the user on a real P1S through Bambuddy (white PETG in A2
printing, no slot marked in the Device tab). Fixed by `hw_switch_state`. Checked in the 2.5.0-rc
AppImage against the scripted Bambuddy (one AMS, four PETG/PETG-CF slots): with `tray_now` 2 the
path from A3 through the hub to the extruder is drawn in the filament's colour (black); with
`tray_now` 1 (white PETG) it is drawn white, which is hard to see on the light theme. On the
user's real P1S (through Bambuddy 1.2.5.7, printing from A2): the white path from A2 through the
hub to the extruder, and the extruder shown as loaded.

External spool (2026-11-02), reported by the user on the same P1S (grey PLA on the holder, Ext
shown as "?"). Fixed by `vt_tray`. Checked in the 2.5.0-rc AppImage against the scripted Bambuddy
(grey PLA, id 254): Ext shows PLA in grey while A3 feeds; with `tray_now` 254 the path runs from
Ext to the extruder in grey. On the user's P1S afterwards: Ext shows the grey PLA.

AMS humidity always "E" (2026-12-20), reported by the user. Read from the OrcaSlicer sources at
`v2.5.0-alpha`, `v2.5.0-beta` and `v2.5.0-rc` (GitHub) and Bambuddy `v1.2.5.7`; see "AMS humidity"
above. Unit-tested: the index at every band edge, the percentage passed as `humidity_raw`, no fields
without a reading. Checked by the user in OrcaSlicer on a P1S with an AMS: works.

Slow Device tab behind Cloudflare (2026-12-22), reported by the user; see "Connecting: one address
after another". Found in OrcaSlicer's debug log (pushes 46.1 s apart) and reproduced on the user's
Mac with a Cloudflare host. The first fix worked but made OrcaSlicer ask about every IP address
(reported by the user); the second connects by host name. Unit-tested: a dead IPv6 costs less than 2
s instead of 2 x the timeout, the last good family first, a timeout when no family answers, refused
still a refused connection, every audited target the host and never an IP (an audit hook), the
family order, the client using it. Checked by the user in OrcaSlicer after the second fix (not
timed). Not verified: an IPv6-only network, Windows (the select/connect_ex path differs there).

Device tab moves and homing (2026-12-20). Read from the OrcaSlicer sources at `v2.5.0-alpha`,
`v2.5.0-beta` and `v2.5.0-rc` (GitHub) and Bambuddy `v1.2.5.7`; see "Device tab moves and homing".
Unit-tested (11 tests): the distance rule for CoreXY and bed-slingers, the three routes with their
query strings, click order on the device thread, E not supported, no homing while paused, a 403
without Control Printer reported once per streak, the agent overrides with OrcaSlicer's argument
lists. Checked by the user in OrcaSlicer on a P1S: works.

Device tab Lamp switch (2026-12-20). Read from the OrcaSlicer sources at `v2.5.0-alpha`,
`v2.5.0-beta` and `v2.5.0-rc` (GitHub) and Bambuddy `v1.2.5.7`; see "Device tab Lamp switch".
Unit-tested (12 tests): the route and its query, the 403 without Control Printer, the
connection-report warning, `lights_report` in one- and two-nozzle pushes, the `ledctrl` parse, one
request per click, other lights and effects not supported, the requested state held until Bambuddy
agrees or 10 s pass, one notification per failure streak. Checked by the user in OrcaSlicer on a
P1S: works.

Device tab speed level (2026-12-20). Read from the OrcaSlicer sources at `v2.5.0-alpha`,
`v2.5.0-beta` and `v2.5.0-rc` (GitHub) and Bambuddy `v1.2.5.7`; see "Device tab speed level".
Unit-tested: the route and its query, `spd_lvl`/`spd_mag` in one- and two-nozzle pushes and their
absence without a level or connection, the `print_speed` parse, one request per pick, levels outside
1-4 not supported, the requested level held until Bambuddy agrees, the light and speed holds
expiring independently, the 403 without Control Printer. Checked by the user in OrcaSlicer on a P1S:
works.

Device tab temperatures (2026-12-20), reported by the user: the values showed, but setting them did
nothing. Read from the OrcaSlicer sources at `v2.5.0-alpha`, `v2.5.0-beta` and `v2.5.0-rc` (GitHub)
and Bambuddy `v1.2.5.7`; see "Device tab temperatures". Unit-tested: the three routes and their
queries, Bambuddy's 422 message, `ctt` in the push, the `set_nozzle_temp` / `set_ctt` parse, bed,
nozzle and chamber requests, both hotends of an H2D with their held targets in `device.extruder`, a
held bed target that leaves the last known status unchanged, the agent overrides never raising.
Checked by the user in OrcaSlicer on a P1S: works. The chamber target and the two-nozzle
`set_nozzle_temp` are unit-tested only (a P1S has neither).

Merge of the move/home branch with the Lamp, speed and temperature work (2026-12-20): moving and
homing now go through the shared `Service._submit_control` / `_control` (its own copy, `_motion` and
`motion_error`, is gone), so their notifications read "could not move X by +10 mm (*printer*): …"
like the other controls. 195 tests. Checked by the user in OrcaSlicer on a P1S.

Device tab stop button (2026-12-20), reported by the user: stopping a print did not work. Read
from the OrcaSlicer sources at `v2.5.0-alpha`, `v2.5.0-beta` and `v2.5.0-rc` (GitHub) and Bambuddy
`v1.2.5.7`; see "Device tab stop button". Unit-tested: the route, the stop button's and the HMS
dialog's message, the 403 without Control Printer, pause and resume still not supported. Not
verified: the GUI in any of the three AppImages (made on macOS, without the AppImages or Xvfb),
the route against a running Bambuddy 1.2.5.7, and a real print being stopped.

Device tab fans (2026-12-22), reported by the user: the fan controls did not work (every click
answered -7010, and the popup showed 0 for every fan). Read from the OrcaSlicer sources at
`v2.5.0-alpha`, `v2.5.0-beta` and `v2.5.0-rc` (GitHub) and Bambuddy `v1.2.5.7`; see "Device tab
fans". Unit-tested: `fan_gear` and the support flags in the push (enclosed, open-frame and unknown
models, offline), both command forms (M106 and `set_fan`) and the bad ones, the `fan-speed` route,
the hold, the 403 without Control Printer. Checked by the user in OrcaSlicer on a P1S: works. The
two-nozzle `set_fan` is unit-tested only (a P1S has one nozzle).
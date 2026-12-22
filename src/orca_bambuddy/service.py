"""Send, status and printer-agent logic, independent of OrcaSlicer.

All network and file I/O runs on threads this module starts: OrcaSlicer audits plugin
calls per URL and path, and denies a first access made off the UI thread, while the
work of a plugin-started thread is not audited (see NOTES.md). The slicer is reached
only through the ``host`` object (orca_adapter.Host), whose methods may be called from
any thread.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import queue
import threading
import time
import urllib.parse
from dataclasses import dataclass, field

from . import bambu_dialect as bd
from . import matching, sliced3mf
from .bambuddy import (
    CLOUDFLARE_FREE_UPLOAD_LIMIT_MB,
    REQUIRED_PERMISSIONS,
    SCOPE_LABELS,
    BambuddyClient,
    BambuddyError,
    Connection,
    normalize_base_url,
    parse_extra_headers,
)
from .camera_relay import CameraRelay

log = logging.getLogger("orca_bambuddy")

DEFAULT_SETTINGS = {
    "base_url": "",
    "api_key": "",
    "cf_access_enabled": False,
    "cf_client_id": "",
    "cf_client_secret": "",
    "extra_headers": "",  # "Name: value" per line, sent with every request (reverse proxies)
    "verify_tls": True,
    "ca_file": "",
    "timeout_s": 15,
    "default_action": "print",  # print | queue | store
    "ask_action": True,  # ask on every Print/Send, with default_action preselected
    "printer_selection": "auto",  # auto: preselect the best match | manual: always choose
    "remember_printer": True,
    "export_folder": "",  # empty: ~/Downloads
    "duplicate_policy": "reuse",  # reuse | keep
    "upload_limit_mb": 0,  # 0: no limit, or 100 when Cloudflare is in front
    "poll_interval_s": 5,
}
SECRET_KEYS = ("api_key", "cf_client_secret", "extra_headers")
ACTIONS = ("print", "queue", "store")

PAGE_TIMEOUT_S = 20  # the page sends a heartbeat every 5 s while visible
TRACK_INTERVAL_S = 10
TRACK_MAX_AGE_S = 24 * 3600
PRINTER_LIST_INTERVAL_S = 60
ANNOUNCE_INTERVAL_S = 30
DEVICE_PUSH_INTERVAL_S = 3
# OrcaSlicer marks a LAN printer disconnected after 30 s without a message
# (DISCONNECT_TIMEOUT), so a status request of the Device tab must not take longer.
DEVICE_STATUS_TIMEOUT_S = 8
# While Bambuddy does not answer, the Device tab keeps the last known status this long,
# then shows the printer offline; the user is told once.
STATUS_STALE_S = 30
CAMERA_FPS = 10  # Bambuddy's default for /camera/stream
NO_THREADS = (
    "The plugin is not allowed to start its background threads. Restart OrcaSlicer, open the "
    "Bambuddy tab and answer Yes to the permission prompt."
)
RESTART_FOR_NETWORK = (
    "OrcaSlicer has not allowed the plugin to connect to {host} yet. Restart OrcaSlicer and "
    "answer Yes when it asks for network access to {host}."
)
# A failed Device tab control is reported once, not for every click that follows it.
CONTROL_REPEAT_S = 30
# OrcaSlicer holds the Lamp switch, the speed button and a temperature target for 5 Device tab
# updates after a change (StatusPanel COMMAND_TIMEOUT), then follows the status. Bambuddy reports
# the new state only after the printer did, so the requested state is reported until then, at
# most this long.
CONTROL_HOLD_S = 10
HOME_WHILE_PAUSED = (
    "Bambuddy: homing is not available while a print is paused. OrcaSlicer would home only X, "
    "but Bambuddy always homes every axis, which could run into the print."
)
CONTROL_PERMISSION = "Create a key with 'Control Printer' in Bambuddy > Settings > API Keys."
PRINT_HOST_DEVICE = (
    "This printer preset has a print host set, so OrcaSlicer connects to that address instead "
    "of a Bambuddy printer. Clear the print host in the printer preset, then select the "
    "printer from the Bambuddy list in the Device tab."
)


def merge_settings(stored: dict | None) -> dict:
    cfg = dict(DEFAULT_SETTINGS)
    cfg.update({k: v for k, v in (stored or {}).items() if k in DEFAULT_SETTINGS})
    if cfg["default_action"] not in ACTIONS:
        cfg["default_action"] = "print"
    return cfg


def public_settings(cfg: dict) -> dict:
    """Settings for a page: secrets are replaced by whether they are set."""
    out = {k: v for k, v in cfg.items() if k not in SECRET_KEYS}
    for k in SECRET_KEYS:
        out["has_" + k] = bool(cfg.get(k))
    # Header names are not secret and tell the user what is saved.
    out["extra_header_names"] = [name for name, _ in parse_extra_headers(cfg.get("extra_headers", ""))[0]]
    return out


def apply_settings_update(cfg: dict, update: dict) -> dict:
    """Merge a page's settings form; an empty secret field keeps the stored secret.

    Raises ValueError with a user-facing reason when the extra headers are malformed.
    """
    if update.get("extra_headers") and not update.get("clear_extra_headers"):
        problems = parse_extra_headers(str(update["extra_headers"]))[1]
        if problems:
            raise ValueError(" ".join(problems))
    new = dict(cfg)
    for k, v in update.items():
        if k not in DEFAULT_SETTINGS:
            continue
        if k in SECRET_KEYS and not v and not update.get("clear_" + k):
            continue
        default = DEFAULT_SETTINGS[k]
        if isinstance(default, bool):
            v = bool(v)
        elif isinstance(default, int):
            try:
                v = int(v)
            except (TypeError, ValueError):
                v = default
        else:
            v = str(v).strip()
        new[k] = v
    for k in SECRET_KEYS:
        if update.get("clear_" + k):
            new[k] = ""
    return merge_settings(new)


def export_folder(cfg: dict) -> str:
    folder = cfg.get("export_folder") or os.path.join(os.path.expanduser("~"), "Downloads")
    return os.path.expanduser(folder)


def orca_temp_root() -> str:
    """OrcaSlicer's temp folder: per_user_temp_dir(wxFileName::GetTempDir(), getuid()).

    Not tempfile.gettempdir(): that probes each candidate by creating a file, which
    OrcaSlicer's audit hook refuses while the plugin loads.
    """
    if os.name == "nt":
        names, fallback = ("TMP", "TEMP", "USERPROFILE"), os.environ.get("WINDIR", "C:\\Windows")
    else:
        names, fallback = ("TMPDIR", "TMP", "TEMP"), "/tmp"
    base = next((os.environ[n] for n in names if os.environ.get(n)), fallback)
    base = base.rstrip("/\\") or base
    return base if os.name == "nt" else os.path.join(base, f"orcaslicer_{os.getuid()}")


def orca_model_temp_dir() -> str:
    """Where OrcaSlicer writes the sliced .3mf it hands to the printer agent (Model::get_backup_path)."""
    return os.path.join(orca_temp_root(), "orcaslicer_model")


def network_origin(url: str) -> str:
    """scheme://host of a Bambuddy URL: the form of OrcaSlicer's host-wide network grant
    (PluginAuditManager::normalize_network_url). Empty when there is no usable URL."""
    parts = urllib.parse.urlsplit(normalize_base_url(url))
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    return f"{parts.scheme.lower()}://{parts.hostname.lower()}"


def dashboard_url(base_url: str) -> str:
    """The one Bambuddy page the plugin opens in the browser."""
    return normalize_base_url(base_url) + "/"


def make_connection(cfg: dict) -> Connection:
    cf = bool(cfg.get("cf_access_enabled"))
    headers, problems = parse_extra_headers(cfg.get("extra_headers", ""))
    for problem in problems:
        log.warning("Ignoring a setting: %s", problem)
    return Connection(
        base_url=cfg.get("base_url", ""),
        api_key=cfg.get("api_key", ""),
        cf_client_id=cfg.get("cf_client_id", "") if cf else "",
        cf_client_secret=cfg.get("cf_client_secret", "") if cf else "",
        verify_tls=bool(cfg.get("verify_tls", True)),
        ca_file=cfg.get("ca_file", ""),
        timeout=float(cfg.get("timeout_s") or 15),
        extra_headers=tuple(headers),
        header_problems=tuple(problems),
    )


def test_connection(client: BambuddyClient) -> dict:
    """Reachability, Cloudflare, API key and its permissions, as a list of findings."""
    lines: list[tuple[str, str]] = [("warn", p) for p in client.conn.header_problems]
    if client.conn.extra_headers:
        names = ", ".join(name for name, _ in client.conn.extra_headers)
        lines.append(("ok", f"Sending extra headers: {names}."))
    try:
        version = client.version()
    except BambuddyError as e:
        return {"ok": False, "lines": lines + [("error", e.message)]}
    via = " through Cloudflare" if client.behind_cloudflare else ""
    lines.append(("ok", f"Reached Bambuddy {version} at {client.base_url}{via}."))
    if client.conn.uses_cloudflare_access:
        lines.append(("ok", "Cloudflare Access accepted the service token."))
    try:
        auth_enabled = bool(client.auth_status().get("auth_enabled"))
    except BambuddyError as e:
        return {"ok": False, "lines": lines + [("error", e.message)]}
    if not client.conn.api_key:
        if auth_enabled:
            return {"ok": False, "lines": lines + [("error", "Bambuddy requires login: enter an API key.")]}
        lines.append(("warn", "No API key set. This server has authentication turned off, so it works without one."))
        return {"ok": True, "lines": lines}
    try:
        me = client.me()
    except BambuddyError as e:
        if e.status == 401:
            msg = "The API key is not valid (unknown, disabled or expired). Create one in Bambuddy > Settings > API Keys."
            return {"ok": False, "lines": lines + [("error", msg)]}
        return {"ok": False, "lines": lines + [("error", e.message)]}
    if not auth_enabled:
        lines.append(("warn", "Authentication is turned off on this server; the key is valid but not enforced."))
    lines.append(("ok", f"API key accepted (owner: {me.get('username', '?')})."))
    have = set(me.get("permissions") or [])
    missing: dict[str, list[str]] = {}
    for perm, (flag, what) in REQUIRED_PERMISSIONS.items():
        if perm not in have:
            missing.setdefault(flag, []).append(what)
    ok = True
    for flag, whats in missing.items():
        level = "error" if flag in ("can_manage_library", "can_read_status") else "warn"
        ok = ok and level != "error"
        lines.append(
            (level, f"The key lacks '{SCOPE_LABELS[flag]}' ({flag}), needed to {', '.join(whats)}. "
             "Create a key with that permission in Bambuddy > Settings > API Keys.")
        )
    if not missing:
        lines.append(("ok", "The key has every permission the plugin needs."))
    try:
        printers = client.printers()
        lines.append(("ok", f"{len(printers)} printer(s) visible."))
    except BambuddyError as e:
        lines.append(("warn", f"Could not list printers: {e.message}"))
    return {"ok": ok, "lines": lines}


def printer_view(printer: dict, status: dict | None) -> dict:
    """The fields the status table shows."""
    s = status or {}
    errors = [
        {"code": e.get("full_code") or e.get("code"), "severity": e.get("severity"), "text": e.get("description")}
        for e in s.get("hms_errors") or []
        if e.get("severity") in (1, 2)
    ]
    return {
        "id": printer["id"],
        "name": printer.get("name"),
        "model": printer.get("model"),
        "location": printer.get("location"),
        "online": bool(s.get("connected")) if s else None,
        "state": s.get("state"),
        "stage": s.get("stg_cur_name"),
        "job": s.get("subtask_name") or s.get("current_print"),
        "progress": s.get("progress"),
        "layer": s.get("layer_num"),
        "layers": s.get("total_layers"),
        "remaining_min": s.get("remaining_time"),
        "errors": errors,
        "awaiting_plate_clear": bool(s.get("awaiting_plate_clear")),
    }


@dataclass
class SendJob:
    """One send: a sliced file, what to do with it, and where."""

    path: str
    action: str  # print | queue | store
    printer_id: int | None = None
    target_model: str | None = None
    label: str = "printer"  # target name for messages
    plate: int | None = None  # None: every plate in the file
    options: dict = field(default_factory=dict)  # Bambuddy queue print options
    remember_key: str | None = None
    remember_target: str | None = None
    name: str | None = None  # file name in Bambuddy; default: the file's own name


@dataclass
class TrackedJob:
    item_id: int
    label: str
    target_label: str
    manual_start: bool
    printer_id: int | None = None
    created: float = field(default_factory=time.time)
    milestones: set = field(default_factory=set)
    reported_errors: set = field(default_factory=set)


class Cancelled(Exception):
    pass


class StateStore:
    """Small JSON file in the plugin's storage folder: remembered printers and uploads."""

    def __init__(self, folder: str | None):
        self.path = os.path.join(folder, "state.json") if folder else None
        self.data = {"remember": {}, "uploads": {}}
        if self.path and os.path.isfile(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    self.data.update(json.load(f))
            except (OSError, ValueError) as e:
                log.warning("Ignoring unreadable %s: %s", self.path, e)

    def save(self) -> None:
        if not self.path:
            return
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("Could not save %s: %s", self.path, e)


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class Service:
    def __init__(self, host, storage_dir: str | None):
        self.host = host
        self.state = StateStore(storage_dir)
        self.cfg = merge_settings({})
        self.client: BambuddyClient | None = None
        self.client_problem = ""  # why there is no client although a URL is set
        # OrcaSlicer 2.5.0-beta audits the plugin's own threads, so they reach only the host
        # granted when the plugin loaded (None: unaudited threads, as in 2.5.0-alpha).
        self.network_grant: str | None = None
        self.server_version = ""
        self._tasks: queue.Queue = queue.Queue()
        self._jobs: queue.Queue = queue.Queue()
        self._device_tasks: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._starting = False
        self._page_seen = 0.0
        self._focus_printer: int | None = None
        self._printers: list[dict] = []
        self._statuses: dict[int, dict] = {}
        self._next_printer_list = 0.0
        self._next_status = 0.0
        self._next_track = 0.0
        self._tracked: dict[int, TrackedJob] = {}
        self._sending = False
        self.agent = AgentState()
        self._relay: CameraRelay | None = None
        self._relay_failed = False
        self._camera_failure_reported = False

    # ---- lifecycle ------------------------------------------------------------

    def ensure_started(self) -> bool:
        """Start the plugin threads: a worker for the Bambuddy tab, job tracking and other
        requests, a runner for sends, and one for OrcaSlicer's device list and Device tab, so
        a slow page refresh cannot hold up the status OrcaSlicer needs every few seconds.
        Call it on the UI thread: OrcaSlicer asks the user once for permission to create
        threads, and off the UI thread the first attempt is refused."""
        if self._thread is not None:
            return True
        # The permission prompt runs a nested event loop, which can deliver another
        # page message and bring us back here; one prompt is enough.
        if self._starting:
            return False
        self._starting = True
        try:
            worker = threading.Thread(target=self._run, name="bambuddy-worker", daemon=True)
            worker.start()
            self._thread = worker
            threading.Thread(target=self._run_jobs, name="bambuddy-send", daemon=True).start()
            threading.Thread(target=self._run_device, name="bambuddy-device", daemon=True).start()
        except (PermissionError, RuntimeError) as e:
            log.warning("Could not start the plugin threads: %s", e)
        finally:
            self._starting = False
        return self._thread is not None

    @property
    def started(self) -> bool:
        return self._thread is not None

    def stop(self) -> None:
        self._stop.set()
        self._tasks.put(None)
        self._jobs.put(None)
        self._device_tasks.put(None)

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def configure(self, cfg: dict) -> None:
        self.cfg = merge_settings(cfg)
        self.client, self.client_problem = None, ""
        if self.cfg["base_url"]:
            client = BambuddyClient(make_connection(self.cfg))
            origin = network_origin(client.base_url)
            if self.network_grant is not None and origin != self.network_grant:
                host = urllib.parse.urlsplit(client.base_url).netloc or client.base_url
                self.client_problem = RESTART_FOR_NETWORK.format(host=host)
            else:
                self.client = client
        self._next_printer_list = 0.0
        self.agent.next_announce = 0.0
        self._save_permission_targets()

    def _save_permission_targets(self) -> None:
        """Keep what the plugin asks OrcaSlicer for at load time in state.json: the
        capability settings cannot be read while the plugin loads."""
        targets = {"base_url": normalize_base_url(self.cfg["base_url"]), "export_folder": export_folder(self.cfg)}
        if self.state.data.get("permission_targets") != targets:
            self.state.data["permission_targets"] = targets
            self.state.save()

    def _no_client(self, unconfigured: str) -> str:
        return self.client_problem or unconfigured

    def submit(self, fn, *args) -> None:
        self._tasks.put((fn, args))

    def submit_device(self, fn, *args) -> None:
        """Run on the device thread (connect and replies to OrcaSlicer's device layer)."""
        self._device_tasks.put((fn, args))

    # ---- worker ---------------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                task = self._tasks.get(timeout=1.0)
            except queue.Empty:
                task = None
            if self._stop.is_set():
                break
            if task:
                fn, args = task
                self._safely(fn, *args)
            now = time.monotonic()
            if self.page_active and now >= self._next_status:
                self._next_status = now + max(2, int(self.cfg["poll_interval_s"]))
                self._safely(self.refresh_status)
            if self._tracked and now >= self._next_track:
                self._next_track = now + TRACK_INTERVAL_S
                self._safely(self.poll_tracked)

    def _run_device(self) -> None:
        while not self._stop.is_set():
            try:
                task = self._device_tasks.get(timeout=0.5)
            except queue.Empty:
                task = None
            if self._stop.is_set():
                break
            if task:
                fn, args = task
                self._safely(fn, *args)
            now = time.monotonic()
            if self.agent.live and now >= self.agent.next_announce:
                self.agent.next_announce = now + ANNOUNCE_INTERVAL_S
                self._safely(self.agent_announce)
            if self.agent.connected and now >= self.agent.next_push:
                self.agent.next_push = now + DEVICE_PUSH_INTERVAL_S
                self._safely(self.agent_push_status)

    def _run_jobs(self) -> None:
        while not self._stop.is_set():
            job = self._jobs.get()
            if job is None:
                break
            self._safely(job)

    def run_job(self, fn) -> bool:
        """Run a send on the send thread. False when the threads could not be started."""
        if not self.started:
            return False
        self._jobs.put(fn)
        return True

    def _safely(self, fn, *args) -> None:
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - keep the worker alive, the traceback goes to the python log
            log.exception("Bambuddy plugin task %s failed", getattr(fn, "__name__", fn))

    # ---- page ----------------------------------------------------------------

    @property
    def page_active(self) -> bool:
        return time.monotonic() - self._page_seen < PAGE_TIMEOUT_S

    def page_heartbeat(self, visible: bool) -> None:
        self._page_seen = time.monotonic() if visible else 0.0
        if visible:
            self._next_status = min(self._next_status, time.monotonic())

    def page_snapshot(self) -> dict:
        return {
            "type": "init",
            "settings": public_settings(self.cfg),
            "export_folder": export_folder(self.cfg),
            "focus": self._focus_printer,
            "jobs": [self._job_view(j) for j in self._tracked.values()],
        }

    def run_test(self) -> None:
        if not self.client:
            self.host.post_page({"type": "test", "ok": False, "lines": [("error", self._no_client("Enter the Bambuddy URL first."))]})
            return
        self.host.post_page({"type": "test", **test_connection(self.client)})

    def _fetch_printers(self, client: BambuddyClient, force: bool = False) -> list[dict]:
        now = time.monotonic()
        if force or now >= self._next_printer_list or not self._printers:
            self._printers = client.printers()
            self._next_printer_list = now + PRINTER_LIST_INTERVAL_S
        return self._printers

    def _fetch_statuses(self, client: BambuddyClient, printers: list[dict]) -> dict[int, dict]:
        statuses = {}
        for p in printers:
            try:
                statuses[p["id"]] = client.printer_status(p["id"])
            except BambuddyError as e:
                if e.kind in ("unreachable", "timeout", "cloudflare", "auth", "tls", "blocked"):
                    raise
                statuses[p["id"]] = {}
        self._statuses = statuses
        return statuses

    def refresh_status(self, force_list: bool = False) -> None:
        client = self.client
        if client is None:
            self.host.post_page({"type": "printers", "printers": [], "error": self._no_client("Bambuddy URL not set.")})
            return
        try:
            printers = self._fetch_printers(client, force_list)
            statuses = self._fetch_statuses(client, printers)
        except BambuddyError as e:
            self.host.post_page({"type": "printers", "printers": [], "error": e.message})
            return
        views = [printer_view(p, statuses.get(p["id"])) for p in printers]
        self.host.post_page({"type": "printers", "printers": views, "focus": self._focus_printer, "error": None})

    def snapshot(self, printer_id: int) -> None:
        client = self.client
        if client is None:
            return
        try:
            jpeg = client.camera_snapshot(printer_id)
            data = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
            self.host.post_page({"type": "snapshot", "printer_id": printer_id, "data": data, "error": None})
        except BambuddyError as e:
            self.host.post_page({"type": "snapshot", "printer_id": printer_id, "data": None, "error": e.message})

    def focus(self, printer_id: int | None) -> None:
        self._focus_printer = printer_id

    def open_bambuddy(self) -> None:
        """Open the Bambuddy dashboard in the browser. Call it on the UI thread.

        Always the same URL: on 2.5.0-beta OrcaSlicer asks once per distinct command line,
        so one link means one prompt, remembered after Yes. On an audited plugin thread the
        first launch would be refused instead of asked.
        """
        client = self.client
        if client is None:
            return
        url = dashboard_url(client.base_url)
        if self.network_grant is None:
            self.submit(self.host.open_url, url)
        else:
            self.host.open_url(url)

    # ---- manual send from the page (works without printer agents) -------------

    def list_exports(self) -> None:
        folder = export_folder(self.cfg)
        files = [p for p, _ in sliced3mf.recent_exports(folder)]
        self.host.post_page({"type": "exports", "folder": folder, "files": files})

    def describe_file(self, path: str, context: dict) -> None:
        """File details plus the ranked printer list for the page's send form."""
        try:
            info = sliced3mf.inspect(path)
        except sliced3mf.NotASlicedFile as e:
            self.host.post_page({"type": "file", "path": path, "error": str(e)})
            return
        problem = sliced3mf.filename_problem(info.filename)
        self.host.post_page(
            {"type": "file", "path": path, "file": info.summary(), "error": problem and problem + " Rename the file and export it again."}
        )
        client = self.client
        if client is None:
            self.host.post_page({"type": "targets", "targets": [], "error": self._no_client("Set the Bambuddy URL and API key first.")})
            return
        try:
            printers = self._fetch_printers(client, force=True)
            statuses = self._fetch_statuses(client, printers)
        except BambuddyError as e:
            self.host.post_page({"type": "targets", "targets": [], "error": e.message})
            return
        key = info.printer_preset or context.get("printer_preset")
        remembered = self.state.data["remember"].get(key) if key and self.cfg["remember_printer"] else None
        m = matching.choose(printers, statuses, info.sliced_model, remembered=remembered, host_hint=context.get("print_host"))
        selected = m.selected if self.cfg["printer_selection"] == "auto" else None
        self.host.post_page(
            {
                "type": "targets",
                "targets": [t.as_dict() for t in m.targets],
                "selected": selected,
                "reason": m.reason if selected else "Choose a printer.",
                "sliced_model": info.sliced_model,
                "default_action": self.cfg["default_action"],
                "error": None,
            }
        )

    def page_check(self, path: str, target: dict | None, action: str | None) -> None:
        """Warn or block in the send form as soon as an obvious mismatch is chosen."""
        try:
            info = sliced3mf.inspect(path)
        except sliced3mf.NotASlicedFile:
            return
        fields = matching.Target.__dataclass_fields__
        t = matching.Target(**{k: target.get(k) for k in fields if k in target}) if target else None
        verdict = matching.check_target(info.sliced_model, t, action or "print")
        level, message = verdict if verdict else ("", "")
        self.host.post_page({"type": "check", "level": level, "message": message})

    def page_send(self, request: dict, context: dict) -> None:
        """The page's Send button. Runs the send on its own thread."""
        target = request.get("target") or {}
        action = request.get("action")
        if action not in ACTIONS:
            self.host.post_page({"type": "send_result", "ok": False, "message": "Choose what to do with the file."})
            return
        if action != "store" and not (target.get("printer_id") or target.get("target_model")):
            self.host.post_page({"type": "send_result", "ok": False, "message": "Choose a printer."})
            return
        if self._sending:
            self.host.post_page({"type": "send_result", "ok": False, "message": "A send is already running."})
            return
        plate = request.get("plate")
        job = SendJob(
            path=request.get("path", ""),
            action=action,
            printer_id=target.get("printer_id"),
            target_model=target.get("target_model"),
            label=target.get("label") or "printer",
            plate=None if plate in (None, "", "all") else int(plate),
            remember_key=request.get("remember_key") or context.get("printer_preset"),
            remember_target=target.get("id"),
        )
        self._sending = True

        def run():
            try:
                result = self.send(job, lambda pct, text: self.host.post_page({"type": "progress", "pct": pct, "text": text}))
            finally:
                self._sending = False
            self.host.post_page({"type": "send_result", **result})

        if not self.run_job(run):
            self._sending = False
            self.host.post_page({"type": "send_result", "ok": False, "message": NO_THREADS})

    # ---- the send itself ------------------------------------------------------

    def send(self, job: SendJob, progress, cancelled=lambda: False) -> dict:
        """Upload, then queue or start. Blocking; returns {"ok", "message", "url", ...} and
        notifies the user either way."""
        try:
            result = self._send(job, progress, cancelled)
        except Cancelled:
            return {"ok": False, "message": "Cancelled.", "cancelled": True}
        except BambuddyError as e:
            result = {"ok": False, "message": e.message, "kind": e.kind}
        except sliced3mf.NotASlicedFile as e:
            result = {"ok": False, "message": str(e), "kind": "bad_file"}
        except Exception as e:  # noqa: BLE001
            log.exception("Send failed")
            result = {"ok": False, "message": f"Unexpected error: {e}", "kind": "bug"}
        if result["ok"]:
            self.host.notify("success", result["message"], "Open in Bambuddy", self.open_bambuddy)
        else:
            self.host.notify("error", "Bambuddy: " + result["message"])
        return result

    def _send(self, job: SendJob, progress, cancelled) -> dict:
        client = self.client
        if client is None:
            raise BambuddyError("bad_url", self._no_client("Set the Bambuddy URL and API key in the Bambuddy tab first."))
        info = sliced3mf.inspect(job.path)
        name = job.name or info.filename
        problem = sliced3mf.filename_problem(name)
        if problem:
            raise BambuddyError("bad_request", problem)
        if job.action != "store":
            self._check_target(client, job, info)
        limit = int(self.cfg["upload_limit_mb"]) or (CLOUDFLARE_FREE_UPLOAD_LIMIT_MB if client.behind_cloudflare else 0)
        if limit and info.size > limit * 1024 * 1024:
            raise BambuddyError(
                "too_large",
                f"{name} is {info.size / 1048576:.0f} MB; the upload limit is {limit} MB (Cloudflare's free "
                "plan). Reduce the file size, or raise 'Upload limit' if your Cloudflare plan allows more.",
            )

        file_id, how = self._upload(client, info.path, name, progress, cancelled)
        if job.action == "store":
            return {"ok": True, "message": f"{name} {how} the Bambuddy library.", "url": client.web_url("/files"), "file_id": file_id}

        plates = [p.index for p in info.plates] if job.plate is None else [job.plate]
        manual = job.action == "queue"
        progress(100, "Adding to the Bambuddy queue")
        items = []
        for plate_id in plates:
            item = client.add_to_queue(
                file_id,
                printer_id=job.printer_id,
                target_model=job.target_model,
                manual_start=manual,
                plate_id=plate_id,
                options=job.options,
            )
            items.append(item)
            label = name if len(plates) == 1 else f"{name} (plate {plate_id})"
            self._tracked[item["id"]] = TrackedJob(item["id"], label, job.label, manual, item.get("printer_id") or job.printer_id)
        if job.remember_key and job.remember_target and self.cfg["remember_printer"]:
            self.state.data["remember"][job.remember_key] = job.remember_target
            self.state.save()
        if job.printer_id:
            self._focus_printer = job.printer_id
            self.host.post_page({"type": "focus", "printer_id": job.printer_id})
        self._next_track = 0.0
        what = f"{len(items)} plates of {name}" if len(items) > 1 else name
        if manual:
            msg = f"{what} added to the Bambuddy queue for {job.label}; start it in Bambuddy when ready."
        else:
            msg = f"{what} sent to {job.label} via Bambuddy; it starts as soon as the printer is free."
        return {"ok": True, "message": msg, "url": client.web_url("/queue"), "queue_ids": [i["id"] for i in items]}

    def _check_target(self, client: BambuddyClient, job: SendJob, info: sliced3mf.SlicedFile) -> None:
        if job.printer_id is None:
            return
        printer = next((p for p in self._fetch_printers(client) if p["id"] == job.printer_id), None)
        if printer is None:
            printer = next((p for p in self._fetch_printers(client, force=True) if p["id"] == job.printer_id), None)
        if printer is None:
            raise BambuddyError("not_found", f"{job.label} no longer exists in Bambuddy.")
        if matching.models_compatible(info.sliced_model, printer.get("model")) is False:
            raise BambuddyError(
                "bad_request",
                f"This plate was sliced for {info.sliced_model}, but {printer.get('name')} is a "
                f"{printer.get('model')}. Select the matching printer preset and slice again.",
            )

    def _upload(self, client: BambuddyClient, path: str, name: str, progress, cancelled) -> tuple[int, str]:
        """Upload unless the identical file is already in the library. Returns (id, verb)."""
        reuse = self.cfg["duplicate_policy"] == "reuse"
        digest = sha256_of(path)
        uploads = self.state.data["uploads"]
        if reuse and digest in uploads:
            try:
                existing = client.library_file(uploads[digest])
                if existing.get("file_hash") == digest and not existing.get("deleted_at"):
                    progress(100, "Identical file already in the Bambuddy library")
                    return existing["id"], "was already in"
            except BambuddyError as e:
                if e.kind != "not_found":
                    raise
            uploads.pop(digest, None)

        last = [0.0]

        def on_chunk(sent: int, total: int) -> None:
            if cancelled():
                raise Cancelled()
            now = time.monotonic()
            if now - last[0] >= 0.25 or sent == total:
                last[0] = now
                progress(int(sent * 100 / total) if total else 100, f"{sent / 1048576:.1f} of {total / 1048576:.1f} MB")

        resp = client.upload_library_file(path, name, progress=on_chunk)
        file_id, verb = resp["id"], "was uploaded to"
        dup = resp.get("duplicate_of")
        if dup and reuse:
            # Bambuddy keeps both copies and reports the older one; keep the older one.
            try:
                client.delete_library_file(file_id)
                file_id, verb = dup, "was already in"
            except BambuddyError as e:
                log.warning("Could not remove duplicate upload %s: %s", file_id, e.message)
        uploads[digest] = file_id
        self.state.save()
        return file_id, verb

    # ---- milestones ----------------------------------------------------------

    def _job_view(self, job: TrackedJob) -> dict:
        return {"id": job.item_id, "label": job.label, "target": job.target_label, "milestones": sorted(job.milestones)}

    def _milestone(self, job: TrackedJob, name: str, level: str, text: str) -> None:
        if name in job.milestones:
            return
        job.milestones.add(name)
        linked = self.client is not None
        self.host.notify(level, text, "Open in Bambuddy" if linked else "", self.open_bambuddy if linked else None)
        self.host.post_page({"type": "job", "job": self._job_view(job)})

    def poll_tracked(self) -> None:
        client = self.client
        if client is None:
            return
        for item_id, job in list(self._tracked.items()):
            if time.time() - job.created > TRACK_MAX_AGE_S:
                self._tracked.pop(item_id, None)
                continue
            try:
                item = client.queue_item(item_id)
            except BambuddyError as e:
                if e.kind == "not_found":
                    self._milestone(job, "removed", "warning", f"{job.label} was removed from the Bambuddy queue.")
                    self._tracked.pop(item_id, None)
                continue
            if self._update_job(client, job, item):
                self._tracked.pop(item_id, None)

    def _update_job(self, client: BambuddyClient, job: TrackedJob, item: dict) -> bool:
        """Advance one job's milestones. True when there is nothing left to watch."""
        status = item.get("status")
        job.printer_id = item.get("printer_id") or job.printer_id
        if status == "pending":
            if job.manual_start:
                self._milestone(job, "staged", "info", f"{job.label} is waiting in the Bambuddy queue for a manual start.")
            else:
                self._milestone(job, "queued", "info", f"{job.label} is queued in Bambuddy for {job.target_label}.")
            return False
        if status in ("failed", "cancelled", "skipped"):
            reason = item.get("error_message") or status
            self._milestone(job, "error", "error", f"{job.label} did not print: {reason}")
            return True
        if status not in ("printing", "completed"):
            return False
        self._milestone(job, "started", "info", f"{job.label} started printing on {job.target_label}.")
        if status == "completed":
            self._milestone(job, "first_layer", "success", f"{job.label} finished.")
            return True
        if job.printer_id is None:
            return False
        try:
            st = client.printer_status(job.printer_id)
        except BambuddyError:
            return False
        for err in st.get("hms_errors") or []:
            code = err.get("full_code") or err.get("code")
            if err.get("severity") in (1, 2) and code not in job.reported_errors:
                job.reported_errors.add(code)
                self.host.notify("error", f"{job.label}: the printer reports an error: {err.get('description') or 'HMS ' + str(code)}")
        if st.get("state") == "FAILED":
            self._milestone(job, "error", "error", f"{job.label} failed on the printer.")
            return True
        if (st.get("layer_num") or 0) >= 2:
            self._milestone(job, "first_layer", "success", f"{job.label}: first layer finished.")
            return True
        return False

    # ---- printer agent ----------------------------------------------------------

    def agent_announce(self) -> None:
        """Report every active Bambuddy printer to OrcaSlicer's device list."""
        client, fn = self.client, self.agent.callbacks.get("ssdp")
        if client is None or fn is None:
            return
        try:
            printers = self._fetch_printers(client, force=True)
        except BambuddyError as e:
            log.warning("Bambuddy printer discovery failed: %s", e.message)
            return
        host = urllib.parse.urlsplit(client.base_url).netloc
        for p in printers:
            if p.get("is_active", True):
                fn(bd.ssdp_record(p, host))

    def _connect_failed(self, dev: str, reason: str) -> None:
        self.agent.emit("local_connect", 1, dev, reason)
        self.host.notify("error", "Bambuddy: " + reason)

    def agent_connect(self, dev: str, access_code: str) -> None:
        """connect_printer(): report the version, a first status, then 'connected'."""
        client = self.client
        if not dev.startswith(bd.DEV_ID_PREFIX):
            # OrcaSlicer made this device from the preset's print host (GUI_App::select_machine).
            self._connect_failed(dev, PRINT_HOST_DEVICE)
            return
        if client is None:
            self._connect_failed(dev, self._no_client("Bambuddy URL not set. Enter it in the Bambuddy tab."))
            return
        try:
            printer = self.printer_for_dev(dev)
            self.server_version = self.server_version or client.version()
        except BambuddyError as e:
            self._connect_failed(dev, e.message)
            return
        if printer is None:
            self._connect_failed(dev, "Bambuddy no longer has this printer (or it is turned off in Bambuddy).")
            return
        self.agent.failing_since, self.agent.failure_reported = None, False
        self.agent.access_code = access_code
        self.agent.emit("local_message", dev, bd.version_info(self.server_version))
        self.agent_push_status()
        self.agent.emit("local_connect", 0, dev, "0")
        self.agent.emit("printer_connected", dev)

    def agent_push_status(self) -> None:
        """A status for the Device tab. OrcaSlicer shows "Connecting..." until the first one
        arrives and drops the printer 30 s after the last, so one goes out even when Bambuddy
        does not answer: the last known status, and after STATUS_STALE_S an offline one."""
        dev = self.agent.connected
        client = self.client
        printer = bd.find_printer(self._printers, dev or "")
        if not dev or client is None or printer is None:
            return
        a = self.agent
        try:
            status = client.printer_status(printer["id"], timeout=min(client.conn.timeout, DEVICE_STATUS_TIMEOUT_S))
        except BambuddyError as e:
            status = self._status_failed(dev, printer, e)
        else:
            if a.failing_since is not None:
                log.info("Status of %s is back", dev)
                if a.failure_reported:
                    self.host.notify("info", f"Bambuddy: the status of {printer.get('name') or dev} is back.")
            a.failing_since, a.failure_reported = None, False
            a.last_status[dev] = status
        # Sticky: an offline status must not turn a two-hotend printer into a one-hotend one.
        a.dual[dev] = a.dual.get(dev, False) or bd.is_dual(printer, status)
        a.sequence += 1
        status = self._with_requested(dev, status)
        a.emit("local_message", dev, bd.push_status(status, a.sequence, a.dual[dev], printer.get("model")))

    def _status_failed(self, dev: str, printer: dict, e: BambuddyError) -> dict:
        a = self.agent
        now = time.monotonic()
        if a.failing_since is None:
            a.failing_since = now
            log.warning("Status of %s failed: %s", dev, e.message)
        if now - a.failing_since < STATUS_STALE_S and dev in a.last_status:
            return a.last_status[dev]
        if not a.failure_reported:
            a.failure_reported = True
            name = printer.get("name") or dev
            self.host.notify("warning", f"Bambuddy: no status of {name} for {STATUS_STALE_S} s: {e.message}")
        return {"connected": False}

    def agent_command(self, dev: str, json_str: str) -> int:
        """send_message*(): answer the queries the device layer needs, the stop button, the
        Lamp switch, the speed level, the fans, and the nozzle (two-nozzle printers) and chamber
        targets."""
        section, command = bd.command_of(json_str)
        if section == "info" and command == "get_version":
            self.submit_device(lambda: self.agent.emit("local_message", dev, bd.version_info(self.server_version or "?")))
            return bd.OK
        if section == "system" and command == "get_access_code":
            self.submit_device(lambda: self.agent.emit("local_message", dev, bd.access_code_reply(self.agent.access_code)))
            return bd.OK
        if section == "pushing" or (section == "print" and command in ("push_status", "pushall")):
            self.agent.next_push = 0.0
            return bd.OK
        if section == "print" and command == "stop":
            return self.agent_stop(dev)
        if section == "system" and command == "ledctrl":
            return self.agent_light(dev, *bd.led_control(json_str))
        if section == "print" and command == "print_speed":
            return self.agent_speed(dev, bd.print_speed_level(json_str))
        if section == "print" and command in ("set_nozzle_temp", "set_ctt"):
            parsed = bd.temperature_command(json_str)
            return self.agent_temperature(dev, *parsed) if parsed else bd.ERR_NOT_SUPPORTED
        if section == "print" and command in ("set_fan", "gcode_line"):
            # Other G-code than the fan popup's M106 stays unsupported: Bambuddy has no route for it.
            parsed = bd.fan_command(json_str)
            return self.agent_fan(dev, *parsed) if parsed else bd.ERR_NOT_SUPPORTED
        # Pause/resume, AMS and camera commands are phase 2. The Device tab's moves,
        # homing, and bed and one-nozzle targets arrive as agent methods (orca_adapter).
        return bd.ERR_NOT_SUPPORTED

    # ---- Device tab controls ----------------------------------------------------

    def agent_stop(self, dev: str) -> int:
        """print.stop, on the UI thread: the stop button after OrcaSlicer's "Are you sure you want
        to stop this print?" (StatusPanel on_subtask_abort, MachineObject::command_task_abort),
        and the Stop of an HMS error dialog (command_hms_stop), which adds err/job_id."""

        def call(client: BambuddyClient, printer_id: int) -> None:
            client.stop_print(printer_id)
            self.agent.next_push = 0.0  # show the new state as soon as Bambuddy has it

        return self._submit_control(dev, "stop the print", call)

    def agent_light(self, dev: str, node: str, mode: str) -> int:
        """The Lamp switch, on the UI thread: ledctrl for chamber_light, then chamber_light2.
        Bambuddy's chamber-light route switches both, so the second needs no request."""
        if node == "chamber_light2" and mode in ("on", "off"):
            return bd.OK
        if node != "chamber_light" or mode not in ("on", "off"):
            return bd.ERR_NOT_SUPPORTED  # other lights and effects (flashing)
        on = mode == "on"

        def call(client: BambuddyClient, printer_id: int) -> None:
            client.set_chamber_light(printer_id, on)
            self._hold_requested(dev, "chamber_light", on)

        return self._submit_control(dev, f"turn the light {mode}", call)

    def agent_speed(self, dev: str, level: int) -> int:
        """The speed popup, on the UI thread (StatusPanel on_switch_speed). OrcaSlicer lets the
        user pick a level only while printing; Bambuddy sends any level to the printer."""
        if level not in bd.SPEED_MAGNITUDES:
            return bd.ERR_NOT_SUPPORTED

        def call(client: BambuddyClient, printer_id: int) -> None:
            client.set_print_speed(printer_id, level)
            self._hold_requested(dev, "speed_level", level)

        return self._submit_control(dev, f"set the speed to {bd.SPEED_MAGNITUDES[level]} %", call)

    def agent_fan(self, dev: str, fan: int, speed: int) -> int:
        """The fan popup, on the UI thread (FanControlNew::command_control_fan): fan 1 part
        cooling, 2 auxiliary, 3 chamber, at 0-100 %. OrcaSlicer asks first while printing."""
        if fan not in bd.FANS or not 0 <= speed <= 100:
            return bd.ERR_NOT_SUPPORTED
        name, key, label = bd.FANS[fan]

        def call(client: BambuddyClient, printer_id: int) -> None:
            client.set_fan_speed(printer_id, name, speed)
            # The printer reports fans in 15 steps, so Bambuddy's percentage seldom equals the
            # one set and the hold usually runs its full CONTROL_HOLD_S; the popup shows the
            # same level either way (ten steps, FanControlPopupNew::update_fan_data).
            self._hold_requested(dev, key, speed)

        return self._submit_control(dev, f"set the {label} to {speed} %", call)

    def agent_move(self, dev: str, axis: str, distance: float) -> int:
        """command_axis_control(), on the UI thread: move X or Y, or change the nozzle-bed gap
        (Z), by a relative G-code distance in mm."""
        if axis not in bd.MOVE_AXES:
            return bd.ERR_NOT_SUPPORTED  # "E": the extruder buttons
        if not distance:
            return bd.OK
        what = f"move {axis} by {distance:+g} mm"
        if axis == "Z":
            return self._submit_control(dev, what, lambda client, pid: client.bed_jog(pid, distance))
        return self._submit_control(dev, what, lambda client, pid: client.xy_jog(pid, **{axis.lower(): distance}))

    def agent_home(self, dev: str, printing: bool) -> int:
        """command_go_home(), on the UI thread. OrcaSlicer enables homing while idle or paused
        (StatusPanel show_printing_status) and homes only X while paused (G28 X), but
        Bambuddy's home-axes always runs the full G28, so a paused print is refused."""
        if printing:
            self.host.notify("warning", HOME_WHILE_PAUSED)
            return bd.ERR_FAILED
        return self._submit_control(dev, "home the axes", lambda client, pid: client.home_axes(pid))

    def _submit_control(self, dev: str, what: str, call) -> int:
        """Run ``call(client, printer_id)`` on the device thread, never on the UI thread, in
        click order. OrcaSlicer shows nothing for these commands, so the answer is 0 and a
        failure becomes a notification."""
        if not self.started:
            self.host.notify("error", "Bambuddy: " + NO_THREADS)
            return bd.ERR_FAILED
        self.submit_device(self._control, dev, what, call)
        return bd.OK

    def _control(self, dev: str, what: str, call) -> None:
        client = self.client
        try:
            if client is None:
                raise BambuddyError("bad_url", self._no_client("Bambuddy URL not set. Enter it in the Bambuddy tab."))
            printer = self.printer_for_dev(dev)
            if printer is None:
                raise BambuddyError("not_found", "Bambuddy no longer has this printer (or it is turned off in Bambuddy).")
            call(client, printer["id"])
        except BambuddyError as e:
            reason = e.message
            if e.kind == "permission":
                reason += " " + CONTROL_PERMISSION
            log.warning("Could not %s (%s): %s", what, dev, reason)
            a, now = self.agent, time.monotonic()
            if a.control_error is None or a.control_error[0] != reason or now - a.control_error[1] > CONTROL_REPEAT_S:
                self.host.notify("error", f"Bambuddy: could not {what} ({self.printer_name(dev)}): {reason}")
            a.control_error = (reason, now)
            return
        log.info("%s (%s)", what.capitalize(), dev)
        self.agent.control_error = None

    def agent_temperature(self, dev: str, heater: str, target: int, nozzle: int = 0) -> int:
        """A target typed into the Device tab: bed, nozzle (0 right or only, 1 left) or chamber.
        Bambuddy checks the range and answers 400 for a chamber without heater."""
        if heater not in ("bed", "nozzle", "chamber") or isinstance(target, bool) or not isinstance(target, int):
            return bd.ERR_NOT_SUPPORTED
        if target < 0 or nozzle not in (0, 1):
            return bd.ERR_NOT_SUPPORTED
        # Bambuddy's status names the right hotend of a two-nozzle printer nozzle_2 (bambu_dialect._extruder).
        key = {"bed": "bed_target", "chamber": "chamber_target"}.get(heater) or (
            "nozzle_2_target" if nozzle == 0 and self.agent.dual.get(dev) else "nozzle_target"
        )
        name = heater if heater != "nozzle" or not self.agent.dual.get(dev) else ("right", "left")[nozzle] + " nozzle"

        def call(client: BambuddyClient, printer_id: int) -> None:
            client.set_temperature(printer_id, heater, target, nozzle)
            self._hold_requested(dev, ("temperatures", key), target)

        return self._submit_control(dev, f"set the {name} to {target} °C", call)

    def _hold_requested(self, dev: str, key, value) -> None:
        """Report the status field ``key`` (a name, or a path such as ("temperatures",
        "bed_target")) as ``value`` until Bambuddy does, and push at once."""
        self.agent.requested.setdefault(dev, {})[key] = (value, time.monotonic() + CONTROL_HOLD_S)
        self.agent.next_push = 0.0

    def _with_requested(self, dev: str, status: dict) -> dict:
        """The status with each control as last set, until Bambuddy reports it so or the hold
        ends. Only a connected status: an offline one must stay offline."""
        held = self.agent.requested.get(dev)
        if not held or not status.get("connected"):
            return status
        now, out = time.monotonic(), dict(status)
        for key, (value, until) in list(held.items()):
            path = key if isinstance(key, tuple) else (key,)
            parent = status
            for name in path[:-1]:
                parent = parent.get(name) if isinstance(parent, dict) else None
            if (isinstance(parent, dict) and parent.get(path[-1]) == value) or now > until:
                del held[key]
                continue
            node = out
            for name in path[:-1]:  # copy each level: the status is also the last known one
                node[name] = dict(node.get(name) or {})
                node = node[name]
            node[path[-1]] = value
        if not held:
            del self.agent.requested[dev]
        return out

    # ---- Device tab camera ------------------------------------------------------

    def camera_url(self) -> str:
        """The camera URL of the connected printer, "" for none. OrcaSlicer reads it on the UI
        thread at every Device tab update, so it comes from memory; it stays the same for a
        printer, because a changed URL stops a playing stream (MediaPlayCtrl::SetMachineObject).
        Empty until the relay is listening, which is the next update after the first call."""
        printer = bd.find_printer(self._printers, self.agent.connected or "")
        if printer is None or self.client is None or not self._start_relay() or not self._relay.ready:
            return ""
        return self._relay.url(printer["id"])

    def _start_relay(self) -> bool:
        """Start the camera relay's thread, on the first camera_url() call."""
        if self._relay is not None:
            return True
        if self._relay_failed or not self.started or self.stopped:
            return False
        # Also keeps the permission prompt's nested event loop from starting a second one.
        self._relay_failed = True
        relay = CameraRelay(self.open_camera_stream, self._stop, self._camera_failed, self._camera_opened)
        try:
            threading.Thread(target=self._run_relay, args=(relay,), name="bambuddy-camera", daemon=True).start()
        except (PermissionError, RuntimeError) as e:
            log.warning("The camera relay could not start: %s", e)
            return False
        self._relay, self._relay_failed = relay, False
        return True

    def _run_relay(self, relay: CameraRelay) -> None:
        # The socket is made here, not on the UI thread: OrcaSlicer 2.5.0-alpha audits only the
        # UI thread and would ask about it there, with no target to show; 2.5.0-beta and
        # later allow it on this thread through the load-time grant of 127.0.0.1.
        try:
            relay.bind()
        except OSError as e:  # PermissionError: OrcaSlicer's audit
            log.warning("The camera relay could not start: %s", e)
            return
        relay.serve()

    def open_camera_stream(self, printer_id: int):
        """The relay's upstream, on a relay thread."""
        client = self.client
        if client is None:
            raise BambuddyError("bad_url", self._no_client("Bambuddy URL not set."))
        return client.open_camera_stream(printer_id, CAMERA_FPS)

    def _camera_failed(self, reason: str) -> None:
        # OrcaSlicer retries a failed stream by itself; one notification per failure streak.
        log.warning("Camera stream failed: %s", reason)
        if not self._camera_failure_reported:
            self._camera_failure_reported = True
            self.host.notify("warning", f"Bambuddy camera: {reason}")

    def _camera_opened(self) -> None:
        self._camera_failure_reported = False

    def printer_for_dev(self, dev: str) -> dict | None:
        """The Bambuddy printer of a device id, fetching the list if needed. Raises
        BambuddyError when the list cannot be fetched."""
        printer = bd.find_printer(self._printers, dev)
        if printer is None and self.client is not None:
            printer = bd.find_printer(self._fetch_printers(self.client, force=True), dev)
        return printer

    def printer_name(self, dev: str) -> str:
        printer = bd.find_printer(self._printers, dev)
        return (printer or {}).get("name") or dev

    def agent_job(self, kind: str, params, update, cancelled, choose) -> int:
        """start_local_print / start_send_gcode_to_sdcard on OrcaSlicer's job thread.

        ``kind`` is "print" (Print button) or "send" (Send button). ``choose(default)`` asks
        the user for the action when the settings say so and returns None on cancel. The
        upload itself runs on a plugin thread; this thread relays its progress.
        """
        dev = getattr(params, "dev_id", "")
        printer = bd.find_printer(self._printers, dev)
        if printer is None:
            self.host.notify("error", "Bambuddy: the selected printer is not known to Bambuddy (any more).")
            return bd.ERR_FAILED
        pid = printer["id"]
        default = self.cfg["default_action"]
        if kind == "send" and default == "print":
            default = "queue"  # the Send button never starts a print on its own
        action = choose(default) if self.cfg["ask_action"] else default
        if action is None:
            return bd.ERR_CANCELED
        name = printer.get("name") or dev
        plate = int(getattr(params, "plate_index", 0) or 0)
        job = SendJob(
            path=params.filename,
            action=action,
            printer_id=pid,
            label=name,
            plate=plate if plate > 0 else None,
            options=bd.queue_options(params) if kind == "print" else {},
            name=job_name_from_params(params, self.agent.job_titles.pop(dev, None)),
        )

        events: queue.Queue = queue.Queue()
        abort = threading.Event()
        result: dict = {}

        def worker():
            result.update(self.send(job, lambda pct, text: events.put((pct, text)), abort.is_set))
            events.put(None)

        update(bd.STAGE_CREATE, 0, "Preparing")
        if not self.run_job(worker):
            update(bd.STAGE_ERROR, bd.ERR_UPLOAD_FAILED, NO_THREADS)
            self.host.notify("error", "Bambuddy: " + NO_THREADS)
            return bd.ERR_FAILED
        while True:
            try:
                ev = events.get(timeout=0.2)
            except queue.Empty:
                if cancelled():
                    abort.set()
                continue
            if ev is None:
                break
            update(bd.STAGE_UPLOAD, ev[0], ev[1])
        if result.get("cancelled"):
            return bd.ERR_CANCELED
        if not result.get("ok"):
            update(bd.STAGE_ERROR, bd.ERR_UPLOAD_FAILED, result.get("message", ""))
            return bd.ERR_UPLOAD_FAILED if kind == "print" else bd.ERR_SEND_UPLOAD_FAILED
        update(bd.STAGE_FINISHED, 100, "3")
        return bd.OK


def job_name_from_params(params, title: str | None = None) -> str:
    """The job's name in Bambuddy, with the characters a printer's SD card cannot store replaced.

    ``title`` is the name shown (and editable) in OrcaSlicer's print dialog, taken from the
    PrintJobStarted/SendJobStarted event. It is preferred over ``params.project_name``, which
    OrcaSlicer replaces with the MakerWorld model title for projects downloaded from MakerWorld.
    """
    name = (title or "").strip()
    for attr in ("project_name", "task_name"):
        if name:
            break
        value = (getattr(params, attr, "") or "").strip()
        if value and value != "verify_job":
            name = value
    name = name or os.path.basename(getattr(params, "filename", "") or "") or "print"
    for suffix in (".gcode.3mf", ".3mf"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
    name = "".join("_" if c in sliced3mf.INVALID_FILENAME_CHARS or ord(c) < 0x20 else c for c in name)
    name = name.rstrip(" .")[:200] or "print"
    return name + ".gcode.3mf"


@dataclass
class AgentState:
    live: bool = False
    connected: str | None = None
    selected: str = ""
    access_code: str = ""
    sequence: int = 0
    next_announce: float = 0.0
    next_push: float = 0.0
    callbacks: dict = field(default_factory=dict)
    job_titles: dict = field(default_factory=dict)  # dev_id -> name from the print dialog
    last_status: dict = field(default_factory=dict)  # dev_id -> last status Bambuddy returned
    dual: dict = field(default_factory=dict)  # dev_id -> printer has two hotends
    failing_since: float | None = None  # status requests of the connected printer failing since
    failure_reported: bool = False
    control_error: tuple | None = None  # (reason, monotonic time) of the last failed control
    requested: dict = field(default_factory=dict)  # dev_id -> {status key: (value, until monotonic time)}

    def emit(self, key: str, *args) -> None:
        fn = self.callbacks.get(key)
        if fn is not None:
            try:
                fn(*args)
            except Exception:  # noqa: BLE001
                log.exception("OrcaSlicer callback %s failed", key)

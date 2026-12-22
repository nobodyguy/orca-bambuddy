"""Thin client for the Bambuddy REST API (standard library only).

Verified against Bambuddy 1.2.5.7 (tag v1.2.5.7, git 188df76): every path, field and
error shape used here was read from backend/app/api/routes/* and checked against a
running 1.2.5.7 instance (also works with 1.3.0b1). See NOTES.md for the endpoint list.

Nothing in this module knows about OrcaSlicer, so it can be tested on its own.
"""

from __future__ import annotations

import errno
import http.client
import json
import os
import re
import select
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Callable, Iterator

API_PREFIX = "/api/v1"

# The permissions /auth/me must report for each feature, and the API-key flag that
# grants them (backend/app/core/auth.py, _APIKEY_SCOPE_BY_PERMISSION).
REQUIRED_PERMISSIONS = {
    "printers:read": ("can_read_status", "list printers and show their status"),
    "queue:read": ("can_read_status", "follow queued jobs"),
    "camera:view": ("can_read_status", "show the camera"),
    "library:upload": ("can_manage_library", "upload files"),
    "queue:create": ("can_queue", "queue and start prints"),
    "printers:control": ("can_control_printer", "stop prints, set temperatures, the fans, the light and the "
                         "print speed, and move and home the print head from the Device tab"),
}
# How Bambuddy's Settings > API Keys dialog labels each flag.
SCOPE_LABELS = {
    "can_read_status": "Read Status",
    "can_queue": "Manage Queue",
    "can_manage_library": "Manage Library",
    "can_control_printer": "Control Printer",
}

# Headers the plugin sets itself; extra headers must not replace them.
RESERVED_HEADERS = frozenset(
    h.lower()
    for h in ("X-API-Key", "Accept", "Content-Type", "Content-Length", "Transfer-Encoding", "Host",
              "Connection", "CF-Access-Client-Id", "CF-Access-Client-Secret")
)
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")

# Cloudflare's free plan rejects request bodies above 100 MB with HTTP 413.
CLOUDFLARE_FREE_UPLOAD_LIMIT_MB = 100

# AppImage builds of OrcaSlicer bundle a Python whose OpenSSL looks for CA files at a
# path from the build machine, so it starts with an empty trust store. These are the
# usual system bundles; the first one that exists is loaded.
SYSTEM_CA_FILES = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Arch, Gentoo
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora, RHEL
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",  # Fedora, RHEL
    "/etc/ssl/ca-bundle.pem",  # openSUSE
    "/etc/ssl/cert.pem",  # macOS, Alpine
    "/opt/homebrew/etc/openssl@3/cert.pem",
    "/usr/local/etc/openssl@3/cert.pem",
)


class BambuddyError(Exception):
    """A failure with a message that can be shown to the user as is.

    ``kind`` lets callers react to a class of failure: unreachable, timeout, tls,
    bad_url, auth, permission, cloudflare, proxy, too_large, not_found, bad_request,
    server, cancelled, blocked (OrcaSlicer refused the connection).
    """

    def __init__(self, kind: str, message: str, status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status


@dataclass(frozen=True)
class Connection:
    base_url: str
    api_key: str = ""
    cf_client_id: str = ""
    cf_client_secret: str = ""
    verify_tls: bool = True
    ca_file: str = ""
    timeout: float = 15.0
    upload_timeout: float = 120.0
    # Sent with every request, for reverse proxies that want their own header (name, value).
    extra_headers: tuple = ()
    header_problems: tuple = ()  # lines of the setting that were skipped, for Test connection

    @property
    def uses_cloudflare_access(self) -> bool:
        return bool(self.cf_client_id and self.cf_client_secret)


def parse_extra_headers(text: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Parse "Name: value" lines into headers, plus a list of problems.

    Problems name the line and header, never the value: values are secrets.
    """
    headers: list[tuple[str, str]] = []
    problems: list[str] = []
    seen = set()
    for number, line in enumerate((text or "").splitlines(), start=1):
        if not line.strip():
            continue
        name, sep, value = line.partition(":")
        name, value = name.strip(), value.strip()
        if not sep or not _HEADER_NAME.match(name):
            problems.append(f"Extra header line {number} is not 'Name: value'.")
        elif name.lower() in RESERVED_HEADERS:
            problems.append(f"Extra header {name} is set by the plugin itself and cannot be replaced.")
        elif not value or any(c in value for c in "\r\n\0"):
            problems.append(f"Extra header {name} has no usable value.")
        elif name.lower() in seen:
            problems.append(f"Extra header {name} is listed twice.")
        else:
            seen.add(name.lower())
            headers.append((name, value))
    return headers, problems


def normalize_base_url(url: str) -> str:
    """Accept what users paste: a bare host, a trailing slash or an /api/v1 suffix."""
    url = (url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "http://" + url
    url = url.rstrip("/")
    if url.endswith(API_PREFIX):
        url = url[: -len(API_PREFIX)]
    return url


def redact(text: str) -> str:
    """Strip query tokens from URLs before they reach a log line."""
    return re.sub(r"(token=)[^&\s]+", r"\1***", text)


# Happy Eyeballs (RFC 8305): the other address family is tried after this delay instead of after
# the first attempt timed out. Python's socket.create_connection tries the addresses one by one,
# each with the full timeout; Cloudflare publishes two IPv6 addresses before two IPv4 ones, so
# on a network whose IPv6 route goes nowhere every request waited 2 x the timeout (16 s for a
# Device tab status) while browsers fell back at once.
CONNECT_ATTEMPT_DELAY_S = 0.25
_IN_PROGRESS = {errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, getattr(errno, "WSAEWOULDBLOCK", errno.EWOULDBLOCK)}
_last_good: dict[tuple[str, int], int] = {}  # (host, port) -> address family that connected last


def _families(infos: list, first: int | None = None) -> list[int]:
    """The address families of getaddrinfo results in the order to try them: as returned
    (RFC 8305 section 4: the resolver's preference first), the one that worked last time in front."""
    families = list(dict.fromkeys(info[0] for info in infos))
    if first in families:
        families.remove(first)
        families.insert(0, first)
    return families


def _connect(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    """socket.create_connection, but racing the address families: one attempt per family, the
    next one CONNECT_ATTEMPT_DELAY_S after the previous (or as soon as it fails), the first to
    connect wins.

    OrcaSlicer 2.5.0-beta and later audit this code on its own (PluginAuditManager.cpp
    covered_by_root_frame: only stdlib frames may sit between an event and the granted
    http.client.connect), so every target must be the host the user granted: socket.getaddrinfo
    and socket.connect get the host name, never an IP address, which would ask about every
    address. Connecting to (host, port) lets Python pick that family's first address. Runs in the
    calling thread on non-blocking sockets: a thread per attempt would be audited as well."""
    host, port = address
    if not isinstance(timeout, (int, float)):
        timeout = socket.getdefaulttimeout()
    deadline = None if timeout is None else time.monotonic() + timeout
    families = _families(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM), _last_good.get((host, port)))
    if not families:
        raise OSError(f"getaddrinfo returned no address for {host}")
    pending: dict = {}  # socket -> family
    last_error: OSError | None = None
    next_start = 0.0
    try:
        while True:
            now = time.monotonic()
            if families and (not pending or now >= next_start):
                family = families.pop(0)
                sock = socket.socket(family, socket.SOCK_STREAM)
                try:
                    sock.setblocking(False)
                    if source_address:
                        sock.bind(source_address)
                    err = sock.connect_ex((host, port))
                except OSError as e:  # e.g. no address of this family after all
                    sock.close()
                    last_error = e
                    continue
                if err == 0:
                    return _connected(sock, family, address, timeout, pending)
                if err not in _IN_PROGRESS:
                    sock.close()
                    last_error = OSError(err, os.strerror(err))
                    continue
                pending[sock] = family
                next_start = now + CONNECT_ATTEMPT_DELAY_S
                continue
            if not pending:
                raise last_error or OSError(f"Cannot connect to {host}")
            if deadline is not None and now >= deadline:
                raise socket.timeout("timed out")
            waits = [t - now for t in ((next_start if families else None), deadline) if t is not None]
            socks = list(pending)
            # A failed connect shows as writable (POSIX) or in the error list (Windows).
            _, writable, failed = select.select([], socks, socks, max(0.0, min(waits)) if waits else None)
            for sock in dict.fromkeys(writable + failed):
                err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if err == 0 and sock not in failed:
                    return _connected(sock, pending.pop(sock), address, timeout, pending)
                pending.pop(sock)
                sock.close()
                last_error = OSError(err, os.strerror(err)) if err else OSError(f"Cannot connect to {host}")
                next_start = 0.0  # one failed: start the next at once
    finally:
        for sock in pending:
            sock.close()


def _connected(sock, family, address, timeout, pending: dict):
    for other in pending:
        other.close()
    pending.clear()
    sock.setblocking(True)
    sock.settimeout(timeout)
    _last_good[(address[0], address[1])] = family
    return sock


class _HTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect


class _HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect


class _StaggeredConnect:
    """Mixin for urllib's HTTP(S) handlers: their connections use _connect. Swapping the class
    in do_open leaves the handlers' version-specific arguments (context, check_hostname) alone."""

    def do_open(self, http_class, req, **kwargs):
        if issubclass(http_class, http.client.HTTPSConnection):
            http_class = _HTTPSConnection
        elif issubclass(http_class, http.client.HTTPConnection):
            http_class = _HTTPConnection
        return super().do_open(http_class, req, **kwargs)


class _HTTPHandler(_StaggeredConnect, urllib.request.HTTPHandler):
    pass


class _HTTPSHandler(_StaggeredConnect, urllib.request.HTTPSHandler):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib would resend X-API-Key and the Cloudflare secret to wherever a redirect
    # points (Cloudflare Access redirects to its login host). Surface 3xx instead.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _ssl_context(conn: Connection) -> ssl.SSLContext:
    if not conn.verify_tls:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    if conn.ca_file:
        return ssl.create_default_context(cafile=conn.ca_file)
    ctx = ssl.create_default_context()
    if ctx.cert_store_stats().get("x509_ca", 0) == 0:
        for path in SYSTEM_CA_FILES:
            if os.path.isfile(path):
                ctx.load_verify_locations(cafile=path)
                break
    return ctx


@dataclass
class _Response:
    status: int
    headers: dict
    body: bytes

    def json(self):
        return json.loads(self.body.decode("utf-8"))


def _is_cloudflare_access_redirect(location: str) -> bool:
    return "cloudflareaccess.com" in location or "/cdn-cgi/access/" in location


def _looks_like_cloudflare(headers: dict, body: bytes) -> bool:
    ctype = headers.get("content-type", "")
    if "json" in ctype:
        return False
    sample = body[:20000].lower()
    return b"cloudflare" in sample or "cf-ray" in headers


def _detail(body: bytes) -> str:
    try:
        detail = json.loads(body.decode("utf-8")).get("detail")
    except (ValueError, AttributeError, UnicodeDecodeError):
        return ""
    if isinstance(detail, list):  # FastAPI validation errors
        return "; ".join(str(d.get("msg", d)) for d in detail if isinstance(d, dict)) or str(detail)
    return str(detail) if detail else ""


class BambuddyClient:
    def __init__(self, conn: Connection):
        self.conn = conn
        self.base_url = normalize_base_url(conn.base_url)
        handlers = [_NoRedirect(), _HTTPHandler(), _HTTPSHandler(context=_ssl_context(conn))]
        self._opener = urllib.request.build_opener(*handlers)
        self._camera_token: tuple[str, float] | None = None
        self.behind_cloudflare = conn.uses_cloudflare_access

    # ---- plumbing -------------------------------------------------------------

    def web_url(self, path: str = "/") -> str:
        """A link into the Bambuddy web UI."""
        return self.base_url + path

    def _headers(self, auth: bool = True) -> dict:
        headers = {"Accept": "application/json", "User-Agent": "orca-bambuddy-plugin"}
        if auth and self.conn.api_key:
            headers["X-API-Key"] = self.conn.api_key
        # Cloudflare Access sits in front of every path, the public ones included.
        if self.conn.uses_cloudflare_access:
            headers["CF-Access-Client-Id"] = self.conn.cf_client_id
            headers["CF-Access-Client-Secret"] = self.conn.cf_client_secret
        for name, value in self.conn.extra_headers:
            headers[name] = value
        return headers

    def _url(self, path: str, params: dict | None = None) -> str:
        url = self.base_url + API_PREFIX + path
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        return url

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body=None,
        data=None,
        headers: dict | None = None,
        auth: bool = True,
        timeout: float | None = None,
    ):
        """Send a request and return the open response, its body not read yet. Raises
        BambuddyError for transport failures and for every status other than 2xx."""
        if not self.base_url:
            raise BambuddyError("bad_url", "The Bambuddy URL is not set.")
        all_headers = self._headers(auth)
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            all_headers["Content-Type"] = "application/json"
        if headers:
            all_headers.update(headers)
        url = self._url(path, params)
        req = urllib.request.Request(url, data=data, headers=all_headers, method=method)
        try:
            resp = self._opener.open(req, timeout=timeout or self.conn.timeout)
        except urllib.error.HTTPError as e:
            body = e.read() if e.fp is not None else b""
            error = _Response(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, body)
        except BambuddyError:
            raise
        except Exception as e:  # noqa: BLE001 - every transport failure is mapped to a message
            raise self._transport_error(e) from e
        else:
            if "cf-ray" in {k.lower() for k in resp.headers.keys()}:
                self.behind_cloudflare = True
            return resp
        if "cf-ray" in error.headers:
            self.behind_cloudflare = True
        raise self._http_error(error)

    def _request(self, method: str, path: str, **kwargs) -> _Response:
        resp = self._send(method, path, **kwargs)
        try:
            with resp:
                return _Response(resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read())
        except Exception as e:  # noqa: BLE001 - e.g. a timeout while reading the body
            raise self._transport_error(e) from e

    def _json(self, method: str, path: str, **kwargs):
        resp = self._request(method, path, **kwargs)
        try:
            return resp.json()
        except (ValueError, UnicodeDecodeError):
            if _looks_like_cloudflare(resp.headers, resp.body):
                raise self._cloudflare_error() from None
            raise BambuddyError(
                "bad_url",
                f"{self.base_url} answered, but not with the Bambuddy API. "
                "Check the URL: it is the address you open Bambuddy at, e.g. http://192.168.1.50:8000.",
                resp.status,
            ) from None

    def _transport_error(self, e: Exception) -> BambuddyError:
        reason = e.reason if isinstance(e, urllib.error.URLError) else e
        host = urllib.parse.urlsplit(self.base_url).netloc
        if isinstance(reason, ssl.SSLCertVerificationError):
            return BambuddyError(
                "tls",
                f"The TLS certificate of {host} is not trusted ({reason.verify_message}). "
                "For a self-signed certificate set 'CA file', or turn off 'Verify TLS certificate'.",
            )
        if isinstance(reason, ssl.SSLError):
            return BambuddyError("tls", f"TLS connection to {host} failed: {reason}. Is the URL http or https?")
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return BambuddyError("timeout", f"{host} did not answer in time. Is Bambuddy running and reachable?")
        if isinstance(reason, socket.gaierror):
            return BambuddyError("unreachable", f"Host name {host.split(':')[0]} could not be resolved. Check the URL.")
        if isinstance(reason, ConnectionRefusedError):
            return BambuddyError("unreachable", f"Connection to {host} refused. Is Bambuddy running on that port?")
        if isinstance(reason, PermissionError) and "audited operation" in str(reason):
            # OrcaSlicer's plugin audit hook, not the network (see NOTES.md).
            return BambuddyError(
                "blocked",
                f"OrcaSlicer did not allow the plugin to connect to {host}. Restart OrcaSlicer and "
                "answer Yes when it asks for network access to it.",
            )
        if isinstance(reason, OSError):
            return BambuddyError("unreachable", f"Cannot reach {host}: {reason.strerror or reason}.")
        return BambuddyError("unreachable", f"Cannot reach {host}: {reason}.")

    def _cloudflare_error(self, status: int | None = None) -> BambuddyError:
        if self.conn.uses_cloudflare_access:
            msg = (
                "Cloudflare Access rejected the service token. Check the client ID and secret, and that the "
                "Access application has a policy with the 'Service Auth' action that includes this token."
            )
        else:
            msg = (
                "Cloudflare Access returned its login page instead of the Bambuddy API. This server is behind "
                "Cloudflare Zero Trust: create a service token and enter its client ID and secret in the settings."
            )
        return BambuddyError("cloudflare", msg, status)

    def _http_error(self, resp: _Response) -> BambuddyError:
        status = resp.status
        location = resp.headers.get("location", "")
        if 300 <= status < 400:
            if _is_cloudflare_access_redirect(location):
                return self._cloudflare_error(status)
            here, there = urllib.parse.urlsplit(self.base_url), urllib.parse.urlsplit(location)
            if here.scheme == "http" and there.scheme == "https" and here.hostname == there.hostname:
                # Typical behind Cloudflare or a reverse proxy: plain HTTP is redirected to HTTPS.
                secure = urllib.parse.urlunsplit(("https", there.netloc, "", "", ""))
                return BambuddyError(
                    "bad_url", f"The server accepts only HTTPS. Change the Bambuddy URL to {secure}.", status
                )
            return BambuddyError(
                "bad_url",
                f"The server redirected to {redact(location) or 'another address'}. If that is the login "
                "page of a reverse proxy, add the headers it expects under 'Extra HTTP headers'; otherwise "
                "use the final address as the Bambuddy URL (check http vs https).",
                status,
            )
        if status in (401, 403) and _looks_like_cloudflare(resp.headers, resp.body):
            return self._cloudflare_error(status)
        detail = _detail(resp.body)
        if status in (401, 403, 407) and not detail:
            # Bambuddy answers auth failures with a JSON "detail"; a bare page comes from a proxy.
            return BambuddyError(
                "proxy",
                f"A proxy in front of Bambuddy refused the request (HTTP {status}). Add the headers it "
                "expects under 'Extra HTTP headers', or check the ones you entered.",
                status,
            )
        if status == 401:
            return BambuddyError("auth", "The API key was rejected. Create a new key in Bambuddy (Settings > API Keys).", status)
        if status == 403:
            return BambuddyError("permission", f"Bambuddy refused the request: {detail or 'permission denied'}.", status)
        if status == 404:
            return BambuddyError("not_found", detail or "Not found.", status)
        if status == 413:
            return BambuddyError(
                "too_large",
                "The file is too large for the server or proxy (HTTP 413). Cloudflare's free plan accepts "
                f"uploads up to {CLOUDFLARE_FREE_UPLOAD_LIMIT_MB} MB.",
                status,
            )
        if status >= 500 and detail:  # Bambuddy's own error, e.g. 503 "Failed to capture camera frame"
            return BambuddyError("server", detail, status)
        if status in (502, 503, 504, 520, 521, 522, 523, 524):
            return BambuddyError("unreachable", f"Bambuddy is not reachable behind the proxy (HTTP {status}).", status)
        if 400 <= status < 500:
            return BambuddyError("bad_request", detail or f"Request rejected (HTTP {status}).", status)
        return BambuddyError("server", f"Bambuddy reported an error (HTTP {status}){': ' + detail if detail else ''}.", status)

    # ---- connection check -----------------------------------------------------

    def version(self) -> str:
        """Server version; public endpoint, so it also tests URL and Cloudflare."""
        try:
            data = self._json("GET", "/updates/version", auth=False)
        except BambuddyError as e:
            if e.kind == "not_found":
                raise BambuddyError(
                    "bad_url",
                    f"No Bambuddy API found at {self.base_url}. Check the URL "
                    "(the address you open Bambuddy at, without /api/v1).",
                    e.status,
                ) from None
            raise
        if not isinstance(data, dict) or "version" not in data:
            raise BambuddyError("bad_url", f"{self.base_url} does not look like a Bambuddy server.")
        return str(data["version"])

    def auth_status(self) -> dict:
        return self._json("GET", "/auth/status", auth=False)

    def me(self) -> dict:
        return self._json("GET", "/auth/me")

    # ---- printers -------------------------------------------------------------

    def printers(self) -> list[dict]:
        return self._json("GET", "/printers/")

    def printer_status(self, printer_id: int, timeout: float | None = None) -> dict:
        return self._json("GET", f"/printers/{int(printer_id)}/status", timeout=timeout)

    def _stream_token(self) -> str:
        """The token the camera routes take instead of the API key."""
        token = self._camera_token
        if token is None or token[1] < time.monotonic():
            # Tokens live 60 minutes on the server; renew a little earlier.
            data = self._json("POST", "/printers/camera/stream-token")
            token = (data["token"], time.monotonic() + 50 * 60)
            self._camera_token = token
        return token[0]

    def camera_snapshot(self, printer_id: int) -> bytes:
        """One JPEG frame."""
        try:
            resp = self._request(
                "GET", f"/printers/{int(printer_id)}/camera/snapshot", params={"token": self._stream_token()}, timeout=30
            )
        except BambuddyError as e:
            if e.status == 401:
                self._camera_token = None
            raise
        return resp.body

    def open_camera_stream(self, printer_id: int, fps: int = 10):
        """The live camera as MJPEG (multipart/x-mixed-replace), open for reading. Close it when
        done: Bambuddy stops the printer's camera feed after its last viewer leaves.

        The token is checked only when the stream opens, so a stream outlives it."""
        for attempt in (1, 2):
            try:
                resp = self._send(
                    "GET",
                    f"/printers/{int(printer_id)}/camera/stream",
                    params={"token": self._stream_token(), "fps": int(fps)},
                    headers={"Accept": "multipart/x-mixed-replace, */*"},
                )
                break
            except BambuddyError as e:
                if e.status != 401:
                    raise
                self._camera_token = None  # e.g. Bambuddy restarted and forgot its tokens
                if attempt == 2:
                    raise
        ctype = resp.headers.get("Content-Type", "")
        if not ctype.startswith(("multipart/", "image/")):
            resp.close()
            raise BambuddyError("bad_url", f"Bambuddy did not answer with a camera stream (got {ctype or 'no content type'}).")
        return resp

    # ---- printer control (printers:control, the key's "Control Printer") ------

    def set_chamber_light(self, printer_id: int, on: bool) -> dict:
        """Switch the chamber light. Bambuddy sends ledctrl for both chamber_light and
        chamber_light2 (bambu_mqtt.set_chamber_light; the H2D has two)."""
        return self._json("POST", f"/printers/{int(printer_id)}/chamber-light", params={"on": "true" if on else "false"})

    def stop_print(self, printer_id: int) -> dict:
        """Stop the current print. Bambuddy sends print.stop to the printer
        (bambu_mqtt.stop_print) and records the job as cancelled by the user."""
        return self._json("POST", f"/printers/{int(printer_id)}/print/stop")

    def set_print_speed(self, printer_id: int, level: int) -> dict:
        """Set the speed level: 1 silent, 2 standard, 3 sport, 4 ludicrous. Bambuddy sends
        print_speed to the printer (bambu_mqtt.set_print_speed) and refuses other levels."""
        return self._json("POST", f"/printers/{int(printer_id)}/print-speed", params={"mode": str(int(level))})

    def set_temperature(self, printer_id: int, heater: str, target: int, nozzle: int = 0) -> dict:
        """Set a target temperature; 0 turns the heater off. ``heater`` is nozzle (0-320 °C;
        nozzle 0 is the right or only one, 1 the left), bed (0-140) or chamber (0-65, only
        models with a chamber heater; Bambuddy answers 400 for the others)."""
        params = {"target": str(int(target))}
        if heater == "nozzle":
            params["nozzle"] = str(int(nozzle))
        return self._json("POST", f"/printers/{int(printer_id)}/temperature/{heater}", params=params)

    def set_fan_speed(self, printer_id: int, fan: str, speed: int) -> dict:
        """Set a fan to ``speed`` % (0-100). ``fan`` is part, aux, chamber or aux2; Bambuddy
        sends M106 P<1|2|3|10> S<0-255> to the printer (bambu_mqtt.set_fan_speed) and
        answers 400 for an aux2 the printer does not report."""
        return self._json("POST", f"/printers/{int(printer_id)}/fan-speed", params={"fan": fan, "speed": str(int(speed))})

    # Motion.
    # Bambuddy sends each as G91 / G1 ... / G90 over MQTT (routes/printers.py). Nothing
    # clamps the move: the printer firmware ignores soft endstops for G-code over MQTT.

    def xy_jog(self, printer_id: int, x: float = 0.0, y: float = 0.0) -> dict:
        """Move the print head by a relative G-code X/Y distance in mm (at most 200)."""
        return self._json("POST", f"/printers/{int(printer_id)}/xy-jog", params={"x": float(x), "y": float(y)})

    def bed_jog(self, printer_id: int, distance: float) -> dict:
        """Change the nozzle-bed gap by a relative G-code Z distance in mm: positive opens it,
        on every model (the bed moves on X1/P1/H2, the head on A1)."""
        return self._json("POST", f"/printers/{int(printer_id)}/bed-jog", params={"distance": float(distance)})

    def home_axes(self, printer_id: int) -> dict:
        """The printer's full auto-home (a bare G28, whatever the axes argument says)."""
        return self._json("POST", f"/printers/{int(printer_id)}/home-axes")

    # ---- library and queue ----------------------------------------------------

    def upload_library_file(
        self,
        path: str,
        filename: str | None = None,
        *,
        folder_id: int | None = None,
        progress: Callable[[int, int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        chunk_size: int = 256 * 1024,
    ) -> dict:
        """Upload a file to the library and return Bambuddy's FileUploadResponse.

        The body is streamed from disk; ``progress(sent, total)`` is called per chunk and
        ``cancelled()`` is polled between chunks.
        """
        filename = filename or os.path.basename(path)
        boundary = "----orca-bambuddy-" + uuid.uuid4().hex
        quoted = filename.replace("\\", "\\\\").replace('"', '\\"')
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{quoted}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode("ascii")
        file_size = os.path.getsize(path)
        total = len(head) + file_size + len(tail)

        def body() -> Iterator[bytes]:
            sent = 0
            yield head
            with open(path, "rb") as f:
                while True:
                    if cancelled and cancelled():
                        raise BambuddyError("cancelled", "Upload cancelled.")
                    chunk = f.read(chunk_size)
                    if not chunk:
                        break
                    sent += len(chunk)
                    if progress:
                        progress(sent, file_size)
                    yield chunk
            yield tail

        return self._json(
            "POST",
            "/library/files",
            params={"folder_id": folder_id},
            data=body(),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(total)},
            timeout=self.conn.upload_timeout,
        )

    def library_file(self, file_id: int) -> dict:
        return self._json("GET", f"/library/files/{int(file_id)}")

    def delete_library_file(self, file_id: int) -> None:
        self._request("DELETE", f"/library/files/{int(file_id)}")

    def add_to_queue(
        self,
        library_file_id: int,
        *,
        printer_id: int | None = None,
        target_model: str | None = None,
        manual_start: bool = False,
        plate_id: int | None = None,
        options: dict | None = None,
    ) -> dict:
        """Create a print queue item (POST /queue/).

        ``manual_start=False`` with no ``scheduled_time`` is Bambuddy's "ASAP": the
        scheduler starts it as soon as the printer is idle. ``manual_start=True`` stages
        it until someone presses Start in Bambuddy. ``printer_id`` and ``target_model``
        are mutually exclusive; ``target_model`` means "any printer of this model".
        ``options`` are PrintQueueItemCreate print options (bed_levelling, ams_mapping, ...).
        """
        payload: dict = dict(options or {})
        payload.update({"library_file_id": int(library_file_id), "manual_start": bool(manual_start)})
        if printer_id is not None:
            payload["printer_id"] = int(printer_id)
        if target_model:
            payload["target_model"] = target_model
        if plate_id is not None:
            payload["plate_id"] = int(plate_id)
        return self._json("POST", "/queue/", json_body=payload)

    def queue_item(self, item_id: int) -> dict:
        return self._json("GET", f"/queue/{int(item_id)}")

#!/usr/bin/env python3
"""parrotdrop - send files and web links from Linux to Apple devices.

parrotdrop is a small, safety-first front end for Owly
(https://github.com/t4t5/owly), the userspace AWDL/AirDrop implementation
for Wi-Fi cards that are not Apple's. It:

  * checks that this card can run AWDL and explains what it finds,
  * takes the radio up for exactly as long as a command needs it,
  * browses for nearby receivers or targets one by name,
  * sends files or http(s) web links, showing Owly's progress, and
  * always gives Wi-Fi back afterwards, even if this program is killed.

AirDrop is a trademark of Apple Inc. This project is not affiliated with
or endorsed by Apple.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn, Sequence

__version__ = "1.1.0"

OWLY_ENV = "PARROTDROP_OWLY"
IFACE = "awdl0"
DEFAULT_WAIT = 30
DEFAULT_RADIO_TIMEOUT = 90
DEFAULT_LEASE_SEND = 1800
DEFAULT_LEASE_BROWSE = 900
DEFAULT_LEASE_RECEIVE = 3600
RECEIVE_PORT = 8771

# Owly modes that disconnect station Wi-Fi while awdl0 is up.
WIFI_DROPPING_MODES = frozenset({"exclusive", "active_monitor"})

# Linux rtnetlink IPv6 address flags (/proc/net/if_inet6 column 5).
_IFA_F_DADFAILED = 0x08
_IFA_F_TENTATIVE = 0x40

# C0/C1 control characters and Unicode bidi-override characters.
_CONTROL_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]"
)

# Linux prctl(PR_SET_PDEATHSIG, SIGTERM).
_PR_SET_PDEATHSIG = 1
try:
    _LIBC = ctypes.CDLL("libc.so.6", use_errno=True)
    _LIBC.prctl.argtypes = [
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    _LIBC.prctl.restype = ctypes.c_int
except (OSError, AttributeError):  # pragma: no cover - Linux always has libc.so.6
    _LIBC = None


class ParrotError(Exception):
    """A problem the user can act on."""


class NoReceiverError(ParrotError):
    """No AirDrop receiver answered (exit code 3)."""


class RadioError(ParrotError):
    """The AirDrop radio could not be brought up or gave up early."""


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def eprint(*args: object, **kwargs: object) -> None:
    print(*args, file=sys.stderr, **kwargs)


def sanitize_terminal(text: str, *, keep_newlines: bool = False) -> str:
    """Escape control and bidi-override characters before printing to a terminal."""

    def _replace(match: re.Match[str]) -> str:
        ch = match.group(0)
        if keep_newlines and ch == "\n":
            return ch
        code = ord(ch)
        if code < 0x100:
            return f"\\x{code:02x}"
        return f"\\u{code:04x}"

    return _CONTROL_RE.sub(_replace, text)


def mode_drops_wifi(mode: str) -> bool:
    """Return True if Owly's radio mode takes station Wi-Fi offline."""
    normalized = mode.strip().lower().replace("-", "_").replace(" ", "_")
    return normalized in WIFI_DROPPING_MODES


def validate_cli_value(value: str | None, option: str) -> str | None:
    if value is None:
        return None
    if "\0" in value:
        raise ParrotError(f"{option} cannot contain a NUL byte")
    return value


def human_size(n: int) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    value = float(n)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{n} B"


def run_capture(cmd: Sequence[str], timeout: float = 30) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(cmd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise ParrotError(f"command not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ParrotError(f"timed out after {timeout:g}s: {shlex.join(cmd)}") from exc


def find_owly() -> str:
    override = os.environ.get(OWLY_ENV)
    if override:
        if Path(override).is_file():
            return override
        raise ParrotError(
            f"{OWLY_ENV} is set to {override!r}, but that file does not exist"
        )

    found = shutil.which("owly")
    if found:
        return found
    for candidate in ("/usr/bin/owly", "/usr/local/bin/owly"):
        if Path(candidate).is_file():
            return candidate

    script_dir = Path(__file__).resolve().parent
    if (script_dir / "install.sh").is_file():
        raise ParrotError(
            "owly is not installed.\n"
            "Install it with:\n"
            f"  cd {shlex.quote(str(script_dir))}\n"
            "  sudo ./install.sh\n"
            "Or install just this wrapper, if owly is already present:\n"
            "  ./install.sh --user"
        )
    raise ParrotError(
        "owly is not installed.\n"
        "Run `sudo ./install.sh` from your parrotdrop directory, or install\n"
        "Owly from https://github.com/t4t5/owly/releases"
    )


def owly_version(owly: str) -> str:
    result = run_capture([owly, "--version"], timeout=15)
    text = (result.stdout or result.stderr).strip()
    match = re.search(r"\d+\.\d+\.\d+", text)
    return match.group(0) if match else text or "unknown"


def bluetooth_present() -> bool:
    sysfs = Path("/sys/class/bluetooth")
    try:
        return sysfs.is_dir() and any(sysfs.glob("hci*"))
    except OSError:
        return False


def die_with_parent(parent_pid: int | None = None) -> None:
    """Ask Linux to SIGTERM owly radio up if parrotdrop dies.

    owly handles SIGTERM by releasing the lease and restoring Wi-Fi. Checking
    ppid after prctl() closes the fork-to-prctl race if the parent already died.
    """
    if _LIBC is not None:
        try:
            _LIBC.prctl(_PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0)
        except Exception:
            pass
    if parent_pid is not None and os.getppid() != parent_pid:
        os.kill(os.getpid(), signal.SIGTERM)


@contextlib.contextmanager
def _defer_interrupts() -> Iterator[None]:
    """Defer SIGINT/SIGTERM during critical radio teardown."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    deferred: list[int] = []
    notified = False

    def _handler(signum: int, _frame: object) -> None:
        nonlocal notified
        deferred.append(signum)
        if not notified:
            notified = True
            eprint("\nFinishing radio teardown before exiting…")

    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
    if deferred:
        raise KeyboardInterrupt


# --------------------------------------------------------------------------
# Command builders (shared by live execution and --dry-run)
# --------------------------------------------------------------------------


def build_radio_up_cmd(owly: str, lease_for: int) -> list[str]:
    cmd = [owly, "radio", "up"]
    if lease_for > 0:
        cmd += ["--for", str(lease_for)]
    return cmd


def build_browse_cmd(
    owly: str,
    seconds: int,
    *,
    no_ble: bool,
    name: str | None,
) -> list[str]:
    cmd = [owly, "browse", "--seconds", str(seconds)]
    if name:
        cmd.append(f"--name={name}")
    if no_ble:
        cmd.append("--no-ble")
    return cmd


def build_send_cmd(
    owly: str,
    target: Target,
    *,
    files: Sequence[Path],
    urls: Sequence[str],
    wait: int,
    no_ble: bool,
    name: str | None,
) -> list[str]:
    cmd = [owly, "send", "--seconds", str(wait)]
    if name:
        cmd.append(f"--name={name}")
    if no_ble:
        cmd.append("--no-ble")
    cmd += target.args
    if urls:
        for url in urls:
            cmd.append(f"--url={url}")
    else:
        cmd += [str(path) for path in files]
    return cmd


# --------------------------------------------------------------------------
# The radio
# --------------------------------------------------------------------------


def interface_exists(iface: str = IFACE) -> bool:
    try:
        socket.if_nametoindex(iface)
        return True
    except OSError:
        return False


def interface_link_local(iface: str = IFACE) -> str | None:
    if not interface_exists(iface):
        return None
    try:
        with open("/proc/net/if_inet6", encoding="ascii") as proc:
            for line in proc:
                fields = line.split()
                if len(fields) < 6:
                    continue
                addr, _index, _plen, scope, flags, name = fields[:6]
                # scope 0x20 is link-local; wait until DAD is no longer tentative.
                if name != iface or scope != "20":
                    continue
                try:
                    flags_val = int(flags, 16)
                except ValueError:
                    continue
                if flags_val & (_IFA_F_TENTATIVE | _IFA_F_DADFAILED):
                    continue
                return addr
    except OSError:
        return None
    return None


def nm_wifi_connections() -> list[tuple[str, str]]:
    """The active Wi-Fi connections, as (UUID, device), via NetworkManager."""
    nmcli = shutil.which("nmcli")
    if not nmcli:
        return []
    try:
        result = subprocess.run(
            [nmcli, "-t", "-f", "UUID,TYPE,DEVICE", "connection", "show", "--active"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    connections: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[1] == "802-11-wireless" and parts[2]:
            connections.append((parts[0], parts[2]))
    return connections


class Radio:
    """A lease on Owly's radio, with guaranteed give-back semantics."""

    def __init__(
        self,
        owly: str,
        *,
        exclusive: bool,
        mode: str | None = None,
        timeout: float = DEFAULT_RADIO_TIMEOUT,
        lease_for: int = DEFAULT_LEASE_SEND,
        verbose: bool = False,
    ) -> None:
        self.owly = owly
        self.exclusive = exclusive
        self.mode = mode or ("exclusive" if exclusive else "shared")
        self.timeout = timeout
        self.lease_for = lease_for
        self.verbose = verbose

        self.proc: subprocess.Popen[str] | None = None
        self.external = False
        self._lines: deque[str] = deque(maxlen=300)
        self._lock = threading.Lock()
        self._reader: threading.Thread | None = None
        self._wifi_before: list[tuple[str, str]] = []

    # -- logging -----------------------------------------------------------
    def _read_stderr(self, stream: object) -> None:
        try:
            for raw in iter(stream.readline, ""):  # type: ignore[union-attr]
                line = sanitize_terminal(raw.rstrip("\n"))
                if not line:
                    continue
                with self._lock:
                    self._lines.append(line)
                if self.verbose:
                    eprint(f"owly | {line}")
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()  # type: ignore[union-attr]
            except (OSError, ValueError):
                pass

    def log_tail(self, count: int = 25) -> str:
        with self._lock:
            lines = list(self._lines)[-count:]
        return "\n".join(f"  {line}" for line in lines)

    # -- lease -------------------------------------------------------------
    def _already_up(self) -> bool:
        if not interface_link_local():
            return False
        try:
            result = run_capture([self.owly, "radio", "peers"], timeout=15)
        except ParrotError:
            return False
        return result.returncode == 0

    def acquire(self) -> None:
        self._wifi_before = nm_wifi_connections()

        if self._already_up():
            self.external = True
            eprint("Using the AirDrop radio that is already up on awdl0.")
            return

        cmd = build_radio_up_cmd(self.owly, self.lease_for)
        parent_pid = os.getpid()

        eprint("Bringing up the AirDrop radio (awdl0)…")
        if self.verbose:
            eprint("+ " + shlex.join(cmd))
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
                preexec_fn=lambda: die_with_parent(parent_pid),
            )
        except OSError as exc:
            raise RadioError(f"could not start `{shlex.join(cmd)}`: {exc}") from exc

        assert self.proc.stderr is not None
        self._reader = threading.Thread(
            target=self._read_stderr,
            args=(self.proc.stderr,),
            daemon=True,
        )
        self._reader.start()

        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RadioError(
                    f"`owly radio up` exited with status {self.proc.returncode}.\n"
                    + self.log_tail()
                )
            if interface_link_local():
                if self.exclusive:
                    eprint(
                        f"Radio up on awdl0. This card runs in {self.mode} mode: "
                        "Wi-Fi and internet are off until this command finishes."
                    )
                else:
                    eprint("Radio up on awdl0. Wi-Fi stays connected.")
                return
            time.sleep(0.25)

        with _defer_interrupts():
            self._stop_process(grace=5)
        raise RadioError(
            f"awdl0 did not come up within {self.timeout:g}s.\n" + self.log_tail()
        )

    def _stop_process(self, grace: float = 30) -> None:
        proc = self.proc
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
        if self._reader is not None:
            self._reader.join(timeout=2)

    def release(self) -> None:
        """Give the radio back, then check that Wi-Fi actually returned."""
        if self.external:
            return
        if self.proc is None:
            return

        eprint("Giving the radio back…")
        with _defer_interrupts():
            self._stop_process()

            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and interface_exists():
                time.sleep(0.25)

            if interface_exists():
                eprint("warning: awdl0 still exists after the radio was released.")
                if self.log_tail():
                    eprint(self.log_tail())
                eprint("  Try `owly radio peers`; if the radio is stuck, reboot.")

        if self.exclusive:
            self._wait_for_wifi()

    def _wait_for_wifi(self) -> None:
        if not self._wifi_before:
            return
        wanted = {(uuid, device) for uuid, device in self._wifi_before}
        wanted_devices = {device for _, device in wanted}
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            current = set(nm_wifi_connections())
            current_devices = {device for _, device in current}
            if wanted.issubset(current) or wanted_devices.issubset(current_devices):
                eprint("Wi-Fi is back.")
                return
            time.sleep(0.5)
        eprint("warning: Wi-Fi did not reconnect automatically. Try:")
        for uuid, device in sorted(wanted):
            eprint(f"  nmcli connection up uuid {shlex.quote(uuid)} ifname {shlex.quote(device)}")


# --------------------------------------------------------------------------
# Owly doctor and preflight
# --------------------------------------------------------------------------


@dataclass
class Health:
    raw: dict
    hardware: bool
    mode: str
    status: str
    device: str
    station: str
    issues: list[str]
    missing: list[dict]


def read_health(owly: str) -> Health:
    result = run_capture([owly, "doctor", "--json"], timeout=60)
    text = result.stdout.strip()
    if not text:
        detail = result.stderr.strip() or f"exit status {result.returncode}"
        raise ParrotError(f"`owly doctor --json` produced no report:\n{detail}")
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ParrotError(f"could not parse `owly doctor --json`: {exc}") from exc

    return Health(
        raw=raw,
        hardware=bool(raw.get("hardware")),
        mode=str(raw.get("mode") or "unknown"),
        status=str(raw.get("status") or "unknown"),
        device=str(raw.get("device") or "unknown"),
        station=str(raw.get("station") or "unknown"),
        issues=[str(item) for item in raw.get("issues") or []],
        missing=[item for item in raw.get("missing") or [] if isinstance(item, dict)],
    )


def preflight(owly: str, args: argparse.Namespace) -> Health:
    health = read_health(owly)

    if not health.hardware:
        lines = [
            f"owly does not think this Wi-Fi card can run AWDL "
            f"({health.device}, station {health.station}).",
            "",
            "Run `owly doctor` for details. Common blockers: no Wi-Fi card,",
            "a card without monitor/ad-hoc support, or a virtual machine.",
        ]
        if health.missing:
            lines.append("")
            lines.append("Missing:")
            lines.extend(
                f"  • {sanitize_terminal(str(item.get('say', item)))}"
                for item in health.missing
            )
        raise ParrotError("\n".join(lines))

    if health.status and health.status != "tested":
        eprint(
            f"warning: owly marks this card ({sanitize_terminal(health.device)}) as "
            f"{health.status!r}, not 'tested'. It may need "
            "allow_untested=true in /etc/owly/radio.toml, and may not work."
        )

    for item in health.missing:
        say = sanitize_terminal(str(item.get("say") or item))
        if item.get("id") == "backend":
            # owlyd is D-Bus activated; it starts on the first radio request.
            continue
        eprint(f"note: {say}")

    for issue in health.issues:
        eprint(f"note: {sanitize_terminal(issue)}")

    if mode_drops_wifi(health.mode):
        if (os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_CLIENT")) and not getattr(
            args, "force", False
        ):
            raise ParrotError(
                f"this card uses {health.mode} mode, which takes Wi-Fi down and "
                "would drop this SSH session.\n"
                "Run parrotdrop from the machine itself, or pass --force if you "
                "accept losing the connection."
            )
        eprint(
            f"note: {health.mode} mode: Wi-Fi and internet go down while AirDrop "
            "is active, and return when parrotdrop finishes."
        )

    if hasattr(args, "no_ble") and not args.no_ble and not bluetooth_present():
        eprint(
            "note: no Bluetooth adapter was found. iPhones that are not already "
            "listening will not be woken; open the share sheet on the iPhone."
        )

    channel = health.raw.get("channel")
    if health.mode == "shared" and channel not in (None, 6, 44, 149):
        eprint(
            "warning: shared mode needs the access point on channel 6, 44 or "
            f"149, but owly reports channel {channel}."
        )

    return health


# --------------------------------------------------------------------------
# Receivers and picking one
# --------------------------------------------------------------------------


@dataclass
class Peer:
    instance: str
    name: str
    addr: str


@dataclass
class Target:
    args: list[str]
    display: str


PEER_RE = re.compile(
    r'^\s*(?P<instance>\S+)\s+"(?P<name>(?:[^"\\]|\\.)*)"\s+\((?P<addr>.+)\)\s*$'
)
MAC_RE = re.compile(r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")

_RUST_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "0": "\0",
    "\\": "\\",
    '"': '"',
    "'": "'",
}


def rust_unescape(text: str) -> str:
    """Undo the escapes Rust's {:?} puts in a string."""
    out: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char != "\\" or i + 1 >= len(text):
            out.append(char)
            i += 1
            continue
        nxt = text[i + 1]
        if nxt in _RUST_ESCAPES:
            out.append(_RUST_ESCAPES[nxt])
            i += 2
            continue
        if nxt == "u" and i + 2 < len(text) and text[i + 2] == "{":
            end = text.find("}", i + 3)
            if end != -1:
                try:
                    out.append(chr(int(text[i + 3 : end], 16)))
                    i = end + 1
                    continue
                except ValueError:
                    pass
        # Unknown escape: keep both characters, rather than inventing.
        out.append(char)
        i += 1
    return "".join(out)


def parse_peer(line: str) -> Peer | None:
    match = PEER_RE.match(line)
    if not match:
        return None
    return Peer(
        instance=match.group("instance"),
        name=rust_unescape(match.group("name")),
        addr=match.group("addr"),
    )


def browse(
    owly: str,
    seconds: int,
    *,
    no_ble: bool,
    name: str | None,
    verbose: bool,
) -> list[Peer]:
    cmd = build_browse_cmd(owly, seconds, no_ble=no_ble, name=name)

    eprint(
        f"Looking for AirDrop receivers for {seconds}s… "
        "(on the iPhone: AirDrop > Everyone for 10 minutes, unlocked, nearby)"
    )
    if verbose:
        eprint("+ " + shlex.join(cmd))

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        raise ParrotError(f"could not start `{shlex.join(cmd)}`: {exc}") from exc

    peers: list[Peer] = []
    seen: set[str] = set()
    saw_output = False
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            # owly prints one receiver per line; sanitize control chars while showing.
            print(sanitize_terminal(line, keep_newlines=True), end="")
            if line.strip():
                saw_output = True
            peer = parse_peer(line.rstrip("\n"))
            if peer is not None and peer.addr not in seen:
                seen.add(peer.addr)
                peers.append(peer)
    except BaseException:
        # Ctrl-C/SIGTERM while owly is still browsing: don't wait out its
        # whole window before giving the radio back.
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        raise
    finally:
        proc.stdout.close()

    try:
        returncode = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise ParrotError("`owly browse` did not exit after its search window")
    if returncode != 0:
        raise ParrotError(f"`owly browse` failed with exit status {returncode}")
    if not peers and saw_output:
        raise ParrotError(
            "owly printed receivers, but in a format this wrapper does not "
            "understand. Use --to NAME with a name from the lines above, or "
            "update parrotdrop for this owly version."
        )
    return peers


def target_for(peer: Peer, peers: list[Peer]) -> Target:
    safe_name = sanitize_terminal(peer.name)
    duplicates = [item for item in peers if item.name == peer.name]
    has_mac = bool(MAC_RE.fullmatch(peer.instance))

    if "\0" in peer.name:
        if has_mac:
            return Target(
                [f"--mac={peer.instance}"],
                f"{safe_name} ({peer.instance})",
            )
        raise ParrotError(
            f"receiver {safe_name!r} contains a NUL byte and cannot be targeted by name"
        )

    if len(duplicates) > 1 and has_mac:
        # Names collide; owly can target an AWDL peer by MAC instead.
        return Target(
            [f"--mac={peer.instance}"],
            f"{safe_name} ({peer.instance})",
        )
    if len(duplicates) > 1:
        eprint(
            f"warning: {len(duplicates)} receivers are named {safe_name!r}; "
            "owly will use the first one that answers."
        )
    return Target([f"--to={peer.name}"], safe_name)


def choose_receiver(peers: list[Peer]) -> Target:
    if not peers:
        raise NoReceiverError(
            "no AirDrop receiver answered.\n"
            "Checklist:\n"
            "  • On the iPhone: Settings > General > AirDrop > "
            "\"Everyone for 10 minutes\".\n"
            "  • Unlock the iPhone and keep it within a few metres.\n"
            "  • Turn Bluetooth on: owly uses it to wake a sleeping iPhone.\n"
            "  • Open the share sheet once on the iPhone, then retry.\n"
            "  • Try a longer search: parrotdrop send --wait 60 FILE…"
        )

    if len(peers) == 1:
        target = target_for(peers[0], peers)
        eprint(f"Found {target.display}.")
        return target

    if not sys.stdin.isatty():
        listing = "\n".join(
            f"  • {sanitize_terminal(peer.name)}  ({sanitize_terminal(peer.addr)})"
            for peer in peers
        )
        raise ParrotError(
            "more than one receiver answered, and there is no terminal to ask "
            "which one to use.\n"
            "Pass --to NAME (or --first):\n"
            f"{listing}"
        )

    print("Nearby AirDrop receivers:")
    for index, peer in enumerate(peers, start=1):
        print(
            f"  {index}) {sanitize_terminal(peer.name)}  "
            f"({sanitize_terminal(peer.addr)})"
        )
    while True:
        try:
            answer = input(f"Choose 1-{len(peers)} [1]: ").strip() or "1"
        except EOFError as exc:
            raise ParrotError("no receiver was chosen") from exc
        if answer.isdigit() and 1 <= int(answer) <= len(peers):
            return target_for(peers[int(answer) - 1], peers)
        eprint(f"enter a number from 1 to {len(peers)}")


# --------------------------------------------------------------------------
# Files and sending
# --------------------------------------------------------------------------


def validate_files(items: Sequence[str]) -> list[Path]:
    files: list[Path] = []
    for item in items:
        if "\0" in item:
            raise ParrotError("file path cannot contain a NUL byte")
        path = Path(item).expanduser()
        if path.is_dir():
            raise ParrotError(
                f"{path} is a folder. AirDrop cannot send folders; compress it "
                f"first, for example:\n  zip -r {shlex.quote(path.name)}.zip "
                f"{shlex.quote(str(path))}"
            )
        if not path.exists():
            raise ParrotError(f"{path} does not exist")
        if not path.is_file():
            raise ParrotError(f"{path} is not a regular file")
        if not os.access(path, os.R_OK):
            raise ParrotError(f"{path} is not readable")
        # abspath(), not resolve(): keep a symlink's name, which is the name
        # the receiver sees.
        files.append(Path(os.path.abspath(path)))
    return files


def validate_urls(items: Sequence[str]) -> list[str]:
    urls: list[str] = []
    for item in items:
        url = item.strip()
        if not url or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
            raise ParrotError(
                f"{item!r} contains whitespace or control characters and is "
                "not a valid http(s) web link"
            )
        parsed = urllib.parse.urlparse(url)
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ParrotError(f"{item!r} has an invalid port in the URL") from exc
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ParrotError(
                f"{item!r} is not an http(s) web link. AirDrop links must "
                "start with http:// or https://"
            )
        urls.append(url)
    return urls


def send_payload(
    owly: str,
    target: Target,
    *,
    files: Sequence[Path],
    urls: Sequence[str],
    wait: int,
    no_ble: bool,
    name: str | None,
    verbose: bool,
) -> int:
    cmd = build_send_cmd(
        owly,
        target,
        files=files,
        urls=urls,
        wait=wait,
        no_ble=no_ble,
        name=name,
    )

    if verbose:
        eprint("+ " + shlex.join(cmd))

    try:
        return subprocess.run(cmd).returncode
    except OSError as exc:
        raise ParrotError(f"could not start `{shlex.join(cmd)}`: {exc}") from exc


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------


def cmd_doctor(args: argparse.Namespace) -> int:
    owly = find_owly()
    if args.json:
        try:
            return subprocess.run([owly, "doctor", "--json"]).returncode
        except OSError as exc:
            raise ParrotError(f"could not run owly: {exc}") from exc

    try:
        result = subprocess.run([owly, "doctor"])
    except OSError as exc:
        raise ParrotError(f"could not run owly: {exc}") from exc

    version = owly_version(owly)
    eprint("")
    eprint(f"owly: {version} ({owly})")
    eprint(f"Bluetooth: {'available' if bluetooth_present() else 'not found'}")
    eprint(f"parrotdrop: {__version__}")
    if result.returncode == 0:
        eprint("")
        eprint('Try: parrotdrop send --to "Your iPhone" FILE')
    return result.returncode


def cmd_browse(args: argparse.Namespace) -> int:
    owly = find_owly()
    name = validate_cli_value(args.name, "--name")
    health = preflight(owly, args)
    radio = Radio(
        owly,
        exclusive=mode_drops_wifi(health.mode),
        mode=health.mode,
        timeout=args.radio_timeout,
        lease_for=args.radio_for,
        verbose=args.verbose,
    )
    try:
        radio.acquire()
        peers = browse(
            owly,
            args.wait,
            no_ble=args.no_ble,
            name=name,
            verbose=args.verbose,
        )
        if peers:
            eprint(f"{len(peers)} receiver(s) answered.")
            return 0
        eprint("No receiver answered.")
        return 3
    finally:
        radio.release()


def cmd_send(args: argparse.Namespace) -> int:
    owly = find_owly()
    to_name = validate_cli_value(args.to, "--to")
    name = validate_cli_value(args.name, "--name")
    files = validate_files(args.files)
    urls = validate_urls(args.url)
    if files and urls:
        raise ParrotError("send files or --url web links, not both")
    if not files and not urls:
        raise ParrotError(
            "nothing to send. Give one or more FILE arguments, or --url URL."
        )
    health = preflight(owly, args)

    if urls:
        summary = f"{len(urls)} web link(s)"
    else:
        total = sum(path.stat().st_size for path in files)
        summary = f"{len(files)} file(s) ({human_size(total)})"
    mode_label = f"{health.mode} mode" if mode_drops_wifi(health.mode) else health.mode
    eprint(f"Sending {summary} ({mode_label}).")

    if args.dry_run:
        print("Would run:")
        print("  " + shlex.join(build_radio_up_cmd(owly, args.radio_for)))
        if to_name:
            target = Target([f"--to={to_name}"], sanitize_terminal(to_name))
        elif args.first:
            target = Target([], "the first receiver found")
        else:
            print(
                "  "
                + shlex.join(
                    build_browse_cmd(owly, args.wait, no_ble=args.no_ble, name=name)
                )
            )
            print("  <choose a receiver>")
            target = Target(["--to=NAME"], "NAME")
        send_cmd = build_send_cmd(
            owly,
            target,
            files=files,
            urls=urls,
            wait=args.wait,
            no_ble=args.no_ble,
            name=name,
        )
        print("  " + shlex.join(send_cmd))
        print("No radio was taken; this machine stays online.")
        return 0

    radio = Radio(
        owly,
        exclusive=mode_drops_wifi(health.mode),
        mode=health.mode,
        timeout=args.radio_timeout,
        lease_for=args.radio_for,
        verbose=args.verbose,
    )
    try:
        radio.acquire()
        if to_name:
            target = Target([f"--to={to_name}"], sanitize_terminal(to_name))
        elif args.first:
            target = Target([], "the first receiver found")
            eprint("Sending to the first receiver that answers…")
        else:
            target = choose_receiver(
                browse(
                    owly,
                    args.wait,
                    no_ble=args.no_ble,
                    name=name,
                    verbose=args.verbose,
                )
            )

        started = time.monotonic()
        code = send_payload(
            owly,
            target,
            files=files,
            urls=urls,
            wait=args.wait,
            no_ble=args.no_ble,
            name=name,
            verbose=args.verbose,
        )
        elapsed = time.monotonic() - started

        if code == 0:
            eprint(f"Delivered {summary} to {target.display} in {elapsed:.1f}s.")
        elif code == 1:
            eprint(f"{target.display} declined the transfer.")
        else:
            eprint(
                f"The transfer to {target.display} failed. Checklist:\n"
                "  • Keep the iPhone unlocked and near this computer.\n"
                '  • AirDrop must be on "Everyone for 10 minutes".\n'
                "  • If the iPhone stops seeing this computer, restart the iPhone.\n"
                "  • Retry with --wait 60; run `parrotdrop doctor` for details."
            )
        return code
    finally:
        radio.release()


def cmd_receive(args: argparse.Namespace) -> int:
    owly = find_owly()
    name = validate_cli_value(args.name, "--name")
    dir_arg = validate_cli_value(args.dir, "--dir")
    assert dir_arg is not None
    health = preflight(owly, args)

    directory = Path(os.path.abspath(Path(dir_arg).expanduser()))
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ParrotError(f"cannot create {directory}: {exc}") from exc
    if not directory.is_dir():
        raise ParrotError(f"{directory} is not a directory")

    eprint(
        "note: for receiving, open TCP "
        f"{RECEIVE_PORT} on awdl0, for example:\n"
        f"  sudo ufw allow in on awdl0 proto tcp to any port {RECEIVE_PORT}\n"
        "(This is only needed to receive; sending needs no firewall change.)"
    )

    radio = Radio(
        owly,
        exclusive=mode_drops_wifi(health.mode),
        mode=health.mode,
        timeout=args.radio_timeout,
        lease_for=args.radio_for,
        verbose=args.verbose,
    )
    cmd = [owly, "receive", f"--dir={directory}"]
    if name:
        cmd.append(f"--name={name}")
    if args.accept:
        cmd.append("--accept")
    if args.verbose:
        eprint("+ " + shlex.join(cmd))

    try:
        radio.acquire()
        try:
            return subprocess.run(cmd).returncode
        except OSError as exc:
            raise ParrotError(f"could not start `{shlex.join(cmd)}`: {exc}") from exc
    finally:
        radio.release()


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a whole number") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def non_negative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a whole number") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return value


def add_radio_options(parser: argparse.ArgumentParser, *, lease: int, ble: bool) -> None:
    parser.add_argument(
        "--radio-timeout",
        type=positive_int,
        default=DEFAULT_RADIO_TIMEOUT,
        metavar="SECONDS",
        help=f"how long to wait for awdl0 (default: {DEFAULT_RADIO_TIMEOUT})",
    )
    parser.add_argument(
        "--radio-for",
        type=non_negative_int,
        default=lease,
        metavar="SECONDS",
        help=(
            "safety lease: give the radio back after SECONDS even if this "
            f"program hangs (default: {lease}; 0 = until stopped)"
        ),
    )
    parser.add_argument(
        "--name",
        metavar="NAME",
        help="name nearby Apple devices see (default: the host name)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="show the exact owly commands and their diagnostics",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="continue even if exclusive/active_monitor mode would drop an SSH connection",
    )
    if ble:
        parser.add_argument(
            "--no-ble",
            action="store_true",
            help="don't use Bluetooth to wake sleeping Apple receivers",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="parrotdrop",
        description=(
            "Send files from Linux to iPhones and Macs over AirDrop, using "
            "Owly's userspace AWDL implementation."
        ),
        epilog=(
            "examples:\n"
            "  parrotdrop doctor\n"
            '  parrotdrop send --to "Jane\'s iPhone" photo.jpg video.mov\n'
            '  parrotdrop send --to "Jane\'s iPhone" --url https://example.com\n'
            "  parrotdrop send photo.jpg            # browse, then pick a receiver\n"
            "  parrotdrop send --first photo.jpg    # first receiver that answers\n"
            "  parrotdrop browse --wait 45\n"
            "  parrotdrop receive --dir ~/Downloads\n"
            "\n"
            "On Intel and active_monitor Wi-Fi cards AirDrop takes Wi-Fi down "
            "while the radio is up, and restores it when the command ends."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"parrotdrop {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor_parser = subparsers.add_parser(
        "doctor", help="check the Wi-Fi card, Bluetooth and Owly"
    )
    doctor_parser.add_argument(
        "--json", action="store_true", help="print owly's raw JSON report"
    )
    doctor_parser.set_defaults(func=cmd_doctor)

    browse_parser = subparsers.add_parser(
        "browse", help="list nearby AirDrop receivers"
    )
    browse_parser.add_argument(
        "--wait",
        type=positive_int,
        default=DEFAULT_WAIT,
        metavar="SECONDS",
        help=f"how long to search (default: {DEFAULT_WAIT})",
    )
    add_radio_options(browse_parser, lease=DEFAULT_LEASE_BROWSE, ble=True)
    browse_parser.set_defaults(func=cmd_browse)

    send_parser = subparsers.add_parser("send", help="send files or web links")
    send_parser.add_argument(
        "--wait",
        type=positive_int,
        default=DEFAULT_WAIT,
        metavar="SECONDS",
        help=f"how long to search for the receiver (default: {DEFAULT_WAIT})",
    )
    who = send_parser.add_mutually_exclusive_group()
    who.add_argument(
        "--to",
        metavar="NAME",
        help="receiver name from `parrotdrop browse` (skips the picker)",
    )
    who.add_argument(
        "--first",
        action="store_true",
        help="send to the first receiver that answers, without picking",
    )
    send_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would run, without taking the radio",
    )
    send_parser.add_argument(
        "--url",
        action="append",
        default=[],
        metavar="URL",
        help=(
            "send a web link instead of files (http/https; repeat for several "
            "links; cannot be mixed with FILE arguments)"
        ),
    )
    add_radio_options(send_parser, lease=DEFAULT_LEASE_SEND, ble=True)
    send_parser.add_argument(
        "files",
        nargs="*",
        metavar="FILE",
        help="files to send (omit when using --url)",
    )
    send_parser.set_defaults(func=cmd_send)

    receive_parser = subparsers.add_parser(
        "receive", help="receive files from Apple devices (needs a firewall rule)"
    )
    receive_parser.add_argument(
        "--dir",
        default=".",
        metavar="DIRECTORY",
        help="where received files go (default: current directory)",
    )
    receive_parser.add_argument(
        "--accept",
        action="store_true",
        help="accept every request without asking",
    )
    add_radio_options(receive_parser, lease=DEFAULT_LEASE_RECEIVE, ble=False)
    receive_parser.set_defaults(func=cmd_receive)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    def terminate(signum: int, _frame: object) -> NoReturn:
        raise KeyboardInterrupt

    # SIGTERM should run the same finally-blocks as Ctrl-C, so the radio is
    # given back rather than left to the lease timer.
    signal.signal(signal.SIGTERM, terminate)

    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        eprint("\nInterrupted.")
        return 130
    except NoReceiverError as exc:
        eprint(f"parrotdrop: {exc}")
        return 3
    except ParrotError as exc:
        eprint(f"parrotdrop: {exc}")
        return 4
    except subprocess.TimeoutExpired as exc:
        eprint(f"parrotdrop: timed out: {exc}")
        return 4


if __name__ == "__main__":
    sys.exit(main())
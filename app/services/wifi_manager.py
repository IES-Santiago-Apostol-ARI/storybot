"""WiFi manager service — wraps nmcli subprocess calls for WiFi operations."""

import asyncio
import json
import secrets
import shutil
import sys

# Prefix for the temporary profile name used while a new connection is
# being proven; leftovers from interrupted attempts are cleaned up.
TMP_PREFIX = "storybot-tmp-"

# Serializes connect() calls so two rapid attempts cannot interleave.
_CONNECT_LOCK = asyncio.Lock()


class WifiPasswordRequiredError(Exception):
    """Raised when a secure network needs a password but none was given.

    connect() raises it BEFORE running any command that modifies anything;
    the router maps it to {"ok": false, "error": "password_required"}.
    """


def _redact_args(args: list[str]) -> list[str]:
    """Return a copy of args with password/PSK values redacted."""
    out = list(args)
    for i, token in enumerate(out):
        if token in ("password", "wifi-sec.psk") and i + 1 < len(out):
            out[i + 1] = "***"
    return out


def _split_terse(line: str) -> list[str]:
    """Split one line of `nmcli -t` output into fields.

    nmcli escapes ':' and '\\' inside values with a backslash, so a plain
    split(":") breaks SSIDs or profile names that contain a colon.
    """
    fields: list[str] = []
    current: list[str] = []
    chars = iter(line)
    for ch in chars:
        if ch == "\\":
            current.append(next(chars, ""))
        elif ch == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(ch)
    fields.append("".join(current))
    return fields


def _key_mgmt_for(security: str | None) -> str | None:
    """Map an nmcli SECURITY column to a wifi-sec.key-mgmt value.

    None means an open network. Unknown networks default to WPA-PSK, which
    also covers WPA2/WPA3 transition-mode APs.
    """
    if security is None:
        return "wpa-psk"
    if security in ("", "--"):
        return None
    if "WPA3" in security and "WPA2" not in security and "WPA1" not in security:
        return "sae"
    return "wpa-psk"


async def _run_nmcli(*args: str, timeout_s: float = 20.0) -> tuple[str, str, int]:
    """Run nmcli command and return (stdout, stderr, returncode)."""
    proc = await asyncio.create_subprocess_exec(
        "nmcli",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        _log_event("nmcli_timeout", args=_redact_args(list(args)))
        return ("", "timeout", -1)
    return (
        stdout.decode().strip(),
        stderr.decode().strip(),
        proc.returncode if proc.returncode is not None else -1,
    )


def _log_event(event: str, **kwargs: object) -> None:
    """Structured JSON log to stderr (same pattern as swap_orchestrator)."""
    print(
        json.dumps({"event": event, **kwargs}),
        file=sys.stderr,
    )


class WifiManager:
    """Base contract for WiFi management operations."""

    is_mock: bool = False

    async def scan(self) -> list[dict]:
        raise NotImplementedError

    async def connect(self, ssid: str, password: str) -> bool:
        raise NotImplementedError

    async def disconnect(self) -> bool:
        raise NotImplementedError

    async def status(self) -> dict:
        raise NotImplementedError


class RealWifiManager(WifiManager):
    """Real WiFi manager wrapping nmcli subprocess calls."""

    is_mock: bool = False

    async def _detect_wifi_interface(self) -> str:
        """Detect the WiFi interface name at runtime.

        Returns the first wifi-type device from NetworkManager.
        Handles predictable naming (wlP1p1s0, wlx<mac>, wlan0).
        """
        stdout, _, rc = await _run_nmcli("-t", "-f", "DEVICE,TYPE", "device")
        if rc != 0:
            raise RuntimeError("Failed to list network devices")
        for line in stdout.splitlines():
            parts = line.split(":")
            if len(parts) == 2 and parts[1] == "wifi":
                return parts[0]
        raise RuntimeError("No WiFi interface found")

    async def scan(self) -> list[dict]:
        """Scan for WiFi networks.

        Lists networks forcing a fresh blocking scan (--rescan yes); falls
        back to cached results if that scan is denied or rate-limited.
        Filters out hidden networks (blank SSIDs) per D-06. nmcli lists one
        row per access point (BSSID), so an SSID served by several APs or
        on both 2.4 and 5 GHz is merged into a single entry with the
        strongest signal.
        """
        iface = await self._detect_wifi_interface()
        # List networks, forcing a fresh blocking scan. `--rescan yes` makes
        # nmcli perform a new scan and wait for the results, instead of
        # returning the stale cache — which often holds only the currently
        # connected AP and was the cause of "Actualizar" showing one network.
        stdout, rescan_stderr, rc = await _run_nmcli(
            "-t",
            "-f",
            "SSID,SIGNAL,SECURITY,IN-USE",
            "device",
            "wifi",
            "list",
            "ifname",
            iface,
            "--rescan",
            "yes",
        )
        if rc != 0:
            # A fresh scan may be denied (no polkit auth) or rate-limited.
            # Fall back to cached results so scan still returns something.
            _log_event(
                "wifi_rescan_failed",
                interface=iface,
                detail=rescan_stderr,
            )
            stdout, _, _ = await _run_nmcli(
                "-t",
                "-f",
                "SSID,SIGNAL,SECURITY,IN-USE",
                "device",
                "wifi",
                "list",
                "ifname",
                iface,
                "--rescan",
                "no",
            )
        by_ssid: dict[str, dict] = {}
        for line in stdout.splitlines():
            parts = _split_terse(line)
            # Filter blank SSIDs (D-06)
            if len(parts) >= 4 and parts[0]:
                try:
                    signal = int(parts[1])
                except (ValueError, IndexError):
                    continue
                security = parts[2] if parts[2] not in ("", "--") else "open"
                connected = parts[3] == "*"
                existing = by_ssid.get(parts[0])
                if existing is None:
                    by_ssid[parts[0]] = {
                        "ssid": parts[0],
                        "signal": signal,
                        "security": security,
                        "connected": connected,
                    }
                    continue
                if signal > existing["signal"]:
                    existing["signal"] = signal
                    existing["security"] = security
                existing["connected"] = existing["connected"] or connected
        return sorted(by_ssid.values(), key=lambda n: n["signal"], reverse=True)

    async def _lookup_security(self, iface: str, ssid: str) -> str | None:
        """Return the SECURITY column for ssid from the cached scan, or None."""
        stdout, _, rc = await _run_nmcli(
            "-t",
            "-f",
            "SSID,SECURITY",
            "device",
            "wifi",
            "list",
            "ifname",
            iface,
            "--rescan",
            "no",
        )
        if rc != 0:
            return None
        for line in stdout.splitlines():
            parts = _split_terse(line)
            if len(parts) >= 2 and parts[0] == ssid:
                return parts[1]
        return None

    async def _list_wireless_profiles(self) -> list[tuple[str, str, str]] | None:
        """Return (UUID, NAME, DEVICE) of saved 802-11-wireless profiles.

        On failure, logs the error and returns None: without the listing the
        connection to restore after a failed attempt is unknown.
        """
        stdout, stderr, rc = await _run_nmcli(
            "-t", "-f", "UUID,NAME,TYPE,DEVICE", "connection", "show"
        )
        if rc != 0:
            _log_event("wifi_profile_list_failed", detail=stderr)
            return None
        profiles: list[tuple[str, str, str]] = []
        for line in stdout.splitlines():
            parts = _split_terse(line)
            if len(parts) >= 4 and parts[2] == "802-11-wireless":
                profiles.append((parts[0], parts[1], parts[3]))
        return profiles

    async def _read_profile_ssid(self, uuid: str) -> str | None:
        """Return the real 802-11-wireless SSID of a profile, or None.

        None means the read failed; callers must not delete the profile.
        """
        stdout, _, rc = await _run_nmcli(
            "-e",
            "no",
            "-g",
            "802-11-wireless.ssid",
            "connection",
            "show",
            "uuid",
            uuid,
        )
        # -g prints the bare value (no field name) and -e no leaves it unescaped.
        return stdout if rc == 0 and stdout else None

    async def connect(self, ssid: str, password: str) -> bool:
        """Connect to a WiFi network without risking the current connection.

        The new profile is created under a temporary name
        (``storybot-tmp-<random>``) with autoconnect off and only activated
        once it works. Saved profiles are removed afterwards, matched by
        their REAL SSID (never by profile name). If activation fails, the
        temporary profile is deleted and the previously active profile is
        reactivated, so a wrong password can never leave the device offline.
        The whole operation runs under a module-level lock so two rapid
        attempts cannot interleave.
        """
        async with _CONNECT_LOCK:
            iface = await self._detect_wifi_interface()
            security = await self._lookup_security(iface, ssid)
            key_mgmt = _key_mgmt_for(security)
            if not password:
                if security is None:
                    # Unknown network: treat as open instead of guessing WPA.
                    key_mgmt = None
                elif key_mgmt is not None:
                    raise WifiPasswordRequiredError(ssid)

            # Snapshot saved profiles BEFORE touching anything.
            wireless = await self._list_wireless_profiles()
            if wireless is None:
                return False
            previous = next((uuid for uuid, _, dev in wireless if dev == iface), None)
            # Clean leftovers from interrupted attempts: temporary profiles
            # that are not active.
            for uuid, name, dev in wireless:
                if name.startswith(TMP_PREFIX) and dev in ("", "--"):
                    await _run_nmcli("connection", "delete", "uuid", uuid)

            # PSK passed in argv for now. A future variant using 'nmcli --ask'
            # with the password piped via stdin avoids a brief exposure in 'ps'
            # output, but requires manual verification on the Jetson hardware.
            temp_name = TMP_PREFIX + secrets.token_hex(4)
            add_args = [
                "connection",
                "add",
                "type",
                "wifi",
                "ifname",
                iface,
                "con-name",
                temp_name,
                "ssid",
                ssid,
                "connection.autoconnect",
                "no",
            ]
            if key_mgmt is not None:
                add_args += ["wifi-sec.key-mgmt", key_mgmt, "wifi-sec.psk", password]
            _, stderr, rc = await _run_nmcli(*add_args)
            if rc != 0:
                _log_event("wifi_profile_add_failed", ssid=ssid, detail=stderr)
                return False

            # Association + DHCP can take well over 20s on busy/mesh networks.
            _, stderr, rc = await _run_nmcli(
                "--wait",
                "60",
                "connection",
                "up",
                "id",
                temp_name,
                "ifname",
                iface,
                timeout_s=75.0,
            )
            if rc != 0:
                _log_event("wifi_connect_failed", ssid=ssid, detail=stderr)
                # A failure to delete the temporary profile must not prevent
                # reactivating the previous connection.
                await _run_nmcli("connection", "delete", "id", temp_name)
                if previous is not None:
                    _, restore_stderr, restore_rc = await _run_nmcli(
                        "--wait",
                        "30",
                        "connection",
                        "up",
                        "uuid",
                        previous,
                        timeout_s=40.0,
                    )
                    if restore_rc != 0:
                        _log_event(
                            "wifi_restore_failed",
                            ssid=ssid,
                            detail=restore_stderr,
                        )
                return False

            # It works: give the profile its real name and re-enable
            # autoconnect. If the rename fails, keep everything (including
            # the old profiles) and report success.
            _, stderr, rc = await _run_nmcli(
                "connection",
                "modify",
                "id",
                temp_name,
                "connection.id",
                ssid,
                "connection.autoconnect",
                "yes",
            )
            if rc != 0:
                _log_event("wifi_profile_rename_failed", ssid=ssid, detail=stderr)
                return True

            # Delete saved profiles whose REAL SSID matches exactly; the
            # profile name counts for nothing. A failed SSID read keeps
            # the profile.
            for uuid, _, _ in wireless:
                real_ssid = await self._read_profile_ssid(uuid)
                if real_ssid == ssid:
                    await _run_nmcli("connection", "delete", "uuid", uuid)
            return True

    async def disconnect(self) -> bool:
        """Disconnect from current WiFi without deleting the profile.

        Uses 'connection down' (not 'device disconnect') to allow
        auto-reconnect on next boot (WIFI-04 / D-03).
        """
        stdout, _, rc = await _run_nmcli(
            "-t",
            "-f",
            "NAME,TYPE,DEVICE",
            "connection",
            "show",
            "--active",
        )
        for line in stdout.splitlines():
            parts = _split_terse(line)
            if len(parts) >= 3 and parts[1] == "802-11-wireless":
                conn_name = parts[0]
                _, _, down_rc = await _run_nmcli("connection", "down", conn_name)
                return down_rc == 0
        return False  # No active WiFi connection

    async def status(self) -> dict:
        """Get current WiFi connection status."""
        iface = await self._detect_wifi_interface()
        stdout, _, rc = await _run_nmcli(
            "-t",
            "-f",
            "GENERAL.STATE,GENERAL.CONNECTION",
            "device",
            "show",
            iface,
        )
        state = "disconnected"
        connection = None
        for line in stdout.splitlines():
            if line.startswith("GENERAL.STATE:"):
                val = line.split(":", 1)[1]
                # NM states >= 100 are connected variants:
                # 100 (connected), 110 (local), 120 (site), 130 (global)
                try:
                    code = int(val.split()[0])
                    if code >= 100:
                        state = "connected"
                except (ValueError, IndexError):
                    pass
            elif line.startswith("GENERAL.CONNECTION:"):
                val = line.split(":", 1)[1]
                if val and val != "--":
                    connection = val
        return {"state": state, "ssid": connection, "interface": iface}


class MockWifiManager(WifiManager):
    """Mock WiFi manager for testing without WiFi hardware."""

    is_mock: bool = True

    async def scan(self) -> list[dict]:
        return [
            {
                "ssid": "MockNetwork1",
                "signal": 85,
                "security": "WPA2",
                "connected": False,
            },
            {
                "ssid": "MockNetwork2",
                "signal": 60,
                "security": "open",
                "connected": False,
            },
        ]

    async def connect(self, ssid: str, password: str) -> bool:
        return True

    async def disconnect(self) -> bool:
        return True

    async def status(self) -> dict:
        return {"state": "disconnected", "ssid": None, "interface": "mock0"}


def create_wifi_manager() -> WifiManager:
    """Create appropriate WiFi manager based on nmcli availability.

    Returns:
        RealWifiManager if nmcli is available, else MockWifiManager.
    """
    if shutil.which("nmcli"):
        return RealWifiManager()
    return MockWifiManager()

"""Tests for wifi_manager — WiFi service with nmcli subprocess wrapping."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.models.wifi import WifiConnectRequest, WifiNetwork, WifiStatus
from app.services.wifi_manager import (
    MockWifiManager,
    RealWifiManager,
    WifiManager,
    _run_nmcli,
    create_wifi_manager,
)

# ---------------------------------------------------------------------------
# Subprocess mock helper (same pattern as test_swap_orchestrator.py)
# ---------------------------------------------------------------------------


def _make_subprocess_mock(returncode=0, stdout=b"", stderr=b""):
    proc = AsyncMock()
    proc.wait = AsyncMock()
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    proc.returncode = returncode
    return proc


# ---------------------------------------------------------------------------
# Pydantic Models
# ---------------------------------------------------------------------------


class TestWifiNetworkModel:
    """WifiNetwork model validation."""

    def test_valid_network(self):
        net = WifiNetwork(ssid="MyNetwork", signal=85, security="WPA2", connected=True)
        assert net.ssid == "MyNetwork"
        assert net.signal == 85
        assert net.security == "WPA2"
        assert net.connected is True

    def test_connected_defaults_false(self):
        net = WifiNetwork(ssid="OpenNet", signal=50, security="open")
        assert net.connected is False

    def test_signal_out_of_range_rejected(self):
        with pytest.raises(Exception):
            WifiNetwork(ssid="A", signal=150, security="WPA2")

    def test_negative_signal_rejected(self):
        with pytest.raises(Exception):
            WifiNetwork(ssid="A", signal=-1, security="WPA2")


class TestWifiConnectRequestModel:
    """WifiConnectRequest model validation."""

    def test_valid_request(self):
        req = WifiConnectRequest(ssid="Home", password="secret123")
        assert req.ssid == "Home"
        assert req.password == "secret123"

    def test_empty_ssid_rejected(self):
        with pytest.raises(Exception):
            WifiConnectRequest(ssid="", password="secret123")

    def test_short_password_rejected(self):
        with pytest.raises(Exception):
            WifiConnectRequest(ssid="Home", password="short")

    def test_empty_password_allowed_for_open_network(self):
        """An empty password is valid (open network)."""
        req = WifiConnectRequest(ssid="OpenNet", password="")
        assert req.password == ""

    def test_seven_char_password_rejected(self):
        with pytest.raises(Exception):
            WifiConnectRequest(ssid="Home", password="1234567")

    def test_eight_char_password_valid(self):
        req = WifiConnectRequest(ssid="Home", password="12345678")
        assert req.password == "12345678"

    def test_missing_password_rejected(self):
        with pytest.raises(Exception):
            WifiConnectRequest(ssid="Home")

    def test_ssid_starting_with_dash_rejected(self):
        with pytest.raises(Exception):
            WifiConnectRequest(ssid="-test", password="secret123")


class TestWifiStatusModel:
    """WifiStatus model validation."""

    def test_connected_status(self):
        st = WifiStatus(state="connected", ssid="Home", interface="wlan0")
        assert st.state == "connected"
        assert st.ssid == "Home"
        assert st.interface == "wlan0"

    def test_disconnected_status_ssid_optional(self):
        st = WifiStatus(state="disconnected", interface="wlan0")
        assert st.ssid is None


# ---------------------------------------------------------------------------
# Interface Detection (D-10)
# ---------------------------------------------------------------------------


class TestInterfaceDetection:
    """RealWifiManager._detect_wifi_interface auto-detects WiFi iface."""

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_detects_wifi_interface(self, mock_exec):
        proc = _make_subprocess_mock(stdout=b"eth0:ethernet\nwlP1p1s0:wifi\n")
        mock_exec.return_value = proc
        mgr = RealWifiManager()
        iface = await mgr._detect_wifi_interface()
        assert iface == "wlP1p1s0"

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_detects_wlx_mac_format(self, mock_exec):
        proc = _make_subprocess_mock(stdout=b"wlx001122334455:wifi\neth0:ethernet\n")
        mock_exec.return_value = proc
        mgr = RealWifiManager()
        iface = await mgr._detect_wifi_interface()
        assert iface == "wlx001122334455"

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_no_wifi_interface_raises(self, mock_exec):
        proc = _make_subprocess_mock(stdout=b"eth0:ethernet\n")
        mock_exec.return_value = proc
        mgr = RealWifiManager()
        with pytest.raises(RuntimeError, match="No WiFi interface found"):
            await mgr._detect_wifi_interface()


# ---------------------------------------------------------------------------
# Scan (D-04, D-05, D-06)
# ---------------------------------------------------------------------------


class TestScan:
    """RealWifiManager.scan() parses nmcli terse output."""

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_scan_parses_terse_output(self, mock_exec):
        # First call: device list for interface detection
        # Second call: wifi list with blocking --rescan yes
        detect_proc = _make_subprocess_mock(stdout=b"wlP1p1s0:wifi\neth0:ethernet\n")
        list_proc = _make_subprocess_mock(
            stdout=b"MyNetwork:85:WPA2:*\nOpenNet:42:--:\n"
        )
        mock_exec.side_effect = [detect_proc, list_proc]
        mgr = RealWifiManager()
        result = await mgr.scan()
        # The list command must force a fresh blocking scan, not read cache.
        list_args = mock_exec.call_args_list[1].args
        assert "--rescan" in list_args
        assert list_args[list_args.index("--rescan") + 1] == "yes"
        assert len(result) == 2
        assert result[0]["ssid"] == "MyNetwork"
        assert result[0]["signal"] == 85
        assert result[0]["security"] == "WPA2"
        assert result[0]["connected"] is True
        assert result[1]["ssid"] == "OpenNet"
        assert result[1]["security"] == "open"
        assert result[1]["connected"] is False

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_scan_filters_blank_ssids(self, mock_exec):
        """Hidden networks (blank SSIDs) are filtered out (D-06)."""
        detect_proc = _make_subprocess_mock(stdout=b"wlP1p1s0:wifi\n")
        list_proc = _make_subprocess_mock(stdout=b":30:WPA2:\nMyNetwork:85:WPA2:*\n")
        mock_exec.side_effect = [detect_proc, list_proc]
        mgr = RealWifiManager()
        result = await mgr.scan()
        assert len(result) == 1
        assert result[0]["ssid"] == "MyNetwork"

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_scan_merges_access_points_with_same_ssid(self, mock_exec):
        """One row per BSSID in nmcli -> one entry per SSID, strongest signal."""
        detect_proc = _make_subprocess_mock(stdout=b"wlP1p1s0:wifi\n")
        list_proc = _make_subprocess_mock(
            stdout=(
                b"ateca:81:WPA2: \n"
                b"Other:90:WPA2: \n"
                b"ateca:100:WPA2: \n"
                b"ateca:95:WPA2:*\n"
            )
        )
        mock_exec.side_effect = [detect_proc, list_proc]
        mgr = RealWifiManager()
        result = await mgr.scan()
        assert [n["ssid"] for n in result] == ["ateca", "Other"]
        assert result[0]["signal"] == 100
        assert result[0]["connected"] is True

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_scan_unescapes_colons_in_ssid(self, mock_exec):
        detect_proc = _make_subprocess_mock(stdout=b"wlP1p1s0:wifi\n")
        list_proc = _make_subprocess_mock(stdout=b"Cafe\\:Bar:70:WPA2:\n")
        mock_exec.side_effect = [detect_proc, list_proc]
        mgr = RealWifiManager()
        result = await mgr.scan()
        assert result[0]["ssid"] == "Cafe:Bar"
        assert result[0]["signal"] == 70

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_rescan_failure_falls_back_to_cache(self, mock_exec):
        """If the blocking rescan is denied, fall back to cached results."""
        detect_proc = _make_subprocess_mock(stdout=b"wlP1p1s0:wifi\n")
        # Fresh --rescan yes list fails (e.g. not authorized / rate-limited)
        rescan_list_proc = _make_subprocess_mock(
            returncode=1, stderr=b"Error: not authorized"
        )
        # Fallback cached list (--rescan no) succeeds
        cached_list_proc = _make_subprocess_mock(stdout=b"MyNetwork:85:WPA2:*\n")
        mock_exec.side_effect = [detect_proc, rescan_list_proc, cached_list_proc]
        mgr = RealWifiManager()
        result = await mgr.scan()
        assert len(result) == 1
        # Fallback list must explicitly request cached results.
        fallback_args = mock_exec.call_args_list[2].args
        assert "--rescan" in fallback_args
        assert fallback_args[fallback_args.index("--rescan") + 1] == "no"

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_scan_includes_signal_security_connected_fields(self, mock_exec):
        """D-05: scan returns ssid, signal, security, connected fields."""
        detect_proc = _make_subprocess_mock(stdout=b"wlP1p1s0:wifi\n")
        list_proc = _make_subprocess_mock(stdout=b"TestNet:75:WPA3:*\n")
        mock_exec.side_effect = [detect_proc, list_proc]
        mgr = RealWifiManager()
        result = await mgr.scan()
        assert len(result) == 1
        net = result[0]
        assert "ssid" in net
        assert "signal" in net
        assert "security" in net
        assert "connected" in net


# ---------------------------------------------------------------------------
# Connect (D-01, WIFI-04)
# ---------------------------------------------------------------------------


class TestConnect:
    """RealWifiManager.connect(ssid, password) builds an explicit NM profile."""

    @staticmethod
    def _procs(security=b"MyNetwork:WPA2\n", profiles=b"", add_rc=0, up_rc=0):
        """detect, security lookup, profile list, add, up, then modify on
        success or delete of the temporary profile on failure."""
        return [
            _make_subprocess_mock(stdout=b"wlP1p1s0:wifi\n"),
            _make_subprocess_mock(stdout=security),
            _make_subprocess_mock(stdout=profiles),
            _make_subprocess_mock(returncode=add_rc),
            _make_subprocess_mock(
                returncode=up_rc,
                stderr=b"Error: Secrets were required, but not provided.\n",
            ),
            _make_subprocess_mock(returncode=0),
        ]

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_connect_returns_true_on_success(self, mock_exec):
        mock_exec.side_effect = self._procs()
        mgr = RealWifiManager()
        assert await mgr.connect("MyNetwork", "secret123") is True

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_connect_failure_deletes_new_profile(self, mock_exec):
        """A failed activation (e.g. wrong password) must not leave a profile."""
        mock_exec.side_effect = self._procs(up_rc=4)
        mgr = RealWifiManager()
        assert await mgr.connect("MyNetwork", "badpass123") is False
        delete_args = mock_exec.call_args_list[5].args
        assert delete_args[1:3] == ("connection", "delete")
        assert delete_args[3] == "id"
        assert delete_args[4].startswith("storybot-tmp-")

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_connect_add_failure_returns_false(self, mock_exec):
        mock_exec.side_effect = self._procs(add_rc=2)
        mgr = RealWifiManager()
        assert await mgr.connect("MyNetwork", "secret123") is False
        assert mock_exec.call_count == 4

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_connect_adds_wpa_psk_profile(self, mock_exec):
        mock_exec.side_effect = self._procs()
        mgr = RealWifiManager()
        await mgr.connect("MyNetwork", "testpass123")
        add_args = mock_exec.call_args_list[3].args
        assert add_args[1:3] == ("connection", "add")
        assert add_args[add_args.index("ssid") + 1] == "MyNetwork"
        assert add_args[add_args.index("ifname") + 1] == "wlP1p1s0"
        assert add_args[add_args.index("wifi-sec.key-mgmt") + 1] == "wpa-psk"
        assert add_args[add_args.index("wifi-sec.psk") + 1] == "testpass123"
        # The profile is added under a temporary name, not the SSID.
        temp_name = add_args[add_args.index("con-name") + 1]
        assert temp_name.startswith("storybot-tmp-")
        up_args = mock_exec.call_args_list[4].args
        assert "up" in up_args
        assert up_args[up_args.index("id") + 1] == temp_name

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_connect_wpa3_only_uses_sae(self, mock_exec):
        mock_exec.side_effect = self._procs(security=b"MyNetwork:WPA3\n")
        mgr = RealWifiManager()
        await mgr.connect("MyNetwork", "testpass123")
        add_args = mock_exec.call_args_list[3].args
        assert add_args[add_args.index("wifi-sec.key-mgmt") + 1] == "sae"

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_connect_open_network_has_no_security(self, mock_exec):
        mock_exec.side_effect = self._procs(security=b"MyNetwork:\n")
        mgr = RealWifiManager()
        await mgr.connect("MyNetwork", "00000000")
        add_args = mock_exec.call_args_list[3].args
        assert "wifi-sec.key-mgmt" not in add_args
        assert "00000000" not in add_args

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_connect_deletes_profiles_with_same_real_ssid(self, mock_exec):
        """After success, profiles whose REAL SSID matches are removed by
        UUID; profile names and other types are irrelevant."""
        profiles = (
            b"u1:MyNetwork:802-11-wireless:\n"
            b"u2:MyNetwork 1:802-11-wireless:\n"
            b"u3:MyNetworkGuest:802-11-wireless:\n"
            b"u4:MyNetwork:802-3-ethernet:\n"
        )
        procs = self._procs(profiles=profiles)
        # Real-SSID read + delete per matching profile (u4 is ethernet,
        # never read). u3's real SSID does not match, so it is not deleted.
        procs += [
            _make_subprocess_mock(stdout=b"MyNetwork\n"),
            _make_subprocess_mock(),  # delete u1
            _make_subprocess_mock(stdout=b"MyNetwork\n"),
            _make_subprocess_mock(),  # delete u2
            _make_subprocess_mock(stdout=b"MyNetworkGuest\n"),
        ]
        mock_exec.side_effect = procs
        mgr = RealWifiManager()
        assert await mgr.connect("MyNetwork", "secret123") is True
        deleted = [
            c.args[-1]
            for c in mock_exec.call_args_list
            if c.args[1:3] == ("connection", "delete")
        ]
        assert deleted == ["u1", "u2"]


# ---------------------------------------------------------------------------
# Disconnect (D-03, WIFI-05)
# ---------------------------------------------------------------------------


class TestDisconnect:
    """RealWifiManager.disconnect() uses 'connection down' (D-03)."""

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_disconnect_uses_connection_down(self, mock_exec):
        """Verify disconnect uses 'connection down', not 'device disconnect'."""
        active_proc = _make_subprocess_mock(
            stdout=b"MyNetwork:802-11-wireless:wlP1p1s0\n"
        )
        down_proc = _make_subprocess_mock(returncode=0)
        mock_exec.side_effect = [active_proc, down_proc]
        mgr = RealWifiManager()
        result = await mgr.disconnect()
        assert result is True
        # Second call should be 'connection down'
        down_call = mock_exec.call_args_list[1]
        assert "connection" in down_call[0]
        assert "down" in down_call[0]
        assert "MyNetwork" in down_call[0]

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_disconnect_returns_false_no_active_wifi(self, mock_exec):
        """No active WiFi connection -> returns False."""
        active_proc = _make_subprocess_mock(stdout=b"eth0:802-3-ethernet:eth0\n")
        mock_exec.return_value = active_proc
        mgr = RealWifiManager()
        result = await mgr.disconnect()
        assert result is False

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_disconnect_returns_false_on_failure(self, mock_exec):
        active_proc = _make_subprocess_mock(
            stdout=b"MyNetwork:802-11-wireless:wlP1p1s0\n"
        )
        down_proc = _make_subprocess_mock(returncode=1)
        mock_exec.side_effect = [active_proc, down_proc]
        mgr = RealWifiManager()
        result = await mgr.disconnect()
        assert result is False

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_disconnect_handles_colon_in_profile_name(self, mock_exec):
        """A profile name containing ':' (escaped as 'Mi\\:Red' in nmcli -t
        output) must reach 'connection down' unescaped."""
        active_proc = _make_subprocess_mock(
            stdout=b"Mi\\:Red:802-11-wireless:wlP1p1s0\n"
        )
        down_proc = _make_subprocess_mock(returncode=0)
        mock_exec.side_effect = [active_proc, down_proc]
        mgr = RealWifiManager()
        result = await mgr.disconnect()
        assert result is True
        down_args = mock_exec.call_args_list[1].args
        assert down_args[-1] == "Mi:Red"


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


class TestStatus:
    """RealWifiManager.status() returns state, ssid, interface."""

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_status_connected(self, mock_exec):
        detect_proc = _make_subprocess_mock(stdout=b"wlP1p1s0:wifi\n")
        show_proc = _make_subprocess_mock(
            stdout=b"GENERAL.STATE:100 (connected)\nGENERAL.CONNECTION:MyNetwork\n"
        )
        mock_exec.side_effect = [detect_proc, show_proc]
        mgr = RealWifiManager()
        result = await mgr.status()
        assert result["state"] == "connected"
        assert result["ssid"] == "MyNetwork"
        assert result["interface"] == "wlP1p1s0"

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_status_disconnected(self, mock_exec):
        detect_proc = _make_subprocess_mock(stdout=b"wlP1p1s0:wifi\n")
        show_proc = _make_subprocess_mock(
            stdout=b"GENERAL.STATE:30 (disconnected)\nGENERAL.CONNECTION:--\n"
        )
        mock_exec.side_effect = [detect_proc, show_proc]
        mgr = RealWifiManager()
        result = await mgr.status()
        assert result["state"] == "disconnected"
        assert result["ssid"] is None
        assert result["interface"] == "wlP1p1s0"


# ---------------------------------------------------------------------------
# MockWifiManager (D-08)
# ---------------------------------------------------------------------------


class TestMockWifiManager:
    """MockWifiManager returns fake data for testing."""

    def test_is_mock_true(self):
        mgr = MockWifiManager()
        assert mgr.is_mock is True

    async def test_scan_returns_two_networks(self):
        mgr = MockWifiManager()
        result = await mgr.scan()
        assert len(result) == 2
        assert all("ssid" in n for n in result)

    async def test_connect_always_succeeds(self):
        mgr = MockWifiManager()
        result = await mgr.connect("AnyNetwork", "anypassword")
        assert result is True

    async def test_disconnect_always_succeeds(self):
        mgr = MockWifiManager()
        result = await mgr.disconnect()
        assert result is True

    async def test_status_returns_disconnected(self):
        mgr = MockWifiManager()
        result = await mgr.status()
        assert result["state"] == "disconnected"
        assert result["ssid"] is None
        assert result["interface"] == "mock0"


# ---------------------------------------------------------------------------
# Factory (D-08, D-09)
# ---------------------------------------------------------------------------


class TestFactory:
    """create_wifi_manager() returns Real or Mock based on nmcli availability."""

    @patch("app.services.wifi_manager.shutil.which", return_value="/usr/bin/nmcli")
    def test_factory_returns_real_when_nmcli_available(self, mock_which):
        mgr = create_wifi_manager()
        assert isinstance(mgr, RealWifiManager)
        assert mgr.is_mock is False

    @patch("app.services.wifi_manager.shutil.which", return_value=None)
    def test_factory_returns_mock_when_nmcli_missing(self, mock_which):
        mgr = create_wifi_manager()
        assert isinstance(mgr, MockWifiManager)
        assert mgr.is_mock is True

    @patch("app.services.wifi_manager.shutil.which", return_value=None)
    def test_factory_creates_new_instance_each_call(self, mock_which):
        """D-09: factory is called per-request, no singleton."""
        mgr1 = create_wifi_manager()
        mgr2 = create_wifi_manager()
        assert mgr1 is not mgr2


# ---------------------------------------------------------------------------
# Base class contract
# ---------------------------------------------------------------------------


class TestWifiManagerBaseClass:
    """WifiManager base class defines interface and raises NotImplementedError."""

    def test_base_class_is_mock_false(self):
        mgr = WifiManager()
        assert mgr.is_mock is False

    async def test_base_scan_raises(self):
        mgr = WifiManager()
        with pytest.raises(NotImplementedError):
            await mgr.scan()

    async def test_base_connect_raises(self):
        mgr = WifiManager()
        with pytest.raises(NotImplementedError):
            await mgr.connect("ssid", "password")

    async def test_base_disconnect_raises(self):
        mgr = WifiManager()
        with pytest.raises(NotImplementedError):
            await mgr.disconnect()

    async def test_base_status_raises(self):
        mgr = WifiManager()
        with pytest.raises(NotImplementedError):
            await mgr.status()


# ---------------------------------------------------------------------------
# Timeout behavior
# ---------------------------------------------------------------------------


class TestTimeout:
    """_run_nmcli timeout kills hanging processes and logs structured JSON."""

    @staticmethod
    def _hanging_proc():
        """A subprocess mock whose communicate() never resolves."""
        from unittest.mock import Mock

        async def never_resolves():
            await asyncio.Event().wait()

        proc = AsyncMock()
        proc.wait = AsyncMock()
        proc.communicate = AsyncMock(side_effect=never_resolves)
        proc.returncode = None
        proc.kill = Mock()
        return proc

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    @patch("app.services.wifi_manager._log_event")
    async def test_run_nmcli_times_out_and_kills_process(self, mock_log, mock_exec):
        """A wedged nmcli is killed, logged, and reported as an ordinary failure.

        Uses a tiny timeout_s so the suite does not wait the 20 s default.
        """
        proc = self._hanging_proc()
        mock_exec.return_value = proc

        stdout, stderr, rc = await _run_nmcli("device", "wifi", timeout_s=0.01)

        assert (stdout, stderr, rc) == ("", "timeout", -1)
        proc.kill.assert_called_once()

        timeout_calls = [
            c for c in mock_log.call_args_list if c[0] and c[0][0] == "nmcli_timeout"
        ]
        assert len(timeout_calls) == 1
        assert timeout_calls[0][1]["args"] == ["device", "wifi"]

    async def test_scan_degrades_to_empty_list_on_timeout(self):
        """scan() treats the timeout tuple as an ordinary rc != 0 failure.

        Interface detection succeeds; both the fresh-scan and the cached
        fallback listing time out, so the caller gets an empty list rather
        than a hang or an exception.
        """
        results = [
            ("wlP1p1s0:wifi", "", 0),  # _detect_wifi_interface
            ("", "timeout", -1),  # list --rescan yes
            ("", "timeout", -1),  # cached fallback list
        ]

        async def scripted_nmcli(*args, **kwargs):
            return results.pop(0)

        with patch("app.services.wifi_manager._run_nmcli", side_effect=scripted_nmcli):
            result = await RealWifiManager().scan()

        assert result == []

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    @patch("app.services.wifi_manager._log_event")
    async def test_timeout_log_redacts_password(self, mock_log, mock_exec):
        """A connect() timeout must NOT log the password in clear text."""
        proc = self._hanging_proc()
        mock_exec.return_value = proc

        await _run_nmcli(
            "device",
            "wifi",
            "connect",
            "HomeNet",
            "password",
            "SuperSecret123",
            "ifname",
            "wlan0",
            timeout_s=0.01,
        )

        timeout_calls = [
            c for c in mock_log.call_args_list if c[0] and c[0][0] == "nmcli_timeout"
        ]
        assert len(timeout_calls) == 1
        logged_args = timeout_calls[0][1]["args"]
        assert "SuperSecret123" not in logged_args
        assert "HomeNet" in logged_args
        assert "wlan0" in logged_args
        assert logged_args[4] == "password"
        assert logged_args[5] == "***"

    @patch("app.services.wifi_manager.asyncio.create_subprocess_exec")
    async def test_timeout_reaps_zombie(self, mock_exec):
        """After kill(), _run_nmcli must await proc.wait() to reap the zombie."""
        proc = self._hanging_proc()
        mock_exec.return_value = proc

        await _run_nmcli("device", "wifi", timeout_s=0.01)

        proc.wait.assert_called_once()

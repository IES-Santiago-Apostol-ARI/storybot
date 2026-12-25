"""Safety tests for WifiManager.connect: a wrong password must never leave
the robot without WiFi.

Uses a stateful fake nmcli (profiles with uuid/name/type/real SSID/
autoconnect, which profile is active, which keys are good) that replaces
`_run_nmcli` and raises on any command it does not know. Real nmcli is
NEVER executed from these tests.
"""

import asyncio
import json
from unittest.mock import patch

import pytest

from app.services.wifi_manager import (
    TMP_PREFIX,
    RealWifiManager,
    WifiPasswordRequiredError,
)

IFACE = "wlan0"


def _t(value: str) -> str:
    """Escape a value for nmcli -t output (backslash and colon)."""
    return value.replace("\\", "\\\\").replace(":", "\\:")


class FakeNmcli:
    """Stateful fake nmcli replacing `app.services.wifi_manager._run_nmcli`.

    State: saved profiles (uuid, name, type, real SSID, autoconnect), which
    profile is active on the WiFi interface, visible networks and their
    SECURITY column, and which (ssid, password) pairs are accepted.
    Unknown commands raise AssertionError. Failure injection goes through
    `self.fail` (op -> (rc, stderr) or the string "timeout").
    """

    def __init__(self, good_passwords=None, profiles=None, active=None):
        # uuid -> {"name", "type", "ssid", "autoconnect", "psk"}
        self.profiles: dict[str, dict] = {}
        for uuid_, name, ptype, ssid, autoconnect in profiles or []:
            self.profiles[uuid_] = {
                "name": name,
                "type": ptype,
                "ssid": ssid,
                "autoconnect": autoconnect,
                "psk": None,
            }
        self.active = active  # uuid active on IFACE, or None
        self.networks: dict[str, str] = {}  # ssid -> SECURITY column
        self.good_passwords = good_passwords or {}  # ssid -> correct password
        self.calls: list[tuple] = []
        self.order: list[str] = []  # short op labels, e.g. "add:Home"
        self.fail: dict[str, tuple | str] = {}
        self.hold_up: dict[str, asyncio.Event] = {}  # ssid -> gate activation
        self.reached = asyncio.Event()  # set when a held activation starts
        self._next_uuid = 0

    # -- helpers ----------------------------------------------------------

    def _fail_result(self, op: str):
        result = self.fail[op]
        if result == "timeout":
            return ("", "timeout", -1)
        rc, stderr = result
        return ("", stderr, rc)

    def _by_name(self, name: str) -> tuple[str, dict]:
        for uuid_, p in self.profiles.items():
            if p["name"] == name:
                return uuid_, p
        raise AssertionError(f"no profile named {name!r}")

    # -- dispatch ---------------------------------------------------------

    async def __call__(self, *args, timeout_s: float = 20.0):
        self.calls.append(args)
        a = list(args)

        # nmcli -t -f DEVICE,TYPE device
        if a[:3] == ["-t", "-f", "DEVICE,TYPE"] and a[3:] == ["device"]:
            return (f"eth0:ethernet\n{IFACE}:wifi\n", "", 0)

        # nmcli -t -f SSID,SECURITY device wifi list ...
        if a[:3] == ["-t", "-f", "SSID,SECURITY"]:
            lines = [
                f"{_t(ssid)}:{_t(security)}" for ssid, security in self.networks.items()
            ]
            return ("\n".join(lines), "", 0)

        # nmcli -t -f UUID,NAME,TYPE,DEVICE connection show
        if a[:3] == ["-t", "-f", "UUID,NAME,TYPE,DEVICE"] and a[3:] == [
            "connection",
            "show",
        ]:
            if "list" in self.fail:
                return self._fail_result("list")
            lines = []
            for uuid_, p in self.profiles.items():
                dev = IFACE if uuid_ == self.active else ""
                lines.append(f"{_t(uuid_)}:{_t(p['name'])}:{p['type']}:{_t(dev)}")
            return ("\n".join(lines), "", 0)

        # nmcli connection add ...
        if a[:2] == ["connection", "add"]:
            ssid = a[a.index("ssid") + 1]
            self.order.append(f"add:{ssid}")
            if "add" in self.fail:
                return self._fail_result("add")
            self._next_uuid += 1
            uuid_ = f"new-{self._next_uuid}"
            self.profiles[uuid_] = {
                "name": a[a.index("con-name") + 1],
                "type": "802-11-wireless",
                "ssid": ssid,
                "autoconnect": a[a.index("connection.autoconnect") + 1],
                "psk": a[a.index("wifi-sec.psk") + 1] if "wifi-sec.psk" in a else None,
            }
            return ("", "", 0)

        # nmcli --wait 60 connection up id <temp> ifname <iface>
        if a[:2] == ["--wait", "60"]:
            assert a[2:5] == ["connection", "up", "id"], a
            uuid_, p = self._by_name(a[a.index("id") + 1])
            ssid = p["ssid"]
            self.order.append(f"up:{ssid}")
            if ssid in self.hold_up:
                self.reached.set()
                await self.hold_up[ssid].wait()
            if "up" in self.fail:
                return self._fail_result("up")
            if p["psk"] is not None:
                expected = self.good_passwords.get(ssid)
                if expected is None or p["psk"] != expected:
                    return (
                        "Error: Secrets were required, but not provided.",
                        "",
                        4,
                    )
            self.active = uuid_
            return ("", "", 0)

        # nmcli --wait 30 connection up uuid <previous>
        if a[:2] == ["--wait", "30"]:
            assert a[2:5] == ["connection", "up", "uuid"], a
            uuid_ = a[a.index("uuid") + 1]
            self.order.append(f"restore:{uuid_}")
            if "restore" in self.fail:
                return self._fail_result("restore")
            self.active = uuid_
            return ("", "", 0)

        # nmcli connection delete id|uuid <value>
        if a[:2] == ["connection", "delete"]:
            if a[2] == "id":
                uuid_, _ = self._by_name(a[3])
            else:
                uuid_ = a[3]
            name = self.profiles[uuid_]["name"]
            self.order.append(f"delete:{name}")
            if "delete" in self.fail:
                return self._fail_result("delete")
            del self.profiles[uuid_]
            if self.active == uuid_:
                self.active = None
            return ("", "", 0)

        # nmcli connection modify id <temp> connection.id <ssid> ...
        if a[:2] == ["connection", "modify"]:
            uuid_ = self._by_name(a[3])[0]
            p = self.profiles[uuid_]
            self.order.append(f"modify:{a[a.index('connection.id') + 1]}")
            if "modify" in self.fail:
                return self._fail_result("modify")
            p["name"] = a[a.index("connection.id") + 1]
            p["autoconnect"] = a[a.index("connection.autoconnect") + 1]
            return ("", "", 0)

        # nmcli -e no -g 802-11-wireless.ssid connection show uuid <uuid>
        if (
            a[:3] == ["-e", "no", "-g"]
            and a[3] == "802-11-wireless.ssid"
            and a[4:7] == ["connection", "show", "uuid"]
        ):
            if "ssid_read" in self.fail:
                return self._fail_result("ssid_read")
            p = self.profiles.get(a[7])
            if p is None or p["type"] != "802-11-wireless":
                return ("", "", 1)
            # Real nmcli: -g prints the bare value, and -e no leaves it unescaped.
            return (p["ssid"], "", 0)

        raise AssertionError(f"unexpected nmcli call: {args}")


async def _connect(fake: FakeNmcli, ssid: str, password: str) -> bool:
    """Run connect() against the fake, bounded by a 5 s wait_for."""
    with patch("app.services.wifi_manager._run_nmcli", fake):
        return await asyncio.wait_for(RealWifiManager().connect(ssid, password), 5)


# ---------------------------------------------------------------------------
# 1-2: wrong password never kills the working connection
# ---------------------------------------------------------------------------


async def test_wrong_password_on_active_network_restores_previous():
    """(*) Wrong key on the network in use -> False, previous profile kept,
    active again, and no temporary profile left behind."""
    fake = FakeNmcli(
        good_passwords={"Home": "goodpass1"},
        profiles=[("u-home", "Home", "802-11-wireless", "Home", "yes")],
        active="u-home",
    )
    fake.networks["Home"] = "WPA2"

    assert await _connect(fake, "Home", "wrongpass") is False
    assert "u-home" in fake.profiles
    assert fake.active == "u-home"
    assert not any(p["name"].startswith(TMP_PREFIX) for p in fake.profiles.values())


async def test_wrong_password_on_other_network_restores_previous():
    """(*) Wrong key on ANOTHER network -> the previous connection is
    active again."""
    fake = FakeNmcli(
        good_passwords={"Home": "goodpass1"},
        profiles=[("u-home", "Home", "802-11-wireless", "Home", "yes")],
        active="u-home",
    )
    fake.networks["Other"] = "WPA2"

    assert await _connect(fake, "Other", "wrongpass") is False
    assert fake.active == "u-home"


# ---------------------------------------------------------------------------
# 3: correct key leaves exactly one profile for the network
# ---------------------------------------------------------------------------


async def test_correct_key_leaves_single_active_profile():
    """(*) Correct key -> a single profile for that network, named after the
    network, active and with autoconnect."""
    fake = FakeNmcli(
        good_passwords={"Home": "goodpass1"},
        profiles=[("u-old", "Home", "802-11-wireless", "Home", "no")],
        active="u-old",
    )
    fake.networks["Home"] = "WPA2"

    assert await _connect(fake, "Home", "goodpass1") is True
    home = [(u, p) for u, p in fake.profiles.items() if p["ssid"] == "Home"]
    assert len(home) == 1
    uuid_, p = home[0]
    assert p["name"] == "Home"
    assert p["autoconnect"] == "yes"
    assert fake.active == uuid_


# ---------------------------------------------------------------------------
# 4-5: cleanup matches the REAL SSID, never the profile name
# ---------------------------------------------------------------------------


async def test_cleanup_matches_real_ssid_not_profile_name():
    """(*) Connecting to «Aula» with profiles «Aula 2» (other network),
    «Aula 1» (real SSID «Aula») and a profile NAMED «Aula» of another SSID:
    «Aula 2» and «Aula» survive, «Aula 1» is deleted."""
    fake = FakeNmcli(
        good_passwords={"Aula": "goodpass1"},
        profiles=[
            ("u-aula2", "Aula 2", "802-11-wireless", "Aula 2", "yes"),
            ("u-aula1", "Aula 1", "802-11-wireless", "Aula", "yes"),
            ("u-aula-other", "Aula", "802-11-wireless", "OtherNet", "yes"),
        ],
    )
    fake.networks["Aula"] = "WPA2"

    assert await _connect(fake, "Aula", "goodpass1") is True
    assert "u-aula2" in fake.profiles
    assert "u-aula1" not in fake.profiles
    assert "u-aula-other" in fake.profiles


async def test_ethernet_profile_with_same_name_untouched():
    """(*) A wired profile named like the SSID is never touched."""
    fake = FakeNmcli(
        good_passwords={"Aula": "goodpass1"},
        profiles=[("u-eth", "Aula", "802-3-ethernet", "Aula", "yes")],
    )
    fake.networks["Aula"] = "WPA2"

    assert await _connect(fake, "Aula", "goodpass1") is True
    assert "u-eth" in fake.profiles


# ---------------------------------------------------------------------------
# 6: activation timeout behaves like a wrong password
# ---------------------------------------------------------------------------


async def test_activation_timeout_restores_previous():
    """(*) Activation runs out of time -> same as a wrong password."""
    fake = FakeNmcli(
        good_passwords={"Home": "goodpass1"},
        profiles=[("u-home", "Home", "802-11-wireless", "Home", "yes")],
        active="u-home",
    )
    fake.networks["Home"] = "WPA2"
    fake.fail["up"] = "timeout"

    assert await _connect(fake, "Home", "goodpass1") is False
    assert "u-home" in fake.profiles
    assert fake.active == "u-home"
    assert not any(p["name"].startswith(TMP_PREFIX) for p in fake.profiles.values())


# ---------------------------------------------------------------------------
# 7: add failure touches nothing
# ---------------------------------------------------------------------------


async def test_add_failure_touches_nothing():
    """Failing add -> no activation, no delete, no restore."""
    fake = FakeNmcli(good_passwords={"Home": "goodpass1"})
    fake.networks["Home"] = "WPA2"
    fake.fail["add"] = (1, "Error: could not add connection")

    assert await _connect(fake, "Home", "goodpass1") is False
    assert fake.order == ["add:Home"]
    assert fake.active is None


# ---------------------------------------------------------------------------
# 8: modify failure keeps everything; delete failure still restores
# ---------------------------------------------------------------------------


async def test_modify_failure_returns_true_and_deletes_nothing():
    """(*) Failing modify -> True and no profile is deleted."""
    fake = FakeNmcli(
        good_passwords={"Home": "goodpass1"},
        profiles=[("u-old", "Home", "802-11-wireless", "Home", "yes")],
    )
    fake.networks["Home"] = "WPA2"
    fake.fail["modify"] = (1, "Error: modify failed")

    assert await _connect(fake, "Home", "goodpass1") is True
    assert "u-old" in fake.profiles
    assert not any(op.startswith("delete") for op in fake.order)


async def test_temp_delete_failure_still_restores_previous():
    """(*) Failing delete of the temporary profile does not prevent
    reactivating the previous one."""
    fake = FakeNmcli(
        good_passwords={"Home": "goodpass1"},
        profiles=[("u-home", "Home", "802-11-wireless", "Home", "yes")],
        active="u-home",
    )
    fake.networks["Home"] = "WPA2"
    fake.fail["up"] = (4, "Error: association failed")
    fake.fail["delete"] = (1, "Error: delete failed")

    assert await _connect(fake, "Home", "wrongpass") is False
    assert "restore:u-home" in fake.order
    assert fake.active == "u-home"


# ---------------------------------------------------------------------------
# 9: no previous connection
# ---------------------------------------------------------------------------


async def test_no_previous_connection_wrong_password():
    """Without a previous connection and a wrong key -> False, nothing
    reactivated."""
    fake = FakeNmcli(good_passwords={"Home": "goodpass1"})
    fake.networks["Home"] = "WPA2"

    assert await _connect(fake, "Home", "wrongpass") is False
    assert not any(op.startswith("restore") for op in fake.order)
    assert fake.active is None


# ---------------------------------------------------------------------------
# 10: leftovers from interrupted attempts
# ---------------------------------------------------------------------------


async def test_inactive_temp_leftover_deleted_active_temp_kept():
    """(*) An inactive temporary profile from an interrupted attempt is
    deleted (before adding); an ACTIVE temporary profile is not deleted
    before trying."""
    fake = FakeNmcli(
        good_passwords={"Home": "goodpass1"},
        profiles=[
            (
                "u-tmp-inactive",
                TMP_PREFIX + "aaaa1111",
                "802-11-wireless",
                "Other",
                "no",
            ),
            (
                "u-tmp-active",
                TMP_PREFIX + "bbbb2222",
                "802-11-wireless",
                "Other",
                "no",
            ),
        ],
        active="u-tmp-active",
    )
    fake.networks["Home"] = "WPA2"

    assert await _connect(fake, "Home", "goodpass1") is True
    assert "u-tmp-inactive" not in fake.profiles
    assert "u-tmp-active" in fake.profiles
    # The leftover cleanup happens before the new profile is added.
    assert fake.order.index("delete:" + TMP_PREFIX + "aaaa1111") < fake.order.index(
        "add:Home"
    )


# ---------------------------------------------------------------------------
# 11: profile listing failure
# ---------------------------------------------------------------------------


async def test_profile_list_failure_touches_nothing():
    """(*) Failing profile listing -> False without touching anything: the
    connection to restore after a wrong key would be unknown."""
    fake = FakeNmcli(
        good_passwords={"Home": "goodpass1"},
        profiles=[("u-old", "Home", "802-11-wireless", "Home", "yes")],
        active="u-old",
    )
    fake.networks["Home"] = "WPA2"
    fake.fail["list"] = (1, "Error: listing failed")

    assert await _connect(fake, "Home", "goodpass1") is False
    assert fake.order == []
    assert fake.active == "u-old"


# ---------------------------------------------------------------------------
# 12: empty password (open networks)
# ---------------------------------------------------------------------------


async def test_empty_password_open_network_connects_without_wifi_sec():
    """(*) Empty password on an open network -> connects without wifi-sec."""
    fake = FakeNmcli()
    fake.networks["OpenNet"] = ""

    assert await _connect(fake, "OpenNet", "") is True
    add_args = next(a for a in fake.calls if a[:2] == ("connection", "add"))
    assert "wifi-sec.key-mgmt" not in add_args
    assert "wifi-sec.psk" not in add_args


async def test_empty_password_unknown_security_treated_as_open():
    """(*) Empty password with unknown security -> treated as open network."""
    fake = FakeNmcli()  # no networks visible: security lookup finds nothing

    assert await _connect(fake, "GhostNet", "") is True
    add_args = next(a for a in fake.calls if a[:2] == ("connection", "add"))
    assert "wifi-sec.key-mgmt" not in add_args
    assert "wifi-sec.psk" not in add_args


async def test_empty_password_secure_network_refuses_without_touching_anything():
    """(*) Empty password on a secure network -> WifiPasswordRequiredError
    and no command that modifies anything."""
    fake = FakeNmcli(
        profiles=[("u-home", "Home", "802-11-wireless", "Home", "yes")],
        active="u-home",
    )
    fake.networks["Home"] = "WPA2"

    with pytest.raises(WifiPasswordRequiredError):
        await _connect(fake, "Home", "")
    assert not any(a[0] in ("connection", "--wait") for a in fake.calls), fake.calls
    assert fake.active == "u-home"


# ---------------------------------------------------------------------------
# 13: SSIDs with special characters
# ---------------------------------------------------------------------------


async def test_ssid_with_colon_and_backslash_deletes_right_profile():
    """(*) An SSID containing ':' and '\\' -> the correct old profile (real
    SSID match) is deleted."""
    tricky = "A:B\\C"
    fake = FakeNmcli(
        good_passwords={tricky: "goodpass1"},
        profiles=[("u-old", "OldCafe", "802-11-wireless", tricky, "yes")],
    )
    fake.networks[tricky] = "WPA2"

    assert await _connect(fake, tricky, "goodpass1") is True
    assert "u-old" not in fake.profiles


# ---------------------------------------------------------------------------
# 14: concurrent connects are serialized
# ---------------------------------------------------------------------------


async def test_concurrent_connects_do_not_interleave():
    """(*) Two connects at once (asyncio.gather) do not mix: the second
    starts only after the first finishes."""
    fake = FakeNmcli(good_passwords={"NetA": "passA1234", "NetB": "passB1234"})
    fake.networks["NetA"] = "WPA2"
    fake.networks["NetB"] = "WPA2"
    fake.hold_up["NetA"] = asyncio.Event()

    async def connect_all():
        with patch("app.services.wifi_manager._run_nmcli", fake):
            mgr = RealWifiManager()
            await asyncio.gather(
                asyncio.wait_for(mgr.connect("NetA", "passA1234"), 5),
                asyncio.wait_for(mgr.connect("NetB", "passB1234"), 5),
            )

    task = asyncio.create_task(connect_all())
    # Wait until the first connect is holding its activation.
    await asyncio.wait_for(fake.reached.wait(), 5)
    fake.hold_up["NetA"].set()
    await asyncio.wait_for(task, 5)

    a_idx = [i for i, op in enumerate(fake.order) if "NetA" in op]
    b_idx = [i for i, op in enumerate(fake.order) if "NetB" in op]
    assert a_idx and b_idx
    assert max(a_idx) < min(b_idx)


# ---------------------------------------------------------------------------
# 15: the password never leaks into logged events
# ---------------------------------------------------------------------------


async def test_password_never_appears_in_logged_events():
    """The key must not show up in any stderr event on failure paths."""
    password = "Sup3rS3cret!"

    # Wrong password on activation.
    fake_up = FakeNmcli(
        good_passwords={"Home": "goodpass1"},
        profiles=[("u-home", "Home", "802-11-wireless", "Home", "yes")],
        active="u-home",
    )
    fake_up.networks["Home"] = "WPA2"
    fake_up.fail["up"] = (4, "Error: association failed")

    # Add failure.
    fake_add = FakeNmcli(good_passwords={"Home": "goodpass1"})
    fake_add.networks["Home"] = "WPA2"
    fake_add.fail["add"] = (1, "Error: could not add connection")

    # Modify failure.
    fake_modify = FakeNmcli(good_passwords={"Home": "goodpass1"})
    fake_modify.networks["Home"] = "WPA2"
    fake_modify.fail["modify"] = (1, "Error: modify failed")

    with patch("app.services.wifi_manager._log_event") as mock_log:
        for fake in (fake_up, fake_add, fake_modify):
            await _connect(fake, "Home", password)
        assert mock_log.call_count > 0
        for call in mock_log.call_args_list:
            assert password not in json.dumps(call.args)
            assert password not in json.dumps(call.kwargs)

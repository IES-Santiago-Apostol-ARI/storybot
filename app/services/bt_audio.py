"""Bluetooth audio routing via the ``pactl`` subprocess (PLAT-02, AUDIO-01/02/06).

Testable audio-routing layer that ports the proven ``scripts/bluetooth-connect.sh``
pactl incantation into a single patchable subprocess seam (``_run_pactl``), so audio
routing is unit-testable hardware-free. The manager (plan 05) orchestrates this module.

Structural clone of ``app/services/wifi_manager.py`` ``_run_nmcli`` for the subprocess
wrapper; ``_log_event`` mirrors the bt namespace. All pactl calls go through the one
``_run_pactl`` seam using an arg list (no shell expansion) — the arg-injection control
for the unauthenticated admin API (RESEARCH Security Domain, threat T-27-01).
"""

import asyncio
import json
import sys

# Bounded wait for a single pactl invocation. A hung pactl (unreachable
# PipeWire/PulseAudio server) must not stall the monitor/boot loops forever —
# same pattern as wifi_manager._run_nmcli.
PACTL_TIMEOUT_S = 3.0


async def _run_pactl(*args: str) -> tuple[str, str, int]:
    """Run a pactl command and return ``(stdout, stderr, returncode)``.

    Direct clone of ``wifi_manager._run_nmcli`` (swap binary ``nmcli`` -> ``pactl``).
    Uses ``create_subprocess_exec`` with an arg LIST — never invokes a shell — so a
    MAC/card/sink string can never break out into a shell (PLAT-02 / T-27-01).
    A hung pactl is killed after ``PACTL_TIMEOUT_S`` and reported as
    ``("", "timeout", -1)``.
    """
    proc = await asyncio.create_subprocess_exec(
        "pactl",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=PACTL_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        _log_event("bt_pactl_timeout", args=list(args))
        return ("", "timeout", -1)
    return (
        stdout.decode().strip(),
        stderr.decode().strip(),
        proc.returncode if proc.returncode is not None else -1,
    )


def _log_event(event: str, **kwargs: object) -> None:
    """Structured JSON log to stderr (same pattern as wifi_manager / bt_manager)."""
    print(
        json.dumps({"event": event, **kwargs}),
        file=sys.stderr,
    )


def _bt_card(mac: str) -> str:
    """PulseAudio/PipeWire BlueZ card name for a MAC (colons -> underscores, upper).

    Mirrors the legacy ``bluez_card.${DEVICE//:/_}`` from bluetooth-connect.sh.
    """
    return "bluez_card." + mac.upper().replace(":", "_")


def _bt_sink_prefix(mac: str) -> str:
    """Name prefix of the BlueZ output sink for a MAC (``bluez_output.<MAC>.``).

    Only the prefix is stable: PulseAudio suffixes the profile (``.a2dp-sink``)
    while PipeWire suffixes a node index (``.1``), so the real name must be
    discovered from ``pactl list short sinks``. Hardcoding the PulseAudio form
    meant the sink was never "ready" on PipeWire and audio never switched.
    """
    return "bluez_output." + mac.upper().replace(":", "_") + "."


def _first_alsa_sink(pactl_short_sinks_output: str) -> str | None:
    """Return the first wired (``alsa_output.*``) sink from ``pactl list short sinks``.

    Parses the tab-separated ``pactl list short sinks`` output and returns the sink
    name (2nd column) of the first line whose name starts with ``alsa_output.``,
    skipping any ``bluez_output.*`` (BT) line. Returns ``None`` when no wired sink is
    present — never raises (T-27-02 DoS mitigation: pure parser over bounded output).
    """
    for line in pactl_short_sinks_output.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name = parts[1]
        if name.startswith("alsa_output."):
            return name
    return None


# Bounded wait for the A2DP sink to register after profile activation. Right
# after a (re)connect, BlueZ reports Connected before PulseAudio/PipeWire has
# finished enumerating the bluez_output sink — setting it default too early
# silently half-fails. ~2s total (10 × 0.2s) covers the enumeration window.
SINK_READY_RETRIES = 10
SINK_READY_DELAY = 0.2  # seconds


def _sink_input_ids(pactl_short_sink_inputs_output: str) -> list[str]:
    """Return the sink-input ids (1st column) from ``pactl list short sink-inputs``.

    Pure parser over bounded output, same shape as ``_first_alsa_sink`` — never
    raises; malformed lines are skipped.
    """
    ids = []
    for line in pactl_short_sink_inputs_output.splitlines():
        parts = line.split("\t")
        if parts and parts[0].strip().isdigit():
            ids.append(parts[0].strip())
    return ids


async def _pactl_list(what: str) -> str | None:
    """``pactl list short <what>``; ``None`` when pactl itself could not run.

    A non-zero rc means the pactl connection failed — typically no reachable
    PipeWire/PulseAudio server — which is NOT the same as "the sink is absent".
    Collapsing the two makes an environment failure look like a speaker failure
    and sends every diagnosis the wrong way (2026-08-31 incident). Callers must
    treat ``None`` (unreachable) differently from an empty listing (absent).
    """
    out, err, rc = await _run_pactl("list", "short", what)
    if rc != 0:
        _log_event("bt_pactl_unreachable", rc=rc, target=what, stderr=err)
        return None
    return out


async def _move_all_inputs(sink: str) -> None:
    """Move every live playback stream (sink-input) onto ``sink``.

    ``set-default-sink`` only routes streams created AFTERWARDS — a story
    already playing keeps its old sink, so a speaker (dis)connect mid-story
    leaves the running audio on the wrong output (2026-07-15 incident).
    Best-effort per input: a stream that vanished between list and move must
    not abort the others or the route.
    """
    out = await _pactl_list("sink-inputs")
    if out is None:
        return
    for input_id in _sink_input_ids(out):
        _, _, rc = await _run_pactl("move-sink-input", input_id, sink)
        if rc != 0:
            _log_event("bt_move_input_failed", input=input_id, target=sink)


async def _find_bt_sink(mac: str) -> str | None:
    """Name of the BT output sink for ``mac`` if enumerated, else ``None``.

    Never raises; ``None`` also covers an unreachable pactl (logged there).
    """
    out = await _pactl_list("sinks")
    if out is None:
        return None
    prefix = _bt_sink_prefix(mac)
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1].startswith(prefix):
            return parts[1]
    return None


async def _wait_for_sink(mac: str, sleep) -> str | None:
    """Poll up to ``SINK_READY_RETRIES`` times for the BT sink to register."""
    for _ in range(SINK_READY_RETRIES):
        sink = await _find_bt_sink(mac)
        if sink:
            return sink
        await sleep(SINK_READY_DELAY)
    return None


async def route_to_bt(mac: str, sleep=asyncio.sleep) -> bool:
    """Route audio to a connected BT speaker (A2DP) — AUDIO-06 then AUDIO-01.

    Explicitly activates the A2DP card profile BEFORE setting the BT sink as default
    (JetPack ships A2DP off; the profile must be selected even after the deploy fix —
    AUDIO-06), then waits for the sink to actually register before making it the
    default output. Returns ``True`` when ``set-default-sink`` succeeds (rc == 0).
    """
    # AUDIO-06: activate the A2DP profile first.
    _, _, prc = await _run_pactl("set-card-profile", _bt_card(mac), "a2dp-sink")
    if prc != 0:
        # Profile activation failed (device not ready / A2DP unavailable). Log
        # and let the readiness wait below gate whether we can still route.
        _log_event("bt_route_failed", mac=mac, rc=prc, target=_bt_card(mac))
    # Don't make a not-yet-enumerated sink the default — that's the silent
    # half-failure that loses audio right after a (re)connect.
    sink = await _wait_for_sink(mac, sleep)
    if not sink:
        _log_event(
            "bt_route_failed",
            mac=mac,
            reason="sink_not_ready",
            target=_bt_sink_prefix(mac) + "*",
        )
        return False
    # AUDIO-01: make the BT speaker the default output.
    _, _, rc = await _run_pactl("set-default-sink", sink)
    if rc == 0:
        # D-01: drive output sink to 100% volume on connect.
        await _run_pactl("set-sink-volume", sink, "100%")
        # A story already playing must continue on the speaker: move live
        # streams too — set-default-sink alone only affects future ones.
        await _move_all_inputs(sink)
    else:
        _log_event("bt_route_failed", mac=mac, rc=rc, target=sink)
    return rc == 0


async def route_to_wired() -> bool:
    """Fall back to the first wired (3.5mm / on-board codec) ALSA sink — AUDIO-02.

    Discovers the wired sink dynamically via ``pactl list short sinks`` (never
    hardcoded — RESEARCH A5 / Anti-pattern line 331), then sets it default. Returns
    ``False`` when no wired sink is found.
    """
    out = await _pactl_list("sinks")
    if out is None:
        return False
    wired = _first_alsa_sink(out)
    if not wired:
        _log_event("bt_route_failed", reason="no_alsa_sink")
        return False
    _, _, rc = await _run_pactl("set-default-sink", wired)
    if rc != 0:
        _log_event("bt_route_failed", rc=rc, target=wired)
        return False
    # Mid-story fallback: keep the running story audible on the wired sink.
    await _move_all_inputs(wired)
    return True

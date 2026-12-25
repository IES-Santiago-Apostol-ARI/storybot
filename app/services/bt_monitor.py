import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)

POLL_INTERVAL = 5  # seconds

# Consecutive unhealthy polls required before falling back to wired. Default 1
# preserves the original immediate-fallback behaviour for existing callers;
# main.py wires a higher production value so a single transient dbus/BlueZ
# hiccup does not yank audio off the speaker mid-story.
FAILURE_THRESHOLD = 1


class BtMonitor:
    """
    Continuously tracks BT connection status and handles audio fallback.

    Implementation of Plan 28-02.

    T10: a speaker the USER disconnected (``user_disconnected`` mark inside
    the stored speaker) is left alone — no probing, no reconnecting, no BT
    routing — until someone presses «Conectar»/«Emparejar» (which clears the
    mark). An INVOLUNTARY drop keeps the old reconnect behaviour.
    """

    def __init__(
        self,
        manager,
        route_to_wired: Callable[[], Awaitable[Any]],
        probe: Callable[[str], Awaitable[bool]] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        route_to_bt: Callable[[str], Awaitable[Any]] | None = None,
        failure_threshold: int = FAILURE_THRESHOLD,
    ):
        self.manager = manager
        self.route_to_wired = route_to_wired
        self.route_to_bt = route_to_bt
        self.probe = probe
        self.sleep = sleep or asyncio.sleep
        self.failure_threshold = max(1, failure_threshold)

        # Initial state. sink starts "unknown", NOT "bt": the process may
        # (re)start while the speaker is already Connected per BlueZ but
        # PulseAudio's default sink is still wired — an optimistic "bt" makes
        # the first healthy poll a no-op and the speaker stays silent forever
        # (2026-07-15 incident). "unknown" forces the first verdict to route.
        self.sink = "unknown"
        self.health_state = "connected"
        self._fail_count = 0
        # True once a healthy verdict (or a panel-confirmed connect) has been
        # made: until then status() reports "unknown" instead of the initial
        # "connected" attribute, so the panel never claims a connection that
        # was never verified.
        self._verdict_made = False
        self._last_mac: str | None = None
        self._last_name: str | None = None
        # Bumped by every panel note (note_connected/note_disconnected): a
        # press that lands while a poll is in flight wins over the poll's
        # late verdict (T10-r2).
        self._note_seq = 0

    async def poll_once(self):
        """
        A single health check iteration.
        D-06: healthy IFF (BlueZ Connected == True AND bluez_output sink present).
        """
        # Snapshot BEFORE the first await: a panel press during the poll
        # invalidates this iteration's verdict (T10-r2).
        note_seq = self._note_seq
        speaker = await self.manager.get_last_speaker()
        if not speaker:
            # D-13: stop condition = no remembered speaker.
            self._last_mac = None
            self._last_name = None
            self.health_state = "disconnected"
            self._fail_count = 0
            # Only switch the cable when audio is still pinned to BT.
            if self.sink == "bt":
                if await self._route_to_wired_safe():
                    self.sink = "wired"
            return

        mac = speaker["mac"]
        device_name = speaker.get("name", "Unknown")
        self._last_mac = mac
        self._last_name = device_name

        if speaker.get("user_disconnected"):
            # The user pressed «Desconectar»: stay off BT until they press
            # «Conectar»/«Emparejar» again. No probe, no connect, no BT
            # routing — just make sure audio is on the cable.
            self.health_state = "disconnected"
            self._fail_count = 0
            if self.sink != "wired":
                if await self._route_to_wired_safe():
                    self.sink = "wired"
            return

        try:
            # If no probe is provided, we use a default (which would check BlueZ/Pulse)
            # For testing, the probe is injected.
            is_healthy = await self._perform_probe(mac)
        except Exception as e:
            logger.error(f"bt_monitor_iter_failed: Probe exception for {mac}: {e}")
            # Pitfall 4: Swallow and stay alive.
            # We treat an exception as unhealthy to trigger fallback/retry safely.
            is_healthy = False

        if self._note_seq != note_seq:
            # A panel press landed during the probe: its verdict wins, this
            # poll touches nothing.
            return

        if is_healthy:
            self._fail_count = 0
            # Recovery: if a prior fallback moved audio off the BT sink, re-route
            # it back. The probe only reports BlueZ Connected==True; it does NOT
            # restore PulseAudio's default sink, so without this the speaker stays
            # silent forever after any blip (the regression exposed by fab5632).
            if self.sink != "bt" and self.route_to_bt is not None:
                try:
                    rerouted = await self.route_to_bt(mac)
                except Exception as e:
                    logger.debug(f"Re-route to BT failed for {mac}: {e}")
                    rerouted = False
                if self._note_seq != note_seq:
                    # A panel press landed during route_to_bt: force the
                    # next poll to re-route, leave health_state alone.
                    self.sink = "unknown"
                    return
                if rerouted is False:
                    # Reroute didn't take (e.g. sink_not_ready right after a
                    # reconnect, before PipeWire enumerates the a2dp sink).
                    # Do NOT claim sink="bt" — leave state as-is so the next
                    # poll retries; marking it here silences the speaker
                    # forever (2026-07-14 incident).
                    return
            self._verdict_made = True
            self.health_state = "connected"
            self.sink = "bt"
        else:
            # Unhealthy detection. Debounce: a single transient probe failure
            # (e.g. a momentary dbus hiccup, which is_connected() reports as
            # False) must NOT immediately yank audio to wired mid-story. Only
            # fall back once we've seen failure_threshold consecutive misses.
            self._fail_count += 1
            if self._fail_count < self.failure_threshold:
                return

            if self.sink != "wired":
                # AUDIO-05: Fallback to wired if we were on BT (or the route
                # is still unknown after startup). sink only becomes "wired"
                # when the route actually took; a False/exception keeps the
                # retry alive on every poll.
                if await self._route_to_wired_safe():
                    self.sink = "wired"
                    self.health_state = "wired-fallback"
                else:
                    self.health_state = "reconnecting"
            elif self.health_state == "connected":
                # We are already on wired sink but some other health check failed
                self.health_state = "reconnecting"

            # D-07: Keep retrying connection even in fallback state
            try:
                res = await self.manager.connect(mac)
                # Note: we don't set health_state to connected here because
                # the next probe will verify if it actually worked.
                if isinstance(res, dict) and res.get("ok"):
                    # Someone may have pressed «Desconectar» while the
                    # connect was in flight: re-read the speaker and honour
                    # the mark instead of leaving audio on BT.
                    fresh = await self.manager.get_last_speaker()
                    if fresh and fresh.get("user_disconnected"):
                        await self.manager.disconnect(mac)
                        # Force the next poll to re-assert the cable.
                        self.sink = "unknown"
                        self.health_state = "disconnected"
            except Exception as e:
                logger.debug(f"Reconnection attempt failed for {mac}: {e}")

    async def _route_to_wired_safe(self) -> bool:
        """Call route_to_wired; True unless it returned False or raised.

        Doubles may return None — only an explicit ``False`` (or an
        exception) counts as failure, so the caller keeps retrying the cable
        on every poll instead of pinning a sink that was never set.
        """
        try:
            result = await self.route_to_wired()
        except Exception as e:
            logger.debug(f"route_to_wired failed: {e}")
            return False
        return result is not False

    async def _perform_probe(self, mac: str) -> bool:
        """Helper to run provided probe or default logic."""
        if self.probe:
            return await self.probe(mac)
        # Default logic would go here (e.g. calling bt_manager internals)
        # For this plan, the probe is the primary extension point for the health check.
        return await self.manager.is_connected(mac)

    async def run(self):
        """Main loop: poll -> sleep -> repeat."""
        while True:
            try:
                await self.poll_once()
            except Exception as e:
                # Pitfall 4: Ensure the monitor never dies
                logger.exception(f"bt_monitor_loop_error: {e}")

            await self.sleep(POLL_INTERVAL)
            # Ensure we yield to the event loop, especially when using
            # fake/instant sleeps in tests
            await asyncio.sleep(0)

    def note_connected(self, mac: str, name: str | None) -> None:
        """Panel-confirmed connect (synchronous — no waiting for the next poll).

        sink goes back to "unknown" so the next poll routes audio to BT.
        """
        self._note_seq += 1
        self.health_state = "connected"
        self._verdict_made = True
        self.sink = "unknown"
        self._fail_count = 0
        self._last_mac = mac
        self._last_name = name

    def note_disconnected(self) -> None:
        """Panel-confirmed disconnect (synchronous).

        sink is intentionally NOT changed: the next poll repeats the wired
        switch if it still needs to.
        """
        self._note_seq += 1
        self.health_state = "disconnected"

    def status(self) -> dict[str, Any]:
        """D-14: Surface current health and sink state."""
        health_state = self.health_state
        if health_state == "connected" and not self._verdict_made:
            # Initial attribute value, not yet verified by a poll: report
            # "unknown" WITHOUT mutating the attribute.
            health_state = "unknown"
        return {
            "sink": self.sink,
            "health_state": health_state,
            "device_mac": getattr(self, "_last_mac", None),
            "device_name": getattr(self, "_last_name", None),
        }

"""Idle-only hardware warning beacon feed (T20b).

Polls the hardware status on a fixed interval and feeds the LED engine's
``set_health`` sink, so the idle-only amber beacon reflects the CURRENT
hardware state — including an NFC reader unplugged during use — instead of
only the boot/rescan snapshot.
"""

import asyncio
import json
import sys

# Poll interval of the health beacon loop (seconds).
HEALTH_INTERVAL_S = 10.0


def is_hardware_down(status: dict) -> bool:
    """Derive the "a hardware service is down" flag from a status dict.

    A service is down when it reports ``"error"``, or when the NFC reader
    reports ``"not_connected"``. Only nfc counts for not_connected: led and
    audio reporting it is a normal state that must not light the beacon.
    """
    hardware = status.get("hardware", {})
    for name, svc in hardware.items():
        state = svc.get("status")
        if state == "error":
            return True
        if name == "nfc" and state == "not_connected":
            return True
    return False


async def run_health_beacon(
    hardware, animator, interval_s: float = HEALTH_INTERVAL_S
) -> None:
    """Feed the idle-only health beacon until cancelled.

    Every ``interval_s`` seconds: re-check the reader presence (when the nfc
    service exposes ``check_presence``), read the hardware status and push
    the derived down-flag into ``animator.set_health``. Any ``Exception`` is
    logged to stderr ONCE per failure streak (``led_health_feed_failed``)
    and the loop keeps running; ``CancelledError`` propagates.
    """
    failed_streak = False
    while True:
        await asyncio.sleep(interval_s)
        try:
            nfc = hardware.get_service("nfc")
            check_presence = getattr(nfc, "check_presence", None)
            if callable(check_presence):
                await check_presence()
            status = await hardware.get_status()
            animator.set_health(down=is_hardware_down(status))
            failed_streak = False
        except Exception as e:
            if not failed_streak:
                print(
                    json.dumps(
                        {
                            "event": "led_health_feed_failed",
                            "reason": type(e).__name__,
                        }
                    ),
                    file=sys.stderr,
                )
                failed_streak = True

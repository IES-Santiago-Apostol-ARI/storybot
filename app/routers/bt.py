"""Bluetooth management endpoints — scan, last speaker, status (Phase 26-03).

Read-only GET endpoints only this phase; pairing/connect POSTs are Phase 27.
Mirrors app/routers/wifi.py: per-request create_bt_manager() (no app.state
caching, RESEARCH Assumption A2) and pydantic response_model on scan/status.
"""

from fastapi import APIRouter, Request

from app.models.bt import (
    BtConnectRequest,
    BtDevice,
    BtForgetText,
    BtPairRequest,
    BtStatus,
)
from app.services.bt_manager import create_bt_manager
from app.services.platform_detect import detect_platform

router = APIRouter(prefix="/api/bt", tags=["bt"])


@router.get("/scan", response_model=list[BtDevice])
async def scan_devices() -> list[dict]:
    """Scan for nearby Bluetooth audio devices (BT-01/BT-07, D-04/D-05/D-06).

    Returns a JSON list of ``{name, mac, rssi}`` entries — audio-only,
    RSSI-sorted strongest-first. No response_model on failure: the Mock
    backend returns a deterministic list instantly; the Real backend
    degrades to ``[]`` on any scan error (never 500s).
    """
    manager = create_bt_manager()
    return await manager.scan()


@router.get("/last")
async def get_last_speaker() -> dict | None:
    """Return the remembered last-connected speaker (BT-06, D-11).

    No response_model: ``null`` is a valid response when nothing is paired
    yet, and pydantic response_models forbid None unless explicitly typed.
    Returns ``{name, mac, last_connected}`` or ``null``.
    """
    manager = create_bt_manager()
    return await manager.get_last_speaker()


@router.get("/status", response_model=BtStatus)
async def get_status(request: Request) -> dict:
    """Return current Bluetooth service status (BT-06 informational).

    Composes the manager's get_status() dict with detect_platform() and an
    adapter-presence check into a BtStatus response. Under TESTING the
    factory returns MockBtManager → is_mock=true.

    T10: with a live monitor, ``connected_mac`` is the monitor's device MAC
    ONLY while its health_state is "connected" — a remembered-but-off
    speaker must never be reported as connected.
    """
    manager = create_bt_manager()
    base = await manager.get_status()
    from app.services.bt_manager import _bt_adapter_present

    status_dict = {
        "name": base.get("name", "bt"),
        "is_mock": manager.is_mock,
        "status": base.get("status", "ok"),
        "platform": detect_platform(),
        "adapter_present": _bt_adapter_present(),
        "error_message": base.get("error_message"),
        "connected_mac": base.get("connected_mac"),
        "sink": base.get("sink", "wired"),
        "health_state": "unknown",
        "device_name": None,
    }

    # Overlay live monitor state if present (D-14)
    monitor = getattr(request.app.state, "bt_monitor", None)
    if monitor:
        m_status = monitor.status()
        health_state = m_status.get("health_state", status_dict["health_state"])
        status_dict.update(
            {
                "sink": m_status.get("sink", status_dict["sink"]),
                "health_state": health_state,
                "device_name": m_status.get("device_name", status_dict["device_name"]),
                "connected_mac": (
                    m_status.get("device_mac") if health_state == "connected" else None
                ),
            }
        )

    return status_dict


async def _note_connected_if_remembered(request: Request, manager, mac: str) -> None:
    """Tell the live monitor about a panel-confirmed connect (T10).

    Only when ``mac`` is the remembered speaker; without a monitor nothing
    happens. Synchronous — the panel must not wait for the next poll.
    """
    monitor = getattr(request.app.state, "bt_monitor", None)
    if monitor is None:
        return
    last = await manager.get_last_speaker()
    if (
        last is not None
        and isinstance(last.get("mac"), str)
        and last["mac"].upper() == mac.upper()
    ):
        monitor.note_connected(mac, last.get("name"))


@router.post("/pair")
async def pair_speaker(request: Request, body: BtPairRequest) -> dict:
    """Pair a new Bluetooth speaker (BT-02).

    Delegates to the per-request manager's ``pair(mac, name)``; the bt
    manager already returns the ``{ok: ...}`` shape directly (unlike wifi
    where the router wraps it), so it is returned unchanged. A malformed
    MAC never reaches this handler: the pydantic ``_MAC`` pattern on
    ``BtPairRequest`` yields HTTP 422 first (Pitfall 5, T-27-01).
    """
    manager = create_bt_manager()
    result = await manager.pair(body.mac, body.name)
    if result.get("ok"):
        await _note_connected_if_remembered(request, manager, body.mac)
    return result


@router.post("/connect")
async def connect_speaker(request: Request, body: BtConnectRequest) -> dict:
    """Connect a previously paired speaker (BT-04).

    ``user=True``: a human pressed «Conectar», so the user-disconnect mark
    is cleared (T10). The monitor and boot reconnect never pass it.
    """
    manager = create_bt_manager()
    result = await manager.connect(body.mac, user=True)
    if result.get("ok"):
        await _note_connected_if_remembered(request, manager, body.mac)
    return result


@router.post("/disconnect")
async def disconnect_speaker(
    request: Request, body: BtConnectRequest | None = None
) -> dict:
    """Disconnect the current speaker and fall back to wired (BT-05)."""
    manager = create_bt_manager()
    result = await manager.disconnect(body.mac if body else None)
    if result.get("ok"):
        monitor = getattr(request.app.state, "bt_monitor", None)
        if monitor is not None:
            monitor.note_disconnected()
    return result


@router.post("/forget")
async def forget_speaker(request: Request, body: BtForgetText) -> dict:
    """Forget a paired speaker (BT-03)."""
    manager = create_bt_manager()
    result = await manager.forget(body.mac)
    if result.get("ok"):
        monitor = getattr(request.app.state, "bt_monitor", None)
        if monitor is not None:
            # Only when no speaker is remembered anymore (forgetting the
            # printer's MAC keeps the speaker memory untouched).
            last = await manager.get_last_speaker()
            if last is None:
                monitor.note_disconnected()
    return result

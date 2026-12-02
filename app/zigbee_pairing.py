"""
Привязка Zigbee-пульта через zigbee2mqtt.

Как это работает:
  * бэкенд подписан на ``<base>/bridge/#`` и знает состояние z2m
    (online/offline), список устройств и режим сопряжения (permit_join);
  * ``POST /api/zigbee/pairing/start`` включает permit_join в z2m;
  * пользователь зажимает кнопку на пульте на несколько секунд — пульт
    подключается к сети (``device_joined`` / ``device_interview``) или,
    если он уже был в сети, просто присылает action;
  * первое такое устройство сохраняется как пульт установки
    (``<VENT_DATA_DIR>/zigbee_remote.json``), permit_join выключается;
  * после привязки команды принимаются только от этого пульта.
    Пока пульт не привязан, принимаются команды от любого устройства
    (как было раньше).

Все функции ``handle_*`` вызываются из потока paho-mqtt, поэтому
состояние защищено ``threading.Lock``.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app import storage

logger = logging.getLogger("zigbee_pairing")

BASE_TOPIC = os.environ.get("Z2M_BASE_TOPIC", "zigbee2mqtt").strip("/") or "zigbee2mqtt"
BRIDGE_PREFIX = f"{BASE_TOPIC}/bridge/"
REMOTE_PATH: Path = storage.DATA_DIR / "zigbee_remote.json"

# z2m 2.x разрешает permit_join максимум на 254 секунды.
MAX_PERMIT_SECONDS = 254

Publisher = Callable[[str, str], bool]

_lock = threading.Lock()
_publisher: Optional[Publisher] = None
_mqtt_connected = False

_bridge_state = "unknown"          # online | offline | unknown
_bridge_info: dict[str, Any] = {}
_devices: dict[str, dict[str, Any]] = {}   # ieee -> device
_permit_join = False
_permit_join_end: Optional[float] = None   # unix time, сек

_session_active = False
_session_started: Optional[float] = None
_session_end: Optional[float] = None
_candidates: dict[str, dict[str, Any]] = {}  # ieee -> candidate
_last_error: Optional[str] = None

_remote: Optional[dict[str, Any]] = None


# ---------------------------------------------------------------------------
# Хранилище пульта
# ---------------------------------------------------------------------------

def _load_remote() -> Optional[dict[str, Any]]:
    try:
        if REMOTE_PATH.is_file():
            data = json.loads(REMOTE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("ieee_address"):
                return data
    except Exception:
        logger.exception("Не удалось прочитать %s", REMOTE_PATH)
    return None


def _save_remote(data: Optional[dict[str, Any]]) -> None:
    REMOTE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if data is None:
        REMOTE_PATH.unlink(missing_ok=True)
        return
    tmp = REMOTE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(REMOTE_PATH)


_remote = _load_remote()


# ---------------------------------------------------------------------------
# Связь с MQTT-клиентом (modbus_integration)
# ---------------------------------------------------------------------------

def set_publisher(fn: Optional[Publisher]) -> None:
    global _publisher
    _publisher = fn


def set_mqtt_connected(value: bool) -> None:
    global _mqtt_connected
    _mqtt_connected = value


def subscriptions() -> list[str]:
    return [f"{BASE_TOPIC}/bridge/#"]


def is_bridge_topic(topic: str) -> bool:
    return topic.startswith(BRIDGE_PREFIX)


def _publish(topic: str, payload: dict[str, Any]) -> bool:
    fn = _publisher
    if fn is None:
        return False
    try:
        return bool(fn(topic, json.dumps(payload)))
    except Exception:
        logger.exception("Не удалось опубликовать %s", topic)
        return False


# ---------------------------------------------------------------------------
# Обработка сообщений z2m (поток paho)
# ---------------------------------------------------------------------------

def _decode(payload: bytes) -> Any:
    text = payload.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _device_summary(dev: dict[str, Any]) -> dict[str, Any]:
    definition = dev.get("definition") or {}
    return {
        "ieee_address": dev.get("ieee_address"),
        "friendly_name": dev.get("friendly_name"),
        "type": dev.get("type"),
        "model": definition.get("model") or dev.get("model_id"),
        "vendor": definition.get("vendor") or dev.get("manufacturer"),
        "description": definition.get("description"),
        "interview_completed": bool(dev.get("interview_completed")),
        "supported": dev.get("supported"),
    }


def _update_candidate(ieee: str, **fields: Any) -> None:
    """Вызывать под _lock."""
    cand = _candidates.get(ieee)
    if cand is None:
        dev = _devices.get(ieee) or {"ieee_address": ieee}
        cand = _device_summary(dev)
        cand["status"] = "joined"
        cand["seen_at"] = time.time()
        _candidates[ieee] = cand
    for key, value in fields.items():
        if value is not None:
            cand[key] = value


def _maybe_autosave() -> Optional[dict[str, Any]]:
    """Сохранить первое готовое устройство сессии как пульт. Под _lock."""
    global _remote, _session_active, _session_end
    if not _session_active:
        return None
    ready = [c for c in _candidates.values() if c.get("status") == "ready"]
    if not ready:
        return None
    # Пульт — конечное устройство; роутеры (лампы, розетки) пропускаем,
    # если есть альтернатива.
    ready.sort(key=lambda c: (c.get("type") == "Router", c.get("seen_at", 0)))
    chosen = ready[0]
    _remote = {
        "ieee_address": chosen["ieee_address"],
        "friendly_name": chosen.get("friendly_name") or chosen["ieee_address"],
        "model": chosen.get("model"),
        "vendor": chosen.get("vendor"),
        "description": chosen.get("description"),
        "paired_at": time.time(),
    }
    _session_active = False
    _session_end = time.time()
    return dict(_remote)


def _after_autosave(saved: Optional[dict[str, Any]]) -> None:
    if not saved:
        return
    try:
        _save_remote(saved)
    except Exception:
        logger.exception("Не удалось сохранить пульт")
    logger.info("Zigbee-пульт привязан: %s (%s)", saved["friendly_name"], saved["ieee_address"])
    _publish(f"{BASE_TOPIC}/bridge/request/permit_join", {"value": False, "time": 0})


def handle_bridge_message(topic: str, payload: bytes) -> None:
    global _bridge_state, _bridge_info, _permit_join, _permit_join_end, _last_error

    sub = topic[len(BRIDGE_PREFIX):]
    data = _decode(payload)
    saved = None

    with _lock:
        if sub == "state":
            state = data.get("state") if isinstance(data, dict) else data
            _bridge_state = str(state or "unknown")
            if _bridge_state != "online":
                _permit_join = False
                _permit_join_end = None

        elif sub == "info" and isinstance(data, dict):
            _bridge_info = data
            _permit_join = bool(data.get("permit_join"))
            end = data.get("permit_join_end")  # z2m 2.x: unix ms
            if isinstance(end, (int, float)) and end > 0:
                _permit_join_end = end / 1000.0
            elif isinstance(data.get("permit_join_timeout"), (int, float)):
                _permit_join_end = time.time() + float(data["permit_join_timeout"])
            elif not _permit_join:
                _permit_join_end = None

        elif sub == "devices" and isinstance(data, list):
            _devices.clear()
            for dev in data:
                if isinstance(dev, dict) and dev.get("ieee_address"):
                    _devices[dev["ieee_address"]] = dev
            # Обновить friendly_name привязанного пульта, если его переименовали.
            if _remote and _remote["ieee_address"] in _devices:
                _remote["friendly_name"] = _devices[_remote["ieee_address"]].get(
                    "friendly_name", _remote["friendly_name"]
                )
            for ieee, cand in _candidates.items():
                if ieee in _devices:
                    summary = _device_summary(_devices[ieee])
                    for k, v in summary.items():
                        if v is not None:
                            cand[k] = v
                    if summary["interview_completed"] and cand.get("status") != "failed":
                        cand["status"] = "ready"
            saved = _maybe_autosave()

        elif sub == "event" and isinstance(data, dict) and _session_active:
            ev_type = data.get("type")
            ev = data.get("data") or {}
            ieee = ev.get("ieee_address")
            if ieee:
                name = ev.get("friendly_name")
                if ev_type in ("device_joined", "device_announce"):
                    known = _devices.get(ieee)
                    status = "ready" if known and known.get("interview_completed") else "joined"
                    _update_candidate(ieee, friendly_name=name)
                    if _candidates[ieee].get("status") != "ready":
                        _candidates[ieee]["status"] = status
                elif ev_type == "device_interview":
                    st = ev.get("status")
                    fields: dict[str, Any] = {"friendly_name": name}
                    definition = ev.get("definition") or {}
                    if definition:
                        fields.update(
                            model=definition.get("model"),
                            vendor=definition.get("vendor"),
                            description=definition.get("description"),
                        )
                    if st == "started":
                        fields["status"] = "interviewing"
                    elif st == "successful":
                        fields["status"] = "ready"
                    elif st == "failed":
                        fields["status"] = "failed"
                    _update_candidate(ieee, **fields)
                elif ev_type == "device_leave":
                    _candidates.pop(ieee, None)
                saved = _maybe_autosave()

        elif sub == "response/permit_join" and isinstance(data, dict):
            if data.get("status") == "error":
                _last_error = str(data.get("error") or "z2m отклонил permit_join")
                logger.warning("permit_join: %s", _last_error)

        if sub.startswith("response/") and isinstance(data, dict) and data.get("status") == "ok":
            # z2m ответил на запрос — значит, он запущен. Нужно, если
            # bridge/state не был сохранён брокером (retain выключен) и бэкенд
            # подключился к MQTT уже после старта z2m.
            if _bridge_state == "unknown":
                _bridge_state = "online"
                logger.info("zigbee2mqtt отвечает на запросы — считаю его online")

    _after_autosave(saved)


_last_probe = 0.0
PROBE_INTERVAL = 10.0


def probe_bridge(force: bool = False) -> None:
    """
    Спросить z2m, жив ли он (``bridge/request/health_check``).

    bridge/state приходит только при старте z2m; если брокер его не сохранил,
    бэкенд, подключившийся позже, не узнает о нём без такого запроса.
    """
    global _last_probe
    now = time.time()
    if not force and now - _last_probe < PROBE_INTERVAL:
        return
    _last_probe = now
    _publish(f"{BASE_TOPIC}/bridge/request/health_check", {})


def accept_device_action(topic: str, payload: dict[str, Any]) -> bool:
    """
    Решить, выполнять ли action из сообщения устройства.

    Во время сопряжения команды не выполняются: любое нажатие на пульте
    только отмечает его как найденное устройство.
    """
    if not topic.startswith(BASE_TOPIC + "/"):
        return True  # чужой base_topic — не наше дело, старое поведение
    name = topic[len(BASE_TOPIC) + 1:]
    if "/" in name:
        return False  # availability, set, get и т.п.

    saved = None
    with _lock:
        ieee = None
        for dev_ieee, dev in _devices.items():
            if dev.get("friendly_name") == name:
                ieee = dev_ieee
                break
        if ieee is None and name.startswith("0x"):
            ieee = name

        if _session_active:
            if ieee:
                _update_candidate(ieee, friendly_name=name, status="ready")
                _candidates[ieee]["last_action"] = payload.get("action")
                saved = _maybe_autosave()
            accept = False
        elif _remote is None:
            accept = True
        else:
            accept = (ieee == _remote["ieee_address"]) or (name == _remote.get("friendly_name"))

    _after_autosave(saved)
    if not accept and not saved:
        logger.debug("Zigbee action от %s проигнорирован (не привязанный пульт)", name)
    return accept


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def _expire_session() -> None:
    """Под _lock."""
    global _session_active
    if _session_active and _session_end and time.time() > _session_end:
        _session_active = False


def get_status() -> dict[str, Any]:
    if _mqtt_connected and _bridge_state == "unknown":
        probe_bridge()
    with _lock:
        _expire_session()
        now = time.time()
        coordinator = _bridge_info.get("coordinator") or {}
        serial = (_bridge_info.get("config") or {}).get("serial") or {}
        remaining = 0
        if _permit_join and _permit_join_end:
            remaining = max(0, int(_permit_join_end - now))
        session_remaining = 0
        if _session_active and _session_end:
            session_remaining = max(0, int(_session_end - now))
        return {
            "mqtt_connected": _mqtt_connected,
            "bridge_state": _bridge_state,
            "z2m_version": _bridge_info.get("version"),
            "coordinator": {
                "type": coordinator.get("type"),
                "ieee_address": coordinator.get("ieee_address"),
                "adapter": serial.get("adapter"),
                "port": serial.get("port"),
            },
            "permit_join": _permit_join,
            "permit_join_remaining": remaining,
            "pairing": {
                "active": _session_active,
                "remaining": session_remaining,
                "candidates": sorted(_candidates.values(), key=lambda c: c.get("seen_at", 0)),
                "error": _last_error,
            },
            "remote": dict(_remote) if _remote else None,
            "devices": [_device_summary(d) for d in _devices.values() if d.get("type") != "Coordinator"],
        }


class PairingStartRequest(BaseModel):
    duration: int = MAX_PERMIT_SECONDS


class RemoteSetRequest(BaseModel):
    ieee_address: str


router = APIRouter(prefix="/api/zigbee", tags=["zigbee"])


@router.get("/status")
async def api_status():
    return get_status()


@router.post("/pairing/start")
async def api_pairing_start(body: PairingStartRequest | None = None):
    global _session_active, _session_started, _session_end, _last_error
    duration = max(30, min(MAX_PERMIT_SECONDS, (body.duration if body else MAX_PERMIT_SECONDS)))

    if not _mqtt_connected:
        raise HTTPException(status_code=503, detail="Нет связи с MQTT-брокером")
    with _lock:
        bridge = _bridge_state
    if bridge != "online":
        raise HTTPException(
            status_code=503,
            detail="zigbee2mqtt не запущен или не видит Zigbee-адаптер",
        )

    ok = _publish(
        f"{BASE_TOPIC}/bridge/request/permit_join",
        {"value": True, "time": duration},
    )
    if not ok:
        raise HTTPException(status_code=503, detail="Не удалось отправить команду в zigbee2mqtt")

    with _lock:
        _candidates.clear()
        _last_error = None
        _session_active = True
        _session_started = time.time()
        _session_end = _session_started + duration
    logger.info("Zigbee: сопряжение включено на %s с", duration)
    return get_status()


@router.post("/pairing/stop")
async def api_pairing_stop():
    global _session_active, _session_end
    _publish(f"{BASE_TOPIC}/bridge/request/permit_join", {"value": False, "time": 0})
    with _lock:
        _session_active = False
        _session_end = time.time()
    return get_status()


@router.post("/remote")
async def api_remote_set(body: RemoteSetRequest):
    global _remote, _session_active
    ieee = body.ieee_address.strip()
    with _lock:
        source = _candidates.get(ieee) or (
            _device_summary(_devices[ieee]) if ieee in _devices else None
        )
        if source is None:
            raise HTTPException(status_code=404, detail="Устройство не найдено в сети Zigbee")
        _remote = {
            "ieee_address": ieee,
            "friendly_name": source.get("friendly_name") or ieee,
            "model": source.get("model"),
            "vendor": source.get("vendor"),
            "description": source.get("description"),
            "paired_at": time.time(),
        }
        saved = dict(_remote)
        was_active = _session_active
        _session_active = False
    _save_remote(saved)
    if was_active:
        _publish(f"{BASE_TOPIC}/bridge/request/permit_join", {"value": False, "time": 0})
    logger.info("Zigbee-пульт выбран вручную: %s", ieee)
    return get_status()


@router.delete("/remote")
async def api_remote_delete():
    global _remote
    with _lock:
        _remote = None
    _save_remote(None)
    logger.info("Zigbee-пульт отвязан")
    return get_status()

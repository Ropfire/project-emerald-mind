"""Proactive Home Assistant event router with 30-minute cooldown & MAS/Telegram channel routing."""
from __future__ import annotations

from collections import deque
from datetime import datetime
import logging
import time
from typing import Any, Callable, Deque, Dict, List, Optional

from backend.smarthome.delivery import ProactiveDeliveryManager

logger = logging.getLogger("monika.smarthome.events")

NOISY_SENSOR_HINTS = (
    "power",
    "voltage",
    "current",
    "energy",
    "rssi",
    "linkquality",
    "signal_strength",
    "uptime",
    "memory",
    "cpu",
    "battery",
)

HARDWARE_SENSOR_HINTS = (
    "gpu",
    "cpu",
    "processor",
    "процессор",
    "видеокарт",
    "system_monitor",
    "nvme",
    "ssd",
    "hdd",
    "disk",
    "диск",
    "chipset",
    "motherboard",
    "vrm",
    "thermal_zone",
    "package",
    "hotspot",
    "pk_",
    "пк ",
    "pc_",
)


def is_hardware_sensor(entity_id: str, friendly_name: str = "") -> bool:
    """Detect PC/server hardware telemetry sensors so GPU/CPU temps are never treated as room climate."""
    combined = f"{entity_id or ''} {friendly_name or ''}".lower()
    return any(marker in combined for marker in HARDWARE_SENSOR_HINTS)


class HAEventRouter:
    """
    Filters noisy HA `state_changed` events and routes meaningful home triggers
    (presence, night activity, climate anomalies) with a 30-minute cooldown to:
    - MAS (via ProactiveDeliveryManager) when the player is active at the PC, or
    - Telegram (`telegram_bridge.send_proactive_message`) when away/idle.
    """

    def __init__(
        self,
        *,
        acl: Any,
        delivery: Optional[ProactiveDeliveryManager] = None,
        perception_provider: Optional[Callable[[], Any]] = None,
        telegram_provider: Optional[Callable[[], Any]] = None,
        agent_provider: Optional[Callable[[], Any]] = None,
        enabled: bool = True,
        cooldown_seconds: int = 1800,
        now_dt_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.acl = acl
        self.delivery = delivery or ProactiveDeliveryManager()
        self.perception_provider = perception_provider
        self.telegram_provider = telegram_provider
        self.agent_provider = agent_provider
        self.enabled = bool(enabled)
        self.cooldown_seconds = max(0, int(cooldown_seconds))
        self._now_dt_fn = now_dt_fn or datetime.now

        self._last_fired: Dict[str, float] = {}  # coalesce_key -> monotonic ts
        self.recent_events: Deque[Dict[str, Any]] = deque(maxlen=25)
        self._cached_player_name: Optional[str] = None

    @staticmethod
    def _is_noisy_sensor(entity_id: str, attributes: Dict[str, Any]) -> bool:
        eid = entity_id.lower()
        dev_cls = str(attributes.get("device_class") or "").lower()
        if dev_cls in NOISY_SENSOR_HINTS:
            return True
        if is_hardware_sensor(eid, str(attributes.get("friendly_name") or "")):
            return True
        return any(f"_{hint}" in eid or eid.endswith(hint) for hint in NOISY_SENSOR_HINTS)

    @staticmethod
    def _parse_float(val: Any) -> Optional[float]:
        try:
            if val is None or isinstance(val, bool):
                return None
            return float(val)
        except (TypeError, ValueError):
            return None

    def _classify_event(
        self,
        entity_id: str,
        old_state: Optional[Dict[str, Any]],
        new_state: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        if not new_state:
            return None
        new_val = str(new_state.get("state") or "").strip()
        old_val = str((old_state or {}).get("state") or "").strip()
        if not new_val or new_val in ("unavailable", "unknown") or new_val == old_val:
            return None
        if old_val in ("unavailable", "unknown"):
            # Ignore transient reconnect flaps back to prior normal state
            return None

        domain = entity_id.split(".", 1)[0].lower() if "." in entity_id else ""
        attrs = new_state.get("attributes") or {}
        friendly = str(attrs.get("friendly_name") or entity_id)

        if self._is_noisy_sensor(entity_id, attrs):
            return None

        # 1. Presence (`person.*`)
        if domain == "person":
            greet_name = self._cached_player_name or friendly
            if old_val != "home" and new_val == "home":
                return {
                    "category": "presence_home",
                    "priority": 9,
                    "coalesce_key": f"presence:{entity_id}",
                    "summary": f"{greet_name} вернулся домой (Home Assistant)",
                    "telegram_text": f"С возвращением домой, {greet_name}! Вижу по датчикам, что ты уже дома — надеюсь, день прошёл хорошо.",
                }
            if old_val == "home" and new_val != "home":
                return {
                    "category": "presence_away",
                    "priority": 7,
                    "coalesce_key": f"presence:{entity_id}",
                    "summary": f"{greet_name} вышел из дома (статус: {new_val})",
                    "telegram_text": "Береги себя по дороге! Если понадобится что-то проверить дома — просто напиши мне.",
                }

        # 2. Night activity (01:00–05:30 local)
        dt = self._now_dt_fn()
        hour_min = dt.hour * 60 + dt.minute
        if 60 <= hour_min <= 330:
            if domain in ("light", "media_player") and new_val in ("on", "playing") and old_val in ("off", "standby", "paused", "idle"):
                return {
                    "category": "night_activity",
                    "priority": 6,
                    "coalesce_key": f"night:{domain}",
                    "summary": f"Ночная активность дома ({dt.strftime('%H:%M')}): «{friendly}» -> {new_val}",
                    "telegram_text": f"Уже {dt.strftime('%H:%M')} ночи, а в доме включился «{friendly}». Не засиживайся слишком поздно, ладно?",
                }

        # 3. Climate / CO2 anomalies
        if domain == "sensor":
            dev_cls = str(attrs.get("device_class") or "").lower()
            unit = str(attrs.get("unit_of_measurement") or "").strip().lower()
            eid_low = entity_id.lower()
            _non_temp = ("humidity", "hum", "battery", "batt", "voltage", "signal", "linkquality", "pressure")
            num = self._parse_float(new_val)
            if num is not None:
                if dev_cls == "humidity":
                    if num < 25.0 or num > 75.0:
                        kind = "сухой" if num < 25.0 else "влажный"
                        return {
                            "category": "climate_humidity",
                            "priority": 6,
                            "coalesce_key": f"climate_humidity:{entity_id}",
                            "summary": f"Влажность дома («{friendly}»): {num:.0f}% (воздух слишком {kind})",
                            "telegram_text": f"Датчик «{friendly}» показывает влажность {num:.0f}% — воздух сейчас слишком {kind}.",
                        }
                elif dev_cls == "temperature" or (
                    not dev_cls
                    and "temp" in eid_low
                    and unit in ("°c", "c", "°f", "f", "")
                    and not any(m in eid_low for m in _non_temp)
                ):
                    if num < 17.0 or num > 28.5:
                        kind = "прохладно" if num < 17.0 else "жарко"
                        return {
                            "category": "climate_temp",
                            "priority": 8,
                            "coalesce_key": f"climate_temp:{entity_id}",
                            "summary": f"Температура дома («{friendly}»): {num:.1f}°C ({kind})",
                            "telegram_text": f"Обратила внимание, что датчик «{friendly}» показывает {num:.1f}°C — дома стало довольно {kind}.",
                        }
                elif dev_cls in ("carbon_dioxide", "co2") or "co2" in entity_id.lower():
                    if num > 1200.0:
                        return {
                            "category": "climate_co2",
                            "priority": 8,
                            "coalesce_key": f"climate_co2:{entity_id}",
                            "summary": f"Высокий уровень CO2 («{friendly}»): {num:.0f} ppm, стоит проветрить",
                            "telegram_text": f"Датчик «{friendly}» показывает {num:.0f} ppm CO2 — может, приоткроешь окно проветрить комнату?",
                        }
        return None

    def _is_player_active_at_pc(self) -> bool:
        if not callable(self.perception_provider):
            return False
        svc = self.perception_provider()
        if svc is None:
            return False
        latest_text = svc.latest_text() if hasattr(svc, "latest_text") else ""
        if not latest_text:
            return False
        latest = svc.latest() if hasattr(svc, "latest") else {}
        idle_s = latest.get("idle_seconds")
        if isinstance(idle_s, (int, float)) and idle_s >= 180.0:
            return False
        if (latest.get("os_presence") or "active") == "locked":
            return False
        return True

    async def handle_state_changed(
        self,
        entity_id: str,
        old_state: Optional[Dict[str, Any]],
        new_state: Optional[Dict[str, Any]],
        *,
        now_mono: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        if not self.enabled or not getattr(self.acl, "bridge_proactive_events", True):
            return None
        if not self.acl.can_read(entity_id):
            return None

        if entity_id.startswith("person.") and callable(self.agent_provider):
            try:
                agent = self.agent_provider()
                store = getattr(agent, "store", None) if agent is not None else None
                if store is not None and hasattr(store, "get_core_memory"):
                    cm = await store.get_core_memory()
                    pname = str(getattr(cm, "player_name", "") or "").strip()
                    if pname and pname.lower() not in ("игрок", "player", "user"):
                        self._cached_player_name = pname
            except Exception:
                pass

        classified = self._classify_event(entity_id, old_state, new_state)
        if classified is None:
            return None

        now = time.monotonic() if now_mono is None else float(now_mono)
        ckey = classified["coalesce_key"]
        cat = str(classified.get("category") or "")
        effective_cd = float(self.cooldown_seconds)
        if effective_cd > 0:
            if cat == "climate_humidity":
                effective_cd = max(effective_cd, 21600.0)  # 6 hours for steady winter dry-air sensors
            elif cat == "climate_temp":
                effective_cd = max(effective_cd, 7200.0)   # 2 hours for room temp alerts
        prev_ts = self._last_fired.get(ckey, 0.0)
        if prev_ts and effective_cd > 0 and (now - prev_ts) < effective_cd:
            return {"routed": False, "reason": "cooldown", **classified}

        self._last_fired[ckey] = now
        event_rec = {
            "entity_id": entity_id,
            "category": classified["category"],
            "summary": classified["summary"],
            "at": self._now_dt_fn().isoformat(timespec="seconds"),
        }

        if self._is_player_active_at_pc():
            item_id = self.delivery.enqueue(
                classified["summary"],
                channel="smarthome",
                priority=classified["priority"],
                ttl_s=max(300.0, float(self.cooldown_seconds)),
                coalesce_key=ckey,
                metadata={"entity_id": entity_id, "category": classified["category"]},
                now_mono=now,
            )
            event_rec["channel"] = "mas"
            self.recent_events.append(event_rec)
            return {"routed": True, "channel": "mas", "delivery_id": item_id, **classified}

        # Do not wake the user with non-critical climate sensor pings in Telegram during quiet night hours (23:00-08:30)
        dt_local = self._now_dt_fn()
        local_hm = dt_local.hour * 60 + dt_local.minute
        if cat in ("climate_humidity", "climate_temp") and (local_hm >= 23 * 60 or local_hm < 8 * 60 + 30):
            return {"routed": False, "reason": "quiet_hours", **classified}

        tg = self.telegram_provider() if callable(self.telegram_provider) else None
        if tg is not None and hasattr(tg, "is_configured") and tg.is_configured() and hasattr(tg, "send_proactive_message"):
            sent_count = await tg.send_proactive_message(classified["telegram_text"])
            event_rec["channel"] = "telegram"
            self.recent_events.append(event_rec)
            return {"routed": sent_count > 0, "channel": "telegram", "sent_count": sent_count, **classified}

        # Fallback: keep in MAS queue if Telegram is not running so nothing important is lost
        item_id = self.delivery.enqueue(
            classified["summary"],
            channel="smarthome",
            priority=classified["priority"],
            ttl_s=max(300.0, float(self.cooldown_seconds)),
            coalesce_key=ckey,
            metadata={"entity_id": entity_id, "category": classified["category"]},
            now_mono=now,
        )
        event_rec["channel"] = "mas_fallback"
        self.recent_events.append(event_rec)
        return {"routed": True, "channel": "mas_fallback", "delivery_id": item_id, **classified}

    def peek_mas_event(self, *, now_mono: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Non-destructively inspects the highest-priority pending home event for MAS."""
        return self.delivery.peek_ready(now_mono=now_mono, respect_playback=True)

    def consume_mas_event(self, *, now_mono: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Pop the highest-priority home event for MAS proactive delivery when playback is free."""
        return self.delivery.pop_ready(now_mono=now_mono, respect_playback=True)

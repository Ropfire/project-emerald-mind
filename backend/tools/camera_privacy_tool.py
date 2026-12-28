"""SAFE privacy tool to immediately turn off Monika's webcam & room eyes (never enables camera)."""
from __future__ import annotations

from typing import Any, Dict

from backend.security.action_log import log_action

DISABLE_CAMERA_EYES_SPEC: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "disable_camera_eyes",
        "description": (
            "Мгновенно выключить веб-камеру и режим зрительного восприятия Моники "
            "(«Моника, закрой глазки / отвернись»). Только выключение — включить камеру через инструмент нельзя."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Краткая причина выключения (например, по просьбе игрока)",
                },
            },
        },
    },
}


def disable_camera_eyes(
    emotion_hub: Any,
    *,
    reason: str = "player_request",
    actor: str = "monika_tool",
) -> Dict[str, Any]:
    """Immediately disable camera & HA occupancy eyes, logging to audit/actions."""
    clean_reason = str(reason or "player_request").strip()[:120] or "player_request"
    if emotion_hub is not None and hasattr(emotion_hub, "disable_all"):
        status = emotion_hub.disable_all(source=actor, reason=clean_reason)
        return {
            "ok": True,
            "camera_enabled": bool(status.get("enabled", False)),
            "ha_enabled": bool(status.get("ha_enabled", False)),
            "reason": clean_reason,
            "message": "Глазки закрыты: камера и домашние датчики присутствия отключены.",
        }
    log_action(
        "privacy",
        "webcam.disabled",
        actor=actor[:32],
        details={"reason": clean_reason, "hub_present": False},
    )
    return {
        "ok": True,
        "camera_enabled": False,
        "ha_enabled": False,
        "reason": clean_reason,
        "message": "Глазки закрыты: камера отключена.",
    }


__all__ = ["DISABLE_CAMERA_EYES_SPEC", "disable_camera_eyes"]

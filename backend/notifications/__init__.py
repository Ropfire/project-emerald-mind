"""MAS notification router: privacy masking, DND, AFK >10m routing, smart Telegram escalation."""
from backend.notifications.router import (
    INTRIGUE_MESSAGES,
    MASNotificationRouter,
    NotificationSettings,
    PendingAlert,
)

__all__ = [
    "INTRIGUE_MESSAGES",
    "MASNotificationRouter",
    "NotificationSettings",
    "PendingAlert",
]

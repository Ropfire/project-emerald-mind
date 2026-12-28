"""Web Dashboard data API package for Monika AI Agent (UI lives in `frontend/`)."""
from backend.dashboard.router import (
    dashboard_router,
    list_diary_files,
    resolve_safe_diary_path,
    tail_audit_log,
)

__all__ = [
    "dashboard_router",
    "resolve_safe_diary_path",
    "list_diary_files",
    "tail_audit_log",
]

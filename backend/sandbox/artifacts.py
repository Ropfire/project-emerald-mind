"""Persistent HITL Artifact Registry for Wave 5.3 Coding Sandbox & Creations."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
import uuid

import aiosqlite

VALID_ARTIFACT_TYPES = frozenset(
    {
        "rpy_widget",
        "rpy_minigame",
        "yaml_recipe",
        "mini_mcp",
        "core_patch_diff",
        "sandbox_net_run",
    }
)

VALID_ARTIFACT_STATUSES = frozenset(
    {
        "draft",
        "awaiting_approval",
        "approved",
        "installed",
        "quarantined",
        "rejected",
        "expired",
    }
)


class ArtifactRegistry:
    """SQLite WAL-backed registry for sandbox artifacts, HITL approvals, and MAS manifests."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        default_ttl_seconds: int = 600,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.default_ttl_seconds = max(30, int(default_ttl_seconds))
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._db: Optional[aiosqlite.Connection] = None

    def _now(self) -> datetime:
        dt = self._now_fn()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt

    async def _ensure_db(self) -> aiosqlite.Connection:
        if self._db is None:
            await self.initialize()
        assert self._db is not None
        return self._db

    async def initialize(self) -> None:
        if self._db is not None:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(str(self.db_path))
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sandbox_artifacts (
                id TEXT PRIMARY KEY,
                artifact_type TEXT NOT NULL,
                title TEXT NOT NULL,
                filename TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                diff_text TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                sha256 TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'awaiting_approval',
                boot_status TEXT NOT NULL DEFAULT 'pending',
                traceback_tail TEXT NOT NULL DEFAULT '',
                ast_report_json TEXT NOT NULL DEFAULT '{}',
                node_id TEXT NOT NULL DEFAULT '',
                target_rel_path TEXT NOT NULL DEFAULT '',
                approved_by TEXT NOT NULL DEFAULT '',
                decision_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sandbox_artifacts_status ON sandbox_artifacts(status, updated_at DESC)"
        )
        await conn.commit()
        self._db = conn

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    def _row_to_dict(self, row: aiosqlite.Row) -> Dict[str, Any]:
        d = dict(row)
        d["kind"] = d.get("artifact_type")
        try:
            d["ast_report"] = json.loads(d.get("ast_report_json") or "{}")
        except Exception:
            d["ast_report"] = {}
        return d

    async def _expire_stale_pending(self, conn: aiosqlite.Connection) -> None:
        now_iso = self._now().isoformat()
        await conn.execute(
            """
            UPDATE sandbox_artifacts
            SET status = 'expired', updated_at = ?
            WHERE status = 'awaiting_approval' AND expires_at != '' AND expires_at < ?
            """,
            (now_iso, now_iso),
        )
        await conn.commit()

    async def register_artifact(
        self,
        *,
        artifact_type: Optional[str] = None,
        kind: Optional[str] = None,
        title: str,
        filename: str,
        content: str,
        summary: str = "",
        description: str = "",
        ast_report: Optional[Dict[str, Any]] = None,
        diff_text: str = "",
        node_id: str = "",
        target_rel_path: str = "",
        status: str = "awaiting_approval",
        ttl_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        atype = ((artifact_type or kind) or "").strip()
        if atype not in VALID_ARTIFACT_TYPES:
            raise ValueError(f"Unsupported artifact_type: {atype!r}")
        resolved_summary = summary or description
        clean_status = (status or "awaiting_approval").strip()
        if clean_status not in VALID_ARTIFACT_STATUSES:
            raise ValueError(f"Unsupported artifact status: {clean_status!r}")

        safe_name = Path(filename or "artifact.txt").name
        if not safe_name or safe_name.startswith("."):
            raise ValueError("Invalid artifact filename")

        body = content or ""
        sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        art_id = f"art_{uuid.uuid4().hex[:12]}"
        now = self._now()
        ttl = max(30, int(ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds))
        expires_at = (now + timedelta(seconds=ttl)).isoformat() if clean_status == "awaiting_approval" else ""

        conn = await self._ensure_db()
        await conn.execute(
            """
            INSERT INTO sandbox_artifacts (
                id, artifact_type, title, filename, content, diff_text, summary,
                sha256, status, boot_status, traceback_tail, ast_report_json,
                node_id, target_rel_path, created_at, updated_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?, ?, ?, ?, ?, ?)
            """,
            (
                art_id,
                atype,
                (title or safe_name)[:180],
                safe_name,
                body,
                diff_text or "",
                resolved_summary[:600],
                sha,
                clean_status,
                json.dumps(ast_report or {}, ensure_ascii=False),
                node_id or "",
                target_rel_path or f"game/Submods/EmeraldMind_Creations/{safe_name}",
                now.isoformat(),
                now.isoformat(),
                expires_at,
            ),
        )
        await conn.commit()
        item = await self.get_artifact(art_id)
        assert item is not None
        return item

    async def get_artifact(self, artifact_id: str) -> Optional[Dict[str, Any]]:
        conn = await self._ensure_db()
        await self._expire_stale_pending(conn)
        async with conn.execute("SELECT * FROM sandbox_artifacts WHERE id = ?", (artifact_id,)) as cur:
            row = await cur.fetchone()
        return self._row_to_dict(row) if row is not None else None

    async def list_artifacts(
        self,
        *,
        status: Optional[str] = None,
        artifact_type: Optional[str] = None,
        limit: int = 60,
    ) -> List[Dict[str, Any]]:
        conn = await self._ensure_db()
        await self._expire_stale_pending(conn)
        clauses: List[str] = []
        params: List[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status.strip())
        if artifact_type:
            clauses.append("artifact_type = ?")
            params.append(artifact_type.strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(200, int(limit)))
        params.append(safe_limit)
        async with conn.execute(
            f"SELECT * FROM sandbox_artifacts {where_sql} ORDER BY created_at DESC LIMIT ?",
            params,
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_dict(r) for r in rows]

    async def approve_artifact(self, artifact_id: str, *, approved_by: str = "dashboard") -> Dict[str, Any]:
        conn = await self._ensure_db()
        item = await self.get_artifact(artifact_id)
        if item is None:
            raise KeyError(f"Artifact not found: {artifact_id}")
        if item["status"] == "expired":
            raise ValueError("Approval window expired (default-deny); regenerate or re-submit artifact")
        if item["status"] == "quarantined":
            raise ValueError("Quarantined artifact cannot be approved directly")

        now_iso = self._now().isoformat()
        await conn.execute(
            """
            UPDATE sandbox_artifacts
            SET status = 'approved', approved_by = ?, updated_at = ?
            WHERE id = ?
            """,
            (approved_by[:64], now_iso, artifact_id),
        )
        await conn.commit()
        updated = await self.get_artifact(artifact_id)
        assert updated is not None
        return updated

    async def reject_artifact(self, artifact_id: str, *, reason: str = "") -> Dict[str, Any]:
        conn = await self._ensure_db()
        item = await self.get_artifact(artifact_id)
        if item is None:
            raise KeyError(f"Artifact not found: {artifact_id}")
        now_iso = self._now().isoformat()
        await conn.execute(
            """
            UPDATE sandbox_artifacts
            SET status = 'rejected', decision_reason = ?, updated_at = ?
            WHERE id = ?
            """,
            ((reason or "Отклонено пользователем")[:500], now_iso, artifact_id),
        )
        await conn.commit()
        updated = await self.get_artifact(artifact_id)
        assert updated is not None
        return updated

    async def quarantine_artifact(self, artifact_id: str, *, reason: str = "") -> Dict[str, Any]:
        conn = await self._ensure_db()
        item = await self.get_artifact(artifact_id)
        if item is None:
            raise KeyError(f"Artifact not found: {artifact_id}")
        now_iso = self._now().isoformat()
        await conn.execute(
            """
            UPDATE sandbox_artifacts
            SET status = 'quarantined', boot_status = 'quarantined', decision_reason = ?, updated_at = ?
            WHERE id = ?
            """,
            ((reason or "Перенесено в карантин")[:500], now_iso, artifact_id),
        )
        await conn.commit()
        updated = await self.get_artifact(artifact_id)
        assert updated is not None
        return updated

    async def report_boot_status(
        self,
        artifact_id: str,
        *,
        status: str,
        traceback_tail: str = "",
        quarantined_file: str = "",
    ) -> Dict[str, Any]:
        clean_boot = (status or "").strip().lower()
        if clean_boot not in ("ok", "crashed", "quarantined"):
            raise ValueError("status must be 'ok', 'crashed', or 'quarantined'")
        conn = await self._ensure_db()
        item = await self.get_artifact(artifact_id)
        if item is None:
            raise KeyError(f"Artifact not found: {artifact_id}")

        now_iso = self._now().isoformat()
        if clean_boot == "ok":
            new_art_status = "installed"
            boot_status = "ok"
            reason = item.get("decision_reason") or ""
        else:
            new_art_status = "quarantined"
            boot_status = clean_boot
            reason = f"Auto-quarantined on boot ({quarantined_file or item['filename']})"

        await conn.execute(
            """
            UPDATE sandbox_artifacts
            SET status = ?, boot_status = ?, traceback_tail = ?, decision_reason = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                new_art_status,
                boot_status,
                (traceback_tail or "")[:2400],
                reason[:500],
                now_iso,
                artifact_id,
            ),
        )
        await conn.commit()
        updated = await self.get_artifact(artifact_id)
        assert updated is not None
        return updated

    async def get_creations_manifest(self) -> List[Dict[str, Any]]:
        conn = await self._ensure_db()
        await self._expire_stale_pending(conn)
        async with conn.execute(
            """
            SELECT id, artifact_type, title, filename, summary, sha256, status,
                   boot_status, target_rel_path, updated_at
            FROM sandbox_artifacts
            WHERE artifact_type IN ('rpy_widget', 'rpy_minigame')
              AND status IN ('approved', 'installed', 'quarantined')
            ORDER BY updated_at DESC
            """
        ) as cur:
            rows = await cur.fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["download_url"] = f"/api/sandbox/creations/download?id={d['id']}"
            out.append(d)
        return out

    async def list_pending_approvals(self, limit: int = 20) -> List[Dict[str, Any]]:
        items = await self.list_artifacts(status="awaiting_approval", limit=limit)
        return [
            {
                "id": it["id"],
                "kind": "sandbox_artifact",
                "artifact_type": it["artifact_type"],
                "title": it["title"],
                "filename": it["filename"],
                "summary": it["summary"],
                "sha256": it["sha256"],
                "expires_at": it["expires_at"],
            }
            for it in items
        ]

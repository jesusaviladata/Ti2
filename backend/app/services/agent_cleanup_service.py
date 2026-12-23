"""Regla de limpieza de cada agente: qué se limpia, qué se conserva y cuándo.

``remote_servers.cleanup_settings`` guarda la lista de propiedades aprobada al
validar la raíz, los objetivos, los días a conservar y la programación.
``remote_servers.cleanup_state`` guarda cuándo quedó limpia cada propiedad.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from app.core.errors import ConflictError, DomainError, NotFoundError
from app.models.operations import BackgroundJob, RemoteAgent, RemoteCleanupExecution, RemoteServer
from app.repositories.agent_admin_repository import AgentAdminRepository
from app.repositories.cleanup_repository import tenant_uuid

# Firma de una propiedad. Se exige completa aunque solo se limpien algunos objetivos.
SIGNATURE_FOLDERS = ["Log", "LogSec", "LogsRadian", "Respuesta"]
SIGNATURE_FILES = ["BD_log.txt"]
DEFAULT_TARGETS = [*SIGNATURE_FOLDERS, *SIGNATURE_FILES]
DEFAULT_MIN_AGE_DAYS = 30
RECENTLY_CLEANED_DAYS = 7
MIN_AGENT_VERSION = (0, 5, 7)
SCHEDULE_TTL = timedelta(hours=6)


def clean_exclusions(values: list[str] | None) -> list[str]:
    result: list[str] = []
    for value in values or []:
        text = value.strip().replace("/", "\\").strip("\\")
        if not text:
            continue
        if len(text) > 512 or ":" in text or ".." in text.split("\\"):
            raise DomainError("CLEANUP_EXCLUSION_INVALID", f"Carpeta excluida no válida: {value[:80]}", 422)
        if text.casefold() not in {item.casefold() for item in result}:
            result.append(text)
    return result


def require_rule_support(agent: RemoteAgent) -> None:
    """Un agente anterior ignoraría los días a conservar y borraría archivos recientes."""
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", str(agent.agent_version or ""))
    if not match or tuple(int(part) for part in match.groups()) < MIN_AGENT_VERSION:
        raise ConflictError(
            "Actualice el agente de este servidor a la versión 0.5.7 para usar Limpieza",
            code="AGENT_UPDATE_REQUIRED",
        )


def _targets(server: RemoteServer) -> list[str]:
    return list((server.cleanup_settings or {}).get("targets") or DEFAULT_TARGETS)


def _min_age(server: RemoteServer) -> int:
    value = (server.cleanup_settings or {}).get("minAgeDays")
    return DEFAULT_MIN_AGE_DAYS if value is None else int(value)


def execution_targets(server: RemoteServer) -> list[str]:
    return [f"core/{name}" for name in _targets(server)]


def rule_key(server: RemoteServer) -> dict[str, Any]:
    """Identifica la regla con la que se simuló o se limpió."""
    return {"root": server.base_path, "targets": _targets(server), "minAgeDays": _min_age(server)}


def command_rule_key(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "root": payload.get("root"),
        "targets": [*payload.get("targetFolders", []), *payload.get("targetFiles", [])],
        "minAgeDays": payload.get("minAgeDays"),
    }


def recently_cleaned(server: RemoteServer, now: datetime | None = None) -> set[str]:
    limit = (now or datetime.now(timezone.utc)) - timedelta(days=RECENTLY_CLEANED_DAYS)
    cleaned = (server.cleanup_state or {}).get("cleaned") or {}
    return {path for path, stamp in cleaned.items() if datetime.fromisoformat(stamp) > limit}


def simulation_rule(
    server: RemoteServer, *, include_recent: bool = False, now: datetime | None = None
) -> dict[str, Any]:
    targets = _targets(server)
    rule: dict[str, Any] = {
        "root": server.base_path,
        "containerFolder": "core",
        "targetFolders": [name for name in SIGNATURE_FOLDERS if name in targets],
        "targetFiles": [name for name in SIGNATURE_FILES if name in targets],
        "signatureFolders": SIGNATURE_FOLDERS,
        "signatureFiles": SIGNATURE_FILES,
        "minAgeDays": _min_age(server),
        "excludeFolders": list((server.cleanup_settings or {}).get("excludeFolders") or []),
    }
    properties = (server.cleanup_settings or {}).get("properties")
    if properties:
        recent = set() if include_recent else recently_cleaned(server, now)
        rule["properties"] = [path for path in properties if path not in recent]
        if not rule["properties"]:
            raise ConflictError(
                f"Todas las propiedades se limpiaron en los últimos {RECENTLY_CLEANED_DAYS} días",
                code="CLEANUP_NOTHING_PENDING",
            )
    return rule


def apply_validation(
    server: RemoteServer, result: dict[str, Any], exclude: list[str], *, root_changed: bool
) -> None:
    """Guarda la lista aprobada. Con otra raíz, la programación y el historial ya no aplican."""
    settings = {} if root_changed else dict(server.cleanup_settings or {})
    settings["excludeFolders"] = exclude
    if isinstance(result.get("propertyPaths"), list):
        settings["properties"] = [str(item) for item in result["propertyPaths"]]
        settings["complete"] = (
            not result.get("truncated") and len(settings["properties"]) == result.get("propertiesDetected")
        )
    else:
        settings.pop("properties", None)
        settings.pop("complete", None)
    server.cleanup_settings = settings
    if root_changed:
        server.cleanup_state = {}


def mark_cleaned(server: RemoteServer, names: Any, now: datetime) -> None:
    if not isinstance(names, list) or not names:
        return
    known = set((server.cleanup_settings or {}).get("properties") or [])
    state = dict(server.cleanup_state or {})
    cleaned = {path: stamp for path, stamp in (state.get("cleaned") or {}).items() if path in known}
    cleaned.update({str(name): now.isoformat() for name in names if str(name) in known})
    state["cleaned"] = cleaned
    server.cleanup_state = state


def public_settings(server: RemoteServer) -> dict[str, Any]:
    from app.services.agent_cleanup_scheduler import next_cleanup_run

    settings = server.cleanup_settings or {}
    properties = settings.get("properties") or []
    recent = recently_cleaned(server) & set(properties)
    schedule = settings.get("schedule") or {
        "enabled": False, "weekdays": [6], "localTime": "03:00", "timezone": "America/Mexico_City"
    }
    return {
        "targets": _targets(server),
        "minAgeDays": _min_age(server),
        "excludeFolders": settings.get("excludeFolders") or [],
        "propertyCount": len(properties),
        "propertiesSaved": bool(properties),
        "complete": bool(settings.get("complete")),
        "recentlyCleaned": len(recent),
        "recentDays": RECENTLY_CLEANED_DAYS,
        "schedule": {key: schedule[key] for key in ("enabled", "weekdays", "localTime", "timezone")},
        "nextRunAt": next_cleanup_run(schedule),
    }


class AgentCleanupSettingsService:
    def __init__(self, db: Any, *, admin_repo: Any | None = None):
        self.db = db
        self.admin = admin_repo or AgentAdminRepository(db)

    async def _server(self, tenant_id: str, agent_id: str) -> RemoteServer:
        server = await self.admin.get_server_for_agent(tenant_id, agent_id)
        if server is None:
            raise NotFoundError("Configuración del agente")
        return server

    async def update(
        self,
        tenant_id: str,
        agent_id: str,
        *,
        min_age_days: int,
        targets: list[str],
        schedule: dict[str, Any],
        user_id: str,
    ) -> RemoteServer:
        from app.services.agent_cleanup_scheduler import cleanup_trigger

        server = await self._server(tenant_id, agent_id)
        allowed = [*SIGNATURE_FOLDERS, *SIGNATURE_FILES]
        if not targets or any(name not in allowed for name in targets):
            raise DomainError("CLEANUP_TARGET_INVALID", "Seleccione al menos un objetivo válido", 422)
        settings = dict(server.cleanup_settings or {})
        schedule = {**schedule, "weekdays": sorted(set(schedule["weekdays"]))}
        cleanup_trigger(schedule)  # valida días, hora y zona
        if schedule["enabled"]:
            if min_age_days < 7:
                raise DomainError(
                    "CLEANUP_SCHEDULE_MIN_AGE", "La limpieza programada debe conservar al menos 7 días", 422
                )
            if not settings.get("properties"):
                raise ConflictError(
                    "Valide y guarde la raíz antes de programar la limpieza", code="CLEANUP_LIST_REQUIRED"
                )
            schedule["userId"] = user_id
        ordered = [name for name in allowed if name in targets]
        if ordered != _targets(server) or min_age_days != _min_age(server):
            # Con otra regla, "ya limpia" deja de ser cierto.
            server.cleanup_state = {}
        server.cleanup_settings = {
            **settings, "minAgeDays": min_age_days, "targets": ordered, "schedule": schedule
        }
        await self.db.flush()
        return server

    async def executions(self, tenant_id: str, agent_id: str, limit: int = 10) -> list[dict[str, Any]]:
        server = await self._server(tenant_id, agent_id)
        rows = (
            await self.db.execute(
                select(RemoteCleanupExecution, BackgroundJob)
                .outerjoin(BackgroundJob, BackgroundJob.resource_id == RemoteCleanupExecution.id)
                .where(
                    RemoteCleanupExecution.tenant_id == tenant_uuid(tenant_id),
                    RemoteCleanupExecution.server_id == server.id,
                )
                .order_by(RemoteCleanupExecution.started_at.desc())
                .limit(limit)
            )
        ).all()
        return [
            {**serialize_execution(item, job.status if job else None), "job": serialize_job(job)}
            for item, job in rows
        ]


def serialize_job(job: BackgroundJob | None) -> dict[str, Any] | None:
    """Avance de una limpieza en curso, para mostrarlo aunque se recargue el panel."""
    if job is None:
        return None
    return {
        "id": str(job.id),
        "phase": job.phase,
        "processedUnits": job.processed_units,
        "totalUnits": job.total_units,
        "foundCount": job.found_count,
    }


def serialize_execution(
    item: RemoteCleanupExecution, job_status: str | None, now: datetime | None = None
) -> dict[str, Any]:
    summary = item.summary or {}
    status = item.status
    if (
        status == "running"
        and job_status in {None, "queued"}
        and item.started_at < (now or datetime.now(timezone.utc)) - SCHEDULE_TTL
    ):
        status = "expired"  # el agente nunca recogió la orden
    return {
        "id": str(item.id),
        "kind": "scheduled" if item.kind == "agent_scheduled" else "manual",
        "status": status,
        "startedAt": item.started_at.isoformat(),
        "finishedAt": item.finished_at.isoformat() if item.finished_at else None,
        "deletedCount": int(summary.get("deletedCount") or 0),
        "bytesDeleted": int(summary.get("bytesDeleted") or 0),
        "failedCount": int(summary.get("failedCount") or 0),
        "complete": summary.get("complete"),
        "error": summary.get("error"),
        "byProperty": list(summary.get("byProperty") or [])[:300],
        "targets": item.targets,
    }

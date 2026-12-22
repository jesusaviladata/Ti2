"""Limpieza programada de los agentes."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.core.errors import DomainError
from app.core.scheduler import scheduler
from app.models.operations import Notification, RemoteCleanupExecution, RemoteServer
from app.services.agent_backup_scheduler import WEEKDAY_NAMES, _time_parts, _timezone
from app.services.agent_cleanup_service import (
    SCHEDULE_TTL,
    execution_targets,
    require_rule_support,
    rule_key,
    simulation_rule,
)

logger = logging.getLogger(__name__)


def cleanup_trigger(schedule: dict[str, Any]) -> CronTrigger:
    days = sorted(set(schedule.get("weekdays") or []))
    if not days or any(day not in range(7) for day in days):
        raise DomainError("CLEANUP_SCHEDULE_DAYS", "Seleccione al menos un día válido", 422)
    hour, minute = _time_parts(str(schedule.get("localTime") or ""))
    return CronTrigger(
        day_of_week=",".join(WEEKDAY_NAMES[day] for day in days),
        hour=hour,
        minute=minute,
        timezone=_timezone(str(schedule.get("timezone") or "")),
    )


def next_cleanup_run(schedule: dict[str, Any], now: datetime | None = None) -> str | None:
    if not schedule.get("enabled"):
        return None
    value = cleanup_trigger(schedule).get_next_fire_time(None, now or datetime.now(timezone.utc))
    return value.isoformat() if value else None


async def start_scheduled_cleanup(db: Any, server: RemoteServer, *, operations: Any | None = None) -> None:
    """Crea la ejecución y la orden. Si no se puede, queda registrado el motivo."""
    from app.services.agent_operation_service import AgentOperationService

    service = operations or AgentOperationService(db)
    schedule = (server.cleanup_settings or {}).get("schedule") or {}
    execution = RemoteCleanupExecution(
        tenant_id=server.tenant_id,
        server_id=server.id,
        user_id=uuid.UUID(schedule["userId"]) if schedule.get("userId") else None,
        kind="agent_scheduled",
        status="running",
        targets=execution_targets(server),
        summary={"root": server.base_path, "rule": rule_key(server)},
        started_at=datetime.now(timezone.utc),
    )
    db.add(execution)
    await db.flush()
    try:
        agent = await service._agent(str(server.tenant_id), str(server.agent_id))
        require_rule_support(agent)
        # Todas las propiedades aprobadas: la programación no omite las limpiadas hace poco.
        rule = simulation_rule(server, include_recent=True)
        if not rule.get("properties") or rule["minAgeDays"] < 7:
            raise DomainError("CLEANUP_SCHEDULE_RULE", "La regla programada está incompleta", 409)
        job = service._job(agent, "agent_cleanup_execution", execution.id)
        await db.flush()
        await service.commands.create_command(
            tenant_id=str(server.tenant_id),
            agent_id=str(agent.id),
            command_type="run_structural_cleanup",
            payload=rule,
            idempotency_key=f"cleanup-scheduled:{execution.id}",
            job_id=str(job.id),
            ttl_seconds=int(SCHEDULE_TTL.total_seconds()),
        )
    except DomainError as exc:
        execution.status = "failed"
        execution.finished_at = datetime.now(timezone.utc)
        execution.summary = {**execution.summary, "error": exc.message}
        db.add(
            Notification(
                tenant_id=server.tenant_id,
                user_id=None,
                kind="cleanup_failed",
                title="Limpieza programada no realizada",
                message=f"{server.name}: {exc.message}",
                severity="error",
                metadata_json={"executionId": str(execution.id)},
            )
        )
        await db.flush()


async def run_cleanup_schedule_for_server(server_id: str) -> None:
    async with AsyncSessionLocal() as db:
        server = await db.scalar(
            select(RemoteServer).where(RemoteServer.id == uuid.UUID(server_id)).with_for_update(skip_locked=True)
        )
        if server is None or not ((server.cleanup_settings or {}).get("schedule") or {}).get("enabled"):
            return
        now = datetime.now(timezone.utc)
        state = dict(server.cleanup_state or {})
        last = state.get("lastScheduledAt")
        if last and now - datetime.fromisoformat(last) < timedelta(minutes=2):
            return  # otra réplica ya la lanzó
        server.cleanup_state = {**state, "lastScheduledAt": now.isoformat()}
        await start_scheduled_cleanup(db, server)
        await db.commit()


def sync_cleanup_schedule(server: RemoteServer) -> None:
    job_id = f"agent-cleanup:{server.id}"
    schedule = (server.cleanup_settings or {}).get("schedule") or {}
    if not schedule.get("enabled"):
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)
        return
    scheduler.add_job(
        run_cleanup_schedule_for_server,
        cleanup_trigger(schedule),
        args=[str(server.id)],
        id=job_id,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )


async def load_agent_cleanup_schedules() -> None:
    async with AsyncSessionLocal() as db:
        servers = (await db.execute(select(RemoteServer).where(RemoteServer.transport == "agent"))).scalars()
        for server in servers:
            try:
                sync_cleanup_schedule(server)
            except DomainError:
                logger.warning("Programación de limpieza no válida en %s", server.id)

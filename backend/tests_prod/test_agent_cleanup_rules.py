"""Regla de limpieza del agente: retención, lista aprobada, ya limpias y programación."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.core.errors import ConflictError, DomainError
from app.models.operations import BackgroundJob, Notification, RemoteAgent, RemoteCleanupExecution, RemoteServer
from app.services import agent_cleanup_scheduler as scheduling
from app.services.agent_cleanup_service import (
    AgentCleanupSettingsService,
    apply_validation,
    clean_exclusions,
    mark_cleaned,
    public_settings,
    require_rule_support,
    serialize_execution,
    serialize_job,
    simulation_rule,
)

NOW = datetime.now(timezone.utc)
SCHEDULE = {"enabled": True, "weekdays": [6], "localTime": "03:00", "timezone": "America/Mexico_City"}


def server(**settings):
    return RemoteServer(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), agent_id=uuid.uuid4(), name="S", base_path="D:\\",
        cleanup_settings=settings, cleanup_state={},
    )


def agent(version="0.5.7"):
    return RemoteAgent(id=uuid.uuid4(), tenant_id=uuid.uuid4(), agent_version=version, hostname="S")


class Db:
    def __init__(self):
        self.added = []

    def add(self, value):
        self.added.append(value)

    async def flush(self):
        for value in self.added:
            if getattr(value, "id", None) is None:
                value.id = uuid.uuid4()


@pytest.mark.parametrize("version, ok", [("0.5.7", True), ("0.10.0", True), ("1.0.0", True), ("0.5.6", False), ("", False)])
def test_old_agents_cannot_clean_because_they_ignore_retention(version, ok):
    if ok:
        require_rule_support(agent(version))
    else:
        with pytest.raises(ConflictError) as rejected:
            require_rule_support(agent(version))
        assert rejected.value.code == "AGENT_UPDATE_REQUIRED"


def test_recently_cleaned_properties_are_not_proposed_again():
    item = server(properties=["A", "B", "C"])
    mark_cleaned(item, ["A", "desconocida"], NOW - timedelta(days=1))
    mark_cleaned(item, ["B"], NOW - timedelta(days=8))
    assert "desconocida" not in item.cleanup_state["cleaned"]
    assert simulation_rule(item)["properties"] == ["B", "C"]  # B ya cumplió 7 días
    assert simulation_rule(item, include_recent=True)["properties"] == ["A", "B", "C"]
    mark_cleaned(item, ["B", "C"], NOW)
    with pytest.raises(ConflictError) as nothing:
        simulation_rule(item)
    assert nothing.value.code == "CLEANUP_NOTHING_PENDING"
    assert public_settings(item)["recentlyCleaned"] == 3


def test_validation_saves_the_list_and_new_root_resets_schedule():
    item = server(minAgeDays=60, schedule=SCHEDULE)
    result = {"propertyPaths": ["G\\A", "G\\B"], "propertiesDetected": 2, "truncated": False}
    apply_validation(item, result, ["FTP"], root_changed=False)
    mark_cleaned(item, ["G\\A"], NOW)
    assert item.cleanup_settings["minAgeDays"] == 60 and item.cleanup_settings["schedule"]["enabled"]
    assert public_settings(item)["complete"] is True and public_settings(item)["propertyCount"] == 2
    apply_validation(item, {**result, "propertiesDetected": 9}, [], root_changed=True)
    assert "schedule" not in item.cleanup_settings and item.cleanup_state == {}
    assert public_settings(item)["complete"] is False and public_settings(item)["nextRunAt"] is None


def test_exclusions_are_relative_and_unique():
    assert clean_exclusions([" FTP/ ", "ftp", "Apps\\Backups", ""]) == ["FTP", "Apps\\Backups"]
    for bad in ("C:\\Windows", "..\\fuera", "a/../b"):
        with pytest.raises(DomainError):
            clean_exclusions([bad])


class Admin:
    def __init__(self, item):
        self.item = item

    async def get_server_for_agent(self, *_a):
        return self.item


async def _update(item, **values):
    data = {"min_age_days": 30, "targets": ["Log"], "schedule": SCHEDULE, "user_id": str(uuid.uuid4()), **values}
    return await AgentCleanupSettingsService(Db(), admin_repo=Admin(item)).update("t", "a", **data)


@pytest.mark.asyncio
async def test_settings_rules():
    item = server(properties=["A"])
    mark_cleaned(item, ["A"], NOW)
    await _update(item)
    assert item.cleanup_state == {}  # cambió la regla: hay que volver a revisar
    assert simulation_rule(item)["targetFolders"] == ["Log"] and simulation_rule(item)["targetFiles"] == []
    assert public_settings(item)["nextRunAt"]
    for bad in ({"min_age_days": 6}, {"targets": ["Windows"]}, {"targets": []}, {"schedule": {**SCHEDULE, "weekdays": []}},
                {"schedule": {**SCHEDULE, "localTime": "25:00"}}):
        with pytest.raises(DomainError):
            await _update(item, **bad)
    await _update(item, min_age_days=0, schedule={**SCHEDULE, "enabled": False})  # a mano sí se permite
    with pytest.raises(ConflictError):
        await _update(server())  # sin lista aprobada no se programa


class Operations:
    def __init__(self, item, failure=None):
        self.item, self.failure, self.created = item, failure, []
        self.commands = self

    async def _agent(self, *_a, **_k):
        if self.failure:
            raise self.failure
        return self.item

    def _job(self, *_a):
        return type("Job", (), {"id": uuid.uuid4()})()

    async def create_command(self, **kwargs):
        self.created.append(kwargs)


@pytest.mark.asyncio
async def test_scheduled_run_sends_the_full_approved_rule():
    item = server(properties=["A", "B"], minAgeDays=45, schedule=SCHEDULE)
    mark_cleaned(item, ["A"], NOW)
    db, operations = Db(), Operations(agent())
    await scheduling.start_scheduled_cleanup(db, item, operations=operations)
    command = operations.created[0]
    assert command["command_type"] == "run_structural_cleanup"
    assert command["payload"]["properties"] == ["A", "B"] and command["payload"]["minAgeDays"] == 45
    assert [type(value) for value in db.added] == [RemoteCleanupExecution]


@pytest.mark.asyncio
@pytest.mark.parametrize("operations", [Operations(None, ConflictError("El agente está desconectado")), Operations(agent("0.5.6"))])
async def test_scheduled_run_that_cannot_start_is_reported(operations):
    db = Db()
    await scheduling.start_scheduled_cleanup(db, server(properties=["A"], schedule=SCHEDULE), operations=operations)
    assert operations.created == []
    execution, notification = db.added
    assert execution.status == "failed" and execution.summary["error"]
    assert isinstance(notification, Notification) and notification.kind == "cleanup_failed"


def test_execution_never_picked_up_is_shown_as_expired():
    item = RemoteCleanupExecution(
        id=uuid.uuid4(), kind="agent_scheduled", status="running", targets=[], summary={}, started_at=NOW - timedelta(hours=7)
    )
    assert serialize_execution(item, "queued")["status"] == "expired"
    assert serialize_execution(item, "running")["status"] == "running"


@pytest.mark.asyncio
async def test_history_exposes_live_progress_so_the_panel_can_resume():
    target = server()
    item = RemoteCleanupExecution(
        id=uuid.uuid4(), kind="agent_manual", status="running", targets=[], summary={}, started_at=NOW
    )
    job = BackgroundJob(
        id=uuid.uuid4(), kind="agent_cleanup", status="running", phase="deleting_logs",
        processed_units=50, total_units=200, found_count=48,
    )

    class Rows:
        def all(self):
            return [(item, job), (item, None)]

    class HistoryDb:
        async def execute(self, *_a):
            return Rows()

    class Admin:
        async def get_server_for_agent(self, *_a):
            return target

    live, orphan = await AgentCleanupSettingsService(HistoryDb(), admin_repo=Admin()).executions(
        str(target.tenant_id), str(target.agent_id)
    )
    assert live["job"] == {
        "id": str(job.id), "phase": "deleting_logs", "processedUnits": 50, "totalUnits": 200, "foundCount": 48
    }
    assert live["status"] == "running" and orphan["job"] is None and serialize_job(None) is None


class Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class ProjectionDb:
    """Devuelve la ejecución y luego el servidor, en el orden en que se consultan."""

    def __init__(self, *values):
        self.values = list(values)

    async def execute(self, *_a):
        return Result(self.values.pop(0))


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_completed_cleanup_marks_properties_only_if_the_rule_is_the_same(changed):
    from app.models.operations import AgentCommand
    from app.services.agent_cleanup_service import rule_key
    from app.services.agent_command_service import AgentCommandService

    item = server(properties=["A", "B"], minAgeDays=30)
    execution = RemoteCleanupExecution(
        id=uuid.uuid4(), server_id=item.id, status="running", targets=[], summary={"rule": rule_key(item)}
    )
    if changed:
        item.cleanup_settings = {**item.cleanup_settings, "minAgeDays": 10}

    class Repo:
        async def get_background_job(self, _id):
            return type("Job", (), {"resource_id": execution.id})()

    service = AgentCommandService.__new__(AgentCommandService)
    service.db, service.repo = ProjectionDb(execution, item), Repo()
    command = AgentCommand(command_type="run_structural_cleanup", job_id=uuid.uuid4(), payload={})
    result = {"deletedCount": 3, "failedCount": 1, "root": "D:\\otro formato", "cleanedProperties": ["A"], "byProperty": [{"path": "A"}]}
    await service._project_cleanup_complete(command, result, NOW)
    assert execution.status == "completed_with_warnings" and "cleanedProperties" not in execution.summary
    assert execution.summary["byProperty"] == [{"path": "A"}]
    assert list((item.cleanup_state or {}).get("cleaned", {})) == ([] if changed else ["A"])


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_execution_is_rejected_if_the_rule_changed_after_simulating(changed):
    from app.services.agent_operation_service import AgentOperationService

    item = server(properties=["A"])
    item.configuration_hash = "h"
    payload = {**simulation_rule(item), "configurationHash": "h"}
    if changed:
        item.cleanup_settings = {**item.cleanup_settings, "minAgeDays": 0}

    class Jobs:
        async def get_job(self, *_a):
            return type("Job", (), {
                "id": uuid.uuid4(), "kind": "agent_cleanup_simulation", "status": "completed", "resource_id": item.id,
                "result": {"simulationId": "s", "manifestHash": "m"},
            })()

        async def get_server(self, *_a):
            return item

        async def get_command_for_job(self, _id):
            return type("Command", (), {"payload": payload})()

    fake = Operations(agent())
    service = AgentOperationService.__new__(AgentOperationService)
    service.db, service.admin, service.commands = Db(), Jobs(), fake
    service._agent = fake._agent
    if changed:
        with pytest.raises(ConflictError) as stale:
            await service.start_cleanup_execution("t", "j")
        assert stale.value.code == "CLEANUP_SIMULATION_STALE" and fake.created == []
    else:
        await service.start_cleanup_execution("t", "j")
        assert fake.created[0]["payload"]["continueBatches"] is True

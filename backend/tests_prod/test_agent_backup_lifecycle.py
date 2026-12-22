import uuid
from datetime import datetime, timezone

import pytest

from app.models.backup import Backup, BackupDestination, BackupStatus, BackupType
from app.models.operations import AgentCommand
from app.services.agent_command_service import AgentCommandService


class FakeDb:
    async def flush(self):
        return None


class LifecycleService(AgentCommandService):
    def __init__(self, backups):
        super().__init__(FakeDb(), repo=None)
        self.backups = backups

    async def _backups_for_command(self, _command):
        return self.backups


def command(command_type="run_backup_batch"):
    return AgentCommand(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), agent_id=uuid.uuid4(),
        command_type=command_type, payload={"runId": "run-1"}, payload_hash="0" * 64,
        status="claimed", idempotency_key="run-1", expires_at=datetime.now(timezone.utc),
    )


def backup():
    return Backup(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), database_name="Ipsofactu",
        backup_type=BackupType.full, status=BackupStatus.running,
        destination=BackupDestination.nas, progress_percent=0, delivery_status="pending",
    )


@pytest.mark.asyncio
async def test_bak_becomes_ready_before_archive_and_delivery():
    item = backup()
    service = LifecycleService([item])

    await service._project_backup_progress(
        command(), phase="backup_ready", database="Ipsofactu",
        details={
            "fileName": "Ipsofactu_2026-08-20.bak", "fileSizeBytes": 128,
            "fileSha256": "a" * 64, "verificationMethod": "restore_verifyonly",
        }, processed_units=1, total_units=1,
    )

    assert item.status == BackupStatus.completed
    assert item.progress_percent == 100
    assert item.validation_method == "restore_verifyonly"
    assert item.delivery_status == "processing"


@pytest.mark.asyncio
async def test_delivery_failure_keeps_validated_backup_ready():
    item = backup()
    item.status = BackupStatus.completed
    item.progress_percent = 100
    service = LifecycleService([item])

    await service._project_backup_failure(command(), "SFTP interrumpido", datetime.now(timezone.utc))

    assert item.status == BackupStatus.completed
    assert item.progress_percent == 100
    assert item.delivery_status == "failed"
    assert item.delivery_error_message == "SFTP interrumpido"


@pytest.mark.asyncio
async def test_retry_completion_updates_only_delivery_lifecycle():
    item = backup()
    item.status = BackupStatus.completed
    item.progress_percent = 100
    item.delivery_status = "processing"
    service = LifecycleService([item])

    await service._project_backup_complete(
        command("retry_backup_delivery"),
        {"zipPath": "D:/backup.zip", "zipSizeBytes": 64, "zipSha256": "b" * 64,
         "transfer": {"path": "/remote/backup.zip", "verified": True}},
        datetime.now(timezone.utc),
    )

    assert item.status == BackupStatus.completed
    assert item.delivery_status == "delivered"
    assert item.delivery_progress == 100


@pytest.mark.asyncio
async def test_local_zip_is_ready_without_being_reported_as_remotely_delivered():
    item = backup()
    item.destination = BackupDestination.local
    service = LifecycleService([item])

    await service._project_backup_complete(
        command(),
        {
            "databases": [
                {
                    "databaseName": "Ipsofactu",
                    "fileName": "Ipsofactu_2026-08-20.bak",
                    "verificationMethod": "restore_verifyonly",
                }
            ],
            "zipPath": "D:/2026-08-20/FULL/Backup_2026-08-20.zip",
            "transfer": {"type": "local", "verified": True},
        },
        datetime.now(timezone.utc),
    )

    assert item.delivery_status == "local_ready"
    assert item.delivery_phase == "local_ready"


@pytest.mark.asyncio
async def test_direct_backup_completion_does_not_require_zip_fields():
    item = backup()
    service = LifecycleService([item])

    await service._project_backup_complete(
        command(),
        {
            "deliveryMode": "direct",
            "databases": [
                {
                    "databaseName": "Ipsofactu",
                    "fileName": "Ipsofactu_2026-08-21.bak",
                    "filePath": r"\\backup\Respaldos\2026-08-21\Ipsofactu_2026-08-21.bak",
                    "fileSizeBytes": 1024,
                    "fileSha256": "c" * 64,
                    "verificationMethod": "restore_verifyonly",
                }
            ],
            "transfer": {"type": "smb_direct", "verified": True},
        },
        datetime.now(timezone.utc),
    )

    assert item.status == BackupStatus.completed
    assert item.delivery_status == "delivered"
    assert item.delivery_phase == "direct_ready"
    assert item.file_path.endswith("Ipsofactu_2026-08-21.bak")
    assert item.archive_path is None


# ── Ciclo por base (agente 0.5.3): cada base tiene su propia entrega ──


def named(name):
    item = backup()
    item.database_name = name
    return item


def delivered(name):
    return {
        "databaseName": name, "fileName": f"{name}_2026-12-22.bak", "fileSizeBytes": 10, "fileSha256": "a" * 64,
        "verificationMethod": "restore_verifyonly",
        "transfer": {"type": "smb", "path": rf"\\nas\r\SRV\2026-12-22\{name}.zip", "sizeBytes": 5, "sha256": "b" * 64},
    }


def undelivered(name):
    return {
        "databaseName": name, "stage": "delivery", "code": "DELIVERY_FAILED", "message": "destino lleno",
        "sourcePath": rf"D:\2026-12-22\.work\run-1\{name}_2026-12-22.bak", "fileSizeBytes": 10, "fileSha256": "c" * 64,
    }


@pytest.mark.asyncio
async def test_sequential_progress_only_touches_the_current_database():
    first, second = named("A"), named("B")
    service = LifecycleService([first, second])

    async def progress(phase, database, details):
        await service._project_backup_progress(
            command(), phase=phase, database=database, details=details, processed_units=0, total_units=2
        )

    await progress("backup_ready", "A", {"fileName": "A.bak"})
    await progress("transferring", "A", {"percent": 40})
    assert (first.delivery_phase, first.delivery_progress) == ("transferring", 40)
    assert second.status == BackupStatus.running and second.delivery_status == "pending"
    await progress("delivered", "A", delivered("A"))
    await progress("transferring", "B", {"percent": 10})
    assert first.delivery_status == "delivered" and first.archive_path.endswith("A.zip")
    # Si después el lote se interrumpe, lo ya entregado no se marca como fallido.
    await service._project_backup_failure(command(), "agente reiniciado", datetime.now(timezone.utc))
    assert first.delivery_status == "delivered" and second.status == BackupStatus.failed


@pytest.mark.asyncio
async def test_sequential_completion_reports_each_database_separately():
    ok, late, bad = named("A"), named("B"), named("C")
    service = LifecycleService([ok, late, bad])
    result = {
        "deliveryMode": "sequential",
        "databases": [delivered("A")],
        "failures": [undelivered("B"), {"databaseName": "C", "stage": "backup", "message": "sin espacio"}],
        "transfer": {"type": "smb", "verified": False},
    }
    await service._project_backup_complete(command(), result, datetime.now(timezone.utc))
    assert ok.delivery_status == "delivered" and ok.archive_sha256 == "b" * 64
    assert late.status == BackupStatus.completed and late.delivery_status == "failed"
    assert late.archive_path.endswith(".bak") and late.archive_sha256 == "c" * 64  # permite reintentar
    assert bad.status == BackupStatus.failed and bad.error_message == "sin espacio"

    added = []
    service.db.add = added.append
    service._create_backup_success_notification(command(), result)
    assert added[0].kind == "backup_fail" and "1 correctas y 2 con fallo: B, C" in added[0].message


@pytest.mark.asyncio
async def test_retry_of_one_database_does_not_touch_the_others():
    first, second = named("A"), named("B")
    first.status = second.status = BackupStatus.completed
    first.delivery_status, second.delivery_status = "delivered", "processing"

    class Db(FakeDb):
        async def execute(self, _query):
            scalars = type("S", (), {"all": lambda self: [first, second]})()
            return type("R", (), {"scalars": lambda self: scalars})()

    service = AgentCommandService(Db(), repo=None)
    retry = command("retry_backup_delivery")
    retry.payload = {"runId": "run-1", "databaseName": "B"}
    assert await service._backups_for_command(retry) == [second]
    await service._project_backup_complete(
        retry, {"deliveryMode": "sequential", "databases": [delivered("B")], "failures": []}, datetime.now(timezone.utc)
    )
    assert second.delivery_status == "delivered" and second.archive_path.endswith("B.zip")


@pytest.mark.asyncio
async def test_step_timings_are_stored_and_kept_on_delivery_retry():
    item = named("A")
    service = LifecycleService([item])
    failed = {**undelivered("A"), "timings": {"backup": 60, "validate": 20.5, "hash": 10, "wait": 0, "mal": 1, "send": -5}}
    await service._project_backup_complete(
        command(), {"deliveryMode": "sequential", "databases": [], "failures": [failed]}, datetime.now(timezone.utc)
    )
    assert item.step_timings == {"backup": 60, "validate": 20.5, "hash": 10, "wait": 0}
    retry = {**delivered("A"), "timings": {"send": 30, "verify": 25}}
    retry["transfer"]["verifiedAt"] = "destination"
    await service._project_backup_complete(
        command("retry_backup_delivery"),
        {"deliveryMode": "sequential", "databases": [retry], "failures": []}, datetime.now(timezone.utc),
    )
    assert item.step_timings["total"] == 145.5 and item.step_timings["verifiedAt"] == "destination"

    from app.services.backup_serializers import serialize_backup

    item.created_at = datetime.now(timezone.utc)
    data = serialize_backup(item)
    assert data["durationSecs"] == 145 and data["stepTimings"]["send"] == 30

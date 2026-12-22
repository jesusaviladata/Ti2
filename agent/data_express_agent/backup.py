from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import threading
import time
import zipfile
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from .delivery import (
    DeliveryError,
    FolderTarget,
    Throttle,
    copy_file,
    normalize_host_key_sha256 as _normalize_host_key_sha256,  # noqa: F401 - API histórica
    open_target,
    safe_server_name,
    stream_zip,
)


ProgressCallback = Callable[[dict[str, Any]], None]
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_CLEANUP_MARKER = ".dataexpress-cleanup-ready.json"
_SIZE_HISTORY = ".dataexpress-backup-sizes.json"
_DELIVERY_ATTEMPTS = 3
_LOGGER = logging.getLogger(__name__)
_BACKUP_TYPE_FOLDERS = {
    "full": "FULL",
    "differential": "DIFERENCIAL",
    "log": "LOG",
}


class BackupError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _diagnostic_error_message(exc: Exception) -> str:
    """Expose a bounded, credential-free database error to the operator."""
    detail = " ".join(str(exc).replace("\r", " ").replace("\n", " ").split())
    detail = re.sub(r"(?i)(password|pwd)\s*=\s*[^;\s]+", r"\1=***", detail)
    return detail[:700]


def _profile(profiles: tuple[dict[str, Any], ...], profile_id: str, kind: str) -> dict[str, Any]:
    for item in profiles:
        if item.get("id") == profile_id:
            return item
    raise BackupError(f"{kind.upper()}_PROFILE_NOT_FOUND", f"El perfil {kind} no existe en este agente")


def _safe_database_name(value: str) -> str:
    name = value.strip()
    if not _SAFE_NAME.fullmatch(name):
        raise BackupError("DATABASE_NAME_INVALID", "El nombre de base de datos no es valido")
    return name


def backup_member_name(database: str, date_text: str, backup_type: str) -> str:
    safe_database = _safe_database_name(database)
    if backup_type == "full":
        suffix, extension = "", ".bak"
    elif backup_type == "differential":
        suffix, extension = "_DIF", ".bak"
    elif backup_type == "log":
        suffix, extension = "_LOG", ".trn"
    else:
        raise BackupError("BACKUP_TYPE_INVALID", "El tipo de backup no es valido")
    return f"{safe_database}_{date_text}{suffix}{extension}"


def archive_name(database: str, date_text: str, time_text: str, backup_type: str) -> str:
    """Nombre del ZIP de una base: ``Base_2026-12-22_020000_DIF.zip``."""
    suffix = {"full": "", "differential": "_DIF", "log": "_LOG"}.get(backup_type)
    if suffix is None:
        raise BackupError("BACKUP_TYPE_INVALID", "El tipo de backup no es valido")
    return f"{_safe_database_name(database)}_{date_text}_{time_text}{suffix}.zip"


def _transfer_type_folder(backup_type: str) -> str | None:
    if backup_type == "full":
        return None
    try:
        return _BACKUP_TYPE_FOLDERS[backup_type]
    except KeyError as exc:
        raise BackupError("BACKUP_TYPE_INVALID", "El tipo de backup no es valido") from exc


def _delivery_location(zip_path: Path) -> tuple[str, str | None]:
    """Return the dated destination and optional type folder.

    Legacy 0.4.1 Full archives under Fecha/FULL remain deliverable. New Full
    archives live directly under Fecha while other types retain their folder.
    """
    parent_name = zip_path.parent.name
    if parent_name in set(_BACKUP_TYPE_FOLDERS.values()):
        date_text = zip_path.parent.parent.name
        type_folder: str | None = parent_name
    else:
        date_text = parent_name
        type_folder = None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_text):
        raise BackupError("DELIVERY_SOURCE_INVALID", "La ruta diaria del ZIP no es valida")
    return date_text, type_folder


def _sql_unicode_literal(value: str) -> str:
    """Return a safely escaped SQL Server Unicode string literal.

    BACKUP/RESTORE statements on SQL Server Express do not reliably accept ODBC
    parameter markers for their DISK path.  Paths here are agent-generated from
    a validated root and database names are separately allow-listed.
    """
    return "N'" + value.replace("'", "''") + "'"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _notify(progress: ProgressCallback | None, value: dict[str, Any]) -> None:
    """Informa al panel. Si el panel no responde, el respaldo en curso continúa."""
    if progress is None:
        return
    try:
        progress(value)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("No se pudo informar el avance %s: %s", value.get("phase"), type(exc).__name__)


def _remove_work_files(files: list[Path], work_dir: Path) -> dict[str, Any]:
    """Remove batch source files without turning a valid backup into a failure.

    Compression and an optional remote transfer have already succeeded when this
    helper runs.  A locked file is retained and reported so a duplicated remote
    backup is not created merely because local housekeeping could not finish.
    """
    deleted: list[str] = []
    retained: list[str] = []
    for path in files:
        try:
            path.unlink()
            deleted.append(path.name)
        except FileNotFoundError:
            deleted.append(path.name)
        except OSError:
            retained.append(str(path))

    if not retained:
        try:
            work_dir.rmdir()
            work_dir.parent.rmdir()
        except OSError:
            # Another retained/recovery batch may still exist below .work.
            pass
    return {
        "attemptedFiles": len(files),
        "deletedFiles": deleted,
        "retainedFiles": retained,
        "complete": not retained,
    }


def _wait_for_backup_file(
    path: Path, *, timeout_seconds: float = 90, sleep: Callable[[float], None] = time.sleep
) -> bool:
    """Wait for SQL Server to finish materializing a backup file on disk."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            if path.is_file() and path.stat().st_size > 0:
                return True
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return False
        sleep(0.5)


def _consume_sql_results(cursor: Any) -> None:
    """Drain informational result sets so SQL Server has completed BACKUP."""
    nextset = getattr(cursor, "nextset", None)
    if nextset is None:
        return
    while nextset():
        pass


def _connection_string(profile: dict[str, Any]) -> str:
    driver = str(profile.get("driver") or "ODBC Driver 18 for SQL Server")
    server = str(profile.get("server") or "").strip()
    if not server or ";" in server or ";" in driver:
        raise BackupError("SQL_PROFILE_INVALID", "El perfil SQL no tiene un servidor valido")
    authentication = str(profile.get("authentication") or "windows").lower()
    base = (
        f"DRIVER={{{driver}}};SERVER={server};DATABASE=master;"
        "TrustServerCertificate=yes;Encrypt=yes;"
    )
    if authentication != "windows":
        raise BackupError(
            "SQL_AUTH_UNSUPPORTED",
            "El agente solo acepta autenticacion integrada de Windows; configure la cuenta del servicio",
        )
    return base + "Trusted_Connection=yes;"


class BackupExecutor:
    def __init__(
        self,
        *,
        sql_profiles: tuple[dict[str, Any], ...] = (),
        destination_profiles: tuple[dict[str, Any], ...] = (),
        connect: Callable[..., Any] | None = None,
        now: Callable[[], datetime] | None = None,
        cleanup_submit: Callable[[list[Path], Path], dict[str, Any]] | None = None,
        disk_usage: Callable[[str | Path], Any] = shutil.disk_usage,
        size_history: dict[str, int] | None = None,
        server_name: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.sql_profiles = sql_profiles
        self.destination_profiles = destination_profiles
        self._connect_override = connect
        self.now = now or datetime.now
        self._cleanup_submit = cleanup_submit
        self.disk_usage = disk_usage
        self.size_history = size_history or {}
        self.server_name = safe_server_name(server_name or platform.node())
        self._sleep = sleep
        self._marker_lock = threading.Lock()

    def _allocated_database_bytes(
        self, connection: Any, databases: list[str]
    ) -> dict[str, int]:
        literals = ",".join(_sql_unicode_literal(name) for name in databases)
        rows = connection.execute(
            "SELECT DB_NAME(database_id), SUM(CAST(size AS bigint)) * 8192 "
            "FROM sys.master_files "
            f"WHERE DB_NAME(database_id) IN ({literals}) GROUP BY database_id"
        ).fetchall()
        return {str(row[0]): max(0, int(row[1] or 0)) for row in rows}

    def _preflight_space(
        self,
        connection: Any,
        databases: list[str],
        configured_root: Path,
        payload: dict[str, Any],
        *,
        work_multiplier: int = 2,
    ) -> dict[str, int]:
        allocated = self._allocated_database_bytes(connection, databases)
        missing_estimates = [
            name
            for name in databases
            if max(int(self.size_history.get(name, 0)), int(allocated.get(name, 0))) <= 0
        ]
        if missing_estimates:
            raise BackupError(
                "BACKUP_SPACE_ESTIMATE_FAILED",
                "No fue posible calcular de forma segura el espacio requerido para: "
                + ", ".join(missing_estimates),
            )
        estimates = [
            max(int(self.size_history.get(name, 0)), int(allocated.get(name, 0)))
            for name in databases
        ]
        estimated_backup_bytes = sum(estimates)
        estimated_work_bytes = estimated_backup_bytes * work_multiplier
        thresholds = payload.get("storageThresholds") or {}
        critical_reserve = int(
            thresholds.get("criticalFreeBytes") or 10 * 1024**3
        )
        usage = self.disk_usage(configured_root)
        free_bytes = int(usage.free)
        if free_bytes - estimated_work_bytes < critical_reserve:
            raise BackupError(
                "BACKUP_SPACE_INSUFFICIENT",
                "Espacio insuficiente antes de iniciar SQL Server "
                f"(libre={free_bytes}, estimado={estimated_work_bytes}, "
                f"reserva={critical_reserve}, volumen={configured_root.anchor or configured_root})",
            )
        return {
            "freeBytes": free_bytes,
            "estimatedBackupBytes": estimated_backup_bytes,
            "estimatedWorkBytes": estimated_work_bytes,
            "criticalReserveBytes": critical_reserve,
        }

    def _connect(self, profile: dict[str, Any]):
        if self._connect_override is not None:
            return self._connect_override(profile)
        try:
            import pyodbc
        except ImportError as exc:
            raise BackupError("PYODBC_UNAVAILABLE", "El paquete pyodbc no esta disponible") from exc
        try:
            return pyodbc.connect(_connection_string(profile), timeout=30, autocommit=True)
        except Exception as exc:
            raise BackupError("SQL_CONNECTION_FAILED", "No fue posible conectar con SQL Server") from exc

    def list_databases(self, sql_profile_id: str) -> dict[str, Any]:
        profile = _profile(self.sql_profiles, sql_profile_id, "sql")
        try:
            with self._connect(profile) as connection:
                rows = connection.execute(
                    "SELECT name FROM sys.databases "
                    "WHERE database_id > 4 AND state_desc = 'ONLINE' ORDER BY name"
                ).fetchall()
                sizes = self._data_file_bytes(connection)
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError("DATABASE_LIST_FAILED", "No fue posible listar las bases de datos") from exc
        names = [str(row[0]) for row in rows]
        result: dict[str, Any] = {"sqlProfileId": sql_profile_id, "databases": names}
        # El cuerpo del agente está limitado a 256 KB; con catálogos enormes solo van los nombres.
        if len(names) <= 2000:
            result["databaseDetails"] = [{"name": name, "sizeBytes": sizes.get(name)} for name in names]
        return result

    @staticmethod
    def _data_file_bytes(connection: Any) -> dict[str, int]:
        """Tamaño de los archivos de datos (sin el log) de cada base; vacío si no hay permiso."""
        try:
            rows = connection.execute(
                "SELECT DB_NAME(database_id), SUM(CAST(size AS bigint)) * 8192 "
                "FROM sys.master_files WHERE type <> 1 AND database_id > 4 GROUP BY database_id"
            ).fetchall()
            return {str(row[0]): int(row[1]) for row in rows if row[0] is not None and row[1]}
        except Exception as exc:  # noqa: BLE001 - la lista de bases sigue siendo útil
            _LOGGER.warning("No se pudo leer el tamaño de las bases: %s", type(exc).__name__)
            return {}

    def run_batch(
        self,
        payload: dict[str, Any],
        *,
        progress: ProgressCallback | None = None,
        allow_local_direct_path: bool = False,
    ) -> dict[str, Any]:
        sql_profile_id = str(payload["sqlProfileId"])
        profile = _profile(self.sql_profiles, sql_profile_id, "sql")
        databases = list(dict.fromkeys(_safe_database_name(str(item)) for item in payload["databaseNames"]))
        if not databases:
            raise BackupError("DATABASE_REQUIRED", "Seleccione al menos una base de datos")
        if len(databases) > 100:
            raise BackupError("TOO_MANY_DATABASES", "Seleccione un maximo de 100 bases de datos")
        backup_type = str(payload.get("backupType") or "full")
        if backup_type not in {"full", "differential", "log"}:
            raise BackupError("BACKUP_TYPE_INVALID", "El tipo de backup no es valido")

        destination_profile_id = str(payload.get("destinationProfileId") or "").strip()
        delivery_mode = str(payload.get("deliveryMode") or "archive").lower()
        if delivery_mode == "direct":
            if not destination_profile_id:
                raise BackupError(
                    "DIRECT_DESTINATION_REQUIRED",
                    "Seleccione un destino SMB directo",
                )
            destination = _profile(
                self.destination_profiles, destination_profile_id, "destination"
            )
            if str(destination.get("type") or "").lower() != "smb_direct":
                raise BackupError(
                    "DIRECT_DESTINATION_INVALID",
                    "El destino seleccionado no admite respaldo directo",
                )
            return self._run_direct_batch(
                payload,
                profile=profile,
                destination=destination,
                databases=databases,
                backup_type=backup_type,
                progress=progress,
                allow_local_path=allow_local_direct_path,
            )

        return self._run_sequential_batch(
            payload,
            profile=profile,
            destination=(
                _profile(self.destination_profiles, destination_profile_id, "destination")
                if destination_profile_id
                else None
            ),
            databases=databases,
            backup_type=backup_type,
            progress=progress,
        )

    def _open_target(self, destination: dict[str, Any]):
        return open_target(destination)

    def _load_sizes(self, root: Path) -> dict[str, int]:
        try:
            data = json.loads((root / _SIZE_HISTORY).read_text(encoding="utf-8"))
            return {str(key): int(value) for key, value in data.items()}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def _save_size(self, root: Path, key: str, size: int) -> None:
        sizes = self._load_sizes(root)
        sizes[key] = size
        temporary = root / f"{_SIZE_HISTORY}.tmp"
        try:
            temporary.write_text(json.dumps(sizes, sort_keys=True), encoding="utf-8")
            os.replace(temporary, root / _SIZE_HISTORY)
        except OSError:
            return

    def _space(self, root: Path, payload: dict[str, Any]) -> tuple[int, int]:
        thresholds = payload.get("storageThresholds") or {}
        reserve = int(thresholds.get("criticalFreeBytes") or 10 * 1024**3)
        return int(self.disk_usage(root).free), reserve

    def _require_free_space(self, root: Path, needed: int, payload: dict[str, Any], database: str) -> None:
        free, reserve = self._space(root, payload)
        if free - needed < reserve:
            raise BackupError(
                "BACKUP_SPACE_INSUFFICIENT",
                f"Espacio insuficiente para respaldar {database} "
                f"(libre={free}, necesario={needed}, reserva={reserve}, volumen={root.anchor or root})",
            )

    def _estimate_bytes(
        self, connection: Any, database: str, backup_type: str, sizes: dict[str, int]
    ) -> int:
        allocated = int(self._allocated_database_bytes(connection, [database]).get(database, 0))
        previous = int(sizes.get(f"{backup_type}:{database}", 0))
        if previous and allocated:
            # Tamaño real del último .bak (ya comprimido) más 50 % de margen por crecimiento.
            return min(allocated, previous * 3 // 2)
        estimate = allocated or previous or int(self.size_history.get(database, 0))
        if estimate <= 0:
            raise BackupError(
                "BACKUP_SPACE_ESTIMATE_FAILED",
                f"No fue posible calcular de forma segura el espacio requerido para: {database}",
            )
        return estimate

    def _delete_source(self, source: Path) -> bool:
        for wait in (0, 1, 3):
            if wait:
                self._sleep(wait)
            try:
                source.unlink(missing_ok=True)
                return True
            except OSError:
                continue
        # Bloqueado: queda marcado y se borra al iniciar el siguiente respaldo.
        marker = source.parent / _CLEANUP_MARKER
        try:
            with self._marker_lock:
                names = json.loads(marker.read_text(encoding="utf-8")).get("files", []) if marker.exists() else []
                marker.write_text(json.dumps({"files": sorted({*names, source.name})}), encoding="utf-8")
        except (OSError, ValueError):
            _LOGGER.warning("No se pudo marcar para borrado %s", source.name)
        return False

    @staticmethod
    def _remove_empty_work(work_dir: Path) -> None:
        for folder in (work_dir, work_dir.parent, work_dir.parent.parent):
            try:
                folder.rmdir()
            except OSError:
                return

    def _deliver(
        self,
        source: Path,
        *,
        destination: dict[str, Any] | None,
        local_root: Path,
        database: str,
        date_text: str,
        time_text: str,
        backup_type: str,
        source_sha256: str,
        manifest: dict[str, Any],
        on_percent: Callable[[int], None],
    ) -> dict[str, Any]:
        type_folder = _transfer_type_folder(backup_type)
        parts = ([self.server_name] if destination else []) + [date_text]
        if type_folder:
            parts.append(type_folder)
        for attempt in range(1, _DELIVERY_ATTEMPTS + 1):
            target = None
            try:
                target = self._open_target(destination) if destination else FolderTarget(local_root, "local")
                return stream_zip(
                    target,
                    folder=target.path(*parts),
                    zip_name=archive_name(database, date_text, time_text, backup_type),
                    source=source,
                    source_sha256=source_sha256,
                    manifest=manifest,
                    progress=Throttle(on_percent),
                )
            except DeliveryError as exc:
                if exc.code != "TRANSFER_VERIFY_FAILED" or attempt == _DELIVERY_ATTEMPTS:
                    raise BackupError(exc.code, str(exc)) from exc
            except Exception as exc:  # noqa: BLE001 - red, SFTP o disco del destino
                if attempt == _DELIVERY_ATTEMPTS:
                    detail = _diagnostic_error_message(exc) or type(exc).__name__
                    raise BackupError(
                        "DELIVERY_FAILED", f"No se pudo entregar {database} en el destino: {detail}"
                    ) from exc
            finally:
                if target is not None:
                    try:
                        target.close()
                    except Exception:  # noqa: BLE001
                        pass
            self._sleep(10 * attempt)
        raise AssertionError("inalcanzable")

    def _run_sequential_batch(
        self,
        payload: dict[str, Any],
        *,
        profile: dict[str, Any],
        destination: dict[str, Any] | None,
        databases: list[str],
        backup_type: str,
        progress: ProgressCallback | None,
    ) -> dict[str, Any]:
        """Respalda y entrega base por base, adelantando como máximo una.

        Mientras se envía una base se crea el ``.bak`` de la siguiente, solo si cabe
        dejando la reserva; si no cabe, espera a que la anterior se envíe y se borre.
        Nunca hay más de dos ``.bak`` en proceso. El ZIP se crea en el destino y el
        ``.bak`` se borra únicamente cuando el ZIP quedó verificado; si la entrega
        falla se conserva para reintentar y se continúa con las demás.
        """
        root = Path(str(profile.get("backupRoot") or "D:\\"))
        if not root.is_absolute():
            raise BackupError("BACKUP_ROOT_INVALID", "La raiz de backup debe ser absoluta")
        started = self.now()
        date_text = started.strftime("%Y-%m-%d")
        time_text = started.strftime("%H%M%S")
        run_id = str(payload.get("runId") or started.strftime("%Y%m%d%H%M%S"))
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", run_id):
            raise BackupError("RUN_ID_INVALID", "El identificador de ejecucion no es valido")
        self._resume_pending_cleanups(root)
        work_dir = root / date_text / ".work" / run_id
        try:
            work_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise BackupError(
                "BACKUP_WORK_DIRECTORY_FAILED", "No fue posible crear el espacio temporal del backup"
            ) from exc

        origin = dict(payload.get("origin") or {})
        sizes = self._load_sizes(root)
        delivered: dict[str, dict[str, Any]] = {}
        failed: dict[str, dict[str, Any]] = {}
        errors: dict[str, BackupError] = {}
        # Dos hilos informan al panel: el que crea los .bak y el que los envía.
        lock = threading.RLock()

        def report(phase: str, database: str | None = None, details: dict | None = None) -> None:
            with lock:
                value: dict[str, Any] = {
                    "phase": phase,
                    "processedUnits": len(delivered) + len(failed),
                    "totalUnits": len(databases),
                    "foundCount": len(delivered),
                }
                if database:
                    value["database"] = database
                if details:
                    value["details"] = details
                _notify(progress, value)

        def fail(database: str, exc: Exception, source: Path, detail: dict[str, Any] | None) -> None:
            if isinstance(exc, BackupError):
                error = exc
            else:
                text = _diagnostic_error_message(exc)
                error = BackupError(
                    "BACKUP_DATABASE_FAILED",
                    f"SQL Server no pudo completar el backup de {database}" + (f": {text}" if text else ""),
                )
            failure: dict[str, Any] = {
                "databaseName": database,
                "code": error.code,
                "message": str(error)[:700],
                "stage": "delivery" if detail else "backup",
            }
            if detail:
                failure.update(detail, sourcePath=str(source))
            else:
                # Un .bak a medias o sin validar no sirve y ocupa espacio.
                self._delete_source(source)
            with lock:
                failed[database] = failure
                errors[database] = error
                report("database_failed", database, failure)

        def create(connection: Any, database: str, source: Path) -> dict[str, Any]:
            started_at = time.monotonic()
            marks = {"validating_bak": started_at}

            def on_phase(current: str) -> None:
                marks[current] = time.monotonic()
                report(current, database)

            report("creating_bak", database)
            method = self._backup_database(
                connection, database, backup_type, source, compression=True, phase=on_phase
            )
            if not _wait_for_backup_file(source):
                raise BackupError("BACKUP_FILE_MISSING", f"SQL Server no dejo un archivo valido para {database}")
            validated = time.monotonic()
            digest = _sha256(source)
            hashed = time.monotonic()
            detail = {
                "databaseName": database,
                "fileName": source.name,
                "fileSizeBytes": source.stat().st_size,
                "fileSha256": digest,
                "verified": True,
                "verificationMethod": method,
                "timings": {
                    "backup": round(marks["validating_bak"] - started_at, 1),
                    "validate": round(validated - marks["validating_bak"], 1),
                    "hash": round(hashed - validated, 1),
                },
            }
            self._save_size(root, f"{backup_type}:{database}", detail["fileSizeBytes"])
            report("backup_ready", database, detail)
            return detail

        def deliver(database: str, source: Path, detail: dict[str, Any], ready_at: float) -> None:
            timings = detail["timings"]
            timings["wait"] = round(time.monotonic() - ready_at, 1)
            try:
                if destination is None:
                    # Destino en el mismo servidor: aquí sí convive el ZIP con este .bak.
                    self._require_free_space(root, detail["fileSizeBytes"], payload, database)
                report("transferring", database, {"percent": 0})
                transfer = self._deliver(
                    source,
                    destination=destination,
                    local_root=root,
                    database=database,
                    date_text=date_text,
                    time_text=time_text,
                    backup_type=backup_type,
                    source_sha256=detail["fileSha256"],
                    manifest={
                        "version": 2,
                        "runId": run_id,
                        "createdAt": self.now().isoformat(),
                        "backupType": backup_type,
                        "server": self.server_name,
                        "origin": origin,
                        "databases": [detail],
                    },
                    on_percent=lambda percent: report("transferring", database, {"percent": percent}),
                )
                timings["send"] = transfer.pop("sendSeconds", 0)
                timings["verify"] = transfer.pop("verifySeconds", 0)
                timings["total"] = round(sum(timings.values()), 1)
                released = self._delete_source(source)
            except Exception as exc:  # noqa: BLE001 - el fallo de una base no detiene a las demás
                fail(database, exc, source, detail)
                return
            with lock:
                delivered[database] = {**detail, "transfer": transfer, "sourceReleased": released}
                report("delivered", database, delivered[database])

        batch_started = time.monotonic()
        sender = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dataexpress-delivery")
        sending: Future | None = None
        sending_bytes = 0
        try:
            for database in databases:
                source = work_dir / backup_member_name(database, date_text, backup_type)
                try:
                    with self._connect(profile) as connection:
                        needed = self._estimate_bytes(connection, database, backup_type, sizes)
                        if sending is not None and not sending.done():
                            # Con destino local, el ZIP que se está escribiendo también ocupará este disco.
                            pending = sending_bytes if destination is None else 0
                            free, reserve = self._space(root, payload)
                            if free - needed - pending < reserve:
                                sending.result()
                        self._require_free_space(root, needed, payload, database)
                        detail = create(connection, database, source)
                except Exception as exc:  # noqa: BLE001
                    fail(database, exc, source, None)
                    continue
                ready_at = time.monotonic()
                if sending is not None:
                    sending.result()  # como máximo una base enviándose y otra lista
                sending = sender.submit(deliver, database, source, detail, ready_at)
                sending_bytes = detail["fileSizeBytes"]
        finally:
            sender.shutdown(wait=True)

        results = [delivered[name] for name in databases if name in delivered]
        failures = [failed[name] for name in databases if name in failed]
        first_error = next((errors[name] for name in databases if name in errors), None)

        self._remove_empty_work(work_dir)
        if first_error is not None and not results and all(item["stage"] == "backup" for item in failures):
            raise first_error
        report("completed")
        transfers = [item["transfer"] for item in results]
        return {
            "runId": run_id,
            "sqlProfileId": str(payload["sqlProfileId"]),
            "backupType": backup_type,
            "deliveryMode": "sequential",
            "server": self.server_name,
            "databases": results,
            "failures": failures,
            "zipSizeBytes": sum(item["sizeBytes"] for item in transfers),
            "elapsedSeconds": round(time.monotonic() - batch_started, 1),
            "transfer": {
                "type": str(destination.get("type")) if destination else "local",
                "verified": not failures,
            },
            "origin": origin,
        }

    def _run_direct_batch(
        self,
        payload: dict[str, Any],
        *,
        profile: dict[str, Any],
        destination: dict[str, Any],
        databases: list[str],
        backup_type: str,
        progress: ProgressCallback | None,
        allow_local_path: bool = False,
    ) -> dict[str, Any]:
        root_text = str(destination.get("path") or "").strip()
        if not allow_local_path and not root_text.startswith(("\\\\", "//")):
            raise BackupError(
                "SMB_PATH_INVALID", "El respaldo directo requiere una ruta UNC"
            )
        root = Path(root_text)
        run_id = str(payload.get("runId") or self.now().strftime("%Y%m%d%H%M%S"))
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", run_id):
            raise BackupError("RUN_ID_INVALID", "El identificador de ejecucion no es valido")
        date_text = self.now().strftime("%Y-%m-%d")
        dated_dir = root / self.server_name / date_text
        if progress:
            progress(
                {
                    "phase": "checking_destination",
                    "processedUnits": 0,
                    "totalUnits": len(databases),
                    "foundCount": 0,
                }
            )
        try:
            dated_dir.mkdir(parents=True, exist_ok=True)
            usage = self.disk_usage(root)
        except OSError as exc:
            raise BackupError(
                "DIRECT_DESTINATION_UNAVAILABLE",
                "No fue posible acceder al destino SMB directo",
            ) from exc
        try:
            with self._connect(profile) as connection:
                preflight = self._preflight_space(
                    connection,
                    databases,
                    root,
                    payload,
                    work_multiplier=1,
                )
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError(
                "BACKUP_SPACE_CHECK_FAILED",
                "No fue posible estimar el espacio requerido en el destino",
            ) from exc

        database_results: list[dict[str, Any]] = []
        with self._connect(profile) as connection:
            for index, database in enumerate(databases, start=1):
                final_path = dated_dir / backup_member_name(
                    database, date_text, backup_type
                )
                if final_path.exists():
                    raise BackupError(
                        "DIRECT_BACKUP_CONFLICT",
                        f"Ya existe un respaldo validado para {database} en {date_text}",
                    )
                partial_path = dated_dir / (
                    f".{final_path.stem}.{run_id}.partial{final_path.suffix}"
                )
                if partial_path.exists():
                    raise BackupError(
                        "DIRECT_BACKUP_PARTIAL_CONFLICT",
                        f"Existe un respaldo incompleto pendiente para {database}",
                    )
                if progress:
                    progress(
                        {
                            "phase": "creating_bak",
                            "processedUnits": index - 1,
                            "totalUnits": len(databases),
                            "foundCount": len(database_results),
                            "database": database,
                        }
                    )
                try:
                    verification_method = self._backup_database(
                        connection,
                        database,
                        backup_type,
                        partial_path,
                        compression=True,
                        phase=(
                            lambda current_phase, database=database, index=index: progress(
                                {
                                    "phase": current_phase,
                                    "processedUnits": index - 1,
                                    "totalUnits": len(databases),
                                    "foundCount": len(database_results),
                                    "database": database,
                                }
                            )
                            if progress
                            else None
                        ),
                    )
                    if not _wait_for_backup_file(partial_path):
                        raise BackupError(
                            "BACKUP_FILE_MISSING",
                            f"SQL Server no dejo un archivo valido para {database}",
                        )
                    size_bytes = partial_path.stat().st_size
                    digest = _sha256(partial_path)
                    if final_path.exists():
                        raise BackupError(
                            "DIRECT_BACKUP_CONFLICT",
                            f"Ya existe un respaldo validado para {database} en {date_text}",
                        )
                    os.rename(partial_path, final_path)
                except BackupError:
                    raise
                except OSError as exc:
                    raise BackupError(
                        "DIRECT_BACKUP_FINALIZE_FAILED",
                        f"No fue posible publicar el respaldo de {database}",
                    ) from exc
                detail = {
                    "databaseName": database,
                    "fileName": final_path.name,
                    "filePath": str(final_path),
                    "fileSizeBytes": size_bytes,
                    "fileSha256": digest,
                    "verified": True,
                    "verificationMethod": verification_method,
                    "deliveryMode": "direct",
                }
                database_results.append(detail)
                if progress:
                    progress(
                        {
                            "phase": "backup_ready",
                            "processedUnits": index,
                            "totalUnits": len(databases),
                            "foundCount": len(database_results),
                            "database": database,
                            "details": detail,
                        }
                    )

        remaining = int(self.disk_usage(root).free)
        result = {
            "runId": run_id,
            "sqlProfileId": str(payload["sqlProfileId"]),
            "backupType": backup_type,
            "deliveryMode": "direct",
            "folder": str(dated_dir),
            "databases": database_results,
            "transfer": {
                "type": "smb_direct",
                "path": str(dated_dir),
                "verified": True,
            },
            "localSourceCleanup": {"scheduled": False, "status": "not_required"},
            "storagePreflight": {**preflight, "freeBytesAfter": remaining},
            "origin": dict(payload.get("origin") or {}),
        }
        if progress:
            progress(
                {
                    "phase": "completed",
                    "processedUnits": len(databases),
                    "totalUnits": len(databases),
                    "foundCount": len(database_results),
                }
            )
        return result

    def retry_delivery(
        self,
        payload: dict[str, Any],
        *,
        progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        run_id = str(payload.get("runId") or "")
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", run_id):
            raise BackupError("RUN_ID_INVALID", "El identificador de ejecución no es válido")
        destination_profile_id = str(payload.get("destinationProfileId") or "")
        destination = _profile(self.destination_profiles, destination_profile_id, "destination")
        zip_path = Path(str(payload.get("zipPath") or ""))
        expected_sha256 = str(payload.get("zipSha256") or "")
        sql_profile = _profile(self.sql_profiles, str(payload.get("sqlProfileId") or ""), "sql")
        configured_root = Path(str(sql_profile.get("backupRoot") or "D:\\"))
        try:
            zip_path.resolve(strict=True).relative_to(configured_root.resolve(strict=True))
        except (OSError, ValueError, RuntimeError) as exc:
            raise BackupError("DELIVERY_SOURCE_INVALID", "El ZIP no pertenece a la raíz de backup") from exc
        if not zip_path.is_file() or not expected_sha256 or _sha256(zip_path) != expected_sha256:
            raise BackupError("DELIVERY_SOURCE_CHANGED", "El ZIP local cambió o ya no está disponible")
        if zip_path.suffix.lower() in {".bak", ".trn"}:
            return self._retry_source(
                zip_path, expected_sha256, payload, destination, configured_root, run_id, progress
            )
        try:
            with zipfile.ZipFile(zip_path, "r") as archive:
                if archive.testzip() is not None:
                    raise BackupError("ZIP_INTEGRITY_FAILED", "El ZIP no superó la validación")
                member_names = [Path(item.filename).name for item in archive.infolist() if not item.is_dir()]
        except zipfile.BadZipFile as exc:
            raise BackupError("ZIP_INTEGRITY_FAILED", "El ZIP no superó la validación") from exc
        if progress:
            progress({"phase": "transferring", "processedUnits": 0, "totalUnits": 1, "foundCount": 0})
        date_text, type_folder = _delivery_location(zip_path)
        transfer = self._transfer(zip_path, destination, date_text, type_folder)
        dated_dir = zip_path.parent.parent if type_folder else zip_path.parent
        work_dir = dated_dir / ".work" / run_id
        files = [work_dir / name for name in member_names if Path(name).name == name]
        cleanup = self._schedule_cleanup(files, work_dir) if files else {"scheduled": False, "status": "no_sources"}
        return {
            "runId": run_id,
            "zipPath": str(zip_path),
            "zipSizeBytes": zip_path.stat().st_size,
            "zipSha256": expected_sha256,
            "transfer": transfer,
            "localSourceCleanup": cleanup,
        }

    def _retry_source(
        self,
        source: Path,
        source_sha256: str,
        payload: dict[str, Any],
        destination: dict[str, Any],
        root: Path,
        run_id: str,
        progress: ProgressCallback | None,
    ) -> dict[str, Any]:
        database = _safe_database_name(str(payload.get("databaseName") or ""))
        backup_type = str(payload.get("backupType") or "")
        date_text = source.parent.parent.parent.name
        if (
            source.parent.name != run_id
            or source.parent.parent.name != ".work"
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_text)
            or source.name != backup_member_name(database, date_text, backup_type)
        ):
            raise BackupError("DELIVERY_SOURCE_INVALID", "El .bak no corresponde a este respaldo")

        def report(percent: int) -> None:
            _notify(
                progress,
                {
                    "phase": "transferring",
                    "processedUnits": 0,
                    "totalUnits": 1,
                    "foundCount": 0,
                    "database": database,
                    "details": {"percent": percent},
                },
            )

        report(0)
        detail = {
            "databaseName": database,
            "fileName": source.name,
            "fileSizeBytes": source.stat().st_size,
            "fileSha256": source_sha256,
            "verified": True,
            "verificationMethod": "restore_verifyonly",
        }
        transfer = self._deliver(
            source,
            destination=destination,
            local_root=root,
            database=database,
            date_text=date_text,
            time_text=datetime.fromtimestamp(source.stat().st_mtime).strftime("%H%M%S"),
            backup_type=backup_type,
            source_sha256=source_sha256,
            manifest={
                "version": 2,
                "runId": run_id,
                "createdAt": self.now().isoformat(),
                "backupType": backup_type,
                "server": self.server_name,
                "origin": dict(payload.get("origin") or {}),
                "databases": [detail],
            },
            on_percent=report,
        )
        detail["timings"] = {
            "send": transfer.pop("sendSeconds", 0),
            "verify": transfer.pop("verifySeconds", 0),
        }
        released = self._delete_source(source)
        self._remove_empty_work(source.parent)
        return {
            "runId": run_id,
            "deliveryMode": "sequential",
            "databases": [{**detail, "transfer": transfer, "sourceReleased": released}],
            "failures": [],
            "transfer": transfer,
        }

    def _schedule_cleanup(self, files: list[Path], work_dir: Path) -> dict[str, Any]:
        if self._cleanup_submit is not None:
            return self._cleanup_submit(files, work_dir)
        marker = work_dir / _CLEANUP_MARKER
        try:
            temporary = marker.with_suffix(marker.suffix + ".tmp")
            temporary.write_text(
                json.dumps({"files": [path.name for path in files]}, sort_keys=True),
                encoding="utf-8",
            )
            os.replace(temporary, marker)
            self._start_cleanup_thread(marker, files, work_dir)
            return {
                "scheduled": True,
                "status": "background",
                "attemptedFiles": len(files),
            }
        except OSError:
            return {
                "scheduled": False,
                "status": "retained",
                "attemptedFiles": len(files),
                "retainedFiles": [str(path) for path in files],
            }

    @staticmethod
    def _start_cleanup_thread(marker: Path, files: list[Path], work_dir: Path) -> None:
        def cleanup() -> None:
            result = _remove_work_files(files, work_dir)
            if not result["complete"]:
                return
            try:
                marker.unlink(missing_ok=True)
                work_dir.rmdir()
                work_dir.parent.rmdir()
            except OSError:
                pass

        threading.Thread(
            target=cleanup,
            name=f"dataexpress-cleanup-{work_dir.name}",
            daemon=True,
        ).start()

    def _resume_pending_cleanups(self, configured_root: Path) -> None:
        """Retry only work directories explicitly marked after a successful ZIP/transfer."""
        try:
            markers = list(configured_root.glob(f"*/.work/*/{_CLEANUP_MARKER}"))[:100]
        except OSError:
            return
        for marker in markers:
            try:
                document = json.loads(marker.read_text(encoding="utf-8"))
                names = [str(item) for item in document.get("files", [])]
                if not names or any(Path(name).name != name for name in names):
                    continue
                work_dir = marker.parent
                files = [work_dir / name for name in names]
                self._start_cleanup_thread(marker, files, work_dir)
            except (OSError, TypeError, ValueError, json.JSONDecodeError):
                continue

    def _backup_database(
        self,
        connection: Any,
        database: str,
        backup_type: str,
        file_path: Path,
        *,
        compression: bool = False,
        phase: Callable[[str], None] | None = None,
    ) -> str:
        verb = "BACKUP LOG" if backup_type == "log" else "BACKUP DATABASE"
        differential = "DIFFERENTIAL, " if backup_type == "differential" else ""
        quoted_database = database.replace("]", "]]" )
        disk_path = _sql_unicode_literal(str(file_path))
        compression_option = "COMPRESSION, " if compression else ""
        sql = (
            f"{verb} [{quoted_database}] TO DISK = {disk_path} WITH "
            f"{differential}{compression_option}FORMAT, INIT, CHECKSUM, STATS = 10"
        )
        # SQL Server Express does not support backup compression.  Using the
        # portable statement directly also avoids a failed first attempt on
        # editions where compression is disabled by policy.
        try:
            cursor = connection.execute(sql)
        except Exception as exc:
            detail = _diagnostic_error_message(exc).lower()
            unsupported = compression and "compression" in detail and any(
                marker in detail
                for marker in ("not support", "not available", "no se admite", "no es compatible")
            )
            if not unsupported:
                raise
            file_path.unlink(missing_ok=True)
            sql = (
                f"{verb} [{quoted_database}] TO DISK = {disk_path} WITH "
                f"{differential}FORMAT, INIT, CHECKSUM, STATS = 10"
            )
            cursor = connection.execute(sql)
        _consume_sql_results(cursor)
        if phase:
            phase("validating_bak")
        try:
            cursor = connection.execute(f"RESTORE VERIFYONLY FROM DISK = {disk_path} WITH CHECKSUM")
            _consume_sql_results(cursor)
        except Exception as exc:
            detail = _diagnostic_error_message(exc)
            message = "SQL Server no pudo validar el archivo .bak"
            if detail:
                message = f"{message}: {detail}"
            raise BackupError("BACKUP_VALIDATION_FAILED", message) from exc
        return "restore_verifyonly"

    def _transfer(
        self,
        zip_path: Path,
        destination: dict[str, Any],
        date_text: str,
        type_folder: str | None,
    ) -> dict[str, Any]:
        """Envía un ZIP creado por una versión anterior sin reemplazar otro existente."""
        try:
            target = self._open_target(destination)
            try:
                parts = [self.server_name, date_text] + ([type_folder] if type_folder else [])
                return copy_file(target, folder=target.path(*parts), source=zip_path)
            finally:
                target.close()
        except DeliveryError as exc:
            raise BackupError(exc.code, str(exc)) from exc

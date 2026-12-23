from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import re
import shutil
import stat as stat_module
import time
import uuid
from bisect import bisect_right
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .property_discovery import discover_properties, is_system_drive_root, resolve_known_properties
from .explorer import _REPARSE_POINT, _is_reparse_point, _safe_directory, _safe_target_name


ProgressCallback = Callable[[dict[str, Any]], None]
_SAFE_CONTAINER = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_PROTECTED_EXTENSIONS = {
    ".bak",
    ".trn",
    ".zip",
    ".rar",
    ".7z",
    ".exe",
    ".dll",
    ".key",
    ".pem",
    ".pfx",
    ".config",
}


logger = logging.getLogger("data_express_agent")


class _Reporter:
    """Avisa al panel como mucho cada 2 s; si no responde, la limpieza continúa."""

    def __init__(self, send: ProgressCallback | None, seconds: float = 2.0):
        self.send = send
        self.seconds = seconds
        self.last = float("-inf")

    def __call__(self, value: dict[str, Any], *, force: bool = False) -> None:
        now = time.monotonic()
        if self.send is None or (not force and now - self.last < self.seconds):
            return
        self.last = now
        try:
            self.send(value)
        except Exception as exc:  # noqa: BLE001
            logger.warning("No se pudo informar el avance de la limpieza: %s", type(exc).__name__)


class CleanupError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _safe_container(value: str) -> str:
    name = value.strip()
    if not _SAFE_CONTAINER.fullmatch(name) or name in {".", ".."}:
        raise CleanupError("CONTAINER_INVALID", "La carpeta contenedora no es valida")
    return name


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=True))
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def _regular_file(path: Path) -> os.stat_result | None:
    try:
        value = path.lstat()
    except OSError:
        return None
    return value if stat_module.S_ISREG(value.st_mode) else None


class _FolderGuard:
    """Comprueba que la carpeta siga dentro de la raíz; repite la consulta cada segundo."""

    def __init__(self, root: Path, seconds: float = 1.0):
        self.root = root
        self.seconds = seconds
        self.folder: Path | None = None
        self.allowed = False
        self.checked = 0.0

    def allows(self, folder: Path) -> bool:
        now = time.monotonic()
        if folder != self.folder or now - self.checked >= self.seconds:
            self.folder, self.checked = folder, now
            self.allowed = _inside(folder, self.root)
        return self.allowed


_BACKGROUND_BEGIN = 0x00010000
_BACKGROUND_END = 0x00020000


@contextmanager
def background_priority() -> Iterator[None]:
    """Baja la prioridad de disco y CPU solo de este hilo; el heartbeat sigue normal."""
    active = False
    try:
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentThread.restype = ctypes.c_void_p
        kernel32.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
        active = bool(kernel32.SetThreadPriority(kernel32.GetCurrentThread(), _BACKGROUND_BEGIN))
    except (AttributeError, OSError):
        pass
    try:
        yield
    finally:
        if active:
            kernel32.SetThreadPriority(kernel32.GetCurrentThread(), _BACKGROUND_END)


class StructuralCleanupExecutor:
    def __init__(
        self,
        data_dir: Path,
        *,
        now: Callable[[], datetime] | None = None,
        simulation_ttl_minutes: int = 30,
        max_candidates: int = 200_000,
    ):
        self.data_dir = data_dir
        self.simulations_dir = data_dir / "simulations"
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.simulation_ttl_minutes = simulation_ttl_minutes
        self.max_candidates = max_candidates

    def simulate(
        self,
        payload: dict[str, Any],
        *,
        progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        root = _safe_directory(str(payload["root"]))
        if is_system_drive_root(root):
            raise CleanupError("ROOT_TOO_BROAD", "No se permite limpiar la unidad del sistema")
        container = _safe_container(str(payload.get("containerFolder") or "Core"))
        target_folders = [_safe_target_name(str(item)) for item in payload.get("targetFolders", [])]
        target_files = [_safe_target_name(str(item)) for item in payload.get("targetFiles", [])]
        if not target_folders and not target_files:
            raise CleanupError("CLEANUP_TARGET_REQUIRED", "Defina al menos un objetivo de limpieza")
        max_properties = max(0, int(payload.get("maxProperties") or 0))
        max_files = max(0, int(payload.get("maxFiles") or 0))
        max_bytes = max(0, int(payload.get("maxBytes") or 0))
        min_age_days = float(payload.get("minAgeDays") or 0)
        if not 0 <= min_age_days <= 36500:
            raise CleanupError("MIN_AGE_INVALID", "Los dias a conservar no son validos")
        # La firma usa siempre los cinco objetivos, aunque solo se limpien algunos.
        signature = {
            "target_folders": [str(item) for item in payload.get("signatureFolders") or target_folders],
            "target_files": [str(item) for item in payload.get("signatureFiles") or target_files],
        }
        report = _Reporter(progress)
        missing: list[str] = []
        truncated = False
        scanned = 0
        if payload.get("properties") is not None:
            properties, missing = resolve_known_properties(
                root, [str(item) for item in payload["properties"]], container=container, **signature
            )
        else:
            discovery = discover_properties(
                root,
                container=container,
                exclude=[str(item) for item in payload.get("excludeFolders", [])],
                progress=lambda done, total: report(
                    {"phase": "discovering_properties", "processedUnits": done, "totalUnits": total, "foundCount": 0}
                ),
                **signature,
            )
            properties = discovery.properties
            truncated = discovery.truncated
            scanned = discovery.scanned_folders
        if max_properties:
            properties = properties[:max_properties]
        rule = {
            "containerFolder": container,
            "targetFolders": target_folders,
            "targetFiles": target_files,
            "properties": [item.relative for item in properties],
            # Fecha de corte fija: lo confirmado no cambia aunque la limpieza dure horas.
            "cutoffNs": int((self.now().timestamp() - min_age_days * 86400) * 1e9) if min_age_days else None,
        }
        candidates, protected, starts, recent = self._scan(root, rule, set(), report)

        safety_limit = len(candidates) >= self.max_candidates
        limited = False
        if max_files and len(candidates) > max_files:
            candidates = candidates[:max_files]
            limited = True
        if max_bytes:
            selected: list[dict[str, Any]] = []
            selected_bytes = 0
            for item in candidates:
                item_bytes = int(item["sizeBytes"])
                if selected and selected_bytes + item_bytes > max_bytes:
                    limited = True
                    break
                selected.append(item)
                selected_bytes += item_bytes
            if len(selected) < len(candidates):
                limited = True
            candidates = selected

        simulation_id = str(uuid.uuid4())
        created_at = self.now()
        expires_at = created_at + timedelta(minutes=self.simulation_ttl_minutes)
        manifest = {
            "version": 1,
            "simulationId": simulation_id,
            "createdAt": created_at.isoformat(),
            "expiresAt": expires_at.isoformat(),
            "root": str(root),
            "containerFolder": container,
            "targetFolders": target_folders,
            "targetFiles": target_files,
            "rule": rule,
            "batchLimited": safety_limit or limited,
            "candidates": candidates,
        }
        manifest_hash = hashlib.sha256(_canonical(manifest)).hexdigest()
        document = {"manifest": manifest, "manifestHash": manifest_hash}
        self.simulations_dir.mkdir(parents=True, exist_ok=True)
        self._purge_old_simulations()
        path = self.simulations_dir / f"{simulation_id}.json"
        temporary = path.with_suffix(".json.tmp")
        temporary.write_bytes(_canonical(document))
        os.replace(temporary, path)
        # Desglose final por propiedad, ya aplicado el corte del lote.
        by_property: dict[str, int] = {}
        bytes_by_property: dict[str, int] = {}
        for position, entry in enumerate(candidates):
            owner = self._owner(starts, position)
            by_property[owner] = by_property.get(owner, 0) + 1
            bytes_by_property[owner] = bytes_by_property.get(owner, 0) + int(entry["sizeBytes"])
        property_summary = sorted(
            (
                {"path": name, "files": count, "bytes": bytes_by_property.get(name, 0)}
                for name, count in by_property.items()
            ),
            key=lambda value: (-value["bytes"], value["path"].casefold()),
        )
        return {
            "simulationId": simulation_id,
            "manifestHash": manifest_hash,
            "expiresAt": expires_at.isoformat(),
            "root": str(root),
            "propertiesProcessed": len(properties),
            "propertiesAffected": len(by_property),
            "propertySummary": property_summary[:300],  # el cuerpo del agente está limitado a 256 KB
            "propertiesDiscovered": len(properties),
            "propertiesClean": len(properties) - len(by_property),
            "missingProperties": missing[:50],
            "missingCount": len(missing),
            "recentCount": recent,
            "minAgeDays": min_age_days,
            "discoveryTruncated": truncated,
            "scannedFolders": scanned,
            "batchLimited": safety_limit or limited,
            "safetyLimit": self.max_candidates,
            "eligibleCount": len(candidates),
            "bytesEligible": sum(int(item["sizeBytes"]) for item in candidates),
            "protectedCount": len(protected),
            "samples": candidates[:100],
            "protected": protected[:100],
            "truncated": safety_limit or limited or truncated,
        }

    def execute_direct(
        self,
        payload: dict[str, Any],
        *,
        progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Borra los archivos de una simulación válida que no hayan cambiado.

        Con ``continueBatches`` sigue por lotes hasta terminar, usando la misma regla
        confirmada: mismas propiedades, carpetas y fecha de corte.
        """
        manifest = self._load_manifest(str(payload["simulationId"]), str(payload["manifestHash"]))
        root = _safe_directory(str(manifest["root"]))
        rule = manifest.get("rule")
        report = _Reporter(progress)
        candidates = list(manifest["candidates"])
        more = bool(manifest.get("batchLimited"))
        keep_going = bool(payload.get("continueBatches")) and rule is not None
        stats: dict[str, dict[str, int]] = {}
        failed: set[str] = set()
        errors: list[dict[str, str]] = []
        deleted = freed = processed = rounds = 0
        names = [str(item) for item in (rule or {}).get("properties", [])]
        prefixes = sorted(names, key=len, reverse=True)
        starts: list[tuple[int, str]] | None = None
        folders = _FolderGuard(root)
        first = 0

        while True:
            rounds += 1
            round_deleted = 0
            total = processed + len(candidates)
            for position, item in enumerate(candidates):
                relative = str(item["relativePath"])
                size = int(item["sizeBytes"])
                owner = (
                    self._owner(starts, position)
                    if starts is not None
                    else self._owner_by_prefix(relative, prefixes)
                )
                entry = stats.setdefault(owner, {"files": 0, "bytes": 0, "failed": 0})
                source = Path(str(item["path"]))
                try:
                    # Consulta fresca justo antes de borrar: nunca se confía solo en la lista.
                    stat = _regular_file(source) if folders.allows(source.parent) else None
                    if stat is None or stat.st_size != size or stat.st_mtime_ns != int(item["mtimeNs"]):
                        raise OSError("source changed")
                    source.unlink()
                    deleted += 1
                    round_deleted += 1
                    freed += size
                    entry["files"] += 1
                    entry["bytes"] += size
                except OSError:
                    failed.add(str(source))
                    entry["failed"] += 1
                    if len(errors) < 100:
                        errors.append({"relativePath": relative, "code": "FILE_CHANGED_OR_INACCESSIBLE"})
                processed += 1
                report(
                    {"phase": "deleting_logs", "processedUnits": processed, "totalUnits": total, "foundCount": deleted}
                )
            if not (keep_going and more and round_deleted):
                break
            if candidates and owner in names:
                first = names.index(owner)  # las anteriores ya se vaciaron en estos lotes
            candidates, _protected, starts, _recent = self._scan(root, rule, failed, report, first)
            more = len(candidates) >= self.max_candidates
            if not candidates:
                break

        report(
            {"phase": "deleting_logs", "processedUnits": processed, "totalUnits": processed, "foundCount": deleted},
            force=True,
        )
        complete = not more
        by_property = sorted(
            ({"path": name, **values} for name, values in stats.items()),
            key=lambda value: (-value["bytes"], value["path"].casefold()),
        )
        dirty = {name for name, values in stats.items() if values["failed"]}
        return {
            "deletedCount": deleted,
            "bytesDeleted": freed,
            "failedCount": len(failed),
            "errors": errors,
            "root": str(root),
            "rounds": rounds,
            "complete": complete,
            "byProperty": by_property[:300],
            # Sin pendientes con esta regla: no hace falta volver a proponerlas pronto.
            "cleanedProperties": [name for name in names if name not in dirty] if complete else [],
        }

    def run_scheduled(
        self, payload: dict[str, Any], *, progress: ProgressCallback | None = None
    ) -> dict[str, Any]:
        """Limpieza programada: simula y ejecuta con la misma regla, sin intervención."""
        if payload.get("properties") is None or not float(payload.get("minAgeDays") or 0) >= 1:
            raise CleanupError(
                "SCHEDULE_RULE_REQUIRED", "La limpieza programada necesita propiedades aprobadas y dias a conservar"
            )
        simulation = self.simulate(payload, progress=progress)
        result = self.execute_direct(
            {
                "simulationId": simulation["simulationId"],
                "manifestHash": simulation["manifestHash"],
                "continueBatches": True,
            },
            progress=progress,
        )
        keep = ("recentCount", "protectedCount", "missingCount", "missingProperties", "minAgeDays")
        return {**result, **{key: simulation[key] for key in keep}}

    def _scan(
        self, root: Path, rule: dict[str, Any], skip: set[str], report: _Reporter, first: int = 0
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[tuple[int, str]], int]:
        """Reúne candidatos en orden de propiedad. ``starts`` marca dónde empieza cada una.

        ``first`` permite continuar en la propiedad donde se llenó el lote anterior.
        """
        candidates: list[dict[str, Any]] = []
        protected: list[dict[str, str]] = []
        starts: list[tuple[int, str]] = []
        filters = {"cutoff": rule.get("cutoffNs"), "skip": skip, "recent": 0}
        names = rule["properties"]
        for index, relative in enumerate(names[first:], start=first + 1):
            starts.append((len(candidates), relative))
            core = self._container_path(root / relative, rule["containerFolder"])
            if core is not None:
                for folder_name in rule["targetFolders"]:
                    folder = core / folder_name
                    if folder.is_dir() and not _is_reparse_point(folder) and _inside(folder, root):
                        self._collect_files(folder, root, candidates, protected, filters)
                for file_name in rule["targetFiles"]:
                    file_path = core / file_name
                    stat = _regular_file(file_path)
                    if stat is not None and len(candidates) < self.max_candidates and _inside(file_path, root):
                        self._append_candidate(file_path, root, candidates, protected, filters, stat)
            report(
                {
                    "phase": "simulating_cleanup",
                    "processedUnits": index,
                    "totalUnits": len(names),
                    "foundCount": len(candidates),
                },
                force=index == len(names),
            )
            if len(candidates) >= self.max_candidates:
                break
        return candidates, protected, starts, int(filters["recent"])

    @staticmethod
    def _owner(starts: list[tuple[int, str]], position: int) -> str:
        return starts[bisect_right(starts, position, key=lambda value: value[0]) - 1][1]

    @staticmethod
    def _owner_by_prefix(relative: str, prefixes: list[str]) -> str:
        return next((name for name in prefixes if relative.startswith(name + os.sep)), Path(relative).parts[0])

    def _purge_old_simulations(self) -> None:
        limit = time.time() - 86400
        for path in self.simulations_dir.glob("*.json"):
            try:
                if path.stat().st_mtime < limit:
                    path.unlink()
            except OSError:
                continue

    def execute_quarantine(
        self,
        payload: dict[str, Any],
        *,
        progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        simulation_id = str(payload["simulationId"])
        expected_hash = str(payload["manifestHash"])
        manifest = self._load_manifest(simulation_id, expected_hash)
        root = _safe_directory(str(manifest["root"]))
        execution_id = str(payload.get("executionId") or uuid.uuid4())
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", execution_id):
            raise CleanupError("EXECUTION_ID_INVALID", "El identificador de ejecucion no es valido")
        quarantine_root = root / ".dataexpress-quarantine" / execution_id
        moved: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        candidates = list(manifest["candidates"])
        for index, item in enumerate(candidates, start=1):
            source = Path(str(item["path"]))
            relative = Path(str(item["relativePath"]))
            destination = quarantine_root / relative
            try:
                if not _inside(source, root) or not source.is_file() or source.is_symlink():
                    raise OSError("source changed")
                stat = source.stat()
                if stat.st_size != int(item["sizeBytes"]) or stat.st_mtime_ns != int(item["mtimeNs"]):
                    raise OSError("source changed")
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, destination)
                moved.append(
                    {
                        "relativePath": str(relative),
                        "sizeBytes": int(item["sizeBytes"]),
                    }
                )
            except OSError:
                errors.append({"relativePath": str(relative), "code": "FILE_CHANGED_OR_INACCESSIBLE"})
            if progress and (index == len(candidates) or index % 25 == 0):
                progress(
                    {
                        "phase": "moving_to_quarantine",
                        "processedUnits": index,
                        "totalUnits": len(candidates),
                        "foundCount": len(moved),
                    }
                )
        execution_manifest = {
            "version": 1,
            "executionId": execution_id,
            "root": str(root),
            "quarantineRoot": str(quarantine_root),
            "createdAt": self.now().isoformat(),
            "items": moved,
        }
        quarantine_root.mkdir(parents=True, exist_ok=True)
        (quarantine_root / "manifest.json").write_bytes(_canonical(execution_manifest))
        return {
            "executionId": execution_id,
            "movedCount": len(moved),
            "bytesMoved": sum(int(item["sizeBytes"]) for item in moved),
            "failedCount": len(errors),
            "errors": errors[:100],
            "quarantineRoot": str(quarantine_root),
        }

    def restore(self, payload: dict[str, Any]) -> dict[str, Any]:
        root = _safe_directory(str(payload["root"]))
        execution_id = str(payload["executionId"])
        quarantine_root = root / ".dataexpress-quarantine" / execution_id
        manifest = self._load_execution_manifest(quarantine_root)
        requested = str(payload.get("relativePath") or "").strip()
        items = [item for item in manifest["items"] if not requested or item["relativePath"] == requested]
        restored = 0
        errors: list[dict[str, str]] = []
        for item in items:
            relative = Path(str(item["relativePath"]))
            source = quarantine_root / relative
            destination = root / relative
            try:
                if not _inside(source, quarantine_root) or not source.is_file() or destination.exists():
                    raise OSError("restore conflict")
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, destination)
                restored += 1
            except OSError:
                errors.append({"relativePath": str(relative), "code": "RESTORE_CONFLICT"})
        return {"executionId": execution_id, "restoredCount": restored, "failedCount": len(errors), "errors": errors[:100]}

    def purge(self, payload: dict[str, Any]) -> dict[str, Any]:
        root = _safe_directory(str(payload["root"]))
        execution_id = str(payload["executionId"])
        quarantine_base = root / ".dataexpress-quarantine"
        quarantine_root = quarantine_base / execution_id
        self._load_execution_manifest(quarantine_root)
        if not _inside(quarantine_root, quarantine_base):
            raise CleanupError("QUARANTINE_PATH_INVALID", "La cuarentena no es valida")
        shutil.rmtree(quarantine_root)
        return {"executionId": execution_id, "purged": True}

    @staticmethod
    def _container_path(property_path: Path, container: str) -> Path | None:
        """Devuelve la carpeta contenedora sin importar mayúsculas (core / Core)."""
        direct = property_path / container
        if direct.is_dir() and not _is_reparse_point(direct):
            return direct
        try:
            with os.scandir(property_path) as iterator:
                for entry in iterator:
                    if entry.name.casefold() == container.casefold() and entry.is_dir(follow_symlinks=False):
                        path = Path(entry.path)
                        return None if _is_reparse_point(path) else path
        except OSError:
            return None
        return None

    def _collect_files(
        self,
        folder: Path,
        root: Path,
        candidates: list[dict[str, Any]],
        protected: list[dict[str, str]],
        filters: dict[str, Any],
    ) -> None:
        # El listado de Windows ya trae tamaño, fecha y atributos: no hace falta otra
        # consulta por archivo. No se entra en enlaces, así que todo queda bajo ``folder``.
        if len(candidates) >= self.max_candidates:
            return
        try:
            with os.scandir(folder) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name.casefold())
        except OSError:
            return
        directories: list[os.DirEntry[str]] = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    directories.append(entry)
                    continue
                if entry.is_symlink():
                    continue
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if len(candidates) >= self.max_candidates:
                return
            self._append_candidate(Path(entry.path), root, candidates, protected, filters, stat)
        for entry in directories:
            try:
                attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
            except OSError:
                continue
            if attributes & _REPARSE_POINT or entry.is_symlink():
                continue
            self._collect_files(Path(entry.path), root, candidates, protected, filters)

    @staticmethod
    def _append_candidate(
        path: Path,
        root: Path,
        candidates: list[dict[str, Any]],
        protected: list[dict[str, str]],
        filters: dict[str, Any],
        stat: os.stat_result,
    ) -> None:
        if path.suffix.casefold() in _PROTECTED_EXTENSIONS:
            protected.append({"path": str(path), "reason": "protected_extension"})
            return
        if filters["cutoff"] is not None and stat.st_mtime_ns > filters["cutoff"]:
            filters["recent"] += 1
            return
        if str(path) in filters["skip"]:
            return
        candidates.append(
            {
                "path": str(path),
                "relativePath": str(path.relative_to(root)),
                "sizeBytes": int(stat.st_size),
                "mtimeNs": int(stat.st_mtime_ns),
            }
        )

    def _load_manifest(self, simulation_id: str, expected_hash: str) -> dict[str, Any]:
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", simulation_id):
            raise CleanupError("SIMULATION_ID_INVALID", "La simulacion no es valida")
        try:
            document = json.loads((self.simulations_dir / f"{simulation_id}.json").read_text(encoding="utf-8"))
            manifest = document["manifest"]
            actual_hash = hashlib.sha256(_canonical(manifest)).hexdigest()
            expires_at = datetime.fromisoformat(manifest["expiresAt"])
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise CleanupError("SIMULATION_NOT_FOUND", "La simulacion local no existe") from exc
        if actual_hash != expected_hash or document.get("manifestHash") != expected_hash:
            raise CleanupError("SIMULATION_TAMPERED", "La simulacion no coincide con el manifiesto")
        if expires_at <= self.now():
            raise CleanupError("SIMULATION_EXPIRED", "La simulacion expiro; ejecute una nueva")
        return manifest

    @staticmethod
    def _load_execution_manifest(quarantine_root: Path) -> dict[str, Any]:
        try:
            document = json.loads((quarantine_root / "manifest.json").read_text(encoding="utf-8"))
            if document.get("version") != 1 or Path(document["quarantineRoot"]) != quarantine_root:
                raise ValueError
            return document
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise CleanupError("QUARANTINE_NOT_FOUND", "La cuarentena no existe") from exc

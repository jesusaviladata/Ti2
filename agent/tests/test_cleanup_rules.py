"""Limpieza: antigüedad, lista aprobada, exclusiones, lotes automáticos y programada."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from agent.data_express_agent.cleanup import CleanupError, StructuralCleanupExecutor
from agent.data_express_agent.explorer import WindowsExplorer

FOLDERS = ["Log", "LogSec", "LogsRadian", "Respuesta"]
FILES = ["BD_log.txt"]
SIGNATURE = {"signatureFolders": FOLDERS, "signatureFiles": FILES}


def _file(path: Path, days: float = 60) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x" * 10, encoding="utf-8")
    stamp = time.time() - days * 86400
    os.utime(path, (stamp, stamp))
    return path


def _property(root: Path, relative: str, *, logs=2) -> Path:
    core = root / relative / "core"
    for index in range(logs):
        _file(core / "Log" / f"viejo{index}.log")
    _file(core / "Log" / "hoy.log", days=0)
    _file(core / "Respuesta" / "acuse.xml")
    (core / "LogSec").mkdir()
    return core


def _payload(root: Path, **extra):
    return {"root": str(root), "containerFolder": "core", "targetFolders": ["Log", "LogSec"], "targetFiles": FILES, **SIGNATURE, **extra}


def _executor(tmp_path, **kwargs):
    return StructuralCleanupExecutor(tmp_path / "datos", **kwargs)


def _execute(executor, simulation, **extra):
    return executor.execute_direct(
        {"simulationId": simulation["simulationId"], "manifestHash": simulation["manifestHash"], **extra}
    )


def test_recent_files_and_unselected_folders_are_kept(tmp_path):
    root = tmp_path / "D"
    core = _property(root, "Grupo/Hotel")
    executor = _executor(tmp_path)
    simulation = executor.simulate(_payload(root, minAgeDays=30))
    assert simulation["eligibleCount"] == 2 and simulation["recentCount"] == 1
    result = _execute(executor, simulation)
    assert result["deletedCount"] == 2 and result["complete"] is True
    assert (core / "Log" / "hoy.log").exists() and (core / "Respuesta" / "acuse.xml").exists()


def test_approved_list_is_used_without_searching_again(tmp_path):
    root = tmp_path / "D"
    for name in ("Grupo/A", "Grupo/B", "Nueva"):
        _property(root, name)
    (root / "Grupo" / "YaNoEs" / "core" / "Log").mkdir(parents=True)
    outside = _property(tmp_path, "fuera")
    names = [r"Grupo\A", r"Grupo\Borrada", r"Grupo\YaNoEs", "..\\fuera", str(tmp_path / "fuera")]
    simulation = _executor(tmp_path).simulate(_payload(root, properties=names))
    assert [item["path"] for item in simulation["propertySummary"]] == [r"Grupo\A"]  # ni B ni Nueva: no aprobadas
    assert simulation["missingCount"] == 4 and simulation["scannedFolders"] == 0
    assert (outside / "Log" / "viejo0.log").exists()


def test_property_replaced_by_a_link_is_rejected(tmp_path):
    root = tmp_path / "D"
    root.mkdir()
    _property(tmp_path, "fuera")
    import subprocess

    link = subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "Hotel"), str(tmp_path / "fuera")], capture_output=True)
    if link.returncode:
        pytest.skip("sin permiso para crear enlaces")
    simulation = _executor(tmp_path).simulate(_payload(root, properties=["Hotel"]))
    assert simulation["eligibleCount"] == 0 and simulation["missingCount"] == 1


def test_batches_continue_until_finished_and_report_each_property(tmp_path, monkeypatch):
    root = tmp_path / "D"
    cores = {name: _property(root, name, logs=7) for name in ("A", "B", "C")}
    executor = _executor(tmp_path, max_candidates=5)
    simulation = executor.simulate(_payload(root, minAgeDays=30, properties=["A", "B", "C"]))
    assert simulation["eligibleCount"] == 5 and simulation["batchLimited"] is True

    real = Path.unlink
    locked = cores["B"] / "Log" / "viejo3.log"

    def unlink(self, missing_ok=False):
        if self == locked:
            raise PermissionError("en uso")
        return real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    late = _file(cores["C"] / "Log" / "llego_despues.log", days=0)
    result = _execute(executor, simulation, continueBatches=True)
    assert result["deletedCount"] == 20 and result["failedCount"] == 1
    assert result["complete"] is True and result["rounds"] >= 4
    assert result["cleanedProperties"] == ["A", "C"]  # B quedó con un archivo en uso
    assert {item["path"]: (item["files"], item["failed"]) for item in result["byProperty"]} == {"A": (7, 0), "B": (6, 1), "C": (7, 0)}
    assert locked.exists() and late.exists()


def test_single_batch_without_continue_does_not_mark_properties_clean(tmp_path):
    root = tmp_path / "D"
    _property(root, "A", logs=7)
    executor = _executor(tmp_path, max_candidates=5)
    result = _execute(executor, executor.simulate(_payload(root)))
    assert result["deletedCount"] == 5 and result["complete"] is False and result["cleanedProperties"] == []


def test_all_files_locked_does_not_loop_forever(tmp_path, monkeypatch):
    root = tmp_path / "D"
    _property(root, "A", logs=7)
    executor = _executor(tmp_path, max_candidates=3)
    simulation = executor.simulate(_payload(root))
    monkeypatch.setattr(Path, "unlink", lambda self, missing_ok=False: (_ for _ in ()).throw(PermissionError()))
    result = _execute(executor, simulation, continueBatches=True)
    assert result["rounds"] == 1 and result["deletedCount"] == 0 and result["complete"] is False


def test_panel_outage_does_not_stop_and_progress_is_throttled(tmp_path):
    root = tmp_path / "D"
    _property(root, "A", logs=300)
    executor = _executor(tmp_path)
    simulation = executor.simulate(_payload(root))
    calls = []

    def offline(value):
        calls.append(value)
        raise ConnectionError("panel caido")

    result = executor.execute_direct(
        {"simulationId": simulation["simulationId"], "manifestHash": simulation["manifestHash"]}, progress=offline
    )
    assert result["deletedCount"] == 301 and len(calls) <= 5
    assert calls[-1]["processedUnits"] == 301


def test_scheduled_cleanup_needs_an_approved_list_and_days(tmp_path):
    root = tmp_path / "D"
    core = _property(root, "A")
    executor = _executor(tmp_path)
    for bad in ({"minAgeDays": 30}, {"properties": ["A"]}, {"properties": ["A"], "minAgeDays": 0}):
        with pytest.raises(CleanupError) as rejected:
            executor.run_scheduled(_payload(root, **bad))
        assert rejected.value.code == "SCHEDULE_RULE_REQUIRED"
    result = executor.run_scheduled(_payload(root, properties=["A"], minAgeDays=30))
    assert result["deletedCount"] == 2 and result["recentCount"] == 1 and result["cleanedProperties"] == ["A"]
    assert (core / "Log" / "hoy.log").exists()


def test_validation_returns_full_list_exclusions_and_where_time_goes(tmp_path):
    for index in range(320):
        core = tmp_path / "Grupo" / f"Hotel{index:03}" / "core"
        (core / "Log").mkdir(parents=True)
        (core / "LogSec").mkdir()
    for index in range(20):
        (tmp_path / "FTP" / f"c{index}" / "sub").mkdir(parents=True)
    (tmp_path / "App" / "core" / "Log").mkdir(parents=True)
    explorer = WindowsExplorer()
    result = explorer.validate_structure(str(tmp_path), target_folders=FOLDERS, target_files=FILES)
    assert len(result["propertyPaths"]) == 320 and result["doubtful"] == ["App"]
    assert result["topFolders"][0] == {"name": "Grupo", "scanned": 321}
    assert {"name": "FTP", "scanned": 41} in result["topFolders"]
    without = explorer.validate_structure(str(tmp_path), target_folders=FOLDERS, target_files=FILES, exclude=["ftp", "Grupo/Hotel000"])
    assert "FTP" not in {item["name"] for item in without["topFolders"]} and len(without["propertyPaths"]) == 319

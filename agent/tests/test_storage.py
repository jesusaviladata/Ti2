from collections import namedtuple
from datetime import datetime, timezone

from agent.data_express_agent.storage import StorageCollector, volume_root


Usage = namedtuple("Usage", "total used free")


def test_windows_roots_are_normalized_and_same_drive_is_deduplicated():
    collector = StorageCollector(
        [("D:\\Backups", "backup"), ("D:\\Propiedades", "cleanup")],
        disk_usage=lambda _root: Usage(1000, 400, 600),
        label_provider=lambda _root: "Data",
        now=lambda: datetime(2026, 8, 20, tzinfo=timezone.utc),
    )

    result = collector.collect()

    assert volume_root("D:\\Backups") == "D:\\"
    assert len(result) == 1
    assert result[0]["volumeKey"] == "D:"
    assert result[0]["label"] == "Data"
    assert result[0]["roles"] == ["backup", "cleanup"]
    assert result[0]["freeBytes"] == 600
    assert result[0]["usedPercent"] == 40.0


def test_unreadable_volume_reports_sanitized_unknown_values():
    def inaccessible(_root):
        raise OSError(r"Access denied for \\secret-host\share")

    collector = StorageCollector(
        [(r"\\server\share\backups", "destination")],
        disk_usage=inaccessible,
        label_provider=lambda _root: "",
    )

    result = collector.collect()[0]

    assert result["totalBytes"] is None
    assert result["freeBytes"] is None
    assert result["error"] == "No se pudo leer el volumen"
    assert "secret-host" not in result["error"]


def test_local_drives_are_reported_without_backup_connections(monkeypatch):
    from agent.data_express_agent import storage

    monkeypatch.setattr(storage, "fixed_drive_roots", lambda: ["C:\\", "D:\\"])
    collector = StorageCollector.from_profiles((), ())
    collector.disk_usage = lambda _root: Usage(1000, 400, 600)

    result = collector.collect()

    assert [item["volumeKey"] for item in result] == ["C:", "D:"]
    assert all(item["roles"] == [] and item["freeBytes"] == 600 for item in result)


def test_new_connections_keep_local_drives_without_duplicates():
    collector = StorageCollector(
        [], disk_usage=lambda _root: Usage(1000, 400, 600), label_provider=lambda _root: "",
        drive_provider=lambda: ["C:\\", "D:\\"],
    )
    collector.set_roots(StorageCollector.profile_roots(
        ({"backupRoot": "d:\\Backups"},), ({"path": r"\\server\share\zip"},)
    ))

    roles = {item["volumeKey"].casefold(): item["roles"] for item in collector.collect()}

    assert roles == {"c:": [], "d:": ["backup"], r"\\server\share": ["destination"]}


def test_volume_count_stays_within_heartbeat_limit():
    collector = StorageCollector(
        [(f"\\\\server\\share{index}\\zip", "destination") for index in range(40)],
        disk_usage=lambda _root: Usage(1000, 400, 600), label_provider=lambda _root: "",
    )

    assert len(collector.collect()) == 32

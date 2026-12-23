from __future__ import annotations

import ctypes
import ntpath
import shutil
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def volume_root(path_value: str) -> str:
    value = str(path_value).strip()
    drive, _tail = ntpath.splitdrive(value)
    if drive:
        return drive + "\\"
    anchor = Path(value).anchor
    return anchor or value


def windows_volume_label(root: str) -> str:
    if not root:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(261)
        success = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(root),
            buffer,
            len(buffer),
            None,
            None,
            None,
            None,
            0,
        )
        return buffer.value if success else ""
    except (AttributeError, OSError):
        return ""


_DRIVE_FIXED = 3
MAX_VOLUMES = 32  # Límite del heartbeat en el backend.


def fixed_drive_roots() -> list[str]:
    """Discos locales con letra; excluye CD, USB y unidades de red."""
    try:
        kernel32 = ctypes.windll.kernel32
        mask = int(kernel32.GetLogicalDrives())
        roots = [f"{chr(65 + index)}:\\" for index in range(26) if mask & (1 << index)]
        return [
            root for root in roots if kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)) == _DRIVE_FIXED
        ]
    except (AttributeError, OSError):
        return []


class StorageCollector:
    def __init__(
        self,
        roots: Iterable[tuple[str, str]],
        *,
        disk_usage: Callable[[str], Any] = shutil.disk_usage,
        label_provider: Callable[[str], str] = windows_volume_label,
        now: Callable[[], datetime] | None = None,
        drive_provider: Callable[[], list[str]] | None = None,
    ):
        self.set_roots(roots)
        self.disk_usage = disk_usage
        self.label_provider = label_provider
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.drive_provider = drive_provider or (lambda: [])

    def set_roots(self, roots: Iterable[tuple[str, str]]) -> None:
        root_items = list(roots)
        grouped: dict[str, set[str]] = {}
        for path, role in root_items:
            root = volume_root(path)
            if root:
                grouped.setdefault(root.casefold(), set()).add(role)
        self.roots = {
            key: {"mountPoint": volume_root(next(path for path, _role in root_items if volume_root(path).casefold() == key)), "roles": roles}
            for key, roles in grouped.items()
        }

    @staticmethod
    def profile_roots(
        sql_profiles: tuple[dict, ...],
        destination_profiles: tuple[dict, ...],
        cleanup_roots: tuple[str, ...] = (),
    ) -> list[tuple[str, str]]:
        roots: list[tuple[str, str]] = []
        roots.extend(
            (str(profile.get("backupRoot") or "D:\\"), "backup")
            for profile in sql_profiles
        )
        roots.extend(
            (str(profile.get("path") or ""), "destination")
            for profile in destination_profiles
            if str(profile.get("path") or "").strip()
        )
        roots.extend((root, "cleanup") for root in cleanup_roots)
        return roots

    @classmethod
    def from_profiles(
        cls,
        sql_profiles: tuple[dict, ...],
        destination_profiles: tuple[dict, ...],
        cleanup_roots: tuple[str, ...] = (),
    ) -> "StorageCollector":
        # Los discos locales se reportan aunque aún no haya conexiones de backup.
        return cls(
            cls.profile_roots(sql_profiles, destination_profiles, cleanup_roots),
            drive_provider=fixed_drive_roots,
        )

    def collect(self) -> list[dict[str, Any]]:
        observed_at = self.now().astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        items = []
        volumes = dict(self.roots)
        for root in self.drive_provider():
            volumes.setdefault(root.casefold(), {"mountPoint": root, "roles": set()})
        for item in list(volumes.values())[:MAX_VOLUMES]:
            mount_point = item["mountPoint"]
            payload = {
                "volumeKey": mount_point.rstrip("\\/") or mount_point,
                "label": self.label_provider(mount_point)[:255],
                "mountPoint": mount_point,
                "totalBytes": None,
                "freeBytes": None,
                "usedPercent": None,
                "roles": sorted(item["roles"]),
                "observedAt": observed_at,
                "error": None,
            }
            try:
                usage = self.disk_usage(mount_point)
                payload["totalBytes"] = int(usage.total)
                payload["freeBytes"] = int(usage.free)
                payload["usedPercent"] = (
                    round(int(usage.used) / int(usage.total) * 100, 2)
                    if int(usage.total) > 0
                    else None
                )
            except (OSError, ValueError):
                payload["error"] = "No se pudo leer el volumen"
            items.append(payload)
        return items

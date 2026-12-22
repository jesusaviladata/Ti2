"""Entrega de respaldos: el ZIP se escribe directamente en el destino.

El ``.bak`` se lee del disco del servidor y el ZIP se va creando en el destino
(SMB, SFTP o carpeta local), sin copia intermedia. Cada archivo:

* se escribe con nombre ``.part`` y solo recibe su nombre final cuando se releyó
  completo del destino y su SHA-256 coincide;
* nunca reemplaza a otro: si el nombre existe se usa ``_2``, ``_3``...

Para no traer el ZIP de vuelta por la red, primero se pide la huella al propio
destino: ``sha256sum`` por SSH en SFTP, o el comprobador de Data Express en una
carpeta compartida. Solo se acepta si coincide exactamente; ante cualquier duda
se relee el archivo por la red.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import time
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

CHUNK_BYTES = 4 * 1024 * 1024
_SAMPLE_BYTES = 256 * 1024
_SAMPLES = 8

VERIFY_FOLDER = ".dataexpress-verify"
# Por debajo de este tamaño releer por la red es más rápido que pedir la huella.
REMOTE_VERIFY_MIN_BYTES = 16 * 1024 * 1024
_VERIFIER_FIRST_WAIT = 20.0
_VERIFIER_STALL = 90.0
_VERIFIER_RETRY_AFTER = 600.0
_unresponsive: dict[str, float] = {}


class DeliveryError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def safe_server_name(value: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", value.strip()).strip(".")
    return name[:64] or "SERVIDOR"


def normalize_host_key_sha256(value: str) -> str:
    """Accept both OpenSSH's display form and padded Base64 configuration."""
    fingerprint = value.strip()
    if fingerprint.lower().startswith("sha256:"):
        fingerprint = fingerprint[7:]
    return fingerprint.rstrip("=")


class FolderTarget:
    """Carpeta local o recurso SMB."""

    def __init__(self, root: Path, kind: str):
        self.root = root
        self.kind = kind

    def path(self, *parts: str) -> str:
        return str(self.root.joinpath(*parts))

    def make_dirs(self, path: str) -> None:
        Path(path).mkdir(parents=True, exist_ok=True)

    def exists(self, path: str) -> bool:
        return Path(path).exists()

    def open_write(self, path: str):
        return open(path, "xb")

    def open_read(self, path: str):
        return open(path, "rb")

    def publish(self, partial: str, final: str) -> None:
        # En Windows os.rename falla si el destino existe; en otros sistemas se comprueba antes.
        if os.path.exists(final):
            raise FileExistsError(final)
        os.rename(partial, final)

    def remove(self, path: str) -> None:
        Path(path).unlink(missing_ok=True)

    def remote_sha256(self, path: str, size: int, on_percent: Callable[[float], None] | None) -> str | None:
        """Pide la huella al comprobador instalado en el servidor de respaldos.

        El agente crea ``<id>.json`` y el comprobador escribe en ese mismo archivo. Se
        reutiliza un archivo existente porque Windows recuerda unos segundos que un
        archivo de red "no existe". ``beat`` cambia mientras el comprobador trabaja.
        """
        if self.kind != "smb":
            return None
        folder = self.root / VERIFY_FOLDER
        key = str(self.root).casefold()
        if time.monotonic() < _unresponsive.get(key, 0) or not folder.is_dir():
            return None
        request = folder / f"{os.urandom(12).hex()}.json"
        relative = Path(path).relative_to(self.root).as_posix()
        try:
            request.write_text(
                json.dumps({"version": 1, "status": "pending", "path": relative, "size": size}), encoding="utf-8"
            )
            beat: Any = None
            deadline = time.monotonic() + _VERIFIER_FIRST_WAIT
            while time.monotonic() < deadline:
                time.sleep(0.5)
                try:
                    answer = json.loads(request.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    continue  # el comprobador está escribiendo
                if not isinstance(answer, dict) or answer.get("status") == "pending":
                    continue
                if answer.get("status") == "done":
                    return str(answer.get("sha256") or "").lower() if answer.get("size") == size else None
                if answer.get("status") == "error":
                    return None
                if answer.get("beat") != beat:
                    beat = answer.get("beat")
                    deadline = time.monotonic() + _VERIFIER_STALL
                    if on_percent and isinstance(answer.get("percent"), (int, float)):
                        on_percent(float(answer["percent"]))
            _unresponsive[key] = time.monotonic() + _VERIFIER_RETRY_AFTER
            return None
        finally:
            try:
                request.unlink(missing_ok=True)
            except OSError:
                pass

    def close(self) -> None:
        return None


class SftpTarget:
    kind = "sftp"

    def __init__(self, client: Any, root: str):
        self.client = client
        self.sftp = client.open_sftp()
        self.root = root.rstrip("/") or "/"

    def path(self, *parts: str) -> str:
        return posixpath.join(self.root, *parts)

    def make_dirs(self, path: str) -> None:
        current = ""
        for part in PurePosixPath(path).parts:
            if part == "/":
                continue
            current += "/" + part
            try:
                self.sftp.stat(current)
            except OSError:
                self.sftp.mkdir(current)

    def exists(self, path: str) -> bool:
        try:
            self.sftp.stat(path)
            return True
        except FileNotFoundError:
            return False

    def open_write(self, path: str):
        stream = self.sftp.open(path, "wbx")
        stream.set_pipelined(True)
        return stream

    def open_read(self, path: str):
        stream = self.sftp.open(path, "rb")
        stream.prefetch()
        return stream

    def publish(self, partial: str, final: str) -> None:
        # SSH_FXP_RENAME (no posix_rename) no reemplaza un archivo existente.
        if self.exists(final):
            raise FileExistsError(final)
        self.sftp.rename(partial, final)

    def remove(self, path: str) -> None:
        try:
            self.sftp.remove(path)
        except FileNotFoundError:
            return

    def remote_sha256(self, path: str, size: int, on_percent: Callable[[float], None] | None) -> str | None:
        """Calcula la huella en el servidor si la cuenta SSH permite ejecutar ``sha256sum``."""
        transport = self.client.get_transport()
        transport.set_keepalive(30)
        channel = transport.open_session(timeout=30)
        try:
            channel.exec_command(f"sha256sum -- {shlex.quote(path)}")
            deadline = time.monotonic() + 120 + size / (5 * 1024 * 1024)
            while not channel.exit_status_ready():
                if time.monotonic() > deadline or channel.closed:
                    return None
                time.sleep(0.2)
            if channel.recv_exit_status() != 0:
                return None
            channel.settimeout(30)
            output = b""
            while len(output) < 4096:
                data = channel.recv(4096)
                if not data:
                    break
                output += data
            match = re.match(rb"\\?([0-9a-fA-F]{64})\s", output)
            return match.group(1).decode("ascii").lower() if match else None
        finally:
            channel.close()

    def close(self) -> None:
        self.client.close()


def open_sftp_target(destination: dict[str, Any]) -> SftpTarget:
    try:
        import paramiko
    except ImportError as exc:
        raise DeliveryError("PARAMIKO_UNAVAILABLE", "El soporte SFTP no esta disponible") from exc
    host = str(destination.get("host") or "").strip()
    username = str(destination.get("username") or "").strip()
    key_path = str(destination.get("privateKeyPath") or "").strip()
    key_data = str(destination.get("privateKey") or "").strip()
    remote_root = str(destination.get("path") or "").strip()
    expected = normalize_host_key_sha256(str(destination.get("hostKeySha256") or ""))
    if not host or not username or (not key_path and not key_data) or not remote_root.startswith("/"):
        raise DeliveryError("SFTP_PROFILE_INVALID", "El perfil SFTP esta incompleto")

    def fingerprint(key: Any) -> str:
        return base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode("ascii").rstrip("=")

    client = paramiko.SSHClient()
    client.load_system_host_keys()
    if expected:

        class PinnedHostKeyPolicy(paramiko.MissingHostKeyPolicy):
            def missing_host_key(self, _client, _hostname, key):
                if fingerprint(key) != expected:
                    raise DeliveryError(
                        "SFTP_HOST_KEY_MISMATCH", "La identidad del servidor SFTP no coincide"
                    )

        client.set_missing_host_key_policy(PinnedHostKeyPolicy())
    else:
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
    options: dict[str, Any] = {
        "hostname": host,
        "port": int(destination.get("port") or 22),
        "username": username,
        "look_for_keys": False,
        "allow_agent": False,
        "timeout": 30,
    }
    if key_data:
        password = str(destination.get("privateKeyPassphrase") or "") or None
        for key_type in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
            try:
                options["pkey"] = key_type.from_private_key(io.StringIO(key_data), password=password)
                break
            except (paramiko.SSHException, ValueError):
                continue
        if "pkey" not in options:
            raise DeliveryError("SFTP_PRIVATE_KEY_INVALID", "La llave privada SFTP no es válida")
    else:
        options["key_filename"] = key_path
    try:
        client.connect(**options)
        if expected and fingerprint(client.get_transport().get_remote_server_key()) != expected:
            raise DeliveryError("SFTP_HOST_KEY_MISMATCH", "La identidad del servidor SFTP no coincide")
        return SftpTarget(client, remote_root)
    except BaseException:
        client.close()
        raise


def open_target(destination: dict[str, Any]) -> FolderTarget | SftpTarget:
    kind = str(destination.get("type") or "").lower()
    if kind == "smb":
        root = str(destination.get("path") or "")
        if not root.startswith(("\\\\", "//")):
            raise DeliveryError("SMB_PATH_INVALID", "El destino SMB debe ser una ruta UNC")
        return FolderTarget(Path(root), "smb")
    if kind == "sftp":
        return open_sftp_target(destination)
    raise DeliveryError("DESTINATION_TYPE_INVALID", "El tipo de destino no esta soportado")


class _HashingWriter:
    """Flujo solo de escritura: ZipFile no puede retroceder, así el SHA-256 es el del archivo final."""

    def __init__(self, stream: Any):
        self.stream = stream
        self.digest = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes) -> int:
        self.stream.write(data)
        self.digest.update(data)
        self.size += len(data)
        return len(data)

    def flush(self) -> None:
        self.stream.flush()


def _worth_deflating(source: Path) -> bool:
    """Un .bak ya comprimido por SQL Server (o cifrado) no gana nada con otra compresión."""
    size = source.stat().st_size
    raw = packed = 0
    with source.open("rb") as stream:
        for index in range(_SAMPLES):
            stream.seek(max(0, (size - _SAMPLE_BYTES) * index // max(1, _SAMPLES - 1)))
            data = stream.read(_SAMPLE_BYTES)
            raw += len(data)
            packed += len(zlib.compress(data, 1))
    return raw > 0 and packed < raw * 0.85


def _publish_verified(
    target: FolderTarget | SftpTarget,
    folder: str,
    file_name: str,
    write: Callable[[_HashingWriter], None],
    on_verify: Callable[[int, int], None] | None,
    check: Callable[[Any], None] | None = None,
) -> dict[str, Any]:
    target.make_dirs(folder)
    stem, extension = os.path.splitext(file_name)
    join = posixpath.join if target.kind == "sftp" else os.path.join
    partial = join(folder, f".{stem}.{os.urandom(4).hex()}.part")
    started = time.monotonic()
    try:
        with target.open_write(partial) as stream:
            writer = _HashingWriter(stream)
            write(writer)
            writer.flush()
        sent = time.monotonic()
        expected = writer.digest.hexdigest()
        at_destination = False
        if writer.size >= REMOTE_VERIFY_MIN_BYTES:
            try:
                answer = target.remote_sha256(
                    partial,
                    writer.size,
                    (lambda percent: on_verify(int(percent), 100)) if on_verify else None,
                )
                at_destination = answer == expected
            except Exception:  # noqa: BLE001 - es una optimización: se relee por la red
                at_destination = False
        if not at_destination:
            digest = hashlib.sha256()
            size = 0
            with target.open_read(partial) as stream:
                for chunk in iter(lambda: stream.read(CHUNK_BYTES), b""):
                    digest.update(chunk)
                    size += len(chunk)
                    if on_verify:
                        on_verify(size, writer.size)
            if size != writer.size or digest.hexdigest() != expected:
                raise DeliveryError("TRANSFER_VERIFY_FAILED", "El archivo en el destino no coincide con el enviado")
        if check:
            with target.open_read(partial) as stream:
                check(stream)
        attempt = 1
        while True:
            final = join(folder, f"{stem}{'' if attempt == 1 else f'_{attempt}'}{extension}")
            attempt += 1
            if target.exists(final):
                if attempt > 1000:
                    raise DeliveryError("DESTINATION_NAME_CONFLICT", "No hay un nombre libre en el destino")
                continue
            try:
                target.publish(partial, final)
                break
            except FileExistsError:
                continue
    except BaseException:
        try:
            target.remove(partial)
        except Exception:  # noqa: BLE001 - se informa el error original
            pass
        raise
    return {
        "type": target.kind,
        "path": final,
        "fileName": posixpath.basename(final.replace("\\", "/")),
        "sizeBytes": writer.size,
        "sha256": expected,
        "verified": True,
        "verifiedAt": "destination" if at_destination else "network",
        "sendSeconds": round(sent - started, 1),
        "verifySeconds": round(time.monotonic() - sent, 1),
    }


def stream_zip(
    target: FolderTarget | SftpTarget,
    *,
    folder: str,
    zip_name: str,
    source: Path,
    source_sha256: str,
    manifest: dict[str, Any],
    progress: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Crea ``zip_name`` en el destino leyendo ``source`` y lo verifica de vuelta."""
    total = source.stat().st_size
    method = zipfile.ZIP_DEFLATED if _worth_deflating(source) else zipfile.ZIP_STORED

    def write(writer: _HashingWriter) -> None:
        digest = hashlib.sha256()
        done = 0
        with zipfile.ZipFile(writer, "w", compression=method, compresslevel=1, allowZip64=True) as archive:
            info = zipfile.ZipInfo.from_file(source, arcname=source.name)
            info.compress_type = method
            with source.open("rb") as reader, archive.open(info, "w", force_zip64=True) as member:
                for chunk in iter(lambda: reader.read(CHUNK_BYTES), b""):
                    member.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    if progress:
                        progress(70 * done / max(1, total))
            if digest.hexdigest() != source_sha256:
                raise DeliveryError("DELIVERY_SOURCE_CHANGED", "El .bak cambió después de validarse")
            archive.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            )

    def check(stream: Any) -> None:
        with zipfile.ZipFile(stream) as archive:
            if sorted(archive.namelist()) != sorted([source.name, "manifest.json"]):
                raise DeliveryError("ZIP_INTEGRITY_FAILED", "El ZIP del destino no tiene el contenido esperado")
            if archive.getinfo(source.name).file_size != total:
                raise DeliveryError("ZIP_INTEGRITY_FAILED", "El ZIP del destino está incompleto")

    return _publish_verified(
        target,
        folder,
        zip_name,
        write,
        (lambda done, size: progress(70 + 30 * done / max(1, size))) if progress else None,
        check,
    )


def copy_file(target: FolderTarget | SftpTarget, *, folder: str, source: Path) -> dict[str, Any]:
    """Copia un archivo ya creado (reintento de ZIP de versiones anteriores)."""

    def write(writer: _HashingWriter) -> None:
        with source.open("rb") as reader:
            for chunk in iter(lambda: reader.read(CHUNK_BYTES), b""):
                writer.write(chunk)

    return _publish_verified(target, folder, source.name, write, None)


class Throttle:
    """Limita los avances enviados al panel durante transferencias largas."""

    def __init__(self, send: Callable[[int], None], *, seconds: float = 15, clock=time.monotonic):
        self.send = send
        self.seconds = seconds
        self.clock = clock
        self.last = clock()

    def __call__(self, percent: float) -> None:
        now = self.clock()
        if now - self.last >= self.seconds:
            self.last = now
            self.send(int(percent))

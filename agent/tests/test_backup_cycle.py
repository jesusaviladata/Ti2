"""Ciclo de respaldo por base: como máximo dos .bak (si caben) y nunca un ZIP local."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path

import pytest

from agent.data_express_agent import backup as backup_module
from agent.data_express_agent import delivery as delivery_module
from agent.data_express_agent.backup import BackupError, BackupExecutor, archive_name
from agent.data_express_agent.delivery import DeliveryError, FolderTarget, SftpTarget, open_sftp_target

DESTINATION = {"id": "red", "type": "smb"}


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class _Connection:
    def __init__(self, sizes):
        self.sizes = sizes

    def execute(self, sql):
        assert sql.startswith("SELECT DB_NAME")
        return _Rows([(name, size) for name, size in self.sizes.items() if f"N'{name}'" in sql])


class Server:
    """Servidor simulado: SQL escribe .bak reales y cada paso revisa el disco."""

    def __init__(self, tmp_path: Path, remote: Path, name="SRV132", *, sizes=None, free=10**12, when=None, bytes_per_db=300_000):
        self.root = tmp_path / name
        self.remote = remote
        self.max_backups = 0
        self.local_zip_seen = False
        self.fail_sql: set[str] = set()
        self.sizes = sizes or {}
        self.waits: list[float] = []
        self.bytes_per_db = bytes_per_db
        self.executor = BackupExecutor(
            sql_profiles=({"id": "sql", "backupRoot": str(self.root)},),
            destination_profiles=(DESTINATION,),
            connect=lambda _p: contextlib.nullcontext(_Connection(self.sizes)),
            now=lambda: when or datetime(2026, 12, 22, 2, 0, 0),
            disk_usage=lambda _r: type("U", (), {"free": free, "total": free * 2})(),
            server_name=name,
            sleep=self.waits.append,
        )
        self.executor._backup_database = self._sql
        self.executor._open_target = self.open_target

    def open_target(self, _destination):
        server = self

        class Watched(FolderTarget):
            def open_write(self, path):
                server.observe()
                return super().open_write(path)

        return Watched(self.remote, "smb")

    def observe(self):
        files = [p for p in self.root.rglob("*") if p.is_file()]
        self.max_backups = max(self.max_backups, sum(p.suffix in {".bak", ".trn"} for p in files))
        self.local_zip_seen |= any(p.suffix in {".zip", ".part"} for p in files)

    def _sql(self, _connection, database, _type, path, *, compression, phase):
        assert compression is True
        if database in self.fail_sql:
            path.write_bytes(b"a medias")
            raise RuntimeError("disk error PWD=secreto;")
        path.write_bytes((database.encode() * self.bytes_per_db)[: self.bytes_per_db])
        self.observe()
        phase("validating_bak")
        return "restore_verifyonly"

    def run(self, databases, *, run_id="run-1", destination=True, progress=None, backup_type="full"):
        for name in databases:
            self.sizes.setdefault(name, 1000)
        payload = {
            "runId": run_id, "sqlProfileId": "sql", "databaseNames": databases, "backupType": backup_type,
            "origin": {"agentId": "a"},
        }
        if destination:
            payload["destinationProfileId"] = "red"
        return self.executor.run_batch(payload, progress=progress)

    def backups(self):
        return sorted(p.name for p in self.root.rglob("*.bak"))


def zips(folder: Path):
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*.zip"))


def test_ten_databases_keep_at_most_two_baks_and_zip_never_touches_the_server(tmp_path):
    remote = tmp_path / "respaldos"
    server = Server(tmp_path, remote)
    names = [f"Base{i:02}" for i in range(10)]
    events = []

    result = server.run(names, progress=events.append)

    assert server.max_backups <= 2
    assert server.local_zip_seen is False
    assert server.backups() == [] and not list(server.root.rglob(".work"))
    assert zips(remote) == [f"SRV132/2026-12-22/{n}_2026-12-22_020000.zip" for n in names]
    assert not list(remote.rglob("*.part"))
    assert [d["databaseName"] for d in result["databases"]] == names and result["failures"] == []
    assert result["origin"] == {"agentId": "a"}
    first = result["databases"][0]
    path = Path(first["transfer"]["path"])
    assert hashlib.sha256(path.read_bytes()).hexdigest() == first["transfer"]["sha256"]
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        assert hashlib.sha256(archive.read("Base00_2026-12-22.bak")).hexdigest() == first["fileSha256"]
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["server"] == "SRV132" and manifest["databases"][0]["databaseName"] == "Base00"
    phases = [e["phase"] for e in events if e.get("database") == "Base03"]
    assert phases == ["creating_bak", "validating_bak", "backup_ready", "transferring", "delivered"]


class Slow:
    """Destino que no termina hasta que se le permite, para observar qué se adelanta."""

    def __init__(self, server):
        self.server = server
        self.release = threading.Event()
        self.created: list[str] = []
        original = server.executor._backup_database

        def sql(connection, database, *args, **kwargs):
            self.created.append(database)
            return original(connection, database, *args, **kwargs)

        server.executor._backup_database = sql
        gate = self

        class Target(FolderTarget):
            def open_write(self, path):
                assert gate.release.wait(10)
                return super().open_write(path)

        server.executor._open_target = lambda _d: Target(server.remote, "smb")

    def start(self, names):
        box = {}
        thread = threading.Thread(target=lambda: box.update(result=self.server.run(names)))
        thread.start()
        return thread, box


def _until(condition, seconds=5):
    limit = time.monotonic() + seconds
    while not condition() and time.monotonic() < limit:
        time.sleep(0.01)
    return condition()


def test_next_database_is_created_while_the_previous_is_sent(tmp_path):
    server = Server(tmp_path, tmp_path / "respaldos")
    slow = Slow(server)
    thread, box = slow.start(["Base01", "Base02", "Base03"])
    assert _until(lambda: len(slow.created) == 2)
    time.sleep(0.2)
    assert slow.created == ["Base01", "Base02"]  # la tercera espera: máximo dos .bak
    assert server.backups() == ["Base01_2026-12-22.bak", "Base02_2026-12-22.bak"]
    slow.release.set()
    thread.join(10)
    assert box["result"]["failures"] == [] and server.backups() == []


@pytest.mark.parametrize("free_gb, ahead", [(115, True), (65, False)])
def test_overlap_only_happens_when_it_fits(tmp_path, free_gb, ahead):
    gb = 1024**3
    sizes = {"Base01": 50 * gb, "Base02": 50 * gb}
    server = Server(tmp_path, tmp_path / "respaldos", sizes=sizes)

    def usage(_root):
        used = 50 * gb * len(server.backups())  # cada .bak ocupa 50 GB
        return type("U", (), {"free": free_gb * gb - used, "total": 1})()

    server.executor.disk_usage = usage
    slow = Slow(server)
    thread, box = slow.start(["Base01", "Base02"])
    assert _until(lambda: len(slow.created) >= 1)
    time.sleep(0.3)
    assert len(slow.created) == (2 if ahead else 1)
    slow.release.set()
    thread.join(10)
    # Aunque no quepa por adelantado, se respalda cuando la anterior se borra.
    assert [d["databaseName"] for d in box["result"]["databases"]] == ["Base01", "Base02"]
    assert box["result"]["failures"] == []


def test_every_step_is_timed(tmp_path):
    server = Server(tmp_path, tmp_path / "respaldos")
    original = server.executor._backup_database

    def slow_sql(*args, phase, **kwargs):
        time.sleep(0.3)
        method = original(*args, phase=phase, **kwargs)
        time.sleep(0.2)
        return method

    server.executor._backup_database = slow_sql
    result = server.run(["Base01"])
    timings = result["databases"][0]["timings"]
    assert set(timings) == {"backup", "validate", "hash", "wait", "send", "verify", "total"}
    assert timings["backup"] >= 0.3 and timings["validate"] >= 0.2
    assert timings["total"] == pytest.approx(sum(v for k, v in timings.items() if k != "total"), abs=0.11)
    assert result["elapsedSeconds"] >= 0.5


def test_progress_never_goes_backwards(tmp_path):
    events = []
    Server(tmp_path, tmp_path / "respaldos").run([f"Base{i}" for i in range(6)], progress=events.append)
    units = [event["processedUnits"] for event in events]
    assert units == sorted(units) and units[-1] == 6


def test_nothing_is_ever_overwritten(tmp_path):
    remote = tmp_path / "respaldos"
    a, b = Server(tmp_path, remote, "SRV-A"), Server(tmp_path, remote, "SRV-B")
    a.run(["Base001"], run_id="lote-1")
    a.run(["Base101"], run_id="lote-2")
    a.run(["Base001"], run_id="manual")  # misma base, misma fecha y misma hora
    b.run(["Base001"], run_id="otro-servidor")
    a.run(["Base001"], run_id="dif", backup_type="differential")
    assert zips(remote) == [
        "SRV-A/2026-12-22/Base001_2026-12-22_020000.zip",
        "SRV-A/2026-12-22/Base001_2026-12-22_020000_2.zip",
        "SRV-A/2026-12-22/Base101_2026-12-22_020000.zip",
        "SRV-A/2026-12-22/DIFERENCIAL/Base001_2026-12-22_020000_DIF.zip",
        "SRV-B/2026-12-22/Base001_2026-12-22_020000.zip",
    ]


def test_source_is_deleted_only_after_verification(tmp_path):
    remote = tmp_path / "respaldos"
    server = Server(tmp_path, remote)

    class Corrupting(FolderTarget):
        def open_read(self, path):
            data = bytearray(Path(path).read_bytes())
            data[len(data) // 2] ^= 1
            Path(path).write_bytes(data)
            return super().open_read(path)

    server.executor._open_target = lambda _d: Corrupting(remote, "smb")
    result = server.run(["Base01"])

    assert result["databases"] == []
    assert result["failures"][0]["code"] == "TRANSFER_VERIFY_FAILED" and result["failures"][0]["stage"] == "delivery"
    assert server.backups() == ["Base01_2026-12-22.bak"]
    assert zips(remote) == [] and not list(remote.rglob("*.part"))


def test_temporary_network_failure_is_retried(tmp_path):
    remote = tmp_path / "respaldos"
    server = Server(tmp_path, remote)
    calls = []

    def flaky(destination):
        calls.append(1)
        if len(calls) < 3:
            raise OSError("red no disponible")
        return FolderTarget(remote, "smb")

    server.executor._open_target = flaky
    result = server.run(["Base01"])
    assert len(result["databases"]) == 1 and server.waits == [10, 20] and server.backups() == []


def test_failed_delivery_keeps_bak_continues_and_can_be_retried(tmp_path):
    remote = tmp_path / "respaldos"
    server = Server(tmp_path, remote)
    good = server.open_target
    broken = {"on": True}

    class Selective(FolderTarget):
        def open_write(self, path):
            if broken["on"] and "Base02" in path:
                raise OSError("destino lleno")
            return super().open_write(path)

    server.executor._open_target = lambda _d: Selective(remote, "smb")
    result = server.run(["Base01", "Base02", "Base03"])

    assert [d["databaseName"] for d in result["databases"]] == ["Base01", "Base03"]
    failure = result["failures"][0]
    assert failure["databaseName"] == "Base02" and failure["code"] == "DELIVERY_FAILED"
    assert server.backups() == ["Base02_2026-12-22.bak"]

    broken["on"] = False
    server.executor._open_target = good
    server.executor._connect_override = lambda _p: pytest.fail("no debe repetir el backup SQL")
    payload = {
        "runId": "run-1", "sqlProfileId": "sql", "destinationProfileId": "red", "databaseName": "Base02",
        "backupType": "full", "zipPath": failure["sourcePath"], "zipSha256": failure["fileSha256"],
    }
    with pytest.raises(BackupError) as rejected:
        server.executor.retry_delivery({**payload, "databaseName": "Base01"})
    assert rejected.value.code == "DELIVERY_SOURCE_INVALID"
    retried = server.executor.retry_delivery(payload)
    assert retried["databases"][0]["transfer"]["verified"] is True
    assert server.backups() == [] and not list(server.root.rglob(".work"))
    assert len(zips(remote)) == 3


def test_panel_outage_does_not_stop_backups(tmp_path):
    remote = tmp_path / "respaldos"

    def offline(_event):
        raise ConnectionError("Railway caido")

    result = Server(tmp_path, remote).run(["Base01", "Base02"], progress=offline)
    assert len(result["databases"]) == 2 and result["failures"] == [] and len(zips(remote)) == 2


def test_one_sql_failure_does_not_stop_the_rest_and_hides_secrets(tmp_path):
    server = Server(tmp_path, tmp_path / "respaldos")
    server.fail_sql = {"Base01"}
    result = server.run(["Base01", "Base02"])
    assert [d["databaseName"] for d in result["databases"]] == ["Base02"]
    assert result["failures"][0]["stage"] == "backup" and "secreto" not in result["failures"][0]["message"]
    assert server.backups() == []  # el .bak a medias tampoco se queda
    server.fail_sql = {"Base03"}
    with pytest.raises(BackupError) as rejected:
        server.run(["Base03"], run_id="run-2")
    assert rejected.value.code == "BACKUP_DATABASE_FAILED"


def test_space_is_checked_per_database_and_uses_real_previous_size(tmp_path):
    gb = 1024**3
    server = Server(tmp_path, tmp_path / "respaldos", sizes={"Chica": 20 * gb, "Grande": 250 * gb}, free=200 * gb)
    result = server.run(["Grande", "Chica"])
    assert [d["databaseName"] for d in result["databases"]] == ["Chica"]
    assert result["failures"][0]["code"] == "BACKUP_SPACE_INSUFFICIENT"
    # Con un respaldo anterior se conoce su tamaño real comprimido: 60 GB + 50 % sí cabe.
    server.executor._save_size(server.root, "full:Grande", 60 * gb)
    result = server.run(["Grande", "Chica"], run_id="run-2")
    assert result["failures"] == []


def test_sum_of_databases_may_exceed_free_space(tmp_path):
    gb = 1024**3
    sizes = {f"Base{i}": 50 * gb for i in range(10)}  # 500 GB en total
    server = Server(tmp_path, tmp_path / "respaldos", sizes=sizes, free=70 * gb)
    assert server.run(list(sizes))["failures"] == []


def test_local_destination_keeps_one_zip_per_database(tmp_path):
    server = Server(tmp_path, tmp_path / "sin-uso")
    result = server.run(["Base01", "Base02"], destination=False)
    assert result["transfer"] == {"type": "local", "verified": True}
    assert zips(server.root) == ["2026-12-22/Base01_2026-12-22_020000.zip", "2026-12-22/Base02_2026-12-22_020000.zip"]
    assert server.backups() == [] and server.max_backups <= 2


def test_locked_bak_is_marked_and_removed_on_next_run(tmp_path, monkeypatch):
    server = Server(tmp_path, tmp_path / "respaldos")
    real = Path.unlink

    def locked(self, missing_ok=False):
        if self.suffix == ".bak":
            raise PermissionError("en uso")
        return real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", locked)
    result = server.run(["Base01", "Base02"])
    assert all(d["sourceReleased"] is False for d in result["databases"])
    marker = next(server.root.rglob(backup_module._CLEANUP_MARKER))
    assert json.loads(marker.read_text()) == {"files": ["Base01_2026-12-22.bak", "Base02_2026-12-22.bak"]}
    monkeypatch.setattr(Path, "unlink", real)
    server.run(["Base03"], run_id="run-2")
    for thread in threading.enumerate():
        if thread.name.startswith("dataexpress-cleanup"):
            thread.join(5)
    assert server.backups() == []


def test_already_compressed_backup_is_stored_without_recompressing(tmp_path):
    remote = tmp_path / "respaldos"
    server = Server(tmp_path, remote)

    def compressed(_c, _db, _t, path, **_k):
        path.write_bytes(os.urandom(2_000_000))
        return "restore_verifyonly"

    server.executor._backup_database = compressed
    path = server.run(["Base01"])["databases"][0]["transfer"]["path"]
    with zipfile.ZipFile(path) as archive:
        assert archive.getinfo("Base01_2026-12-22.bak").compress_type == zipfile.ZIP_STORED
        assert archive.testzip() is None
    repetitive = Server(tmp_path, remote, "OTRO").run(["Base02"])["databases"][0]["transfer"]
    assert repetitive["sizeBytes"] < 50_000


def test_archive_names():
    assert archive_name("Hotel", "2026-12-22", "020000", "full") == "Hotel_2026-12-22_020000.zip"
    assert archive_name("Hotel", "2026-12-22", "020000", "log") == "Hotel_2026-12-22_020000_LOG.zip"
    with pytest.raises(BackupError):
        archive_name("Hotel", "2026-12-22", "020000", "otro")


# ─────────────── SFTP real en localhost ───────────────
@pytest.fixture
def sftp(tmp_path):
    paramiko = pytest.importorskip("paramiko")
    share = tmp_path / "sftp"
    share.mkdir()
    commands: list[str] = []
    allow_exec = {"on": False}

    class Handle(paramiko.SFTPHandle):
        def stat(self):
            return paramiko.SFTPAttributes.from_stat(os.fstat(self.readfile.fileno()))

    class Files(paramiko.SFTPServerInterface):
        def _p(self, path):
            return str(share) + self.canonicalize(path)

        def _do(self, action):
            try:
                action()
                return paramiko.SFTP_OK
            except OSError as exc:
                return paramiko.SFTPServer.convert_errno(exc.errno)

        def stat(self, path):
            try:
                return paramiko.SFTPAttributes.from_stat(os.stat(self._p(path)))
            except OSError as exc:
                return paramiko.SFTPServer.convert_errno(exc.errno)

        lstat = stat

        def open(self, path, flags, _attr):
            try:
                fd = os.open(self._p(path), flags | getattr(os, "O_BINARY", 0), 0o666)
            except OSError as exc:
                return paramiko.SFTPServer.convert_errno(exc.errno)
            stream = os.fdopen(fd, "wb" if flags & os.O_WRONLY else "rb")
            handle = Handle(flags)
            handle.readfile = handle.writefile = stream
            return handle

        def mkdir(self, path, _attr):
            return self._do(lambda: os.mkdir(self._p(path)))

        def remove(self, path):
            return self._do(lambda: os.remove(self._p(path)))

        def rename(self, old, new):
            return self._do(lambda: os.rename(self._p(old), self._p(new)))

    class Auth(paramiko.ServerInterface):
        def check_channel_request(self, *_a):
            return paramiko.OPEN_SUCCEEDED

        def check_channel_exec_request(self, channel, command):
            commands.append(command.decode())
            if not allow_exec["on"]:
                return False

            def answer():
                path = shlex.split(command.decode())[-1]
                digest = hashlib.sha256(Path(str(share) + path).read_bytes()).hexdigest()
                channel.sendall(f"{'0' * 64 if allow_exec.get('lie') else digest}  {path}\n".encode())
                channel.send_exit_status(0)
                channel.close()

            threading.Timer(0.05, answer).start()
            return True

        def check_auth_publickey(self, *_a):
            return paramiko.AUTH_SUCCESSFUL

        def get_allowed_auths(self, _u):
            return "publickey"

    host_key, user_key = paramiko.RSAKey.generate(2048), paramiko.RSAKey.generate(2048)
    listener = socket.create_server(("127.0.0.1", 0))
    transports = []

    def serve():
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            transport = paramiko.Transport(client)
            transports.append(transport)
            transport.add_server_key(host_key)
            transport.set_subsystem_handler("sftp", paramiko.SFTPServer, Files)
            transport.start_server(server=Auth())

    threading.Thread(target=serve, daemon=True).start()
    key_file = tmp_path / "id"
    user_key.write_private_key_file(str(key_file))
    fingerprint = base64.b64encode(hashlib.sha256(host_key.asbytes()).digest()).decode()
    yield share, {
        "id": "red", "type": "sftp", "host": "127.0.0.1", "port": listener.getsockname()[1], "username": "u",
        "privateKey": key_file.read_text(), "hostKeySha256": f"SHA256:{fingerprint}", "path": "/respaldos/ti", "_exec": allow_exec, "_commands": commands,
    }
    listener.close()
    for transport in transports:
        transport.close()


def test_streams_zip_over_real_sftp_without_overwriting(tmp_path, sftp):
    share, destination = sftp
    server = Server(tmp_path, tmp_path / "sin-uso", bytes_per_db=3_000_000)
    server.executor._open_target = lambda _d: open_sftp_target(destination)
    for run in ("run-1", "run-2"):
        result = server.run(["Base01", "Base02"], run_id=run)
        assert result["failures"] == []
    base = "respaldos/ti/SRV132/2026-12-22/"
    assert zips(share) == [
        base + "Base01_2026-12-22_020000.zip", base + "Base01_2026-12-22_020000_2.zip",
        base + "Base02_2026-12-22_020000.zip", base + "Base02_2026-12-22_020000_2.zip",
    ]
    for name in zips(share):
        with zipfile.ZipFile(share / name) as archive:
            assert archive.testzip() is None
    assert server.backups() == [] and not list(share.rglob("*.part"))


def test_sftp_rejects_unexpected_host_key(sftp):
    _share, destination = sftp
    with pytest.raises(DeliveryError) as rejected:
        open_sftp_target({**destination, "hostKeySha256": "SHA256:" + "A" * 43})
    assert rejected.value.code == "SFTP_HOST_KEY_MISMATCH"
    assert SftpTarget.kind == "sftp"


# ─────────────── Tamaño de las bases para el panel ───────────────
class _Catalog:
    def __init__(self, names, sizes):
        self.names, self.sizes = names, sizes

    def execute(self, sql):
        if "sys.databases" in sql:
            return _Rows([(name,) for name in self.names])
        assert "sys.master_files" in sql and "type <> 1" in sql  # sin el log
        if isinstance(self.sizes, Exception):
            raise self.sizes
        return _Rows(list(self.sizes.items()))


def _list(names, sizes):
    executor = BackupExecutor(
        sql_profiles=({"id": "sql"},), connect=lambda _p: contextlib.nullcontext(_Catalog(names, sizes))
    )
    return executor.list_databases("sql")


def test_database_list_includes_data_size():
    result = _list(["Chica", "Grande", "SinPermiso"], {"Grande": 250 * 1024**3, "Chica": 8192})
    assert result["databases"] == ["Chica", "Grande", "SinPermiso"]
    assert result["databaseDetails"] == [
        {"name": "Chica", "sizeBytes": 8192},
        {"name": "Grande", "sizeBytes": 250 * 1024**3},
        {"name": "SinPermiso", "sizeBytes": None},
    ]


def test_database_list_survives_without_permission_and_stays_small():
    result = _list(["A"], RuntimeError("permission denied"))
    assert result["databaseDetails"] == [{"name": "A", "sizeBytes": None}]
    names = [f"Base_de_datos_con_nombre_largo_{i:05}" for i in range(2000)]
    assert len(json.dumps(_list(names, dict.fromkeys(names, 10**12)))) < 256 * 1024
    assert "databaseDetails" not in _list([*names, "una_mas"], {})


# ─────────────── Comprobación en el servidor de respaldos ───────────────
@pytest.fixture
def small_files(monkeypatch):
    monkeypatch.setattr(delivery_module, "REMOTE_VERIFY_MIN_BYTES", 1)
    monkeypatch.setattr(delivery_module, "_unresponsive", {})


def _count_reads(target):
    """Bytes leídos de vuelta por la red."""
    read = []
    original = target.open_read

    def counted(path):
        stream = original(path)
        inner = stream.read

        class Proxy:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                stream.close()

            def read(self, *args):
                data = inner(*args)
                read.append(len(data))
                return data

            def __getattr__(self, name):
                return getattr(stream, name)

        return Proxy()

    target.open_read = counted
    return read


def test_sftp_hash_is_computed_on_the_server(tmp_path, sftp, small_files):
    share, destination = sftp
    destination["_exec"]["on"] = True
    server = Server(tmp_path, tmp_path / "sin-uso", bytes_per_db=3_000_000)

    def random_bak(_c, _db, _t, path, **_k):
        path.write_bytes(os.urandom(3_000_000))
        return "restore_verifyonly"

    server.executor._backup_database = random_bak
    reads = []

    def opened(_d):
        target = open_sftp_target(destination)
        reads.append(_count_reads(target))
        return target

    server.executor._open_target = opened
    transfer = server.run(["Base01"])["databases"][0]["transfer"]
    assert transfer["verifiedAt"] == "destination"
    assert sum(reads[0]) < 100_000  # solo el índice del ZIP, no los 3 MB
    assert destination["_commands"][0].startswith("sha256sum -- ")
    assert hashlib.sha256((share / transfer["path"].lstrip("/")).read_bytes()).hexdigest() == transfer["sha256"]


@pytest.mark.parametrize("mode", [{"on": False}, {"on": True, "lie": True}])
def test_sftp_falls_back_to_reading_when_server_hash_is_missing_or_different(tmp_path, sftp, small_files, mode):
    _share, destination = sftp
    destination["_exec"].update(mode)
    server = Server(tmp_path, tmp_path / "sin-uso")
    server.executor._open_target = lambda _d: open_sftp_target(destination)
    result = server.run(["Base01"])
    assert result["failures"] == [] and result["databases"][0]["transfer"]["verifiedAt"] == "network"


WATCHER = Path(__file__).resolve().parents[1] / "installer" / "Watch-BackupVerification.ps1"


@pytest.fixture
def smb(tmp_path):
    """Carpeta compartida real de este equipo (\\\\localhost\\C$) con el comprobador en marcha."""
    if sys.platform != "win32":
        pytest.skip("requiere Windows")
    local = tmp_path / "respaldos"
    (local / delivery_module.VERIFY_FOLDER).mkdir(parents=True)
    unc = Path(f"\\\\localhost\\{local.drive[0]}$") / local.relative_to(local.anchor)
    if not unc.exists():
        pytest.skip("sin acceso a la carpeta administrativa")
    watcher = subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(WATCHER), "-Root", str(local),
         "-PollMilliseconds", "200", "-StopAfterSeconds", "60"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    yield local, unc
    watcher.kill()
    watcher.wait()


def test_real_smb_share_is_verified_by_the_backup_server(tmp_path, smb, small_files):
    local, unc = smb
    server = Server(tmp_path, unc)
    reads = []

    def opened(_d):
        target = FolderTarget(unc, "smb")
        reads.append(_count_reads(target))
        return target

    server.executor._open_target = opened

    def random_bak(_c, _db, _t, path, **_k):
        path.write_bytes(os.urandom(3_000_000))
        return "restore_verifyonly"

    server.executor._backup_database = random_bak
    result = server.run(["Base01", "Hotel_Ñandu".replace("Ñ", "N"), "Base03"])
    assert result["failures"] == []
    assert {d["transfer"]["verifiedAt"] for d in result["databases"]} == {"destination"}
    assert all(sum(item) < 100_000 for item in reads)
    assert not list((local / delivery_module.VERIFY_FOLDER).iterdir())  # sin solicitudes olvidadas
    for item in result["databases"]:
        assert hashlib.sha256(Path(item["transfer"]["path"]).read_bytes()).hexdigest() == item["transfer"]["sha256"]


def test_verifier_only_reads_part_files_inside_the_folder(tmp_path, smb):
    local, _unc = smb
    (tmp_path / "secreto.part").write_text("fuera")
    (local / "respaldo.zip").write_text("zip")
    (local / "ok.part").write_bytes(b"hola")
    queue = local / delivery_module.VERIFY_FOLDER
    cases = {"a": "../secreto.part", "b": str(tmp_path / "secreto.part"), "c": "respaldo.zip", "d": "no-existe.part", "e": "ok.part"}
    for name, path in cases.items():
        (queue / f"{name}.json").write_text(json.dumps({"version": 1, "status": "pending", "path": path, "size": 4}))
    (queue / "basura.json").write_text("{no es json")

    def answers():
        try:
            return {n: json.loads((queue / f"{n}.json").read_text()) for n in cases}
        except (OSError, ValueError):
            return {}

    assert _until(lambda: answers() and all(a["status"] in {"done", "error"} for a in answers().values()), 20)
    result = answers()
    assert [result[n]["status"] for n in "abcde"] == ["error", "error", "error", "error", "done"]
    assert result["e"]["sha256"] == hashlib.sha256(b"hola").hexdigest() and "sha256" not in result["a"]


def test_smb_falls_back_when_verifier_is_missing_dead_or_wrong(tmp_path, small_files, monkeypatch):
    remote = tmp_path / "respaldos"
    result = Server(tmp_path, remote).run(["Base01"], run_id="sin-comprobador")
    assert result["databases"][0]["transfer"]["verifiedAt"] == "network"

    queue = remote / delivery_module.VERIFY_FOLDER
    queue.mkdir()
    monkeypatch.setattr(delivery_module, "_VERIFIER_FIRST_WAIT", 0.6)
    started = time.monotonic()
    result = Server(tmp_path, remote).run([f"Base{i}" for i in range(5)], run_id="apagado")
    assert {d["transfer"]["verifiedAt"] for d in result["databases"]} == {"network"}
    assert time.monotonic() - started < 3  # solo espera una vez, no en cada base
    assert not list(queue.iterdir())

    delivery_module._unresponsive.clear()
    stop = threading.Event()

    def liar():
        while not stop.wait(0.05):
            for path in queue.glob("*.json"):
                with contextlib.suppress(OSError, ValueError):
                    request = json.loads(path.read_text())
                    path.write_text(json.dumps({"status": "done", "beat": 1, "size": request["size"], "sha256": "0" * 64}))

    thread = threading.Thread(target=liar)
    thread.start()
    result = Server(tmp_path, remote).run(["Base09"], run_id="equivocado")
    stop.set()
    thread.join()
    assert result["databases"][0]["transfer"]["verifiedAt"] == "network" and result["failures"] == []

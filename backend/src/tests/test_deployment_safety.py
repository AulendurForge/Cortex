"""Exercise database configuration and staging without access to a Docker socket."""
import io
import secrets
import tarfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.engine import make_url

from src.config import Settings
from src.services import deployment_manager as deployment
from src.services.migrations import _alembic_config


def test_password_roundtrip_in_alembic():
    password = secrets.token_hex(16) + "@ /#%:"
    settings = Settings(DATABASE_URL="", POSTGRES_PASSWORD=password, POSTGRES_HOST="db")
    url = make_url(_alembic_config(settings.DATABASE_URL).get_main_option("sqlalchemy.url"))
    assert url.password == password and url.host == "db"
    assert password not in repr(settings)


def test_explicit_database_url_wins():
    url = "postgresql+asyncpg://user@db:5432/app"
    assert Settings(DATABASE_URL=url).DATABASE_URL == url


@pytest.mark.parametrize("upload_ok,sql_ok", [(True, True), (True, False), (False, False)])
async def test_private_staging_and_cleanup(tmp_path, monkeypatch, upload_ok, sql_ok):
    pg = Mock()
    directory = "/var/run/postgresql/cortex-restore.1234567890"
    sql = b"\\restrict testkey\nSELECT 1;\n\\unrestrict testkey\n"
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "cortex.sql").write_bytes(sql)
    job = deployment.DeploymentJob("test", "pending", 0, output_dir=str(tmp_path))
    monkeypatch.setitem(deployment._JOBS, job.id, job)
    monkeypatch.setattr(deployment, "_find_postgres_container", lambda: pg)

    def execute(args, **kwargs):
        if args[0] == "mktemp":
            return SimpleNamespace(exit_code=0, output=directory.encode())
        return SimpleNamespace(exit_code=int("-f" in args and not sql_ok), output=b"")

    pg.exec_run.side_effect = execute
    pg.put_archive.return_value = upload_ok
    await deployment._run_database_restore_job(job_id=job.id, backup_first=False, drop_existing=True)
    assert job.status == ("completed" if sql_ok else "failed")
    dest, payload = pg.put_archive.call_args.args
    assert dest == directory
    with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
        member, = archive.getmembers()
        assert member.name == "cortex_restore.sql" and member.mtime > 0
        assert archive.extractfile(member).read() == sql
    commands = [call.args[0] for call in pg.exec_run.call_args_list]
    assert ["rm", "-rf", "--", directory] in commands
    assert any(cmd[0] == "psql" for cmd in commands) == upload_ok


def test_invalid_directory_never_reaches_cleanup():
    pg = Mock()
    pg.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"/unexpected")
    with pytest.raises(RuntimeError):
        deployment._restore_directory(pg)
    pg.exec_run.assert_called_once()

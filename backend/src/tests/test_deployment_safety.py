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


@pytest.mark.parametrize("failure", [None, "upload", "drop", "restore", "cleanup"])
async def test_private_staging_and_cleanup(tmp_path, monkeypatch, failure):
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
        failed = (
            (failure == "drop" and "-c" in args and "DROP TABLE" in args[-1])
            or (failure == "restore" and "-f" in args)
            or (failure == "cleanup" and args[0] == "rm")
        )
        return SimpleNamespace(exit_code=int(failed), output=b"")

    pg.exec_run.side_effect = execute
    pg.put_archive.return_value = failure != "upload"
    await deployment._run_database_restore_job(job_id=job.id, backup_first=False, drop_existing=True)
    assert job.status == ("completed" if failure in (None, "cleanup") else "failed")
    dest, payload = pg.put_archive.call_args.args
    assert dest == directory
    with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
        member, = archive.getmembers()
        assert member.name == "cortex_restore.sql" and member.mtime > 0
        assert archive.extractfile(member).read() == sql
    commands = [call.args[0] for call in pg.exec_run.call_args_list]
    assert ["rm", "-rf", "--", directory] in commands
    assert any(cmd[0] == "psql" for cmd in commands) == (failure != "upload")
    assert any("-f" in cmd and cmd[0] == "psql" for cmd in commands) == (failure not in ("upload", "drop"))
    assert any("failed to remove" in entry for entry in job.logs) == (failure == "cleanup")


def test_invalid_directory_never_reaches_cleanup():
    pg = Mock()
    pg.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"/unexpected")
    with pytest.raises(RuntimeError):
        deployment._restore_directory(pg)
    pg.exec_run.assert_called_once()


@pytest.mark.parametrize("available", [None, False, True])
async def test_dry_run_reports_cache_state_without_launch(monkeypatch, available):
    from unittest.mock import AsyncMock

    from docker.errors import DockerException
    from src.routes import models
    from src.services import config_validator

    adapter = Mock()
    adapter.validate.return_value = []
    adapter.image.return_value = "test-image"
    plan = adapter.plan.return_value
    plan.redacted_args.return_value = ["serve", "preview"]
    plan.redacted_env.return_value = {}
    monkeypatch.setattr(models, "get_adapter", lambda name: adapter)
    monkeypatch.setattr(config_validator, "validate_model_config", AsyncMock(
        return_value=config_validator.DryRunResult(valid=True, warnings=[])
    ))
    probe = Mock(return_value=available)
    if available is None:
        probe.side_effect = DockerException("engine disconnected")
    monkeypatch.setattr(models.dm, "image_is_cached", probe)
    result = await models._dry_run(SimpleNamespace(engine_type="llamacpp"))
    probe.assert_called_once_with("test-image")
    assert result["command"] == ["serve", "preview"]
    assert result["image_cached"] is available
    if available is True:
        assert result["warnings"] == []
    else:
        warning, = result["warnings"]
        assert warning["category"] == "image"
        assert warning["title"] == ("Image status unknown" if available is None else "Engine image not cached")

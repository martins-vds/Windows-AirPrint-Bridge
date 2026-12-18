"""Configuration persistence and recoverable filesystem/input failures."""

import json
import logging
import os
import subprocess
import sys
from contextlib import closing

import pytest

from airprint import settings
from airprint.limits import ResourceLimits


def test_missing_configuration_is_created_and_can_be_edited(printer_system, caplog):
    caplog.set_level("DEBUG")
    config = printer_system[2]
    config.unlink()
    defaults = settings.load_config()
    assert json.loads(config.read_text()) == defaults
    assert any(
        str(config) in record.getMessage() and "creat" in record.getMessage().casefold() for record in caplog.records
    )
    caplog.clear()
    config.write_text('{"printer_name": "Office", "max_render_dpi": 600, "extension": true}')
    loaded = settings.load_config()
    assert loaded == {**defaults, "printer_name": "Office", "max_render_dpi": 600, "extension": True}
    assert any(
        str(config) in record.getMessage()
        and all(value in record.getMessage().casefold() for value in ("office", "600", "extension", "true"))
        for record in caplog.records
    )


def test_utf8_printer_names_do_not_depend_on_the_process_locale(printer_system):
    config = printer_system[2]
    config.write_text('{"printer_name": "Caf\u00e9"}', encoding="utf-8")
    assert settings.load_config()["printer_name"] == "Caf\u00e9"
    script = (
        "import json,sys\n"
        "from pathlib import Path\n"
        "from airprint import settings\n"
        "settings.CONFIG_FILE=Path(sys.argv[1])\n"
        "print(json.dumps(settings.load_config()['printer_name']))"
    )
    environment = {
        **os.environ,
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
    }
    result = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", script, str(config)],
        env=environment,
        capture_output=True,
        encoding="ascii",
        check=True,
        timeout=5,
    )
    assert json.loads(result.stdout) == "Caf\u00e9"


@pytest.mark.parametrize("contents", ["{", "[]", "null", "42"])
def test_invalid_configuration_reports_failure_and_returns_independent_defaults(printer_system, contents, caplog):
    config = printer_system[2]
    config.write_text(contents)
    first = settings.load_config()
    first["printer_name"] = "Changed by caller"
    assert settings.load_config()["printer_name"] == ""
    assert "failed to load config.json" in caplog.text.casefold()
    assert config.read_text() == contents


@pytest.mark.parametrize("existing", [False, True])
def test_unreadable_or_unwritable_path_reports_failure_and_preserves_defaults(printer_system, existing, caplog):
    config = printer_system[2]
    config.unlink()
    if existing:
        config.mkdir()
    else:
        settings.CONFIG_FILE = config / "missing-parent" / "config.json"
    assert settings.load_config()["max_render_dpi"] == 300
    assert "config.json" in caplog.text
    errors = [record for record in caplog.records if record.exc_info]
    assert len(errors) == 1
    error = errors[0]
    assert error.exc_info is not None and isinstance(error.exc_info[1], OSError)
    assert error.exc_info[1].filename == str(settings.CONFIG_FILE)
    assert ("load" if existing else "create") in error.getMessage().casefold()
    if not existing:
        assert str(settings.CONFIG_FILE) in error.getMessage()


@pytest.mark.parametrize(
    "name",
    [
        "max_request_bytes",
        "max_request_workers",
        "max_raster_bytes",
        "log_max_bytes",
        "log_backup_count",
        "max_tracked_jobs",
        "max_job_metadata_bytes",
        "max_staged_bytes",
        "multi_operation_timeout_seconds",
        "finished_retention_minutes",
    ],
)
@pytest.mark.parametrize("invalid", [True, 1.5, "2", None, 0, -1])
def test_invalid_integer_resource_policies_fail_explicitly(name, invalid):
    with pytest.raises(ValueError, match=name) as error:
        ResourceLimits.from_config({name: invalid})
    assert repr(invalid) in str(error.value)


def test_an_unrepresentable_ipp_timeout_is_rejected_as_invalid_configuration():
    with pytest.raises(ValueError, match="multi_operation_timeout_seconds") as error:
        ResourceLimits.from_config({"multi_operation_timeout_seconds": 2147483648})
    assert "2147483647" in str(error.value) and "2147483648" in str(error.value)


@pytest.mark.parametrize("invalid", [True, "2", None, 0, -1, float("inf"), float("-inf"), float("nan")])
def test_invalid_socket_timeout_fails_explicitly(invalid):
    with pytest.raises(ValueError, match="socket_timeout_seconds") as error:
        ResourceLimits.from_config({"socket_timeout_seconds": invalid})
    assert repr(invalid) in str(error.value)


@pytest.mark.parametrize("reconfigured", [False, True])
def test_logging_rotates_with_retention_and_releases_file_handles(tmp_path, monkeypatch, reconfigured):
    path = tmp_path / "bridge.log"
    limits = ResourceLimits.from_config({"log_max_bytes": 220, "log_backup_count": 2})
    initial = ResourceLimits() if reconfigured else limits
    with closing(settings.create_log_handler(str(path), initial)) as handler:
        assert not path.exists()
        if reconfigured:
            monkeypatch.setattr(settings, "_file_handler", handler)
            settings.configure_logging(limits)
        logger = logging.Logger("rotation", level=logging.DEBUG)
        logger.addHandler(handler)
        for number in range(8):
            logger.debug("record%02d caf\u00e9 %s", number, "x" * 80)
        stream = handler.stream
        assert stream is not None and not stream.closed
    assert stream.closed
    files = sorted(tmp_path.iterdir())
    assert [file.name for file in files] == ["bridge.log", "bridge.log.1", "bridge.log.2"]
    contents = "\n".join(file.read_text(encoding="utf-8") for file in files)
    for number in range(8):
        assert (f"record{number:02d}" in contents) == (number >= 5)
    assert "caf\u00e9" in contents
    for file in files:
        assert file.stat().st_size <= 220
        file.rename(file.with_suffix(file.suffix + ".released"))

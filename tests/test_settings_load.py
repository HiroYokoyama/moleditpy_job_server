import json
import logging
from dataclasses import asdict

from job_server.settings import Settings


def test_unknown_keys_are_ignored_with_a_warning(tmp_path, caplog):
    # A settings file written by a newer version, read after a downgrade.
    path = tmp_path / "settings.json"
    saved = asdict(Settings(data_dir=str(tmp_path / "data"), cpus=3))
    path.write_text(json.dumps({**saved, "future_option": 5}), encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        settings = Settings.load(path)
    assert settings.cpus == 3
    assert not hasattr(settings, "future_option")
    assert "future_option" in caplog.text

"""Shared fixtures. Tests never touch the user's real presets or saved printers."""

import pytest

from bambu_cli import config, profiles


@pytest.fixture(autouse=True)
def own_config(tmp_path_factory, monkeypatch):
    folder = tmp_path_factory.mktemp("config")
    monkeypatch.setattr(config, "CONFIG_DIR", folder)
    monkeypatch.setattr(config, "CONFIG_FILE", folder / "printers.json")


@pytest.fixture
def no_user_presets(monkeypatch):
    monkeypatch.setattr(profiles, "user_roots", lambda: [])
    profiles.reload()
    yield
    profiles.reload()

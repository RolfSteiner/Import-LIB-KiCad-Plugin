from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.KiCadSettingsPaths import KiCadApp, KiCadSettingsPaths


@pytest.mark.parametrize(("minor", "expected"), [(99, "10.99"), (5, "10.0")])
def test_ipc_uses_settings_of_connected_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, minor: int, expected: str
) -> None:
    for version in ("10.0", "10.99"):
        (tmp_path / version).mkdir()
    monkeypatch.setattr(
        KiCadSettingsPaths, "find_actual_settings_path", staticmethod(lambda: tmp_path / "10.0")
    )
    monkeypatch.setattr(
        KiCadSettingsPaths, "get_default_settings_path", staticmethod(lambda: tmp_path)
    )
    monkeypatch.setattr(KiCadApp, "_load_ipc_project_info", lambda self: None)

    def connect(self: KiCadApp) -> bool:
        version = SimpleNamespace(major=10, minor=minor, patch=0, full_version="")
        self.kicad_ipc = SimpleNamespace(get_version=lambda: version)
        self.kipy_errors = object()
        return True

    monkeypatch.setattr(KiCadApp, "_try_init_ipc", connect)

    assert KiCadApp().settings_path == tmp_path / expected


@pytest.fixture
def app_without_editor(monkeypatch: pytest.MonkeyPatch) -> KiCadApp:
    """KiCad with only the project window open: it cannot list open documents."""

    def no_handler(doc_type: int) -> None:
        raise RuntimeError("no handler available for request of type GetOpenDocuments")

    app = KiCadApp.__new__(KiCadApp)
    app.connection_type = "IPC"
    app.kicad_ipc = SimpleNamespace(get_open_documents=no_handler)
    app.kipy_errors = object()
    monkeypatch.setattr(KiCadApp, "_kicad_parent_environment", staticmethod(lambda: None))
    monkeypatch.setattr(KiCadApp, "_find_project_via_process_args", staticmethod(lambda: None))
    monkeypatch.delenv("KIPRJMOD", raising=False)
    return app


def make_project(path: Path) -> str:
    path.mkdir()
    (path / f"{path.name}.kicad_pro").touch()
    return str(path)


def test_project_from_inherited_environment(
    app_without_editor: KiCadApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project(tmp_path / "board")
    monkeypatch.setenv("KIPRJMOD", project)

    app_without_editor.refresh_project_info()

    assert app_without_editor.get_project_dir() == project


def test_running_kicad_beats_environment_from_plugin_start(
    app_without_editor: KiCadApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = make_project(tmp_path / "current")
    monkeypatch.setenv("KIPRJMOD", make_project(tmp_path / "old"))
    monkeypatch.setattr(
        KiCadApp, "_kicad_parent_environment", staticmethod(lambda: {"KIPRJMOD": current})
    )

    app_without_editor.refresh_project_info()

    assert app_without_editor.get_project_dir() == current


def test_environment_without_project_is_ignored(
    app_without_editor: KiCadApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for value in ("", str(tmp_path), str(tmp_path / "missing")):
        monkeypatch.setenv("KIPRJMOD", value)
        app_without_editor.refresh_project_info()
        assert app_without_editor.get_project_dir() is None

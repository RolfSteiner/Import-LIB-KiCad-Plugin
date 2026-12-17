"""The destination logic of the import window, without creating a window or a real backend."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from threading import Event, RLock, Thread
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("wx")

from plugins import KiCadImport, impart_action  # noqa: E402
from plugins.impart_action import ImpartBackend, ImpartFrontend  # noqa: E402
from plugins.KiCad_Settings import KiCad_Settings  # noqa: E402
from plugins.KiCadImport import LibImporter  # noqa: E402

LOCATOR = "https://example.com/team/parts.git"


class Frontend(ImpartFrontend):
    """The frontend logic with the window and its widgets replaced."""

    def __init__(self, backend: Any, project: str | None) -> None:
        self.backend = backend
        self.kicad_project = project
        self.project_detected_by_kicad = False
        self.team_link = impart_action.TeamLink()
        self._last_destination = None
        self._last_note = ""
        self.m_checkBoxSingleLib = SimpleNamespace(IsChecked=lambda: False)
        self.m_overwrite = SimpleNamespace(IsChecked=lambda: False)
        self.picker = SimpleNamespace(path="", GetPath=lambda: self.picker.path)
        self.m_dirPicker_sourcepath = SimpleNamespace(GetPath=lambda: "")
        self.m_dirPicker_librarypath = self.picker

    def _save_settings(self) -> None:
        pass

    def _update_library_picker(self) -> None:
        pass

    def _stop_import(self) -> None:
        self.backend.run_thread = False


class Config:
    def __init__(self, dest: Path) -> None:
        self.dest = str(dest)

    def get_DEST_PATH(self) -> str:
        return self.dest

    def set_DEST_PATH(self, path: str) -> None:
        self.dest = path

    def get_SRC_PATH(self) -> str:
        return ""

    def set_SRC_PATH(self, path: str) -> None:
        pass


class World:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path / "team-libraries"
        (self.root / ".kicad").mkdir(parents=True)
        (self.root / "parts").mkdir()
        (self.root / ".kicad" / "parts.json").write_text(
            json.dumps({"locator": LOCATOR, "libraries": []})
        )
        self.settings_dir = tmp_path / "settings" / "10.99"
        self.settings_dir.mkdir(parents=True)
        self.set_variable(str(self.root))
        self.project = tmp_path / "proj"
        self.project.mkdir()
        self.link_project(self.project)
        self.picked = tmp_path / "picked"
        self.picked.mkdir()
        self.detected: str | None = None
        self.global_dest = tmp_path / "global"
        self.global_dest.mkdir()
        monkeypatch.setattr(KiCadImport, "cli", None)
        monkeypatch.setattr(impart_action.KiCadApp, "_kicad_parent_environment", lambda: None)
        importer = LibImporter()
        importer.print = lambda txt: None  # type: ignore[method-assign]
        self.messages: list[str] = []
        self.backend = SimpleNamespace(
            kicad_settings=KiCad_Settings(str(self.settings_dir)),
            kicad_app=SimpleNamespace(
                refresh_project_info=lambda: None,
                get_project_dir=lambda: self.detected,
                project_name=None,
            ),
            config=Config(self.global_dest),
            importer=importer,
            folder_handler=SimpleNamespace(known_files=set()),
            print_to_buffer=lambda *a: self.messages.extend(str(m) for m in a),
            local_lib=False,
            run_thread=False,
            import_lock=RLock(),
            compress_models=False,
            team_library=None,
            overwrite_import=False,
            files_imported=False,
            imported_into=set(),
        )
        self.backend.note_import = lambda: ImpartBackend.note_import(self.backend)
        self.frontend = Frontend(self.backend, str(self.project))

    def set_variable(self, value: str) -> None:
        data = {"environment": {"vars": {"KICAD_TEAM_LIBRARIES": value}}}
        (self.settings_dir / "kicad_common.json").write_text(json.dumps(data))

    def link_project(self, folder: Path, locator: str = LOCATOR) -> None:
        link = {"workspace": {"library_sources": [{"locator": locator, "name": "parts"}]}}
        (folder / "board.kicad_pro").write_text(json.dumps(link))

    @property
    def importer(self) -> LibImporter:
        return self.backend.importer  # type: ignore[no-any-return]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


def test_sequence_team_then_save_local_then_team(world: World) -> None:
    frontend, importer = world.frontend, world.importer

    assert frontend._update_backend_settings()
    assert importer.DEST_PATH == world.root / "parts"
    assert importer.KICAD_3RD_PARTY_LINK == "${KICAD_TEAM_LIBRARIES}/parts"
    assert importer.force_lf and world.backend.team_library.name == "parts"

    world.backend.local_lib = True
    assert frontend._update_backend_settings()
    assert importer.DEST_PATH == world.project
    assert importer.KICAD_3RD_PARTY_LINK == "${KIPRJMOD}"
    assert not importer.force_lf and world.backend.team_library is None

    world.backend.local_lib = False
    assert frontend._update_backend_settings()
    assert importer.DEST_PATH == world.root / "parts" and importer.force_lf
    assert world.backend.config.dest == str(world.global_dest)


def test_unusable_destination_stops_auto_import_and_keeps_state(world: World) -> None:
    frontend, importer = world.frontend, world.importer
    assert frontend._update_backend_settings()
    world.backend.run_thread = True
    (world.root / ".kicad" / "parts.json").unlink()

    assert not frontend._update_backend_settings()

    assert not world.backend.run_thread
    assert "Automatic import was stopped" in world.messages[-1]
    assert "Nothing was imported" in world.messages[-1]
    assert importer.DEST_PATH == world.root / "parts"  # never half way to something else


def test_unusable_destination_without_auto_import_has_no_stop_text(world: World) -> None:
    (world.root / ".kicad" / "parts.json").unlink()

    assert not world.frontend._update_backend_settings()

    assert "Automatic import" not in world.messages[-1]


def test_settings_are_not_reset_while_working_out_the_destination(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    frontend = world.frontend
    assert frontend._update_backend_settings()
    seen: list[Any] = []
    real = impart_action.resolve_destination

    def spy(*args: Any) -> Any:
        seen.append((world.backend.team_library, world.importer.force_lf))
        return real(*args)

    monkeypatch.setattr(impart_action, "resolve_destination", spy)
    frontend._update_backend_settings()

    assert seen[0][0] is not None and seen[0][1] is True


def test_global_branch_asks_kicad_even_after_a_manual_choice(world: World) -> None:
    frontend = world.frontend
    frontend.kicad_project = str(world.picked)
    frontend.project_detected_by_kicad = False
    world.detected = str(world.project)

    assert frontend._update_backend_settings()

    assert frontend.kicad_project == str(world.project)
    assert world.importer.DEST_PATH == world.root / "parts"


def test_manual_choice_stays_if_kicad_reports_nothing(world: World) -> None:
    frontend = world.frontend
    world.link_project(world.picked)
    frontend.kicad_project = str(world.picked)

    assert frontend._update_backend_settings()

    assert frontend.kicad_project == str(world.picked)


def test_dir_change_does_not_overwrite_the_global_destination_for_a_team_copy(
    world: World,
) -> None:
    frontend = world.frontend
    assert frontend._update_backend_settings()
    world.frontend.picker.path = str(world.root / "parts")
    event = SimpleNamespace(Skip=lambda: None)

    frontend.DirChange(event)  # type: ignore[arg-type]

    assert world.backend.config.dest == str(world.global_dest)


def test_closing_message_follows_where_the_files_went(world: World) -> None:
    backend = world.backend
    assert world.frontend._update_backend_settings()
    backend.note_import()  # imported into the team copy
    backend.local_lib = True  # the mode changes before the next check
    assert world.frontend._update_backend_settings()
    world.messages.clear()

    world.frontend._check_and_show_library_warnings()

    assert any("team library 'parts'" in m for m in world.messages)
    assert not any("reopen the project" in m for m in world.messages)
    assert not backend.files_imported and not backend.imported_into


def test_destination_info_does_not_cut_names_with_dots(world: World) -> None:
    world.frontend.team_link = impart_action.TeamLink(problem="The library 'a. b' is pinned. Fix.")

    mode, text = world.frontend._destination_info()

    assert mode == "Team Library (not usable)"
    assert "'a." not in text


def test_zip_import_into_existing_symdir_of_a_team_copy(world: World) -> None:
    symdir = world.root / "parts" / "Snapeda.kicad_symdir"
    symdir.mkdir()
    assert world.frontend._update_backend_settings()
    archive = world.root.parent / "part.zip"
    symbol = (
        '(kicad_symbol_lib (version 20211014) (generator test)\r\n  (symbol "PART" (in_bom yes)\r\n'
        '    (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27))))\r\n  )\r\n)\r\n'
    )
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("PART.kicad_sym", symbol)
        zf.writestr("foo.kicad_mod", '(footprint "foo"\r\n)\r\n')
        zf.writestr("part.step", "x")

    assert world.importer.import_all(archive) == ("OK",)

    assert [p.name for p in symdir.iterdir()] == ["PART.kicad_sym"]
    assert b"\r" not in (symdir / "PART.kicad_sym").read_bytes()
    assert not (world.root / "parts" / "Snapeda.kicad_sym").exists()
    footprint = (world.root / "parts" / "Snapeda.pretty" / "foo.kicad_mod").read_bytes()
    assert b"\r" not in footprint and b"${KICAD_TEAM_LIBRARIES}/parts/Snapeda.3dshapes" in footprint


def test_destination_changes_only_between_two_files(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    frontend, importer, backend = world.frontend, world.importer, world.backend
    assert frontend._update_backend_settings()
    started, finish = Event(), Event()

    def import_all(*args: Any, **kwargs: Any) -> tuple[str]:
        started.set()
        assert finish.wait(10)
        return ("OK",)

    monkeypatch.setattr(importer, "import_all", import_all)
    importing = Thread(target=ImpartBackend._import_single_file, args=(backend, "part.zip"))
    importing.start()
    assert started.wait(10)
    backend.local_lib = True
    switching = Thread(target=frontend._update_backend_settings)
    switching.start()
    switching.join(0.3)
    during = importer.DEST_PATH
    finish.set()
    importing.join(10)
    switching.join(10)

    assert during == world.root / "parts"
    assert importer.DEST_PATH == world.project
    assert backend.imported_into == {"parts"}

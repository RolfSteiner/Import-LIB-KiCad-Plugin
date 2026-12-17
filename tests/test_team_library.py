from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from plugins import KiCadImport, team_library
from plugins.atomic_file import to_lf
from plugins.KiCad_Settings import KiCad_Settings, find_library_prefix
from plugins.KiCadImport import LibImporter
from plugins.team_library import (
    TEAM_VAR,
    TeamLibrary,
    TeamLink,
    check_team_library,
    find_project_file,
    find_team_link,
    normalize_locator,
    resolve_destination,
    team_libraries_root,
)

LOCATOR = "https://example.com/team/parts.git"
VERSION = "10.99"


def snapshot(directory: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(path.relative_to(directory)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in directory.rglob("*")
        if path.is_file()
    }


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def source(locator: str = LOCATOR, **extra: Any) -> dict[str, Any]:
    return {"id": "project-side-id", "locator": locator, "name": "parts", "prefix": "", **extra}


def make_project(folder: Path, name: str = "board", sources: Any = None, **workspace: Any) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if sources is not None:
        data["workspace"] = {"library_sources": sources, **workspace}
    path = folder / f"{name}.kicad_pro"
    write_json(path, data)
    return path


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A folder with local copies of team libraries, with a copy of the library `parts`."""
    root = tmp_path / "team-libraries"
    (root / ".kicad").mkdir(parents=True)
    (root / "parts").mkdir()
    write_json(
        root / ".kicad" / "parts.json",
        {
            "locator": LOCATOR,
            "source": "manifest-side-id",
            "pinned": False,
            "prefix": "",
            "libraries": [
                {"nickname": "EasyEDA", "type": "symbol", "path": "EasyEDA.kicad_symdir"},
                {"nickname": "EasyEDA", "type": "footprint", "path": "EasyEDA.pretty"},
            ],
        },
    )
    return root


@pytest.fixture
def project(tmp_path: Path) -> Path:
    make_project(tmp_path / "proj", sources=[source()])
    return tmp_path / "proj"


@pytest.fixture
def settings_dir(tmp_path: Path) -> Path:
    (tmp_path / "settings").mkdir()
    return tmp_path / "settings"


def link_for(project: Path, root: Path, settings_dir: Path, name: str | None = "board") -> TeamLink:
    return find_team_link(str(project), name, {TEAM_VAR: str(root)}, VERSION, settings_dir)


@pytest.mark.parametrize(
    "variant",
    [
        "https://example.com/team/parts.git",
        "https://example.com/team/parts",
        "HTTPS://Example.com/team/parts.git/",
        "  https://example.com/team/parts.git  ",
    ],
)
def test_locator_variants_match(variant: str) -> None:
    assert normalize_locator(variant) == normalize_locator(LOCATOR)


def test_linked_project_uses_copy_and_ignores_ids(
    project: Path, root: Path, settings_dir: Path
) -> None:
    link = link_for(project, root, settings_dir)

    assert link.problem == "" and link.note == ""
    assert link.library is not None
    assert link.library.name == "parts" and link.library.path == root / "parts"
    assert link.library.libraries == {("EasyEDA", "symbol"), ("EasyEDA", "footprint")}
    dest = resolve_destination(False, str(project), link, "/global")
    assert dest == (root / "parts", "${KICAD_TEAM_LIBRARIES}/parts", link.library, "")


@pytest.mark.parametrize("content", ["{", "[]", '{"workspace": 3}', '{"workspace": {}}'])
def test_project_without_usable_link_is_not_linked(
    tmp_path: Path, root: Path, settings_dir: Path, content: str
) -> None:
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "board.kicad_pro").write_text(content)

    assert link_for(tmp_path / "proj", root, settings_dir) == TeamLink(root=root)


@pytest.mark.parametrize("sources", [[], "x", {"locator": LOCATOR}, [3], [{"locator": 3}]])
def test_wrong_library_sources_are_not_linked(
    tmp_path: Path, root: Path, settings_dir: Path, sources: Any
) -> None:
    make_project(tmp_path / "proj", sources=sources)

    assert link_for(tmp_path / "proj", root, settings_dir).library is None
    assert link_for(tmp_path / "proj", root, settings_dir).problem == ""


def test_no_project_is_not_linked(tmp_path: Path, root: Path, settings_dir: Path) -> None:
    assert find_team_link(None, None, {TEAM_VAR: str(root)}, VERSION, settings_dir).library is None
    assert link_for(tmp_path / "missing", root, settings_dir) == TeamLink(root=root)


def test_missing_copy_is_a_problem_naming_the_folder(
    project: Path, root: Path, settings_dir: Path
) -> None:
    (root / ".kicad" / "parts.json").unlink()

    link = link_for(project, root, settings_dir)

    assert link.library is None
    assert "no local copy" in link.problem and str(root) in link.problem
    assert TEAM_VAR in link.problem


def test_copy_without_folder_is_a_problem(project: Path, root: Path, settings_dir: Path) -> None:
    (root / "parts").rmdir()

    assert "no local copy" in link_for(project, root, settings_dir).problem


def test_pinned_copy_is_a_problem(project: Path, root: Path, settings_dir: Path) -> None:
    manifest = json.loads((root / ".kicad" / "parts.json").read_text())
    write_json(root / ".kicad" / "parts.json", {**manifest, "pinned": True})

    link = link_for(project, root, settings_dir)

    assert link.library is None and "pinned" in link.problem
    dest = resolve_destination(False, str(project), link, "/global")
    assert dest.path is None and dest.error == link.problem


@pytest.mark.parametrize("where", ["source", "manifest"])
def test_prefix_is_a_problem(tmp_path: Path, root: Path, settings_dir: Path, where: str) -> None:
    if where == "source":
        make_project(tmp_path / "proj", sources=[source(prefix="p_")])
    else:
        make_project(tmp_path / "proj", sources=[source()])
        manifest = json.loads((root / ".kicad" / "parts.json").read_text())
        write_json(root / ".kicad" / "parts.json", {**manifest, "prefix": "p_"})

    link = link_for(tmp_path / "proj", root, settings_dir)

    assert link.library is None and "prefix" in link.problem and "Save local" in link.problem


def test_bad_manifests_are_skipped(project: Path, root: Path, settings_dir: Path) -> None:
    (root / ".kicad" / "a.json").write_text("{")
    (root / ".kicad" / "b.json").write_text("[]")
    manifest = json.loads((root / ".kicad" / "parts.json").read_text())
    write_json(root / ".kicad" / "parts.json", {**manifest, "libraries": "x"})

    link = link_for(project, root, settings_dir)

    assert link.library is not None and link.library.libraries == frozenset()


@pytest.mark.parametrize(
    ("file", "setting"),
    [
        ("board.kicad_prl", {"disabled_here": True}),
        ("kicad_common.json", {"enable_integration": False}),
    ],
)
def test_disabled_gives_a_note_only(
    project: Path, root: Path, settings_dir: Path, file: str, setting: dict[str, bool]
) -> None:
    folder = project if file.endswith(".kicad_prl") else settings_dir
    write_json(folder / file, {"workspace": setting})

    link = link_for(project, root, settings_dir)

    assert link.library is None and link.problem == "" and "switched off" in link.note


def test_only_explicit_booleans_disable(project: Path, root: Path, settings_dir: Path) -> None:
    write_json(project / "board.kicad_prl", {"workspace": {"disabled_here": "yes"}})
    write_json(settings_dir / "kicad_common.json", {"workspace": {"enable_integration": 0}})

    assert link_for(project, root, settings_dir).library is not None


def test_several_sources_use_the_first(tmp_path: Path, root: Path, settings_dir: Path) -> None:
    make_project(
        tmp_path / "proj",
        sources=[source(), source("https://example.com/other.git", name="other")],
    )

    link = link_for(tmp_path / "proj", root, settings_dir)

    assert link.library is not None and link.library.name == "parts"
    assert "other" in link.note and "'parts'" in link.note


def test_find_project_file_prefers_the_name(tmp_path: Path) -> None:
    a = make_project(tmp_path, "a", sources=[])
    b = make_project(tmp_path, "b", sources=[])

    assert find_project_file(tmp_path, "b") == [b]
    assert find_project_file(tmp_path, "b.kicad_pro") == [b]
    assert find_project_file(tmp_path, "other") == [a, b]
    assert find_project_file(tmp_path, None) == [a, b]
    assert find_project_file(tmp_path / "missing", None) == []


def test_several_projects_with_same_link_use_the_first(
    tmp_path: Path, root: Path, settings_dir: Path
) -> None:
    make_project(tmp_path / "proj", "a", sources=[source()])
    make_project(tmp_path / "proj", "b", sources=[source("https://EXAMPLE.com/team/parts")])
    make_project(tmp_path / "proj", "c", sources=[])

    assert link_for(tmp_path / "proj", root, settings_dir, None).library is not None


def test_several_projects_with_different_links_are_ambiguous(
    tmp_path: Path, root: Path, settings_dir: Path
) -> None:
    make_project(tmp_path / "proj", "a", sources=[source()])
    make_project(tmp_path / "proj", "b", sources=[source("https://example.com/other.git")])

    link = link_for(tmp_path / "proj", root, settings_dir, None)

    assert link.library is None and "a.kicad_pro" in link.problem and "b.kicad_pro" in link.problem
    assert link_for(tmp_path / "proj", root, settings_dir, "a").library is not None


def test_several_projects_without_link_are_not_linked(
    tmp_path: Path, root: Path, settings_dir: Path
) -> None:
    make_project(tmp_path / "proj", "a")
    make_project(tmp_path / "proj", "b", sources=[])

    assert link_for(tmp_path / "proj", root, settings_dir, None).library is None


def test_root_comes_from_variable_or_default(
    tmp_path: Path, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = tmp_path / "docs"
    default = docs / "KiCad" / VERSION / "team-libraries"
    (default / ".kicad").mkdir(parents=True)
    monkeypatch.setattr(team_library, "_documents_dir", lambda: docs)

    assert team_libraries_root({TEAM_VAR: str(root)}, VERSION) == root
    assert team_libraries_root({}, VERSION) == default
    assert team_libraries_root({}, "9.0") is None
    assert team_libraries_root({}, None) is None
    # A variable that is set is the only place that is tried
    assert team_libraries_root({TEAM_VAR: str(tmp_path / "nowhere")}, VERSION) is None


def test_root_needs_the_kicad_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(team_library, "_documents_dir", lambda: tmp_path)
    (tmp_path / "plain").mkdir()

    assert team_libraries_root({TEAM_VAR: str(tmp_path / "plain")}, VERSION) is None


def test_root_without_copies_gives_a_problem_naming_the_default(
    project: Path, tmp_path: Path, settings_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(team_library, "_documents_dir", lambda: tmp_path / "docs")

    link = find_team_link(str(project), "board", {}, VERSION, settings_dir)

    assert link.root is None and "no local copy" in link.problem
    assert str(tmp_path / "docs") in link.problem


def test_unreadable_folders_do_not_raise_from_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "bad.json").write_text("{")

    assert team_library._read_json(tmp_path / "bad.json") == {}
    assert team_library._read_json(tmp_path / "missing.json") == {}


def test_resolve_destination_local_wins(project: Path, root: Path, settings_dir: Path) -> None:
    link = link_for(project, root, settings_dir)

    dest = resolve_destination(True, str(project), link, "/global")

    assert dest == (project, "${KIPRJMOD}", None, "")


def test_resolve_destination_local_without_project() -> None:
    dest = resolve_destination(True, None, TeamLink(), "/global")

    assert dest.path is None and dest.error


def test_resolve_destination_without_link_is_global() -> None:
    dest = resolve_destination(False, "/p", TeamLink(note="x"), "/global")

    assert dest == (Path("/global"), None, None, "")


def test_check_team_library_flags_new_nicknames_only(
    root: Path, project: Path, settings_dir: Path
) -> None:
    library = link_for(project, root, settings_dir).library
    assert library is not None
    (library.path / "EasyEDA.pretty").mkdir()
    (library.path / "EasyEDA.kicad_symdir").mkdir()
    (library.path / "Snapeda.pretty").mkdir()
    (library.path / "Snapeda.kicad_symdir").mkdir()
    before = snapshot(root)

    message = check_team_library(library, ["EasyEDA", "Snapeda", "Samacsys"])

    assert "'Snapeda' is not yet a footprint library of the team library 'parts'" in message
    assert "'Snapeda' is not yet a symbol library of the team library 'parts'" in message
    assert "EasyEDA" not in message and "Samacsys" not in message
    assert snapshot(root) == before
    assert check_team_library(library, ["EasyEDA"]) == ""


def test_check_team_library_sees_single_file_symbol_libraries(
    root: Path, project: Path, settings_dir: Path
) -> None:
    library = link_for(project, root, settings_dir).library
    assert library is not None
    (library.path / "Snapeda.kicad_sym").write_text("")

    assert "symbol library" in check_team_library(library, ["Snapeda"])


def test_find_library_prefix_names_team_copies(tmp_path: Path, root: Path) -> None:
    (tmp_path / "settings").mkdir()
    settings = KiCad_Settings(str(tmp_path / "settings"))
    copy = root / "parts"

    assert (
        find_library_prefix(copy, settings, None, team_root=root) == "${KICAD_TEAM_LIBRARIES}/parts"
    )
    assert (
        find_library_prefix(copy / "sub", settings, None, team_root=root)
        == "${KICAD_TEAM_LIBRARIES}/parts/sub"
    )
    assert find_library_prefix(copy, settings, None) == copy.as_posix()
    other = tmp_path / "other"
    other.mkdir()
    assert find_library_prefix(other, settings, None, team_root=root) == other.as_posix()


# --- LF line endings -------------------------------------------------------


def test_to_lf_converts_and_leaves_lf_files_alone(tmp_path: Path) -> None:
    crlf = tmp_path / "a.kicad_mod"
    crlf.write_bytes(b"(a)\r\n(b)\r\n")
    lf = tmp_path / "b.kicad_mod"
    lf.write_bytes(b"(a)\n")
    mtime = lf.stat().st_mtime_ns

    to_lf(crlf)
    to_lf(lf)

    assert crlf.read_bytes() == b"(a)\n(b)\n"
    assert lf.read_bytes() == b"(a)\n" and lf.stat().st_mtime_ns == mtime
    assert [
        p.name for p in tmp_path.iterdir() if p.name not in ("a.kicad_mod", "b.kicad_mod")
    ] == []


SYMBOL_LIB = """(kicad_symbol_lib (version 20211014) (generator test)
  (symbol "PART" (in_bom yes) (on_board yes)
    (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))
    (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27))))
  )
)
"""


def zip_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force_lf: bool, with_model: bool = True
) -> Path:
    monkeypatch.setattr(KiCadImport, "cli", None)
    importer = LibImporter()
    monkeypatch.setattr(importer, "print", lambda txt: None)
    dest = tmp_path / ("lf" if force_lf else "crlf")
    importer.set_DEST_PATH(dest)
    importer.KICAD_3RD_PARTY_LINK = "${KICAD_TEAM_LIBRARIES}/parts"
    importer.force_lf = force_lf
    archive = tmp_path / "part.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("PART.kicad_sym", SYMBOL_LIB)
        zf.writestr("foo.kicad_mod", '(footprint "foo"\r\n  (layer "F.Cu")\r\n)\r\n')
        if with_model:
            zf.writestr("part.step", "x")
    assert importer.import_all(archive) == ("OK",)
    return dest


def test_zip_import_into_team_copy_writes_lf_and_team_model_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = zip_import(tmp_path, monkeypatch, force_lf=True)

    footprint = (dest / "Snapeda.pretty" / "foo.kicad_mod").read_bytes()
    assert b"\r" not in footprint
    assert b'(model "${KICAD_TEAM_LIBRARIES}/parts/Snapeda.3dshapes/part.step"' in footprint
    assert b"\r" not in (dest / "Snapeda.kicad_sym").read_bytes()


def test_zip_import_without_team_copy_keeps_the_line_endings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = zip_import(tmp_path, monkeypatch, force_lf=False)

    assert b"\r\n" in (dest / "Snapeda.pretty" / "foo.kicad_mod").read_bytes()


def test_zip_footprint_without_model_is_converted_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = zip_import(tmp_path, monkeypatch, force_lf=True, with_model=False)

    assert b"\r" not in (dest / "Snapeda.pretty" / "foo.kicad_mod").read_bytes()


def test_team_library_tuple_is_hashable() -> None:
    assert hash(TeamLibrary("a", Path("/a"), frozenset()))


def test_frontend_survives_a_failing_team_library_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("wx")
    from types import SimpleNamespace

    from plugins import impart_action

    def broken(*args: Any) -> TeamLink:
        raise OSError("denied")

    monkeypatch.setattr(impart_action, "find_team_link", broken)
    messages: list[str] = []
    backend = SimpleNamespace(
        kicad_settings=SimpleNamespace(SettingPath=str(tmp_path / "10.99"), variables=dict),
        kicad_app=SimpleNamespace(project_name=None),
        print_to_buffer=messages.append,
    )
    frontend = SimpleNamespace(
        backend=backend, kicad_project=str(tmp_path), project_detected_by_kicad=False
    )

    assert impart_action.ImpartFrontend._team_link(frontend) == TeamLink()  # type: ignore[arg-type]
    assert "could not be checked" in messages[0]


@pytest.mark.parametrize("value", ["relative/dir", "${UNKNOWN}/x", "nowhere"])
def test_bad_variable_is_a_problem_naming_it_for_linked_projects_only(
    project: Path,
    tmp_path: Path,
    settings_dir: Path,
    root: Path,
    value: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default = tmp_path / "docs" / "KiCad" / VERSION / "team-libraries"
    (default / ".kicad").mkdir(parents=True)
    monkeypatch.setattr(team_library, "_documents_dir", lambda: tmp_path / "docs")
    variables = {TEAM_VAR: value}

    link = find_team_link(str(project), "board", variables, VERSION, settings_dir)

    assert link.library is None and TEAM_VAR in link.problem and value in link.problem
    make_project(tmp_path / "plain")
    assert find_team_link(str(tmp_path / "plain"), "board", variables, VERSION, settings_dir) == (
        TeamLink()
    )


def test_variable_may_use_other_variables(project: Path, root: Path, settings_dir: Path) -> None:
    variables = {TEAM_VAR: "${BASE}/team-libraries", "BASE": str(root.parent)}

    assert find_team_link(str(project), "board", variables, VERSION, settings_dir).library


@pytest.mark.parametrize("stem", [".", "..", "...", " ", "parts."])
def test_copy_must_be_a_child_of_the_root(
    project: Path, root: Path, settings_dir: Path, stem: str
) -> None:
    (root / ".kicad" / "parts.json").rename(root / ".kicad" / f"{stem}.json")

    link = link_for(project, root, settings_dir)

    assert link.library is None and "no local copy" in link.problem

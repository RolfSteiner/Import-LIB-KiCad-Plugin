from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from plugins.KiCad_Settings import (
    KiCad_Settings,
    LibraryCheck,
    MissingLibrary,
    check_library,
    find_library_prefix,
)

SYM_LIB_TABLE = """(sym_lib_table
\t(version 7)
\t(lib (name "Snapeda") (type "KiCad") (uri "${KICAD_3RD_PARTY}/Snapeda.kicad_sym") (options "") (descr "Bibliothek für Ð-Teile") (hidden))
)
"""

FP_LIB_TABLE = """(fp_lib_table
\t(version 7)
\t(lib (name "Snapeda") (type "KiCad") (uri "${KICAD_3RD_PARTY}/Snapeda.pretty") (options "") (descr ""))
)
"""


def write_kicad_common(settings_dir: Path, env_vars: dict[str, str]) -> None:
    kicad_common = {"environment": {"vars": env_vars}, "input": {"note": "Größe Ð"}}
    (settings_dir / "kicad_common.json").write_text(json.dumps(kicad_common), encoding="utf-8")


def snapshot(directory: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(path.relative_to(directory)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in directory.rglob("*")
        if path.is_file()
    }


def make_library(folder: Path, name: str) -> Path:
    (folder / f"{name}.pretty").mkdir(parents=True)
    (folder / f"{name}.kicad_sym").write_text("(kicad_symbol_lib)")
    return folder


@pytest.fixture
def libs(tmp_path: Path) -> Path:
    """A library folder shared by the projects of a repository."""
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    return make_library(tmp_path / "repo" / "libs", "Snapeda")


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KiCad_Settings:
    monkeypatch.delenv("KICAD_3RD_PARTY", raising=False)
    settings_dir = tmp_path / "settings"
    settings_dir.mkdir()
    write_kicad_common(settings_dir, {})
    return KiCad_Settings(str(settings_dir))


@pytest.fixture
def project(tmp_path: Path, libs: Path) -> KiCad_Settings:
    project_dir = tmp_path / "repo" / "board"
    project_dir.mkdir()
    return KiCad_Settings(str(project_dir), project_vars={})


def write_tables(settings: KiCad_Settings, prefix: str) -> None:
    for table, content in (("sym-lib-table", SYM_LIB_TABLE), ("fp-lib-table", FP_LIB_TABLE)):
        path = Path(settings.SettingPath) / table
        path.write_text(content.replace("${KICAD_3RD_PARTY}", prefix), encoding="utf-8")


def check(dest: Path, prefix: str, *settings: KiCad_Settings) -> LibraryCheck:
    return check_library("Snapeda", dest, prefix, list(settings))


def test_prefix_uses_matching_global_variable(
    libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    write_kicad_common(Path(settings.SettingPath), {"KICAD_3RD_PARTY": f"{libs}/"})
    write_tables(project, "${KIPRJMOD}/../libs")

    assert find_library_prefix(libs, settings, project) == "${KICAD_3RD_PARTY}"


@pytest.mark.parametrize("variables", [{}, {"KICAD_3RD_PARTY": "/elsewhere"}])
def test_prefix_follows_project_tables(
    libs: Path, settings: KiCad_Settings, project: KiCad_Settings, variables: dict[str, str]
) -> None:
    write_kicad_common(Path(settings.SettingPath), variables)
    write_tables(project, "${KIPRJMOD}/../board/../libs")

    assert find_library_prefix(libs, settings, project) == "${KIPRJMOD}/../board/../libs"


def test_prefix_is_relative_within_project_and_repository(
    libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    project_dir = Path(project.SettingPath)

    assert find_library_prefix(libs, settings, project) == "${KIPRJMOD}/../libs"
    assert find_library_prefix(project_dir, settings, project) == "${KIPRJMOD}"
    assert find_library_prefix(project_dir / "a" / "b", settings, project) == "${KIPRJMOD}/a/b"


def test_prefix_is_absolute_outside_of_project(
    tmp_path: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    other = tmp_path / "other"

    assert find_library_prefix(other, settings, project) == other.as_posix()
    assert find_library_prefix(other, settings, None) == other.as_posix()


@pytest.mark.skipif(os.name != "nt", reason="Windows paths")
def test_windows_paths(libs: Path, settings: KiCad_Settings, project: KiCad_Settings) -> None:
    assert find_library_prefix("Q:\\KiCad", settings, project) == "Q:/KiCad"

    write_tables(project, "${KIPRJMOD}/../LIBS")
    assert find_library_prefix(libs, settings, project) == "${KIPRJMOD}/../LIBS"


def test_undefined_variable_does_not_match(
    libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    write_tables(project, "${KICAD_3RD_PARTY}")

    assert project.registered_prefix(libs) is None


def test_registered_library_reports_nothing(
    libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    write_tables(project, "${KIPRJMOD}/../libs")
    assert check(libs, "irrelevant", project, settings).message() == ""


def test_globally_registered_library_reports_nothing(
    libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    write_kicad_common(Path(settings.SettingPath), {"KICAD_3RD_PARTY": str(libs)})
    write_tables(settings, "${KICAD_3RD_PARTY}")
    assert check(libs, "irrelevant", project, settings).message() == ""


def test_library_without_files_reports_nothing(tmp_path: Path, settings: KiCad_Settings) -> None:
    assert check(tmp_path, "/x", settings).message() == ""


def test_checks_never_modify_kicad_files(
    tmp_path: Path, libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    write_tables(settings, "/elsewhere")
    before = snapshot(tmp_path)

    find_library_prefix(libs, settings, project)
    assert check(libs, "/x", project, settings).message()

    assert snapshot(tmp_path) == before


def test_missing_entries_are_reported(
    libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    result = check(libs, "${KIPRJMOD}/../libs", project, settings)

    assert result.problems == ""
    assert result.missing == [
        MissingLibrary("sym-lib-table", "Snapeda", "${KIPRJMOD}/../libs/Snapeda.kicad_sym"),
        MissingLibrary("fp-lib-table", "Snapeda", "${KIPRJMOD}/../libs/Snapeda.pretty"),
    ]
    assert "Manage Symbol Libraries" in result.message()


def test_names_used_for_other_libraries_are_reported(
    libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    write_tables(project, "${KIPRJMOD}/old")

    result = check(libs, "${KIPRJMOD}/../libs", project, settings)

    assert result.missing == []
    assert "name 'Snapeda' is already used" in result.problems
    assert "points to '${KIPRJMOD}/old/Snapeda.pretty'" in result.problems


def test_project_entry_may_hide_global_library(
    libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    write_tables(settings, "/elsewhere")

    result = check(libs, "${KIPRJMOD}/../libs", project, settings)

    assert result.problems == ""
    assert [entry.name for entry in result.missing] == ["Snapeda", "Snapeda"]
    for entry in result.missing:
        project.add_library_entry(entry)
    assert check(libs, "irrelevant", project, settings).message() == ""


def test_global_name_conflict_without_project_is_reported(
    libs: Path, settings: KiCad_Settings
) -> None:
    write_tables(settings, "/elsewhere")

    result = check(libs, "/x", settings)

    assert result.missing == []
    assert "points to '/elsewhere/Snapeda.pretty'" in result.problems


def test_prefix_follows_global_tables(
    libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    write_kicad_common(Path(settings.SettingPath), {"MYLIBS": str(libs)})
    write_tables(settings, "${MYLIBS}")

    assert find_library_prefix(libs, settings, project) == "${MYLIBS}"


def test_symbol_entry_suggests_free_name(tmp_path: Path, settings: KiCad_Settings) -> None:
    write_tables(settings, "/elsewhere")
    (tmp_path / "Snapeda_kicad_sym.kicad_sym").write_text("")

    result = check(tmp_path, "/x", settings)

    assert [entry.name for entry in result.missing] == ["Snapeda_kicad_sym"]


def test_unreadable_table_is_reported(
    libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    (Path(project.SettingPath) / "sym-lib-table").write_text("(wrong)")

    result = check(libs, "/x", project, settings)

    assert "Could not read the Symbol Libraries table" in result.problems
    assert [entry.table for entry in result.missing] == ["fp-lib-table"]


def test_unreadable_kicad_common_is_ignored(libs: Path, settings: KiCad_Settings) -> None:
    (Path(settings.SettingPath) / "kicad_common.json").write_text("{ truncated")

    assert find_library_prefix(libs, settings, None) == libs.as_posix()


def test_adding_missing_entries_creates_tables(
    libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    prefix = "${KIPRJMOD}/../libs"
    for entry in check(libs, prefix, project, settings).missing:
        project.add_library_entry(entry)

    assert check(libs, prefix, project, settings).message() == ""


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_adding_an_entry_keeps_everything_else(project: KiCad_Settings, newline: str) -> None:
    path = Path(project.SettingPath) / "sym-lib-table"
    original = SYM_LIB_TABLE.replace("\n", newline).encode("utf-8")
    path.write_bytes(original)

    project.add_library_entry(MissingLibrary("sym-lib-table", "EasyEDA", "${KIPRJMOD}/E.kicad_sym"))

    added = (
        '\t(lib (name "EasyEDA") (type "KiCad") (uri "${KIPRJMOD}/E.kicad_sym")'
        ' (options "") (descr ""))' + newline
    ).encode()
    content = path.read_bytes()
    assert added in content
    assert content.replace(added, b"") == original
    assert (path.parent / "sym-lib-table.impart.bak").read_bytes() == original
    assert [lib.name for lib in project.read_lib_table("sym-lib-table")] == ["Snapeda", "EasyEDA"]


@pytest.mark.parametrize(
    "content",
    [
        SYM_LIB_TABLE,  # name already used
        SYM_LIB_TABLE.rstrip()[:-1],  # closing bracket missing
        SYM_LIB_TABLE + ")",
        SYM_LIB_TABLE + SYM_LIB_TABLE,
        FP_LIB_TABLE,
        "",
    ],
)
def test_adding_an_entry_refuses_unsuitable_tables(project: KiCad_Settings, content: str) -> None:
    path = Path(project.SettingPath) / "sym-lib-table"
    path.write_text(content, encoding="utf-8")
    before = snapshot(path.parent)

    with pytest.raises(ValueError):
        project.add_library_entry(MissingLibrary("sym-lib-table", "Snapeda", "/x"))

    assert snapshot(path.parent) == before


def test_global_tables_are_never_changed(settings: KiCad_Settings) -> None:
    with pytest.raises(ValueError):
        settings.add_library_entry(MissingLibrary("sym-lib-table", "Snapeda", "/x"))
    assert [path.name for path in Path(settings.SettingPath).iterdir()] == ["kicad_common.json"]


def test_project_folder_is_not_searched_for_kicad_versions(tmp_path: Path) -> None:
    (tmp_path / "1.0").mkdir()
    assert KiCad_Settings(str(tmp_path), project_vars={}).SettingPath == str(tmp_path)
    assert KiCad_Settings(str(tmp_path)).SettingPath == str(tmp_path / "1.0")


@pytest.mark.parametrize("name", ["missing", "file"])
def test_settings_reject_non_directory_path(tmp_path: Path, name: str) -> None:
    (tmp_path / "file").write_text("")
    with pytest.raises(NotADirectoryError):
        KiCad_Settings(str(tmp_path / name))


@pytest.fixture
def folder_libs(libs: Path) -> Path:
    (libs / "Snapeda.kicad_symdir").mkdir()
    return libs


def test_missing_symbol_folder_is_offered(
    folder_libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    result = check(folder_libs, "${KIPRJMOD}/../libs", project, settings)

    uri = "${KIPRJMOD}/../libs/Snapeda.kicad_symdir"
    assert result.missing[0] == MissingLibrary("sym-lib-table", "Snapeda", uri)

    for entry in result.missing:
        project.add_library_entry(entry)
    assert check(folder_libs, "irrelevant", project, settings).message() == ""


def test_entry_for_replaced_single_file_is_reported(
    folder_libs: Path, settings: KiCad_Settings, project: KiCad_Settings
) -> None:
    write_tables(project, "${KIPRJMOD}/../libs")

    result = check(folder_libs, "${KIPRJMOD}/../libs", project, settings)

    assert result.missing == []
    assert "still points to the single file" in result.problems
    assert "${KIPRJMOD}/../libs/Snapeda.kicad_symdir" in result.problems

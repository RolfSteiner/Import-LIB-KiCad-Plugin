from __future__ import annotations

from pathlib import Path

import pytest

from plugins.symbol_library import SymbolFolder, find_symbol_library, parse_symbols


def symbol(name: str, value: str = "x") -> str:
    return f'\t(symbol "{name}"\n\t\t(property "Value" "{value}")\n\t\t(symbol "{name}_1_1")\n\t)\n'


def library(*symbols: str, version: int = 20251024) -> str:
    return f"(kicad_symbol_lib\n\t(version {version})\n{''.join(symbols)})\n"


def names(path: Path) -> list[str]:
    return [s.name for s in parse_symbols(path.read_text(encoding="utf-8"))]


def store(folder: Path, text: str, overwrite: bool = True) -> list[str]:
    changes = SymbolFolder(folder).changes(text, overwrite)
    for path, content in changes.items():
        path.write_bytes(content.encode("utf-8"))
    return sorted(path.name for path in changes)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    path = tmp_path / "Lib.kicad_symdir"
    path.mkdir()
    return path


@pytest.mark.parametrize(
    ("existing", "expected"),
    [
        ([], "Lib.kicad_sym"),
        (["Lib.kicad_sym"], "Lib.kicad_sym"),
        (["Lib.kicad_symdir/"], "Lib.kicad_symdir"),
        (["Lib.kicad_sym", "Lib.kicad_symdir/"], "Lib.kicad_symdir"),
        (["Other.kicad_symdir/"], "Lib.kicad_symdir"),
        (["Lib.kicad_sym", "Other.kicad_symdir/"], "Lib.kicad_sym"),
        (["Other.kicad_sym"], "Lib.kicad_sym"),
    ],
)
def test_library_format(tmp_path: Path, existing: list[str], expected: str) -> None:
    for name in existing:
        (tmp_path / name).mkdir() if name.endswith("/") else (tmp_path / name).touch()

    assert find_symbol_library(tmp_path, "Lib") == tmp_path / expected


def test_parse_ignores_brackets_and_symbols_in_strings() -> None:
    text = library(symbol("A", r"(symbol \"B\" :-) \\"), symbol(r"C\"D"))

    symbols = parse_symbols(text)

    assert [s.name for s in symbols] == ["A", 'C"D']
    assert text[symbols[0].start : symbols[0].end] == symbol("A", r"(symbol \"B\" :-) \\").strip()


def test_parse_accepts_unquoted_names() -> None:
    assert [s.name for s in parse_symbols("(kicad_symbol_lib (symbol A (pin 1)))")] == ["A"]


@pytest.mark.parametrize("text", ["", "(other)", "(kicad_symbol_lib", "(kicad_symbol_lib))"])
def test_parse_rejects_malformed_text(text: str) -> None:
    with pytest.raises(ValueError):
        parse_symbols(text)


def test_new_symbol_gets_its_own_file(folder: Path) -> None:
    store(folder, library(symbol("A")))

    assert store(folder, library(symbol("B"))) == ["B.kicad_sym"]
    assert (folder / "B.kicad_sym").read_text() == library(symbol("B"))


def test_symbols_of_one_library_are_split(folder: Path) -> None:
    assert store(folder, library(symbol("A"), symbol("B"))) == ["A.kicad_sym", "B.kicad_sym"]
    assert names(folder / "A.kicad_sym") == ["A"]


def test_symbol_is_replaced_in_file_with_other_name(folder: Path) -> None:
    (folder / "renamed.kicad_sym").write_text(library(symbol("A")))

    assert store(folder, library(symbol("A", "new"))) == ["renamed.kicad_sym"]
    assert '"new"' in (folder / "renamed.kicad_sym").read_text()


def test_existing_symbol_is_kept_without_overwrite(folder: Path) -> None:
    store(folder, library(symbol("A")))

    assert store(folder, library(symbol("A", "new"), symbol("B")), overwrite=False) == [
        "B.kicad_sym"
    ]


def test_symbol_is_moved_out_of_shared_file(folder: Path) -> None:
    shared = folder / "shared.kicad_sym"
    shared.write_bytes(library(symbol("A"), symbol("B"), symbol("C")).encode())

    assert store(folder, library(symbol("B", "new"))) == ["B.kicad_sym", "shared.kicad_sym"]
    assert shared.read_bytes() == library(symbol("A"), symbol("C")).encode()
    assert names(folder / "B.kicad_sym") == ["B"]


def test_all_symbols_of_shared_file_are_replaced_once(folder: Path) -> None:
    (folder / "A.kicad_sym").write_text(library(symbol("A"), symbol("B")))

    store(folder, library(symbol("A", "new"), symbol("B", "new")))

    found = [name for path in folder.iterdir() for name in names(path)]
    assert sorted(found) == ["A", "B"]
    assert all('"x"' not in path.read_text() for path in folder.iterdir())


@pytest.mark.parametrize(
    ("name", "file_name"),
    [
        ("PTVS48VP1UP,115", "PTVS48VP1UP,115.kicad_sym"),
        ("a/b:c", "a{slash}b{colon}c.kicad_sym"),
        ("a?b", "a_b.kicad_sym"),
        ("CON", "_CON.kicad_sym"),
        ("Ω 1%", "Ω 1%.kicad_sym"),
    ],
)
def test_file_names(folder: Path, name: str, file_name: str) -> None:
    assert store(folder, library(symbol(name))) == [file_name]


def test_names_differing_in_case_do_not_share_a_file(folder: Path) -> None:
    store(folder, library(symbol("part"), symbol("PART")))

    assert sorted(name for path in folder.iterdir() for name in names(path)) == ["PART", "part"]


def test_unreadable_file_with_the_symbol_stops_the_import(folder: Path) -> None:
    (folder / "broken.kicad_sym").write_text('(kicad_symbol_lib (symbol "A"')

    with pytest.raises(ValueError, match="broken.kicad_sym"):
        store(folder, library(symbol("A")))
    assert store(folder, library(symbol("B"))) == ["B.kicad_sym"]


def test_byte_order_mark_does_not_hide_symbols(folder: Path) -> None:
    (folder / "A.kicad_sym").write_bytes(b"\xef\xbb\xbf" + library(symbol("A")).encode())

    assert store(folder, library(symbol("A")), overwrite=False) == []


def test_new_files_have_uniform_line_endings(folder: Path) -> None:
    store(folder, library(symbol("A")).replace("\n", "\r\n"))

    assert (folder / "A.kicad_sym").read_bytes() == library(symbol("A")).encode()


def test_library_without_symbols_is_rejected(folder: Path) -> None:
    with pytest.raises(ValueError):
        SymbolFolder(folder).changes(library(), overwrite=True)

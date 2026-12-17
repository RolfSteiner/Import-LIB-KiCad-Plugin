"""Saving EasyEDA symbols, with the download and conversion replaced by a fixed symbol."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from plugins import impart_easyeda
from plugins.impart_easyeda import EasyEDAImporter, ImportConfig


@pytest.fixture(autouse=True)
def fixed_symbol(monkeypatch: pytest.MonkeyPatch) -> None:
    class Exporter(impart_easyeda.ExporterSymbolKicad):  # type: ignore[misc]
        def __init__(self, symbol: Any, lib_path: str) -> None:
            self.version = 20241209
            self.output = SimpleNamespace(lib_id="NEW")

        def export(self, footprint_lib_name: str) -> str:
            return f'  (symbol "NEW"\n    (property "Footprint" "{footprint_lib_name}:X")\n  )\n'

    symbol = SimpleNamespace(info=SimpleNamespace(name="NEW"), sub_symbols=[])
    monkeypatch.setattr(impart_easyeda, "ExporterSymbolKicad", Exporter)
    monkeypatch.setattr(
        impart_easyeda,
        "EasyedaSymbolImporter",
        lambda easyeda_cp_cad_data: SimpleNamespace(get_symbol=lambda: symbol),
    )


def save(folder: Path, overwrite: bool = False) -> tuple[bool, str]:
    messages: list[str] = []
    importer = EasyEDAImporter(ImportConfig(folder, overwrite=overwrite), messages.append)
    saved, _ = importer._import_symbol({})
    return saved, messages[-1]


def test_symbol_goes_into_folder(tmp_path: Path) -> None:
    folder = tmp_path / "EasyEDA.kicad_symdir"
    folder.mkdir()

    assert save(tmp_path) == (True, "Saved symbol: NEW -> EasyEDA.kicad_symdir/NEW.kicad_sym")
    assert [path.name for path in folder.iterdir()] == ["NEW.kicad_sym"]
    content = (folder / "NEW.kicad_sym").read_text()
    assert content.startswith("(kicad_symbol_lib\n  (version 20241209)")
    assert '"EasyEDA:X"' in content
    assert not (tmp_path / "EasyEDA.kicad_sym").exists()


def test_folder_respects_overwrite(tmp_path: Path) -> None:
    folder = tmp_path / "EasyEDA.kicad_symdir"
    folder.mkdir()
    existing = folder / "NEW.kicad_sym"
    existing.write_text('(kicad_symbol_lib (version 1) (symbol "NEW" (old)))')
    before = existing.read_bytes()

    saved, message = save(tmp_path)
    assert (saved, existing.read_bytes()) == (False, before)
    assert "already exists in EasyEDA.kicad_symdir" in message

    assert save(tmp_path, overwrite=True)[0]
    assert "(old)" not in existing.read_text()


def test_single_file_library_is_still_supported(tmp_path: Path) -> None:
    assert save(tmp_path) == (True, "Saved symbol: NEW -> EasyEDA.kicad_sym")
    assert (tmp_path / "EasyEDA.kicad_sym").is_file()

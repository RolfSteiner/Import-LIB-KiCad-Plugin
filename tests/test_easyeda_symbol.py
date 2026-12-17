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


def test_force_lf_converts_a_single_file_library(tmp_path: Path) -> None:
    importer = EasyEDAImporter(ImportConfig(tmp_path, force_lf=True), lambda message: None)
    importer.symbol_lib_path.write_bytes(b'(kicad_symbol_lib\r\n  (symbol "OLD")\r\n)\r\n')

    assert importer._import_symbol({})[0]
    assert b"\r" not in importer.symbol_lib_path.read_bytes()


def test_force_lf_converts_footprint_and_wrl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FootprintExporter:
        def __init__(self, footprint: Any) -> None:
            pass

        def export(self, footprint_full_path: str, model_3d_path: str, **_: Any) -> None:
            Path(footprint_full_path).write_bytes(f'(model "{model_3d_path}/a.wrl")\r\n'.encode())

    class ModelExporter:
        def __init__(self, model_3d: Any) -> None:
            self.output = SimpleNamespace(name="a")

        def export(self, output_dir: str, overwrite: bool) -> bool:
            Path(output_dir, "a.wrl").write_bytes(b"#VRML\r\n")
            return True

    monkeypatch.setattr(impart_easyeda, "ExporterFootprintKicad", FootprintExporter)
    monkeypatch.setattr(impart_easyeda, "Exporter3dModelKicad", ModelExporter)
    monkeypatch.setattr(
        impart_easyeda,
        "Easyeda3dModelImporter",
        lambda **_: SimpleNamespace(output=object()),
    )
    config = ImportConfig(tmp_path, force_lf=True, lib_var="${KICAD_TEAM_LIBRARIES}/parts")
    importer = EasyEDAImporter(config, lambda message: None)
    importer._ensure_directories()

    footprint = importer._import_footprint(SimpleNamespace(info=SimpleNamespace(name="FP")))
    wrl, _ = importer._import_3d_model({})

    assert footprint is not None and wrl is not None
    assert (
        footprint.read_bytes()
        == b'(model "${KICAD_TEAM_LIBRARIES}/parts/EasyEDA.3dshapes/a.wrl")\n'
    )
    assert wrl.read_bytes() == b"#VRML\n"

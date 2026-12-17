"""Symbol libraries as single files or as folders with one file per symbol.

KiCad 10 and newer accept a `<name>.kicad_symdir` folder as a symbol library and load
every `*.kicad_sym` file in it.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import NamedTuple

FILE_SUFFIX = ".kicad_sym"
FOLDER_SUFFIX = ".kicad_symdir"

# KiCad's own replacements for characters that are not allowed in file names
_FILE_NAME_ESCAPES = {
    "/": "{slash}",
    "\\": "{backslash}",
    '"': "{dblquote}",
    "<": "{lt}",
    ">": "{gt}",
    "|": "{bar}",
    ":": "{colon}",
}
_WINDOWS_DEVICE_NAME = re.compile(r"(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?", re.IGNORECASE)

_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[()]', re.DOTALL)
_LIBRARY_START = re.compile(r"\ufeff?\s*\(\s*kicad_symbol_lib\b")
_SYMBOL_START = re.compile(r'\(\s*symbol\s+(?:"((?:[^"\\]|\\.)*)"|([^\s()"]+))', re.DOTALL)


class SymbolText(NamedTuple):
    """Name and position of a symbol in the text of a library."""

    name: str
    start: int
    end: int


def find_symbol_library(folder: Path, lib_name: str) -> Path:
    """Return the symbol library to use for `lib_name`, which may not exist yet.

    An existing library keeps its format. A new one becomes a folder if the libraries next
    to it are folders.
    """
    library_folder = folder / f"{lib_name}{FOLDER_SUFFIX}"
    library_file = folder / f"{lib_name}{FILE_SUFFIX}"
    if library_folder.is_dir():
        return library_folder
    if library_file.exists():
        return library_file
    has_folders = any(path.is_dir() for path in folder.glob(f"*{FOLDER_SUFFIX}"))
    return library_folder if has_folders else library_file


def parse_symbols(text: str) -> list[SymbolText]:
    """Locate the symbols of a library. Raises ValueError if the text is malformed."""
    if not _LIBRARY_START.match(text):
        raise ValueError("Not a KiCad symbol library")

    symbols = []
    depth = start = 0
    for token in _TOKEN.finditer(text):
        if token.group() == "(":
            depth += 1
            if depth == 2:
                start = token.start()
        elif token.group() == ")":
            depth -= 1
            if depth < 0:
                break
            if depth == 1:
                match = _SYMBOL_START.match(text, start)
                if match:
                    quoted, plain = match.groups()
                    name = plain if quoted is None else re.sub(r"\\(.)", r"\1", quoted)
                    symbols.append(SymbolText(name, start, token.end()))
    if depth != 0:
        raise ValueError("Unbalanced brackets in symbol library")
    return symbols


def read_library(path: Path) -> str:
    """Read a library without converting its line endings."""
    return path.read_bytes().decode("utf-8")


class SymbolFolder:
    """A `.kicad_symdir` library. Only plans changes; writing them is up to the caller."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._files: dict[str, Path] = {}  # symbol name -> file
        self._unreadable: list[Path] = []
        for path in sorted(folder.glob(f"*{FILE_SUFFIX}")):
            try:
                symbols = parse_symbols(read_library(path))
            except (OSError, ValueError) as e:
                logging.getLogger(__name__).warning(f"Unreadable symbol file {path}: {e}")
                self._unreadable.append(path)
                continue
            for symbol in symbols:
                self._files.setdefault(symbol.name, path)

    def __contains__(self, symbol_name: str) -> bool:
        return symbol_name in self._files

    def changes(self, library: str, overwrite: bool) -> dict[Path, str]:
        """Return the files to write, with their content, to store the symbols of `library`.

        Every symbol gets a file of its own. Is a symbol to be replaced that shares its file
        with others, it is taken out of that file and the others are left as they are.
        """
        library = library.replace("\r\n", "\n")
        symbols = parse_symbols(library)
        if not symbols:
            raise ValueError("No symbols found in library")
        for damaged in self._unreadable:
            content = damaged.read_bytes()
            if any(f'"{symbol.name}"'.encode() in content for symbol in symbols):
                raise ValueError(f"The existing file {damaged} contains this symbol but is damaged")

        header = library[: symbols[0].start]
        new_files: dict[Path, str] = {}
        shared_files: dict[Path, str] = {}

        for symbol in symbols:
            path = self._files.get(symbol.name)
            if path and not overwrite:
                continue
            if path:
                text = shared_files.get(path) or read_library(path)
                if any(other.name != symbol.name for other in parse_symbols(text)):
                    shared_files[path] = _without_symbol(text, symbol.name)
                    path = None
            if path is None:
                path = self._new_file(symbol.name, new_files)
            new_files[path] = f"{header}{library[symbol.start : symbol.end]}\n)\n"

        # A shared file may have lost all of its symbols, and then be reused for one of them
        return {**new_files, **{p: t for p, t in shared_files.items() if p not in new_files}}

    def _new_file(self, symbol_name: str, planned: dict[Path, str]) -> Path:
        """Return an unused path, named after the symbol like KiCad does."""
        name = "".join(_FILE_NAME_ESCAPES.get(char, char) for char in symbol_name)
        name = re.sub(r"[*?\x00-\x1f]", "_", name)
        if _WINDOWS_DEVICE_NAME.fullmatch(name):
            name = f"_{name}"

        taken = {path.name.lower() for path in planned}
        stem, number = name, 1
        while True:
            path = self.folder / f"{stem}{FILE_SUFFIX}"
            if not path.exists() and path.name.lower() not in taken:
                return path
            number += 1
            stem = f"{name}_{number}"


def _without_symbol(text: str, name: str) -> str:
    for symbol in reversed(parse_symbols(text)):
        if symbol.name == name:
            before = text[: symbol.start].rstrip(" \t")
            after = text[symbol.end :]
            if before.endswith("\n"):
                after = re.sub(r"\A[ \t]*\r?\n", "", after)
            text = before + after
    return text

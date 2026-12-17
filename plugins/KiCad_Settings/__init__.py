from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
from pathlib import Path
from typing import NamedTuple

current_dir = Path(__file__).resolve().parent
kiutils_src = current_dir.parent / "kiutils" / "src"
if str(kiutils_src) not in sys.path:
    sys.path.insert(0, str(kiutils_src))

from kiutils.libraries import Library, LibTable  # noqa: E402

try:
    from ..atomic_file import atomic_write
    from ..symbol_library import FILE_SUFFIX, FOLDER_SUFFIX, find_symbol_library
    from ..team_library import TEAM_VAR
except ImportError:
    from atomic_file import atomic_write  # type: ignore[import-not-found,no-redef]
    from symbol_library import (  # type: ignore[import-not-found,no-redef]
        FILE_SUFFIX,
        FOLDER_SUFFIX,
        find_symbol_library,
    )
    from team_library import TEAM_VAR  # type: ignore[import-not-found,no-redef]

README_SETUP_URL = (
    "github.com/Steffen-W/Import-LIB-KiCad-Plugin#including-the-imported-libraries-in-kicad"
)

GLOBAL_VAR = "KICAD_3RD_PARTY"
SYMBOL_TABLE = "sym-lib-table"
FOOTPRINT_TABLE = "fp-lib-table"

_TABLE_LABEL = {SYMBOL_TABLE: "Symbol Libraries", FOOTPRINT_TABLE: "Footprint Libraries"}


class MissingLibrary(NamedTuple):
    """A library file that no KiCad library table refers to."""

    table: str
    name: str
    uri: str

    def manual_steps(self) -> str:
        label = _TABLE_LABEL[self.table]
        return (
            f"\n'{self.uri}' is not in the {label}."
            f"\nPlease add the entry manually:"
            f"\n  Preferences -> Manage {label} -> Add entry:"
            f"\n  Name: {self.name}"
            f"\n  Path: {self.uri}"
            f"\n  See: {README_SETUP_URL}"
        )


class LibraryCheck(NamedTuple):
    """Problems needing manual correction, and entries that can simply be added."""

    problems: str
    missing: list[MissingLibrary]

    def message(self) -> str:
        return self.problems + "".join(entry.manual_steps() for entry in self.missing)


def _normalize(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def same_path(a: str | Path, b: str | Path) -> bool:
    if _normalize(a) == _normalize(b):
        return True
    try:
        return os.path.samefile(a, b)  # symlinks, case-insensitive file systems
    except OSError:
        return False


def _is_within(path: str | Path, parent: str | Path) -> bool:
    try:
        return os.path.commonpath([_normalize(path), _normalize(parent)]) == _normalize(parent)
    except ValueError:  # different drives
        return False


class KiCad_Settings:
    """Library tables and path variables of a KiCad settings or project folder.

    Reading never modifies a file. Only `add_library_entry` writes, and only to the
    library tables of a project.
    """

    def __init__(self, SettingPath: str, project_vars: dict[str, str] | None = None) -> None:
        """Open a settings folder, or a project folder if `project_vars` is given.

        `project_vars` are KiCad's global path variables, which a project can use as well.
        """
        self.logger = logging.getLogger(__name__)
        self.is_project = project_vars is not None
        self.SettingPath = SettingPath
        base_path = Path(SettingPath)

        if not base_path.is_dir():
            raise NotADirectoryError(f"KiCad settings path is not a directory: {SettingPath}")

        if (
            not self.is_project
            and not (base_path / SYMBOL_TABLE).exists()
            and not (base_path / FOOTPRINT_TABLE).exists()
        ):
            try:
                version_dirs = [
                    d
                    for d in base_path.iterdir()
                    if d.is_dir() and d.name.replace(".", "").isdigit()
                ]
            except OSError as e:
                self.logger.warning(f"Could not scan settings path {SettingPath}: {e}")
                version_dirs = []

            if version_dirs:
                # Sort by version and take the highest
                latest_version = max(
                    version_dirs,
                    key=lambda x: tuple(int(p) for p in x.name.split(".") if p.isdigit()),
                )
                self.SettingPath = str(latest_version)
                self.logger.info(f"Auto-detected KiCad version directory: {self.SettingPath}")

        self._project_vars = {**(project_vars or {}), "KIPRJMOD": str(base_path)}
        self.logger.info(f"Initializing KiCad_Settings with path: {SettingPath}")

    def variables(self) -> dict[str, str]:
        """Return the path variables usable in this folder's library tables."""
        if self.is_project:
            return self._project_vars
        try:
            configured = self._read_environment_vars()
        except Exception as e:
            self.logger.error(f"Failed to read KiCad environment variables: {e}")
            configured = {}
        # Like in KiCad, variables set outside of it take precedence.
        return {**configured, **os.environ}

    def _read_environment_vars(self) -> dict[str, str]:
        """Return the user-defined path variables from kicad_common.json."""
        path = os.path.join(self.SettingPath, "kicad_common.json")
        try:
            with open(path, encoding="utf-8") as file:
                kicad_common = json.load(file)
        except FileNotFoundError:
            return {}
        env_vars: dict[str, str] = (kicad_common.get("environment") or {}).get("vars") or {}
        return env_vars

    def read_lib_table(self, table: str) -> list[Library]:
        """Return the entries of a library table; a missing table has none."""
        path = os.path.join(self.SettingPath, table)
        if not os.path.exists(path):
            return []
        libs: list[Library] = LibTable.from_file(path, encoding="utf-8").libs
        return [lib for lib in libs if lib.type != "Table"]  # links to other tables

    def resolve_uri(self, uri: str) -> str | None:
        """Expand the path variables in `uri`; None if one of them is not defined."""
        variables = self.variables()
        names = re.findall(r"\$\{([^}]+)\}", uri)
        if any(name not in variables for name in names):
            return None
        return re.sub(r"\$\{([^}]+)\}", lambda match: variables[match.group(1)], uri)

    def points_to(self, uri: str, path: str | Path) -> bool:
        resolved = self.resolve_uri(uri)
        return resolved is not None and same_path(resolved, path)

    def registered_prefix(self, folder: str | Path) -> str | None:
        """Return how the library tables already refer to `folder`, if they do."""
        for table in (SYMBOL_TABLE, FOOTPRINT_TABLE):
            try:
                libs = self.read_lib_table(table)
            except Exception as e:
                self.logger.error(f"Failed to read {table}: {e}")
                continue
            for lib in libs:
                prefix = lib.uri.replace("\\", "/").rpartition("/")[0]
                if prefix and self.points_to(prefix, folder):
                    return str(prefix)
        return None

    def add_library_entry(self, entry: MissingLibrary) -> None:
        """Insert `entry` into the project's library table, keeping a backup.

        The table is extended as text, so everything KiCad wrote stays as it is.
        """
        if not self.is_project:
            raise ValueError("Only the library tables of a project can be changed.")

        path = os.path.join(self.SettingPath, entry.table)
        root = f"({entry.table.replace('-', '_')}"
        line = (
            f'\t(lib (name "{_escape(entry.name)}") (type "KiCad") '
            f'(uri "{_escape(entry.uri)}") (options "") (descr ""))'
        )

        if os.path.exists(path):
            content = Path(path).read_bytes().decode("utf-8")
            if not content.lstrip().startswith(root) or not _is_single_expression(content):
                raise ValueError(f"{path} is not a valid library table.")
            if any(
                lib.name == entry.name for lib in LibTable.from_file(path, encoding="utf-8").libs
            ):
                raise ValueError(f"'{entry.name}' already exists in {path}.")

            newline = "\r\n" if "\r\n" in content else "\n"
            end = content.rindex(")")
            before = content[:end]
            if not before.endswith("\n"):
                before += newline
            content = before + line + newline + content[end:]
            shutil.copy2(path, f"{path}.impart.bak")
        else:
            content = f"{root}\n\t(version 7)\n{line}\n)\n"

        atomic_write(path, lambda tmp_path: Path(tmp_path).write_bytes(content.encode("utf-8")))
        self.logger.info(f"Added '{entry.name}' ({entry.uri}) to {path}")


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _is_single_expression(content: str) -> bool:
    """Whether `content` is exactly one S-expression with balanced brackets."""
    depth = 0
    in_string = escaped = closed = False
    for char in content.strip():
        if closed:
            return False
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            closed = depth == 0
    return closed


def _repository_root(folder: Path) -> Path | None:
    """Return the closest parent of `folder` that is a Git working tree."""
    folder = Path(os.path.abspath(folder))
    return next((p for p in (folder, *folder.parents) if (p / ".git").exists()), None)


def find_library_prefix(
    dest_path: str | Path,
    settings: KiCad_Settings,
    project: KiCad_Settings | None,
    team_root: Path | None = None,
) -> str:
    """Return a path to `dest_path` that KiCad can resolve, as portable as possible.

    `team_root` is the folder with the local copies of team libraries, if there is one.
    """
    global_path = settings.variables().get(GLOBAL_VAR)
    if global_path and same_path(global_path, dest_path):
        return f"${{{GLOBAL_VAR}}}"

    for tables in (project, settings):
        prefix = tables.registered_prefix(dest_path) if tables else None
        if prefix:
            return prefix

    if project:
        project_dir = Path(project.SettingPath)
        if _is_within(dest_path, _repository_root(project_dir) or project_dir):
            relative = Path(os.path.relpath(dest_path, project_dir)).as_posix()
            return "${KIPRJMOD}" if relative == "." else f"${{KIPRJMOD}}/{relative}"

    if team_root and _is_within(dest_path, team_root) and not same_path(dest_path, team_root):
        relative = Path(os.path.relpath(dest_path, team_root)).as_posix()
        return f"${{{TEAM_VAR}}}/{relative}"

    return Path(os.path.abspath(dest_path)).as_posix()


def check_library(
    lib_name: str, dest_path: str | Path, prefix: str, settings: list[KiCad_Settings]
) -> LibraryCheck:
    """Check that KiCad finds the files of `lib_name` in `dest_path`.

    `settings` are searched in order; like in KiCad, a project comes before the global tables
    and hides global libraries of the same name. Missing entries are meant for the first ones.
    `prefix` is the path used for `dest_path` in suggested entries.
    """
    dest = Path(dest_path)
    problems = ""
    missing: list[MissingLibrary] = []

    for table, check in ((SYMBOL_TABLE, _check_symbols), (FOOTPRINT_TABLE, _check_footprints)):
        try:
            tables = [(s, s.read_lib_table(table)) for s in settings]
        except Exception as e:
            logging.getLogger(__name__).error(f"Failed to read {table}: {e}")
            problems += f"\nCould not read the {_TABLE_LABEL[table]} table: {e}"
            continue
        result = check(lib_name, dest, prefix, tables)
        if isinstance(result, MissingLibrary):
            missing.append(result)
        else:
            problems += result

    return LibraryCheck(problems, missing)


_Tables = list[tuple[KiCad_Settings, list[Library]]]


def _check_symbols(lib_name: str, dest: Path, prefix: str, tables: _Tables) -> MissingLibrary | str:
    variants = (f"{lib_name}{suffix}" for suffix in ("", "_kicad_sym", "_old_lib"))
    library = next(
        (path for path in (find_symbol_library(dest, v) for v in variants) if path.exists()), None
    )
    if library is None:
        return ""
    if any(s.points_to(lib.uri, library) for s, libs in tables for lib in libs):
        return ""

    stem = library.stem
    uri = f"{prefix}/{library.name}"
    if library.suffix == FOLDER_SUFFIX:
        old_file = library.with_suffix(FILE_SUFFIX)
        settings, libs = tables[0]
        for lib in libs:
            if settings.points_to(lib.uri, old_file):
                return (
                    f"\n{lib.name} in the Symbol Libraries still points to the single file "
                    f"'{lib.uri}'.\nImported symbols are in the folder '{uri}'. "
                    "Please change the path of the entry."
                )
    taken = {lib.name for lib in tables[0][1]}
    name = next((n for n in (lib_name, stem) if n not in taken), None)
    if name is None:
        return (
            f"\n'{uri}' is not in the Symbol Libraries, and the name '{stem}' is already used "
            "for another library.\nThat entry must either be corrected manually or deleted."
        )
    return MissingLibrary(SYMBOL_TABLE, name, uri)


def _check_footprints(
    lib_name: str, dest: Path, prefix: str, tables: _Tables
) -> MissingLibrary | str:
    folder = dest / f"{lib_name}.pretty"
    if not folder.is_dir():
        return ""

    uri = f"{prefix}/{folder.name}"
    # Symbols refer to their footprints by library name, so the name has to match.
    for settings, libs in tables:
        lib = next((lib for lib in libs if lib.name == lib_name), None)
        if lib is None:
            continue
        if settings.points_to(lib.uri, folder):
            return ""
        if settings is not tables[0][0]:
            break  # an entry in the project hides this one
        return (
            f"\n{lib_name} in the Footprint Libraries points to '{lib.uri}' instead of "
            f"'{uri}'.\nThe entry must either be corrected manually or deleted."
        )
    return MissingLibrary(FOOTPRINT_TABLE, lib_name, uri)

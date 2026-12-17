"""Team libraries of KiCad's Design Workspace: find the local copy a project is linked to.

Everything here only reads. KiCad owns the copies, its manifests and the project files.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, NamedTuple

try:
    from .symbol_library import find_symbol_library
except ImportError:
    from symbol_library import find_symbol_library  # type: ignore[import-not-found,no-redef]

TEAM_VAR = "KICAD_TEAM_LIBRARIES"


class TeamLibrary(NamedTuple):
    """The local copy of a team library; `libraries` are the (nickname, type) pairs it lists."""

    name: str
    path: Path
    libraries: frozenset[tuple[str, str]]


class TeamLink(NamedTuple):
    """What a project's link to team libraries means for an import."""

    library: TeamLibrary | None = None  # usable copy: import there
    problem: str = ""  # linked but not usable: import nothing and say why
    note: str = ""  # information for the user; the import goes on as usual
    root: Path | None = None  # folder with the local copies, if there is one


class Destination(NamedTuple):
    """Where to import to. `prefix` is None if the caller has to find it."""

    path: Path | None
    prefix: str | None
    library: TeamLibrary | None
    error: str


def normalize_locator(locator: str) -> str:
    """Make the spellings of one repository address comparable."""
    locator = locator.strip().lower().rstrip("/")
    return locator[: -len(".git")] if locator.endswith(".git") else locator


def _read_json(path: Path) -> dict[str, Any]:
    """Return the JSON object in `path`; an empty one if there is none or it is unusable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def _documents_dir() -> Path:
    if sys.platform == "win32":
        try:
            import ctypes

            buffer = ctypes.create_unicode_buffer(260)
            # CSIDL_PERSONAL; the result is only valid if the call returns 0 (S_OK)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buffer) == 0:  # type: ignore[attr-defined,unused-ignore]
                return Path(buffer.value)
        except Exception as e:
            logging.getLogger(__name__).debug(f"Documents folder unavailable: {e}")
    return Path.home() / "Documents"


def _default_root(version: str) -> Path:
    if sys.platform in ("win32", "darwin"):
        base = _documents_dir() / "KiCad"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "kicad"
    return base / version / "team-libraries"


def _expand(value: str, variables: dict[str, str]) -> str | None:
    """Replace ${NAME} by its value; None if a name is unknown."""
    names = re.findall(r"\$\{([^}]+)\}", value)
    if any(name not in variables for name in names):
        return None
    return re.sub(r"\$\{([^}]+)\}", lambda match: variables[match.group(1)], value)


def _root_candidate(variables: dict[str, str], version: str | None) -> Path | None:
    """The folder to look in: the variable if it is set, else KiCad's default."""
    if variables.get(TEAM_VAR):
        expanded = _expand(variables[TEAM_VAR], variables)
        path = Path(expanded) if expanded else None
        return path if path and path.is_absolute() else None
    if version and re.fullmatch(r"\d+\.\d+", version):
        return _default_root(version)
    return None


def team_libraries_root(variables: dict[str, str], version: str | None) -> Path | None:
    """Return the folder with the local copies of team libraries, if KiCad made one."""
    path = _root_candidate(variables, version)
    return path if path and (path / ".kicad").is_dir() else None


def find_project_file(project_dir: str | Path, project_name: str | None) -> list[Path]:
    """Return the project file of `project_name`, or else all project files in the folder."""
    folder = Path(project_dir)
    if project_name:
        named = folder / f"{project_name.removesuffix('.kicad_pro')}.kicad_pro"
        if named.is_file():
            return [named]
    try:
        return sorted(folder.glob("*.kicad_pro"))
    except OSError:
        return []


def _sources(project_file: Path) -> list[dict[str, Any]]:
    workspace = _section(_read_json(project_file), "workspace")
    sources = workspace.get("library_sources")
    if not isinstance(sources, list):
        return []
    return [s for s in sources if isinstance(s, dict) and isinstance(s.get("locator"), str)]


def _source_name(source: dict[str, Any]) -> str:
    name = source.get("name")
    if isinstance(name, str) and name:
        return name
    return normalize_locator(source["locator"]).rpartition("/")[2]


def _is_switched_off(project_file: Path, settings_dir: Path) -> bool:
    common = _section(_read_json(settings_dir / "kicad_common.json"), "workspace")
    local = _section(_read_json(project_file.with_suffix(".kicad_prl")), "workspace")
    return common.get("enable_integration") is False or local.get("disabled_here") is True


def _read_libraries(manifest: dict[str, Any]) -> frozenset[tuple[str, str]]:
    libraries = manifest.get("libraries")
    entries = libraries if isinstance(libraries, list) else []
    return frozenset(
        (e["nickname"], e["type"])
        for e in entries
        if isinstance(e, dict)
        and isinstance(e.get("nickname"), str)
        and isinstance(e.get("type"), str)
    )


def _find_copy(root: Path, locator: str) -> tuple[TeamLibrary, dict[str, Any]] | None:
    wanted = normalize_locator(locator)
    for manifest_file in sorted((root / ".kicad").glob("*.json")):
        manifest = _read_json(manifest_file)
        manifest_locator = manifest.get("locator")
        if not isinstance(manifest_locator, str) or normalize_locator(manifest_locator) != wanted:
            continue
        name = manifest_file.stem
        if not name or name != name.rstrip(". "):  # ".." or, on Windows, another folder
            continue
        path = root / name
        if path.is_dir():
            return TeamLibrary(path.name, path, _read_libraries(manifest)), manifest
    return None


def _choose_project(files: list[Path]) -> tuple[Path | None, str]:
    """Pick the project file that decides; the text is a problem if there is no clear choice."""
    if len(files) == 1:
        return files[0], ""
    sources = {f: _sources(f) for f in files}
    linked = [f for f in files if sources[f]]
    if not linked:
        return None, ""
    links = {tuple(normalize_locator(s["locator"]) for s in sources[f]) for f in linked}
    if len(links) == 1:
        return linked[0], ""
    names = ", ".join(f.name for f in linked)
    return None, (
        f"The project folder holds several projects ({names}) that link different team "
        "libraries, and KiCad did not say which one is open. Open its board or schematic "
        "in KiCad and try again, or tick 'Save local'."
    )


def find_team_link(
    project_dir: str | None,
    project_name: str | None,
    variables: dict[str, str],
    version: str | None,
    settings_dir: Path,
) -> TeamLink:
    """Find out whether the project links a team library and where its local copy is."""
    root = team_libraries_root(variables, version)
    if not project_dir:
        return TeamLink(root=root)

    project_file, problem = _choose_project(find_project_file(project_dir, project_name))
    if problem:
        return TeamLink(problem=problem, root=root)
    sources = _sources(project_file) if project_file else []
    if not project_file or not sources:
        return TeamLink(root=root)

    if _is_switched_off(project_file, settings_dir):
        return TeamLink(
            note="The project links a team library, but team libraries are switched off for "
            "it in KiCad. Imports go to the global library.",
            root=root,
        )

    source = sources[0]
    name = _source_name(source)
    note = ""
    if len(sources) > 1:
        others = ", ".join(_source_name(s) for s in sources)
        note = (
            f"The project links several team libraries ({others}). "
            f"Imports go into '{name}', the first one."
        )

    if root is None and variables.get(TEAM_VAR):
        return TeamLink(
            problem=f"The team library '{name}' is linked by the project, but the path "
            f"{TEAM_VAR} = '{variables[TEAM_VAR]}' is not a folder with local copies of team "
            "libraries. Correct it in KiCad's Configure Paths, or tick 'Save local' to import "
            "into the project folder.",
            note=note,
        )
    found = _find_copy(root, source["locator"]) if root else None
    if found is None:
        searched = str(root or _root_candidate(variables, version) or "the KiCad documents folder")
        return TeamLink(
            problem=f"The team library '{name}' linked by the project has no local copy "
            f"in {searched} on this computer. Open the project in KiCad so that it creates "
            f"the copy; if the copy is somewhere else, set the path {TEAM_VAR} in KiCad's "
            "Configure Paths. Or tick 'Save local' to import into the project folder.",
            note=note,
            root=root,
        )

    library, manifest = found
    if manifest.get("pinned") is True:
        return TeamLink(
            problem=f"The team library '{library.name}' is pinned to a fixed version in "
            "KiCad and cannot take new parts. Unpin it in KiCad, or tick 'Save local'.",
            note=note,
            root=root,
        )
    prefix = source.get("prefix") or manifest.get("prefix")
    if prefix:
        return TeamLink(
            problem=f"The team library '{library.name}' uses the name prefix '{prefix}'. "
            "Importing into team libraries with a prefix is not supported yet. "
            "Tick 'Save local' to import into the project folder.",
            note=note,
            root=root,
        )
    return TeamLink(library=library, note=note, root=root)


def resolve_destination(
    local_lib: bool, project_dir: str | None, link: TeamLink, config_dest: str
) -> Destination:
    """Choose the folder to import into: the project, a team library or the global folder."""
    if local_lib:
        if not project_dir:
            return Destination(None, None, None, "No KiCad project folder is set.")
        return Destination(Path(project_dir), "${KIPRJMOD}", None, "")
    if link.problem:
        return Destination(None, None, None, link.problem)
    if link.library:
        prefix = f"${{{TEAM_VAR}}}/{link.library.name}"
        return Destination(link.library.path, prefix, link.library, "")
    return Destination(Path(config_dest), None, None, "")


def check_team_library(library: TeamLibrary, lib_names: list[str]) -> str:
    """Report libraries in the copy that KiCad's manifest does not list yet."""
    message = ""
    for name in lib_names:
        found = {
            "footprint": (library.path / f"{name}.pretty").is_dir(),
            "symbol": find_symbol_library(library.path, name).exists(),
        }
        for kind, exists in found.items():
            if exists and (name, kind) not in library.libraries:
                message += (
                    f"\n'{name}' is not yet a {kind} library of the team library "
                    f"'{library.name}'. If KiCad does not list it, reopen the project; it may "
                    "only appear after the check-in."
                )
    return message

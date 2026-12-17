"""
KiCad Import Plugin for library files from various sources.
Supports Octopart, Samacsys, Ultralibrarian, Snapeda and EasyEDA.
"""

from __future__ import annotations

import atexit
import hashlib
import logging
import os
import socket
import sys
from pathlib import Path
from threading import RLock, Thread
from time import sleep
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .component_search import SearchDialog

# Setup paths for local imports
script_dir = Path(__file__).resolve().parent
if str(script_dir) not in sys.path:
    sys.path.insert(0, str(script_dir))

_PLUGIN_PORT = 49152 + (int(hashlib.md5(str(script_dir).encode()).hexdigest(), 16) % 16383)


def quick_instance_check() -> bool:
    """Quick pre-logging check: is another instance already listening?

    Only used to decide the logging mode before full IPC verification.
    The real check (bind attempt) happens in instance_manager.is_already_running().
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(0.5)
        s.connect(("127.0.0.1", _PLUGIN_PORT))
        return True
    except OSError:
        return False
    finally:
        s.close()


if __name__ == "__main__":
    is_new_instance = not quick_instance_check()

    if is_new_instance:
        logging.basicConfig(
            level=logging.DEBUG,
            format="%(asctime)s %(levelname)s [%(name)s:%(filename)s:%(lineno)d]: %(message)s",
            filename=script_dir / "plugin.log",
            filemode="w",  # Overwrite for new instance
        )
        logging.info("New instance started - log file reset")
    else:
        logging.basicConfig(
            level=logging.WARNING,
            format="%(message)s",
            filename=script_dir / "plugin.log",
            filemode="a",  # Append for existing instance
        )
        logging.warning("Another instance detected - exiting or continuing with limited logging")

    logging.debug("Application starting...")

# Import dependencies
try:
    import wx

    logging.info("Successfully imported wx module")
except Exception:
    logging.exception("Failed to import wx module")
    raise

try:
    # Try relative imports first (when run as module)
    from .ConfigHandler import ConfigHandler
    from .FileHandler import FileHandler
    from .impart_gui import impartGUI
    from .KiCad_Settings import KiCad_Settings, LibraryCheck, check_library, find_library_prefix
    from .KiCadImport import LibImporter, use_kicad_cli
    from .KiCadSettingsPaths import KiCadApp
    from .single_instance_manager import SingleInstanceManager
    from .team_library import (
        TeamLibrary,
        TeamLink,
        check_team_library,
        find_team_link,
        resolve_destination,
    )

    logging.info("Successfully imported all local modules using relative imports")

except ImportError as e1:
    try:
        # Fallback to absolute imports (when run as script)
        from ConfigHandler import ConfigHandler  # type: ignore[import-not-found,no-redef]
        from FileHandler import FileHandler  # type: ignore[import-not-found,no-redef]
        from impart_gui import impartGUI  # type: ignore[import-not-found,no-redef]
        from KiCad_Settings import (  # type: ignore[import-not-found,no-redef]
            KiCad_Settings,
            LibraryCheck,
            check_library,
            find_library_prefix,
        )
        from KiCadImport import (  # type: ignore[import-not-found,no-redef]
            LibImporter,
            use_kicad_cli,
        )
        from KiCadSettingsPaths import KiCadApp  # type: ignore[import-not-found,no-redef]
        from single_instance_manager import (  # type: ignore[import-not-found,no-redef]
            SingleInstanceManager,
        )
        from team_library import (  # type: ignore[import-not-found,no-redef]
            TeamLibrary,
            TeamLink,
            check_team_library,
            find_team_link,
            resolve_destination,
        )

        logging.info("Successfully imported all local modules using absolute imports")

    except ImportError as e2:
        logging.exception("Failed to import local modules with both relative and absolute imports")
        print(f"Relative import error: {e1}")
        print(f"Absolute import error: {e2}")
        print(f"Python path: {sys.path}")
        print(f"Current working directory: {os.getcwd()}")
        print(f"Script directory: {script_dir}")
        raise e2

# Event handling
EVT_UPDATE_ID = wx.NewIdRef()


def EVT_UPDATE(win: wx.Window, func: Any) -> None:
    """Bind update event to window."""
    win.Connect(-1, -1, EVT_UPDATE_ID, func)


class ResultEvent(wx.PyEvent):
    """Custom event for thread communication."""

    def __init__(self, data: str) -> None:
        wx.PyEvent.__init__(self)
        self.SetEventType(EVT_UPDATE_ID)
        self.data = data


class FileDropTarget(wx.FileDropTarget):
    """Drop target for ZIP files on the text control."""

    def __init__(self, window: wx.Window, callback: Callable[[list[str]], None]) -> None:
        wx.FileDropTarget.__init__(self)
        self.window = window
        self.callback = callback

    def OnDropFiles(self, _x: int, _y: int, filenames: list[str]) -> bool:
        """Called when files are dropped on the text control."""
        zip_files = [f for f in filenames if f.lower().endswith(".zip")]

        if zip_files:
            self.callback(zip_files)
            return True
        else:
            wx.MessageBox(
                "Only .zip files are supported!",
                "Invalid file type",
                wx.OK | wx.ICON_WARNING,
            )
            return False


class PluginThread(Thread):
    """Background thread for monitoring import status."""

    def __init__(self, wx_object: wx.Window, backend: ImpartBackend) -> None:
        Thread.__init__(self)
        self.daemon = True
        self.wx_object = wx_object
        self.backend = backend
        self.stop_thread = False
        self.start()

    def run(self) -> None:
        """Main thread loop."""
        len_str = 0
        while not self.stop_thread:
            current_len = len(self.backend.print_buffer)
            if len_str != current_len:
                self.report(self.backend.print_buffer)
                len_str = current_len
            sleep(0.5)

    def report(self, status: str) -> None:
        """Send status update to main thread."""
        wx.PostEvent(self.wx_object, ResultEvent(status))


class ImpartBackend:
    """Backend handler for the import plugin."""

    # Library names supported by the plugin
    SUPPORTED_LIBRARIES = [
        "Octopart",
        "Samacsys",
        "UltraLibrarian",
        "Snapeda",
        "EasyEDA",
    ]

    def __init__(self) -> None:
        """Initialize backend components."""
        logging.info("Initializing ImpartBackend")

        self.config_path = os.path.join(os.path.dirname(__file__), "config.ini")

        try:
            self.kicad_app = KiCadApp(prefer_ipc=True, min_version="8.0.4")
            self.config = ConfigHandler(self.config_path)
            self.kicad_settings = KiCad_Settings(str(self.kicad_app.settings_path))

            self.folder_handler = FileHandler(
                ".", min_size=1_000, max_size=50_000_000, file_extension=".zip"
            )

            # Several KiCad versions may be installed; an older one cannot read newer files
            kicad_cli = self.kicad_app.get_kicad_cli()
            if kicad_cli:
                use_kicad_cli(kicad_cli)

            self.importer = LibImporter()
            # Create a wrapper function that matches the expected signature
            self.importer.print = lambda txt: self.print_to_buffer(txt)  # type: ignore[method-assign]

            logging.info("Successfully initialized all backend components")
            logging.info(f"KiCad settings path: {self.kicad_settings.SettingPath}")

        except Exception:
            logging.exception("Failed to initialize backend components")
            raise

        self.run_thread = False
        self.import_lock = RLock()  # the destination must not change within a file
        self.auto_import = False
        self.overwrite_import = False
        self.compress_models = False
        self.local_lib = False
        self.team_library: TeamLibrary | None = None
        self.files_imported = False
        self.imported_into: set[str | None] = set()  # team libraries, None: other folders
        self.print_buffer = ""

        try:
            self.kicad_app.check_min_version(output_func=self.print_to_buffer)
        except Exception as e:
            logging.warning(f"Failed to check KiCad version: {e}")

        if not self.config.config_is_set:
            self._print_initial_warnings()

    def _print_initial_warnings(self) -> None:
        """Print initial configuration warnings."""
        warning_msg = (
            "Warning: The path where the libraries should be saved has not been "
            "adjusted yet. Maybe you use the plugin in this version for the first time."
        )

        info_msg = (
            "If this plugin is being used for the first time, settings in KiCad are "
            "required. The settings are checked at the end of the import process. "
            "For easy setup, auto setting can be activated."
        )

        self.print_to_buffer(warning_msg)
        self.print_to_buffer(info_msg)
        self.print_to_buffer("\n" + "=" * 50 + "\n")

    def print_to_buffer(self, *args: Any) -> None:
        """Add text to print buffer."""
        for text in args:
            self.print_buffer += str(text) + "\n"

    def note_import(self) -> None:
        """Remember that files were imported, and where."""
        self.files_imported = True
        name = self.team_library.name if self.team_library else None
        self.imported_into = self.imported_into | {name}

    def find_and_import_new_files(self) -> None:
        """Monitor directory for new files and import them."""
        src_path = self.config.get_SRC_PATH()

        if not os.path.isdir(src_path):
            self.print_to_buffer(f"Source path does not exist: {src_path}")
            return

        while True:
            new_files = self.folder_handler.get_new_files(src_path)

            for lib_file in new_files:
                self._import_single_file(lib_file)

            if not self.run_thread:
                break
            sleep(1)

    def _import_single_file(self, lib_file: str) -> None:
        """Import a single library file."""
        try:
            # Convert string to Path for import_all function
            lib_path = Path(lib_file)
            with self.import_lock:
                self.importer.compress_models = self.compress_models
                if self.importer.import_all(lib_path, overwrite_if_exists=self.overwrite_import):
                    self.note_import()

        except AssertionError as e:
            self.print_to_buffer(f"Assertion Error: {e}")
        except Exception as e:
            error_msg = f"Import Error: {e}\nPython version: {sys.version}"
            self.print_to_buffer(error_msg)
            logging.exception("Import failed")
        finally:
            self.print_to_buffer("")


def open_project_settings(backend: ImpartBackend, project_dir: str | None) -> KiCad_Settings | None:
    """Return the settings of the KiCad project, if there is a usable one."""
    if not project_dir or not Path(project_dir).is_dir():
        return None
    return KiCad_Settings(project_dir, project_vars=backend.kicad_settings.variables())


def check_library_import(backend: ImpartBackend, project: KiCad_Settings | None) -> LibraryCheck:
    """Check that KiCad's library tables include the imported libraries."""
    if backend.local_lib and not project:
        return LibraryCheck(
            "\nLocal library mode enabled but no KiCad project available.", missing=[]
        )

    lib_names = (
        [backend.importer.lib_name]
        if backend.importer.lib_name
        else ImpartBackend.SUPPORTED_LIBRARIES
    )
    if backend.team_library:  # KiCad manages the library tables of team libraries
        return LibraryCheck(check_team_library(backend.team_library, lib_names), missing=[])

    settings = [project, backend.kicad_settings] if project else [backend.kicad_settings]
    results = [
        check_library(
            lib_name,
            dest_path=backend.importer.DEST_PATH,
            prefix=backend.importer.KICAD_3RD_PARTY_LINK,
            settings=settings,
        )
        for lib_name in lib_names
    ]
    return LibraryCheck(
        "".join(result.problems for result in results),
        [entry for result in results for entry in result.missing],
    )


instance_manager = SingleInstanceManager()  # Create global instance manager

# Register cleanup handler to ensure IPC server stops on exit
atexit.register(instance_manager.stop_server)


class ImpartFrontend(impartGUI):
    """
    Frontend GUI supporting both IPC singleton and fallback modes.

    - IPC mode: Singleton behavior with window focus on subsequent launches
    - Fallback mode: Direct execution from PCBNew, always creates new instance
    Each instance gets a fresh backend with clean state.
    """

    def __init__(self, fallback_mode: bool = False) -> None:
        super().__init__(None)
        self.fallback_mode = fallback_mode

        # Log the mode
        if self.fallback_mode:
            logging.info("Running in FALLBACK MODE (called from pcbnew)")
        else:
            logging.info("Running in NORMAL MODE (direct execution)")

        # Register with instance manager only if not in fallback mode
        if not self.fallback_mode:
            if not instance_manager.register_frontend(self):
                # Another instance already exists - this shouldn't happen
                logging.warning("Frontend instance already exists - destroying this one")
                self.Destroy()
                return
        else:
            logging.info("Fallback mode: Skipping IPC server registration")

        # Set window icon
        try:
            icon_path = Path(__file__).resolve().parent / "icon.png"
            if icon_path.exists():
                icon = wx.Icon(str(icon_path), wx.BITMAP_TYPE_PNG)
                self.SetIcon(icon)
        except Exception as e:
            logging.warning(f"Could not set window icon: {e}")

        self.backend = create_backend_handler()
        self.team_link = TeamLink()
        self._last_destination: tuple[str, str] | None = None
        self._last_note = ""
        self.thread: PluginThread | None = None
        self.search_dialog: SearchDialog | None = None

        self._setup_gui()
        self._setup_events()
        self._start_monitoring_thread()
        self._print_initial_paths()

    def _setup_gui(self) -> None:
        """Initialize GUI components."""
        self.kicad_project = self.backend.kicad_app.get_project_dir()
        self.project_detected_by_kicad = bool(self.kicad_project)

        # Set initial values
        self.m_dirPicker_sourcepath.SetPath(self.backend.config.get_SRC_PATH())

        # Set checkboxes (load from persistent config)
        auto_import = self.backend.config.get_value("auto_import") == "True"
        overwrite_import = self.backend.config.get_value("overwrite_import") == "True"
        local_lib = self.backend.config.get_value("local_lib") == "True"
        self.m_autoImport.SetValue(auto_import)
        self.m_overwrite.SetValue(overwrite_import)
        self.m_checkBoxLocalLib.SetValue(local_lib)
        self.backend.auto_import = auto_import
        self.backend.overwrite_import = overwrite_import
        self.backend.local_lib = local_lib
        self.team_link = self._team_link()
        self._update_library_picker()

        single_lib = self.backend.config.get_value("single_lib") == "True"
        lib_name = self.backend.config.get_value("lib_name") or ""
        self.m_checkBoxSingleLib.SetValue(single_lib)
        self.m_textCtrl_libname.SetValue(lib_name)
        self.m_textCtrl_libname.Show(single_lib)
        self.Layout()
        self.backend.importer.lib_name = lib_name if single_lib and lib_name else None

        compress_models_val = self.backend.config.get_value("compress_models")
        compress_models = compress_models_val == "True"  # default False if not set
        self.m_checkBoxCompressModels.SetValue(compress_models)
        self.backend.compress_models = compress_models

        self._update_button_label()
        # Add drag & drop support
        self._setup_drag_drop()
        self._add_drag_drop_hint()

    def _setup_events(self) -> None:
        """Setup event handlers."""
        EVT_UPDATE(self, self.update_display)

    def _setup_drag_drop(self) -> None:
        """Configure drag & drop for the text control."""
        drop_target = FileDropTarget(self.m_text, self._on_files_dropped)
        self.m_text.SetDropTarget(drop_target)

        self.m_text.SetToolTip(
            "Drag ZIP files here for direct import\nSupported: Samacsys, UltraLibrarian, Snapeda"
        )

    def _add_drag_drop_hint(self) -> None:
        """Add visual hint for drag & drop functionality."""
        hint_text = "Tip: You can drag ZIP files directly into this window!"
        self.backend.print_to_buffer(hint_text)
        self.backend.print_to_buffer("=" * 50)

    def _on_files_dropped(self, zip_files: list[str]) -> None:
        """Callback when ZIP files are dropped on the text control."""
        self.backend.print_to_buffer(f"\n{len(zip_files)} file(s) received via drag & drop:")

        for zip_file in zip_files:
            self.backend.print_to_buffer(f"  - {os.path.basename(zip_file)}")

        self.backend.print_to_buffer("")
        self._import_dropped_files(zip_files)

    def _import_dropped_files(self, zip_files: list[str]) -> None:
        """Import files received via drag & drop."""
        if not self._update_backend_settings():
            return

        for zip_file in zip_files:
            self.backend._import_single_file(zip_file)

        # Check library settings after import
        self._check_and_show_library_warnings()

    def _start_monitoring_thread(self) -> None:
        """Start the monitoring thread."""
        self.thread = PluginThread(self, self.backend)

    def _print_initial_paths(self) -> None:
        """Print initial source and destination paths."""
        src_path = self.backend.config.get_SRC_PATH()
        lib_mode, dest_path = self._destination_info()
        self._last_destination = (lib_mode, dest_path)

        self.backend.print_to_buffer(f"Library Mode: {lib_mode}")
        if self.kicad_project:
            self.backend.print_to_buffer(f"KiCad Project: {self.kicad_project}")
        self.backend.print_to_buffer(f"Source Directory: {src_path}")
        self.backend.print_to_buffer(f"Destination Directory: {dest_path}")
        self.backend.print_to_buffer("=" * 50)

    def _print_path_change(self, change_type: str, new_value: str = "") -> None:
        """Print path change information."""
        if change_type == "library_mode":
            lib_mode, dest_path = self._destination_info()
            self._last_destination = (lib_mode, dest_path)
            self.backend.print_to_buffer(f"New Library Mode: {lib_mode}")
            self.backend.print_to_buffer(f"New Destination Directory: {dest_path}")
        elif change_type == "source":
            self.backend.print_to_buffer(f"New Source Directory: {new_value}")
        elif change_type == "destination":
            self.backend.print_to_buffer(f"New Destination Directory: {new_value}")

    def _destination_info(self) -> tuple[str, str]:
        """Return the active library mode and destination."""
        if not self.backend.local_lib:
            if self.team_link.library:
                return f"Team Library '{self.team_link.library.name}'", str(
                    self.team_link.library.path
                )
            if self.team_link.problem:
                return "Team Library (not usable)", "nothing is imported until this is solved"
            return "Global Library", self.backend.config.get_DEST_PATH()
        if not self.kicad_project:
            return "Local Project Library", "no KiCad project detected - select the project folder"
        if not self.project_detected_by_kicad:
            return "Local Project Library", f"{self.kicad_project} (selected manually)"
        return "Local Project Library", self.kicad_project

    def _update_library_picker(self) -> None:
        """Update the destination picker's path and editability."""
        picker = self.m_dirPicker_librarypath
        team = None if self.backend.local_lib else self.team_link.library
        self.m_staticText_librarypath.SetLabel(
            "Library save location (team library):" if team else "Library save location:"
        )
        if team:
            picker.SetPath(str(team.path))
            picker.Enable(False)
            picker.SetToolTip(
                f"Local copy of the team library '{team.name}', linked by the project. "
                "KiCad manages this folder. Tick 'Save local' to import into the project "
                "folder instead."
            )
        elif self.backend.local_lib:
            picker.SetPath(self.kicad_project or "")
            picker.Enable(not self.project_detected_by_kicad)
            picker.SetToolTip("KiCad project folder")
        else:
            picker.SetPath(self.backend.config.get_DEST_PATH())
            picker.Enable(True)
            picker.SetToolTip("Global library folder")
        self.Layout()

    def _set_project_dir(self, path: str) -> None:
        """Use a manually selected folder as the project folder."""
        self.kicad_project = path
        self.project_detected_by_kicad = False
        self.m_dirPicker_librarypath.SetPath(path)
        self.backend.folder_handler.known_files = set()
        self.backend.print_to_buffer(f"KiCad Project (selected manually): {path}")
        if not any(Path(path).glob("*.kicad_pro")):
            self.backend.print_to_buffer("Warning: No .kicad_pro file found in this folder.")

    def _ask_project_dir(self) -> None:
        """Ask for the project folder when KiCad did not report one."""
        with wx.DirDialog(
            self,
            "No KiCad project detected - select the project folder",
            style=wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST,
        ) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self._set_project_dir(dlg.GetPath())

    def _detect_project_dir(self) -> None:
        """Ask KiCad for its project, which may have been opened after plugin start."""
        self.backend.kicad_app.refresh_project_info()
        project_dir = self.backend.kicad_app.get_project_dir()
        if project_dir and project_dir != self.kicad_project:
            self.kicad_project = project_dir
            self.project_detected_by_kicad = True
            self.backend.print_to_buffer(f"KiCad Project: {self.kicad_project}")

    def _team_link(self) -> TeamLink:
        """Find the team library that the project links; a failure never stops an import."""
        try:
            settings = self.backend.kicad_settings
            variables = {**settings.variables(), **(KiCadApp._kicad_parent_environment() or {})}
            name = self.backend.kicad_app.project_name if self.project_detected_by_kicad else None
            return find_team_link(
                self.kicad_project,
                name,
                variables,
                Path(settings.SettingPath).name,
                Path(settings.SettingPath),
            )
        except Exception as e:
            logging.exception("Team library check failed")
            self.backend.print_to_buffer(f"The team library setup could not be checked: {e}")
            return TeamLink()

    def _resolve_project_dir(self) -> str | None:
        """Return the project folder for local mode, asking for it if needed."""
        if not self.kicad_project:
            self._detect_project_dir()

        if self.kicad_project and not Path(self.kicad_project).is_dir():
            self.backend.print_to_buffer(
                f"Error: KiCad project directory does not exist: {self.kicad_project}"
            )
            logging.error(f"KiCad project directory invalid: {self.kicad_project}")
            self.kicad_project = None
            self.project_detected_by_kicad = False

        self._update_library_picker()
        if not self.kicad_project:
            self._ask_project_dir()

        if not self.kicad_project:
            self.backend.print_to_buffer(
                "Error: 'Save local' is selected, but no KiCad project folder is set."
            )
            self.backend.print_to_buffer("Please either:")
            self.backend.print_to_buffer("  1. Select the project folder, or")
            self.backend.print_to_buffer("  2. Uncheck 'Save local' to use the global library path")
            logging.warning("Local library mode selected but no KiCad project folder set")
            return None

        return self.kicad_project

    def _update_button_label(self) -> None:
        """Update the main button label based on current state."""
        if self.backend.run_thread:
            self.m_button.Label = "automatic import / press to stop"
        else:
            self.m_button.Label = "Start"

    def update_display(self, status: ResultEvent) -> None:
        """Update the text display with new status."""
        self.m_text.SetValue(status.data)
        self.m_text.SetInsertionPointEnd()

    def m_checkBoxLocalLibOnCheckBox(self, event: wx.CommandEvent) -> None:
        """Handle local library checkbox change."""
        old_local_lib = self.backend.local_lib
        self.backend.local_lib = self.m_checkBoxLocalLib.IsChecked()
        if self.backend.local_lib and not old_local_lib:
            self._resolve_project_dir()
        else:
            if not self.backend.local_lib:
                self.team_link = self._team_link()
            self._update_library_picker()

        # Print change information
        if old_local_lib != self.backend.local_lib:
            self._print_path_change("library_mode")

        event.Skip()

    def m_checkBoxSingleLibOnCheckBox(self, event: wx.CommandEvent) -> None:
        """Handle single library name checkbox change."""
        enabled = self.m_checkBoxSingleLib.IsChecked()
        self.m_textCtrl_libname.Show(enabled)
        self.Layout()
        if enabled:
            name = self.m_textCtrl_libname.GetValue().strip()
            self.backend.importer.lib_name = name if name else None
        else:
            self.backend.importer.lib_name = None
        event.Skip()

    def on_close(self, event: wx.CloseEvent) -> None:
        """Handle window close event with robust cleanup."""
        try:
            if not self.backend.run_thread:
                # No automatic import active: Always close everything completely
                self._safe_cleanup(close_ipc=not self.fallback_mode)
                logging.info("No auto import: Closing everything completely")
                event.Skip()

            elif self.fallback_mode:
                # Fallback mode + auto import: Close GUI but keep background thread
                choice = self._confirm_background_process()
                if choice == "cancel":
                    event.Veto()
                    return
                elif choice == "background":
                    self._safe_cleanup(close_ipc=False, stop_backend=False)
                    logging.info("Fallback mode: GUI closed, background thread continues")
                    event.Skip()  # Close GUI completely
                    return
                else:  # choice == "close"
                    self._safe_cleanup(close_ipc=False, stop_backend=True)
                    logging.info("Fallback mode: Everything stopped")
                    event.Skip()

            else:
                # IPC mode + auto import: Minimize window, keep everything running
                choice = self._confirm_background_process()
                if choice == "cancel":
                    event.Veto()
                    return
                elif choice == "background":
                    self._safe_cleanup(close_ipc=False, stop_backend=False)
                    if not self.IsIconized():
                        self.Iconize(True)
                    logging.info(
                        "IPC mode: Frontend minimized, running in background with IPC active"
                    )
                    event.Veto()  # Prevent actual closing
                    return
                else:  # choice == "close"
                    self._safe_cleanup(close_ipc=True, stop_backend=True)
                    logging.info("IPC mode: Everything stopped")
                    event.Skip()

        except Exception as e:
            logging.exception(f"Error during close event: {e}")
            # Force cleanup on any exception
            try:
                self._safe_cleanup(close_ipc=not self.fallback_mode, stop_backend=True)
            except Exception:
                pass
            event.Skip()

    def _safe_cleanup(self, close_ipc: bool = True, stop_backend: bool = True) -> None:
        """Perform safe cleanup with error handling."""
        try:
            self._save_settings()
        except Exception as e:
            logging.warning(f"Failed to save settings during cleanup: {e}")

        if stop_backend:
            try:
                self.backend.run_thread = False
            except Exception as e:
                logging.warning(f"Failed to stop backend thread: {e}")

        try:
            if self.thread:
                self.thread.stop_thread = True
        except Exception as e:
            logging.warning(f"Failed to stop monitoring thread: {e}")

        if close_ipc:
            try:
                instance_manager.stop_server()
            except Exception as e:
                logging.warning(f"Failed to stop IPC server: {e}")

    def _confirm_background_process(self) -> str:
        """Confirm what to do when background process is running."""
        msg = (
            "Import process runs in automatic mode.\n\n"
            "- HIDE: Keep running, hide window\n"
            "- STOP: Stop import and close\n"
            "- CANCEL: Back to window"
        )

        dlg = wx.MessageDialog(
            None,
            msg,
            "Import Running",
            wx.YES_NO | wx.CANCEL | wx.ICON_QUESTION,
        )

        dlg.SetYesNoLabels("&Hide", "&Stop")

        result = dlg.ShowModal()
        dlg.Destroy()

        if result == wx.ID_YES:
            return "background"
        elif result == wx.ID_NO:
            return "close"
        else:
            return "cancel"

    def _save_settings(self) -> None:
        """Save current settings to backend and persistent config."""
        self.backend.auto_import = self.m_autoImport.IsChecked()
        self.backend.overwrite_import = self.m_overwrite.IsChecked()
        self.backend.compress_models = self.m_checkBoxCompressModels.IsChecked()
        self.backend.local_lib = self.m_checkBoxLocalLib.IsChecked()
        self.backend.config.set_value("auto_import", str(self.backend.auto_import))
        self.backend.config.set_value("overwrite_import", str(self.backend.overwrite_import))
        self.backend.config.set_value("local_lib", str(self.backend.local_lib))
        self.backend.config.set_value("single_lib", str(self.m_checkBoxSingleLib.IsChecked()))
        self.backend.config.set_value("lib_name", self.m_textCtrl_libname.GetValue().strip())
        self.backend.config.set_value(
            "compress_models", str(self.m_checkBoxCompressModels.IsChecked())
        )

    def BottonClick(self, event: wx.CommandEvent) -> None:
        """Handle main button click."""
        if self.backend.run_thread:
            self._stop_import()
        elif self._update_backend_settings():
            self._start_import()

        event.Skip()

    def _update_backend_settings(self) -> bool:
        """Sync GUI settings and report whether the destination is usable."""
        # Update single library name
        if self.m_checkBoxSingleLib.IsChecked():
            name = self.m_textCtrl_libname.GetValue().strip()
            self.backend.importer.lib_name = name if name else None
        else:
            self.backend.importer.lib_name = None

        # Handle overwrite setting change
        overwrite_changed = self.m_overwrite.IsChecked() and not self.backend.overwrite_import
        if overwrite_changed:
            self.backend.folder_handler.known_files = set()

        self._save_settings()

        if self.backend.local_lib:
            if not self._resolve_project_dir():
                return False
        else:
            self._detect_project_dir()  # a project that KiCad reports wins over a chosen folder
            self.team_link = self._team_link()
            if self.team_link.note != self._last_note:
                self._last_note = self.team_link.note
                if self.team_link.note:
                    self.backend.print_to_buffer(self.team_link.note)

        destination = resolve_destination(
            self.backend.local_lib,
            self.kicad_project,
            self.team_link,
            self.backend.config.get_DEST_PATH(),
        )
        self._update_library_picker()
        if destination.error or destination.path is None:
            message = f"{destination.error} Nothing was imported."
            if self.backend.run_thread:
                self._stop_import()
                message += " Automatic import was stopped."
            self.backend.print_to_buffer(message)
            return False

        kicad_link = destination.prefix
        if kicad_link is None:
            kicad_link = find_library_prefix(
                destination.path,
                self.backend.kicad_settings,
                open_project_settings(self.backend, self.kicad_project),
                team_root=self.team_link.root,
            )
            logging.info(f"KiCad path of {destination.path}: {kicad_link}")

        # All at once, so that a running automatic import never sees a half-changed state
        importer = self.backend.importer
        with self.backend.import_lock:
            importer.force_lf = destination.library is not None
            importer.set_DEST_PATH(destination.path)
            importer.KICAD_3RD_PARTY_LINK = kicad_link
            self.backend.team_library = destination.library
        if self._destination_info() != self._last_destination:
            self._print_path_change("library_mode")
        return True

    def _stop_import(self) -> None:
        """Stop the import process."""
        self.backend.run_thread = False
        self.m_button.Label = "Start"

    def _start_import(self) -> None:
        """Start the import process."""
        self.backend.run_thread = False
        self.backend.find_and_import_new_files()
        self.m_button.Label = "Start"

        if self.backend.auto_import:
            self.backend.run_thread = True
            self.m_button.Label = "automatic import / press to stop"

            import_thread = Thread(target=self.backend.find_and_import_new_files)
            import_thread.start()

        self._check_and_show_library_warnings()

    def _check_and_show_library_warnings(self) -> None:
        """Check the library settings, offer to add missing entries and report the rest."""
        project = open_project_settings(self.backend, self.kicad_project)
        check = check_library_import(self.backend, project)

        if check.missing and project and self._confirm_adding_libraries(check, project):
            for entry in check.missing:
                try:
                    project.add_library_entry(entry)
                    self.backend.print_to_buffer(f"Added to {entry.table}: {entry.name}")
                except Exception as e:
                    logging.exception(f"Failed to add {entry.name} to {entry.table}")
                    self.backend.print_to_buffer(f"Could not add {entry.name}: {e}")
            check = check_library_import(self.backend, project)

        message = check.message()
        if check.missing and not project:
            message = (
                "\nNo open KiCad project was detected, so its library tables could not be "
                "checked. Open the project in KiCad and import again.\n" + message
            )
        if message:
            self._show_library_warning(message)

        if self.backend.files_imported:
            imported_into = self.backend.imported_into
            self.backend.files_imported = False
            self.backend.imported_into = set()
            for name in sorted(n for n in imported_into if n):
                self.backend.print_to_buffer(
                    f"Imported into your local copy of the team library '{name}'. The changes "
                    "stay on this computer until you check them in with 'Check In Team Library "
                    "Changes...' in KiCad. New 3D model files may be left out of the check-in: "
                    "make sure the files in the .3dshapes folders are included."
                )
            if None in imported_into:
                self.backend.print_to_buffer(
                    "If KiCad is already open, reopen the project to see the new parts."
                )

    def _confirm_adding_libraries(self, check: LibraryCheck, project: KiCad_Settings) -> bool:
        """Ask whether the missing entries may be added to the project's library tables."""
        entries = "".join(
            f"\n  {entry.table}: {entry.name} -> {entry.uri}" for entry in check.missing
        )
        dlg = wx.MessageDialog(
            self,
            "KiCad does not know these libraries yet, so their parts cannot be used:\n"
            f"{entries}\n\n"
            f"Add them to the project {project.SettingPath}?\n"
            "A backup of each changed library table is kept.",
            "Add to project libraries?",
            wx.YES_NO | wx.ICON_QUESTION,
        )
        try:
            return bool(dlg.ShowModal() == wx.ID_YES)
        finally:
            dlg.Destroy()

    def _show_library_warning(self, msg: str) -> None:
        """Show library configuration warning dialog."""
        full_msg = (
            f"{msg}\n\n"
            "More information can be found in the README for the integration into KiCad.\n"
            "github.com/Steffen-W/Import-LIB-KiCad-Plugin\n"
            "Some configurations require a KiCad restart to be detected correctly."
        )

        dlg = wx.MessageDialog(None, full_msg, "WARNING", wx.OK | wx.ICON_WARNING)

        if dlg.ShowModal() == wx.ID_OK:
            separator = "\n" + "=" * 50 + "\n"
            self.backend.print_to_buffer(separator + full_msg + separator)

    def DirChange(self, event: wx.CommandEvent) -> None:
        """Handle directory path changes."""
        old_src = self.backend.config.get_SRC_PATH()
        new_src = self.m_dirPicker_sourcepath.GetPath()
        self.backend.config.set_SRC_PATH(new_src)
        if old_src != new_src:
            self.backend.folder_handler.known_files = set()
            self._print_path_change("source", new_src)

        new_dest = self.m_dirPicker_librarypath.GetPath()
        if self.backend.local_lib:
            if new_dest and new_dest != self.kicad_project:
                self._set_project_dir(new_dest)
        elif self.team_link.library:
            pass  # the picker shows the team library, not the global destination
        elif new_dest and new_dest != self.backend.config.get_DEST_PATH():
            self.backend.config.set_DEST_PATH(new_dest)
            self.backend.folder_handler.known_files = set()
            self._print_path_change("destination", new_dest)

        event.Skip()

    def OnComponentSearch(self, event: wx.CommandEvent) -> None:
        """Open component search and import its confirmed selection."""
        if self.search_dialog is None:
            try:
                from .component_search import SearchDialog
            except ImportError:
                from component_search import (  # type: ignore[import-not-found,no-redef]
                    SearchDialog,
                )

            # Preserve search results when the dialog is reopened.
            self.search_dialog = SearchDialog(self, on_select=self.m_textCtrl2.SetValue)

        if self.search_dialog.ShowModal() == wx.ID_OK:
            lcsc = self.search_dialog.get_lcsc()
            if lcsc:
                self.m_textCtrl2.SetValue(lcsc)
                self._import_easyeda()
        event.Skip()

    def ButtomManualImport(self, event: wx.CommandEvent) -> None:
        """Handle manual EasyEDA import."""
        self._import_easyeda()
        event.Skip()

    def _import_easyeda(self) -> None:
        """Import the component entered in the LCSC field."""
        if not self._update_backend_settings():
            return
        try:
            self._perform_easyeda_import()
        except Exception as e:
            error_msg = f"Error: {e}\nPython version: {sys.version}"
            self.backend.print_to_buffer(error_msg)
            logging.exception("EasyEDA import failed")
        self._check_and_show_library_warnings()

    def _perform_easyeda_import(self) -> None:
        """Perform EasyEDA component import."""
        try:
            from .impart_easyeda import (
                ImportConfig,
                import_easyeda_component,
                parse_lcsc_ids,
            )
        except ImportError:
            try:
                from impart_easyeda import (  # type: ignore[no-redef]
                    ImportConfig,
                    import_easyeda_component,
                    parse_lcsc_ids,
                )
            except ImportError as e:
                error_msg = f"Failed to import EasyEDA module: {e}\n\nThis usually means easyeda2kicad is not properly installed or has missing dependencies."
                self.backend.print_to_buffer(error_msg)
                logging.error(f"EasyEDA import module not available: {e}")

                wx.MessageBox(
                    f"EasyEDA Import Error!\n\n{error_msg}\n\n"
                    "Solutions:\n"
                    "1. Run 'install_dependencies.py' to reinstall dependencies\n"
                    "2. Check plugin.log for detailed error information\n"
                    "3. Restart KiCad after fixing dependencies",
                    "Import Error",
                    wx.OK | wx.ICON_ERROR,
                )
                return

        config = ImportConfig(
            base_folder=self.backend.importer.DEST_PATH,
            lib_name=self.backend.importer.lib_name or "EasyEDA",
            overwrite=self.m_overwrite.IsChecked(),
            lib_var=self.backend.importer.KICAD_3RD_PARTY_LINK,
            compress_models=self.m_checkBoxCompressModels.IsChecked(),
            force_lf=self.backend.importer.force_lf,
        )

        try:
            component_ids = parse_lcsc_ids(self.m_textCtrl2.GetValue())
        except ValueError as e:
            logging.error(f"Invalid component ID input: {e}")
            wx.MessageBox(str(e), "Invalid Component ID", wx.OK | wx.ICON_WARNING)
            return

        imported = 0
        try:
            for component_id in component_ids:
                import_easyeda_component(
                    component_id=component_id,
                    config=config,
                    print_func=self.backend.print_to_buffer,
                )
                self.backend.print_to_buffer("")
                logging.info(f"Successfully imported EasyEDA component {component_id}")
                self.backend.note_import()
                imported += 1

        except (RuntimeError, ValueError) as e:
            failed_id = component_ids[imported]
            error_msg = f"Error importing {failed_id}: {e}"
            logging.error(error_msg)
            error_msg += _import_progress(imported, len(component_ids))
            wx.MessageBox(error_msg, "Import Error", wx.OK | wx.ICON_ERROR)

        except Exception as e:
            failed_id = component_ids[imported]
            error_msg = f"Unexpected error importing {failed_id}: {e}"
            self.backend.print_to_buffer(error_msg)
            logging.exception(f"Unexpected error importing {failed_id}")
            error_msg += _import_progress(imported, len(component_ids))
            wx.MessageBox(error_msg, "Unexpected Error", wx.OK | wx.ICON_ERROR)


def _import_progress(imported: int, total: int) -> str:
    """Note on the parts already imported when a multi-part import stops early."""
    if total == 1:
        return ""
    return f"\n\n{imported} of {total} components were imported before the error."


def create_backend_handler() -> ImpartBackend:
    """Create a new backend handler instance."""
    try:
        backend = ImpartBackend()
        logging.info("Created new backend handler")
        return backend
    except Exception:
        logging.exception("Failed to create backend handler")
        raise


if __name__ == "__main__":
    logging.info("Starting application in standalone mode")

    if instance_manager.is_already_running():
        logging.info("Plugin already running - focus command sent")
        sys.exit(0)

    try:
        app = wx.App()
        frontend = ImpartFrontend(fallback_mode=False)

        if not instance_manager.start_server(frontend):
            logging.warning("Failed to start IPC server - continuing anyway")

        wx.CallAfter(frontend.Raise)
        frontend.ShowModal()
        frontend.Destroy()
        logging.info("Application finished successfully")

    except Exception:
        logging.exception("Failed to run standalone application")
        raise
    finally:
        instance_manager.stop_server()

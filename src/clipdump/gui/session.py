"""What the pages share: the output folder with its source folders, the last scan, what was
selected to be compressed, and the remembered choices.

Settings (QSettings) only remember the last output folder and choices to pre-fill: preset,
encoder, audio. The source folders live in the output folder's `sources.json`, shared with the
CLI. Nothing stored here changes what counts as verified or done; that is always decided by the
core from the files on disk.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, QSettings, Signal

from clipdump.core.overview import LibraryOverview
from clipdump.core.presets import DEFAULT_PRESET, PRESETS, get_preset
from clipdump.core.setup import no_output_yet
from clipdump.core.sources import SourcesError, load_layout
from clipdump.core.vault import default_vault_path

ORGANIZATION = "clipdump"
APPLICATION = "clipdump-gui"


class Session(QObject):
    folders_changed = Signal()  # the output folder, the source folders or a name changed
    overview_changed = Signal()  # a new scan result (or none) for the current folders
    library_changed = Signal()  # files were written or moved: the last scan is out of date
    selection_changed = Signal()  # what the Overview page chose to compress

    def __init__(self, settings: QSettings | None = None) -> None:
        super().__init__()
        self.settings = settings or QSettings(ORGANIZATION, APPLICATION)
        self.overview: LibraryOverview | None = None
        self.layout = no_output_yet()
        self.layout_error: SourcesError | None = None  # sources.json could not be read
        # Game folders and single clips chosen on the Overview page, for the Compress page.
        self.selection: tuple[Path, ...] = ()
        self.reload()

    # --- Folders ---

    @property
    def out_dir(self) -> Path | None:
        value = self.settings.value("folders/output", "")
        return Path(str(value)) if value else None

    @property
    def ready(self) -> bool:
        """The setup is done: there is an output folder that knows its source folders."""
        return self.out_dir is not None and bool(self.layout.sources or self.layout.needs_update)

    @property
    def vault_path(self) -> Path | None:
        return default_vault_path(self.out_dir) if self.out_dir is not None else None

    def set_out_dir(self, out_dir: Path | None) -> None:
        changed = out_dir != self.out_dir
        self.settings.setValue("folders/output", str(out_dir) if out_dir else "")
        if changed:
            self.selection = ()
            self.set_overview(None)  # a scan of other folders no longer applies
        self.reload()

    # For the pages that are not rebuilt yet (removed with the last of them).
    @property
    def library(self) -> Path | None:
        value = self.settings.value("folders/library", "")
        return Path(str(value)) if value else None

    def set_folders(self, library: Path | None, out_dir: Path | None) -> None:
        if (library, out_dir) != (self.library, self.out_dir):
            self.settings.setValue("folders/library", str(library) if library else "")
            self.set_overview(None)
            self.set_out_dir(out_dir)

    def reload(self) -> None:
        """Read the source folders again (they changed, or may have: the CLI shares them)."""
        self.layout_error = None
        out = self.out_dir
        try:
            self.layout = load_layout(out) if out is not None else no_output_yet()
        except SourcesError as exc:
            self.layout, self.layout_error = no_output_yet(), exc
        self.folders_changed.emit()

    # --- The last scan ---

    def set_overview(self, overview: LibraryOverview | None) -> None:
        self.overview = overview
        self.overview_changed.emit()

    def select(self, targets: tuple[Path, ...]) -> None:
        self.selection = targets
        self.selection_changed.emit()

    # --- Remembered choices ---

    def choice(self, key: str, default: str) -> str:
        return str(self.settings.value(f"choices/{key}", default))

    def remember(self, key: str, value: str) -> None:
        self.settings.setValue(f"choices/{key}", value)

    @property
    def preset_name(self) -> str:
        name = self.choice("preset", DEFAULT_PRESET)
        return name if name in PRESETS else DEFAULT_PRESET

    def set_preset(self, name: str) -> None:
        """The quality to compress with. All estimates in the app follow it."""
        if name != self.preset_name:
            self.remember("preset", name)
            if self.overview is not None:
                self.set_overview(self.overview.for_preset(get_preset(name)))

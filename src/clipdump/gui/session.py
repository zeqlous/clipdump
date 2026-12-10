"""What the pages share: the chosen library and output folders, the last scan, and the
remembered settings.

Settings (QSettings) only remember choices to pre-fill: folders, preset, encoder, audio mode.
Nothing stored here changes what counts as verified or done; that is always decided by the
core from the files on disk.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, QSettings, Signal

from clipdump.core.overview import LibraryOverview
from clipdump.core.presets import DEFAULT_PRESET, PRESETS
from clipdump.core.vault import default_vault_path

ORGANIZATION = "clipdump"
APPLICATION = "clipdump-gui"


class Session(QObject):
    folders_changed = Signal()
    overview_changed = Signal()  # a new scan result (or none) for the current folders
    library_changed = Signal()  # files were written or moved: views should refresh

    def __init__(self, settings: QSettings | None = None) -> None:
        super().__init__()
        self.settings = settings or QSettings(ORGANIZATION, APPLICATION)
        self.overview: LibraryOverview | None = None

    # --- Folders ---

    def _path(self, key: str) -> Path | None:
        value = self.settings.value(key, "")
        return Path(str(value)) if value else None

    @property
    def library(self) -> Path | None:
        return self._path("folders/library")

    @property
    def out_dir(self) -> Path | None:
        return self._path("folders/output")

    @property
    def vault_path(self) -> Path | None:
        return default_vault_path(self.out_dir) if self.out_dir is not None else None

    def set_folders(self, library: Path | None, out_dir: Path | None) -> None:
        if (library, out_dir) == (self.library, self.out_dir):
            return
        self.settings.setValue("folders/library", str(library) if library else "")
        self.settings.setValue("folders/output", str(out_dir) if out_dir else "")
        self.set_overview(None)  # a scan of other folders no longer applies
        self.folders_changed.emit()

    def set_overview(self, overview: LibraryOverview | None) -> None:
        self.overview = overview
        self.overview_changed.emit()

    # --- Remembered choices ---

    def choice(self, key: str, default: str) -> str:
        return str(self.settings.value(f"choices/{key}", default))

    def remember(self, key: str, value: str) -> None:
        self.settings.setValue(f"choices/{key}", value)

    @property
    def preset_name(self) -> str:
        name = self.choice("preset", DEFAULT_PRESET)
        return name if name in PRESETS else DEFAULT_PRESET

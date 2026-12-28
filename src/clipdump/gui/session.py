"""What the pages share: the output folder with its source folders, the last scan, what was
selected to be compressed, and the remembered choices.

Settings (QSettings) only remember the output folders used lately, the last one, choices to
pre-fill (preset, encoder, audio, theme), the clip that was edited last with its marks, and where
the window was. The source folders live in the output folder's
`sources.json`, shared with the CLI. Nothing stored here changes what counts as verified or done;
that is always decided by the core from the files on disk.

The last scan of each output folder is also kept (core/overview_cache.py), in the app's own data
folder, so it can be shown again without scanning.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path

from PySide6.QtCore import QByteArray, QObject, QSettings, QStandardPaths, Signal

from clipdump.core import overview_cache
from clipdump.core.overview import LibraryOverview
from clipdump.core.presets import DEFAULT_PRESET, PRESETS, get_preset
from clipdump.core.setup import no_output_yet
from clipdump.core.sources import SourcesError, load_layout
from clipdump.core.vault import default_vault_path
from clipdump.gui.journey_task import Steps, read_steps
from clipdump.gui.steps import NAMES, Step
from clipdump.gui.tasks import Task

ORGANIZATION = "clipdump"
APPLICATION = "clipdump-gui"
MOST_RECENT = 8
RECENT_KEY = "recent/outputs"
LAST_CLIP_KEY = "clip/last"
WINDOW_KEY = "window/geometry"
OPENS_WITH = ("ask", "storage", "clips")  # "When clipdump opens": Home, or straight to an area


@dataclass(frozen=True, slots=True)
class Recent:
    out: Path
    opened: datetime | None


@dataclass(frozen=True, slots=True)
class LastClip:
    """The clip that was open in Cut or share, with the marks as seconds."""

    path: Path
    mark_in: float | None = None
    mark_out: float | None = None


def open_settings(profile: str = "") -> QSettings:
    """The app's settings. A profile has settings and saved scans of its own, so the app can be
    tried out (`--profile test`) without opening the library that is in daily use."""
    return QSettings(ORGANIZATION, f"{APPLICATION}-{profile}" if profile else APPLICATION)


def data_dir(settings: QSettings) -> Path:
    """Beside the settings file if there is one (tests), else the app's local data folder."""
    if settings.format() == QSettings.Format.IniFormat:
        return Path(settings.fileName()).parent
    location = QStandardPaths.StandardLocation.GenericDataLocation
    return Path(QStandardPaths.writableLocation(location)) / ORGANIZATION


def _cache_dir(settings: QSettings) -> Path:
    if settings.format() == QSettings.Format.IniFormat:
        return data_dir(settings) / "scans"
    scans = "scans" + settings.applicationName().removeprefix(APPLICATION)  # "scans-test"
    return data_dir(settings) / scans


class Session(QObject):
    folders_changed = Signal()  # the output folder, the source folders or a name changed
    overview_changed = Signal()  # a new scan result (or none) for the current folders
    library_changed = Signal()  # files were written or moved: the last scan is out of date
    selection_changed = Signal()  # what the Overview page chose to compress
    steps_changed = Signal()  # `steps` or `running` changed
    clip_job_changed = Signal()

    def __init__(self, settings: QSettings | None = None) -> None:
        super().__init__()
        self.settings = settings or open_settings()
        self.overview: LibraryOverview | None = None
        self.layout = no_output_yet()
        self.layout_error: SourcesError | None = None  # sources.json could not be read
        # Game folders and single clips chosen on the Overview page, for the Compress page.
        self.selection: tuple[Path, ...] = ()
        self.cache_dir = _cache_dir(self.settings)
        self.steps: Steps | None = None  # the four steps, once read (`update_steps`)
        self.running: dict[Step, str] = {}  # what a page is doing right now, in words
        self.undoing: Step | None = None  # the step whose page an Undo runs on
        self.clip_job = ""  # what Clip editing is making right now, in words
        self._steps_task: Task | None = None
        self._steps_done: Task | None = None
        self._steps_again = False
        # Connected before any page is, so every page sees the list as the run left it.
        self.library_changed.connect(self.read_again)
        self.reload()
        self._note_recent()
        self.overview = self._saved_scan()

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
            self.steps = None  # they are another library's
            self.set_overview(None)  # a scan of other folders no longer applies
        self.reload()
        if self.ready and out_dir is not None:
            self._write_recent([Recent(out_dir, datetime.now().astimezone()), *self.recent()])
        if changed:
            self.set_overview(self._saved_scan())

    def reload(self) -> None:
        """Read the source folders again (they changed, or may have: the CLI shares them)."""
        self._read_layout()
        self.folders_changed.emit()

    def read_again(self) -> None:
        """After a run: a compress records the names of its games, and the retention period is kept
        in the same file. The pages only hear about it if something is different."""
        before = (self.layout, str(self.layout_error))
        self._read_layout()
        if before != (self.layout, str(self.layout_error)):
            self.folders_changed.emit()

    def _read_layout(self) -> None:
        self.layout_error = None
        out = self.out_dir
        try:
            self.layout = load_layout(out) if out is not None else no_output_yet()
        except SourcesError as exc:
            self.layout, self.layout_error = no_output_yet(), exc

    # --- Output folders used lately ---

    def recent(self) -> list[Recent]:
        """Newest first."""
        try:
            stored = json.loads(str(self.settings.value(RECENT_KEY, "[]")))
            return [
                Recent(Path(out), datetime.fromisoformat(when) if when else None)
                for out, when in stored
            ]
        except (ValueError, TypeError):
            return []

    def _write_recent(self, entries: list[Recent]) -> None:
        kept: dict[Path, Recent] = {}
        for entry in entries:
            kept.setdefault(entry.out, entry)
        stored = [
            [str(e.out), e.opened.isoformat() if e.opened else ""]
            for e in list(kept.values())[:MOST_RECENT]
        ]
        self.settings.setValue(RECENT_KEY, json.dumps(stored))

    def _note_recent(self) -> None:
        """The folder remembered by an older version belongs in the list too."""
        out = self.out_dir
        if out is not None and self.ready and all(e.out != out for e in self.recent()):
            self._write_recent([*self.recent(), Recent(out, None)])

    def forget(self, out: Path) -> None:
        """Take an output folder off the list. No file of it is touched."""
        self._write_recent([e for e in self.recent() if e.out != out])
        overview_cache.cache_path(self.cache_dir, out).unlink(missing_ok=True)
        if out == self.out_dir:
            self.set_out_dir(None)

    # --- The last scan ---

    def set_overview(self, overview: LibraryOverview | None) -> None:
        self.overview = overview
        self.overview_changed.emit()

    def scanned(self, overview: LibraryOverview) -> None:
        """A scan finished: show it, and keep it for next time."""
        try:
            path = overview_cache.cache_path(self.cache_dir, overview.out_dir)
            overview_cache.save(path, overview)
        except OSError:
            pass  # only costs showing it without a scan next time
        self.set_overview(overview)

    def _saved_scan(self) -> LibraryOverview | None:
        out = self.out_dir
        if out is None or not self.ready:
            return None
        path = overview_cache.cache_path(self.cache_dir, out)
        return overview_cache.load(path, self.layout, get_preset(self.preset_name))

    def select(self, targets: tuple[Path, ...]) -> None:
        self.selection = targets
        self.selection_changed.emit()

    # --- The four steps ---

    def update_steps(self) -> None:
        """Read the state of the steps again, in the background. Never scans."""
        if self._steps_task is not None:
            self._steps_again = True
            return
        out, layout, overview = self.out_dir, self.layout, self.overview
        scanned_before = False
        if out is not None and overview is None:
            scanned_before = overview_cache.cache_path(self.cache_dir, out).is_file()
        task = Task(partial(read_steps, out, layout, overview, scanned_before))
        task.succeeded.connect(self._steps_read)
        task.ended.connect(self._steps_ended)
        self._steps_task = task
        task.start()

    @property
    def reading_steps(self) -> bool:
        return self._steps_task is not None

    def _steps_read(self, steps: object) -> None:
        assert isinstance(steps, Steps)
        if not self._steps_again:  # else: already out of date
            self.steps = steps
            self.steps_changed.emit()

    def _steps_ended(self) -> None:
        task, self._steps_task = self._steps_task, None
        if task is not None:
            task.wait()
        self._steps_done = task  # not freed inside its own signal
        if self._steps_again:
            self._steps_again = False
            self.update_steps()

    def set_running(self, step: Step, words: str | None) -> None:
        """What is running for a step right now; None when it has ended."""
        if self.running.get(step) == words:
            return
        if words is None:
            del self.running[step]
        else:
            self.running[step] = words
        self.steps_changed.emit()

    def set_undoing(self, step: Step | None) -> None:
        """An Undo runs on the page of `step`; None when it has ended. Apart from `running`: other
        work of that page can start and end meanwhile, and must not wipe this out."""
        if step is not self.undoing:
            self.undoing = step
            self.steps_changed.emit()

    def working(self) -> dict[Step, str]:
        """What runs for each step right now, in words."""
        return self.running | ({self.undoing: "Undoing..."} if self.undoing is not None else {})

    def set_clip_job(self, words: str) -> None:
        """What Clip editing is making right now; "" when it has ended. Apart from `running`: it
        is not a step, and nothing about the library changes with it."""
        if words != self.clip_job:
            self.clip_job = words
            self.clip_job_changed.emit()

    def library_work(self) -> list[str]:
        """What runs for the library right now, a line for each step."""
        return [f"{NAMES[step]}: {words}" for step, words in self.working().items()]

    def shutdown(self) -> None:
        self._steps_again = False
        if self._steps_task is not None:
            self._steps_task.wait()

    # --- Settings ---

    @property
    def theme(self) -> str:
        mode = self.choice("theme", "system")
        return mode if mode in ("system", "light", "dark") else "system"

    def set_theme(self, mode: str) -> None:
        self.remember("theme", mode)

    @property
    def opens_with(self) -> str:
        """One of `OPENS_WITH`."""
        value = self.choice("opens_with", OPENS_WITH[0])
        return value if value in OPENS_WITH else OPENS_WITH[0]

    def set_opens_with(self, value: str) -> None:
        self.remember("opens_with", value)

    # --- Where the user left off ---

    @property
    def last_clip(self) -> LastClip | None:
        try:
            path, mark_in, mark_out = json.loads(str(self.settings.value(LAST_CLIP_KEY, "")))
            return LastClip(
                Path(path),
                None if mark_in is None else float(mark_in),
                None if mark_out is None else float(mark_out),
            )
        except (ValueError, TypeError):
            return None

    def set_last_clip(self, clip: LastClip) -> None:
        if clip != self.last_clip:
            stored = json.dumps([str(clip.path), clip.mark_in, clip.mark_out])
            self.settings.setValue(LAST_CLIP_KEY, stored)

    @property
    def window_place(self) -> QByteArray | None:
        """What `QWidget.saveGeometry` gave: Qt also checks that the screen is still there."""
        value = self.settings.value(WINDOW_KEY)
        return value if isinstance(value, QByteArray) else None

    def set_window_place(self, place: QByteArray) -> None:
        self.settings.setValue(WINDOW_KEY, place)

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

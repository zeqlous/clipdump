"""Command-line interface: a thin client over `clipdump.core`.

This module parses arguments, calls the core library, and renders results with Rich.
Anything that decides something (what to skip, what counts as verified) lives in the core.

Exit codes: 0 success, 1 some files failed or conflicted, 2 bad arguments or setup, 130 interrupted.
"""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Callable, Iterator
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    ProgressColumn,
    SpinnerColumn,
    Task,
    TaskID,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.progress import Progress as RichProgress
from rich.table import Column, Table
from rich.text import Text

from clipdump import __version__
from clipdump.core.analyze import FileAnalysis, analyze_library, summarize_by_game
from clipdump.core.batch import (
    BatchError,
    BatchHooks,
    BatchOptions,
    BatchResult,
    FileResult,
    Status,
    check_paths,
    run_batch,
)
from clipdump.core.compile import CompileResult, compile_clips, plan_compile
from clipdump.core.encoder import AudioMode, EncodeOptions
from clipdump.core.encoder import Progress as EncodeProgress
from clipdump.core.export import Codec, ExportPlan, ExportResult, detect_export_encoders, export
from clipdump.core.hwdetect import EncoderUnavailableError, detect_encoders, resolve_encoder
from clipdump.core.job import JobError, JobFailed, JobHooks
from clipdump.core.library import LibraryError, LibraryRoot, read_marker
from clipdump.core.lock import LockError, output_lock
from clipdump.core.presets import DEFAULT_PRESET, PRESETS, Encoder, Preset, get_preset
from clipdump.core.probe import MediaInfo
from clipdump.core.quarantine import (
    MoveResult,
    PurgeRefused,
    PurgeReport,
    QuarantineError,
    ReplaceRefused,
    State,
    confirm_and_replace,
    confirm_and_set_retention,
    is_interactive,
    load_manifest,
    load_retention,
    log_to_vault,
    plan_replace,
    purge,
    quarantine_root,
    restore,
    retention_preview,
    terminal_confirmation,
)
from clipdump.core.scan import ScanError, VideoFile
from clipdump.core.stats import StatsError, StatsReport, build_report
from clipdump.core.trim import trim
from clipdump.core.units import (
    format_bitrate,
    format_duration,
    format_saving,
    format_size,
    format_time,
    parse_size,
    parse_time,
)
from clipdump.core.vault import GameSnapshot, Vault, VaultError, default_vault_path
from clipdump.core.verify import VerifyOptions


class EncoderChoice(StrEnum):
    AUTO = "auto"
    NVENC = "nvenc"
    AMF = "amf"
    QSV = "qsv"
    CPU = "cpu"


class AudioChoice(StrEnum):
    ALL = "all"
    FIRST = "first"


class MixChoice(StrEnum):
    MIX = "mix"
    FIRST = "first"


class CodecChoice(StrEnum):
    H264 = "h264"
    HEVC = "hevc"


PRESET_HELP = f"Quality preset: {', '.join(PRESETS)}."
SSIM_HELP = (
    "Minimum SSIM (worst of 3 sampled segments) for an output to be kept. "
    "Default: the preset's ("
    + ", ".join(f"{p.name} {p.ssim_threshold:g}" for p in PRESETS.values())
    + ")."
)

app = typer.Typer(
    name="clipdump",
    help="Compress, verify, and organize large libraries of gameplay clips.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,
)


# --- Formatting helpers (pure) --------------------------------------------------------------


def _file_label(video: VideoFile) -> str:
    """Path within the game folder (the game itself has its own column)."""
    parts = video.relative.parts
    # `.name` rather than `parts[0]`: it is always a str, so type checkers need no proof
    # that the tuple is non-empty.
    return "/".join(parts[1:]) if len(parts) > 1 else video.relative.name


# --- Shared plumbing ------------------------------------------------------------------------


def _force_utf8() -> None:
    """Never crash on a file name the console's code page can't show (redirected output)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(ValueError, OSError):
                reconfigure(encoding="utf-8", errors="replace")


def _fail(message: str) -> NoReturn:
    Console(stderr=True).print(f"[bold red]error:[/] {escape(message)}")
    raise typer.Exit(2)


@contextlib.contextmanager
def _locked(out: Path, action: str) -> Iterator[None]:
    """Hold the output folder's lock for the whole command, including its retention purge and
    any question it asks. If another run is using the folder, this one stops with exit code 2."""
    try:
        with output_lock(out, action):
            yield
    except LockError as exc:
        _fail(str(exc))


def _load_preset(name: str) -> Preset:
    try:
        return get_preset(name)
    except ValueError as exc:
        _fail(str(exc))


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"clipdump {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_version_callback, is_eager=True, help="Show the version."
        ),
    ] = False,
) -> None:
    """Compress, verify, and organize large libraries of gameplay clips."""
    _force_utf8()


# --- scan -----------------------------------------------------------------------------------


def _file_table(analyses: list[FileAnalysis], preset_name: str) -> Table:
    table = Table(
        title=f"{len(analyses)} video file(s), preset: {preset_name}", header_style="bold"
    )
    table.add_column("Game", overflow="fold")
    table.add_column("File", overflow="fold")
    table.add_column("Size", justify="right")
    table.add_column("Codec")
    table.add_column("Video bitrate", justify="right")
    table.add_column("Est. saving", justify="right")
    table.add_column("Note", overflow="fold")

    previous: str | None = None
    for analysis in analyses:
        video = analysis.video
        game = video.game
        if previous is not None and game != previous:
            table.add_section()
        first_of_game = game != previous
        previous = game

        if analysis.info is None:
            codec, bitrate, saving = "?", "?", "-"
            note = f"[red]{escape(analysis.error or 'unreadable')}[/]"
        else:
            codec = analysis.info.video.codec_name
            bitrate = format_bitrate(analysis.info.estimated_video_bitrate)
            saving = format_saving(analysis.estimated_saving, video.size_bytes)
            note = f"[dim]{escape(analysis.skip)}[/]" if analysis.skip else ""
        table.add_row(
            escape(game) if first_of_game else "",
            escape(_file_label(video)),
            format_size(video.size_bytes),
            codec,
            bitrate,
            saving,
            note,
        )
    return table


def _game_table(analyses: list[FileAnalysis]) -> Table:
    table = Table(title="By game", header_style="bold")
    table.add_column("Game", overflow="fold")
    table.add_column("Files", justify="right")
    table.add_column("Size", justify="right")
    table.add_column("To compress", justify="right")
    table.add_column("Skipped", justify="right")
    table.add_column("Unreadable", justify="right")
    table.add_column("Est. saving", justify="right")
    for summary in summarize_by_game(analyses):
        table.add_row(
            escape(summary.game),
            str(summary.files),
            format_size(summary.size_bytes),
            str(summary.to_compress),
            str(summary.skipped),
            str(summary.unreadable),
            format_saving(summary.estimated_saving, summary.size_bytes),
        )
    return table


def _print_scan(
    console: Console, analyses: list[FileAnalysis], preset_name: str, *, summary_only: bool
) -> None:
    if not analyses:
        console.print("No video files found.")
        return
    if not summary_only:
        console.print(_file_table(analyses, preset_name))
    console.print(_game_table(analyses))

    total = sum(a.video.size_bytes for a in analyses)
    saving = sum(a.estimated_saving for a in analyses)
    to_compress = sum(1 for a in analyses if a.will_compress)
    skipped = sum(1 for a in analyses if a.skip is not None)
    unreadable = sum(1 for a in analyses if a.error is not None)
    console.print(
        f"\n{len(analyses)} file(s), {format_size(total)} in total: "
        f"{to_compress} to compress, {skipped} skipped, {unreadable} unreadable."
    )
    console.print(
        f"Estimated saving: [bold green]{format_saving(saving, total)}[/] "
        "(a rough estimate; `compress --dry-run` shows the per-file plan)."
    )


@app.command("scan")
def scan_cmd(
    path: Annotated[
        Path, typer.Argument(exists=True, help="Folder of clips (or one video file) to scan.")
    ],
    preset: Annotated[str, typer.Option("--preset", "-p", help=PRESET_HELP)] = DEFAULT_PRESET,
    summary: Annotated[
        bool, typer.Option("--summary", help="Only show the per-game summary.")
    ] = False,
) -> None:
    """List videos with codec, bitrate and estimated savings. Read-only."""
    console = Console()
    preset_obj = _load_preset(preset)
    progress = RichProgress(
        SpinnerColumn(),
        TextColumn("Probing files"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    )
    with progress:
        task = progress.add_task("probe", total=None)

        def on_file(index: int, total: int, video: VideoFile) -> None:
            progress.update(task, total=total, completed=index - 1)

        try:
            analyses = analyze_library(path, preset_obj, on_file=on_file)
        except ScanError as exc:
            _fail(str(exc))
    _print_scan(console, analyses, preset_obj.name, summary_only=summary)


# --- compress -------------------------------------------------------------------------------


class EtaColumn(ProgressColumn):
    """ETA from ffmpeg's own speed readout, which settles faster than extrapolating the bar."""

    def render(self, task: Task) -> Text:
        eta = task.fields.get("eta")
        return Text(f"ETA {format_duration(eta)}", style="progress.remaining")


def _encode_progress(console: Console) -> RichProgress:
    return RichProgress(
        TextColumn(
            "{task.description}",
            table_column=Column(ratio=1, no_wrap=True, overflow="ellipsis"),
        ),
        BarColumn(bar_width=30),
        TaskProgressColumn(),
        TextColumn("{task.fields[speed]}"),
        TimeElapsedColumn(),
        EtaColumn(),
        console=console,
        transient=True,
    )


def _result_line(result: FileResult) -> str | None:
    """One log line for outcomes worth interrupting the progress bar for."""
    name = escape(result.video.relative.as_posix())
    size = result.video.size_bytes
    match result.status:
        case Status.COMPRESSED:
            return (
                f"[green]done[/]    {name}: {format_size(size)} -> "
                f"{format_size(result.output_bytes or 0)}, saved "
                f"{format_saving(result.saved_bytes, size)} in {format_duration(result.elapsed)}"
            )
        case Status.LARGER:
            return f"[yellow]kept[/]    {name}: {escape(result.detail)}"
        case Status.FAILED:
            return f"[bold red]FAILED[/]  {name}: {escape(result.detail)}"
        case Status.CONFLICT:
            return f"[bold red]CONFLICT[/] {name}: {escape(result.detail)}"
        case _:
            return None


class _BatchView:
    """Turns batch events into a progress bar for the current file plus one line per outcome."""

    def __init__(self, progress: RichProgress) -> None:
        self._progress = progress
        self._label = ""
        self._task: TaskID | None = None
        self._duration = 0.0

    def on_file(self, index: int, total: int, video: VideoFile) -> None:
        self._label = escape(f"({index}/{total}) {video.relative.as_posix()}")

    def on_encode(self, video: VideoFile, info: MediaInfo) -> None:
        self._duration = info.duration
        self._task = self._progress.add_task(self._label, total=info.duration, eta=None, speed="")

    def on_progress(self, update: EncodeProgress) -> None:
        if self._task is None:
            return
        speed = f"{update.speed:.1f}x" if update.speed is not None else ""
        self._progress.update(
            self._task,
            completed=min(update.out_time, self._duration),
            eta=update.eta(self._duration),
            speed=speed,
        )

    def on_verify(self, video: VideoFile) -> None:
        if self._task is None:
            return
        self._progress.update(
            self._task,
            description=f"{self._label} [dim]verifying[/]",
            completed=self._duration,
            eta=None,
            speed="",
        )

    def on_result(self, result: FileResult) -> None:
        if self._task is not None:
            self._progress.remove_task(self._task)
            self._task = None
        line = _result_line(result)
        if line is not None:
            self._progress.console.print(line)


def _choose_encoder(console: Console, requested: EncoderChoice) -> Encoder:
    with console.status("Checking available encoders..."):
        try:
            return resolve_encoder(requested.value, detect_encoders())
        except (EncoderUnavailableError, ValueError) as exc:
            _fail(str(exc))


def _execute(
    path: Path,
    out: Path,
    options: BatchOptions,
    hooks: BatchHooks,
    vault: Vault | None,
    library_root: Path | None,
) -> BatchResult:
    try:
        # Pass the user's own option, not the resolved root: an explicit root is *recorded*,
        # and a single-file run must not record its parent folder.
        return run_batch(path, out, options, hooks, vault=vault, library_root=library_root)
    except (BatchError, ScanError) as exc:
        _fail(str(exc))


def _open_vault(path: Path, *, dry_run: bool) -> Vault | None:
    """Open the vault for a compress run. A dry run only reads it, and never creates it."""
    try:
        return Vault.open_readonly(path) if dry_run else Vault.open(path)
    except VaultError as exc:
        _fail(
            f"{exc}\nRun with --no-vault, or delete the vault file: it only holds a cache "
            "and a log, so deleting it is safe."
        )


def _print_plan(console: Console, result: BatchResult) -> None:
    if not result.results:
        return
    table = Table(title="Dry run: nothing was written", header_style="bold")
    table.add_column("File", overflow="fold")
    table.add_column("Size", justify="right")
    table.add_column("Est. output", justify="right")
    table.add_column("Est. saving", justify="right")
    table.add_column("Plan", overflow="fold")
    for r in result.results:
        size = r.video.size_bytes
        name = escape(r.video.relative.as_posix())
        match r.status:
            case Status.PLANNED:
                estimate = size if r.output_bytes is None else r.output_bytes
                table.add_row(
                    name,
                    format_size(size),
                    format_size(estimate),
                    format_saving(r.saved_bytes, size),
                    "compress",
                )
            case Status.SKIPPED:
                table.add_row(
                    name, format_size(size), "-", "-", f"[dim]skip: {escape(r.detail)}[/]"
                )
            case Status.RESUMED:
                table.add_row(name, format_size(size), "-", "-", "[dim]already done[/]")
            case Status.CONFLICT:
                table.add_row(
                    name, format_size(size), "-", "-", f"[red]conflict: {escape(r.detail)}[/]"
                )
            case Status.LARGER_KNOWN:
                table.add_row(name, format_size(size), "-", "-", "[dim]skip: larger last time[/]")
            case _:
                table.add_row(name, format_size(size), "-", "-", f"[red]{escape(r.detail)}[/]")
    console.print(table)


def print_summary(console: Console, result: BatchResult) -> None:
    labels = (
        (Status.COMPRESSED, "compressed"),
        (Status.PLANNED, "would compress"),
        (Status.SKIPPED, "skipped (already efficient)"),
        (Status.RESUMED, "already done"),
        (Status.LARGER, "kept original (output was not smaller)"),
        (Status.LARGER_KNOWN, "kept original (larger last time; --retry-larger to try again)"),
        (Status.CONFLICT, "conflicts (a different file is already at the output path)"),
        (Status.FAILED, "failed"),
    )
    console.print()
    if not result.results:
        console.print("No video files found.")
    for status, label in labels:
        count = result.count(status)
        if count:
            console.print(f"  {count:>5}  {label}")

    if result.processed_bytes:
        title = "Estimated space saved" if result.dry_run else "Space saved"
        console.print(
            f"{title}: [bold green]"
            f"{format_saving(result.saved_bytes, result.processed_bytes)}[/] "
            f"of {format_size(result.processed_bytes)} processed"
        )
    if result.conflicts:
        console.print("[bold red]Conflicts (nothing was changed):[/]")
        for conflict in result.conflicts:
            console.print(
                f"  {escape(conflict.video.relative.as_posix())}: {escape(conflict.detail)}"
            )
    if result.failures:
        console.print("[bold red]Failures:[/]")
        for failure in result.failures:
            console.print(
                f"  {escape(failure.video.relative.as_posix())}: {escape(failure.detail)}"
            )
    if result.interrupted:
        console.print(
            "[yellow]Interrupted. Finished files are kept; the partial file was removed.[/]"
        )
    if result.vault_warning:
        console.print(
            f"[yellow]Vault problem: {escape(result.vault_warning)}. "
            "Outputs are unaffected; only caching and the log stopped.[/]"
        )


@app.command("compress")
def compress_cmd(
    path: Annotated[
        Path, typer.Argument(exists=True, help="Folder of clips (or one video file) to compress.")
    ],
    out: Annotated[
        Path,
        typer.Option(
            "--out",
            "-o",
            resolve_path=True,
            help="Output directory (mirrors the per-game folders). Sources are never modified.",
        ),
    ],
    preset: Annotated[str, typer.Option("--preset", "-p", help=PRESET_HELP)] = DEFAULT_PRESET,
    encoder: Annotated[
        EncoderChoice,
        typer.Option("--encoder", "-e", case_sensitive=False, help="Video encoder to use."),
    ] = EncoderChoice.AUTO,
    keep_audio_tracks: Annotated[
        AudioChoice,
        typer.Option("--keep-audio-tracks", case_sensitive=False, help="Audio tracks to keep."),
    ] = AudioChoice.ALL,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show the plan and estimates; write nothing.")
    ] = False,
    ssim_threshold: Annotated[
        float | None,
        typer.Option("--ssim-threshold", min=0.01, max=1.0, help=SSIM_HELP, show_default=False),
    ] = None,
    vault_file: Annotated[
        Path | None,
        typer.Option(
            "--vault",
            dir_okay=False,
            resolve_path=True,
            help="Vault file (cache and log). Default: <out>/.clipdump/vault.db.",
        ),
    ] = None,
    no_vault: Annotated[
        bool, typer.Option("--no-vault", help="Run without the vault: no cache, memory or log.")
    ] = False,
    retry_larger: Annotated[
        bool,
        typer.Option(
            "--retry-larger",
            help="Re-encode files whose output was not smaller last time with these settings.",
        ),
    ] = False,
    library_root: Annotated[
        Path | None,
        typer.Option(
            "--library-root",
            exists=True,
            file_okay=False,
            resolve_path=True,
            help="Folder that output paths are measured from. Recorded under --out and "
            "reused; default: the first folder compressed into it.",
        ),
    ] = None,
) -> None:
    """Compress to HEVC, verify each output, and keep it only if verification passes."""
    console = Console()
    if no_vault and vault_file is not None:
        _fail("--vault and --no-vault cannot be used together")
    preset_obj = _load_preset(preset)
    try:
        library = check_paths(path, out, library_root)  # before anything is created under --out
    except BatchError as exc:
        _fail(str(exc))
    chosen = _choose_encoder(console, encoder)
    with contextlib.nullcontext() if dry_run else _locked(out, "compress"):
        if not dry_run:  # a dry run writes (and deletes) nothing
            _auto_purge(
                console, library.path, None if no_vault else vault_file or default_vault_path(out)
            )
        audio: AudioMode = "first" if keep_audio_tracks is AudioChoice.FIRST else "all"
        options = BatchOptions(
            encode=EncodeOptions(preset_obj, chosen, audio),
            verify=VerifyOptions(
                ssim_threshold=preset_obj.ssim_threshold
                if ssim_threshold is None
                else ssim_threshold
            ),
            dry_run=dry_run,
            retry_larger=retry_larger,
        )
        vault_path = vault_file or default_vault_path(out)
        vault = None if no_vault else _open_vault(vault_path, dry_run=dry_run)
        try:
            result = _run_compress(
                console,
                path,
                out,
                options,
                vault,
                vault_path,
                library,
                library_root,
                no_vault=no_vault,
            )
        finally:
            if vault is not None:
                vault.close()

    if result.interrupted:
        raise typer.Exit(130)
    if result.failures or result.conflicts:
        raise typer.Exit(1)


def _run_compress(
    console: Console,
    path: Path,
    out: Path,
    options: BatchOptions,
    vault: Vault | None,
    vault_path: Path,
    library: LibraryRoot,
    library_root: Path | None,
    *,
    no_vault: bool,
) -> BatchResult:
    preset_obj, chosen, audio = options.encode.preset, options.encode.encoder, options.encode.audio
    dry_run = options.dry_run

    track_text = "all tracks" if audio == "all" else "first track"
    console.print(
        f"[bold]Preset:[/] {preset_obj.name}   "
        f"[bold]Encoder:[/] {chosen.value} ({chosen.ffmpeg_name})   "
        f"[bold]Audio:[/] {track_text}   "
        f"[bold]Min SSIM:[/] {options.verify.ssim_threshold:g}"
    )
    note = "   [yellow](dry run: nothing will be written)[/]" if dry_run else ""
    console.print(f"[bold]Output:[/] {escape(str(out))}{note}")
    if library.replaces is not None:
        root_note = (
            f" [yellow](was {escape(str(library.replaces))}; outputs made under the old root "
            "stay where they are)[/]"
        )
    elif library.needs_write:
        root_note = " [dim](new)[/]"
    else:
        root_note = ""
    console.print(f"[bold]Library root:[/] {escape(str(library.path))}{root_note}")
    if no_vault:
        vault_text = "off"
    elif vault is None:
        vault_text = f"{escape(str(vault_path))} [dim](none yet)[/]"
    else:
        vault_text = escape(str(vault_path))
    console.print(f"[bold]Vault:[/] {vault_text}")

    if dry_run:
        with console.status("Analyzing...") as status:

            def on_file(index: int, total: int, video: VideoFile) -> None:
                label = escape(video.relative.as_posix())
                status.update(f"Analyzing ({index}/{total}) {label}")

            hooks = BatchHooks(on_file=on_file)
            result = _execute(path, out, options, hooks, vault, library_root)
        _print_plan(console, result)
    else:
        progress = _encode_progress(console)
        view = _BatchView(progress)
        hooks = BatchHooks(
            on_file=view.on_file,
            on_encode=view.on_encode,
            on_progress=view.on_progress,
            on_verify=view.on_verify,
            on_result=view.on_result,
        )
        with progress:
            result = _execute(path, out, options, hooks, vault, library_root)

    print_summary(console, result)
    return result


# --- stats ----------------------------------------------------------------------------------


def format_change(change: int | None) -> str:
    """`+1.2 GB`, `-300.0 MB`, `0 B`, or `-` when there is nothing to compare with."""
    if change is None:
        return "-"
    if change == 0:
        return "0 B"
    sign = "+" if change > 0 else "-"
    return f"{sign}{format_size(abs(change))}"


def _local_time(moment: datetime) -> str:
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def _stats_game_table(report: StatsReport) -> Table:
    table = Table(title="By game (latest snapshot)", header_style="bold")
    table.add_column("Game", overflow="fold")
    table.add_column("Files", justify="right")
    table.add_column("Library size", justify="right")
    table.add_column("Compressed", justify="right")
    table.add_column("Compressed size", justify="right")
    table.add_column("Potential saving", justify="right")
    table.add_column("Skipped", justify="right")
    table.add_column("Larger", justify="right")
    table.add_column("Failed", justify="right")

    def add(row: GameSnapshot, *, bold: bool = False) -> None:
        name = f"[bold]{escape(row.game)}[/]" if bold else escape(row.game)
        table.add_row(
            name,
            str(row.files),
            format_size(row.source_bytes),
            str(row.compressed_files),
            format_size(row.output_bytes),
            format_saving(row.saved_bytes, row.source_bytes),
            str(row.skipped),
            str(row.larger),
            str(row.failed),
        )

    for row in report.games:
        add(row)
    if len(report.games) > 1:
        table.add_section()
        add(report.totals, bold=True)
    return table


def _stats_history_table(report: StatsReport) -> Table:
    table = Table(title="Over time (newest first)", header_style="bold")
    table.add_column("Date", no_wrap=True)
    table.add_column("Files", justify="right")
    table.add_column("Library size", justify="right")
    table.add_column("Compressed", justify="right")
    table.add_column("Potential saving", justify="right")
    table.add_column("Library change", justify="right")
    for point in report.history:
        t = point.totals
        table.add_row(
            _local_time(point.taken_at),
            str(t.files),
            format_size(t.source_bytes),
            str(t.compressed_files),
            format_saving(t.saved_bytes, t.source_bytes),
            format_change(point.library_change),
        )
    return table


@app.command("stats")
def stats_cmd(
    out: Annotated[
        Path | None,
        typer.Option(
            "--out", "-o", resolve_path=True, help="Output folder of earlier compress runs."
        ),
    ] = None,
    vault_file: Annotated[
        Path | None,
        typer.Option(
            "--vault", dir_okay=False, resolve_path=True, help="Vault file, instead of --out."
        ),
    ] = None,
    game: Annotated[
        str | None, typer.Option("--game", "-g", help="Only this game (case-insensitive).")
    ] = None,
    history_rows: Annotated[
        int,
        typer.Option("--history", min=0, help="Snapshots to list over time (0 hides the table)."),
    ] = 10,
) -> None:
    """Storage by game and over time, from the vault. Read-only."""
    console = Console()
    if out is not None and vault_file is None:
        path = default_vault_path(out)
    elif vault_file is not None and out is None:
        path = vault_file
    else:
        _fail("give exactly one of --out or --vault")
    try:
        vault = Vault.open_readonly(path)
    except VaultError as exc:
        _fail(str(exc))
    if vault is None:
        _fail(f"no vault at {path}; run `clipdump compress` first")
    with vault:
        try:
            report = build_report(vault, game=game, history_limit=history_rows)
        except StatsError as exc:
            _fail(str(exc))

    console.print(f"[bold]Vault:[/] {escape(str(path))}")
    if report is None:
        console.print("No snapshots yet. One is taken at the end of each complete `compress` run.")
        return
    console.print(f"[bold]Library:[/] {escape(report.source_root)}")
    console.print(f"[bold]Latest snapshot:[/] {_local_time(report.taken_at)}")
    if report.other_roots:
        console.print(
            f"[dim]This vault also has snapshots for {len(report.other_roots)} other "
            "folder(s); showing the most recent one.[/]"
        )
    console.print(_stats_game_table(report))
    if history_rows:
        console.print(_stats_history_table(report))
    console.print(
        "[dim]Potential saving: what replacing the compressed originals would free (originals "
        "are kept for now). Snapshots are taken at the end of each complete `compress` run.[/]"
    )


# --- Single-file commands (trim, export, compile) -------------------------------------------


class _JobView:
    """One progress bar per stage of a single-file job (copy/encode passes, verifying)."""

    def __init__(self, progress: RichProgress) -> None:
        self._progress = progress
        self._task: TaskID | None = None
        self._total = 0.0

    def on_stage(self, label: str, seconds: float) -> None:
        if self._task is not None:
            self._progress.remove_task(self._task)
        self._total = seconds
        self._task = self._progress.add_task(
            escape(label), total=seconds or None, eta=None, speed=""
        )

    def on_progress(self, update: EncodeProgress) -> None:
        if self._task is None or not self._total:
            return
        speed = f"{update.speed:.1f}x" if update.speed is not None else ""
        self._progress.update(
            self._task,
            completed=min(update.out_time, self._total),
            eta=update.eta(self._total),
            speed=speed,
        )

    def hooks(self) -> JobHooks:
        return JobHooks(on_stage=self.on_stage, on_progress=self.on_progress)


def _parse_time_option(name: str, text: str | None) -> float | None:
    if text is None:
        return None
    try:
        return parse_time(text)
    except ValueError as exc:
        _fail(f"{name}: {exc}")


def _run_job[T](console: Console, job: Callable[[JobHooks], T]) -> T:
    """Run a single-file job with a progress bar. Maps its errors to exit codes:
    2 for bad arguments (nothing written), 1 for a failed output, 130 for Ctrl+C."""
    progress = _encode_progress(console)
    view = _JobView(progress)
    try:
        with progress:
            return job(view.hooks())
    except KeyboardInterrupt:
        console.print("[yellow]Interrupted. The partial file was removed; nothing was kept.[/]")
        raise typer.Exit(130) from None
    except JobFailed as exc:
        Console(stderr=True).print(f"[bold red]FAILED:[/] {escape(str(exc))}")
        console.print("Nothing was kept; the input was not changed.")
        raise typer.Exit(1) from None
    except JobError as exc:
        _fail(str(exc))


@app.command("trim")
def trim_cmd(
    file: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, help="The clip to cut from.")
    ],
    start: Annotated[str, typer.Option("--start", help="Start: seconds or [h:]mm:ss(.ms).")],
    end: Annotated[str, typer.Option("--end", help="End: seconds or [h:]mm:ss(.ms).")],
    out: Annotated[
        Path,
        typer.Option("--out", "-o", dir_okay=False, help="New file to write (never overwritten)."),
    ],
    precise: Annotated[
        bool,
        typer.Option(
            "--precise",
            help="Re-encode (HEVC, like compress) for a frame-exact cut. Default: lossless "
            "copy, with the start moved back to the previous keyframe.",
        ),
    ] = False,
    preset: Annotated[
        str, typer.Option("--preset", "-p", help=f"{PRESET_HELP} Only with --precise.")
    ] = DEFAULT_PRESET,
    encoder: Annotated[
        EncoderChoice,
        typer.Option(
            "--encoder", "-e", case_sensitive=False, help="Video encoder. Only with --precise."
        ),
    ] = EncoderChoice.AUTO,
) -> None:
    """Cut a time range out of a clip into a new file. The clip itself is never changed."""
    console = Console()
    start_s = _parse_time_option("--start", start)
    end_s = _parse_time_option("--end", end)
    assert start_s is not None and end_s is not None
    options = None
    if precise:
        options = EncodeOptions(_load_preset(preset), _choose_encoder(console, encoder))
        console.print(
            f"[bold]Precise cut:[/] {options.preset.name} preset, "
            f"{options.encoder.value} ({options.encoder.ffmpeg_name})"
        )
    result = _run_job(
        console, lambda hooks: trim(file, out, start_s, end_s, precise=options, hooks=hooks)
    )
    console.print(
        f"[green]done[/] {escape(str(result.output))}: "
        f"{format_time(result.start)} - {format_time(result.end)} "
        f"({format_duration(result.end - result.start)}), {format_size(result.size_bytes)}"
    )
    if result.snapped:
        moved = result.requested_start - result.start
        console.print(
            f"[yellow]The start moved back {moved:.3f} s to the keyframe at "
            f"{format_time(result.start)}[/] (a lossless cut must start on one; "
            "--precise cuts exactly)."
        )


def _parse_size_option(text: str) -> int:
    try:
        return parse_size(text)
    except ValueError as exc:
        _fail(f"--max-size: {exc}")


def _choose_export_encoder(console: Console, requested: EncoderChoice, codec: Codec) -> Encoder:
    if requested is EncoderChoice.CPU:
        return Encoder.CPU  # no hardware test needed
    with console.status("Checking available encoders..."):
        try:
            return resolve_encoder(requested.value, detect_export_encoders(codec))
        except (EncoderUnavailableError, ValueError) as exc:
            _fail(str(exc))


def _print_export_plan(console: Console, plan: ExportPlan) -> None:
    audio = f"{plan.audio_bitrate // 1000} kbps AAC stereo" if plan.audio_bitrate else "none"
    console.print(
        f"[bold]Plan:[/] {plan.width}x{plan.height} at {float(plan.fps):g} fps, "
        f"video {format_bitrate(plan.video_bitrate)}, audio {audio}, "
        f"{format_duration(plan.duration)} ({format_time(plan.start)} - "
        f"{format_time(plan.start + plan.duration)})"
    )
    for change in plan.changes:
        console.print(f"[yellow]Changed to fit:[/] {escape(change)}")


def _print_export_result(console: Console, result: ExportResult) -> None:
    retries = f", after {result.attempts - 1} retr{'y' if result.attempts == 2 else 'ies'}"
    console.print(
        f"[green]done[/] {escape(str(result.output))}: {result.size_bytes:,} bytes "
        f"({result.size_bytes / result.cap_bytes:.1%} of the {result.cap_bytes:,}-byte cap"
        f"{retries if result.attempts > 1 else ''})"
    )
    if result.ssim_scores:
        listed = ", ".join(f"{s:.4f}" for s in result.ssim_scores)
        console.print(
            f"SSIM vs source: worst {min(result.ssim_scores):.4f} ({listed}); "
            "for information, not a pass/fail bar"
        )
    else:
        console.print("[dim]SSIM vs source could not be measured.[/]")


@app.command("export")
def export_cmd(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="The clip to export.")],
    max_size: Annotated[
        str,
        typer.Option("--max-size", help="Size cap, e.g. 10MB (1,000,000 bytes per MB) or 8MiB."),
    ],
    out: Annotated[
        Path,
        typer.Option("--out", "-o", dir_okay=False, help="New file to write (never overwritten)."),
    ],
    start: Annotated[
        str | None, typer.Option("--start", help="Start: seconds or [h:]mm:ss(.ms).")
    ] = None,
    end: Annotated[
        str | None, typer.Option("--end", help="End: seconds or [h:]mm:ss(.ms).")
    ] = None,
    codec: Annotated[
        CodecChoice,
        typer.Option(
            "--codec", case_sensitive=False, help="h264 plays everywhere; hevc is smaller."
        ),
    ] = CodecChoice.H264,
    encoder: Annotated[
        EncoderChoice,
        typer.Option(
            "--encoder",
            "-e",
            case_sensitive=False,
            help="cpu is two-pass and hits the size most accurately; hardware is one pass.",
        ),
    ] = EncoderChoice.CPU,
    audio: Annotated[
        MixChoice,
        typer.Option(
            "--audio",
            case_sensitive=False,
            help="mix: all tracks into one stereo track; first: track 1 only.",
        ),
    ] = MixChoice.MIX,
) -> None:
    """Export a clip (or part of it) as a new file at or under a size cap, e.g. for Discord."""
    console = Console()
    cap = _parse_size_option(max_size)
    start_s = _parse_time_option("--start", start)
    end_s = _parse_time_option("--end", end)
    codec_obj = Codec(codec.value)
    chosen = _choose_export_encoder(console, encoder, codec_obj)
    console.print(
        f"[bold]Export:[/] {codec_obj.value} via {chosen.value}, cap {cap:,} bytes, "
        f"audio {audio.value}"
    )
    mix = "first" if audio is MixChoice.FIRST else "mix"
    result = _run_job(
        console,
        lambda hooks: export(
            file,
            out,
            cap,
            start=start_s,
            end=end_s,
            codec=codec_obj,
            encoder=chosen,
            audio=mix,
            hooks=hooks,
            on_plan=lambda plan: _print_export_plan(console, plan),
        ),
    )
    _print_export_result(console, result)


def _print_compile_result(console: Console, result: CompileResult) -> None:
    if result.copied:
        how = "joined losslessly (stream copy)"
    elif result.fell_back:
        how = "re-encoded (the lossless join failed verification)"
    else:
        how = "re-encoded"
    if result.fell_back:
        console.print(f"[yellow]Lossless join failed:[/] {escape(result.copy_failure)}")
    if result.export is not None:
        _print_export_result(console, result.export)
        console.print(f"Clips were {how} first, then exported under the cap.")
        return
    console.print(
        f"[green]done[/] {escape(str(result.output))}: {how}, "
        f"{format_duration(result.duration)}, {format_size(result.size_bytes)}"
    )


@app.command("compile")
def compile_cmd(
    files: Annotated[
        list[Path],
        typer.Argument(exists=True, dir_okay=False, help="Two or more clips, in order."),
    ],
    out: Annotated[
        Path,
        typer.Option("--out", "-o", dir_okay=False, help="New file to write (never overwritten)."),
    ],
    max_size: Annotated[
        str | None,
        typer.Option("--max-size", help="Export the result under this size, e.g. 10MB."),
    ] = None,
    preset: Annotated[
        str,
        typer.Option("--preset", "-p", help=f"{PRESET_HELP} Used when the clips are re-encoded."),
    ] = DEFAULT_PRESET,
    encoder: Annotated[
        EncoderChoice | None,
        typer.Option(
            "--encoder",
            "-e",
            case_sensitive=False,
            help="Video encoder for every encode. Default: auto to re-encode clips, "
            "cpu for the --max-size export.",
            show_default=False,
        ),
    ] = None,
    codec: Annotated[
        CodecChoice,
        typer.Option("--codec", case_sensitive=False, help="With --max-size: h264 or hevc."),
    ] = CodecChoice.H264,
    audio: Annotated[
        MixChoice,
        typer.Option(
            "--audio", case_sensitive=False, help="With --max-size: mix all tracks, or first."
        ),
    ] = MixChoice.MIX,
) -> None:
    """Join clips, in order, into one new file. Lossless when they match; inputs never change."""
    console = Console()
    cap = _parse_size_option(max_size) if max_size is not None else None
    preset_obj = _load_preset(preset)
    try:
        plan = plan_compile(files)
    except JobError as exc:
        _fail(str(exc))
    if plan.can_copy:
        console.print(f"[bold]Join:[/] {len(files)} matching clips, lossless (stream copy)")
    else:
        console.print(f"[bold]Join:[/] {len(files)} clips, re-encoded to match the first:")
        for reason in plan.mismatches:
            console.print(f"  [dim]{escape(reason)}[/]")
    # Resolved up front even for a lossless join: if that join fails verification, the
    # clips are re-encoded, and the encoder check cannot run under the progress bar.
    chosen = _choose_encoder(console, encoder or EncoderChoice.AUTO)
    options = EncodeOptions(preset_obj, chosen)
    codec_obj = Codec(codec.value)
    export_encoder = Encoder.CPU
    if cap is not None:
        export_encoder = _choose_export_encoder(console, encoder or EncoderChoice.CPU, codec_obj)
        console.print(
            f"[bold]Then export:[/] {codec_obj.value} via {export_encoder.value}, "
            f"cap {cap:,} bytes, audio {audio.value}"
        )
    mix = "first" if audio is MixChoice.FIRST else "mix"
    result = _run_job(
        console,
        lambda hooks: compile_clips(
            plan,
            out,
            options,
            max_size=cap,
            codec=codec_obj,
            export_encoder=export_encoder,
            audio=mix,
            hooks=hooks,
        ),
    )
    _print_compile_result(console, result)


# --- replace, quarantine, purge, restore ----------------------------------------------------

OUT_HELP = "Output folder of earlier compress runs (its library root and vault are used)."


def _is_interactive() -> bool:
    """Whether a person is at the keyboard (a separate function so tests can stand in)."""
    return is_interactive()


def _library_root_for(out: Path) -> Path:
    try:
        root = read_marker(out)
    except LibraryError as exc:
        _fail(str(exc))
    if root is None:
        _fail(f"no library root is recorded under {out}; run `clipdump compress` into it first")
    return root.resolve()


def _log(vault_path: Path | None, root: Path, action: str, results: list[MoveResult]) -> None:
    """Log to the vault if there is one. Never creates a vault; never fails the command."""
    if vault_path is None or not vault_path.is_file() or not results:
        return
    try:
        with Vault.open(vault_path) as vault:
            warning = log_to_vault(vault, root, action, results)
    except VaultError as exc:
        warning = str(exc)
    if warning:
        Console(stderr=True).print(f"[yellow]Vault: {escape(warning)} (files are unaffected)[/]")


def _print_purge(console: Console, report: PurgeReport) -> None:
    for r in report.results:
        if r.ok:
            label = "would purge" if report.dry_run else "purged"
            console.print(f"[magenta]{label}[/]  {escape(str(r.path))}: {escape(r.detail)}")
        else:
            console.print(f"[yellow]kept[/]    {escape(str(r.path))}: {escape(r.detail)}")


def _auto_purge(console: Console, root: Path, vault_path: Path | None) -> None:
    """Runs when a command touches a library root: deletes quarantined originals past the
    user's retention period, and says so. With no retention period set, does nothing."""
    try:
        report = purge(root)
    except QuarantineError as exc:
        _fail(str(exc))
    if not report.results:
        return
    console.print(
        f"[bold]Quarantine purge[/] (retention {report.retention_days} day(s), "
        "set with `clipdump quarantine --retention-days`):"
    )
    _print_purge(console, report)
    _log(vault_path, root, "purge", [r for r in report.results if r.ok])


def _retention_text(days: int | None) -> str:
    if days is None:
        return "off (originals are kept until you restore them or set a retention period)"
    return f"{days} day(s) (older originals are deleted when a clipdump command runs)"


@app.command("replace")
def replace_cmd(
    out: Annotated[
        Path, typer.Option("--out", "-o", file_okay=False, resolve_path=True, help=OUT_HELP)
    ],
    vault_file: Annotated[
        Path | None,
        typer.Option(
            "--vault",
            dir_okay=False,
            resolve_path=True,
            help="Vault file. Default: <out>/.clipdump/vault.db.",
        ),
    ] = None,
) -> None:
    """Replace originals with their verified compressed outputs. Asks every time.

    Each original moves into <library root>/.clipdump-quarantine (same drive, same folders);
    nothing is deleted. `clipdump restore` undoes it.
    """
    console = Console()
    root = _library_root_for(out)
    vault_path = vault_file or default_vault_path(out)
    if not vault_path.is_file():
        _fail(f"no vault at {vault_path}: nothing is recorded as compressed")
    with _locked(out, "replace"):
        _replace(console, out, root, vault_path)


def _replace(console: Console, out: Path, root: Path, vault_path: Path) -> None:
    _auto_purge(console, root, vault_path)
    try:
        with Vault.open(vault_path) as vault:
            records = vault.compressed_outputs()
    except VaultError as exc:
        _fail(str(exc))
    try:
        with console.status("Checking outputs against their originals..."):
            plan = plan_replace(root, records)
    except QuarantineError as exc:
        _fail(str(exc))

    for skipped in plan.skipped:
        console.print(f"[dim]not offered: {escape(str(skipped.path))}: {escape(skipped.reason)}[/]")
    if not plan.candidates:
        console.print("Nothing to replace.")
        return
    console.print(f"[bold]Library root:[/] {escape(str(root))}")
    console.print(f"[bold]Quarantine:[/] {escape(str(quarantine_root(root)))}")
    console.print(f"[bold]Retention:[/] {_retention_text(load_retention(root))}")
    console.print(
        f"[bold]{len(plan.candidates)} original(s)[/], {format_size(plan.source_bytes)}, can be "
        f"replaced by verified outputs totalling {format_size(plan.output_bytes)}."
    )
    console.print(
        f"Space freed: [bold green]{format_size(plan.freed_bytes)}[/] once the quarantined "
        "originals are purged (until then they still use their space)."
    )

    def show(result: MoveResult) -> None:
        tag = "[green]replaced[/]" if result.ok else "[bold red]NOT REPLACED[/]"
        console.print(f"{tag} {escape(str(result.path))}: {escape(result.detail)}")

    try:
        results = confirm_and_replace(
            plan,
            confirm=terminal_confirmation(input, interactive=_is_interactive()),
            on_result=show,
        )
    except ReplaceRefused as exc:
        console.print(f"[yellow]{escape(str(exc))}[/]")
        raise typer.Exit(1) from None
    except QuarantineError as exc:
        _fail(str(exc))
    _log(vault_path, root, "replace", results)
    done = sum(1 for r in results if r.ok)
    console.print(
        f"\n{done} of {len(results)} replaced. Undo with `clipdump restore --out {out} --all`."
    )
    if done < len(results):
        raise typer.Exit(1)


def _set_retention(console: Console, root: Path, days: int | None, vault_path: Path) -> None:
    """Change the retention period. Never the silent auto-purge here: a new period can make
    files due at once, and deleting those needs its own confirmation (the typed `purge`)."""
    if not _is_interactive():
        # Nobody can be asked. Saving the period anyway would let a script delete originals
        # (through the next command's automatic purge) that nobody confirmed (invariant 7).
        console.print(
            "[yellow]Changing the retention period needs an interactive terminal to confirm; "
            f"nothing was changed.[/] It stays {_retention_text(load_retention(root))}."
        )
        raise typer.Exit(1)
    preview = retention_preview(root, days)
    if preview.results:
        console.print("[bold]With this period, these quarantined originals are due now:[/]")
        _print_purge(console, preview)
    try:
        report = confirm_and_set_retention(
            root, days, preview, confirm=terminal_confirmation(input, interactive=True)
        )
    except PurgeRefused as exc:
        console.print(
            f"[yellow]Retention not changed, {escape(str(exc))}.[/] It stays "
            f"{_retention_text(load_retention(root))}."
        )
        return
    console.print(f"[bold]Retention set:[/] {_retention_text(days)}")
    if report.results:
        _print_purge(console, report)
        _log(vault_path, root, "purge", [r for r in report.results if r.ok])


def _parse_retention(text: str) -> int | None:
    if text.strip().lower() == "off":
        return None
    try:
        days = int(text)
    except ValueError:
        _fail(f"--retention-days: expected a whole number of days or 'off', got {text!r}")
    if days < 1:
        _fail("--retention-days must be at least 1 (or 'off')")
    return days


@app.command("quarantine")
def quarantine_cmd(
    out: Annotated[
        Path, typer.Option("--out", "-o", file_okay=False, resolve_path=True, help=OUT_HELP)
    ],
    retention_days: Annotated[
        str | None,
        typer.Option(
            "--retention-days",
            help="Delete quarantined originals after this many days, or 'off' (the default: "
            "never delete).",
            show_default=False,
        ),
    ] = None,
) -> None:
    """Show the quarantine of replaced originals, or set how long it keeps them."""
    console = Console()
    root = _library_root_for(out)
    vault_path = default_vault_path(out)
    try:
        with _locked(out, "quarantine"):
            if retention_days is not None:
                _set_retention(console, root, _parse_retention(retention_days), vault_path)
            else:
                _auto_purge(console, root, vault_path)
        entries = load_manifest(root)
        days = load_retention(root)
    except QuarantineError as exc:
        _fail(str(exc))
    except OSError as exc:
        _fail(f"could not write the quarantine settings: {exc}")
    held = [e for e in entries if e.state == State.REPLACED]
    console.print(f"[bold]Quarantine:[/] {escape(str(quarantine_root(root)))}")
    console.print(f"[bold]Retention:[/] {_retention_text(days)}")
    console.print(
        f"{len(held)} original(s) held, {format_size(sum(e.original_bytes for e in held))}; "
        f"{sum(1 for e in entries if e.state == State.RESTORED)} restored, "
        f"{sum(1 for e in entries if e.state == State.PURGED)} purged so far."
    )
    pending = [e for e in entries if e.state == State.PENDING]
    if pending:
        console.print(
            f"[yellow]{len(pending)} replacement(s) were interrupted; "
            "`clipdump restore --all` puts them back.[/]"
        )
    if held:
        table = Table(header_style="bold")
        table.add_column("Original", overflow="fold")
        table.add_column("Size", justify="right")
        table.add_column("Replaced", no_wrap=True)
        for e in held:
            table.add_row(
                escape(e.original), format_size(e.original_bytes), _local_time(e.replaced_time)
            )
        console.print(table)


@app.command("purge")
def purge_cmd(
    out: Annotated[
        Path, typer.Option("--out", "-o", file_okay=False, resolve_path=True, help=OUT_HELP)
    ],
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show what would be deleted; delete nothing.")
    ] = False,
) -> None:
    """Delete quarantined originals older than the retention period (if one is set)."""
    console = Console()
    root = _library_root_for(out)
    with contextlib.nullcontext() if dry_run else _locked(out, "purge"):
        _purge(console, out, root, dry_run=dry_run)


def _purge(console: Console, out: Path, root: Path, *, dry_run: bool) -> None:
    try:
        report = purge(root, dry_run=dry_run)
    except QuarantineError as exc:
        _fail(str(exc))
    if report.retention_days is None:
        console.print(
            "Retention is off: nothing is ever deleted. Set a period with "
            "`clipdump quarantine --out <dir> --retention-days N`."
        )
        return
    if not report.results:
        console.print(f"Nothing is older than {report.retention_days} day(s).")
        return
    _print_purge(console, report)
    if not dry_run:
        _log(default_vault_path(out), root, "purge", [r for r in report.results if r.ok])
    if any(not r.ok for r in report.results):
        raise typer.Exit(1)


@app.command("restore")
def restore_cmd(
    files: Annotated[
        list[Path] | None,
        typer.Argument(
            help="Replaced files (or their original paths) to put back.", show_default=False
        ),
    ] = None,
    out: Annotated[
        Path | None, typer.Option("--out", "-o", file_okay=False, resolve_path=True, help=OUT_HELP)
    ] = None,
    restore_all: Annotated[
        bool, typer.Option("--all", help="Restore every quarantined original.")
    ] = False,
) -> None:
    """Put quarantined originals back; each replacement moves back into the output folder."""
    console = Console()
    if out is None:
        _fail("--out is required: the output folder whose library you replaced files in")
    if bool(files) == restore_all:
        _fail("give the files to restore, or --all (not both)")
    root = _library_root_for(out)
    # No automatic purge here, unlike the other commands: it could delete for good the very
    # originals the user is asking to get back.
    with _locked(out, "restore"):
        try:
            results = restore(root, None if restore_all else files)
        except QuarantineError as exc:
            _fail(str(exc))
        for r in results:
            tag = "[green]restored[/]" if r.ok else "[bold red]NOT RESTORED[/]"
            console.print(f"{tag} {escape(str(r.path))}: {escape(r.detail)}")
        if not results:
            console.print("Nothing to restore.")
        _log(default_vault_path(out), root, "restore", [r for r in results if r.entry is not None])
    if any(not r.ok for r in results):
        raise typer.Exit(1)

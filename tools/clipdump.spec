# What PyInstaller packs into the app. Run it through tools/build-exe.ps1.
#
# The result is a folder, not one file: a single exe unpacks itself into a temp folder at every
# start, which is slow, and Qt's license wants its DLLs to stay files that can be exchanged.
from pathlib import Path

repo = Path(SPECPATH).parent
gui = repo / "src" / "clipdump" / "gui"

a = Analysis(
    [str(gui / "__main__.py")],
    pathex=[str(repo / "src")],
    datas=[(str(gui / "icons"), "clipdump/gui/icons")],
)

# PyInstaller also takes the notes pip keeps about the installed clipdump. The app reads its version
# from METADATA; other files in there name folders of the PC it was built on.
a.datas = [
    entry
    for entry in a.datas
    if not (Path(entry[0]).parts[0].startswith("clipdump-") and Path(entry[0]).name != "METADATA")
]

exe = EXE(
    PYZ(a.pure),
    a.scripts,
    exclude_binaries=True,
    name="clipdump",
    icon=str(gui / "icons" / "clipdump.ico"),
    console=False,
    upx=False,  # packed exes set off more virus scanners
)
COLLECT(exe, a.binaries, a.datas, name="clipdump", upx=False)

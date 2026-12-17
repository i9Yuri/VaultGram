from pathlib import Path

root = Path(SPECPATH).parents[1]
plugins = {
    "platforms": {"qwindows.dll", "qoffscreen.dll"},
    "iconengines": {"qsvgicon.dll"},
    "imageformats": {"qsvg.dll", "qico.dll", "qjpeg.dll", "qgif.dll"},
}
analysis = Analysis(
    [str(root / "scripts/package_entry.py")],
    pathex=[str(root / "src")],
    datas=[(str(root / "src/vaultgram/ui/assets/*.svg"), "vaultgram/ui/assets")],
    excludes=["tkinter", "unittest", "pytest"],
)

binaries = []
for entry in analysis.binaries:
    name = Path(entry[0])
    if "plugins" in name.parts and name.name.lower() not in plugins.get(name.parent.name, set()):
        continue
    binaries.append(entry)

platforms = {Path(name).name.lower() for name, _, _ in binaries if Path(name).parent.name == "platforms"}
if platforms != plugins["platforms"]:
    raise RuntimeError(f"plugins Qt incompletos: {platforms}")

pyz = PYZ(analysis.pure)
exe = EXE(
    pyz, analysis.scripts, [], name="vaultgram", exclude_binaries=True,
    console=False, icon=str(Path.cwd() / "vaultgram.ico"), upx=False,
)
coll = COLLECT(exe, binaries, analysis.datas, name="vaultgram", upx=False)

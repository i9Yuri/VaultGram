from pathlib import Path

root = Path(SPECPATH)
qt_plugins = {
    "platforms": {"libqoffscreen.so", "libqwayland.so", "libqxcb.so"},
    "platformthemes": {"libqxdgdesktopportal.so"},
    "wayland-shell-integration": {"libxdg-shell.so"},
    "wayland-decoration-client": {"libbradient.so", "libadwaita.so"},
    "wayland-graphics-integration-client": {"libqt-plugin-wayland-egl.so"},
    "xcbglintegrations": {"libqxcb-egl-integration.so", "libqxcb-glx-integration.so"},
    "iconengines": {"libqsvgicon.so"},
    "imageformats": {"libqsvg.so", "libqjpeg.so", "libqgif.so", "libqico.so"},
}

analysis = Analysis(
    [str(root / "entry.py")],
    pathex=[str(root / "src")],
    datas=[(str(root / "src/vaultgram/ui/assets/*.svg"), "vaultgram/ui/assets")],
    hiddenimports=[],
    excludes=["tkinter", "unittest", "pytest"],
)

# Deixe GL/EGL e seu DRM no host para corresponder aos drivers carregados em execução.
host_libraries = (
    "libGL",
    "libEGL",
    "libgbm.so",
    "libdrm",
    "libX11.",
    "libX11-xcb.",
    "libstdc++.so",
    "libgcc_s.so",
)
binaries = []
for entry in analysis.binaries:
    name = Path(entry[0])
    if name.name.startswith(host_libraries + ("libQt6EglFS", "libQt6EglFs")):
        continue
    if name.parts[:3] == ("PySide6", "Qt", "plugins"):
        if name.name not in qt_plugins.get(name.parent.name, set()):
            continue
    binaries.append(entry)

platforms = {Path(name).name for name, _, _ in binaries if "/plugins/platforms/" in name}
if platforms != qt_plugins["platforms"]:
    raise RuntimeError(f"plugins de plataforma incompletos: {platforms}")

pyz = PYZ(analysis.pure)
exe = EXE(pyz, analysis.scripts, [], exclude_binaries=True, name="vaultgram", upx=False)
coll = COLLECT(exe, binaries, analysis.datas, name="vaultgram", upx=False)

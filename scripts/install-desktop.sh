#!/usr/bin/env bash
set -euo pipefail

vaultgram_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
data_dir="${XDG_DATA_HOME:-$HOME/.local/share}"
desktop_id=io.github.i9Yuri.VaultGram
applications="$data_dir/applications"
icons="$data_dir/icons/hicolor/scalable/apps"
mkdir -p -- "$applications" "$icons"
install -m 0644 -- "$vaultgram_root/src/vaultgram/ui/assets/vaultgram.svg" "$icons/$desktop_id.svg"

python3 - "$vaultgram_root" "$applications/$desktop_id.desktop" "$desktop_id" <<'PY'
import sys
from pathlib import Path

root, target, desktop_id = sys.argv[1:]
root = Path(root)
path = str(root / "scripts" / "run.sh")
if "\n" in path or "\r" in path:
    raise SystemExit("O caminho do VaultGram contém uma quebra de linha.")
# A entrada Exec passa primeiro pelo parser de strings do desktop e depois pelo parser de argumentos.
path = "".join("\\" + char if char in '\\"$`' else char for char in path).replace("%", "%%")
path = path.replace("\\", "\\\\")
launcher = (root / "desktop" / f"{desktop_id}.desktop").read_text()
target = Path(target)
temporary = target.with_suffix(".desktop.tmp")
temporary.write_text(launcher.replace("Exec=vaultgram\n", f'Exec="{path}"\n'))
temporary.replace(target)
print(f"VaultGram instalado em {target}")
PY

if command -v kbuildsycoca6 >/dev/null && [[ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ]]; then
    kbuildsycoca6 --noincremental >/dev/null
fi

#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
jobs=$1
id=io.github.i9Yuri.VaultGram
export DEBIAN_FRONTEND=noninteractive
export PIP_CERT=/etc/ubuntu-bootstrap-ca.crt

# A data do snapshot fixa a resolução das dependências nativas. O APT ainda
# valida a assinatura Ubuntu e os hashes dos índices e pacotes.
snapshot=https://snapshot.ubuntu.com/ubuntu/20261216T000000Z/
printf 'deb [check-valid-until=no] %s %s main universe\n' \
  "$snapshot" jammy "$snapshot" jammy-updates "$snapshot" jammy-security >/etc/apt/sources.list
# O namespace mapeia apenas o UID/GID do usuário. O postinst do Fontconfig
# só tenta atribuir a pasta ao grupo staff quando precisa criá-la.
mkdir -p /usr/local/share/fonts
apt_options=(-o APT::Sandbox::User=root -o Acquire::https::CaInfo="$PIP_CERT"
             -o Acquire::Languages=none -o Acquire::Retries=3 -o Dpkg::Use-Pty=0)
apt-get "${apt_options[@]}" update
apt-get "${apt_options[@]}" install -y --no-install-recommends \
  ca-certificates cmake g++ ninja-build gperf pkg-config libssl-dev zlib1g-dev \
  libgl1 libegl1 libfontconfig1 libdbus-1-3 libxkbcommon-x11-0 libxcb-cursor0 \
  libxcb-icccm4 libxcb-keysyms1 libxcb-shape0 libxcb-xinerama0 libxcb-xinput0 \
  libwayland-client0 libwayland-cursor0 libwayland-egl1 libxi6 binutils file

cmake -S /td -B /work/td -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_CXX_FLAGS_RELEASE="-O1 -DNDEBUG" -DCMAKE_SHARED_LINKER_FLAGS="-Wl,-z,defs"
# Um processo do GCC interrompido pode deixar objetos vazios no cache do Ninja.
find /work/td -name '*.o' -type f -size 0 -delete
cmake --build /work/td --target tdjson -j "$jobs"
python3 - <<'PYTHON'
import ctypes
import json

library = ctypes.CDLL("/work/td/libtdjson.so.1.8.72")
library.td_execute.restype = ctypes.c_char_p
option = json.loads(library.td_execute(b'{"@type":"getOption","name":"version"}'))
if option["value"] != "1.8.72":
    raise SystemExit("A TDLib compilada não informou a versão 1.8.72.")
PYTHON

python3 -m pip install --index-url https://pypi.org/simple --disable-pip-version-check \
  --require-hashes --only-binary=:all: --no-deps --force-reinstall --root-user-action=ignore -r requirements.txt
python3 -m PyInstaller --noconfirm vaultgram.spec
python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])' >version

app=AppDir
mkdir -p "$app/usr/bin" "$app/usr/share/doc/vaultgram/licenses"
cp -a dist/vaultgram/. "$app/usr/bin/"
strip --strip-debug "$app/usr/bin/_internal/libpython3.14.so.1.0"
cp AppRun "$app/"
chmod 755 "$app/AppRun"
install -Dm644 src/vaultgram/ui/assets/vaultgram.svg \
  "$app/usr/share/icons/hicolor/scalable/apps/$id.svg"
ln -s "usr/share/icons/hicolor/scalable/apps/$id.svg" "$app/$id.svg"
ln -s "$id.svg" "$app/.DirIcon"
cp "$id.desktop" "$app/"
printf 'X-AppImage-Version=%s\n' "$(cat version)" >>"$app/$id.desktop"

# O carregador ctypes existente procura lib/ ao lado do executável. O
# bootloader PyInstaller insere _internal na busca pelas libs nativas.
install -Dm755 /work/td/libtdjson.so.1.8.72 "$app/usr/bin/lib/libtdjson.so"
strip --strip-unneeded "$app/usr/bin/lib/libtdjson.so"
for library in libssl.so.3 libcrypto.so.3 libz.so.1; do
  install -m755 "/usr/lib/x86_64-linux-gnu/$library" "$app/usr/bin/_internal/$library"
done

doc="$app/usr/share/doc/vaultgram"
cp LICENSE THIRD-PARTY.md "$doc/"
cp -a notices/. "$doc/licenses/"
cp -a /usr/share/common-licenses "$doc/licenses/ubuntu-common"
cp /td/LICENSE_1_0.txt "$doc/licenses/TDLib.txt"
cp /python/lib/python3.14/LICENSE.txt "$doc/licenses/CPython.txt"
site=/python/lib/python3.14/site-packages
cp "$site"/pyinstaller-6.19.0.dist-info/licenses/COPYING.txt "$doc/licenses/PyInstaller.txt"
mkdir "$doc/sbom"
cp "$site"/{pyside6_essentials,shiboken6}-6.12.1.dist-info/sboms/*.spdx.json "$doc/sbom/"

# Os avisos de pacotes nativos vêm dos próprios .deb utilizados no bundle.
find "$app/usr/bin" -type f -name '*.so*' -printf '%f\n' | sort -u |
  while IFS= read -r library; do
    dpkg-query -S "*/$library" 2>/dev/null || true
  done | awk -F ': ' '{print $1}' | sort -u |
  while IFS= read -r package; do
    copyright="/usr/share/doc/${package%%:*}/copyright"
    [[ -r $copyright ]] || { echo "Aviso de licença ausente: $package" >&2; exit 1; }
    install -Dm644 "$copyright" "$doc/licenses/ubuntu/${package%%:*}.txt"
    dpkg-query -W -f='${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\n' "$package"
  done >"$doc/ubuntu-packages.tsv"

# Valide o teto real de símbolos ELF em todo o AppDir, inclusive a TDLib.
find "$app/usr/bin" -type f \( -name '*.so*' -o -name vaultgram \) -print0 |
  xargs -0 readelf --version-info | awk '
    match($0, /Name: GLIBC_[0-9.]+/) {
      split(substr($0, RSTART + 12, RLENGTH - 12), version, ".");
      if (version[1] > 2 || (version[1] == 2 && version[2] > 35)) {
        print "Símbolo acima do teto glibc 2.35:", $0 > "/dev/stderr"; invalid = 1;
      }
    }
    END { exit invalid }
  '

# Origem e configuração temporárias durante os diagnósticos.
mkdir -m 700 check-home check-runtime
env HOME="$PWD/check-home" XDG_RUNTIME_DIR="$PWD/check-runtime" QT_QPA_PLATFORM=offscreen \
  timeout 45 "$app/AppRun" --check-package

#!/usr/bin/env bash
set -euo pipefail
umask 022

project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
packaging="$project/scripts/appimage"
dist="$project/dist"
work="${VAULTGRAM_BUILD_DIR:-$dist/.build-appimage}"
jobs="${VAULTGRAM_BUILD_JOBS:-8}"
id=io.github.i9Yuri.VaultGram

[[ $(uname -m) == x86_64 ]] || { echo "O build requer Linux x86_64." >&2; exit 1; }
[[ $jobs =~ ^[1-9][0-9]*$ ]] || { echo "VAULTGRAM_BUILD_JOBS inválido." >&2; exit 1; }
for cmd in curl tar sha256sum unshare chroot mount flock timeout desktop-file-validate; do
  command -v "$cmd" >/dev/null || { echo "Ferramenta ausente: $cmd" >&2; exit 1; }
done
unshare -Urmpf true || { echo "O build requer namespaces de usuário, mount e PID." >&2; exit 1; }

mkdir -p -- "$dist" "$work"
work=$(cd -- "$work" && pwd)
exec 9>"$work/build.lock"
flock -n 9 || { echo "Já existe um build neste diretório." >&2; exit 1; }

fetch() {
  local name=$1 hash=$2 url=$3
  if [[ ! -f $work/$name ]] || ! (cd -- "$work" && sha256sum --check --status <<< "$hash  $name"); then
    curl --fail --location --silent --show-error --retry 3 --connect-timeout 20 \
      --max-time 240 "$url" -o "$work/$name.part"
    (cd -- "$work" && sha256sum --check <<< "$hash  $name.part")
    mv -f -- "$work/$name.part" "$work/$name"
  fi
}

fetch ubuntu.tar.gz 242cd8898b33ea806ef5f13b1076ed7c76f9f989d18384452f7166692438ff1a \
  https://cdimage.ubuntu.com/ubuntu-base/releases/22.04/release/ubuntu-base-22.04.5-base-amd64.tar.gz
fetch cpython.tar.gz aba74de36483922c75f15c424def465a0024885e5b01bf53cb56e465329af83c \
  https://github.com/astral-sh/python-build-standalone/releases/download/20261201/cpython-3.14.10%2B20261201-x86_64-unknown-linux-gnu-install_only.tar.gz
fetch td.tar.gz 49cb16e5ec0f8ccb620ec1c05b40ed12e95da13c64091c444fd9f0e85c3c6afc \
  https://codeload.github.com/tdlib/td/tar.gz/13dc0eb1222c037858df722cb0141ec436bb23b2
fetch appimagetool ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0 \
  https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage
fetch runtime 2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d \
  https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64

root="$work/root"
if [[ ! -e $root/etc/os-release ]]; then
  mkdir -p -- "$root"
  tar --extract --gzip --no-same-owner --exclude='./dev/*' --file="$work/ubuntu.tar.gz" -C "$root"
fi
if [[ ! -x $root/python/bin/python3 ]]; then
  tar --extract --gzip --no-same-owner --file="$work/cpython.tar.gz" -C "$root"
fi
if [[ ! -f $root/td/CMakeLists.txt ]]; then
  mkdir -p -- "$root/td"
  tar --extract --gzip --no-same-owner --strip-components=1 --file="$work/td.tar.gz" -C "$root/td"
fi

# CA e DNS do host servem apenas ao build, dentro do rootfs descartável.
ca_bundle="${SSL_CERT_FILE:-/etc/ssl/certs/ca-certificates.crt}"
install -m 0644 -- "$ca_bundle" "$root/etc/ubuntu-bootstrap-ca.crt"
install -m 0644 -- /etc/resolv.conf "$root/etc/resolv.conf"
touch "$root/dev/"{null,zero,random,urandom}
mkdir -p -- "$root/work"
stage=$(mktemp -d "$root/work/package.XXXXXXXX")
output=$(mktemp -d "$dist/.output.XXXXXXXX")
trap 'rm -rf -- "$stage" "$output"' EXIT

# A cópia contém apenas código Python e recursos SVG regulares.
(
  cd -- "$project"
  find src/vaultgram -type f \( -name '*.py' -o -name '*.svg' \) -print0 |
    tar --create --file=- --null --files-from=-
) | tar --extract --file=- -C "$stage"
cp -- "$project/scripts/package_entry.py" "$stage/entry.py"
cp -- "$packaging"/{vaultgram.spec,requirements.txt,build-in-root.sh,AppRun} \
  "$packaging/THIRD-PARTY.md" "$project"/{LICENSE,pyproject.toml} "$project/desktop/$id.desktop" "$stage/"
mkdir "$stage/notices"
while read -r name hash url; do
  fetch "$name" "$hash" "$url"
  archive="$work/$name"
  # Lista apenas licenças e avisos originais dos projetos fixados.
  tar -tf "$archive" | awk -F/ '
    /\/$/ { next }
    /\/LICENSES\// || $NF ~ /^(LICENSE|LICENCE|COPYING|COPYRIGHT|NOTICE)([._-]|$)/ ||
      $NF ~ /^(qt_attribution.*\.json|python-licenses\.rst|L?GPL[0-9]+\.txt)$/ { print }
  ' >"$stage/notice-files"
  test -s "$stage/notice-files"
  tar --extract --file="$archive" --no-same-owner --no-same-permissions \
    -C "$stage/notices" --files-from="$stage/notice-files"
done <"$packaging/notices.lock"
test -s "$stage/notices/qtbase-6.12.1/LICENSES/LGPL-3.0-only.txt"
test -s "$stage/notices/fuse-3.15.0/LICENSE"
test -s "$stage/notices/fuse-3.15.0/LGPL2.txt"
fetch ICU-LICENSE.txt f3005e195ff74d8812cc1f182a1c446fab678d70a10e3dada497585befee5416 \
  https://raw.githubusercontent.com/unicode-org/icu/release-73-2/icu4c/LICENSE
cp -- "$work/ICU-LICENSE.txt" "$stage/notices/"
chmod +x -- "$work/appimagetool"
inside() {
  unshare -Urmpf bash -ec '
    root=$1; shift
    mount -t proc proc "$root/proc"
    for device in null zero random urandom; do
      mount --bind "/dev/$device" "$root/dev/$device"
    done
    exec chroot "$root" /usr/bin/env -i HOME=/root \
      PATH=/python/bin:/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 \
      SOURCE_DATE_EPOCH=1797379200 PYTHONHASHSEED=0 "$@"
  ' bash "$root" "$@"
}
inside /bin/bash "${stage#"$root"}/build-in-root.sh" "$jobs" 2>&1 | tee "$work/build.log"
version=$(cat "$stage/version")
filename="VaultGram-$version-linux-x86_64.AppImage"
desktop-file-validate "$stage/AppDir/$id.desktop"
(
  cd -- "$output"
  "$work/appimagetool" --appimage-extract >/dev/null
  ARCH=x86_64 SOURCE_DATE_EPOCH=1797379200 squashfs-root/AppRun --no-appstream \
    --runtime-file "$work/runtime" --mksquashfs-opt -processors --mksquashfs-opt "$jobs" \
    "$stage/AppDir" "$filename"
  # O modo de extração é o mesmo que pode ser usado pelo usuário sem FUSE.
  mkdir -m 700 home runtime-dir
  for check in --check-package --check-ui; do
    env -i HOME="$output/home" PATH=/usr/bin:/bin TMPDIR="$output" \
      LANG=C.UTF-8 XDG_RUNTIME_DIR="$output/runtime-dir" QT_QPA_PLATFORM=offscreen \
      timeout 60 "./$filename" --appimage-extract-and-run "$check"
  done
  sha256sum "$filename" > "$filename.sha256"
)
mv -f -- "$output/$filename" "$output/$filename.sha256" "$dist/"
printf '%s\n' "$dist/$filename"

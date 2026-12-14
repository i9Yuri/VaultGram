#!/usr/bin/env bash
set -euo pipefail

# Compila e instala a TDLib oficial (somente libtdjson.so) em modo Release.
# Uso: ./scripts/build_tdlib.sh

TDLIB_REPO="https://github.com/tdlib/td.git"
TDLIB_COMMIT="13dc0eb1222c037858df722cb0141ec436bb23b2"
TDLIB_VERSION="1.8.72"

WORK_ROOT="${XDG_CACHE_HOME:-$HOME/.cache}/vaultgram-tdlib-build"
SRC_DIR="$WORK_ROOT/td"
BUILD_DIR="$WORK_ROOT/build"
INSTALL_DIR="${VAULTGRAM_TDLIB_DIR:-$HOME/.local/share/vaultgram/lib}"
LOG_FILE="$WORK_ROOT/build.log"
JOBS=8 # Seguro para Xeon E5-2667 v2 (16 threads) + 32 GB RAM

for cmd in git cmake g++ gperf; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERRO: dependência ausente: $cmd" >&2
    if [ "$cmd" = "gperf" ]; then
      echo "Instale com: sudo dnf install -y gperf" >&2
    fi
    exit 1
  fi
done

mkdir -p "$WORK_ROOT" "$INSTALL_DIR"
chmod 700 "$INSTALL_DIR"

if [ ! -d "$SRC_DIR/.git" ]; then
  echo "[1/4] Clonando repositório oficial da TDLib..."
  git clone --filter=blob:none "$TDLIB_REPO" "$SRC_DIR"
fi

echo "[2/4] Fixando commit oficial $TDLIB_COMMIT ($TDLIB_VERSION)..."
git -C "$SRC_DIR" fetch --depth=1 origin "$TDLIB_COMMIT" >/dev/null 2>&1 || git -C "$SRC_DIR" fetch origin
git -C "$SRC_DIR" checkout --detach "$TDLIB_COMMIT"
ACTUAL_COMMIT="$(git -C "$SRC_DIR" rev-parse HEAD)"
if [ "$ACTUAL_COMMIT" != "$TDLIB_COMMIT" ]; then
  echo "ERRO: commit inesperado ($ACTUAL_COMMIT != $TDLIB_COMMIT)" >&2
  exit 1
fi

GEN="Unix Makefiles"
if command -v ninja >/dev/null 2>&1; then
  GEN="Ninja"
fi

echo "[3/4] Configurando e compilando target tdjson em Release (-j$JOBS, log em $LOG_FILE)..."
cmake -S "$SRC_DIR" -B "$BUILD_DIR" -G "$GEN" \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX="$WORK_ROOT/stage" \
  >"$LOG_FILE" 2>&1

cmake --build "$BUILD_DIR" --target tdjson -j "$JOBS" >>"$LOG_FILE" 2>&1

echo "[4/4] Instalando libtdjson.so em $INSTALL_DIR..."
BUILT_SO="$(find "$BUILD_DIR" -maxdepth 2 -name 'libtdjson.so*' -type f | sort | tail -n 1)"
if [ -z "$BUILT_SO" ]; then
  echo "ERRO: libtdjson.so não encontrada após o build. Verifique $LOG_FILE" >&2
  exit 1
fi

cp -f "$BUILT_SO" "$INSTALL_DIR/libtdjson.so.$TDLIB_VERSION"
chmod 755 "$INSTALL_DIR/libtdjson.so.$TDLIB_VERSION"
ln -sfn "libtdjson.so.$TDLIB_VERSION" "$INSTALL_DIR/libtdjson.so"

SHA256="$(sha256sum "$INSTALL_DIR/libtdjson.so.$TDLIB_VERSION" | awk '{print $1}')"
cat >"$INSTALL_DIR/tdjson.build.json" <<EOF
{
  "repo": "$TDLIB_REPO",
  "commit": "$TDLIB_COMMIT",
  "version": "$TDLIB_VERSION",
  "so_file": "libtdjson.so.$TDLIB_VERSION",
  "sha256": "$SHA256"
}
EOF
chmod 600 "$INSTALL_DIR/tdjson.build.json"

echo "Concluído: $INSTALL_DIR/libtdjson.so -> libtdjson.so.$TDLIB_VERSION (sha256: $SHA256)"

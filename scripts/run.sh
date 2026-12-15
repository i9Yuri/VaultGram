#!/usr/bin/env bash
set -euo pipefail

vaultgram_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ ! -x "$vaultgram_root/.venv/bin/python" ]]; then
    printf '%s\n' 'Ambiente virtual ausente. Consulte AGENTS.md na pasta VaultGram.' >&2
    exit 1
fi
cd -- "$vaultgram_root"
exec "$vaultgram_root/.venv/bin/python" -m vaultgram "$@"

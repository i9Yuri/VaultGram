# VaultGram e componentes de terceiros

O arquivo `LICENSE` aplica-se ao VaultGram. As permissões e obrigações dos componentes abaixo seguem suas licenças próprias, inclusive a permissão LGPL de substituir bibliotecas e de fazer engenharia reversa para depurar modificações nessas bibliotecas. Extraia a imagem com `--appimage-extract` para inspecionar ou substituir as bibliotecas dinâmicas em `squashfs-root/usr/bin/_internal` e iniciar com `squashfs-root/AppRun`.

- Qt, PySide6 Essentials e Shiboken 6.12.1 sob LGPLv3, com avisos de terceiros e SBOMs. [Qt](https://download.qt.io/official_releases/qt/6.12/6.12.1/), [PySide/Shiboken](https://github.com/pyside/pyside-setup/tree/v6.12.1), [ICU 73.2](https://github.com/unicode-org/icu/tree/release-73-2).
- CPython 3.14.10 e dependências incorporadas, incluindo SQLite em domínio público. [CPython](https://www.python.org/downloads/release/python-31410/), [Python Build Standalone 20261201](https://github.com/astral-sh/python-build-standalone/releases/tag/20261201).
- TDLib 1.8.72 sob Boost Software License 1.0. [Fonte exata](https://github.com/tdlib/td/tree/13dc0eb1222c037858df722cb0141ec436bb23b2).
- PyInstaller 6.19.0, com exceção do bootloader. [Fonte](https://github.com/pyinstaller/pyinstaller/tree/v6.19.0).
- Bibliotecas Ubuntu 22.04. Consulte `ubuntu-packages.tsv` para versões binárias e fontes, e `licenses/ubuntu` para os avisos. [Snapshot Ubuntu](https://snapshot.ubuntu.com/ubuntu/20261216T000000Z/).
- Runtime AppImage Type 2, com libfuse, Squashfuse, musl, zlib, zstd e mimalloc. [Fonte, patches e instruções de build](https://github.com/AppImage/type2-runtime/tree/20251108), [pacotes Alpine 3.21](https://pkgs.alpinelinux.org/packages?branch=v3.21).

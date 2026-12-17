# VaultGram e componentes de terceiros no Windows

O arquivo `LICENSE` rege o VaultGram. Os demais componentes seguem suas próprias licenças. Para substituir e depurar bibliotecas Qt nos termos da LGPLv3, use os arquivos instalados em `_internal`. O desinstalador gerencia os arquivos distribuídos pelo setup.

- Qt, PySide6 Essentials e Shiboken 6.12.1 sob LGPLv3. [Qt](https://download.qt.io/official_releases/qt/6.12/6.12.1/), [PySide e Shiboken](https://github.com/pyside/pyside-setup/tree/v6.12.1).
- CPython 3.14.10 e componentes incorporados, incluindo SQLite em domínio público. [Python Build Standalone 20261201](https://github.com/astral-sh/python-build-standalone/releases/tag/20261201).
- TDLib 1.8.72 com OpenSSL 3.6.5 e zlib 1.3.2 estáticos. [TDLib](https://github.com/tdlib/td/tree/13dc0eb1222c037858df722cb0141ec436bb23b2), [OpenSSL](https://github.com/openssl/openssl/tree/openssl-3.6.5), [zlib](https://github.com/madler/zlib/tree/v1.3.2).
- PyInstaller 6.19.0, com exceção do bootloader, e Inno Setup 6.7.1. [PyInstaller](https://github.com/pyinstaller/pyinstaller/tree/v6.19.0), [Inno Setup](https://github.com/jrsoftware/issrc/tree/is-6_7_1).
- DLLs redistribuíveis Microsoft Visual C++ provenientes do wheel oficial PySide6 Essentials e do CPython. [Redistribuição do Visual C++](https://learn.microsoft.com/cpp/windows/redistributing-visual-cpp-files).

"""Gera o ícone e verifica o conteúdo redistribuível do pacote Windows."""

import re
import shutil
import sys
import tarfile
from pathlib import Path, PurePosixPath


def icon(source, output):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer

    renderer = QSvgRenderer(str(source))
    image = QImage(256, 256, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        renderer.render(painter)
    if not renderer.isValid() or not image.save(str(output), "ICO"):
        raise SystemExit("Não foi possível gerar o ícone Windows.")


def notices(output, archives):
    notice_name = re.compile(r"^(LICENSE|LICENCE|COPYING|COPYRIGHT|NOTICE)([._-]|$)", re.IGNORECASE)
    for archive in archives:
        with tarfile.open(archive) as source:
            count = 0
            for member in source:
                name = PurePosixPath(member.name)
                if not member.isfile() or name.is_absolute() or ".." in name.parts:
                    continue
                if not (
                    notice_name.match(name.name)
                    or "LICENSES" in name.parts
                    or name.name.startswith("qt_attribution")
                    and name.suffix == ".json"
                    or name.name == "python-licenses.rst"
                ):
                    continue
                target = output.joinpath(*name.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.extractfile(member) as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                count += 1
            if not count:
                raise SystemExit(f"Nenhum aviso de licença encontrado em {archive.name}.")


def audit(payload):
    import pefile

    files = tuple(payload.rglob("*"))
    names = {item.name.lower() for item in files if item.is_file()}
    missing = {
        "vaultgram.exe",
        "tdjson.dll",
        "python314.dll",
        "sqlite3.dll",
        "_sqlite3.pyd",
        "qwindows.dll",
        "qoffscreen.dll",
        "qsvgicon.dll",
        "msvcp140.dll",
        "vcruntime140.dll",
        "vaultgram.svg",
        "license",
    } - names
    if missing:
        raise SystemExit(f"Arquivos obrigatórios ausentes: {sorted(missing)}")
    td_path = payload / "lib/tdjson.dll"
    if not td_path.is_file():
        raise SystemExit("A TDLib deve ficar em lib/tdjson.dll.")
    for item in files:
        if item.is_symlink() or item.is_junction():
            raise SystemExit(f"Link fora do contrato de empacotamento: {item.name}")
        if item.name.lower() in {
            ".git",
            ".venv",
            "credentials.json",
            "tdlib_data",
            "tdlib_files",
            "__pycache__",
        } or item.suffix.lower() in {".db", ".sqlite", ".sqlite3", ".session", ".key", ".vol"}:
            raise SystemExit(f"Arquivo ou diretório operacional no pacote: {item.name}")
        if item.suffix.lower() in {".dll", ".pyd", ".exe"}:
            with pefile.PE(str(item), fast_load=True) as binary:
                if binary.FILE_HEADER.Machine != 0x8664:
                    raise SystemExit(f"Binário fora da arquitetura x64: {item.name}")
                if item == td_path:
                    binary.parse_data_directories(directories=[1])
                    imports = [
                        ref.dll.decode("ascii").lower() for ref in binary.DIRECTORY_ENTRY_IMPORT
                    ]
                    if any(
                        name.startswith(("libcrypto", "libssl", "zlib", "msvcp", "vcruntime"))
                        for name in imports
                    ):
                        raise SystemExit(
                            f"A TDLib depende de uma biblioteca dinâmica inesperada: {imports}"
                        )
    print("Inventário Windows OK | PE x64 | plugins Qt | sem arquivos operacionais")


if __name__ == "__main__":
    command, *args = sys.argv[1:]
    paths = [Path(arg) for arg in args]
    if command == "icon":
        icon(*paths)
    elif command == "notices":
        notices(paths[0], paths[1:])
    elif command == "audit":
        audit(*paths)
    else:
        raise SystemExit(f"Operação inválida: {command}")

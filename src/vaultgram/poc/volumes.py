"""Divisão em volumes, remontagem verificada e manifesto JSON (sem rede, sem Qt)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

CHUNK = 1 << 20


class IntegrityError(Exception):
    pass


@dataclass(frozen=True)
class Volume:
    index: int
    size: int
    sha256: str


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(CHUNK):
            h.update(block)
    return h.hexdigest()


def split_file(src: Path, volume_size: int, outdir: Path) -> tuple[str, list[Volume]]:
    """Divide sem compressão em `NNN.vol`. Devolve (sha256 total, volumes)."""
    if volume_size <= 0:
        raise ValueError("volume_size deve ser > 0")
    if src.stat().st_size == 0:
        raise ValueError("arquivo vazio")
    outdir.mkdir(parents=True, exist_ok=True)
    total = hashlib.sha256()
    volumes: list[Volume] = []
    with src.open("rb") as f:
        while True:
            vh, size, index = hashlib.sha256(), 0, len(volumes)
            with (outdir / f"{index:03d}.vol").open("wb") as out:
                while size < volume_size:
                    block = f.read(min(CHUNK, volume_size - size))
                    if not block:
                        break
                    out.write(block)
                    vh.update(block)
                    total.update(block)
                    size += len(block)
            if size == 0:
                (outdir / f"{index:03d}.vol").unlink()
                break
            volumes.append(Volume(index, size, vh.hexdigest()))
    return total.hexdigest(), volumes


def reassemble(parts: list[tuple[Volume, Path]], dest: Path, expected_sha256: str) -> str:
    """Valida cada volume e o total; só deixa `dest` no disco se tudo conferir."""
    tmp = dest.with_name(dest.name + ".part")
    total = hashlib.sha256()
    try:
        with tmp.open("wb") as out:
            for vol, path in sorted(parts, key=lambda p: p[0].index):
                data = path.read_bytes()
                if len(data) != vol.size or hashlib.sha256(data).hexdigest() != vol.sha256:
                    raise IntegrityError(f"volume {vol.index} corrompido")
                total.update(data)
                out.write(data)
        digest = total.hexdigest()
        if digest != expected_sha256:
            raise IntegrityError("sha256 total diverge")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(dest)
    return digest


def build_manifest(
    node_id: str,
    name: str,
    size: int,
    sha256: str,
    volume_size: int,
    volumes: list[Volume],
    refs: list[dict],
) -> bytes:
    doc = {
        "v": 1,
        "type": "file",
        "id": node_id,
        "name": name,
        "size": size,
        "sha256": sha256,
        "volume_size": volume_size,
        "volumes": [
            {"i": v.index, "size": v.size, "sha256": v.sha256, **r}
            for v, r in zip(volumes, refs, strict=True)
        ],
    }
    return json.dumps(doc, separators=(",", ":"), sort_keys=True).encode()


def parse_manifest(raw: bytes) -> dict:
    try:
        doc = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ValueError("manifesto inválido") from e
    if not isinstance(doc, dict) or doc.get("v") != 1:
        raise ValueError("versão de manifesto não suportada")
    for key in ("id", "name", "size", "sha256", "volumes"):
        if key not in doc:
            raise ValueError(f"manifesto sem campo {key}")
    return doc

import hashlib

import pytest

from vaultgram.poc.volumes import (
    IntegrityError,
    build_manifest,
    parse_manifest,
    reassemble,
    split_file,
)


def _make(tmp_path, data: bytes):
    src = tmp_path / "src.bin"
    src.write_bytes(data)
    return src


def test_split_sizes_and_hashes(tmp_path):
    data = bytes(range(10))
    total, vols = split_file(_make(tmp_path, data), 4, tmp_path / "v")
    assert total == hashlib.sha256(data).hexdigest()
    assert [v.size for v in vols] == [4, 4, 2]
    assert vols[0].sha256 == hashlib.sha256(data[:4]).hexdigest()
    assert (tmp_path / "v" / "000.vol").read_bytes() == data[:4]


def test_split_exact_multiple(tmp_path):
    _, vols = split_file(_make(tmp_path, b"x" * 8), 4, tmp_path / "v")
    assert [v.size for v in vols] == [4, 4]


def test_split_rejects_empty_and_bad_size(tmp_path):
    with pytest.raises(ValueError):
        split_file(_make(tmp_path, b""), 4, tmp_path / "v")
    with pytest.raises(ValueError):
        split_file(_make(tmp_path, b"abc"), 0, tmp_path / "v")


def test_reassemble_roundtrip(tmp_path):
    data = bytes(range(250)) * 7
    total, vols = split_file(_make(tmp_path, data), 300, tmp_path / "v")
    parts = [(v, tmp_path / "v" / f"{v.index:03d}.vol") for v in vols]
    dest = tmp_path / "out.bin"
    assert reassemble(parts, dest, total) == total
    assert dest.read_bytes() == data


def test_reassemble_detects_corrupt_volume(tmp_path):
    total, vols = split_file(_make(tmp_path, b"a" * 10), 4, tmp_path / "v")
    parts = [(v, tmp_path / "v" / f"{v.index:03d}.vol") for v in vols]
    parts[1][1].write_bytes(b"zzzz")
    with pytest.raises(IntegrityError):
        reassemble(parts, tmp_path / "out.bin", total)
    assert not (tmp_path / "out.bin").exists()


def test_reassemble_detects_wrong_total(tmp_path):
    _, vols = split_file(_make(tmp_path, b"a" * 10), 4, tmp_path / "v")
    parts = [(v, tmp_path / "v" / f"{v.index:03d}.vol") for v in vols]
    with pytest.raises(IntegrityError):
        reassemble(parts, tmp_path / "out.bin", "0" * 64)


def test_manifest_roundtrip_and_validation(tmp_path):
    total, vols = split_file(_make(tmp_path, b"a" * 10), 4, tmp_path / "v")
    refs = [{"chat": -1, "msg": 100 + v.index, "uid": f"u{v.index}"} for v in vols]
    raw = build_manifest("n" * 32, "a.bin", 10, total, 4, vols, refs)
    m = parse_manifest(raw)
    assert m["size"] == 10 and len(m["volumes"]) == 3 and m["volumes"][2]["msg"] == 102
    with pytest.raises(ValueError):
        parse_manifest(b'{"v":2}')
    with pytest.raises(ValueError):
        parse_manifest(b"nao e json")

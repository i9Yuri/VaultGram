"""Validação real da Fase 1.2 (rede + conta real). Execute no SEU terminal.

  python -m vaultgram.poc.validate setup           # grava api_id/api_hash (0600), sem eco do hash
  python -m vaultgram.poc.validate login           # login interativo; sessão persiste
  python -m vaultgram.poc.validate create-channel  # cria canal privado de teste (pede confirmação)
  python -m vaultgram.poc.validate validate        # testes funcionais (2 processos)
  python -m vaultgram.poc.validate bench           # ~100 MiB (2 processos)

Resultados sanitizados (sem telefone, hash, código, chave) em ~/.local/share/vaultgram/results/.
Só toca no chat de teste gravado em ~/.config/vaultgram/test_chat.json.
"""

from __future__ import annotations

import getpass
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from vaultgram.poc.events import (
    build_caption,
    build_manifest_caption,
    document_ref,
    parse_caption,
    send_outcome,
)
from vaultgram.poc.metrics import analyze_progress, memory_mib
from vaultgram.poc.policy import Policy
from vaultgram.poc.tdlib_poc import (
    CONFIG_DIR,
    DATA_DIR,
    Td,
    authenticate,
    harden_permissions,
    load_credentials,
    logout,
)
from vaultgram.poc.volumes import (
    IntegrityError,
    Volume,
    build_manifest,
    parse_manifest,
    reassemble,
    sha256_file,
    split_file,
)

RESULTS = DATA_DIR / "results"
WORK = DATA_DIR / "poc_work"
TEST_CHAT = CONFIG_DIR / "test_chat.json"
FILES_DIR = DATA_DIR / "tdlib_files"
SMALL = 256 * 1024
MULTI_SIZE, MULTI_VOL = 1_000_003, 200_000
BENCH_SIZE = 100 * 1024 * 1024
LONG = 3600.0


# ---------- infraestrutura ----------
def secure_dirs() -> None:
    for d in (CONFIG_DIR, DATA_DIR, RESULTS, WORK):
        d.mkdir(parents=True, exist_ok=True)
    for d in (CONFIG_DIR, DATA_DIR):
        d.chmod(0o700)


def save(name: str, data: dict) -> Path:
    secure_dirs()
    path = RESULTS / f"{name}.json"
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    path.chmod(0o600)
    return path


def load(name: str) -> dict:
    return json.loads((RESULTS / f"{name}.json").read_text())


class StepSkipped(Exception):
    pass


class Report:
    """Registra cada passo com ok/erro/tempo; um passo falho não derruba os demais."""

    def __init__(self) -> None:
        self.steps: dict[str, dict] = {}

    def skip(self, name: str, reason: str) -> None:
        self.steps[name] = {"ok": False, "skipped": True, "secs": 0.0, "reason": reason}
        print(f"[SKIP] {name}: {reason}")

    def run(self, name: str, fn):
        t0 = time.monotonic()
        try:
            data = fn() or {}
            self.steps[name] = {"ok": True, "secs": round(time.monotonic() - t0, 2), **data}
            print(f"[ok]   {name}")
            return data
        except StepSkipped as e:
            self.skip(name, str(e))
            return None
        except Exception as e:  # noqa: BLE001 - queremos registrar qualquer falha
            self.steps[name] = {
                "ok": False,
                "secs": round(time.monotonic() - t0, 2),
                "error": f"{type(e).__name__}: {e}"[:300],
            }
            print(f"[FAIL] {name}: {self.steps[name]['error']}")
            return None


def open_td(policy: Policy | None = None) -> tuple[Td, int]:
    """Abre o cliente restrito ao canal de teste (e só a ele), salvo política explícita."""
    secure_dirs()
    harden_permissions([CONFIG_DIR, DATA_DIR])
    api_id, api_hash = load_credentials()
    if policy is None:
        policy = Policy()
        if TEST_CHAT.exists():
            policy.allow_chat(json.loads(TEST_CHAT.read_text())["chat_id"])
    td = Td(policy=policy)
    td.harden_paths = [CONFIG_DIR, DATA_DIR]
    return td, authenticate(td, api_id, api_hash)


def test_chat_id(td: Td) -> int:
    cfg = json.loads(TEST_CHAT.read_text())
    return td.call({"@type": "getChat", "chat_id": cfg["chat_id"]})["id"]


# ---------- operações sobre o TDLib ----------
def upload_doc(td: Td, chat_id: int, path: Path, caption: str) -> dict:
    abs_path = path.resolve()
    if not abs_path.is_file():
        raise FileNotFoundError(f"Arquivo para upload não encontrado: {abs_path}")
    td.file_events.clear()
    t0 = time.monotonic()
    sent = td.call(
        {
            "@type": "sendMessage",
            "chat_id": chat_id,
            "input_message_content": {
                "@type": "inputMessageDocument",
                "document": {
                    "@type": "inputDocument",
                    "document": {"@type": "inputFileLocal", "path": str(abs_path)},
                    "disable_content_type_detection": True,
                },
                "caption": {"@type": "formattedText", "text": caption},
            },
        }
    )
    pending_id = sent["id"]
    pending_file = sent["content"]["document"]["document"]["id"]
    kind, value = td.pump_until(lambda m: send_outcome(m, pending_id), timeout=LONG)
    if kind != "ok":
        raise RuntimeError(f"upload falhou: {value}")
    elapsed = time.monotonic() - t0
    msg = td.call({"@type": "getMessage", "chat_id": chat_id, "message_id": value})
    ref = document_ref(msg)
    samples = [
        (e["t"] - t0, e["up"], e["size"]) for e in td.file_events if e["up_active"] or e["up"]
    ]
    return {
        "pending_id": pending_id,
        "pending_state": sent.get("sending_state", {}).get("@type"),
        "final_id": value,
        "id_changed": pending_id != value,
        "uploaded_flag": ref["uploaded"],
        "ref": ref,
        "pending_file_id": pending_file,
        "elapsed_s": round(elapsed, 2),
        "progress": analyze_progress(samples),
    }


def download_msg(td: Td, chat_id: int, message_id: int, dest: Path) -> dict:
    td.file_events.clear()
    t0 = time.monotonic()
    msg = td.call({"@type": "getMessage", "chat_id": chat_id, "message_id": message_id})
    return _download_file(td, msg["content"]["document"]["document"]["id"], dest, t0)


def download_remote_id(td: Td, remote_id: str, dest: Path) -> dict:
    td.file_events.clear()
    t0 = time.monotonic()
    f = td.call(
        {
            "@type": "getRemoteFile",
            "remote_file_id": remote_id,
            "file_type": {"@type": "fileTypeDocument"},
        }
    )
    return _download_file(td, f["id"], dest, t0)


def _download_file(td: Td, file_id: int, dest: Path, t0: float) -> dict:
    f = td.call(
        {
            "@type": "downloadFile",
            "file_id": file_id,
            "priority": 32,
            "offset": 0,
            "limit": 0,
            "synchronous": True,
        },
        timeout=LONG,
    )
    elapsed = time.monotonic() - t0
    local = Path(f["local"]["path"])
    shutil.copyfile(local, dest)
    samples = [(e["t"] - t0, e["down"], e["size"]) for e in td.file_events if e["id"] == file_id]
    return {
        "elapsed_s": round(elapsed, 2),
        "from_tdlib_cache_dir": FILES_DIR in local.parents,
        "progress": analyze_progress(samples),
    }


def send_bytes_doc(td: Td, chat_id: int, name: str, payload: bytes, caption: str) -> dict:
    path = WORK / name
    path.write_bytes(payload)
    try:
        return upload_doc(td, chat_id, path, caption)
    finally:
        path.unlink(missing_ok=True)


def search_token(td: Td, chat_id: int, token: str, tries: int = 4) -> dict:
    """Acha mensagens pela legenda: busca do servidor; se falhar, varre o chat de teste."""
    for attempt in range(tries):
        res = td.call(
            {
                "@type": "searchChatMessages",
                "chat_id": chat_id,
                "query": token,
                "limit": 20,
                "filter": {"@type": "searchMessagesFilterDocument"},
            }
        )
        ids = [m["id"] for m in res.get("messages", []) if _caption_token(m) == token]
        if ids:
            return {"method": "searchChatMessages", "attempts": attempt + 1, "ids": ids}
        time.sleep(2)
    hist = td.call(
        {
            "@type": "getChatHistory",
            "chat_id": chat_id,
            "from_message_id": 0,
            "offset": 0,
            "limit": 100,
            "only_local": False,
        }
    )
    ids = [m["id"] for m in hist.get("messages", []) if _caption_token(m) == token]
    return {"method": "getChatHistory(fallback)", "attempts": tries, "ids": ids}


def _caption_token(m: dict) -> str | None:
    cap = parse_caption(m.get("content", {}).get("caption", {}).get("text", ""))
    return cap["u"] if cap else None


def drop_local_copy(td: Td, chat_id: int, message_id: int) -> None:
    msg = td.call({"@type": "getMessage", "chat_id": chat_id, "message_id": message_id})
    td.call({"@type": "deleteFile", "file_id": msg["content"]["document"]["document"]["id"]})


# ---------- comandos ----------
def cmd_setup() -> None:
    secure_dirs()
    print("Obtenha api_id/api_hash em https://my.telegram.org (API development tools).")
    api_id = int(input("api_id: ").strip())
    api_hash = getpass.getpass("api_hash (não aparece na tela): ").strip()
    path = CONFIG_DIR / "credentials.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"api_id": api_id, "api_hash": api_hash}, f)
    path.chmod(0o600)
    print(f"Gravado em {path} (0600). Próximo: login")


def cmd_login() -> None:
    td, prompts = open_td()
    print(f"autenticado (interações necessárias: {prompts})")
    td.close()


def cmd_create_channel() -> None:
    if TEST_CHAT.exists():
        sys.exit(f"Já existe chat de teste em {TEST_CHAT}. Apague o arquivo para recriar.")
    print("Vou criar UM canal privado novo chamado 'VaultGram Test' na sua conta.")
    if input("Digite 'sim' para autorizar: ").strip().lower() != "sim":
        sys.exit("Cancelado.")
    td, _ = open_td(Policy(allow_create_channel=True))
    chat = td.call(
        {
            "@type": "createNewSupergroupChat",
            "title": "VaultGram Test",
            "is_channel": True,
            "description": "Canal privado de testes do VaultGram",
        }
    )
    fd = os.open(TEST_CHAT, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"chat_id": chat["id"]}, f)
    print("Canal criado e registrado.")
    td.close()


def cmd_logout() -> None:
    print("Isto REVOGA a sessão do VaultGram no Telegram e apaga o banco local de sessão.")
    if input("Digite 'sim' para confirmar: ").strip().lower() != "sim":
        sys.exit("Cancelado.")
    td, _ = open_td(Policy(allow_logout=True))
    print("sessão revogada" if logout(td) else "logout sem confirmação: encerre em Dispositivos")


def cmd_validate() -> None:
    rep = Report()
    td, prompts = open_td()
    rep.steps["session_first_run"] = {"ok": True, "interactions": prompts}
    chat = test_chat_id(td)
    info = td.call({"@type": "getChat", "chat_id": chat})
    sg = td.call({"@type": "getSupergroup", "supergroup_id": info["type"]["supergroup_id"]})
    rep.steps["channel"] = {
        "ok": info["type"]["@type"] == "chatTypeSupergroup" and info["type"]["is_channel"],
        "is_channel": info["type"].get("is_channel"),
        "has_public_username": bool(sg.get("usernames", {}).get("active_usernames")),
    }
    SMALL_PATH = WORK / "single_src.bin"
    SMALL_PATH.write_bytes(secrets.token_bytes(SMALL))
    digest = sha256_file(SMALL_PATH)
    token = uuid.uuid4().hex
    state: dict = {"chat_id": chat}

    def single_upload():
        r = upload_doc(td, chat, SMALL_PATH, build_caption(token, 0, 1, digest))
        state["single"] = {
            "token": token,
            "message_id": r["final_id"],
            "remote_id": r["ref"]["remote_id"],
            "sha256": digest,
        }
        return {k: r[k] for k in r if k != "ref"} | {
            "has_remote_id": bool(r["ref"]["remote_id"]),
            "has_unique_id": bool(r["ref"]["unique_id"]),
        }

    rep.run("single_upload", single_upload)

    def single_search():
        if "single" not in state:
            raise StepSkipped("single_upload falhou")
        r = search_token(td, chat, token)
        return {**r, "found": state["single"]["message_id"] in r["ids"], "ids": len(r["ids"])}

    rep.run("single_search_immediate", single_search)

    def manifest_roundtrip():
        mtoken = uuid.uuid4().hex
        doc = json.dumps(
            {"v": 1, "id": mtoken, "name": "probe", "size": 1, "sha256": "0" * 64, "volumes": []}
        ).encode()
        r = send_bytes_doc(td, chat, f"manifest.{mtoken}.json", doc, build_manifest_caption(mtoken))
        s = search_token(td, chat, mtoken)
        found = r["final_id"] in s["ids"]
        dest = WORK / "manifest_dl.json"
        download_msg(td, chat, r["final_id"], dest)
        same = dest.read_bytes() == doc
        dest.unlink(missing_ok=True)
        state["manifest_probe"] = {"token": mtoken, "message_id": r["final_id"], "bytes": doc.hex()}
        return {"search_method": s["method"], "found": found, "download_equal": same}

    rep.run("manifest_send_search_download", manifest_roundtrip)

    def multi_upload():
        src = WORK / "multi_src.bin"
        src.write_bytes(secrets.token_bytes(MULTI_SIZE))
        total, vols = split_file(src, MULTI_VOL, WORK / "multi_vols")
        node = uuid.uuid4().hex
        refs, ups = [], []
        for v in vols:
            r = upload_doc(
                td,
                chat,
                WORK / "multi_vols" / f"{v.index:03d}.vol",
                build_caption(node, v.index, len(vols), v.sha256),
            )
            refs.append({"chat": chat, "msg": r["final_id"], "uid": r["ref"]["unique_id"]})
            ups.append(r["elapsed_s"])
        raw = build_manifest(node, "multi_src.bin", MULTI_SIZE, total, MULTI_VOL, vols, refs)
        m = send_bytes_doc(td, chat, f"manifest.{node}.json", raw, build_manifest_caption(node))
        state["multi"] = {"node": node, "manifest_msg": m["final_id"], "sha256": total}
        shutil.rmtree(WORK / "multi_vols")
        src.unlink()
        return {"volumes": len(vols), "volume_upload_secs": ups, "manifest_msg_ok": True}

    rep.run("multi_volume_upload", multi_upload)
    SMALL_PATH.unlink(missing_ok=True)
    state["mem_phase_a"] = memory_mib()
    save("state_a", state)
    td.close()
    print("Reiniciando processo para validar sessão e recuperação...")
    out = subprocess.run([sys.executable, "-m", "vaultgram.poc.validate", "phase-b"], check=False)
    rep.steps["phase_b_exit_code"] = {"ok": out.returncode == 0, "code": out.returncode}
    b = load("phase_b") if (RESULTS / "phase_b.json").exists() else {}
    rep.steps.update({f"B:{k}": v for k, v in b.get("steps", {}).items()})
    all_ok = all(v.get("ok") for v in rep.steps.values())
    path = save("validate", {"all_ok": all_ok, "steps": rep.steps, "memory": memory_mib()})
    print(f"\nTUDO OK: {all_ok} | resultados: {path}")
    sys.exit(0 if all_ok else 1)


def cmd_phase_b() -> None:
    rep = Report()
    st = load("state_a")
    td, prompts = open_td()
    rep.steps["session_persisted"] = {"ok": prompts == 0, "interactions": prompts}
    chat = test_chat_id(td)
    one = st.get("single")
    rep.run("chat_available_after_restart", lambda: {"chat_id_matches": chat == st["chat_id"]})

    def by_ids():
        if not one:
            raise StepSkipped("single_upload falhou na fase A")
        dest = WORK / "single_dl_ids.bin"
        r = download_msg(td, chat, one["message_id"], dest)
        ok = sha256_file(dest) == one["sha256"]
        dest.unlink(missing_ok=True)
        if not ok:
            raise IntegrityError("sha256 diverge (download por chat/message_id)")
        return {**r, "sha256_equal": ok}

    rep.run("download_by_chat_message_id", by_ids)

    def by_remote():
        if not one:
            raise StepSkipped("single_upload falhou na fase A")
        dest = WORK / "single_dl_remote.bin"
        r = download_remote_id(td, one["remote_id"], dest)
        ok = sha256_file(dest) == one["sha256"]
        dest.unlink(missing_ok=True)
        if not ok:
            raise IntegrityError("sha256 diverge (download por remote_id)")
        return {**r, "sha256_equal": ok}

    rep.run("download_by_remote_id", by_remote)

    def by_search():
        if not one:
            raise StepSkipped("single_upload falhou na fase A")
        s = search_token(td, chat, one["token"])
        if not s["ids"]:
            raise LookupError("não encontrado por legenda")
        dest = WORK / "single_dl_search.bin"
        download_msg(td, chat, s["ids"][0], dest)
        ok = sha256_file(dest) == one["sha256"]
        dest.unlink(missing_ok=True)
        return {
            "method": s["method"],
            "same_message_id": s["ids"][0] == one["message_id"],
            "sha256_equal": ok,
        }

    rep.run("recover_by_caption_search_after_restart", by_search)

    def manifest_probe():
        mp = st.get("manifest_probe")
        if not mp:
            raise StepSkipped("manifest_send_search_download falhou na fase A")
        s = search_token(td, chat, mp["token"])
        if not s["ids"]:
            raise LookupError("manifesto não encontrado")
        dest = WORK / "manifest_b.json"
        download_msg(td, chat, s["ids"][0], dest)
        same = dest.read_bytes() == bytes.fromhex(mp["bytes"])
        dest.unlink(missing_ok=True)
        return {"method": s["method"], "download_equal": same}

    rep.run("manifest_recovered_after_restart", manifest_probe)

    def multi():
        mu = st.get("multi")
        if not mu:
            raise StepSkipped("multi_volume_upload falhou na fase A")
        s = search_token(td, chat, mu["node"])
        mids = []
        for i in s["ids"]:  # acha o documento de manifesto entre os resultados
            m = td.call({"@type": "getMessage", "chat_id": chat, "message_id": i})
            cap = parse_caption(m["content"].get("caption", {}).get("text", "")) or {}
            if cap.get("t") == "m":
                mids.append(i)
        if len(mids) != 1:
            raise LookupError(f"manifesto: {len(mids)} candidatos")
        mpath = WORK / "multi_manifest.json"
        download_msg(td, chat, mids[0], mpath)
        man = parse_manifest(mpath.read_bytes())
        mpath.unlink()
        parts = []
        for v in man["volumes"]:
            dest = WORK / f"multi_dl_{v['i']:03d}.vol"
            download_msg(td, v["chat"], v["msg"], dest)
            parts.append((Volume(v["i"], v["size"], v["sha256"]), dest))
        out = WORK / "multi_out.bin"
        digest = reassemble(parts, out, man["sha256"])
        out.unlink()
        for _, p in parts:
            p.unlink()
        return {"volumes": len(parts), "sha256_equal": digest == mu["sha256"]}

    rep.run("multi_volume_download_reassemble", multi)
    rep.steps["mem_phase_b"] = {"ok": True, **memory_mib()}
    save("phase_b", {"steps": rep.steps})
    td.close()
    sys.exit(0 if all(v.get("ok") for v in rep.steps.values()) else 1)


def cmd_bench() -> None:
    td, _ = open_td()
    chat = test_chat_id(td)
    src = WORK / "bench_100mib.bin"
    with src.open("wb") as f:
        for _ in range(BENCH_SIZE >> 20):
            f.write(secrets.token_bytes(1 << 20))
    digest = sha256_file(src)
    base = memory_mib()
    r = upload_doc(td, chat, src, build_caption(uuid.uuid4().hex, 0, 1, digest))
    mem = memory_mib()
    src.unlink()  # o download não pode vir do arquivo original
    res = {
        "size_bytes": BENCH_SIZE,
        "upload": {
            "secs": r["elapsed_s"],
            "MiB_s": round(BENCH_SIZE / (1 << 20) / r["elapsed_s"], 2),
            "progress": r["progress"],
            "ids": {"pending": r["pending_id"], "final": r["final_id"]},
        },
        "memory_baseline": base,
        "memory_after_upload": mem,
        "sha256": digest,
    }
    save("bench_upload", {**res, "message_id": r["final_id"], "chat_id": chat})
    td.close()
    out = subprocess.run([sys.executable, "-m", "vaultgram.poc.validate", "bench-dl"], check=False)
    dl = load("bench_download") if out.returncode == 0 else {}
    res["download"] = dl
    path = save("bench", res)
    print(json.dumps(res, indent=2))
    print(f"resultados: {path}")
    sys.exit(out.returncode)


def cmd_bench_dl() -> None:
    up = load("bench_upload")
    td, _ = open_td()
    dest = WORK / "bench_dl.bin"
    r = download_msg(td, up["chat_id"], up["message_id"], dest)
    ok = sha256_file(dest) == up["sha256"]
    dest.unlink(missing_ok=True)
    save(
        "bench_download",
        {
            "secs": r["elapsed_s"],
            "MiB_s": round(BENCH_SIZE / (1 << 20) / r["elapsed_s"], 2),
            "sha256_equal": ok,
            "from_tdlib_cache_dir": r["from_tdlib_cache_dir"],
            "progress": r["progress"],
            "memory": memory_mib(),
        },
    )
    td.close()
    sys.exit(0 if ok else 1)


COMMANDS = {
    "setup": cmd_setup,
    "login": cmd_login,
    "logout": cmd_logout,
    "create-channel": cmd_create_channel,
    "validate": cmd_validate,
    "phase-b": cmd_phase_b,
    "bench": cmd_bench,
    "bench-dl": cmd_bench_dl,
}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        sys.exit(f"Uso: python -m vaultgram.poc.validate {{{'|'.join(COMMANDS)}}}")
    COMMANDS[sys.argv[1]]()

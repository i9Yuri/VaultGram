import hashlib
import json

import pytest

from test_core_storage import MemoryTransport, vault, write_source
from vaultgram.core.contracts import (
    Config,
    MessageRef,
    RemoteDocument,
    TelegramDocument,
    TelegramPage,
    TelegramSource,
    VaultError,
)
from vaultgram.core.service import VaultService

SOURCE = -1004455


class ImportTransport(MemoryTransport):
    def __init__(self):
        super().__init__()
        self.origin = {}
        self.copies = []
        self.payload_reads = []
        self.uploads = []
        self.lose_copy = False
        self.hide_copies = False

    def add(self, name, data, *, caption="", message_id=None):
        mid = message_id or max(self.origin, default=0) + 1
        document = TelegramDocument(
            MessageRef(SOURCE, mid, f"uid-{mid}"), name, len(data), 123, "text/plain", caption
        )
        self.origin[mid] = document, data
        return document

    def send(self, path, caption, progress):
        self.uploads.append(path.name)
        return super().send(path, caption, progress)

    def resolve_import_source(self, address):
        assert address == str(SOURCE)
        return TelegramSource(SOURCE, "Origem")

    def import_documents(self, chat_id, query, cursor):
        assert (chat_id, cursor) == (SOURCE, 0)
        return TelegramPage(tuple(doc for doc, _ in self.origin.values() if query in doc.name))

    def download(self, ref, caption, dest, progress):
        self.payload_reads.append(ref)
        return super().download(ref, caption, dest, progress)

    def read_import_manifest(self, expected, dest):
        document, data = self.origin[expected.ref.message_id]
        assert document == expected
        dest.write_bytes(data)

    def copy_document(self, ref, source_caption, size, caption, control):
        document, data = self.origin[ref.message_id]
        assert (document.ref, document.caption, document.size) == (ref, source_caption, size)
        control.before_publish()
        with self.lock:
            mid = max(self.data, default=0) + 1
            copy = RemoteDocument(MessageRef(self.chat_id, mid, ref.unique_id), caption, size)
            self.data[mid] = copy, data
            self.copies.append(copy)
        if self.lose_copy:
            raise VaultError("network", "Resposta perdida.")
        return copy

    def find(self, caption):
        if self.hide_copies and '"t":"copy"' in caption:
            return None
        return super().find(caption)


def test_batch_copies_remotely_and_download_records_then_verifies_hash(tmp_path):
    transport = ImportTransport()
    data = b"plain text larger than configured volume"
    first = transport.add("a.001", data)
    second = transport.add("a.002", b"other")
    before = transport.origin.copy()
    with vault(tmp_path / "db", transport) as service:
        folder = service.mkdir("Destino")
        assert service.resolve_import_source(str(SOURCE)).chat_id == SOURCE
        assert service.import_documents(SOURCE, ".001").documents == (first,)
        ids = service.enqueue_telegram_import(SOURCE, [first, second, first], folder, confirm=True)
        assert len(ids) == 2
        service.run_ready()
        assert all(service.transfer(tid).state == "done" for tid in ids)
        assert transport.origin == before
        assert len(transport.copies) == 2 and not transport.payload_reads
        assert all(name.endswith(".json") for name in transport.uploads)
        nodes = service.list(folder)
        assert [node.name for node in nodes] == ["a.001", "a.002"]
        node = nodes[0]
        assert (node.size, node.mime, node.telegram_message_at) == (len(data), "text/plain", 123)
        assert node.source_created_at is None and node.source_modified_at is None
        assert (node.integrity, node.sha256) == ("unknown", None)
        transport.origin.clear()
        down = service.enqueue_download(node.id, tmp_path / "download")
        service.run_ready()
        assert service.transfer(down).state == "done"
        assert (tmp_path / "download").read_bytes() == data
        assert service.get(node.id).integrity == "recorded"
        assert service.get(node.id).sha256 == hashlib.sha256(data).hexdigest()
        assert service.file_facts(node.id) == (1, False)
        service.enqueue_download(node.id, tmp_path / "another")
        service.run_ready()
        assert service.file_facts(node.id) == (1, True)
        inventory = service.plan_orphans()
        assert not inventory.issues
        assert {item.ref for item in inventory.used.volumes} == {
            doc.ref for doc in transport.copies
        }
        copied = next(
            copy for copy in transport.copies if copy.ref.unique_id == first.ref.unique_id
        )
        transport.data[copied.ref.message_id] = copied, b"x" * len(data)
        bad = service.enqueue_download(node.id, tmp_path / "corrupt")
        service.run_ready()
        assert service.transfer(bad).error == "integrity"
        assert not (tmp_path / "corrupt").exists()
    with vault(tmp_path / "recovered", transport) as restored:
        restored.recover()
        assert restored.get(node.id).integrity == "recorded"
        assert restored.enqueue_telegram_import(SOURCE, [first], folder, confirm=True) == []


def test_copy_response_uncertain_after_restart_never_resends(tmp_path):
    transport = ImportTransport()
    entry = transport.add("abc", b"abc")
    transport.lose_copy = transport.hide_copies = True
    db = tmp_path / "db"
    with vault(db, transport) as service:
        [tid] = service.enqueue_telegram_import(SOURCE, [entry], confirm=True)
        service.run_ready()
        assert service.transfer(tid).error == "send_unconfirmed"
    with vault(db, transport) as service:
        assert service.enqueue_telegram_import(SOURCE, [entry], confirm=True) == [tid]
        service.resume(tid)
        service.run_ready()
        assert service.transfer(tid).error == "send_unconfirmed"
        assert len(transport.copies) == 1
        transport.hide_copies = False
        transport.origin.clear()
        service.resume(tid)
        service.run_ready()
        assert service.transfer(tid).state == "done"
        assert len(transport.copies) == 1


def test_explicit_source_confirmation_and_profile_binding(tmp_path):
    transport = ImportTransport()
    item = transport.add("abc", b"abc")
    db = tmp_path / "db"
    with vault(db, transport) as service:
        with pytest.raises(VaultError, match="confirmação"):
            service.enqueue_telegram_import(SOURCE, [item])
        with pytest.raises(VaultError):
            service.enqueue_telegram_import(SOURCE + 1, [item], confirm=True)
        service.enqueue_telegram_import(SOURCE, [item], confirm=True)
    with pytest.raises(VaultError, match="outro armazenamento"):
        VaultService(db, transport, Config(transport.chat_id, "outro"))
    assert not transport.copies


def test_import_queues_and_copy_receipts_stay_inside_the_selected_profile(tmp_path):
    test, production = ImportTransport(), ImportTransport()
    test.environment = "test"
    production.chat_id = -100888
    production.environment = "production"
    prod_config = Config(production.chat_id, "production", "production")
    production.storage_identity = prod_config.identity
    item = test.add("arquivo.txt", b"original")
    assert production.add("arquivo.txt", b"original") == item
    with (
        VaultService(tmp_path / "test.db", test, Config(test.chat_id, "test", "test")) as tester,
        VaultService(tmp_path / "production.db", production, prod_config) as prod,
    ):
        [tid] = tester.enqueue_telegram_import(SOURCE, [item], confirm=True)
        assert prod.progress().transfers == ()
        tester.run_ready()
        assert tester.transfer(tid).state == "done"
        assert not production.copies
        [pid] = prod.enqueue_telegram_import(SOURCE, [item], confirm=True)
        prod.run_ready()
        assert prod.transfer(pid).state == "done"
        assert len(test.copies) == len(production.copies) == 1
        assert test.copies[0].ref.chat_id == test.chat_id
        assert production.copies[0].ref.chat_id == production.chat_id


def test_invalid_manifest_does_not_copy_any_source_message(tmp_path):
    transport = ImportTransport()
    caption = "VG1 " + json.dumps(
        {"v": 1, "t": "manifest", "ns": "teste", "u": "b" * 32, "h": "a" * 64}
    )
    entry = transport.add("manifesto.json", b'{"v":1}', caption=caption)
    with vault(tmp_path / "db", transport) as service:
        [tid] = service.enqueue_telegram_import(SOURCE, [entry], confirm=True)
        service.run_ready()
        assert service.transfer(tid).error == "integrity"
        assert not service.list()
        assert not transport.copies


def test_reuses_protocol_manifest_and_keeps_regular_upload_integrity(tmp_path):
    transport = ImportTransport()
    original_store = MemoryTransport()
    original_store.chat_id = SOURCE
    with vault(tmp_path / "original", original_store) as service:
        source = write_source(tmp_path)
        upload = service.enqueue_upload(source)
        service.run_ready()
        node = service.get(service.transfer(upload).node_id)
        assert node.integrity == "known"
        assert node.sha256 == hashlib.sha256(source.read_bytes()).hexdigest()
    original = list(original_store.data.values())
    for doc, data in original:
        if doc in original_store.volumes() or '"t":"manifest"' in doc.caption:
            entry = TelegramDocument(
                MessageRef(SOURCE, doc.ref.message_id, doc.ref.unique_id),
                "manifesto.json",
                len(data),
                123,
                "application/json",
                doc.caption,
            )
            transport.origin[doc.ref.message_id] = entry, data
            if '"t":"manifest"' in doc.caption:
                manifest_entry = entry
                content = json.loads(data)
    with vault(tmp_path / "db", transport) as service:
        service.recover()
        folder = service.mkdir("Importados")
        volume = next(
            document for document, _ in transport.origin.values() if document != manifest_entry
        )
        with pytest.raises(VaultError):
            service.enqueue_telegram_import(SOURCE, [volume], folder, confirm=True)
        [job] = service.enqueue_telegram_import(SOURCE, [manifest_entry], folder, confirm=True)
        service.run_ready()
        assert service.transfer(job).state == "done"
        [restored] = service.list(folder)
        assert (restored.name, restored.sha256, restored.integrity) == (
            content["name"],
            node.sha256,
            "known",
        )
        assert len(transport.copies) == len(content["volumes"])
        assert not any(ref.chat_id == SOURCE for ref in transport.payload_reads)
        transport.origin.clear()
        down = service.enqueue_download(restored.id, tmp_path / "result")
        service.run_ready()
        assert service.transfer(down).state == "done"
        assert (tmp_path / "result").read_bytes() == source.read_bytes()

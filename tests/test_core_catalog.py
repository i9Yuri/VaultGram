import sqlite3

import pytest

from vaultgram.core.catalog import Catalog
from vaultgram.core.contracts import Change, VaultError


def test_hierarchy_batch_search_and_trash(tmp_path):
    with Catalog(tmp_path / "vault.db") as catalog:
        home = catalog.mkdir("Projetos")
        child = catalog.mkdir("Orçamento", home)
        second = catalog.mkdir("Arquivo")
        with pytest.raises(VaultError, match="conflito"):
            catalog.change([Change(child, "rename", "Cópia"), Change(second, "rename", "PROJETOS")])
        assert catalog.get(child).name == "Orçamento"
        assert [node.id for node in catalog.search("orça")] == [child]
        with pytest.raises(VaultError, match="ciclo"):
            catalog.change([Change(home, "move", child)])
        catalog.change([Change(child, "favorite", True), Change(child, "open")])
        assert [node.id for node in catalog.favorites()] == [child]
        assert [node.id for node in catalog.recents()] == [child]
        catalog.change([Change(home, "trash")])
        assert not catalog.search("orça")
        assert not catalog.favorites()
        assert not catalog.recents()
        assert [node.id for node in catalog.trash()] == [home]
        with pytest.raises(VaultError, match="confirmação"):
            catalog.purge(home)
        catalog.change([Change(home, "restore"), Change(child, "move", second)])
        assert catalog.list(second)[0].id == child
        catalog.change([Change(home, "trash")])
        catalog.purge(home, confirm=True)
        with pytest.raises(VaultError) as error:
            catalog.get(home)
        assert error.value.code == "not_found"


def test_migration_reopen_foreign_key_and_exclusive_writer(tmp_path):
    database = tmp_path / "vault.db"
    sqlite3.connect(database).close()
    with Catalog(database) as catalog:
        node_id = catalog.mkdir("Persistente")
        with pytest.raises(VaultError, match="em uso"):
            Catalog(database)
        with pytest.raises(sqlite3.IntegrityError), catalog.transaction() as db:
            db.execute("UPDATE node SET parent_id='bad' WHERE id=?", (node_id,))
    with Catalog(database) as catalog:
        assert catalog.get(node_id).parent_id is None
        with catalog.transaction() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] >= 2
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

import json
import os
import stat

import pytest

from fake_tdjson import FakeTdjson
from vaultgram.poc.policy import Forbidden, Policy
from vaultgram.poc.tdlib_poc import Td, harden_permissions, logout

CHAT = -1001


def p(**kw):
    return Policy(allowed_chats={CHAT}, **kw)


# ---- política de transporte
@pytest.mark.parametrize(
    "req",
    [
        {"@type": "sendMessage", "chat_id": CHAT},
        {"@type": "getChatHistory", "chat_id": CHAT, "limit": 5},
        {"@type": "searchChatMessages", "chat_id": CHAT, "query": "x"},
        {"@type": "getMessage", "chat_id": CHAT, "message_id": 1},
        {"@type": "getChat", "chat_id": CHAT},
        {"@type": "getOption", "name": "version"},
        {"@type": "setAuthenticationPhoneNumber", "phone_number": "x"},
    ],
)
def test_allowed(req):
    p().check(req)


@pytest.mark.parametrize(
    "req",
    [
        {"@type": "sendMessage", "chat_id": 777},
        {"@type": "getChatHistory", "chat_id": 777},
        {"@type": "getMessage", "chat_id": 777, "message_id": 1},
        {"@type": "getChats", "limit": 30},
        {"@type": "loadChats", "limit": 30},
        {"@type": "createPrivateChat", "user_id": 1},
        {"@type": "deleteMessages", "chat_id": CHAT, "message_ids": [1]},
        {"@type": "editMessageText", "chat_id": CHAT, "message_id": 1},
        {"@type": "forwardMessages", "chat_id": CHAT, "from_chat_id": 777, "message_ids": [1]},
        {"@type": "deleteChatHistory", "chat_id": CHAT},
        {"@type": "leaveChat", "chat_id": CHAT},
        {"@type": "getChatsToPostStories"},
        {"@type": "logOut"},
        {"@type": "destroy"},
        {"@type": "createNewSupergroupChat", "title": "x"},
    ],
)
def test_forbidden_by_default(req):
    with pytest.raises(Forbidden):
        p().check(req)


def test_nested_chat_id_is_checked():
    req = {"@type": "sendMessage", "chat_id": CHAT, "reply_to": {"chat_id": 777, "message_id": 1}}
    with pytest.raises(Forbidden):
        p().check(req)


def test_explicit_flags_unlock_only_their_operation():
    p(allow_logout=True).check({"@type": "logOut"})
    p(allow_create_channel=True).check({"@type": "createNewSupergroupChat", "title": "x"})
    with pytest.raises(Forbidden):
        p(allow_logout=True).check({"@type": "deleteMessages", "chat_id": CHAT})


def test_files_only_after_obtained_from_allowed_chat():
    pol = p()
    with pytest.raises(Forbidden):
        pol.check({"@type": "downloadFile", "file_id": 5})
    pol.harvest(
        {"@type": "message", "content": {"document": {"document": {"@type": "file", "id": 5}}}}
    )
    pol.check({"@type": "downloadFile", "file_id": 5})
    with pytest.raises(Forbidden):
        pol.check({"@type": "downloadFile", "file_id": 6})


def test_td_blocks_before_reaching_tdlib():
    fake = FakeTdjson()
    td = Td(backend=fake, policy=p())
    n = len(fake.sent)
    with pytest.raises(Forbidden):
        td._send({"@type": "getChatHistory", "chat_id": 777})
    assert len(fake.sent) == n


def test_unrelated_updates_are_not_retained_in_memory():
    fake = FakeTdjson()
    td = Td(backend=fake, policy=p())
    secret = "conteudo-privado-de-outro-chat"
    fake.q.append(
        {"@type": "updateNewMessage", "message": {"chat_id": 9, "content": {"text": secret}}}
    )
    fake.q.append({"@type": "updateChatLastMessage", "chat_id": 9, "title": secret})
    td.call({"@type": "getOption", "name": "version"})
    assert secret not in json.dumps(td.updates)


# ---- logout e permissões
def test_logout_requires_flag_and_reaches_closed():
    fake = FakeTdjson()
    with pytest.raises(Forbidden):
        logout(Td(backend=fake, policy=p()))
    assert logout(Td(backend=FakeTdjson(), policy=p(allow_logout=True)), timeout=2) is True


def test_umask_is_restrictive_after_td_creation():
    old = os.umask(0o022)
    try:
        Td(backend=FakeTdjson(), policy=p())
        assert os.umask(0o022) == 0o077
    finally:
        os.umask(old)


def test_harden_permissions_fixes_loose_modes(tmp_path):
    d = tmp_path / "data"
    (d / "sub").mkdir(parents=True)
    f = d / "sub" / "db.sqlite"
    f.write_text("x")
    d.chmod(0o755)
    (d / "sub").chmod(0o755)
    f.chmod(0o644)
    harden_permissions([d])
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert stat.S_IMODE((d / "sub").stat().st_mode) == 0o700
    assert stat.S_IMODE(f.stat().st_mode) == 0o600

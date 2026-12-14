import getpass

import pytest

from fake_tdjson import FakeTdjson
from vaultgram.poc import tdlib_poc
from vaultgram.poc.tdlib_poc import AuthError, Td, authenticate

PHONE, CODE, PASSWORD = "+5511999990000", "13579", "senha-2fa-secreta"


@pytest.fixture
def typed(monkeypatch, tmp_path):
    answers = {"input": [PHONE], "getpass": [CODE, PASSWORD, "13579"]}
    monkeypatch.setattr("builtins.input", lambda _="": answers["input"].pop(0))
    monkeypatch.setattr(getpass, "getpass", lambda _="": answers["getpass"].pop(0))
    monkeypatch.setattr(tdlib_poc, "DATA_DIR", tmp_path)
    monkeypatch.setattr(tdlib_poc, "CONFIG_DIR", tmp_path / "cfg")
    return answers


def test_client_kickstarts_tdlib_which_is_silent_until_first_request():
    fake = FakeTdjson()
    Td(backend=fake)
    assert fake.sent and fake.sent[0]["@type"] == "getOption"


def test_authenticate_reaches_ready_through_all_prompts(typed, capsys):
    fake = FakeTdjson()
    prompts = authenticate(Td(backend=fake), 123, "hash-secreto", state_timeout=2)
    assert prompts == 3
    kinds = [r["@type"] for r in fake.sent]
    assert kinds[:2] == ["getOption", "setTdlibParameters"]
    assert kinds[-1] == "checkAuthenticationPassword"
    out = capsys.readouterr()
    for secret in (PHONE, CODE, PASSWORD, "hash-secreto"):
        assert secret not in out.out + out.err
    assert "authorizationStateWaitPhoneNumber" in out.out  # progresso visível


def test_wrong_code_is_reported_and_reprompted(typed, capsys):
    fake = FakeTdjson(code_errors=1)
    typed["getpass"][:] = ["00000", CODE, PASSWORD]
    prompts = authenticate(Td(backend=fake), 123, "h", state_timeout=2)
    assert prompts == 4  # telefone, código errado, código certo, senha
    assert sum(r["@type"] == "checkAuthenticationCode" for r in fake.sent) == 2
    assert "PHONE_CODE_INVALID" in capsys.readouterr().out


def test_fatal_error_is_raised_not_swallowed(typed):
    fake = FakeTdjson(phone_error="400 API_ID_INVALID")
    with pytest.raises(AuthError, match="API_ID_INVALID"):
        authenticate(Td(backend=fake), 123, "h", state_timeout=2)


def test_timeout_names_last_state_instead_of_hanging(typed):
    fake = FakeTdjson(stall_after_params=True)
    with pytest.raises(AuthError, match="authorizationStateWaitTdlibParameters"):
        authenticate(Td(backend=fake), 123, "h", state_timeout=0.3)

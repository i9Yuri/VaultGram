import json
from contextlib import contextmanager

import pytest

from fake_tdjson import FakeTdjson, _auth
from test_desktop import app as desktop_app
from test_desktop import until
from test_provisioning import BASE, Gateway
from vaultgram.core.contracts import VaultError
from vaultgram.core.provisioning import ProductionSetup
from vaultgram.core.storage import validate_credentials
from vaultgram.poc.tdlib_poc import Td, authenticate
from vaultgram.ui.first_run import FirstRun
from vaultgram.ui.storage import DesktopStorage, startup_profile

app = desktop_app
HASH = "de" * 16


class SetupBackend(DesktopStorage):
    def __init__(self, root, gateway=None):
        super().__init__(root / "config", root / "data", root / "test.db")
        self.gateway = gateway or Gateway()
        self.authenticated = False

    @contextmanager
    def setup(self, prompt, report, *, interact=None, check=None):
        if not self.authenticated:
            for kind, value in (
                ("phone", "+5583999990000"),
                ("code", "12345"),
                ("password", "senha"),
            ):
                assert interact(kind, "Instruções de teste.") == value
            self.authenticated = True
        with ProductionSetup(self.config_root, self.data_root, self.gateway) as setup:
            for name in ("tdlib_db", "tdlib_files"):
                (self.data_root / "production" / name).mkdir(exist_ok=True)
            yield setup


@pytest.mark.parametrize(
    ("api_id", "api_hash"), [("0", HASH), ("2147483648", HASH), ("１２", HASH), ("42", "xyz")]
)
def test_reject_invalid_credentials(api_id, api_hash):
    with pytest.raises(VaultError):
        validate_credentials(api_id, api_hash)


def test_first_run_and_legacy_selection(tmp_path):
    storage = SetupBackend(tmp_path)
    assert startup_profile(storage, "") is None
    storage.config_root.mkdir()
    (storage.config_root / "test_chat.json").write_text(json.dumps({"chat_id": BASE - 17}))
    assert startup_profile(storage, "") == "test"
    with ProductionSetup(storage.config_root, storage.data_root, storage.gateway) as setup:
        assert setup.create("files", "VaultGram", confirm=True).state == "ready"
    assert startup_profile(storage, "") == "production"
    assert startup_profile(storage, "test") == "test"
    assert startup_profile(storage, "production", pending=True) is None


def test_credentials_are_private_and_isolated(tmp_path):
    storage = SetupBackend(tmp_path)
    storage.config_root.mkdir()
    legacy = storage.config_root / "credentials.json"
    legacy.write_text("teste")
    storage.save_setup_credentials(*validate_credentials(" 42 ", HASH))
    credentials = storage.config_root / "production/credentials.json"
    assert credentials.stat().st_mode & 0o777 == 0o600
    assert json.loads(credentials.read_text()) == {"api_id": 42, "api_hash": HASH}
    assert legacy.read_text() == "teste"


def test_graphical_auth_retries_without_report_of_secrets(tmp_path):
    fake = FakeTdjson(code_errors=1)
    prompts, reports = [], []
    answers = iter(["+5583999990000", "11111", "22222", "senha"])

    def interact(kind, message):
        prompts.append((kind, message))
        return next(answers)

    assert (
        authenticate(
            Td(backend=fake),
            42,
            HASH,
            config_dir=tmp_path,
            data_dir=tmp_path,
            interact=interact,
            report=reports.append,
        )
        == 4
    )
    assert [kind for kind, _ in prompts] == ["phone", "code", "code", "password"]
    assert "inválido" in prompts[2][1]
    assert all(value not in str(reports) for value in ("5583999990000", "11111", "senha", HASH))


def test_graphical_auth_reuses_ready_without_prompt(tmp_path):
    fake = FakeTdjson(stall_after_params=True)
    fake.q.extend([_auth("authorizationStateReady")])

    def unexpected(*_):
        pytest.fail("Uma sessão pronta não deve pedir entradas.")

    assert (
        authenticate(
            Td(backend=fake),
            42,
            HASH,
            config_dir=tmp_path,
            interact=unexpected,
            report=lambda _: None,
        )
        == 0
    )


def enter(wizard, app):
    wizard.next_button.click()
    wizard.api_id.setText("42")
    wizard.api_hash.setText(HASH)
    wizard.next_button.click()
    for kind, value in (("phone", "+5583999990000"), ("code", "12345"), ("password", "senha")):
        until(app, lambda kind=kind: wizard.auth_kind == kind)
        wizard.auth_input.setText(value)
        wizard.next_button.click()
    until(app, lambda: wizard.step == "storage")


def test_wizard_create_and_finish(app, tmp_path):
    storage = SetupBackend(tmp_path)
    wizard = FirstRun(storage)
    completed = []
    wizard.completed.connect(lambda: completed.append(True))
    wizard.show()
    try:
        enter(wizard, app)
        wizard.create_button.click()
        wizard.next_button.click()
        until(app, lambda: wizard.step == "verify" and wizard.next_button.text() == "Continuar")
        wizard.next_button.click()
        assert wizard.step == "done"
        wizard.next_button.click()
        assert completed
        assert storage.status().state == "ready"
        assert storage.gateway.creations == 1
    finally:
        wizard.close()


def test_cancel_during_prompt_then_resume(app, tmp_path):
    storage = SetupBackend(tmp_path)
    wizard = FirstRun(storage)
    wizard.show()
    wizard.next_button.click()
    wizard.api_id.setText("42")
    wizard.api_hash.setText(HASH)
    wizard.next_button.click()
    until(app, lambda: wizard.auth_kind == "phone")
    wizard.close()
    until(app, lambda: not wizard.isVisible())
    wizard = FirstRun(storage)
    wizard.show()
    try:
        wizard.next_button.click()
        until(app, lambda: wizard.auth_kind == "phone")
    finally:
        wizard.close()
        until(app, lambda: not wizard.isVisible())


class EmailAuth(FakeTdjson):
    def td_send(self, cid, raw):
        req = json.loads(raw)
        kind, extra = req["@type"], req["@extra"]
        if kind == "setAuthenticationPhoneNumber":
            self.sent.append(req)
            self._ok(extra)
            self.q.append(_auth("authorizationStateWaitEmailAddress"))
        elif kind == "setAuthenticationEmailAddress":
            self.sent.append(req)
            self._ok(extra)
            self.q.append(_auth("authorizationStateWaitEmailCode"))
        elif kind == "checkAuthenticationEmailCode":
            self.sent.append(req)
            self._ok(extra)
            event = _auth("authorizationStateWaitCode")
            event["authorization_state"]["code_info"] = {
                "type": {"@type": "authenticationCodeTypeTelegramMessage"}
            }
            self.q.append(event)
        else:
            super().td_send(cid, raw)


def test_tdlib_email_challenge_and_telegram_delivery(tmp_path):
    fake = EmailAuth()
    values = {
        "phone": "+5583999990000",
        "email": "exemplo@example.org",
        "email_code": "12",
        "code": "34",
        "password": "  senha  ",
    }
    collected = []

    def interact(kind, hint):
        collected.append((kind, hint))
        return values[kind]

    assert (
        authenticate(
            Td(backend=fake),
            42,
            HASH,
            config_dir=tmp_path,
            interact=interact,
            report=lambda _: None,
        )
        == 5
    )
    assert [kind for kind, _ in collected] == list(values)
    assert "conversa de serviço" in collected[3][1]
    request = next(r for r in fake.sent if r["@type"] == "checkAuthenticationEmailCode")
    assert request["code"] == {"@type": "emailAddressAuthenticationCode", "code": "12"}
    assert fake.sent[-1]["password"] == "  senha  "


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("authorizationStateWaitRegistration", "cadastrado"),
        ("authorizationStateWaitPremiumPurchase", "compra"),
        ("authorizationStateWaitOtherDeviceConfirmation", "QR"),
        ("authorizationStateClosing", "fechada"),
        ("authorizationStateUnknownFuture", "indisponível"),
    ],
)
def test_additional_auth_states_explain_the_blocker(state, expected, tmp_path):
    fake = FakeTdjson()
    fake.q.append(_auth(state))
    with pytest.raises(VaultError, match=expected):
        authenticate(
            Td(backend=fake),
            42,
            HASH,
            config_dir=tmp_path,
            report=lambda _: None,
            interact=lambda *_: pytest.fail("A etapa não deve solicitar dado."),
        )


def test_wizard_recovery_requires_explicit_selection_and_preserves_origin(app, tmp_path):
    origin = SetupBackend(tmp_path / "origin")
    with ProductionSetup(origin.config_root, origin.data_root, origin.gateway) as setup:
        state = setup.create("arquivos", "Meu canal", confirm=True)
    previous = (origin.data_root / "production/vault.db").read_bytes()
    recovered = SetupBackend(tmp_path / "recovered", origin.gateway)
    wizard = FirstRun(recovered)
    wizard.show()
    try:
        enter(wizard, app)
        wizard.recover_button.click()
        wizard.channel.setText("https://t.me/c/1/123")
        wizard.next_button.click()
        until(app, lambda: wizard.candidates.count() == 2)
        assert not wizard.next_button.isEnabled()
        assert recovered.status() is None
        wizard.candidates.setCurrentIndex(1)
        wizard.next_button.click()
        until(app, lambda: wizard.next_button.text() == "Continuar")
        assert recovered.status().identity == state.identity
        assert recovered.status().mode == "recover"
        assert (origin.data_root / "production/vault.db").read_bytes() == previous
        assert origin.gateway.creations == 1
    finally:
        wizard.close()


def test_interrupted_creation_wizard_resumes_without_duplicate(app, tmp_path):
    storage = SetupBackend(tmp_path)
    storage.gateway.fail_create = VaultError("network", "Resposta perdida.")
    wizard = FirstRun(storage)
    wizard.show()
    try:
        enter(wizard, app)
        wizard.create_button.click()
        wizard.next_button.click()
        until(app, lambda: wizard.marker.isVisible())
        assert "Resposta perdida" in wizard.feedback.text()
    finally:
        wizard.close()
    storage.gateway.fail_create = None
    wizard = FirstRun(storage)
    wizard.show()
    try:
        wizard.next_button.click()
        until(app, lambda: wizard.marker.isVisible())
        assert wizard.auth_kind is None
        assert storage.gateway.creations == 1
        wizard.channel.setText("https://t.me/c/1/123")
        wizard.next_button.click()
        until(app, lambda: wizard.next_button.text() == "Continuar")
        assert storage.status().state == "ready"
        assert storage.gateway.creations == 1
    finally:
        wizard.close()


def test_missing_tdlib_has_graphical_retry(app, tmp_path, monkeypatch):
    from vaultgram.transport import tdlib

    storage = DesktopStorage(tmp_path / "config", tmp_path / "data", tmp_path / "test.db")
    storage.save_setup_credentials(42, HASH)

    def unavailable(**_):
        raise OSError("internal library failure")

    monkeypatch.setattr(tdlib, "Td", unavailable)
    wizard = FirstRun(storage)
    wizard.show()
    try:
        wizard.next_button.click()
        until(app, lambda: "ausente ou incompatível" in wizard.feedback.text())
        assert wizard.next_button.isEnabled()
        assert wizard.back_button.isEnabled()
        assert not (storage.data_root / "production/vault.db").exists()
    finally:
        wizard.close()


def test_verification_refuses_corrupt_catalog_without_overwriting(tmp_path):
    storage = SetupBackend(tmp_path)
    storage.authenticated = True
    with storage.setup(None, None) as setup:
        assert setup.create("vaultgram", "VaultGram", confirm=True).state == "ready"
        catalog = storage.data_root / "production/vault.db"
        corrupt = b"SQLite invalido"
        catalog.write_bytes(corrupt)
        with pytest.raises(VaultError, match="catálogo local"):
            setup.verify(lambda _: None)
        assert catalog.read_bytes() == corrupt


def test_expired_code_allows_requesting_new_code_without_restarting(tmp_path):
    class ExpiringCode(FakeTdjson):
        def td_send(self, cid, raw):
            req = json.loads(raw)
            if req["@type"] == "checkAuthenticationCode" and self.code_errors:
                self.code_errors -= 1
                self._err(req["@extra"], "400 PHONE_CODE_EXPIRED")
            else:
                super().td_send(cid, raw)

    fake = ExpiringCode(code_errors=1)
    collected = []

    def interact(kind, hint):
        collected.append((kind, hint))
        return {"phone": "+5583999990000", "code": "12345", "password": "senha"}[kind]

    assert (
        authenticate(
            Td(backend=fake),
            42,
            HASH,
            interact=interact,
            config_dir=tmp_path,
            report=lambda _: None,
        )
        == 5
    )
    assert [kind for kind, _ in collected] == ["phone", "code", "phone", "code", "password"]
    assert "expirou" in collected[2][1]

"""Assistente desktop de primeira execução, isolado no perfil de produção."""

import re
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue
from threading import Event

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QLineEdit,
    QProgressBar,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from vaultgram.core.contracts import VaultError
from vaultgram.core.storage import TDLIB_CHANNEL_ID_BASE, validate_credentials

from .integration import open_url
from .storage_panel import SETUP_PHASES
from .theme import apply_theme
from .widgets import button, label, row

STEPS = {
    "welcome": "Boas-vindas",
    "credentials": "Credenciais da API",
    "auth": "Conta do Telegram",
    "storage": "Armazenamento",
    "verify": "Verificação",
    "done": "Conclusão",
}
AUTH_LABELS = {
    "phone": "Telefone",
    "code": "Código do Telegram",
    "password": "Senha de duas etapas",
    "email": "Endereço de e-mail",
    "email_code": "Código do e-mail",
}
CHECKS = {
    "tdlib": "Biblioteca do Telegram disponível",
    "session": "Sessão autenticada",
    "directories": "Pastas locais acessíveis",
    "catalog": "Catálogo local consistente",
    "channel": "Acesso ao canal privado",
    "identity": "Identidade do armazenamento confirmada",
}
CHANNEL_HELP = (
    "No Telegram, abra o canal privado, clique em uma mensagem e escolha Copiar link da mensagem. "
    "Cole o link aqui. Você também pode usar o ID do canal, se já o conhece."
)


def channel_reference(text: str) -> tuple[int, int | None]:
    text = text.strip()
    link = re.fullmatch(
        r"https://t\.me/c/([1-9][0-9]{0,11})/([1-9][0-9]{0,9})/?(?:\?single)?", text
    )
    if link is not None:
        value = TDLIB_CHANNEL_ID_BASE - int(link[1])
    elif re.fullmatch(r"-[0-9]{13}", text):
        value = int(text)
    else:
        value = 0
    message = int(link[2]) if link else None
    if not 0 < TDLIB_CHANNEL_ID_BASE - value < 10**12 - 2**31 or (
        message is not None and message >= 2**31
    ):
        raise VaultError(
            "channel_id", "Cole um link de mensagem de um canal privado ou um ID válido."
        )
    return value, message


class FirstRun(QDialog):
    completed = Signal()
    _future = Signal(object, object)
    _prompt = Signal(str, str, object)
    _verified = Signal(str)

    def __init__(self, storage):
        super().__init__()
        self.storage = storage
        self.step = "welcome"
        self.auth_kind = None
        self._answers = None
        self._status = None
        self._storage_mode = "choose"
        self._busy = False
        self._closing = Event()
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vault-first-run")
        self._future.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        self._prompt.connect(self._ask, Qt.ConnectionType.QueuedConnection)
        self._verified.connect(self._mark_verified, Qt.ConnectionType.QueuedConnection)

        self.setWindowTitle("Configurar VaultGram")
        self.resize(750, 454)
        self.setMinimumWidth(680)
        apply_theme(self)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        body = row(spacing=0)
        root.addLayout(body, 1)

        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(210)
        navigation = QVBoxLayout(sidebar)
        navigation.setContentsMargins(22, 26, 15, 24)
        navigation.setSpacing(12)
        navigation.addWidget(label("VaultGram", "brand"))
        self._steps = {}
        for index, (step, name) in enumerate(STEPS.items(), 1):
            item = label(f"{index}. {name}", "muted")
            navigation.addWidget(item)
            self._steps[step] = item
        navigation.addStretch()
        body.addWidget(sidebar)

        content = QWidget()
        content.setObjectName("content")
        column = QVBoxLayout(content)
        column.setContentsMargins(27, 24, 27, 14)
        column.setSpacing(11)
        body.addWidget(content, 1)
        self.heading = label("", "title", wrap=True)
        column.addWidget(self.heading)
        self.pages = QStackedWidget()
        column.addWidget(self.pages, 1)
        self._pages = {}
        for step in STEPS:
            page = QWidget()
            layout = QVBoxLayout(page)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(10)
            self._pages[step] = page
            self.pages.addWidget(page)

        self._description(
            "welcome", "Organize seus arquivos em um canal privado da sua conta do Telegram."
        )
        self._description(
            "welcome",
            "O acesso aos arquivos depende do Telegram. O canal não oferece criptografia de ponta "
            "a ponta e os arquivos podem deixar de estar disponíveis. Guarde outra cópia do que "
            "for importante.",
        )
        self._layout("welcome").addStretch()

        self._description(
            "credentials",
            "Entre no site oficial com a sua conta. Abra «API development tools», "
            "preencha o formulário para criar um aplicativo Desktop e copie o API ID e o API Hash.",
        )
        website = button("Abrir my.telegram.org", self._open_site)
        self._layout("credentials").addWidget(website, alignment=Qt.AlignmentFlag.AlignLeft)
        self.api_id = QLineEdit()
        self.api_id.setMaxLength(24)
        self.api_hash = QLineEdit()
        self.api_hash.setMaxLength(80)
        self.api_hash.setEchoMode(QLineEdit.EchoMode.Password)
        self._form("credentials", ("API &ID", self.api_id), ("API &Hash", self.api_hash))
        self.show_hash = QCheckBox("Mostrar API Hash")
        self.show_hash.toggled.connect(self._toggle_hash)
        self._layout("credentials").addWidget(self.show_hash)
        self._layout("credentials").addStretch()
        for field in (self.api_id, self.api_hash):
            field.textEdited.connect(self._clear_feedback)

        self.auth_hint = self._description("auth", "")
        self.auth_input = QLineEdit()
        self.auth_input.setMaxLength(256)
        self._auth_form = self._form("auth", ("Telefone", self.auth_input))
        self.auth_label = self._auth_form.labelForField(self.auth_input)
        self._layout("auth").addStretch()

        self.storage_hint = self._description("storage", "")
        self.create_button = button("Criar meu armazenamento", lambda: self._storage_page("create"))
        self.recover_button = button(
            "Recuperar armazenamento existente", lambda: self._storage_page("recover")
        )
        self._layout("storage").addWidget(self.create_button)
        self._layout("storage").addWidget(self.recover_button)
        self.channel = QLineEdit()
        self.channel.setMaxLength(256)
        self.channel.setPlaceholderText("https://t.me/c/…")
        self.channel.textEdited.connect(self._forget_candidates)
        self._storage_form = self._form("storage", ("&Canal privado", self.channel))
        self.marker = self._description("storage", "")
        self.marker.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.candidates = QComboBox()
        self.candidates.setAccessibleName("Armazenamentos encontrados")
        self.candidates.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.candidates.setMinimumContentsLength(16)
        self.candidates.currentTextChanged.connect(self.candidates.setToolTip)
        self.candidates.currentIndexChanged.connect(self._actions)
        self._layout("storage").addWidget(self.candidates)
        self._layout("storage").addStretch()
        self._checked = set()
        self._checks = {}
        self._description("verify", "Confira o resultado das verificações do seu armazenamento.")
        for key, title in CHECKS.items():
            item = self._description("verify", f"Pendente · {title}")
            item.setObjectName("state")
            self._checks[key] = item
        self._layout("verify").addStretch()
        self._verification_ok = False
        self._description(
            "done", "Seu armazenamento privado está pronto. Abra o VaultGram para começar."
        )
        self._layout("done").addStretch()

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setAccessibleName("Operação em andamento")
        column.addWidget(self.progress)
        self.feedback = label("", "feedback", wrap=True)
        self.feedback.setAccessibleName("Estado da configuração")
        column.addWidget(self.feedback)

        footer = QWidget()
        footer.setObjectName("footer")
        actions = row()
        actions.setContentsMargins(18, 10, 18, 10)
        footer.setLayout(actions)
        self.exit_button = button("Fechar e continuar depois", self.reject)
        self.back_button = button("Voltar", self._back)
        self.next_button = button("Começar", self._next, style="primary")
        self.next_button.setDefault(True)
        actions.addWidget(self.exit_button)
        actions.addStretch()
        actions.addWidget(self.back_button)
        actions.addWidget(self.next_button)
        root.addWidget(footer)
        self._page("welcome")

    def _layout(self, step):
        return self._pages[step].layout()

    def _description(self, step, text):
        item = label(text, "muted", wrap=True)
        self._layout(step).addWidget(item)
        return item

    def _form(self, step, *fields):
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        for caption, field in fields:
            form.addRow(caption, field)
        self._layout(step).addLayout(form)
        return form

    def _toggle_hash(self, shown):
        self.api_hash.setEchoMode(
            QLineEdit.EchoMode.Normal if shown else QLineEdit.EchoMode.Password
        )

    def _open_site(self):
        if not open_url("https://my.telegram.org"):
            self._feedback("Abra https://my.telegram.org no seu navegador.", error=True)

    def _page(self, step):
        self.step = step
        self.pages.setCurrentWidget(self._pages[step])
        self.heading.setText(
            {
                "welcome": "Bem-vindo ao VaultGram",
                "auth": "Entre no Telegram",
                "storage": "Seu armazenamento",
                "verify": "Verifique a configuração",
                "done": "Tudo pronto",
            }.get(step, STEPS[step])
        )
        for key, item in self._steps.items():
            item.setObjectName("subhead" if key == step else "muted")
            item.style().unpolish(item)
            item.style().polish(item)
        self._clear_feedback()
        self._actions()
        if step == "credentials":
            self.api_id.setFocus()
        elif step in {"welcome", "done"}:
            self.next_button.setFocus()

    def _feedback(self, message, *, error=False):
        self.feedback.setText(message)
        self.feedback.setProperty("problem", error)
        self.feedback.style().unpolish(self.feedback)
        self.feedback.style().polish(self.feedback)
        self.feedback.setVisible(bool(message))

    def _clear_feedback(self):
        self._feedback("")

    @Slot()
    def _actions(self):
        waiting = self._busy and self.auth_kind is not None
        closing = self._closing.is_set()
        self.progress.setVisible(self._busy and not waiting)
        self.back_button.setVisible(
            self.step in {"credentials", "auth"}
            or (self.step == "storage" and self._storage_mode in {"create", "recover"})
        )
        self.back_button.setEnabled(not self._busy)
        self.exit_button.setEnabled(not closing)
        self.pages.setEnabled(not closing and (not self._busy or waiting))
        text = {
            "welcome": "Começar",
            "credentials": "Salvar e continuar",
            "auth": "Confirmar" if waiting else "Tentar entrar novamente",
            "storage": {
                "choose": "",
                "create": "Criar canal privado",
                "recover": "Recuperar selecionado"
                if self.candidates.count()
                else "Buscar no canal",
                "resume": "Retomar configuração",
            }[self._storage_mode],
            "verify": "Continuar" if self._verification_ok else "Verificar novamente",
            "done": "Abrir VaultGram",
        }[self.step]
        self.next_button.setText(text)
        self.next_button.setVisible(bool(text))
        has_selection = not (
            self.step == "storage"
            and self._storage_mode == "recover"
            and self.candidates.count()
            and self.candidates.currentData() is None
        )
        self.next_button.setEnabled(not closing and has_selection and (not self._busy or waiting))

    def _back(self):
        if self.step == "storage":
            self._storage_page("choose")
        elif self.step == "auth":
            self._page("credentials")
        else:
            self._page("welcome")

    def _next(self):
        if self._busy:
            if self.auth_kind is not None:
                self._send_answer()
            return
        try:
            if self.step == "welcome":
                if self.storage.has_setup_credentials():
                    self._login()
                else:
                    self._page("credentials")
            elif self.step == "credentials":
                api_id, api_hash = validate_credentials(self.api_id.text(), self.api_hash.text())
                self.storage.save_setup_credentials(api_id, api_hash)
                self.api_id.clear()
                self.api_hash.clear()
                self.show_hash.setChecked(False)
                self._login()
            elif self.step == "auth":
                self._login()
            elif self.step == "storage":
                self._submit_storage()
            elif self.step == "verify":
                if self._verification_ok:
                    self._page("done")
                else:
                    self._verify()
            elif self.step == "done":
                self.completed.emit()
                self.reject()
        except VaultError as error:
            self._feedback(str(error), error=True)
            field = {
                "api_id": self.api_id,
                "api_hash": self.api_hash,
                "channel_id": self.channel,
            }.get(error.code)
            if field is not None:
                field.setFocus()
        except OSError:
            self._feedback(
                "Não foi possível salvar as credenciais. Confira o espaço livre e as permissões da pasta pessoal.",
                error=True,
            )

    def _run(self, message, operation, completed):
        return_step = self.step
        self._busy = True
        self._feedback(message)
        self._actions()

        def work():
            self._check_cancelled()
            with self.storage.setup(
                None, lambda _: None, interact=self._request_answer, check=self._check_cancelled
            ) as setup:
                self._check_cancelled()
                return operation(setup)

        def done(value):
            self._page(return_step)
            completed(value)

        future = self._worker.submit(work)
        future.add_done_callback(lambda result: self._future.emit(done, (return_step, result)))

    @Slot(object, object)
    def _finished(self, completed, outcome):
        step, result = outcome
        self._busy = False
        if self._closing.is_set():
            self._worker.shutdown(wait=False)
            super().reject()
            return
        self.auth_kind = None
        self._answers = None
        self._auth_form.setRowVisible(self.auth_input, False)
        if (error := result.exception()) is None:
            completed(result.result())
        else:
            self._page("credentials" if getattr(error, "code", None) == "api_credentials" else step)
            self._feedback(self._error_message(error), error=True)

    @staticmethod
    def _error_message(error):
        code = getattr(error, "code", None)
        if code == "tdlib_unavailable":
            return (
                "A biblioteca do Telegram está ausente ou incompatível. Abra o assistente em uma "
                "instalação do VaultGram que inclua a TDLib e tente novamente."
            )
        if code == "flood_wait" and error.retry_after:
            return f"O Telegram limitou as tentativas. Aguarde {int(error.retry_after)} s e tente novamente."
        if isinstance(error, VaultError):
            return str(error)
        return "A operação falhou. Confira a conexão, o espaço livre e tente novamente."

    def _check_cancelled(self):
        if self._closing.is_set():
            raise VaultError("setup_cancelled", "Configuração interrompida.")

    def _request_answer(self, kind, hint):
        answers = Queue(maxsize=1)
        self._prompt.emit(kind, hint, answers)
        while True:
            self._check_cancelled()
            try:
                return answers.get(timeout=0.1)
            except Empty:
                continue

    @Slot(str, str, object)
    def _ask(self, kind, hint, answers):
        if self._closing.is_set():
            return
        self.auth_kind, self._answers = kind, answers
        self.auth_hint.setText(hint)
        self.auth_label.setText(AUTH_LABELS[kind])
        self.auth_input.setAccessibleName(AUTH_LABELS[kind])
        self.auth_input.setEchoMode(
            QLineEdit.EchoMode.Normal if kind in {"phone", "email"} else QLineEdit.EchoMode.Password
        )
        self.auth_input.clear()
        self._auth_form.setRowVisible(self.auth_input, True)
        self._page("auth")
        self.auth_input.setFocus()

    def _send_answer(self):
        kind, value = self.auth_kind, self.auth_input.text()
        if kind != "password":
            value = value.strip()
        if kind == "phone":
            value = re.sub(r"[ ()-]", "", value)
            if not re.fullmatch(r"\+[1-9][0-9]{6,14}", value):
                self._feedback("Informe o telefone com +, código do país e DDD.", error=True)
                return
        if kind == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            self._feedback("Informe um endereço de e-mail válido.", error=True)
            return
        if not value:
            self._feedback("Preencha o campo para continuar.", error=True)
            return
        answers = self._answers
        self.auth_kind = self._answers = None
        self.auth_input.clear()
        self._auth_form.setRowVisible(self.auth_input, False)
        self.auth_hint.setText("Aguardando confirmação do Telegram.")
        self._clear_feedback()
        self._actions()
        answers.put_nowait(value)

    def _login(self):
        self.auth_hint.setText("Conectando ao Telegram. Uma sessão válida será reutilizada.")
        self._auth_form.setRowVisible(self.auth_input, False)
        self._page("auth")
        self._run("Abrindo a sessão do Telegram…", lambda setup: setup.status(), self._setup_result)

    def _storage_page(self, mode):
        self._storage_mode = mode
        choose = mode == "choose"
        uncertain = mode == "resume" and self._status.state == "channel_uncertain"
        self.create_button.setVisible(choose)
        self.recover_button.setVisible(choose)
        self._forget_candidates()
        self._storage_form.setRowVisible(self.channel, mode == "recover" or uncertain)
        self.marker.setVisible(uncertain)
        if uncertain:
            self.marker.setText(
                f"Marca esperada na descrição do canal\n{self._status.channel_marker}"
            )
        if choose:
            hint = "Crie um canal privado ou recupere um catálogo já publicado pelo VaultGram."
        elif mode == "create":
            hint = (
                "O VaultGram criará um canal privado chamado VaultGram na sua conta e "
                "publicará a identificação do armazenamento."
            )
        elif mode == "recover":
            hint = CHANNEL_HELP
        else:
            hint = SETUP_PHASES.get(self._status.state, "Configuração pendente.")
            if uncertain:
                hint += (
                    f" Compare a marca abaixo com a descrição do canal. {CHANNEL_HELP} "
                    "Se o canal estiver vazio, publique uma mensagem nele para copiar o link."
                )
        self.storage_hint.setText(hint)
        self._page("storage")
        if mode == "recover" or uncertain:
            self.channel.setFocus()

    def _forget_candidates(self):
        self.candidates.clear()
        self.candidates.hide()
        self._clear_feedback()
        self._actions()

    def _submit_storage(self):
        mode = self._storage_mode
        if mode == "create":
            self._run(
                "Criando seu canal privado…",
                lambda setup: setup.create("vaultgram", "VaultGram", confirm=True),
                self._setup_result,
            )
        elif mode == "resume":
            selected, message = (
                channel_reference(self.channel.text())
                if self._status.state == "channel_uncertain"
                else (None, None)
            )
            self._run(
                "Retomando a configuração…",
                lambda setup: setup.resume(channel_id=selected, message_id=message),
                self._setup_result,
            )
        elif mode == "recover":
            if self.candidates.count():
                if (identity := self.candidates.currentData()) is not None:
                    self._run(
                        "Recuperando o catálogo selecionado…",
                        lambda setup: setup.recover(identity),
                        self._setup_result,
                    )
            else:
                selected, message = channel_reference(self.channel.text())
                self._run(
                    "Verificando o canal indicado…",
                    lambda setup: setup.discover((selected,), message_id=message),
                    self._discovered,
                )

    def _discovered(self, discovery):
        if discovery.candidates:
            self.candidates.addItem("Selecione um armazenamento")
            for candidate in discovery.candidates:
                identity = candidate.identity
                self.candidates.addItem(
                    f"{identity.namespace} · {candidate.revisions} revisões", identity
                )
            self.candidates.show()
            self.candidates.setFocus()
        else:
            self._feedback(
                discovery.issues[0].message
                if discovery.issues
                else "Nenhum catálogo VaultGram encontrado.",
                error=True,
            )
        self._actions()

    def _setup_result(self, status):
        self._status = status
        if status is None:
            self._storage_page("choose")
        elif status.state == "ready":
            self._verify()
        else:
            self._storage_page("resume")
            if status.error_message:
                self._feedback(status.error_message, error=True)

    @Slot(str)
    def _mark_verified(self, key):
        self._checked.add(key)
        self._verification_item(key, True)

    def _verification_item(self, key, confirmed):
        item = self._checks[key]
        item.setText(f"{'Confirmado' if confirmed else 'Pendente'} · {CHECKS[key]}")
        item.setProperty("connection", "ready" if confirmed else "")
        item.style().unpolish(item)
        item.style().polish(item)

    def _verify(self):
        self._checked.clear()
        for key in CHECKS:
            self._verification_item(key, False)
        self._verification_ok = False
        self._page("verify")

        def verify(setup):
            for key in ("tdlib", "session"):
                self._verified.emit(key)
            setup.verify(self._verified.emit)

        def verified(_):
            self._verification_ok = self._checked == set(CHECKS)
            self._actions()

        self._run("Verificando a instalação…", verify, verified)

    def reject(self):
        self.close()

    def closeEvent(self, event):
        self._closing.set()
        self.auth_input.clear()
        self.api_hash.clear()
        if self._busy:
            self.auth_kind = None
            self._feedback("Encerrando com segurança. Você poderá continuar depois.")
            self._actions()
            event.ignore()
        else:
            self._worker.shutdown(wait=False)
            # QDialog.closeEvent chama reject(), que aqui encaminha para close().
            super().reject()
            event.accept()

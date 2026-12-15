"""Painéis de detalhes, transferências e configuração."""

from pathlib import Path

from PySide6.QtCore import QSettings, QSize, QStandardPaths, Qt, Signal
from PySide6.QtGui import QTextOption
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QHeaderView,
    QPlainTextEdit,
    QProgressBar,
    QScrollArea,
    QSpinBox,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from .controller import ACTIVE
from .models import (
    TransferModel,
    TransferProgressDelegate,
    date_text,
    file_type,
    human_bytes,
    human_eta,
)
from .widgets import button, label, row


def downloads_path(settings: QSettings) -> str:
    default = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    return settings.value("downloads", default or str(Path.home()), type=str)


class DetailsPanel(QWidget):
    dismiss = Signal()

    def __init__(self):
        super().__init__()
        self.setObjectName("pane")
        self.setFixedWidth(268)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(15, 16, 15, 14)
        header = row(label("Detalhes", "subhead"))
        header.addStretch()
        action = button("Fechar", lambda: self.dismiss.emit())
        action.setAccessibleName("Fechar painel de detalhes")
        header.addWidget(action)
        outer.addLayout(header)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        self.stack = QVBoxLayout(content)
        self.stack.setContentsMargins(0, 8, 0, 0)
        self.stack.setSpacing(4)
        self.name = label("Selecione um arquivo ou pasta", "subhead", wrap=True)
        self.stack.addWidget(self.name)
        self.fields = {}
        for key, text in (
            ("type", "Tipo"),
            ("size", "Tamanho"),
            ("location", "Localização"),
            ("modified", "Modificado"),
            ("created", "Criado"),
            ("opened", "Último acesso"),
            ("volumes", "Volumes"),
            ("integrity", "Integridade conhecida"),
            ("sha", "SHA-256"),
        ):
            title = label(text, "muted")
            if key == "sha":
                value = QPlainTextEdit()
                value.setObjectName("checksum")
                value.setAccessibleName("SHA-256")
                value.setReadOnly(True)
                value.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere)
                value.setFixedHeight(66)
                value.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            else:
                value = label("", wrap=True)
                value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.stack.addSpacing(7)
            self.stack.addWidget(title)
            self.stack.addWidget(value)
            self.fields[key] = title, value
        self.copy = button("Copiar SHA-256", self._copy)
        self.stack.addWidget(self.copy)
        self.stack.addStretch()
        scroll.setWidget(content)
        outer.addWidget(scroll)
        self.clear()

    def clear(self, message="Selecione um arquivo ou pasta") -> None:
        self.name.setText(message)
        for title, value in self.fields.values():
            title.hide()
            value.hide()
        self.copy.hide()

    def show_node(self, node, parents, facts) -> None:
        count, downloaded = facts
        location = " / ".join(("Meu Drive", *(parent.name for parent in parents)))
        integrity = "—"
        if downloaded:
            integrity = "SHA-256 conferido em download neste dispositivo"
        elif node.sha256:
            integrity = "SHA-256 registrado no manifesto"
        self.name.setText(node.name)
        data = {
            "type": file_type(node),
            "size": human_bytes(node.size),
            "location": location,
            "modified": date_text(node.modified_at),
            "created": date_text(node.created_at),
            "opened": date_text(node.opened_at),
            "volumes": str(count) if count is not None else "—",
            "integrity": integrity,
            "sha": node.sha256,
        }
        for key, text in data.items():
            title, value = self.fields[key]
            title.setVisible(bool(text))
            value.setVisible(bool(text))
            if text:
                if key == "sha":
                    value.setPlainText(text)
                else:
                    value.setText(text)
        self.copy.setVisible(bool(node.sha256))

    def _copy(self):
        QApplication.clipboard().setText(self.fields["sha"][1].toPlainText())


class TransferPage(QWidget):
    command = Signal(str, object)

    def __init__(self):
        super().__init__()
        self.model = TransferModel(self)
        self.summary = label("Nenhuma transferência", "muted")
        self.total_bar = QProgressBar()
        self.total_bar.setTextVisible(False)
        self.total_bar.setFixedHeight(6)
        self.total_bar.hide()
        self.total_bar.setAccessibleName("Progresso agregado da fila")
        self.filter = QComboBox()
        self.filter.setAccessibleName("Filtrar transferências por estado")
        self.filter.addItems(self.model.groups)
        self.filter.currentTextChanged.connect(self._filter)
        self.pause_button = button("Pausar", lambda: self._command("pause"))
        self.resume_button = button("Retomar", lambda: self._command("resume"))
        self.cancel_button = button("Cancelar", lambda: self._command("cancel"))
        self.table = QTableView()
        self.table.setAccessibleName("Transferências")
        self.table.setModel(self.model)
        self.table.setItemDelegateForColumn(3, TransferProgressDelegate(self.table))
        self.table.setIconSize(QSize(18, 18))
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(45)
        head = self.table.horizontalHeader()
        head.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for col in (0, 2):
            head.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        for col, width in {1: 90, 3: 155, 4: 75, 5: 108, 6: 95}.items():
            self.table.setColumnWidth(col, width)
        self.table.selectionModel().selectionChanged.connect(self._update_actions)
        self.empty = label(
            "Envios e downloads aparecem aqui quando entram na fila.", "muted", wrap=True
        )
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bar = row(self.filter)
        bar.addStretch()
        for action in (self.pause_button, self.resume_button, self.cancel_button):
            bar.addWidget(action)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(self.summary)
        layout.addWidget(self.total_bar)
        layout.addLayout(bar)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.empty, 1)
        self._busy = False
        self._update_actions()
        self._visibility()

    def _filter(self, group: str) -> None:
        self.model.filter(group)
        self._visibility()
        self._update_actions()

    def _visibility(self) -> None:
        empty = not self.model.rows
        self.empty.setText(
            "Nenhuma transferência neste filtro."
            if self.model.all_rows
            else "Envios e downloads aparecem aqui quando entram na fila."
        )
        self.table.setVisible(not empty)
        self.empty.setVisible(empty)

    def selected(self):
        return tuple(
            self.model.status(index) for index in self.table.selectionModel().selectedRows()
        )

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._update_actions()

    def _update_actions(self, *_):
        states = {s.state for s in self.selected() if s.error != "interrupt_unconfirmed"}
        self.pause_button.setEnabled(not self._busy and bool(self._eligible_ids("pause")))
        self.resume_button.setEnabled(not self._busy and bool(self._eligible_ids("resume")))
        self.resume_button.setText(
            "Tentar novamente" if states and states <= {"failed", "retry"} else "Retomar"
        )
        self.cancel_button.setEnabled(not self._busy and bool(self._eligible_ids("cancel")))

    def _eligible_ids(self, name: str):
        eligible = {
            "pause": {"queued", "running", "retry"},
            "resume": {"paused", "failed", "retry"},
            "cancel": (ACTIVE | {"failed"}) - {"cancelling"},
        }[name]
        return tuple(
            s.id
            for s in self.selected()
            if s.state in eligible and s.error != "interrupt_unconfirmed"
        )

    def _command(self, name: str):
        ids = self._eligible_ids(name)
        if ids:
            self.command.emit(name, ids)

    def update_progress(self, progress):
        self.model.replace(progress.transfers)
        active = sum(s.state in ACTIVE for s in progress.transfers)
        label_text = "Fila sem itens ativos"
        if active:
            label_text = f"{active} na fila · {human_bytes(progress.bytes_done)} de {human_bytes(progress.total)}"
            if progress.current_speed:
                label_text += f" · {human_bytes(progress.current_speed)}/s"
            if progress.eta is not None:
                label_text += f" · {human_eta(progress.eta)} restantes"
        self.summary.setText(label_text)
        self.total_bar.setValue(
            min(100, progress.bytes_done * 100 // progress.total) if progress.total else 0
        )
        self.total_bar.setVisible(bool(active and progress.total))
        self._visibility()
        self._update_actions()


class SettingsPage(QWidget):
    theme_changed = Signal(str)
    view_changed = Signal(str)
    reconnect = Signal()
    recovery = Signal()

    def __init__(self, settings: QSettings):
        super().__init__()
        self.settings = settings
        self.status = label("Sessão ainda não iniciada", "muted", wrap=True)
        self.session_hint = label("", "muted", wrap=True)
        self.session_hint.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.session_hint.hide()
        self.download_folder = label(downloads_path(settings), "muted", wrap=True)
        self.download_folder.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.theme = QComboBox()
        self.theme.addItem("Escuro", "dark")
        self.theme.addItem("Claro", "light")
        self.theme.addItem("Seguir o sistema", "system")
        self.theme.setCurrentIndex(max(0, self.theme.findData(settings.value("theme", "dark"))))
        self.theme.currentIndexChanged.connect(self._theme_changed)
        self.view = QComboBox()
        self.view.addItem("Lista", "list")
        self.view.addItem("Grade", "grid")
        self.view.setCurrentIndex(max(0, self.view.findData(settings.value("view", "list"))))
        self.view.currentIndexChanged.connect(self._view_changed)
        self.concurrency = QSpinBox()
        self.concurrency.setRange(1, 4)
        self.concurrency.setValue(concurrency_preference(settings))
        self.concurrency.valueChanged.connect(
            lambda value: self.settings.setValue("concurrency", value)
        )
        self.notifications = QCheckBox("Avisar ao terminar um download")
        self.notifications.setChecked(settings.value("notifications", True, type=bool))
        self.notifications.toggled.connect(
            lambda enabled: self.settings.setValue("notifications", enabled)
        )
        self.connect_button = button("Reconectar", lambda: self.reconnect.emit(), glyph="refresh")
        self.recover_button = button(
            "Recuperar catálogo remoto", lambda: self.recovery.emit(), glyph="download"
        )
        self.recover_button.setEnabled(False)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        inner = QWidget()
        column = QVBoxLayout(inner)
        column.setContentsMargins(1, 1, 15, 5)
        column.setSpacing(12)
        column.addWidget(label("Aparência", "subhead"))
        appearance = QFormLayout()
        appearance.setSpacing(11)
        appearance.addRow("Tema", self.theme)
        appearance.addRow("Visualização", self.view)
        appearance.addRow("Notificações", self.notifications)
        column.addLayout(appearance)
        column.addSpacing(12)
        column.addWidget(label("Transferências", "subhead"))
        transfer = QFormLayout()
        transfer.setSpacing(11)
        transfer.addRow(
            "Salvar downloads em",
            row(self.download_folder, button("Alterar", self._choose_download_folder)),
        )
        transfer.addRow("Trabalhadores da fila", self.concurrency)
        transfer.addRow(
            "",
            label(
                "A partir da próxima sessão. O TDLib serializa suas chamadas.", "muted", wrap=True
            ),
        )
        column.addLayout(transfer)
        column.addSpacing(12)
        column.addWidget(label("Telegram e catálogo", "subhead"))
        column.addWidget(label("VaultGram Test · Ambiente de testes", "muted"))
        column.addWidget(self.status)
        column.addWidget(self.session_hint)
        actions = row(self.connect_button, self.recover_button)
        actions.addStretch()
        column.addLayout(actions)
        column.addStretch()
        scroll.setWidget(inner)

    def _choose_download_folder(self):
        path = QFileDialog.getExistingDirectory(
            self, "Diretório de downloads", self.download_folder.text()
        )
        if path:
            self.settings.setValue("downloads", path)
            self.download_folder.setText(path)

    def _theme_changed(self):
        value = self.theme.currentData()
        self.settings.setValue("theme", value)
        self.theme_changed.emit(value)

    def _view_changed(self):
        self.view_changed.emit(self.view.currentData())


def concurrency_preference(settings: QSettings) -> int:
    try:
        return max(1, min(4, settings.value("concurrency", 1, type=int)))
    except (TypeError, ValueError):
        return 1

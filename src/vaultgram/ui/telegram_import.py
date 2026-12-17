"""Diálogo de seleção e confirmação da importação remota."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFormLayout,
    QHeaderView,
    QLineEdit,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .models import date_text, human_bytes
from .widgets import button, label, row


class TelegramImportDialog(QDialog):
    def __init__(self, controller, folders, current_folder, parent):
        super().__init__(parent)
        self.setWindowTitle("Importar do Telegram")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(720, 480)
        self.controller = controller
        self.source = None
        self.cursor = None
        self.applied_query = ""
        self.documents = {}
        self.jobs = []
        self._working = False
        self._closed = False
        self.finished.connect(self._closed_dialog)

        self.address = QLineEdit()
        self.address.setPlaceholderText("@usuário público ou ID da conversa")
        self.address.setMaxLength(40)
        self.open_source = button("Abrir origem", self._resolve)
        self.query = QLineEdit()
        self.query.setPlaceholderText("Nome ou texto do documento")
        self.query.setMaxLength(256)
        self.search = button("Buscar", self._search)
        self.destination = QComboBox()
        self.destination.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.destination.setMinimumContentsLength(18)
        self.destination.currentTextChanged.connect(self.destination.setToolTip)
        for node_id, name, depth in folders:
            self.destination.addItem("    " * depth + name, node_id)
        self.destination.setCurrentIndex(max(0, self.destination.findData(current_folder)))
        form = QFormLayout()
        form.addRow("Origem", self._field(self.address, self.open_source))
        form.addRow("Documentos", self._field(self.query, self.search))
        form.addRow("Pasta de destino", self.destination)
        self.address.setAccessibleName("Origem do Telegram")
        self.query.setAccessibleName("Buscar documentos do Telegram")

        self.source_title = label("", "muted", wrap=True)
        self.status = label("Escolha a conversa que deseja consultar.", "muted", wrap=True)
        for text in (self.source_title, self.status):
            text.setTextFormat(Qt.TextFormat.PlainText)
        self.table = QTableWidget(0, 4)
        self.table.setAccessibleName("Documentos disponíveis para importação")
        self.table.setHorizontalHeaderLabels(("Nome", "Tamanho", "Data da mensagem", "Tipo"))
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)

        self.more = button("Carregar mais", self._more)
        self.confirm = button("Importar selecionados", self._confirm, style="primary")
        close = button("Fechar", self.reject)
        footer = row(self.more)
        footer.addStretch()
        footer.addWidget(close)
        footer.addWidget(self.confirm)
        for action in (self.open_source, self.search, self.more, close, self.confirm):
            action.setAutoDefault(False)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.source_title)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.status)
        layout.addLayout(footer)

        self.address.returnPressed.connect(self._resolve)
        self.address.textChanged.connect(self._address_edited)
        self.query.returnPressed.connect(self._search)
        self.query.textChanged.connect(self._enable)
        self.table.itemSelectionChanged.connect(self._enable)
        self._enable()

    @staticmethod
    def _field(edit, action):
        group = QWidget()
        layout = row(edit, action)
        layout.setContentsMargins(0, 0, 0, 0)
        group.setLayout(layout)
        return group

    def _closed_dialog(self, _result):
        self._closed = True

    def _selected(self):
        return tuple(
            self.table.item(index.row(), 0).data(Qt.ItemDataRole.UserRole)
            for index in self.table.selectionModel().selectedRows()
        )

    def _enable(self):
        idle = not self._working
        source = self.source is not None
        current_query = self.query.text().strip() == self.applied_query
        self.address.setEnabled(idle)
        self.open_source.setEnabled(idle and bool(self.address.text().strip()))
        self.query.setEnabled(idle and source)
        self.search.setEnabled(idle and source)
        self.more.setEnabled(idle and source and self.cursor is not None and current_query)
        self.table.setEnabled(idle and current_query)
        self.destination.setEnabled(idle)
        self.confirm.setEnabled(idle and source and current_query and bool(self._selected()))

    def _set_work(self, working: bool, message: str, *, problem=False):
        self._working = working
        self.status.setText(message)
        if self.status.property("problem") != problem:
            self.status.setProperty("problem", problem)
            self.status.style().unpolish(self.status)
            self.status.style().polish(self.status)
        self._enable()

    def _clear_documents(self):
        self.cursor = None
        self.documents.clear()
        self.table.setRowCount(0)

    def _address_edited(self):
        self.source = None
        self.source_title.clear()
        self._clear_documents()
        self._set_work(False, "Escolha a conversa que deseja consultar.")

    def _resolve(self):
        if self._working or not (address := self.address.text().strip()):
            return
        self._address_edited()
        self._set_work(True, "Abrindo a conversa selecionada…")
        self.controller.telegram_source(address, self._source_loaded)

    def _source_loaded(self, source, error):
        if self._closed:
            return
        if error:
            self._set_work(False, error, problem=True)
            return
        self.source = source
        self.source_title.setText(source.title)
        self.query.clear()
        self._working = False
        self._search()

    def _search(self):
        if self._working or self.source is None:
            return
        self._clear_documents()
        self.applied_query = self.query.text().strip()
        self._load(0)

    def _more(self):
        if self.more.isEnabled():
            self._load(self.cursor)

    def _load(self, cursor):
        self._set_work(True, "Consultando documentos do Telegram…")
        self.controller.telegram_documents(
            self.source.chat_id, self.applied_query, cursor, self._documents_loaded
        )

    def _documents_loaded(self, page, error):
        if self._closed:
            return
        if error:
            self._set_work(False, error, problem=True)
            return
        self.cursor = page.next_cursor
        for doc in page.documents:
            if doc.ref in self.documents:
                continue
            self.documents[doc.ref] = doc
            index = self.table.rowCount()
            self.table.insertRow(index)
            kind = {
                "document": "Documento",
                "manifest": "Manifesto VaultGram",
                "protocol": "Parte do protocolo",
            }[doc.kind]
            for column, value in enumerate(
                (
                    doc.name or "Nome indisponível",
                    human_bytes(doc.size),
                    date_text(doc.date * 10**9) if doc.date is not None else "—",
                    kind,
                )
            ):
                item = QTableWidgetItem(value)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, doc)
                    item.setToolTip(value)
                if not doc.name or doc.size is None or doc.kind == "protocol":
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
                    item.setToolTip(
                        "Selecione o manifesto do conjunto."
                        if doc.kind == "protocol"
                        else "Nome ou tamanho indisponível no Telegram."
                    )
                self.table.setItem(index, column, item)
        if not self.documents and self.cursor is None:
            message = "Nenhum documento encontrado."
        else:
            message = "Selecione os documentos ou o manifesto do conjunto."
        self._set_work(False, message)

    def _confirm(self):
        selected = self._selected()
        if not self.confirm.isEnabled() or not selected:
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Confirmar importação")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        quantity = "1 item" if len(selected) == 1 else f"{len(selected)} itens"
        dialog.setText(
            f"Importar {quantity} de {self.source.title} para "
            f"{self.destination.currentText().strip()} no VaultGram?"
        )
        dialog.setInformativeText("As mensagens da origem serão preservadas.")
        dialog.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
        )
        dialog.button(QMessageBox.StandardButton.Yes).setText("Importar")
        dialog.button(QMessageBox.StandardButton.Cancel).setText("Cancelar")
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if dialog.exec() != QMessageBox.StandardButton.Yes:
            return
        self._set_work(True, "Adicionando itens à fila…")
        self.controller.import_telegram(
            self.source.chat_id, selected, self.destination.currentData(), self._enqueued
        )

    def _enqueued(self, jobs, error):
        if self._closed:
            return
        if error:
            self._set_work(False, error, problem=True)
        elif jobs:
            self.jobs = jobs
            self.accept()
        else:
            self._set_work(False, "Os documentos selecionados já estão no catálogo.")

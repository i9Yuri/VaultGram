"""Controles reutilizáveis de configuração do armazenamento."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QVBoxLayout, QWidget

from .widgets import button, label, row

ENVIRONMENTS = {"test": "Teste", "production": "Produção", "simulation": "Simulação"}
SETUP_PHASES = {
    "channel_uncertain": "Criação sem confirmação",
    "channel_bound": "Canal identificado. Falta confirmar o marcador remoto.",
    "restoring": "Recuperação pendente",
    "local_ready": "Catálogo preparado. Falta concluir a instalação.",
    "ready": "Armazenamento de produção configurado",
}


class StoragePanel(QWidget):
    create = Signal()
    discover = Signal()
    recover = Signal(object)
    resume = Signal()
    switch = Signal(str)
    maintenance = Signal()

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.identity = label("Nenhum armazenamento conectado.", "muted", wrap=True)
        self.state = label("", "muted", wrap=True)
        self.marker = label("", "muted", wrap=True)
        for field in (self.identity, self.state, self.marker):
            field.setTextFormat(Qt.TextFormat.PlainText)
            field.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.new_button = button("Criar armazenamento…", self.create.emit)
        self.find_button = button("Procurar por ID…", self.discover.emit)
        self.resume_button = button("Retomar configuração…", self.resume.emit)
        self.switch_button = button("Usar produção…", self._emit_switch)
        self.maintenance_button = button("Verificar volumes órfãos…", self.maintenance.emit)
        self.maintenance_button.setEnabled(False)
        self.candidates = QComboBox()
        self.candidates.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.candidates.setMinimumContentsLength(18)
        self.candidates.currentTextChanged.connect(self.candidates.setToolTip)
        self.candidates.setAccessibleName("Armazenamentos encontrados")
        self.candidates.currentIndexChanged.connect(self._selection)
        self.recover_button = button("Recuperar selecionado…", self._emit_recover)
        self._target = "production"
        self._discovery = None
        self._busy = False
        layout.addWidget(self.identity)
        layout.addWidget(self.state)
        layout.addWidget(self.marker)
        line = row(self.new_button, self.find_button)
        line.addStretch()
        layout.addLayout(line)
        layout.addWidget(self.candidates)
        line = row(self.recover_button)
        line.addStretch()
        layout.addLayout(line)
        line = row(self.resume_button, self.switch_button)
        line.addStretch()
        layout.addLayout(line)
        line = row(self.maintenance_button)
        line.addStretch()
        layout.addLayout(line)
        self.update_storage(None, "test", None, None, "", available=False, busy=False)

    def _emit_switch(self):
        self.switch.emit(self._target)

    def _emit_recover(self):
        if (identity := self.candidates.currentData()) is not None:
            self.recover.emit(identity)

    def _selection(self):
        self.recover_button.setEnabled(not self._busy and self.candidates.currentData() is not None)

    def update_storage(self, identity, profile, status, discovery, message, *, available, busy):
        self._busy = busy or not available
        environment = identity.environment if identity else profile
        name = ENVIRONMENTS.get(environment, environment)
        self.identity.setText(
            f"{name} · Canal {identity.chat_id} · Namespace {identity.namespace} · Protocolo v{identity.protocol_version}"
            if identity
            else f"{name} · Nenhum armazenamento conectado"
        )
        self._target = "test" if profile == "production" else "production"
        self.switch_button.setText("Usar teste…" if self._target == "test" else "Usar produção…")
        stage = SETUP_PHASES.get(status.state, "") if status else ""
        details = [
            value for value in (stage, status.error_message if status else None, message) if value
        ]
        if discovery:
            details.extend(f"Canal {issue.chat_id} · {issue.message}" for issue in discovery.issues)
        self.state.setText("\n".join(details))
        self.state.setVisible(bool(details))
        pending = status is not None and status.state != "ready"
        uncertain = pending and status.state == "channel_uncertain"
        self.marker.setText(
            f"Compare a descrição do canal com esta marca antes de retomar.\n{status.channel_marker}"
            if uncertain
            else ""
        )
        self.marker.setVisible(uncertain)
        self.resume_button.setVisible(pending)
        self.resume_button.setEnabled(not self._busy)
        self.switch_button.setEnabled(not self._busy)
        self.new_button.setEnabled(not self._busy and status is None)
        self.find_button.setEnabled(not self._busy and not pending)
        if discovery != self._discovery:
            self._discovery = discovery
            self.candidates.clear()
            self.candidates.addItem("Selecione um armazenamento")
            if discovery:
                for item in discovery.candidates:
                    ident = item.identity
                    self.candidates.addItem(
                        f"{ident.chat_id} · {ident.namespace} · v{ident.protocol_version}", ident
                    )
        show_candidates = bool(discovery and discovery.candidates) and not pending
        self.candidates.setVisible(show_candidates)
        self.candidates.setEnabled(not self._busy)
        self.recover_button.setVisible(show_candidates)
        self._selection()

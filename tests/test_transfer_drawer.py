import os
from contextlib import contextmanager

import pytest
from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from test_core_storage import MemoryTransport
from test_desktop import until
from vaultgram.core.contracts import Config, QueueProgress, TransferStatus
from vaultgram.core.service import VaultService
from vaultgram.ui.controller import DesktopController, Route
from vaultgram.ui.pages import TransferDrawer
from vaultgram.ui.window import VaultWindow


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def _status(
    tid: int,
    state: str,
    *,
    done: int = 40,
    total: int = 100,
    speed: float = 10.0,
    stage: str = "",
    detail: str = "",
    determinate: bool = True,
) -> TransferStatus:
    return TransferStatus(
        id=tid,
        node_id=f"n{tid}",
        name=f"arquivo_{tid}.bin",
        direction="up",
        state=state,
        bytes_done=done,
        total=total,
        volumes_done=0,
        total_volumes=2,
        error=None,
        next_retry_at=0,
        current_speed=speed if state == "running" else 0.0,
        average_speed=10.0,
        eta=6.0 if state == "running" and determinate else None,
        stage=stage or state,
        stage_detail=detail,
        stage_determinate=determinate,
    )


def test_drawer_toggle_limits_height_and_filters_unfinished_without_rebuilding(app):
    drawer = TransferDrawer()
    drawer.update_window_height(800)
    drawer.show()
    try:
        assert not drawer.expanded
        assert not drawer.body.isVisible()

        # Clique na superfície da barra expande e recolhe
        QTest.mouseClick(drawer.bar, Qt.MouseButton.LeftButton, pos=QPoint(40, 10))
        until(app, lambda: drawer.expanded and drawer.body.isVisible() and drawer.body.height() > 0)
        assert drawer.empty.isVisible()
        assert drawer.body.maximumHeight() <= int(800 * 0.35)

        QTest.mouseClick(drawer.bar, Qt.MouseButton.LeftButton, pos=QPoint(120, 10))
        until(app, lambda: not drawer.expanded and not drawer.body.isVisible())

        # Somente transferências não finalizadas aparecem; done/failed/cancelled ficam fora
        running = _status(1, "running", stage="uploading_volume", detail="Enviando volume 1 de 2")
        paused = _status(2, "paused")
        queued = _status(3, "queued", done=0, determinate=False)
        done = _status(4, "done", done=100)
        failed = _status(5, "failed")
        cancelled = _status(6, "cancelled")

        drawer.update_progress(
            QueueProgress(
                transfers=(running, paused, queued, done, failed, cancelled),
                bytes_done=80,
                total=300,
                current_speed=10.0,
                average_speed=10.0,
                eta=22.0,
                blocked_until=0,
            )
        )
        assert set(drawer._rows) == {1, 2, 3}
        assert "3 não finalizadas" in drawer.summary.text()

        # Atualização subsequente reutiliza o mesmo widget de linha (sem reconstrução)
        row1_obj = drawer._rows[1]
        indet = _status(
            1,
            "running",
            done=100,
            speed=0.0,
            stage="publishing_manifest",
            detail="Publicando manifesto",
            determinate=False,
        )
        drawer.update_progress(
            QueueProgress(
                transfers=(indet,),
                bytes_done=100,
                total=100,
                current_speed=0.0,
                average_speed=10.0,
                eta=None,
                blocked_until=0,
            )
        )
        assert set(drawer._rows) == {1}
        assert drawer._rows[1] is row1_obj
        assert drawer._rows[1].bar.minimum() == 0 and drawer._rows[1].bar.maximum() == 0
        assert drawer.total_bar.minimum() == 0 and drawer.total_bar.maximum() == 0
    finally:
        drawer.close()


def test_drawer_controls_and_view_all_preserve_current_route(app, tmp_path):
    @contextmanager
    def factory(concurrency, _report):
        with VaultService(
            tmp_path / "vault.db",
            MemoryTransport(),
            Config(-100777, "ui", volume_size=64, concurrency=concurrency),
        ) as svc:
            yield svc

    controller = DesktopController(factory)
    settings = QSettings(str(tmp_path / "drawer.ini"), QSettings.Format.IniFormat)
    window = VaultWindow(controller, settings)
    closed = []
    controller.closed.connect(lambda: closed.append(True))
    window.show()
    try:
        controller.connect_session(1)
        until(app, lambda: controller.ready and window._listing is not None)
        controller.mkdir("PastaAtual", None)
        until(app, lambda: any(n.name == "PastaAtual" for n in window.file_model.nodes))
        folder_id = window.file_model.nodes[0].id
        window.open_folder(folder_id)
        until(app, lambda: window.route == Route("drive", folder_id))

        emitted = []
        window.transfer_drawer.command.disconnect()
        window.transfer_drawer.command.connect(lambda cmd, ids: emitted.append((cmd, ids)))

        window._progress(
            QueueProgress(
                transfers=(
                    _status(10, "running", detail="Enviando volume 1 de 2"),
                    _status(11, "paused"),
                ),
                bytes_done=80,
                total=200,
                current_speed=10.0,
                average_speed=10.0,
                eta=12.0,
                blocked_until=0,
            )
        )

        # Expandir mantém a pasta atual aberta
        QTest.mouseClick(window.transfer_drawer.bar, Qt.MouseButton.LeftButton, pos=QPoint(30, 10))
        until(app, lambda: window.transfer_drawer.expanded)
        assert window.route == Route("drive", folder_id)

        row_running = window.transfer_drawer._rows[10]
        row_paused = window.transfer_drawer._rows[11]
        assert row_running.pause_button.isEnabled()
        assert not row_running.resume_button.isVisible()
        assert row_paused.resume_button.isEnabled()

        row_running.pause_button.click()
        row_paused.resume_button.click()
        assert emitted == [("pause", (10,)), ("resume", (11,))]

        # Ocupado sincroniza botões do painel
        window._command_changed(True)
        assert not row_running.pause_button.isEnabled()
        window._command_changed(False)
        assert row_running.pause_button.isEnabled()

        # Ver todas as transferências navega para a página completa
        window.transfer_drawer.view_all_button.click()
        assert window.route == Route("transfers")
    finally:
        window.close()
        until(app, lambda: bool(closed))


def test_drawer_row_name_uses_available_width_and_elides_only_when_needed(app):
    drawer = TransferDrawer()
    drawer.resize(900, 400)
    drawer.set_expanded(True, animate=False)
    drawer.show()
    try:
        short_name = "relatorio_mensal_2026.pdf"
        drawer.update_progress(
            QueueProgress(
                transfers=(
                    TransferStatus(
                        id=1,
                        node_id="n1",
                        name=short_name,
                        direction="up",
                        state="running",
                        bytes_done=50,
                        total=100,
                        volumes_done=0,
                        total_volumes=1,
                        error=None,
                        next_retry_at=0,
                        current_speed=10.0,
                        average_speed=10.0,
                        eta=5.0,
                        stage="uploading_volume",
                        stage_detail="Enviando volume 1 de 1",
                        stage_determinate=True,
                    ),
                ),
                bytes_done=50,
                total=100,
                current_speed=10.0,
                average_speed=10.0,
                eta=5.0,
                blocked_until=0,
            )
        )
        app.processEvents()
        row = drawer._rows[1]
        assert row.name.width() > 250
        assert row.name.text() == short_name
        assert row.name.toolTip() == short_name

        # Nome muito longo trunca com reticências mantendo tooltip completo
        long_name = "arquivo_extremamente_longo_" * 6 + ".tar.zst"
        long_stage = "Aguardando confirmação da publicação no Telegram " * 5
        row.update_status(
            TransferStatus(
                id=1,
                node_id="n1",
                name=long_name,
                direction="up",
                state="running",
                bytes_done=50,
                total=100,
                volumes_done=0,
                total_volumes=1,
                error=None,
                next_retry_at=0,
                current_speed=10.0,
                average_speed=10.0,
                eta=5.0,
                stage="uploading_volume",
                stage_detail=long_stage,
                stage_determinate=True,
            )
        )
        app.processEvents()
        assert row.name.toolTip() == long_name
        assert "…" in row.name.text()
        assert row.stage.toolTip() == long_stage
        assert "…" in row.stage.text()
        assert row.geometry().contains(
            row.cancel_button.mapTo(drawer.list_container, row.cancel_button.rect().bottomRight())
        )
    finally:
        drawer.close()

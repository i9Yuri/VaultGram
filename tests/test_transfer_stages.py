import os

import pytest
from PySide6.QtCore import QItemSelectionModel, QRect, Qt
from PySide6.QtGui import QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from test_core_storage import MemoryTransport
from vaultgram.core.contracts import Config, QueueProgress, TransferStatus
from vaultgram.core.service import VaultService
from vaultgram.ui.models import (
    DISPLAY,
    PROGRESS,
    TransferModel,
    TransferProgressDelegate,
    format_percent,
)
from vaultgram.ui.pages import TransferPage


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def test_real_upload_and_download_stages_emitted(tmp_path):
    src = tmp_path / "payload.bin"
    src.write_bytes(b"abcdefghij")
    dest = tmp_path / "out.bin"

    with VaultService(
        tmp_path / "vault.db", MemoryTransport(), Config(-100777, "ui", volume_size=4)
    ) as svc:
        up_id = svc.enqueue_upload(src)
        svc.run_ready()
        up_events = [ev for ev in svc.events() if ev.id == up_id]
        up_stages = [ev.stage for ev in up_events]

        assert "preparing" in up_stages
        assert "preparing_volume" in up_stages
        assert "uploading_volume" in up_stages
        assert "confirming_volume" in up_stages
        assert "publishing_manifest" in up_stages
        assert "updating_catalog" in up_stages
        assert up_events[-1].state == "done"
        assert up_events[-1].stage == "done"

        # Garante ordem: upload de volumes -> manifesto -> catálogo -> done
        assert up_stages.index("uploading_volume") < up_stages.index("publishing_manifest")
        assert up_stages.index("publishing_manifest") < up_stages.index("updating_catalog")

        node = svc.list()[0]
        down_id = svc.enqueue_download(node.id, dest)
        svc.run_ready()
        down_events = [ev for ev in svc.events() if ev.id == down_id]
        down_stages = [ev.stage for ev in down_events]

        assert "reading_manifest" in down_stages
        assert "downloading_volume" in down_stages
        assert "assembling" in down_stages
        assert "verifying_sha256" in down_stages
        assert "finalizing" in down_stages
        assert down_events[-1].state == "done"
        assert down_events[-1].stage == "done"
        assert dest.read_bytes() == b"abcdefghij"


def test_model_and_page_distinguish_determinate_and_indeterminate_progress(app):
    page = TransferPage()

    det = TransferStatus(
        id=1,
        node_id="n1",
        direction="up",
        state="running",
        bytes_done=512,
        total=1024,
        current_speed=256.0,
        average_speed=200.0,
        eta=2.0,
        error=None,
        next_retry_at=0,
        name="arq.bin",
        volumes_done=1,
        total_volumes=2,
        stage="uploading_volume",
        stage_detail="Enviando volume 2 de 2",
        stage_determinate=True,
    )
    indet = TransferStatus(
        id=2,
        node_id="n2",
        direction="up",
        state="running",
        bytes_done=1024,
        total=1024,
        current_speed=0.0,
        average_speed=200.0,
        eta=None,
        error=None,
        next_retry_at=0,
        name="manifesto.bin",
        volumes_done=2,
        total_volumes=2,
        stage="publishing_manifest",
        stage_detail="Publicando manifesto",
        stage_determinate=False,
    )

    page.update_progress(
        QueueProgress(
            transfers=(det, indet),
            bytes_done=1536,
            total=2048,
            current_speed=256.0,
            average_speed=200.0,
            eta=2.0,
            blocked_until=0,
            pending_changes=0,
        )
    )

    model: TransferModel = page.model
    # row 0 = indet (model inverte all_rows), row 1 = det
    assert model.data(model.index(0, 2), DISPLAY) == "Publicando manifesto"
    assert model.data(model.index(0, 3), PROGRESS) == -1
    assert model.data(model.index(0, 3), DISPLAY) == "Publicando manifesto…"
    assert model.data(model.index(0, 5), DISPLAY) == "—"
    assert model.data(model.index(0, 6), DISPLAY) == "—"

    assert model.data(model.index(1, 2), DISPLAY) == "Enviando volume 2 de 2"
    assert model.data(model.index(1, 3), PROGRESS) == 50
    assert "50%" in model.data(model.index(1, 3), DISPLAY)
    assert model.data(model.index(1, 5), DISPLAY) != "—"
    assert model.data(model.index(1, 6), DISPLAY) != "—"

    # Com todos os itens em etapa indeterminada, a barra agregada também fica indeterminada
    page.update_progress(
        QueueProgress(
            transfers=(indet,),
            bytes_done=1024,
            total=1024,
            current_speed=0.0,
            average_speed=200.0,
            eta=None,
            blocked_until=0,
            pending_changes=0,
        )
    )
    assert page.total_bar.minimum() == 0
    assert page.total_bar.maximum() == 0
    assert "1 em execução" in page.summary.text()

    # Controles preservados durante etapa ativa
    page.table.selectionModel().select(
        model.index(0, 0),
        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
    )
    assert page.pause_button.isEnabled()
    assert page.cancel_button.isEnabled()


def test_progress_legibility_percent_precision_summary_and_volume_header(app):
    assert format_percent(4, 1000) == (0, "0,4%")
    assert format_percent(500, 1000) == (50, "50%")
    assert format_percent(995, 1000) == (99, "99,5%")

    page = TransferPage()
    model = page.model
    assert model.headerData(4, Qt.Orientation.Horizontal, DISPLAY) == "Vol. concl."
    assert "concluídos" in model.headerData(
        4, Qt.Orientation.Horizontal, Qt.ItemDataRole.ToolTipRole
    )

    running = TransferStatus(
        id=1,
        node_id="n1",
        direction="up",
        state="running",
        bytes_done=4,
        total=1000,
        current_speed=10.0,
        average_speed=10.0,
        eta=99.0,
        error=None,
        next_retry_at=0,
        name="grande.bin",
        volumes_done=0,
        total_volumes=3,
        stage="uploading_volume",
        stage_detail="Enviando volume 1 de 3",
        stage_determinate=True,
    )
    queued = TransferStatus(
        id=2,
        node_id="n2",
        direction="down",
        state="queued",
        bytes_done=0,
        total=500,
        current_speed=0.0,
        average_speed=0.0,
        eta=None,
        error=None,
        next_retry_at=0,
        name="fila.bin",
        volumes_done=0,
        total_volumes=1,
        stage="queued",
        stage_detail="Aguardando na fila",
        stage_determinate=False,
    )
    page.update_progress(
        QueueProgress(
            transfers=(running, queued),
            bytes_done=4,
            total=1500,
            current_speed=10.0,
            average_speed=10.0,
            eta=150.0,
            blocked_until=0,
            pending_changes=0,
        )
    )
    assert "1 em execução, 1 aguardando na fila" in page.summary.text()
    row_running = next(i for i, s in enumerate(model.rows) if s.id == 1)
    assert "0,4%" in model.data(model.index(row_running, 3), DISPLAY)

    # Renderização do delegate em linha de 54px sem exceções
    delegate = TransferProgressDelegate(page.table)
    pix = QPixmap(220, 54)
    painter = QPainter(pix)
    opt = QStyleOptionViewItem()
    opt.rect = QRect(0, 0, 220, 54)
    opt.palette = page.palette()
    opt.font = page.font()
    opt.fontMetrics = page.fontMetrics()
    delegate.paint(painter, opt, model.index(row_running, 3))
    painter.end()

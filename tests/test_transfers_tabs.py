import os

import pytest
from PySide6.QtCore import QItemSelectionModel
from PySide6.QtWidgets import QApplication

from vaultgram.core.contracts import QueueProgress, TransferStatus
from vaultgram.ui.models import STATES
from vaultgram.ui.pages import TransferPage


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def _status(tid: int, state: str, *, error: str | None = None) -> TransferStatus:
    return TransferStatus(
        id=tid,
        node_id=f"n{tid}",
        name=f"arquivo_{tid}_{state}.bin",
        direction="up",
        state=state,
        bytes_done=50 if state != "done" else 100,
        total=100,
        volumes_done=1 if state == "done" else 0,
        total_volumes=1,
        error=error,
        next_retry_at=0,
        current_speed=10 if state == "running" else 0,
        average_speed=10 if state == "running" else 0,
        eta=5 if state == "running" else None,
    )


def _progress(*statuses: TransferStatus) -> QueueProgress:
    return QueueProgress(
        transfers=tuple(statuses),
        bytes_done=sum(s.bytes_done for s in statuses),
        total=sum(s.total for s in statuses),
        current_speed=sum(s.current_speed for s in statuses),
        average_speed=sum(s.average_speed for s in statuses),
        eta=None,
        pending_changes=0,
        blocked_until=0,
    )


def test_transfer_tabs_classify_all_core_states_and_show_unfinished_count(app):
    page = TransferPage()
    assert page.tabs.count() == 3
    assert page.tabs.currentIndex() == 0
    assert page.tabs.tabText(0) == "Em andamento"
    assert page.tabs.tabText(1) == "Concluídas"
    assert page.tabs.tabText(2) == "Histórico"

    # Todos os 9 estados reais cobertos sem sobras
    all_grouped = set().union(*page.model.groups.values())
    assert all_grouped == set(STATES)

    statuses = [_status(i, st) for i, st in enumerate(STATES, start=1)]
    page.update_progress(_progress(*statuses))

    assert page.tabs.tabText(0) == "Em andamento (6)"
    assert {s.state for s in page.model.rows} == {
        "queued",
        "running",
        "pausing",
        "cancelling",
        "paused",
        "retry",
    }

    page.tabs.setCurrentIndex(1)
    assert {s.state for s in page.model.rows} == {"done"}

    page.tabs.setCurrentIndex(2)
    assert {s.state for s in page.model.rows} == {"cancelled", "failed"}


def test_transfer_tabs_auto_reclassify_on_state_transition_and_empty_states(app):
    page = TransferPage()
    page.show()
    try:
        page.update_progress(_progress())
        assert page.empty.isVisible()
        assert "fila" in page.empty.text()

        page.tabs.setCurrentIndex(1)
        assert page.empty.isVisible()
        assert page.empty.text() == "Nenhuma transferência concluída."

        page.tabs.setCurrentIndex(2)
        assert page.empty.isVisible()
        assert page.empty.text() == "Nenhuma transferência cancelada ou com falha."

        # Volta para Em andamento com 1 item ativo
        page.tabs.setCurrentIndex(0)
        page.update_progress(_progress(_status(1, "running")))
        assert not page.empty.isVisible()
        assert page.table.isVisible()
        assert len(page.model.rows) == 1
        assert page.tabs.tabText(0) == "Em andamento (1)"

        # Item conclui -> sai de Em andamento e vai para Concluídas automaticamente
        page.update_progress(_progress(_status(1, "done")))
        assert page.tabs.tabText(0) == "Em andamento"
        assert len(page.model.rows) == 0
        assert page.empty.isVisible()
        assert page.empty.text() == "Nenhuma transferência em andamento."

        page.tabs.setCurrentIndex(1)
        assert len(page.model.rows) == 1
        assert page.model.rows[0].state == "done"

        # Novo item falha -> aparece em Histórico
        page.update_progress(_progress(_status(1, "done"), _status(2, "failed", error="network")))
        page.tabs.setCurrentIndex(2)
        assert [s.id for s in page.model.rows] == [2]
    finally:
        page.close()


def test_transfer_tabs_preserve_controls_per_state(app):
    page = TransferPage()
    emitted = []
    page.command.connect(lambda cmd, ids: emitted.append((cmd, ids)))

    page.update_progress(
        _progress(
            _status(1, "running"),
            _status(2, "paused"),
            _status(3, "failed", error="network"),
            _status(4, "done"),
            _status(5, "cancelled"),
        )
    )

    sel = page.table.selectionModel()

    # Na aba Em andamento: selecionar running (row 1 porque model inverte all_rows)
    running_row = next(i for i, s in enumerate(page.model.rows) if s.id == 1)
    sel.select(
        page.model.index(running_row, 0),
        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
    )
    assert page.pause_button.isEnabled()
    assert not page.resume_button.isEnabled()
    assert page.cancel_button.isEnabled()
    page.pause_button.click()
    assert emitted[-1] == ("pause", (1,))

    # Selecionar paused -> Retomar e Cancelar habilitados
    paused_row = next(i for i, s in enumerate(page.model.rows) if s.id == 2)
    sel.select(
        page.model.index(paused_row, 0),
        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
    )
    assert not page.pause_button.isEnabled()
    assert page.resume_button.isEnabled()
    assert page.resume_button.text() == "Retomar"
    assert page.cancel_button.isEnabled()

    # Aba Concluídas -> todos os botões de controle desabilitados
    page.tabs.setCurrentIndex(1)
    sel.select(
        page.model.index(0, 0),
        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
    )
    assert not page.pause_button.isEnabled()
    assert not page.resume_button.isEnabled()
    assert not page.cancel_button.isEnabled()

    # Aba Histórico -> failed tem "Tentar novamente" e Cancelar; cancelled tem tudo desabilitado
    page.tabs.setCurrentIndex(2)
    failed_row = next(i for i, s in enumerate(page.model.rows) if s.id == 3)
    sel.select(
        page.model.index(failed_row, 0),
        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
    )
    assert not page.pause_button.isEnabled()
    assert page.resume_button.isEnabled()
    assert page.resume_button.text() == "Tentar novamente"
    assert page.cancel_button.isEnabled()
    page.resume_button.click()
    assert emitted[-1] == ("resume", (3,))

    cancelled_row = next(i for i, s in enumerate(page.model.rows) if s.id == 5)
    sel.select(
        page.model.index(cancelled_row, 0),
        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
    )
    assert not page.pause_button.isEnabled()
    assert not page.resume_button.isEnabled()
    assert not page.cancel_button.isEnabled()

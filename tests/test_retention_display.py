import pytest

from vaultgram.core.retention import TrashRetention
from vaultgram.ui.models import retention_display

DAY = 86_400 * 10**9


@pytest.mark.parametrize(
    ("remaining", "blocked", "pending", "expected"),
    [
        (29 * DAY, False, False, "Em 29 dias"),
        (DAY, False, False, "Em 1 dia"),
        (DAY - 1, False, False, "Hoje"),
        (0, False, False, "Prazo expirado"),
        (0, True, False, "Impedido"),
        (0, True, True, "Exclusão pendente"),
    ],
)
def test_retention_text_and_exact_utc_tooltip(remaining, blocked, pending, expected):
    entry = TrashRetention("x", 1_000_000_001, remaining)
    text, tip, near = retention_display(entry, blocked=blocked, pending=pending)
    assert text == expected
    assert "01/01/1970 00:00:01.000000001 UTC" in tip
    assert near == (0 < remaining <= 3 * DAY and not pending and not blocked)


def test_disabled_tooltip_distinguishes_deadline_from_deletion():
    text, tooltip, _ = retention_display(TrashRetention("x", 10**9, 0), enabled=False)
    assert text == "Prazo expirado"
    assert "exclusão automática está desabilitada" in tooltip

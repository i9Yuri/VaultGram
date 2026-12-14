from vaultgram.poc.metrics import analyze_progress, parse_status_kib


def test_progress_monotonic_and_speed():
    s = [(0.0, 0, 100), (1.0, 40, 100), (2.0, 100, 100)]
    r = analyze_progress(s)
    assert r["events"] == 3 and r["monotonic"] is True
    assert r["max_done"] == 100 and r["size"] == 100


def test_progress_detects_regression_and_empty():
    assert analyze_progress([(0, 50, 100), (1, 20, 100)])["monotonic"] is False
    assert analyze_progress([])["events"] == 0


def test_parse_status_kib():
    txt = "Name:\tpython\nVmHWM:\t  2048 kB\nVmRSS:\t 1024 kB\n"
    assert parse_status_kib(txt, "VmHWM") == 2048
    assert parse_status_kib(txt, "VmSwap") is None

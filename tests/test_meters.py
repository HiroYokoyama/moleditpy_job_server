"""The dashboard's dials and trend lines."""

import time

import pytest


@pytest.fixture
def qt():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_a_trend_shows_its_span_and_breaks_across_silences(qt):
    from job_server.ui.meters import SPANS, Trend

    now = 10_000.0
    trend = Trend("%", 100, clock=lambda: now)
    trend.resize(200, 46)
    trend.set_span(*SPANS[1])  # 15 min
    samples = [(now - 600 + 10 * step, 50.0) for step in range(30)]  # 10 to 5 min ago
    samples += [(now - 100 + 10 * step, 70.0) for step in range(10)]  # the last 100 s
    trend.set_samples(samples, gap=30)
    points = trend._points()
    breaks = [index for index, (_, _, point) in enumerate(points) if point is None]
    assert len(breaks) == 1, "A silence longer than the gap breaks the line once"
    trend.set_span(*SPANS[0])  # 5 min
    assert all(when >= now - 300 for when, _, _ in trend._points())
    assert trend.span_label == "5 min"
    assert all(0 <= point.y() <= 46 for _, _, point in points if point is not None)
    assert trend.describe(0, 37.4).endswith("37%")


def test_a_count_trend_scales_to_its_largest_value(qt):
    from job_server.ui.meters import Trend

    trend = Trend(clock=lambda: 3.0)
    trend.resize(100, 46)
    trend.set_samples([(1.0, 0), (2.0, 4)])
    low, high = (point for _, _, point in trend._points())
    assert high.y() < low.y()
    # The scale is a round number above the largest count, so the line has headroom.
    assert trend._scale() == 5
    from job_server.ui.meters import round_top

    assert [round_top(n) for n in (0, 1, 2, 4, 5, 9, 10, 37, 50)] == [
        1,
        2,
        5,
        5,
        10,
        10,
        20,
        50,
        100,
    ]
    assert trend.describe(0, 4.0).endswith("— 4")


def test_a_gauge_shows_unknown_until_it_has_a_value(qt):
    from job_server.ui.meters import Gauge

    gauge = Gauge()
    assert not gauge._known
    gauge.setValue(150)
    gauge.setKnown(True)
    assert gauge.value() == 100
    gauge.grab()  # Paints without error.


def test_the_dashboard_draws_the_server_history_and_switches_span(tmp_path, qt, monkeypatch):
    from job_server.settings import Settings
    from job_server.ui.dashboard import Dashboard

    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path)).save(config)
    board = Dashboard(config=config)
    board.timer.stop()
    try:
        board._set_usage("cpu", 6, 8)
        assert board.metric_bars["cpu"].value() == 75 and board.metric_bars["cpu"]._known
        board._set_usage("cpu", None, None)
        assert not board.metric_bars["cpu"]._known
        now = time.time()
        board._merge_history(
            {
                "interval": 10,
                "keep_seconds": 21600,
                "samples": [
                    [now - 20, 1, 0, 30.0, 40.0, 25.0, 10.0],
                    [now - 10, 2, 1, 35.0, 41.0, 50.0, 20.0],
                ],
            }
        )
        assert board.metric_trends["running"].samples[-1][1] == 2
        assert board.metric_trends["memory"].samples[0][1] == 10.0
        board._merge_history({"interval": 10, "samples": [[now - 10, 9, 9, 9, 9, 9, 9]]})
        assert len(board.history_rows) == 2, "A sample already held is not added twice"
        board.span_buttons.buttons()[2].click()
        assert board.metric_trends["cpu"].span_label == "1 h"
        board._clear_dashboard()
        assert all(trend.samples == [] for trend in board.metric_trends.values())
    finally:
        board.close()


def test_the_span_widens_with_the_time_open_until_a_button_is_clicked(tmp_path, qt):
    from job_server.settings import Settings
    from job_server.ui.dashboard import Dashboard

    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path)).save(config)
    board = Dashboard(config=config)
    board.timer.stop()
    try:
        opened = board._opened

        def labels():
            return [b.text() for b in board.span_buttons.buttons() if b.isChecked()]

        assert board.span[1] == "5 min" and labels() == ["5 min"], "A new window starts at 5 min"
        board._grow_span(opened + 60)
        assert board.span[1] == "5 min"
        board._grow_span(opened + 6 * 60)
        assert board.span[1] == "15 min" and labels() == ["15 min"]
        board._grow_span(opened + 16 * 60)
        assert board.metric_trends["cpu"].span_label == "1 h" and labels() == ["1 h"]
        board._grow_span(opened + 2 * 3600)
        assert board.span[1] == "6 h" and labels() == ["6 h"]
        board._grow_span(opened + 7 * 3600)
        assert board.span[1] == "24 h" and labels() == ["24 h"]
        board._grow_span(opened + 30 * 24 * 3600)
        assert board.span[1] == "24 h", "The list's longer spans are only ever chosen"
    finally:
        board.close()


def test_a_clicked_span_is_kept(tmp_path, qt):
    from job_server.settings import Settings
    from job_server.ui.dashboard import Dashboard

    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path)).save(config)
    board = Dashboard(config=config)
    board.timer.stop()
    try:
        board.span_buttons.buttons()[1].click()
        board._grow_span(board._opened + 3 * 3600)
        assert board.span[1] == "15 min"
        assert board.metric_trends["memory"].span_label == "15 min"
    finally:
        board.close()


def test_cpu_trend_marks_where_every_core_is_busy(qt):
    from job_server.ui.meters import Trend

    trend = Trend("%", 100, clock=lambda: 3.0)
    trend.resize(200, 80)
    trend.set_marker(100 * 8 / 12, "Phys. cores")
    assert trend.marker == (100 * 8 / 12, "Phys. cores")
    trend.grab()  # paints the dotted line and its label without error
    trend.set_marker(None)
    assert trend.marker is None


def test_averaged_rows_do_not_break_the_line_but_a_silence_still_does(qt):
    from job_server.ui.meters import Trend

    now = 100_000.0
    trend = Trend("%", 100, clock=lambda: now)
    trend.resize(300, 60)
    trend.set_span(24 * 3600, "24 h")
    old = [(now - 20 * 3600 + 60 * step, 10.0) for step in range(60)]  # minute averages
    old += [(now - 10 * 3600 + 60 * step, 10.0) for step in range(60)]  # after a silence
    recent = [(now - 100 + 10 * step, 20.0) for step in range(10)]
    trend.tiers = [(now - 3600 + 30, 180)]
    trend.set_samples(old + recent, gap=30)
    breaks = [when for when, _, point in trend._points() if point is None]
    assert len(breaks) == 2, "Breaks only at the silence and before the recent samples"


def test_a_longer_span_comes_from_the_list(tmp_path, qt):
    from job_server.settings import Settings
    from job_server.ui.dashboard import Dashboard

    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path)).save(config)
    board = Dashboard(config=config)
    board.timer.stop()
    try:
        board.long_span.setCurrentIndex(2)
        assert board.span[1] == "30 days" and board.metric_trends["cpu"].span_label == "30 days"
        assert not any(button.isChecked() for button in board.span_buttons.buttons())
        board._grow_span(board._opened + 3 * 3600)
        assert board.span[1] == "30 days", "A chosen span is kept"
        board.span_buttons.buttons()[4].click()
        assert board.span[1] == "24 h" and board.long_span.currentIndex() == 0
    finally:
        board.close()


def test_a_minimized_dashboard_asks_the_server_nothing(tmp_path, qt, monkeypatch):
    from job_server.settings import Settings
    from job_server.ui.dashboard import Dashboard

    config = tmp_path / "settings.json"
    Settings(data_dir=str(tmp_path)).save(config)
    board = Dashboard(config=config)
    board.timer.stop()
    try:
        asked = []
        monkeypatch.setattr(board, "task", lambda *args, **kwargs: asked.append(1))
        monkeypatch.setattr(board, "isMinimized", lambda: True)
        board.refresh()
        assert asked == [], "No request is started while minimized"
        monkeypatch.setattr(board, "isMinimized", lambda: False)
        board.refresh()
        assert asked == [1]
    finally:
        board.close()


def test_a_long_span_draws_at_most_two_points_a_pixel_and_keeps_peaks(qt):
    from job_server.ui.meters import Trend

    now = 1_000_000.0
    trend = Trend("%", 100, clock=lambda: now)
    trend.resize(200, 60)
    trend.set_span(24 * 3600, "24 h")
    samples = [(now - 86400 + 30 * step, 10.0) for step in range(2880)]
    samples[1500] = (samples[1500][0], 95.0)
    trend.set_samples(samples, gap=10**6)
    points = [point for _, _, point in trend._points() if point is not None]
    assert len(points) <= 2 * trend.width()
    assert 95.0 in [value for _, value, point in trend._points() if point is not None]

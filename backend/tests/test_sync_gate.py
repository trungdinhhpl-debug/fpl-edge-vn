"""Cổng đồng bộ của GitHub Actions — khoá luật quyết định, không cần mạng.

Lịch chạy mỗi giờ nhưng chỉ đồng bộ khi cần: sắp deadline, hoặc dữ liệu đã cũ.
Sai luật ở đây thì hoặc web cũ lúc chốt đội (lỗi đã đo: cũ tới 7 giờ), hoặc đồng
bộ 24 lượt/ngày và đốt sạch quota kèo.
"""
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

_PATH = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "should_sync.py"
_spec = importlib.util.spec_from_file_location("should_sync", _PATH)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

DL = datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc)


def _at(hours_before_deadline: float) -> datetime:
    return DL - timedelta(hours=hours_before_deadline)


def test_pre_deadline_runs_when_data_older_than_gap():
    now = _at(2.0)
    run, why = gate.decide(now, DL, now - timedelta(hours=2))
    assert run and "deadline" in why


def test_pre_deadline_skips_if_just_synced():
    now = _at(2.0)
    run, _ = gate.decide(now, DL, now - timedelta(hours=0.5))
    assert not run


def test_pre_deadline_window_is_bounded():
    # quá sớm: còn 10 giờ, dữ liệu mới 3 giờ -> chưa cần
    now = _at(10.0)
    assert gate.decide(now, DL, now - timedelta(hours=3))[0] is False
    # quá sát: còn 5 phút -> không cố chạy kẻo bản chụp rơi sau deadline
    now = _at(5 / 60)
    assert gate.decide(now, DL, now - timedelta(hours=3))[0] is False


def test_regular_cadence_when_stale():
    now = _at(40.0)
    assert gate.decide(now, DL, now - timedelta(hours=8))[0] is True
    assert gate.decide(now, DL, now - timedelta(hours=5))[0] is False


def test_unknown_data_time_only_runs_at_fallback_hours():
    """Render sập không được biến thành 24 lượt đồng bộ/ngày."""
    runs = 0
    start = datetime(2026, 12, 3, 0, 17, tzinfo=timezone.utc)
    for h in range(24):
        if gate.decide(start + timedelta(hours=h), DL, None)[0]:
            runs += 1
    assert runs == len(gate.FALLBACK_HOURS_UTC)


def test_no_deadline_off_season_still_has_cadence():
    now = datetime(2027, 6, 1, tzinfo=timezone.utc)
    assert gate.decide(now, None, now - timedelta(hours=9))[0] is True
    assert gate.decide(now, None, now - timedelta(hours=2))[0] is False

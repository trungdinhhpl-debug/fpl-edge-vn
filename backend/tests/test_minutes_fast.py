"""Tín hiệu phút "nhanh" (xp-0.18.0): trận gần nhất nặng ký cho vòng kế tiếp.

Giữ nguyên:
  * người vừa lên đá chính 2 trận liền được tin hơn hẳn ở bản nhanh;
  * người vừa bị cất khỏi đội hình bị hạ nhanh hơn;
  * đá chính mà rời sân trước 60' tính nửa lần; thiếu cờ thì như "≥ 60'";
  * mặc định (fast=False) không đổi hành vi cũ;
  * trộn nhanh/cũ theo khoảng cách vòng, và bản trộn vẫn bảo toàn suất.
"""
import pytest

from app.engine.xmins import (
    TEAM_START_SLOTS,
    blend_estimates,
    estimate_minutes,
    fast_weight,
    rebalance_team_starts,
    start_credit,
)

COMMON = dict(element_type=3, status="a", chance_of_playing=None)


def _est(mins, starts=None, fast=True):
    return estimate_minutes(
        **COMMON,
        season_starts=sum(starts) if starts else sum(1 for m in mins if m >= 60),
        season_minutes=sum(mins),
        team_matches_played=len(mins),
        recent_minutes=mins,
        recent_starts=starts,
        fast=fast,
    )


def test_new_starter_trusted_faster():
    # ghế 4 trận rồi đá chính trọn 2 trận (kiểu Grealish GW11–13)
    mins = [0, 0, 0, 0, 88, 90]
    starts = [0, 0, 0, 0, 1, 1]
    slow, fast = _est(mins, starts, fast=False), _est(mins, starts)
    assert fast.p_start > slow.p_start + 0.2
    assert fast.p_start > 0.6


def test_dropped_starter_falls_faster():
    mins = [90, 90, 90, 90, 90, 0]
    starts = [1, 1, 1, 1, 1, 0]
    slow, fast = _est(mins, starts, fast=False), _est(mins, starts)
    assert fast.p_start < slow.p_start - 0.15


def test_early_substitution_counts_half():
    assert start_credit(90, 1) == 1.0
    assert start_credit(70, 0) == 1.0          # vào sớm, đá ≥ 60' — như cách cũ
    assert start_credit(45, 1) == 0.5
    assert start_credit(45, 0) == 0.0
    assert start_credit(45, None) == 0.0       # thiếu cờ -> y như "≥ 60'"
    full = _est([90, 90, 90], [1, 1, 1])
    early = _est([90, 90, 50], [1, 1, 1])
    bench = _est([90, 90, 20], [1, 1, 0])
    assert bench.p_start < early.p_start < full.p_start


def test_missing_or_misaligned_flags_fall_back_to_60_minute_rule():
    mins = [90, 0, 55]
    no_flags = _est(mins, None)
    wrong_len = estimate_minutes(**COMMON, season_starts=1, season_minutes=145,
                                 team_matches_played=3, recent_minutes=mins,
                                 recent_starts=[1, 1], fast=True)
    assert no_flags.p_start == pytest.approx(wrong_len.p_start, abs=1e-3)


def test_default_is_unchanged_legacy_path():
    mins = [0, 0, 0, 90, 90]
    legacy = estimate_minutes(**COMMON, season_starts=2, season_minutes=180,
                              team_matches_played=5, recent_minutes=mins)
    explicit = _est(mins, [0, 0, 0, 1, 1], fast=False)
    assert legacy.p_start == explicit.p_start


def test_fast_weight_by_offset():
    assert fast_weight(1) == 1.0
    assert fast_weight(2) == 0.5
    assert fast_weight(3) == fast_weight(8) == 0.25
    assert fast_weight(0) == 1.0               # vòng đang diễn ra -> như vòng kế tiếp


def test_blend_keeps_team_totals():
    squads = {
        1: ([90, 90, 90], [1, 1, 1]), 2: ([0, 0, 90], [0, 0, 1]), 3: ([90, 90, 0], [1, 1, 0]),
        4: ([20, 0, 0], [0, 0, 0]), 5: ([90, 60, 90], [1, 1, 1]),
    }
    groups = {pid: "OUT" for pid in squads}
    targets = {"OUT": 3.0}
    fast = rebalance_team_starts({p: _est(*v) for p, v in squads.items()}, groups, targets)
    slow = rebalance_team_starts({p: _est(*v, fast=False) for p, v in squads.items()}, groups, targets)
    for lam in (0.0, 0.25, 0.5, 1.0):
        mixed = [blend_estimates(fast[p], slow[p], lam) for p in squads]
        assert sum(e.p_start for e in mixed) == pytest.approx(3.0, abs=0.02)
    half = blend_estimates(fast[2], slow[2], 0.5)
    assert half.p_start == pytest.approx((fast[2].p_start + slow[2].p_start) / 2, abs=1e-3)
    assert blend_estimates(fast[2], slow[2], 1.0) is fast[2]
    assert blend_estimates(fast[2], slow[2], 0.0) is slow[2]

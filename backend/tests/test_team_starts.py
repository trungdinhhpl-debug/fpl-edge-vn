"""Bảo toàn suất đá chính: mỗi trận mỗi đội đúng 11 người, 1 thủ môn.

Giữ nguyên:
  * sau khi chia lại, mỗi nhóm cộng đúng số suất của nhóm;
  * người chấn thương (0%) vẫn 0%; người gần chắc suất gần như không đổi;
  * suất thêm vào lấy từ phần "vào từ ghế" trước, P(ra sân) không giảm;
  * xMins khớp lại với P(đá chính)/P(vào sân) mới.
"""
import pytest

from app.engine.xmins import (
    E_MIN_START,
    E_MIN_SUB,
    MinutesEstimate,
    rebalance_team_starts,
    with_p_start,
)


def _est(p_start, p_sub=0.1, completion=0.9):
    return MinutesEstimate(
        xmins=p_start * E_MIN_START + p_sub * E_MIN_SUB, p_start=p_start, p_sub=p_sub,
        p_no_play=max(0.0, 1 - p_start - p_sub), p_60_plus=p_start * completion,
        confidence="Medium", ci_low=0.0, ci_high=90.0, reason="test",
    )


def test_groups_sum_to_targets_and_injured_stay_out():
    ps = {1: 0.95, 2: 0.6, 3: 0.3, 4: 0.0, 5: 0.1, 10: 0.85, 11: 0.05}
    ests = {pid: _est(p) for pid, p in ps.items()}
    group = {pid: ("GK" if pid >= 10 else "OUT") for pid in ps}
    out = rebalance_team_starts(ests, group, {"GK": 1.0, "OUT": 3.0})

    assert sum(out[p].p_start for p in (1, 2, 3, 4, 5)) == pytest.approx(3.0, abs=0.01)
    assert sum(out[p].p_start for p in (10, 11)) == pytest.approx(1.0, abs=0.01)
    assert out[4].p_start == 0.0                      # chấn thương vẫn ngoài
    # người chắc suất nhích ít, nhóm giữa nhích nhiều
    assert out[1].p_start - 0.95 < out[2].p_start - 0.6
    assert out[2].p_start > 0.6 and out[3].p_start > 0.3


def test_sum_above_target_is_pulled_down():
    ests = {i: _est(0.9) for i in range(4)}
    out = rebalance_team_starts(ests, {i: "OUT" for i in ests}, {"OUT": 3.0})
    assert sum(e.p_start for e in out.values()) == pytest.approx(3.0, abs=0.01)


def test_group_without_target_untouched():
    ests = {1: _est(0.4), 2: _est(0.5)}
    out = rebalance_team_starts(ests, {1: "X", 2: "Y"}, {"X": 0.9})
    assert out[2] == ests[2]
    assert out[1].p_start == pytest.approx(0.9, abs=0.01)


def test_with_p_start_takes_from_bench_share_first():
    e = _est(0.4, p_sub=0.3)
    up = with_p_start(e, 0.6)
    assert up.p_start == pytest.approx(0.6)
    assert up.p_sub == pytest.approx(0.1)             # P(ra sân) giữ 0.7
    assert up.p_no_play == pytest.approx(0.3)
    assert up.xmins == pytest.approx(0.6 * E_MIN_START + 0.1 * E_MIN_SUB, abs=0.05)
    assert up.p_60_plus == pytest.approx(0.6 * 0.9, abs=0.001)

    over = with_p_start(e, 0.8)                        # vượt P(ra sân) cũ
    assert over.p_sub == 0.0 and over.p_no_play == pytest.approx(0.2)

    down = with_p_start(e, 0.2)                        # bớt suất -> thành vào từ ghế
    assert down.p_sub == pytest.approx(0.5) and down.p_no_play == pytest.approx(0.3)

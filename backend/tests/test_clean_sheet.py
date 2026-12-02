"""Sạch lưới & trừ điểm thủng lưới (xp-0.16.0).

Giữ ba điều (đo 02/12/2026: mô hình 0.346 vs thật 0.446 điểm/người/trận):
  * λ bất định -> âm nhị thức: P(0) lớn hơn e^−λ, và về Poisson khi k lớn;
  * chỉ đếm bàn thua lúc cầu thủ CÒN TRÊN SÂN — người rời sân sớm sạch lưới nhiều hơn;
  * Monte Carlo rút cùng phân phối và cùng phần trận nên trung bình khớp xP.
"""
import math

import numpy as np
import pytest

from app.engine.montecarlo import MCPlayer, simulate_fixture
from app.engine.xpoints import (
    CS_LAMBDA_SHAPE,
    clean_sheet_probability,
    cs_exposure,
    expected_conceded_pairs,
    expected_points,
)

COMMON = dict(
    minutes_season=900, xg_season=0.5, xa_season=1.0, saves_season=0, dc_season=60,
    yellow_season=0, red_season=0, bps_season=200, penalties_order=None,
    lam_team_goals=1.4, team_avg_gf=1.4,
)


def _nb_pmf(x, mu, k):
    p = k / (k + mu)
    return math.gamma(x + k) / (math.gamma(k) * math.factorial(x)) * p ** k * (1 - p) ** x


def test_clean_sheet_probability_shape():
    lam = 1.4
    assert clean_sheet_probability(lam, k=1e7) == pytest.approx(math.exp(-lam), rel=1e-5)
    assert clean_sheet_probability(lam) > math.exp(-lam)          # λ bất định
    assert clean_sheet_probability(lam, exposure=0.75) > clean_sheet_probability(lam)
    assert clean_sheet_probability(0.0) == 1.0


def test_conceded_pairs_match_brute_force():
    mu, k = 1.6, CS_LAMBDA_SHAPE
    brute = sum((x // 2) * _nb_pmf(x, mu, k) for x in range(80))
    assert expected_conceded_pairs(mu) == pytest.approx(brute, rel=1e-6)
    assert expected_conceded_pairs(mu, exposure=0.5) < expected_conceded_pairs(mu)


def test_early_substitute_gets_more_clean_sheet_than_full_match():
    """Tiền vệ hay bị thay phút ~70: phần trận trên sân < 1 nên P(sạch lưới) của
    riêng anh ta cao hơn của cả đội. Số hiển thị (`clean_sheet_prob`) vẫn là của đội."""
    mid = expected_points(element_type=3, xmins=70.0, p_start=0.9, p_appear=0.95,
                          p_60_plus=0.8, lam_conceded=1.3, **COMMON)
    full = expected_points(element_type=3, xmins=88.0, p_start=0.98, p_appear=0.99,
                           p_60_plus=0.95, lam_conceded=1.3, **COMMON)
    assert mid.components["cs_exposure"] < 0.9 < full.components["cs_exposure"] + 0.1
    assert mid.components["cs_prob"] > full.components["cs_prob"]
    assert mid.clean_sheet_prob == pytest.approx(clean_sheet_probability(1.3), abs=1e-3)
    assert cs_exposure(70.0, 0.9, 0.95) == pytest.approx(mid.components["cs_exposure"], abs=1e-4)


@pytest.mark.parametrize("xmins,p_start,p_appear,p60", [(88.0, 0.98, 0.99, 0.95),
                                                       (66.0, 0.85, 0.95, 0.7)])
def test_monte_carlo_clean_sheet_and_conceded_match_analytic(xmins, p_start, p_appear, p60):
    bd = expected_points(element_type=2, xmins=xmins, p_start=p_start, p_appear=p_appear,
                         p_60_plus=p60, lam_conceded=1.5, **COMMON)
    p = MCPlayer(
        player_id=1, element_type=2, p_start=p_start, p_sub=p_appear - p_start,
        p_60_plus=p60, share_goal=0.0, share_assist=0.0, saves90=0.0,
        dc_hit_prob=0.0, yellow90=0.0, bonus_base=0.0,
        cs_exposure=bd.components["cs_exposure"],
    )
    comps: dict = {}
    simulate_fixture([p], 1.4, 1.5, 120000, np.random.default_rng(11), collect=comps)
    assert comps[1]["clean_sheet"] == pytest.approx(bd.clean_sheet, abs=0.015)
    # `bd.negative` gồm cả thẻ phạt (tỷ lệ co về prior ≠ 0) — so riêng phần thủng lưới
    conceded_ev = -expected_conceded_pairs(1.5, bd.components["cs_exposure"]) * p60
    assert comps[1]["conceded"] == pytest.approx(conceded_ev, abs=0.015)

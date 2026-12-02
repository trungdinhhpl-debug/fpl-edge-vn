"""DefCon (xp-0.15.0): xác suất VƯỢT NGƯỠNG tính trong từng kịch bản phút.

Ba điều cần giữ (đo 02/12/2026: bản cũ cho 0.069 điểm/người/trận, thật 0.212):
  * đuôi tính TRONG từng kịch bản rồi mới cộng — không lấy phút trung bình trước;
  * phân phối âm nhị thức đúng toán, và về Poisson khi độ phân tán lớn;
  * Monte Carlo rút theo đúng hai xác suất kịch bản nên trung bình khớp xP.
"""
import math

import numpy as np
import pytest

from app.engine.montecarlo import MCPlayer, simulate_fixture
from app.engine.xpoints import (
    _nb_ge_k,
    _poisson_ge_k,
    defcon_scenarios,
    expected_points,
)

COMMON = dict(
    minutes_season=900, xg_season=0.5, xa_season=1.0, saves_season=0,
    yellow_season=2, red_season=0, bps_season=200, penalties_order=None,
    lam_team_goals=1.4, lam_conceded=1.3, team_avg_gf=1.4,
)


def test_nb_matches_brute_force_and_tends_to_poisson():
    mu, k, r = 7.5, 10, 5.0
    p = r / (r + mu)
    brute = 1 - sum(
        math.gamma(i + r) / (math.gamma(r) * math.factorial(i)) * p ** r * (1 - p) ** i
        for i in range(k)
    )
    assert _nb_ge_k(mu, k, r) == pytest.approx(brute, rel=1e-9)
    assert _nb_ge_k(mu, k, 1e6) == pytest.approx(_poisson_ge_k(mu, k), abs=1e-4)
    # đuôi dày hơn Poisson khi trung bình nằm dưới ngưỡng
    assert _nb_ge_k(mu, k, 5.0) > _poisson_ge_k(mu, k)
    assert _nb_ge_k(0.0, 10) == 0.0


def test_scenarios_reproduce_xmins():
    for xmins, ps, pa in ((80.0, 0.9, 0.97), (40.0, 0.4, 0.8), (15.0, 0.0, 0.6)):
        m_start, m_sub, p_sub = defcon_scenarios(xmins, ps, pa)
        assert ps * m_start + p_sub * m_sub == pytest.approx(xmins, abs=1e-6)
        assert p_sub == pytest.approx(pa - ps)


def test_tail_is_taken_per_scenario_not_on_mean_minutes():
    """Hậu vệ 9 hành động/90, đá chính 80%: lấy phút TB rồi tính đuôi cho ~6%,
    tính trong kịch bản đá chính rồi nhân 0.8 cho ~14% — lỗi chính của bản cũ."""
    bd = expected_points(element_type=2, dc_season=90, xmins=72.0, p_start=0.8,
                         p_appear=0.9, p_60_plus=0.75, **COMMON)
    c = bd.components
    m_start, m_sub, p_sub = defcon_scenarios(72.0, 0.8, 0.9)
    assert bd.defcon == pytest.approx(
        2 * (0.8 * c["dc_hit_if_start"] + p_sub * c["dc_hit_if_sub"]), abs=2e-3
    )
    old = 2 * _poisson_ge_k(c["dc90"] * 72.0 / 90.0, 10)
    assert bd.defcon > 1.5 * old


def test_defensive_midfielder_is_no_longer_pulled_to_the_prior():
    """Tiền vệ 12 hành động/90 sau 900 phút: co 270 phút giữ phần lớn tỷ lệ riêng."""
    bd = expected_points(element_type=3, dc_season=120, xmins=85.0, p_start=0.95,
                         p_appear=0.97, p_60_plus=0.9, **COMMON)
    assert bd.components["dc90"] > 10.5
    assert bd.defcon > 0.5          # ~ 0.95 × P(≥12 | ~11) × 2


def test_monte_carlo_defcon_matches_analytic():
    bd = expected_points(element_type=2, dc_season=95, xmins=70.0, p_start=0.75,
                         p_appear=0.92, p_60_plus=0.7, **COMMON)
    c = bd.components
    p = MCPlayer(
        player_id=1, element_type=2, p_start=0.75, p_sub=0.17, p_60_plus=0.7,
        share_goal=0.0, share_assist=0.0, saves90=0.0,
        dc_hit_prob=c["dc_hit_if_start"], dc_hit_prob_sub=c["dc_hit_if_sub"],
        yellow90=0.0, bonus_base=0.0,
    )
    comps: dict = {}
    simulate_fixture([p], 1.4, 1.3, 60000, np.random.default_rng(7), collect=comps)
    assert comps[1]["defcon"] == pytest.approx(bd.defcon, abs=0.01)
    assert c["dc_hit_if_sub"] > 0       # người vào thay cũng có phần, MC phải rút

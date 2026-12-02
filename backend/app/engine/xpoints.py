"""Expected points model (spec §7), decomposed by scoring component.

xP = appearance + goals + assists + clean_sheet + saves + bonus + defcon
     - cards - conceded

All rates are per-90 from season data, shrunk toward position priors
(Bayesian shrinkage) to avoid over-rating small samples, then scaled by
expected minutes and the specific fixture's difficulty.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from app import bps_rules as bps_mod
from app import scoring as scoring_mod
from app.engine import bonus as bonus_mod
from app.engine import penalties as pen_mod
from app.scoring import RULES

# per-90 position priors (league-ish) used for shrinkage of small samples
PRIOR_XG90 = {1: 0.0, 2: 0.05, 3: 0.15, 4: 0.35}
PRIOR_XA90 = {1: 0.0, 2: 0.06, 3: 0.14, 4: 0.12}
PRIOR_DC90 = {1: 0.0, 2: 8.0, 3: 6.0, 4: 3.0}   # defensive contribution actions/90

# Bốn prior dưới đây là **trung vị đo trên chính dữ liệu FPL** của nhóm đá từ 900
# phút (GK n=19, DEF n=98, MID n=126, FWD n=24), không phải số chọn tay.
#
# Vì sao chúng phải tồn tại: mọi tỷ lệ per-90 ở đây có dạng `tổng_mùa / (phút/90)`,
# nên với cỡ mẫu bé nó nổ. Một cầu thủ trẻ **đá đúng 1 phút và có 3 BPS** cho ra
# `bps90 = 270` — trong khi người dẫn đầu giải thật sự chỉ ở mức 29.6. Đưa số đó
# vào `standalone_bonus`, vốn có số mũ 1.99, thì anh ta nhận **1.91 điểm bonus mỗi
# trận** trong khi Gabriel (đá chính, 724 BPS cả mùa) nhận 0.41 — gấp 4.6 lần.
# `xg90`/`xa90`/`dc90` vốn đã được `_shrink()` bảo vệ; bốn tỷ lệ này thì chưa, và
# đó là toàn bộ khác biệt.
PRIOR_BPS90 = {1: 15.0, 2: 14.9, 3: 18.0, 4: 19.2}
PRIOR_SAVES90 = {1: 2.86, 2: 0.0, 3: 0.0, 4: 0.0}
PRIOR_YC90 = {1: 0.075, 2: 0.172, 3: 0.174, 4: 0.127}
# Thẻ đỏ: trung vị của cả bốn vị trí đều bằng 0 (thẻ đỏ quá hiếm để trung vị bắt
# được). Prior 0 ở đây là con số ĐO ĐƯỢC, không phải chỗ trống chưa điền.
PRIOR_RC90 = {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}

SHRINK_MINUTES = 540.0   # ~6 full matches before season data dominates prior

# ---- kiến tạo: xA của Opta KHÔNG phải kiến tạo của FPL ------------------------
# FPL trao kiến tạo rộng hơn Opta (bóng bật ra, cú sút bị cản, kiếm 11m…), nên tổng
# kiến tạo FPL cao hơn tổng xA một cách HỆ THỐNG — đo trên toàn giải:
#   2023/24 1.42 · 2024/25 1.37 · 2025/26 1.38 · 2026/27 (7 vòng) 1.48 kiến tạo/xA,
#   tức ~0.90–0.95 kiến tạo mỗi bàn, trong khi xA chỉ ~0.63 mỗi xG.
# Engine cũ chia kiến tạo theo xA rồi chuẩn hoá cùng hệ số với bàn thắng, nên tổng
# kiến tạo của một đội ra ~0.63λ thay vì ~0.92λ: mọi cầu thủ thiếu ~30% điểm kiến
# tạo. Hai số dưới đây là MỨC DỰ PHÒNG; engine đo lại tại chỗ từ DB mỗi lần chạy.
FALLBACK_ASSIST_XA_RATIO = 1.39
FALLBACK_ASSISTS_PER_GOAL = 0.92

# Trọng số của số kiến tạo THẬT trong tỷ lệ kiến tạo của cầu thủ — ĐO ĐƯỢC.
# Backtest rolling-origin 2024/25 + 2025/26 (20 709 lượt cầu thủ-vòng, dự báo vòng N
# chỉ bằng dữ liệu trước N): chỉ hiệu chỉnh xA theo tỷ lệ mùa trước giảm deviance
# Poisson 1.83%; trộn thêm 20% kiến tạo thật giảm 2.31% (khoảng tin cậy 95% theo cầu
# thủ hoàn toàn về phía cải thiện), 10%: 2.17%, 30%: 2.28%, 50%: 1.72%.
# Làm y hệt cho BÀN THẮNG thì không có gì: tốt nhất −0.07% với khoảng tin cậy chứa 0,
# nên bàn thắng vẫn chỉ theo xG — dứt điểm vượt xG trong vài chục trận là nhiễu.
ASSIST_ACTUAL_WEIGHT = 0.2


@dataclass
class XPBreakdown:
    xp: float
    appearance: float
    goals: float
    assists: float
    clean_sheet: float
    saves: float
    bonus: float
    defcon: float
    negative: float
    # probabilities for UI
    goal_prob: float
    assist_prob: float
    clean_sheet_prob: float
    components: dict = field(default_factory=dict)


def _shrink(rate: float, prior: float, minutes: float, k: float = SHRINK_MINUTES) -> float:
    w = minutes / (minutes + k)
    return w * rate + (1 - w) * prior


# Mốc bàn thua mỗi đội mỗi trận, dùng làm gốc cho hệ số defcon. Giữ bằng mốc của
# `shot_adj` (số cú cứu thua) để hai hệ số cùng nói về một thứ: sức ép phải chống.
DEFCON_LAMBDA_REF = 1.3

# ĐỘ CO GIÃN của hành động phòng ngự theo bàn thua kỳ vọng — ĐO ĐƯỢC, không đặt.
#
# Trực giác nói nên dùng dạng tỷ lệ thuận như `shot_adj`; số liệu nói ngược lại.
# Đo trên 272 cầu thủ đá ≥900 phút mùa 2025/26 (`player_season_history`), bằng hai
# cách cho cùng một câu trả lời:
#
#   * hồi quy log-log defcon/90 theo bàn-thua/90: độ dốc +0.177 (DEF, n=99),
#     +0.145 (MID, n=129), +0.059 (FWD, n=25) — và R² chỉ 0.004–0.024;
#   * so tứ phân vị: nhóm thủng lưới nhiều nhất nhận **×1.77** bàn thua so với
#     nhóm ít nhất, nhưng chỉ làm **×1.04** hành động phòng ngự (DEF) và ×1.06
#     (MID).
#
# Nói cách khác: đội yếu thủng lưới gần gấp đôi, nhưng hậu vệ của họ gần như không
# tắc bóng/phá bóng nhiều hơn. Dùng số mũ 1.0 sẽ đẩy defcon lệch ±80% trong khi
# thực tế chỉ ±4%, tức lấy một cột đang SAI VÌ BẤT ĐỘNG đổi thành một cột SAI VÌ
# quá nhạy.
#
# Giới hạn của phép đo, khai ra: nó là so sánh GIỮA các cầu thủ ở các đội khác
# nhau, không phải cùng một cầu thủ qua các đối thủ khác nhau — thứ thực sự cần.
# Đo được điều đó cần dữ liệu từng trận, tức `player_gameweek_stats`, bảng vừa mới
# bắt đầu tích. Xem lại sau vài chục vòng.
DEFCON_ELASTICITY = 0.15


# ---- DefCon: xác suất VƯỢT NGƯỠNG, không phải số hành động trung bình ----------
# Đo 02/12/2026 trên 3.763 dự báo đóng băng (GW1–12): mô hình cho 0.069 điểm
# DefCon mỗi người mỗi trận, thật là 0.212 — thấp GẤP BA (MID gấp bảy). Backtest
# trên `/event/{gw}/live/` GW3–12 (chỉ dùng thông tin trước mỗi vòng) tách ra ba
# nguyên nhân, xếp theo độ lớn:
#
#   1. Lấy phút TRUNG BÌNH (gồm cả khả năng không ra sân) rồi mới tính đuôi. Ngưỡng
#      10/12 nằm ở đuôi lồi nên trung bình trước rồi đuôi sau luôn thấp hơn đuôi
#      của từng kịch bản rồi mới trung bình: DEF 6.8% -> 9.7% (thật 10.9%).
#   2. Poisson có đuôi quá mỏng: số hành động mỗi trận phân tán hơn Poisson, và
#      tỷ lệ/90 của cầu thủ bản thân cũng chỉ là ước lượng. Âm nhị thức r=5 khớp
#      tổng ở cả DEF (11.0% vs 10.9%) lẫn MID (3.7% vs 4.3%).
#   3. Co về prior vị trí quá mạnh: tiền vệ phòng ngự 12/90 bị kéo về 6/90. Co
#      270 phút (thay 540) cho log-loss tốt nhất trong lưới đã thử.
# Log-loss: DEF 0.440 -> 0.311, MID 0.270 -> 0.151. Script: defcon_backtest.py
# (scratchpad phiên 02/12/2026), lưới {Poisson, NB r=12/8/5} × {540, 360, 270}.
DEFCON_NB_DISPERSION = 5.0
DC_SHRINK_MINUTES = 270.0
DEFCON_SUB_MINUTES = 20.0


def _nb_ge_k(mu: float, k: int, r: float = DEFCON_NB_DISPERSION) -> float:
    """P(X >= k) với X ~ Âm nhị thức trung bình `mu`, phương sai mu + mu²/r."""
    if mu <= 0 or k <= 0:
        return 0.0 if k > 0 else 1.0
    p = r / (r + mu)
    pmf = p ** r
    cdf = 0.0
    for i in range(k):
        cdf += pmf
        pmf *= (i + r) / (i + 1) * (1.0 - p)
    return max(0.0, min(1.0, 1.0 - cdf))


# ---- Sạch lưới / thủng lưới: λ BẤT ĐỊNH và chỉ tính lúc cầu thủ CÒN TRÊN SÂN ----
# Đo 02/12/2026 (xp-0.15.0): sạch lưới mô hình 0.346 vs thật 0.446 điểm/người/trận,
# trong khi λ thủng lưới cấp đội KHÔNG lệch (1.45 vs 1.40 bàn, 1.50 xGA; 240 trận-
# đội GW1–12, λ đóng băng lấy lại từ `player_projections`). Hai nguyên nhân:
#
#   1. λ trước trận chỉ là ước lượng; P(0 bàn) = E[e^−Λ] > e^−E[Λ] (lồi). Coi
#      Λ ~ Gamma(k, λ/k) thì số bàn thua ~ âm nhị thức: P(0) = (k/(k+λ))^k.
#      Thủ môn đá đủ trận: thật 28.3%, Poisson 25.2%, k=6 cho 28.9%.
#   2. FPL chỉ tính bàn thua KHI CẦU THỦ CÒN TRÊN SÂN. Tiền vệ rời sân phút 60–74
#      sạch lưới 37.9%, engine cũ cho 24.9% (như đá đủ 90'). Tỉa bàn thua theo
#      phần trận ở trên sân (tỉa âm nhị thức vẫn là âm nhị thức, cùng k).
#
# Lưới {Poisson, k=16/10/8/6/4} × {cả trận, theo phút}: k=6 + theo phút cho log-loss
# 0.6199 -> 0.6055, sạch lưới GK/DEF/MID 0.289/0.298/0.325 (thật 0.283/0.297/0.345),
# điểm trừ thủng lưới DEF −0.485 (thật −0.476; cũ −0.497).
CS_LAMBDA_SHAPE = 6.0


def clean_sheet_probability(lam_conceded: float, exposure: float = 1.0,
                            k: float = CS_LAMBDA_SHAPE) -> float:
    """P(không thủng lưới trong phần trận `exposure` ∈ (0, 1]), λ bất định."""
    mu = max(lam_conceded, 0.0) * max(0.0, min(1.0, exposure))
    return (k / (k + mu)) ** k


def expected_conceded_pairs(lam_conceded: float, exposure: float = 1.0,
                            k: float = CS_LAMBDA_SHAPE, step: int = 2) -> float:
    """E[⌊X/step⌋] với X ~ âm nhị thức(λ·exposure, k) — số lần bị trừ điểm."""
    mu = max(lam_conceded, 0.0) * max(0.0, min(1.0, exposure))
    if mu <= 0:
        return 0.0
    total = 0.0
    for j in range(1, 60):
        p = _nb_ge_k(mu, j * step, k)
        total += p
        if p < 1e-9:
            break
    return total


def cs_exposure(xmins: float, p_start: float, p_appear: float) -> float:
    """Phần trận cầu thủ ở trên sân, BIẾT là đã đá đủ 60 phút (đá chính)."""
    if p_start <= 1e-6:
        return 1.0
    m_start, _, _ = minutes_scenarios(xmins, p_start, p_appear)
    return max(60.0, min(90.0, m_start)) / 90.0


def minutes_scenarios(xmins: float, p_start: float, p_appear: float) -> tuple[float, float, float]:
    """(phút nếu đá chính, phút nếu vào thay, P(vào thay)) khớp đúng `xmins`.

    xMins = p_start·m_start + p_sub·m_sub. Người vào thay đá ~20 phút; phần còn
    lại của xMins thuộc về kịch bản đá chính.
    """
    p_sub = max(0.0, p_appear - p_start)
    if p_start <= 1e-6:
        m_sub = xmins / p_sub if p_sub > 1e-6 else 0.0
        return 0.0, min(m_sub, 45.0), p_sub
    m_sub = DEFCON_SUB_MINUTES
    m_start = (xmins - p_sub * m_sub) / p_start
    return max(30.0, min(95.0, m_start)), m_sub, p_sub


# tên cũ (xp-0.15.0), giữ cho mã gọi sẵn có
defcon_scenarios = minutes_scenarios


def _defcon_fixture_adj(lam_conceded: float) -> float:
    """Hành động phòng ngự phản ứng với sức ép — nhưng rất nhạt. Xem hằng số trên."""
    ratio = max(lam_conceded, 0.05) / DEFCON_LAMBDA_REF
    # Trần/sàn là lá chắn cho λ vô lý, KHÔNG phải một ràng buộc thường trực. Với số
    # mũ 0.15, dải λ thực tế 0.4–2.5 cho ra 0.84–1.10, nên sàn 0.85 sẽ cắt cụt
    # chính đầu dưới của quan hệ vừa đo được (Arsenal λ ≈ 0.44 rơi đúng vào đó).
    return min(1.20, max(0.80, ratio ** DEFCON_ELASTICITY))


def _poisson_at_least_one(lmbda: float) -> float:
    return 1.0 - math.exp(-max(lmbda, 0.0))


def _poisson_ge_k(lmbda: float, k: int) -> float:
    """P(X >= k) for Poisson(lambda)."""
    lmbda = max(lmbda, 1e-9)
    cdf = 0.0
    term = math.exp(-lmbda)
    for i in range(0, k):
        cdf += term
        term *= lmbda / (i + 1)
    return max(0.0, min(1.0, 1.0 - cdf))


def _expected_floor_div(lmbda: float, k: int, max_terms: int = 40) -> float:
    """E[ floor(X / k) ] với X ~ Poisson(lambda), dùng đẳng thức tổng đuôi.

        E[floor(X/k)] = Σ_{j≥1} P(X ≥ j·k)

    Cần thiết vì FPL đếm theo **mốc trọn**, không theo tỷ lệ: 1 điểm mỗi 3 lần cứu
    thua, −1 mỗi 2 bàn thua. Lấy `λ/k` cho ra số cao hơn thực tế — hai lần cứu thua
    được 0 điểm chứ không phải 0.67. Đo được trên GW1: thủ môn bị đội lên 0.297
    điểm mỗi vòng chỉ vì chỗ này, và Monte Carlo (vốn dùng floor) mới là bên đúng.
    """
    lmbda = max(lmbda, 0.0)
    if lmbda <= 0 or k <= 0:
        return 0.0
    total = 0.0
    for j in range(1, max_terms + 1):
        p = _poisson_ge_k(lmbda, j * k)
        total += p
        if p < 1e-9:
            break
    return total


def expected_points(
    *,
    element_type: int,
    minutes_season: int,
    xg_season: float,
    xa_season: float,
    saves_season: int,
    dc_season: float,
    yellow_season: int,
    red_season: int,
    bps_season: int,
    cbi_season: float = 0.0,
    # Mùa mà các tổng cả-mùa ở trên thực sự thuộc về. Trước vòng 1, FPL vẫn phát
    # tổng của mùa trước, nên nó KHÁC mùa đang chơi và BPS phải được quy đổi.
    # None = coi như cùng mùa với luật đang áp (không quy đổi).
    stats_season: str | None = None,
    # Suất bonus đã chia trong nội bộ trận đấu. None = không có ngữ cảnh cả trận.
    bonus_override: float | None = None,
    # Hệ số chuẩn hoá để tổng bàn/kiến tạo kỳ vọng của CẢ ĐỘI khớp λ của mô hình
    # sức mạnh đội. 1.0 = không chuẩn hoá (gọi lẻ, không có ngữ cảnh cả đội).
    team_goal_scale: float = 1.0,
    penalties_order: int | None,
    # Tỷ lệ bàn từ chấm 11m của MỘT đội trong MỘT trận, đo ở cấp giải vì cấp cầu
    # thủ không đủ mẫu. 0.0 = tắt hẳn phép tách penalty (hành vi trước đây, trừ
    # `pen_bump` vốn đã bị bỏ vì đếm hai lần).
    penalty_rate: float = 0.0,
    # Xác suất người đá 11m SỐ 1 của đội có mặt trên sân. Chỉ cần cho người số 2:
    # anh ta chỉ đá khi người số 1 vắng. None = suy từ chính cầu thủ đang tính.
    lead_taker_on_pitch: float | None = None,
    # from xMins model
    xmins: float,
    p_start: float,
    p_appear: float,
    p_60_plus: float,
    # from team strength for THIS fixture
    lam_team_goals: float,
    lam_conceded: float,
    team_avg_gf: float,
    # Nền bàn thắng của GIẢI (mỗi đội mỗi trận). Số 11m một đội được hưởng co giãn
    # theo λ của trận SO VỚI NỀN NÀY — đội tấn công yếu được ít 11m hơn. None = lấy
    # `team_avg_gf` làm mốc (gọi lẻ, không có ngữ cảnh giải).
    league_avg_goals: float | None = None,
    n_fixtures: int = 1,
    # Nền xG/xA per-90 của RIÊNG cầu thủ này, lấy từ mùa trước và đã kéo về prior
    # theo vị trí theo độ liên quan. None = không có nền lịch sử -> prior vị trí.
    prior_xg90: float | None = None,
    prior_xa90: float | None = None,
    # Số quả 11m cầu thủ ĐÃ ĐÁ trong đúng mẫu của `xg_season`. None = chưa biết ->
    # trừ 11m theo tỷ lệ trung bình như trước. Xem app/engine/penalties.py.
    pen_attempts_season: int | None = None,
    # True khi `prior_xg90` đã là xG BÓNG SỐNG (đã trừ số quả 11m thật của mùa
    # trước). False = prior là xG tổng, phải trừ theo tỷ lệ.
    prior_xg90_is_open_play: bool = False,
    # ---- kiến tạo (xem ASSIST_ACTUAL_WEIGHT) ----
    # Số kiến tạo FPL THẬT trong đúng mẫu của `xa_season`. None = không trộn.
    assists_season: int | None = None,
    # Kiến tạo FPL/90 của riêng cầu thủ ở mùa trước. None = suy từ prior xA.
    prior_a90: float | None = None,
    # Tỷ lệ kiến tạo FPL / xA của giải, quy xA về thang kiến tạo FPL. 1.0 = không
    # quy (hành vi cũ, cho lời gọi lẻ không có ngữ cảnh giải).
    assist_xa_ratio: float = 1.0,
    assist_actual_weight: float = 0.0,
    # Hệ số chuẩn hoá để tổng kiến tạo của ĐỘI khớp λ × kiến tạo mỗi bàn của giải.
    # None = dùng chung `team_goal_scale` như trước.
    team_assist_scale: float | None = None,
) -> XPBreakdown:
    pos = element_type
    rules = RULES
    mins90 = max(minutes_season, 1) / 90.0
    prior_xg_rate = PRIOR_XG90.get(pos, 0.1) if prior_xg90 is None else prior_xg90

    # per-90 underlying, shrunk toward prior
    #
    # Prior kéo về là nền của CHÍNH cầu thủ ở mùa trước khi có; thiếu thì mới rơi
    # về prior theo vị trí. Khác biệt chỉ lộ ra ở đầu mùa — đúng lúc `mins90` còn
    # bé nên trọng số nghiêng hẳn về prior — nhưng đúng lúc đó nó quyết định tất
    # cả: một tiền đạo 0.7 xG/90 và một tiền đạo 0.15 xG/90 không được phép cùng
    # xuất phát từ 0.35.
    xg90 = _shrink(xg_season / mins90, prior_xg_rate, minutes_season)
    # Tỷ lệ kiến tạo theo THANG KIẾN TẠO FPL: xA quy đổi bằng `assist_xa_ratio`, trộn
    # `assist_actual_weight` phần kiến tạo thật — ở CẢ mẫu mùa này lẫn nền mùa trước,
    # để hai phía được co về nhau cùng một thước đo.
    c, w_a = assist_xa_ratio, assist_actual_weight
    prior_xa_rate = PRIOR_XA90.get(pos, 0.1) if prior_xa90 is None else prior_xa90
    season_a = c * xa_season / mins90
    prior_a = c * prior_xa_rate
    if w_a > 0 and assists_season is not None:
        season_a = (1 - w_a) * season_a + w_a * assists_season / mins90
        prior_a = (1 - w_a) * prior_a + w_a * (prior_a if prior_a90 is None else prior_a90)
    xa90 = _shrink(season_a, prior_a, minutes_season)
    dc90 = _shrink(dc_season / mins90, PRIOR_DC90.get(pos, 4.0), minutes_season,
                   k=DC_SHRINK_MINUTES)
    # Bốn tỷ lệ này cũng phải co giãn theo cỡ mẫu như ba tỷ lệ trên. Không co giãn
    # thì `tổng_mùa / (phút/90)` nổ ở mẫu bé — xem chú thích ở PRIOR_BPS90.
    saves90 = (
        _shrink(saves_season / mins90, PRIOR_SAVES90.get(pos, 0.0), minutes_season)
        if pos == 1
        else 0.0
    )
    yc90 = _shrink(yellow_season / mins90, PRIOR_YC90.get(pos, 0.15), minutes_season)
    rc90 = _shrink(red_season / mins90, PRIOR_RC90.get(pos, 0.0), minutes_season)

    # fixture difficulty adjustment: scale attacking output by how this fixture's
    # expected team goals compares to the team's season average
    fixture_adj = 1.0
    if team_avg_gf > 0.1:
        fixture_adj = max(0.4, min(1.8, lam_team_goals / team_avg_gf))

    minutes_frac = xmins / 90.0  # already includes DGW multiplier via xmins

    # ---- chấm 11m tách khỏi bóng sống (xem app/engine/penalties.py) -----------
    # `pen_bump` cũ nhân thêm 12% cho người đá 11m số 1 và **đếm hai lần**: những
    # quả 11m anh ta đã đá vốn đã nằm trong `expected_goals` mà FPL phát ra. Giờ
    # phần penalty được TRỪ khỏi nền lịch sử rồi CỘNG LẠI như một thành phần riêng,
    # với độ co giãn theo độ khó trận thấp hơn — một quả 11m đáng 0.79 bàn dù đối
    # thủ là ai, nó không co lại khi gặp Man City như một pha dứt điểm bóng sống.
    # MỘT con số cho cả hai chiều: trừ khỏi nền lịch sử, rồi cộng lại như thành
    # phần riêng. Tính riêng mỗi phía một kiểu thì phần thừa/thiếu sẽ lặng lẽ chui
    # vào xG bóng sống.
    pen_rate90 = pen_mod.penalty_xg90(
        rate_per_team_match=penalty_rate,
        penalties_order=penalties_order,
        lead_taker_on_pitch=lead_taker_on_pitch,
    )
    season_known = pen_attempts_season is not None
    prior_known = prior_xg90 is not None and prior_xg90_is_open_play
    if not season_known and not prior_known:
        # Không biết số quả 11m thật ở mẫu nào: trừ theo tỷ lệ (hành vi cũ).
        xg90_open, pen_xg90 = pen_mod.split_open_play(xg90, pen_rate90)
    else:
        # Biết số quả thật: trừ ĐÚNG phần 11m đã xảy ra trong từng mẫu, rồi co giãn
        # trên xG bóng sống. Mẫu nào chưa biết thì mẫu đó vẫn trừ theo tỷ lệ — mỗi
        # mẫu được làm sạch bằng thông tin tốt nhất mà CHÍNH nó có.
        if season_known:
            season_open = (
                pen_mod.non_penalty_xg(xg_season, pen_attempts_season) / mins90
            )
        else:
            season_open = max(0.0, xg_season / mins90 - pen_rate90)
        prior_open = (
            prior_xg_rate if prior_known else max(0.0, prior_xg_rate - pen_rate90)
        )
        xg90_open = _shrink(season_open, prior_open, minutes_season)
        # Phần 11m kỳ vọng cộng lại ĐẦY ĐỦ theo `penalties_order`. Trần ở
        # `split_open_play` tồn tại vì phần trừ là ước đoán; ở đây phần trừ là số
        # đếm thật nên không còn gì để chặn — người được xếp đá 11m mà mẫu chưa có
        # quả nào vẫn có giá trị 11m thật ở các trận tới.
        pen_xg90 = pen_rate90
        xg90 = xg90_open + pen_xg90
    # 11m co giãn theo sức tấn công của trận so với nền GIẢI, không so với trung bình
    # của chính đội: mốc theo đội làm Hull và Man City cùng xuất phát từ một mức 11m.
    pen_ref = league_avg_goals if league_avg_goals and league_avg_goals > 0.1 else team_avg_gf
    attack_ratio = lam_team_goals / pen_ref if pen_ref and pen_ref > 0.1 else 1.0
    exp_pen_goals = pen_mod.fixture_scaled_penalty(pen_xg90, minutes_frac, attack_ratio)

    # ---- component EVs ----
    # Bàn thắng trong một trận là đại lượng BẢO TOÀN: tổng của cả đội phải bằng số
    # bàn kỳ vọng của đội (λ_team_goals), thứ mà mô hình sức mạnh đội đã ước lượng
    # từ kèo + xG. Nhân tỷ lệ per-90 của từng người rồi cộng lại KHÔNG tự thoả điều
    # đó — đo được trên GW1: tổng của Chelsea ra 162% λ, Man City 140%, còn Fulham
    # chỉ 57%. Nghĩa là tiền đạo đội mạnh bị thổi phồng và đội yếu bị dìm, một cách
    # hệ thống. `team_goal_scale` do projections.py tính cho từng trận để đóng lại
    # khoảng đó; Monte Carlo vốn đã bảo toàn (nó chia đúng tổng bàn đã rút), nên đây
    # cũng là chỗ hai đường tính lệch nhau.
    # Phần bóng sống co giãn đầy đủ theo độ khó trận; phần 11m đã co giãn yếu hơn
    # ở trên và KHÔNG nhân `minutes_frac` lần nữa (nó vốn đã tính theo xác suất có
    # mặt trên sân). Cả hai vẫn đi qua `team_goal_scale` để tổng của đội khớp λ.
    exp_goals = (
        xg90_open * minutes_frac * fixture_adj + exp_pen_goals
    ) * team_goal_scale
    exp_assists = xa90 * minutes_frac * fixture_adj * (
        team_goal_scale if team_assist_scale is None else team_assist_scale
    )

    goal_ev = exp_goals * rules.goal_points.get(pos, 4)
    assist_ev = exp_assists * rules.assist_points

    appearance_ev = p_60_plus * rules.points_play_60_plus + max(
        0.0, p_appear - p_60_plus
    ) * rules.points_play_under_60

    # clean sheet — cần 60'+ VÀ không thủng lưới lúc còn trên sân (xem
    # CS_LAMBDA_SHAPE). `cs_prob_team` là của cả đội, cả trận — con số hiển thị;
    # `cs_prob` là của chính cầu thủ, dùng cho điểm và BPS.
    exposure = cs_exposure(xmins, p_start, p_appear)
    cs_prob_team = clean_sheet_probability(lam_conceded)
    cs_prob = clean_sheet_probability(lam_conceded, exposure)
    cs_ev = cs_prob * p_60_plus * rules.clean_sheet_points.get(pos, 0)

    # saves (GK): +1 mỗi 3 lần cứu thua — theo MỐC TRỌN, không theo tỷ lệ.
    # `exp_saves / 3` cho hai lần cứu thua thành 0.67 điểm, trong khi luật cho 0.
    save_ev = 0.0
    if pos == 1:
        shot_adj = max(0.6, min(1.8, lam_conceded / 1.3))
        exp_saves = saves90 * minutes_frac * shot_adj
        save_ev = _expected_floor_div(exp_saves, rules.saves_per_point)

    # goals conceded penalty (GK/DEF): −1 mỗi 2 bàn, cũng theo mốc trọn. Một bàn
    # thua không mất điểm; `λ/2` thì trừ 0.5 và làm hậu vệ bị phạt oan.
    conceded_ev = 0.0
    if pos in rules.conceded_penalty_positions:
        # cùng phân phối và cùng phần trận trên sân với sạch lưới
        conceded_ev = (
            expected_conceded_pairs(lam_conceded, exposure)
            * rules.points_per_two_conceded
            * p_60_plus
        )

    # defensive contribution (2025/26)
    defcon_ev = 0.0
    dc_hit_start = dc_hit_sub = 0.0
    if pos in rules.defcon_positions:
        threshold = (
            rules.defcon_threshold_def if pos == 2 else rules.defcon_threshold_att
        )
        # Trước đây `exp_actions` không nhìn đối thủ, nên một hậu vệ ra ĐÚNG cùng
        # một xác suất defcon ở mọi vòng — gặp Man City hay gặp đội cuối bảng cũng
        # vậy. Hệ số phải theo λ BÀN THUA (sức ép phải chống đỡ), không phải
        # `fixture_adj` vốn xây trên λ bàn thắng của chính đội mình.
        rate90 = dc90 * _defcon_fixture_adj(lam_conceded)
        # Đuôi tính TRONG từng kịch bản phút rồi mới cộng theo xác suất kịch bản —
        # xem DEFCON_NB_DISPERSION về vì sao không lấy phút trung bình.
        m_start, m_sub, p_sub = minutes_scenarios(xmins, p_start, p_appear)
        dc_hit_start = _nb_ge_k(rate90 * m_start / 90.0, threshold)
        dc_hit_sub = _nb_ge_k(rate90 * m_sub / 90.0, threshold)
        defcon_ev = rules.defcon_points * (p_start * dc_hit_start + p_sub * dc_hit_sub)

    # bonus — from BPS/90 blended with attacking/CS involvement.
    # BPS mang từ mùa trước sang được quy về luật đang áp trước khi dùng: mùa
    # 2026/27 hạ BPS từ CBI (1 điểm/2 -> 1 điểm/3) nên tổng BPS cũ của trung vệ
    # phóng đại tiềm năng bonus của họ. Xem app/bps_rules.py.
    active_bps = scoring_mod.BPS_RULES
    bps_effective = bps_mod.equivalent_bps(
        bps=bps_season,
        cbi=cbi_season,
        saves=saves_season,
        minutes=minutes_season,
        from_rules=bps_mod.for_season(stats_season) if stats_season else active_bps,
        to_rules=active_bps,
    )
    bps90 = _shrink(
        bps_effective / mins90, PRIOR_BPS90.get(pos, 16.0), minutes_season
    )

    # Bonus là quỹ CỐ ĐỊNH 6 điểm mỗi trận chia cho 3 người có BPS cao nhất, nên
    # nó không tính được từ một cầu thủ đứng riêng. `bonus_override` là suất đã
    # chia trong nội bộ trận (do engine/bonus.allocate tính, gọi từ projections);
    # thiếu nó thì dùng dạng rời rạc đã khớp dữ liệu, kém hơn nhưng vẫn hiệu chuẩn.
    if bonus_override is not None:
        bonus_ev = min(rules.max_bonus, max(0.0, bonus_override))
    else:
        bonus_ev = bonus_mod.standalone_bonus(
            bps90=bps90, minutes_frac=minutes_frac, max_bonus=rules.max_bonus,
        )

    # cards
    card_ev = yc90 * minutes_frac * rules.yellow_card_points + rc90 * minutes_frac * rules.red_card_points

    # 11m hỏng: −2 điểm mỗi quả. Số quả suy từ CHÍNH phần 11m đã vào xP (sau chuẩn
    # hoá theo λ đội), nên cộng bàn và trừ quả hỏng nói về cùng những quả 11m.
    exp_pen_misses = pen_mod.expected_penalty_misses(exp_pen_goals * team_goal_scale)
    pen_miss_ev = exp_pen_misses * rules.penalty_miss_points

    negative = conceded_ev + card_ev + pen_miss_ev  # all are <= 0

    xp = (
        appearance_ev
        + goal_ev
        + assist_ev
        + cs_ev
        + save_ev
        + bonus_ev
        + defcon_ev
        + negative
    )

    return XPBreakdown(
        xp=round(xp, 3),
        appearance=round(appearance_ev, 3),
        goals=round(goal_ev, 3),
        assists=round(assist_ev, 3),
        clean_sheet=round(cs_ev, 3),
        saves=round(save_ev, 3),
        bonus=round(bonus_ev, 3),
        defcon=round(defcon_ev, 3),
        negative=round(negative, 3),
        goal_prob=round(_poisson_at_least_one(exp_goals), 3),
        assist_prob=round(_poisson_at_least_one(exp_assists), 3),
        clean_sheet_prob=round(cs_prob_team, 3),
        components={
            "xg90": round(xg90, 3),
            "xa90": round(xa90, 3),
            "dc90": round(dc90, 2),
            # P(vượt ngưỡng DefCon) TRONG từng kịch bản — Monte Carlo rút theo
            # đúng hai số này để trung bình của nó khớp `defcon` ở trên.
            "dc_hit_if_start": round(dc_hit_start, 5),
            "dc_hit_if_sub": round(dc_hit_sub, 5),
            "fixture_adj": round(fixture_adj, 3),
            "minutes_frac": round(minutes_frac, 3),
            "lam_team_goals": round(lam_team_goals, 3),
            "lam_conceded": round(lam_conceded, 3),
            # Nguyên liệu để chia quỹ bonus trong nội bộ trận đấu. Được trả ra đây
            # thay vì tính lại ở projections.py: hai bản sao của cùng phép tính là
            # hai chỗ có thể lệch nhau về sau.
            "bps90": round(bps90, 3),
            "xg90_open": round(xg90_open, 4),
            "exp_pen_goals": round(exp_pen_goals * team_goal_scale, 4),
            "exp_pen_misses": round(exp_pen_misses, 4),
            "pen_attack_ratio": round(attack_ratio, 3),
            "exp_goals": round(exp_goals, 4),
            "exp_assists": round(exp_assists, 4),
            # của chính cầu thủ (phần trận trên sân) — vào BPS và Monte Carlo
            "cs_prob": round(cs_prob, 4),
            "cs_prob_team": round(cs_prob_team, 4),
            "cs_exposure": round(exposure, 4),
            "p_60_plus": round(p_60_plus, 4),
        },
    )

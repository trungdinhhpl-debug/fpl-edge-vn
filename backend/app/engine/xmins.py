"""Expected minutes model (spec §6).

Outputs, per player per fixture:
  xmins, p_start, p_sub, p_no_play, p_60_plus, confidence, CI, main reason.

Inputs: season starts/minutes, recent per-GW minutes (if available), FPL
availability status + chance_of_playing_next_round, and fixture congestion
(double gameweeks add rotation risk).

xMins is treated as a first-class driver of xP — never a cosmetic label.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

E_MIN_START = 84.0     # avg minutes when a player starts
E_MIN_SUB = 20.0       # avg minutes when introduced from the bench
CONGESTION_PENALTY = 0.08   # rotation risk multiplier per extra fixture in a DGW

# Laplace smoothing for start/appearance rates. Without it, the first gameweek of
# a season yields absurd certainty: one start => 98% nailed, one benching => 0%
# chance of starting. PRIOR_GAMES acts as that many "imaginary" games at the
# baseline rate, so confidence grows only as real evidence accumulates.
PRIOR_GAMES = 2.0
PRIOR_START_RATE = 0.45
PRIOR_APPEAR_RATE = 0.60

# Số trận "ảo" khi cân tín hiệu trận gần đây với tỷ lệ cả mùa. Trọng số của phần
# gần đây là n/(n+k) chứ không phải một hằng số: với cửa sổ đầy (n=5) nó ra 0.625,
# tức gần đúng con số 0.6 vẫn dùng trước đây, nhưng với n=1 nó chỉ còn 0.25.
RECENT_SMOOTHING = 3.0

# ---- tín hiệu "nhanh" cho vòng sắp tới (xp-0.18.0) ---------------------------
# Đội hình đá chính rất "dính": trận gần nhất nói nhiều hơn hẳn 5 trận chia đều.
# Kiểm lại trên dự báo đóng băng GW2–12 mùa 2026/27 (n=5.430 lượt cầu thủ-vòng,
# chọn tham số trên GW4–8, thử trên GW9–12): 3 vòng gần nhất, trọng số giảm 0,2
# mỗi vòng lùi lại (1 ; 0,2 ; 0,04), làm mượt k=1 → log-loss P(đá chính) 0,386 →
# 0,356, Spearman xP từng vòng 0,404 → 0,438 (tốt hơn 10/11 vòng); nhóm vừa đổi vai
# trò (2 vòng cuối khác hẳn cả mùa) 0,19 → 0,31. Cùng lúc thử đếm "đá chính" bằng
# cờ `starts` thật của FPL thay cho "đá ≥ 60'": TỆ HƠN (0,386 → 0,395) — đá chính mà
# bị thay sớm thường báo trước việc mất chỗ (chấn thương, xoay tua). Cách tốt nhất
# là ở giữa: ≥ 60' tính 1, đá chính mà rời sân sớm tính 0,5. Thiếu cờ đá chính thì
# công thức tự rơi về đúng "≥ 60'".
FAST_RECENT_WINDOW = 3
FAST_RECENT_DECAY = 0.2
FAST_RECENT_SMOOTHING = 1.0
EARLY_OFF_START_CREDIT = 0.5
# Tín hiệu nhanh chỉ đúng cho vòng KẾ TIẾP. Đoán xa hơn (dùng lịch sử tới t−h để
# đoán vòng t) thì nó tệ hơn cách cũ từ h=3: người vừa bị cất một trận thường quay
# lại. Trộn p = λ·nhanh + (1−λ)·cũ, λ chọn theo log-loss trên GW7–12: h=1 → 1,
# h=2 → 0,5, h≥3 → 0,25 (h=3: 0,470 → 0,466; h=5: 0,502 → 0,499).
FAST_WEIGHT_BY_OFFSET = {1: 1.0, 2: 0.5}
FAST_WEIGHT_FAR = 0.25


def fast_weight(offset: int) -> float:
    """Trọng số của tín hiệu nhanh cho vòng cách vòng lập kế hoạch đầu tiên `offset−1` vòng."""
    return FAST_WEIGHT_BY_OFFSET.get(max(1, offset), FAST_WEIGHT_FAR)


def start_credit(minutes: int, started: int | None) -> float:
    """Một trận tính bao nhiêu "lần đá chính" cho tín hiệu nhanh."""
    if minutes >= 60:
        return 1.0
    return EARLY_OFF_START_CREDIT if started else 0.0

# Players at newly-promoted clubs have ZERO Premier League minutes, so the
# minutes-based rate above would rate every one of them at ~2% to start — i.e.
# the model would claim the club fields nobody. For those squads we fall back to
# expected role, ranked by FPL's own price within each position (price is set by
# FPL to reflect expected involvement). Clearly a weak signal: confidence is
# forced to Low and it is replaced by real minutes within a few gameweeks.
TYPICAL_STARTERS = {1: 1, 2: 4, 3: 4, 4: 2}   # GK, DEF, MID, FWD in a typical XI
# trong đội hình chính / cận kề / còn lại
ROLE_START_PROB = (0.62, 0.34, 0.12)
ROLE_APPEAR_BONUS = (0.10, 0.22, 0.16)        # thêm xác suất vào sân từ ghế
# Thủ môn gần như "được ăn cả": thủ môn số 2 hiếm khi ra sân, và cũng không được
# tung vào từ ghế dự bị như cầu thủ ngoài sân.
ROLE_START_PROB_GK = (0.62, 0.10, 0.03)
ROLE_APPEAR_BONUS_GK = (0.02, 0.01, 0.01)


@dataclass
class MinutesEstimate:
    xmins: float
    p_start: float
    p_sub: float
    p_no_play: float
    p_60_plus: float
    confidence: str
    ci_low: float
    ci_high: float
    reason: str


def _availability_multiplier(status: str, chance: int | None) -> tuple[float, str]:
    """Return (multiplier, reason) from FPL availability fields."""
    if status == "a":
        if chance is not None and chance < 100:
            return chance / 100.0, f"chance_of_playing {chance}%"
        return 1.0, ""
    if status == "d":  # doubtful
        return (chance / 100.0 if chance is not None else 0.5), "doubtful (flagged)"
    if status in ("i", "u", "n", "s"):  # injured / unavailable / not-in-squad / suspended
        label = {"i": "injured", "u": "unavailable", "n": "not in squad", "s": "suspended"}[status]
        return (chance / 100.0 if chance is not None else 0.0), label
    return 1.0, ""


# P(clears 60' | started) when we have no evidence either way. Most starters do.
DEFAULT_COMPLETION = 0.92
# A recent appearance of at least this many minutes is treated as a start.
LIKELY_START_MINUTES = 45


def _completion_rate(recent_minutes: list[int] | None, season_starts: int,
                     season_minutes: int) -> tuple[float, str]:
    """P(still on the pitch at 60' | started), per player.

    This used to be a flat 0.92 for everybody, which made any "substitution
    risk" derived from it the same constant for every player in the game —
    a number that looks like an insight but carries none. Two real signals:

      1. recent games he started — did he actually see 60'?
      2. season minutes per start — a regular hooked on 65' shows up here.

    Falls back to the flat rate only when neither exists, and says so, so the
    caller can label the difference instead of implying certainty.
    """
    if recent_minutes:
        started = [m for m in recent_minutes[-6:] if m >= LIKELY_START_MINUTES]
        if len(started) >= 3:
            rate = sum(1 for m in started if m >= 60) / len(started)
            # never fully 0 or 1 on a handful of games (Laplace-style smoothing)
            smoothed = (rate * len(started) + DEFAULT_COMPLETION) / (len(started) + 1)
            return min(0.98, max(0.30, smoothed)), "recent starts"

    if season_starts >= 3:
        # Slightly optimistic: season minutes include cameos off the bench, so
        # this over-credits players who both start and sub. Directionally right,
        # and only used when recent form is unavailable.
        mins_per_start = season_minutes / season_starts
        rate = 0.5 + (mins_per_start - 60) / 60
        return min(0.97, max(0.35, rate)), "season minutes per start"

    return DEFAULT_COMPLETION, "no data — league default"


def estimate_minutes(
    *,
    element_type: int,
    status: str,
    chance_of_playing: int | None,
    season_starts: int,
    season_minutes: int,
    team_matches_played: int,
    recent_minutes: list[int] | None = None,
    n_fixtures_this_gw: int = 1,
    no_pl_history: bool = False,
    role_rank: int | None = None,
    prior_reliability: float = 1.0,
    # Tỷ lệ đá chính nền cho RIÊNG cầu thủ này (từ mùa trước, đã kéo về mức nền
    # theo độ liên quan). None = không có nền lịch sử -> dùng hằng số toàn giải.
    prior_start_rate: float | None = None,
    # Cờ đá chính FPL từng trận, song song với `recent_minutes` (chỉ dùng khi
    # `fast=True`). None hoặc lệch độ dài -> coi như không có cờ.
    recent_starts: list[int] | None = None,
    # True = tín hiệu nhanh cho vòng kế tiếp (xem FAST_RECENT_*). Mặc định giữ
    # nguyên cách cũ để mọi chỗ gọi khác không đổi hành vi.
    fast: bool = False,
) -> MinutesEstimate:
    avail_mult, avail_reason = _availability_multiplier(status, chance_of_playing)

    # Reference number of games for rate calculations. In pre-season no current
    # fixtures are finished yet the cumulative FPL stats reflect the PRIOR full
    # season, so divide by ~38 — otherwise a player with 2 starts / 135 mins gets
    # treated as a nailed starter. Once the season is under way, use games played.
    games_ref = 38 if team_matches_played <= 0 else team_matches_played

    # Season start & appearance rates, smoothed toward a neutral prior so a
    # one-game sample can't read as certainty in either direction.
    #
    # `prior_reliability` < 1 means last season describes this player less well
    # (he changed club, or his manager did). Rather than discarding the sample,
    # replace the share we no longer believe with the positional baseline: at
    # reliability r, (1 - r) of last season's games are swapped for prior games.
    #
    # Scaling PRIOR_GAMES alone is far too weak a lever — 2 imaginary games
    # against a 38-game sample moved a transferred starter's p_start by two
    # percentage points, which is not "reducing the weight" in any real sense.
    # Tying the prior to the sample size makes the dilution actually bite:
    # a new signing drops from ~0.77 to ~0.66.
    rel = max(0.1, min(1.0, prior_reliability))
    prior_games = PRIOR_GAMES + games_ref * (1.0 - rel)
    # `PRIOR_START_RATE` là một hằng số cho TOÀN GIẢI. Giữa mùa nó vô hại vì dữ
    # liệu mùa này đã đè lên; ở vòng đầu thì prior CHÍNH LÀ câu trả lời, nên
    # Haaland và thủ môn số ba cùng xuất phát từ 0.45 và cùng về 65 phút. Nền
    # riêng của từng người lấy từ `player_season_history` — xem
    # `services/player_priors.py`.
    base_start = PRIOR_START_RATE if prior_start_rate is None else prior_start_rate
    start_rate = min(
        (season_starts + prior_games * base_start) / (games_ref + prior_games), 1.0
    )
    appearances = 0
    if recent_minutes:
        appearances = sum(1 for m in recent_minutes if m > 0)
    # crude appearance count if we lack per-GW data. ceil (not round) so that
    # a short cameo still counts as an appearance, and 0 minutes stays 0 —
    # otherwise an unused player looks identical to a regular substitute.
    est_appearances = max(appearances, math.ceil(season_minutes / 75.0))
    appear_rate = min(
        (est_appearances + prior_games * PRIOR_APPEAR_RATE) / (games_ref + prior_games), 1.0
    )

    # Không có phút Ngoại hạng nào (đội mới lên hạng, hoặc tân binh từ giải khác)
    # -> ước lượng theo vai trò dự kiến, xếp hạng bằng giá FPL trong từng vị trí,
    # thay vì tính tỷ lệ từ mẫu rỗng (vốn ra ~2% cho tất cả).
    #
    # `not any(...)` chứ không phải `not recent_minutes`: điều kiện muốn nói là
    # "chưa quan sát được phút nào", nhưng bản cũ đo bằng "danh sách rỗng" — đúng
    # chỉ vì `player_gameweek_stats` chưa từng có dữ liệu. Khi bảng đó được đổ,
    # một cầu thủ ngồi ngoài có `[0, 0]` chứ không còn rỗng, và nhánh này tắt mất
    # đúng nhóm nó được viết ra để phục vụ. Hai cách viết tương đương với nhóm
    # `season_minutes == 0`: tổng mùa bằng 0 thì mọi dòng từng vòng cũng bằng 0.
    # Thêm `prior_start_rate is None`: nhánh này là phương án CUỐI cho người ta
    # không biết gì về họ, và xếp hạng theo GIÁ là bằng chứng yếu nhất trong nhà.
    # Từ khi có `player_season_history`, một người 0 phút mùa này vẫn có thể có
    # 2217 phút mùa trước (Gyökeres) — dùng giá thay cho con số đó là vứt bằng
    # chứng tốt để giữ bằng chứng tồi.
    role_based = (
        role_rank is not None
        and season_minutes == 0
        and not any(recent_minutes or [])
        and prior_start_rate is None
    )
    if role_based:
        slots = TYPICAL_STARTERS.get(element_type, 4)
        tier = 0 if role_rank < slots else (1 if role_rank == slots else 2)
        probs = ROLE_START_PROB_GK if element_type == 1 else ROLE_START_PROB
        bonus = ROLE_APPEAR_BONUS_GK if element_type == 1 else ROLE_APPEAR_BONUS
        start_rate = probs[tier]
        appear_rate = min(0.95, start_rate + bonus[tier])

    # recent-form start signal (weight recent games higher)
    #
    # Trọng số theo CỠ MẪU, không phải 0.6 cố định. Với hằng số cũ, một trận duy
    # nhất mang 60% quyết định: đo trên dữ liệu thật vòng 1 mùa 2026/27, Gyökeres
    # ngồi ngoài đúng một trận rơi p_start 0.62 -> 0.248 (xMins 54 -> 22), còn
    # người đá trọn 90 phút một trận thì bật lên 74 phút. Trước đây lỗi này không
    # lộ ra chỉ vì `player_gameweek_stats` chưa bao giờ có dữ liệu, nên nhánh này
    # chưa từng chạy thật. Cùng tinh thần làm mượt Laplace đã dùng ở
    # `_completion_rate`: một trận là một trận, không phải một kết luận.
    if recent_minutes and fast:
        last = recent_minutes[-FAST_RECENT_WINDOW:]
        flags = (
            recent_starts[-FAST_RECENT_WINDOW:]
            if recent_starts is not None and len(recent_starts) == len(recent_minutes)
            else [None] * len(last)
        )
        n = len(last)
        ws = [FAST_RECENT_DECAY ** (n - 1 - i) for i in range(n)]   # trận gần nhất = 1
        sw = sum(ws)
        recent_start = sum(w_ * start_credit(m, s) for w_, m, s in zip(ws, last, flags)) / sw
        recent_appear = sum(w_ * (1.0 if m > 0 else 0.0) for w_, m in zip(ws, last)) / sw
        w = sw / (sw + FAST_RECENT_SMOOTHING)
        start_signal = w * recent_start + (1.0 - w) * start_rate
        appear_signal = w * recent_appear + (1.0 - w) * appear_rate
        sample_note = f"{n} recent games, latest weighted"
    elif recent_minutes:
        last = recent_minutes[-5:]
        recent_start = sum(1 for m in last if m >= 60) / len(last)
        recent_appear = sum(1 for m in last if m > 0) / len(last)
        w = len(last) / (len(last) + RECENT_SMOOTHING)
        start_signal = w * recent_start + (1.0 - w) * start_rate
        appear_signal = w * recent_appear + (1.0 - w) * appear_rate
        sample_note = f"{len(last)} recent games"
    else:
        start_signal = start_rate
        appear_signal = appear_rate
        sample_note = "season averages"

    p_start = min(0.985, max(0.0, start_signal * avail_mult))
    p_appear = min(0.99, max(p_start, appear_signal * avail_mult))
    p_sub = max(0.0, p_appear - p_start)
    p_no_play = max(0.0, 1.0 - p_start - p_sub)

    # double gameweek rotation risk for squad (non-nailed) players
    if n_fixtures_this_gw > 1 and p_start < 0.9:
        rot = CONGESTION_PENALTY * (n_fixtures_this_gw - 1)
        moved = p_start * rot
        p_start -= moved
        p_sub += moved * 0.5
        p_no_play = max(0.0, 1.0 - p_start - p_sub)

    xmins = p_start * E_MIN_START + p_sub * E_MIN_SUB
    xmins *= n_fixtures_this_gw  # a DGW roughly doubles the minutes on offer
    completion, completion_basis = _completion_rate(
        recent_minutes, season_starts, season_minutes
    )
    p_60_plus = p_start * completion

    # confidence
    if status != "a" and (chance_of_playing is None or chance_of_playing < 75):
        confidence = "Low"
    elif role_based:
        confidence = "Low"   # suy từ giá/vai trò, chưa có phút Ngoại hạng nào
    elif recent_minutes and len(recent_minutes) >= 4 and 0.15 < p_start < 0.9:
        confidence = "Medium"
    elif p_start >= 0.9 or p_start <= 0.05:
        confidence = "High"
    else:
        confidence = "Medium"

    spread = {"High": 8.0, "Medium": 16.0, "Low": 26.0}[confidence]
    ci_low = max(0.0, xmins - spread)
    ci_high = min(90.0 * n_fixtures_this_gw, xmins + spread)

    # main reason
    if avail_reason:
        reason = f"Availability: {avail_reason}"
    elif role_based:
        # Bỏ mệnh đề "Đội mới lên hạng": nhánh này chạy cho MỌI người chưa có phút
        # Ngoại hạng mùa này, nên nó dán nhãn thăng hạng lên cả cầu thủ của các câu
        # lạc bộ lâu đời (Gyökeres, Arsenal). Giữ lại phần đúng — cách ước lượng —
        # và không nói gì về câu lạc bộ.
        reason = "Ước lượng theo vai trò/giá, chưa có phút Ngoại hạng mùa này"
    elif n_fixtures_this_gw > 1:
        reason = f"Double gameweek ({n_fixtures_this_gw} fixtures); {sample_note}"
    elif p_start >= 0.9:
        reason = f"Nailed starter ({sample_note})"
    elif p_start <= 0.25:
        reason = f"Rotation/bench risk ({sample_note})"
    else:
        reason = f"Squad rotation possible ({sample_note})"

    return MinutesEstimate(
        xmins=round(xmins, 1),
        p_start=round(p_start, 3),
        p_sub=round(p_sub, 3),
        p_no_play=round(p_no_play, 3),
        p_60_plus=round(p_60_plus, 3),
        confidence=confidence,
        ci_low=round(ci_low, 1),
        ci_high=round(ci_high, 1),
        reason=reason,
    )


# ------------------------------------------------- bảo toàn suất đá chính ----
# Mỗi trận mỗi đội có ĐÚNG 11 người đá chính, 1 trong số đó là thủ môn. Mô hình
# trên chấm từng cầu thủ một nên không biết điều đó: đo GW14 mùa 2026/27, tổng
# P(đá chính) mỗi đội chỉ 9,92 (Sunderland 7,83), và qua 12 vòng nhóm nào cũng đá
# chính nhiều hơn mô hình nói (91% → 93%, 67% → 72%, 34% → 40%, 13% → 20%). Khi
# một người chấn thương, suất của anh ta biến mất thay vì sang người thay thế.
START_CAP = 0.985
TEAM_START_SLOTS = {"GK": 1.0, "OUT": 10.0}   # người đá chính mỗi trận


def _logit(p: float) -> float:
    return math.log(p / (1.0 - p))


def _shift(ps: list[float], target: float, cap: float = START_CAP) -> list[float]:
    """Cộng cùng một hằng số c vào logit mọi p > 0 sao cho Σ min(cap, σ(logit p + c)) = target.

    p = 0 (chấn thương, treo giò, đã rời đội) giữ nguyên 0. Người gần chắc suất
    gần như không đổi; nhóm xoay tua ở giữa nhận phần lớn phần thiếu — đúng nơi
    suất bị bỏ trống thật sự đi tới.
    """
    live = [min(max(p, 1e-6), cap) for p in ps if p > 0]
    if not live:
        return list(ps)
    target = min(target, cap * len(live) - 1e-6)

    def total(c: float) -> float:
        return sum(min(cap, 1.0 / (1.0 + math.exp(-(_logit(p) + c)))) for p in live)

    lo, hi = -20.0, 20.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if total(mid) < target:
            lo = mid
        else:
            hi = mid
    c = 0.5 * (lo + hi)
    return [
        0.0 if p <= 0 else min(cap, 1.0 / (1.0 + math.exp(-(_logit(min(max(p, 1e-6), cap)) + c))))
        for p in ps
    ]


def with_p_start(est: MinutesEstimate, p_start: float) -> MinutesEstimate:
    """Ước lượng phút với P(đá chính) mới; P(ra sân) giữ nguyên trừ khi bị vượt.

    Suất đá chính thêm vào lấy từ phần "vào sân từ ghế" trước, rồi mới từ phần
    "không ra sân". P(đủ 60') đổi theo cùng tỷ lệ hoàn thành trận của người đó.
    """
    p_start = min(START_CAP, max(0.0, p_start))
    p_appear = max(est.p_start + est.p_sub, p_start)
    p_sub = max(0.0, p_appear - p_start)
    completion = est.p_60_plus / est.p_start if est.p_start > 0 else DEFAULT_COMPLETION
    xmins = p_start * E_MIN_START + p_sub * E_MIN_SUB
    shift = xmins - est.xmins
    return MinutesEstimate(
        xmins=round(xmins, 1),
        p_start=round(p_start, 3),
        p_sub=round(p_sub, 3),
        p_no_play=round(max(0.0, 1.0 - p_start - p_sub), 3),
        p_60_plus=round(p_start * min(1.0, completion), 3),
        confidence=est.confidence,
        ci_low=round(max(0.0, est.ci_low + shift), 1),
        ci_high=round(min(90.0, est.ci_high + shift), 1),
        reason=est.reason,
    )


def rebalance_team_starts(estimates: dict[int, MinutesEstimate],
                          group_of: dict[int, object],
                          targets: dict[object, float]) -> dict[int, MinutesEstimate]:
    """Chia lại P(đá chính) của MỘT đội cho mỗi nhóm cộng đúng số suất của nhóm.

    `group_of[player_id]` là khoá nhóm (vd. "GK"/"OUT", hoặc từng tuyến) và
    `targets[khoá]` là số người đá chính của nhóm ở một trận. Nhóm không có đích
    thì giữ nguyên. Ước lượng là cho MỘT trận (vòng đôi cộng sau).
    """
    out = dict(estimates)
    members: dict[object, list[int]] = {}
    for pid in estimates:
        g = group_of.get(pid)
        if g in targets:
            members.setdefault(g, []).append(pid)
    for g, pids in members.items():
        new = _shift([estimates[pid].p_start for pid in pids], targets[g])
        for pid, p in zip(pids, new):
            out[pid] = with_p_start(estimates[pid], p)
    return out


def blend_estimates(fast: MinutesEstimate, slow: MinutesEstimate,
                    lam: float) -> MinutesEstimate:
    """lam·nhanh + (1−lam)·cũ, từng đại lượng một.

    Trộn tuyến tính nên nếu cả hai bản đã bảo toàn suất (mỗi đội 1 + 10) thì bản
    trộn cũng vậy. lam=1 trả nguyên bản nhanh, lam=0 nguyên bản cũ.
    """
    lam = max(0.0, min(1.0, lam))
    if lam >= 1.0:
        return fast
    if lam <= 0.0:
        return slow

    def mix(a: float, b: float) -> float:
        return lam * a + (1.0 - lam) * b

    main = fast if lam >= 0.5 else slow
    return MinutesEstimate(
        xmins=round(mix(fast.xmins, slow.xmins), 1),
        p_start=round(mix(fast.p_start, slow.p_start), 3),
        p_sub=round(mix(fast.p_sub, slow.p_sub), 3),
        p_no_play=round(mix(fast.p_no_play, slow.p_no_play), 3),
        p_60_plus=round(mix(fast.p_60_plus, slow.p_60_plus), 3),
        confidence=main.confidence,
        ci_low=round(mix(fast.ci_low, slow.ci_low), 1),
        ci_high=round(mix(fast.ci_high, slow.ci_high), 1),
        reason=main.reason,
    )

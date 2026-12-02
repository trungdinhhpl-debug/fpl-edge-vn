"""Siêu tiên tri — trần trên của mọi dự báo trước trận, và một thước chấm ít nhiễu.

"Siêu tiên tri" là một phép thử CỐ TÌNH GIAN LẬN: nó được biết trước những thứ chỉ
có sau tiếng còi kết thúc — số phút thật, xG/xA thật, xG đội thủng lưới khi người
đó còn trên sân, cùng thẻ phạt, cứu thua, DefCon thật. Thứ duy nhất nó không biết
là cơ hội có thành bàn hay không và ai được điểm thưởng. Vì vậy:

  * Không mô hình trước trận nào vượt được nó → nó là TRẦN, không phải mục tiêu.
  * Nó KHÔNG được dùng làm đầu vào dự báo: trước deadline các cột đó còn trống,
    đưa vào là rò rỉ dữ liệu (backtest đẹp, chạy thật vô dụng).

Trang này dùng nó theo hai cách hợp lệ:

  1. **Máy chẩn đoán.** Thay TỪNG mảnh của mô hình bằng số thật (hiện mới làm
     được mảnh phút thi đấu) rồi đo khoảng hụt giữa mô hình và trần được lấp
     bao nhiêu — mảnh nào lấp nhiều nhất là chỗ đáng tìm nguồn mới.
  2. **Thước chấm ít nhiễu.** Chấm dự báo bằng điểm siêu tiên tri thay vì điểm
     thật: phần may rủi dứt điểm bị lọc bớt, nên một cải tiến nhỏ hiện ra sau ít
     vòng hơn.

Số liệu sau trận lấy thẳng từ `/event/{gw}/live/` (một lệnh cho cả vòng). Bảng
`player_gameweek_stats` không đủ: nó chưa lưu xGC, DefCon, thẻ phạt.
"""
from __future__ import annotations

import logging
import math
import statistics
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Gameweek, Player, ProjectionSnapshot
from app.services.model_performance import (
    MIN_SAMPLE,
    MIN_XMINS_FOR_SCORING,
    _is_degenerate,
    mae,
    spearman,
    top_k_precision,
)

log = logging.getLogger(__name__)

# Những khoản điểm siêu tiên tri lấy NGUYÊN SỐ THẬT từ `explain` (rộng tay cho nó).
# Không có `penalties_missed`: 11m hỏng là một phần của may rủi dứt điểm, vốn đã
# nằm trong xG (một quả 11m ≈ 0.79 xG). Không có `bonus`: bonus chấm theo BPS, mà
# BPS phụ thuộc bàn thắng thật — đưa vào là để lọt kết quả vào "dự báo".
REALIZED_IDENTIFIERS = (
    "saves",
    "yellow_cards",
    "red_cards",
    "own_goals",
    "penalties_saved",
    "defensive_contribution",
)

# Giả định cho phép thử "phút thật" (xem `xp_with_actual_minutes`).
STARTER_MINUTES = 80.0      # người đá chính đá trung bình khoảng chừng này
SUB_MINUTES = 20.0          # người vào thay
SHARE_60_WHEN_STARTING = 0.88

# Cache số liệu sau trận: vòng đã data-check thì FPL không sửa nữa.
_LIVE_CACHE: dict[int, dict[int, dict]] = {}


# ------------------------------------------------------------ điểm tiên tri ----
def expected_half_conceded(lam: float) -> float:
    """E[floor(G/2)] với G ~ Poisson(λ) — số lần bị trừ điểm thủng lưới kỳ vọng."""
    if lam <= 0:
        return 0.0
    total = 0.0
    p = math.exp(-lam)          # P(G = 0)
    for k in range(1, 30):
        p *= lam / k            # P(G = k)
        total += (k // 2) * p
    return total


def _fixture_minutes(explain: list[dict]) -> list[int]:
    """Số phút THẬT ở từng trận trong vòng (vòng đôi có hai mục)."""
    out = []
    for fx in explain or []:
        mins = 0
        for s in fx.get("stats", []):
            if s.get("identifier") == "minutes":
                mins = int(s.get("value") or 0)
        out.append(mins)
    return out


def oracle_points(stats: dict, explain: list[dict], element_type: int,
                  rules=None) -> dict:
    """Điểm kỳ vọng của một cầu thủ trong một vòng, khi đã biết số liệu sau trận.

    Vòng đôi: `stats` là TỔNG hai trận. Bàn thắng/kiến tạo kỳ vọng là tuyến tính
    nên cộng được; sạch lưới và thủng lưới thì không, nên xGC được chia cho từng
    trận theo tỷ lệ phút — một xấp xỉ, chỉ chạm người đá vòng đôi.
    """
    from app import scoring

    r = rules or scoring.RULES
    pos = int(element_type)
    mins_by_fx = _fixture_minutes(explain)
    total_min = sum(mins_by_fx)
    out = {
        "appearance": 0.0, "goals": 0.0, "assists": 0.0, "clean_sheet": 0.0,
        "conceded": 0.0, "realized": 0.0,
    }
    if total_min <= 0:
        out["total"] = 0.0
        return out

    xg = float(stats.get("expected_goals") or 0)
    xa = float(stats.get("expected_assists") or 0)
    xgc = float(stats.get("expected_goals_conceded") or 0)

    out["goals"] = r.goal_points.get(pos, 0) * xg
    out["assists"] = r.assist_points * xa
    cs_pts = r.clean_sheet_points.get(pos, 0)
    conceded_pts = r.conceded_points.get(pos, 0)
    for m in mins_by_fx:
        if m <= 0:
            continue
        out["appearance"] += r.points_play_60_plus if m >= 60 else r.points_play_under_60
        lam = xgc * m / total_min
        if m >= 60 and cs_pts:
            out["clean_sheet"] += cs_pts * math.exp(-lam)
        if conceded_pts:
            out["conceded"] += conceded_pts * expected_half_conceded(lam)

    for fx in explain or []:
        for s in fx.get("stats", []):
            if s.get("identifier") in REALIZED_IDENTIFIERS:
                out["realized"] += float(s.get("points") or 0)

    out["total"] = sum(out.values())
    return out


# ------------------------------------------------------- phép thử "phút thật" ----
def expected_appearance(xmins: float, p_start: float) -> float:
    """Điểm ra sân kỳ vọng suy ngược từ xMins và P(đá chính) đã đóng băng.

    Snapshot không lưu P(đá đủ 60') nên phải xấp xỉ: đá chính ~80', vào thay ~20',
    88% số lần đá chính là đủ 60'. Sai số ở đây chỉ dời phần điểm ra sân (≤ 2đ).
    """
    ps = min(1.0, max(0.0, p_start or 0.0))
    p_sub = min(1.0 - ps, max(0.0, ((xmins or 0.0) - STARTER_MINUTES * ps) / SUB_MINUTES))
    p60 = SHARE_60_WHEN_STARTING * ps
    return 2.0 * p60 + 1.0 * (ps - p60) + 1.0 * p_sub


def xp_with_actual_minutes(xp: float, xmins: float, p_start: float,
                           fixture_minutes: list[int]) -> float:
    """xP của chính mô hình, nhưng thay xMins bằng số phút THẬT.

    Tách xP thành (điểm ra sân kỳ vọng) + (phần còn lại, tỉ lệ với phút trên sân),
    rồi lắp lại bằng phút thật. Nghĩa là: giữ nguyên mọi thứ mô hình biết về chất
    lượng cầu thủ và trận đấu, chỉ thay câu trả lời "ai đá, đá bao lâu".

    Xấp xỉ, vì snapshot chỉ lưu xP tổng: phần sạch lưới thật ra cần đủ 60' chứ
    không tỉ lệ thẳng với phút.
    """
    played = [m for m in fixture_minutes if m > 0]
    if not played:
        return 0.0
    n_fx = max(1, len(fixture_minutes))
    xp_fx = (xp or 0.0) / n_fx
    xmins_fx = max(1.0, (xmins or 0.0) / n_fx)
    rate_per_min = max(0.0, xp_fx - expected_appearance(xmins_fx, p_start)) / xmins_fx
    out = 0.0
    for m in played:
        out += (2.0 if m >= 60 else 1.0) + rate_per_min * m
    return out


# -------------------------------------------------------------- số liệu live ----
def fetch_live(gameweek: int, cacheable: bool) -> dict[int, dict]:
    """{player_id: {"stats", "explain"}} của một vòng đã đá xong."""
    if gameweek in _LIVE_CACHE:
        return _LIVE_CACHE[gameweek]
    from app.providers.fpl_client import FPLClient

    with FPLClient() as client:
        data = client.event_live(gameweek)
    out = {
        int(el["id"]): {"stats": el.get("stats", {}), "explain": el.get("explain", [])}
        for el in data.get("elements", [])
    }
    if cacheable:
        _LIVE_CACHE[gameweek] = out
    return out


# ------------------------------------------------------------------ báo cáo ----
@dataclass
class _Row:
    gw: int
    model_version: str
    xp: float
    form: float | None
    actual: float
    minutes: int
    oracle: float
    xp_minutes: float
    snapshot_actual: int | None


PREDICTORS = (
    ("form", "Chỉ dùng form của FPL",
     "Điểm trung bình mấy trận gần nhất, đóng băng cùng lúc với dự báo."),
    ("model", "Mô hình FPL Edge",
     "xP đã đóng băng trước deadline — đúng thứ trang dùng để khuyên."),
    ("model_minutes", "Mô hình + biết trước phút thật",
     "Giữ nguyên xP của mô hình, chỉ thay xMins bằng số phút thật. Đo xem tin đội "
     "hình hoàn hảo đáng giá bao nhiêu."),
    ("oracle", "Siêu tiên tri",
     "Biết trước phút, xG/xA, xGC, thẻ, cứu thua, DefCon thật. Trần của mọi dự "
     "báo trước trận."),
)


def _value(row: _Row, key: str) -> float | None:
    return {
        "form": row.form,
        "model": row.xp,
        "model_minutes": row.xp_minutes,
        "oracle": row.oracle,
    }[key]


def _per_gw_mean(rows: list[_Row], key: str, target: str, fn) -> float | None:
    """Tính chỉ số trong TỪNG vòng rồi lấy trung bình — so cầu thủ cùng vòng."""
    vals = []
    for gw in sorted({r.gw for r in rows}):
        pairs = [
            (_value(r, key), getattr(r, target)) for r in rows
            if r.gw == gw and _value(r, key) is not None
        ]
        pred = [p for p, _ in pairs]
        # form = 0 cho MỌI người ở vòng 1 → không phải dự báo; top-10 của một hằng
        # số chỉ là thứ tự đọc từ database
        if len(pairs) < MIN_SAMPLE or _is_degenerate(pred):
            continue
        v = fn(pred, [a for _, a in pairs])
        if v is not None:
            vals.append(v)
    return statistics.fmean(vals) if vals else None


def _score(rows: list[_Row], key: str, target: str = "actual") -> dict:
    pairs = [(_value(r, key), getattr(r, target)) for r in rows if _value(r, key) is not None]
    pred = [p for p, _ in pairs]
    act = [a for _, a in pairs]
    degenerate = _is_degenerate(pred)
    ok = len(pairs) >= MIN_SAMPLE and not degenerate
    if ok:
        blank = ""
    elif degenerate and pred:
        blank = ("Mọi cầu thủ cùng một giá trị (FPL đặt form về 0 đầu mùa) — không "
                 "phải một dự báo, nên để trống.")
    else:
        blank = f"Cần ít nhất {MIN_SAMPLE} quan sát (hiện {len(pairs)})."
    return {
        "blank_reason": blank,
        "n": len(pairs),
        "spearman": spearman(pred, act) if ok else None,
        "spearman_gw_mean": _per_gw_mean(rows, key, target, spearman) if ok else None,
        "top10_gw_mean": _per_gw_mean(
            rows, key, target, lambda p, a: top_k_precision(p, a, 10)
        ) if ok else None,
        "mae": mae(pred, act) if ok else None,
    }


def _r(x: float | None, nd: int = 4) -> float | None:
    return None if x is None else round(x, nd)


def oracle_report(db: Session,
                  live: Callable[[int, bool], dict[int, dict]] | None = None) -> dict:
    """Dữ liệu cho trang Siêu tiên tri."""
    from app import scoring

    live = live or fetch_live
    season = scoring.SEASON
    gws = {
        g.id: g for g in db.scalars(
            select(Gameweek).where(Gameweek.finished.is_(True))
        ).all()
    }
    positions = dict(db.execute(select(Player.id, Player.element_type)).all())

    snaps = db.scalars(
        select(ProjectionSnapshot).where(
            ProjectionSnapshot.season == season,
            ProjectionSnapshot.gameweek.in_(list(gws) or [-1]),
        )
    ).all()

    rows: list[_Row] = []
    failed: list[int] = []
    by_gw: dict[int, list[ProjectionSnapshot]] = {}
    for s in snaps:
        if (s.xmins or 0) >= MIN_XMINS_FOR_SCORING:
            by_gw.setdefault(s.gameweek, []).append(s)

    for gw in sorted(by_gw):
        try:
            data = live(gw, bool(gws[gw].data_checked))
        except Exception as exc:          # một vòng hỏng không được kéo sập cả trang
            log.warning("Không lấy được /event/%s/live/: %s", gw, exc)
            failed.append(gw)
            continue
        for s in by_gw[gw]:
            el = data.get(s.player_id)
            pos = positions.get(s.player_id) or 3
            if el is None:
                # không có trong số liệu vòng = không đăng ký thi đấu: 0 điểm, 0 phút
                stats, explain = {}, []
            else:
                stats, explain = el["stats"], el["explain"]
            fx_minutes = _fixture_minutes(explain)
            rows.append(_Row(
                gw=gw,
                model_version=s.model_version,
                xp=float(s.xp or 0.0),
                form=s.baseline_form,
                actual=float(stats.get("total_points") or 0),
                minutes=int(stats.get("minutes") or 0),
                oracle=oracle_points(stats, explain, pos)["total"] if explain else 0.0,
                xp_minutes=xp_with_actual_minutes(
                    s.xp or 0.0, s.xmins or 0.0, s.p_start or 0.0, fx_minutes
                ),
                snapshot_actual=s.actual_points,
            ))

    ladder = []
    for key, label, explain_text in PREDICTORS:
        sc = _score(rows, key)
        ladder.append({
            "key": key, "label": label, "explain": explain_text,
            "n": sc["n"],
            "blank_reason": sc["blank_reason"],
            "spearman": _r(sc["spearman"]),
            "spearman_gw_mean": _r(sc["spearman_gw_mean"]),
            "top10_gw_mean": _r(sc["top10_gw_mean"]),
            "mae": _r(sc["mae"]),
        })
    by_key = {x["key"]: x for x in ladder}

    gap = None
    m, mm, o = (by_key[k]["spearman"] for k in ("model", "model_minutes", "oracle"))
    if None not in (m, mm, o) and o > m:
        gap = {
            "model": m,
            "oracle": o,
            "minutes_closed": _r((mm - m) / (o - m), 3),
            "remaining": _r((o - mm) / (o - m), 3),
        }

    # ---- thước chấm: cùng dự báo, hai đích ----
    per_gw = []
    for gw in sorted({r.gw for r in rows}):
        g = [r for r in rows if r.gw == gw]
        sc_model = lambda tgt: spearman([r.xp for r in g], [getattr(r, tgt) for r in g])  # noqa: E731
        form_rows = [r for r in g if r.form is not None]
        per_gw.append({
            "gameweek": gw,
            "model_version": g[0].model_version if g else "",
            "n": len(g),
            "model_vs_actual": _r(sc_model("actual")),
            "model_vs_oracle": _r(sc_model("oracle")),
            "model_minutes_vs_actual": _r(
                spearman([r.xp_minutes for r in g], [r.actual for r in g])
            ),
            "oracle_vs_actual": _r(spearman([r.oracle for r in g], [r.actual for r in g])),
            "form_vs_actual": _r(
                spearman([r.form for r in form_rows], [r.actual for r in form_rows])
            ),
            "form_vs_oracle": _r(
                spearman([r.form for r in form_rows], [r.oracle for r in form_rows])
            ),
        })

    def _sd(key: str) -> float | None:
        vals = [x[key] for x in per_gw if x[key] is not None]
        return _r(statistics.stdev(vals)) if len(vals) >= 3 else None

    model_vs_oracle = _score(rows, "model", "oracle")
    form_vs_oracle = _score(rows, "form", "oracle")
    ruler = {
        "model_vs_actual": by_key["model"]["spearman"],
        "model_vs_oracle": _r(model_vs_oracle["spearman"]),
        "form_vs_actual": by_key["form"]["spearman"],
        "form_vs_oracle": _r(form_vs_oracle["spearman"]),
        "sd_vs_actual": _sd("model_vs_actual"),
        "sd_vs_oracle": _sd("model_vs_oracle"),
        "oracle_vs_actual": by_key["oracle"]["spearman"],
    }

    mismatch = sum(
        1 for r in rows
        if r.snapshot_actual is not None and int(r.actual) != int(r.snapshot_actual)
    )

    return {
        "season": season,
        "sample": {
            "n": len(rows),
            "gameweeks": sorted({r.gw for r in rows}),
            "gameweeks_failed": failed,
            "min_xmins": MIN_XMINS_FOR_SCORING,
            "model_versions": sorted({r.model_version for r in rows}),
            "actual_mismatch": mismatch,
        },
        "ladder": ladder,
        "gap": gap,
        "ruler": ruler,
        "by_gameweek": per_gw,
        "oracle_definition": [
            "Phút thật từng trận → 2 điểm nếu đá từ 60', 1 điểm nếu ít hơn.",
            "Bàn thắng: điểm bàn theo vị trí × xG thật. Kiến tạo: 3 × xA thật.",
            "Sạch lưới: điểm sạch lưới × e^(−xGC), xGC là xG đội thủng lưới khi "
            "người đó còn trên sân. Thủ môn/hậu vệ trừ điểm thủng lưới kỳ vọng.",
            "Lấy NGUYÊN số thật: cứu thua, thẻ phạt, phản lưới, cản 11m, DefCon.",
            "KHÔNG gồm điểm thưởng (bonus chấm theo BPS, BPS lại theo bàn thắng thật) "
            "và 11m hỏng (đã nằm trong xG). Nên điểm tiên tri thấp hơn điểm thật "
            "trung bình vài phần mười — chỉ ảnh hưởng MAE, không ảnh hưởng xếp hạng.",
        ],
        "caveats": [
            "Mẫu giống hệt trang Chất lượng mô hình: dự báo đóng băng trước deadline, "
            f"chỉ cầu thủ có xMins ≥ {MIN_XMINS_FOR_SCORING:g}.",
            "Các vòng được đóng băng bởi nhiều phiên bản engine khác nhau, nên số "
            "dưới đây đo TẬP engine đã chạy, không riêng engine hiện tại.",
            "Top-10 ở đây tính TỪNG VÒNG rồi lấy trung bình. Ô Top-10 trên trang Chất "
            "lượng mô hình đang gộp mọi vòng rồi mới lấy 10 người, nên hai số khác nhau.",
            "Phép thử phút thật là xấp xỉ: snapshot chỉ lưu xP tổng, nên phần điểm "
            "ra sân được suy ngược từ xMins và P(đá chính).",
        ],
    }

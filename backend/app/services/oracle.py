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
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Gameweek, Player, PlayerProjection, ProjectionSnapshot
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

# Khoản điểm thật (identifier trong `explain` của FPL) -> khoản tương ứng của mô
# hình (các cột xp_* của `player_projections`). Identifier lạ rơi vào "other".
_COMPONENT_OF_IDENTIFIER = {
    "minutes": "appearance",
    "goals_scored": "goals",
    "assists": "assists",
    "clean_sheets": "clean_sheet",
    "saves": "saves",
    "penalties_saved": "saves",
    "bonus": "bonus",
    "defensive_contribution": "defcon",
    "goals_conceded": "negative",
    "yellow_cards": "negative",
    "red_cards": "negative",
    "own_goals": "negative",
    "penalties_missed": "negative",
}
COMPONENTS = ("appearance", "goals", "assists", "clean_sheet", "saves", "bonus",
              "defcon", "negative", "other")
POSITION_LABEL = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}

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


# ------------------------------------------------------- vòng nào đã chốt ----
# Cờ `finished` trong DB chỉ đổi khi GitHub Actions chạy `cli sync` (cách nhau tới
# ~8 giờ), nên có lúc FPL đã chốt điểm cả vòng mà trang vẫn báo "đang đá dở" và
# bảng thiếu vòng đó. Trang này vốn lấy số liệu sau trận thẳng từ FPL, nên hỏi luôn
# FPL vòng nào đã chốt; hỏi không được thì dùng DB như cũ.
ROUND_STATUS_TTL_SECONDS = 300.0
ROUND_STATUS_RETRY_SECONDS = 60.0     # FPL lỗi: đừng hỏi lại ở mọi lượt tải trang
_ROUND_STATUS_CACHE: dict[str, object] = {}

RoundStatus = dict[int, dict[str, bool]]


def fpl_round_status() -> RoundStatus | None:
    """{gw: {"finished", "data_checked", "is_current"}} từ bootstrap-static của FPL.

    None khi không hỏi được — người gọi rơi về DB.
    """
    now = time.monotonic()
    at = _ROUND_STATUS_CACHE.get("at")
    if at is not None:
        value = _ROUND_STATUS_CACHE.get("value")
        ttl = ROUND_STATUS_TTL_SECONDS if value is not None else ROUND_STATUS_RETRY_SECONDS
        if now - float(at) < ttl:
            return value  # type: ignore[return-value]
    from app.providers.fpl_client import FPLClient

    out: RoundStatus | None
    try:
        with FPLClient() as client:
            events = client.bootstrap_static().get("events") or []
        out = {
            int(e["id"]): {
                "finished": bool(e.get("finished")),
                "data_checked": bool(e.get("data_checked")),
                "is_current": bool(e.get("is_current")),
            }
            for e in events if e.get("id") is not None
        } or None
    except Exception as exc:              # FPL hỏng không được kéo sập trang
        log.warning("Không hỏi được FPL vòng nào đã chốt, dùng DB: %s", exc)
        out = None
    _ROUND_STATUS_CACHE.update(at=now, value=out)
    return out


@dataclass(frozen=True)
class RoundState:
    finished: dict[int, bool]                 # vòng đã chốt → FPL đã soát số liệu chưa
    deadlines: dict[int, datetime | None]
    current: int | None


def round_state(db: Session,
                status: Callable[[], RoundStatus | None] | None = None) -> RoundState:
    """Vòng nào đã chốt, vòng nào đang đá: DB, cộng thêm FPL nếu hỏi được.

    Chỉ CỘNG cờ đã chốt của FPL vào DB, không bao giờ gỡ — một lần FPL trả thiếu
    không làm mất vòng đã có trên trang.
    """
    gws = db.scalars(select(Gameweek)).all()
    finished = {g.id: bool(g.data_checked) for g in gws if g.finished}
    current = next((g.id for g in gws if g.is_current), None)
    fpl = (status or fpl_round_status)()
    if fpl:
        for gid, st in fpl.items():
            if st.get("finished"):
                finished[gid] = finished.get(gid, False) or bool(st.get("data_checked"))
        fpl_current = [gid for gid, st in fpl.items() if st.get("is_current")]
        if fpl_current:
            current = max(fpl_current)
    return RoundState(
        finished=finished,
        deadlines={g.id: g.deadline_time for g in gws},
        current=current,
    )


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
                  live: Callable[[int, bool], dict[int, dict]] | None = None,
                  status: Callable[[], RoundStatus | None] | None = None) -> dict:
    """Dữ liệu cho trang Siêu tiên tri."""
    from app import scoring

    live = live or fetch_live
    season = scoring.SEASON
    checked = round_state(db, status).finished
    positions = dict(db.execute(select(Player.id, Player.element_type)).all())

    snaps = db.scalars(
        select(ProjectionSnapshot).where(
            ProjectionSnapshot.season == season,
            ProjectionSnapshot.gameweek.in_(list(checked) or [-1]),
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
            data = live(gw, checked[gw])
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


# ------------------------------------------------------------- chẩn đoán ------
def _ols_r2(xs: list[list[float]], y: list[float]) -> float | None:
    """R² của hồi quy tuyến tính y ~ xs (có hệ số chặn)."""
    import numpy as np

    if len(y) < MIN_SAMPLE:
        return None
    X = np.column_stack([np.ones(len(y))] + [np.asarray(c, dtype=float) for c in xs])
    Y = np.asarray(y, dtype=float)
    beta, *_ = np.linalg.lstsq(X, Y, rcond=None)
    resid = Y - X @ beta
    ss_tot = float(((Y - Y.mean()) ** 2).sum())
    return None if ss_tot == 0 else 1.0 - float((resid ** 2).sum()) / ss_tot


def actual_components(explain: list[dict]) -> dict[str, float]:
    """Điểm thật tách theo đúng các khoản mà mô hình tách (cộng qua mọi trận)."""
    out = dict.fromkeys(COMPONENTS, 0.0)
    for fx in explain or []:
        for s in fx.get("stats") or []:
            comp = _COMPONENT_OF_IDENTIFIER.get(s.get("identifier"), "other")
            out[comp] += float(s.get("points") or 0)
    return out


def model_components(pp: PlayerProjection) -> dict[str, float]:
    """xP tách khoản; "other" là phần xP không nằm trong 8 cột (làm tròn, điều chỉnh)."""
    out = {
        "appearance": pp.xp_appearance or 0.0, "goals": pp.xp_goals or 0.0,
        "assists": pp.xp_assists or 0.0, "clean_sheet": pp.xp_clean_sheet or 0.0,
        "saves": pp.xp_saves or 0.0, "bonus": pp.xp_bonus or 0.0,
        "defcon": pp.xp_defcon or 0.0, "negative": pp.xp_negative or 0.0,
    }
    out["other"] = (pp.xp or 0.0) - sum(out.values())
    return out


def _version_key(v: str | None) -> tuple:
    """'xp-0.14.0' -> (0, 14, 0); so sánh được thay vì so chuỗi ('0.9' > '0.14')."""
    parts = []
    for tok in (v or "").replace("xp-", "").split("."):
        parts.append(int(tok) if tok.isdigit() else -1)
    return tuple(parts)


def _bias_block(rows: list[dict]) -> dict:
    """Trung bình từng khoản: mô hình vs thật vs tiên tri, cho một nhóm dòng."""
    out: dict = {"n": len(rows)}
    if len(rows) < MIN_SAMPLE:
        return out

    def mean(xs):
        return round(statistics.fmean(xs), 3)

    out["xp"] = mean(r["xp"] for r in rows)
    out["actual"] = mean(r["actual"] for r in rows)
    out["bias"] = round(out["actual"] - out["xp"], 3)   # > 0: mô hình đoán THẤP
    with_oracle = [r for r in rows if r["oracle_total"] is not None]
    if len(with_oracle) >= MIN_SAMPLE:
        # tiên tri không có bonus — cộng bonus THẬT vào để cùng thước với xP
        out["oracle_plus_bonus"] = mean(
            r["oracle_total"] + r["act_comp"]["bonus"] for r in with_oracle
        )
    comp_rows = [r for r in rows if r["model_comp"] is not None]
    out["n_with_components"] = len(comp_rows)
    if len(comp_rows) >= MIN_SAMPLE:
        comps = {}
        for c in COMPONENTS:
            m = mean(r["model_comp"][c] for r in comp_rows)
            a = mean(r["act_comp"][c] for r in comp_rows)
            comps[c] = {"model": m, "actual": a, "gap": round(a - m, 3)}
        # Bàn/kiến tạo/sạch lưới thật rất nhiễu; bản tiên tri (từ xG, xA, xGC
        # thật) cho biết phần lệch là do mô hình hay do may rủi dứt điểm.
        for c, key in (("goals", "oracle_goals"), ("assists", "oracle_assists"),
                       ("clean_sheet", "oracle_cs")):
            vals = [r[key] for r in comp_rows if r[key] is not None]
            if len(vals) >= MIN_SAMPLE:
                comps[c]["oracle"] = mean(vals)
        out["components"] = comps
    return out


def diagnostics(db: Session,
                live: Callable[[int, bool], dict[int, dict]] | None = None,
                status: Callable[[], RoundStatus | None] | None = None) -> dict:
    """Ba phép đo để chọn cải tiến cho vòng tới — trên dự báo ĐÃ ĐÓNG BĂNG.

    1. Độ tươi: bản chụp cuối cách deadline bao lâu (cron 6 tiếng → tin cuối tuần
       có thể lọt).
    2. Phút thi đấu: P(đá chính) đã nói gì và chuyện gì xảy ra, theo từng nhóm.
    3. Kèo ghi bàn đã lưu TRƯỚC deadline: có chứa thông tin về cơ hội ghi bàn mà
       xP chưa có không (R² tăng thêm khi thêm kèo vào xP để giải thích xG thật).
    4. Lệch hệ thống: xP trung bình so với điểm thật theo vị trí, theo từng khoản
       điểm, theo mức xP — và riêng cho phiên bản engine mới nhất. Lệch dồn vào
       một vị trí thì bảng chuyển nhượng thiên vị vị trí đó.
    """
    from app import scoring
    from app.models import PlayerGoalOdds
    from app.services.model_performance import _aware

    live = live or fetch_live
    season = scoring.SEASON
    rs = round_state(db, status)
    checked = rs.finished
    positions = dict(db.execute(select(Player.id, Player.element_type)).all())
    snaps = db.scalars(
        select(ProjectionSnapshot).where(
            ProjectionSnapshot.season == season,
            ProjectionSnapshot.gameweek.in_(list(checked) or [-1]),
        )
    ).all()
    by_gw: dict[int, list[ProjectionSnapshot]] = {}
    for s in snaps:
        if (s.xmins or 0) >= MIN_XMINS_FOR_SCORING:
            by_gw.setdefault(s.gameweek, []).append(s)

    # ---- 1. độ tươi ----
    freshness = []
    for gw in sorted(by_gw):
        caps = [_aware(s.captured_at) for s in by_gw[gw] if s.captured_at]
        dl = _aware(rs.deadlines.get(gw))
        if not caps or dl is None:
            continue
        last = max(caps)
        freshness.append({
            "gameweek": gw,
            "deadline": dl.isoformat(),
            "last_capture": last.isoformat(),
            "hours_before_deadline": round((dl - last).total_seconds() / 3600, 2),
        })

    # ---- dữ liệu chung ----
    odds: dict[tuple[int, int], float] = {}
    odds_rows = 0
    for o in db.scalars(
        select(PlayerGoalOdds).where(PlayerGoalOdds.gameweek.in_(list(checked) or [-1]))
    ).all():
        dl = _aware(rs.deadlines.get(o.gameweek))
        got = _aware(o.fetched_at)
        p = o.prob_raw
        # chỉ giá lấy TRƯỚC deadline — giá sau đó đã biết đội hình
        if dl is None or got is None or got >= dl or not p or p <= 0 or p >= 1:
            continue
        odds_rows += 1
        key = (o.gameweek, o.player_id)
        odds[key] = odds.get(key, 0.0) + (-math.log(1.0 - p))

    # Thành phần xP: `player_projections` chỉ bị xoá–ghi lại cho các vòng SẮP TỚI,
    # nên dòng của một vòng đã qua là lần chạy cuối trước khi vòng đó rời tầm dự
    # báo. Chỉ dùng khi xP của nó khớp bản đóng băng — tức là cùng một lần chạy.
    pp_by_key: dict[tuple[int, int], PlayerProjection] = {
        (pp.gameweek, pp.player_id): pp
        for pp in db.scalars(
            select(PlayerProjection).where(
                PlayerProjection.gameweek.in_(list(by_gw) or [-1])
            )
        ).all()
    }
    comp_match = comp_mismatch = 0

    rows = []
    for gw in sorted(by_gw):
        try:
            data = live(gw, checked[gw])
        except Exception as exc:
            log.warning("Không lấy được /event/%s/live/: %s", gw, exc)
            continue
        for s in by_gw[gw]:
            el = data.get(s.player_id) or {"stats": {}, "explain": []}
            st = el["stats"]
            pos = positions.get(s.player_id) or 3
            op = oracle_points(st, el["explain"], pos) if el["explain"] else None
            pp = pp_by_key.get((gw, s.player_id))
            mcomp = None
            if pp is not None:
                if abs((pp.xp or 0.0) - float(s.xp or 0)) <= 0.01:
                    mcomp = model_components(pp)
                    comp_match += 1
                else:
                    comp_mismatch += 1
            rows.append({
                "version": s.model_version,
                "model_comp": mcomp,
                "act_comp": actual_components(el["explain"]),
                "oracle_total": op["total"] if op else None,
                "oracle_goals": op["goals"] if op else None,
                "oracle_assists": op["assists"] if op else None,
                "oracle_cs": op["clean_sheet"] if op else None,
                "gw": gw, "pos": pos, "xp": float(s.xp or 0), "p_start": float(s.p_start or 0),
                "xmins": float(s.xmins or 0),
                "minutes": int(st.get("minutes") or 0),
                "started": int(st.get("starts") or 0) > 0,
                "actual": float(st.get("total_points") or 0),
                "xg": float(st.get("expected_goals") or 0),
                "xa": float(st.get("expected_assists") or 0),
                "goals": int(st.get("goals_scored") or 0),
                "attack": (op["goals"] + op["assists"]) if op else 0.0,
                "mkt": odds.get((gw, s.player_id)),
            })

    # ---- 2. phút thi đấu theo nhóm P(đá chính) ----
    sse_total = sum((r["xp"] - r["actual"]) ** 2 for r in rows) or 1.0
    buckets = []
    for lo, hi, label in ((0.8, 1.01, "≥ 80%"), (0.5, 0.8, "50–80%"),
                          (0.2, 0.5, "20–50%"), (0.0, 0.2, "< 20%")):
        g = [r for r in rows if lo <= r["p_start"] < hi]
        if not g:
            continue
        buckets.append({
            "bucket": label,
            "n": len(g),
            "said_start": round(statistics.fmean(r["p_start"] for r in g), 3),
            "did_start": round(sum(r["started"] for r in g) / len(g), 3),
            "did_not_play": round(sum(r["minutes"] == 0 for r in g) / len(g), 3),
            "mean_xp": round(statistics.fmean(r["xp"] for r in g), 2),
            "mean_actual": round(statistics.fmean(r["actual"] for r in g), 2),
            "share_of_squared_error": round(
                sum((r["xp"] - r["actual"]) ** 2 for r in g) / sse_total, 3
            ),
        })
    dnp = [r for r in rows if r["minutes"] == 0]
    minutes_summary = {
        "rows": len(rows),
        "did_not_play": len(dnp),
        "did_not_play_share_of_squared_error": round(
            sum((r["xp"] - r["actual"]) ** 2 for r in dnp) / sse_total, 3
        ),
        "mean_xp_of_did_not_play": round(statistics.fmean(r["xp"] for r in dnp), 2) if dnp else None,
    }

    # ---- 3. kèo ghi bàn ----
    def odds_block(sub: list[dict], label: str) -> dict:
        s = [r for r in sub if r["mkt"] is not None]
        out = {"group": label, "n": len(s)}
        if len(s) < MIN_SAMPLE:
            return out
        xp = [r["xp"] for r in s]
        mk = [r["mkt"] for r in s]
        for tgt in ("xg", "attack", "goals", "actual"):
            y = [r[tgt] for r in s]
            r2_xp = _ols_r2([xp], y)
            r2_both = _ols_r2([xp, mk], y)
            out[tgt] = {
                "spearman_xp": _r(spearman(xp, y)),
                "spearman_market": _r(spearman(mk, y)),
                "r2_xp": _r(r2_xp),
                "r2_xp_plus_market": _r(r2_both),
                "r2_gain": _r(None if r2_xp is None or r2_both is None else r2_both - r2_xp),
            }
        return out

    goal_odds = {
        "rows_before_deadline": odds_rows,
        "gameweeks_with_odds": sorted({r["gw"] for r in rows if r["mkt"] is not None}),
        "all": odds_block(rows, "Mọi vị trí"),
        "mid_fwd": odds_block([r for r in rows if r["pos"] in (3, 4)], "Tiền vệ + tiền đạo"),
        "played_only": odds_block([r for r in rows if r["minutes"] > 0], "Chỉ người có ra sân"),
    }

    # ---- 4. mô hình lệch ở đâu: theo vị trí, theo từng khoản, theo mức xP ----
    latest = max((r["version"] for r in rows), key=_version_key, default=None)

    def by_position(sub: list[dict]) -> list[dict]:
        return [
            {"position": POSITION_LABEL[p], **_bias_block([r for r in sub if r["pos"] == p])}
            for p in (1, 2, 3, 4)
        ]

    def by_xp_band(sub: list[dict]) -> list[dict]:
        out = []
        for lo, hi, label in ((0, 2, "< 2"), (2, 4, "2–4"), (4, 6, "4–6"),
                              (6, 99, "≥ 6")):
            g = [r for r in sub if lo <= r["xp"] < hi]
            blk = _bias_block(g)
            blk.pop("components", None)
            out.append({"band": label, **blk})
        return out

    latest_rows = [r for r in rows if r["version"] == latest]
    bias = {
        "components_matched": comp_match,
        "components_mismatched": comp_mismatch,
        "all": {"overall": _bias_block(rows), "by_position": by_position(rows),
                "by_xp_band": by_xp_band(rows)},
        "latest_version": {
            "version": latest,
            "gameweeks": sorted({r["gw"] for r in latest_rows}),
            "overall": _bias_block(latest_rows),
            "by_position": by_position(latest_rows),
            "by_xp_band": by_xp_band(latest_rows),
        },
    }

    return {
        "season": season,
        "freshness": freshness,
        "minutes": {"summary": minutes_summary, "by_p_start": buckets},
        "goal_odds": goal_odds,
        "bias": bias,
    }


# ---------------------------------------------------------------- may / xui ----
# Khoản điểm thật nơi may rủi sống. Mọi khoản khác (ra sân, thẻ, cứu thua, DefCon)
# siêu tiên tri lấy nguyên số thật, nên hai vế bằng nhau và không góp vào may/xui.
_ATTACK_IDS = ("goals_scored", "assists", "penalties_missed")
_DEFENCE_IDS = ("clean_sheets", "goals_conceded")
LUCK_MIN_MINUTES_PER_GW = 60.0


def _points_by_identifier(explain: list[dict]) -> dict[str, float]:
    out: dict[str, float] = {}
    for fx in explain or []:
        for s in fx.get("stats", []):
            ident = s.get("identifier")
            if ident:
                out[ident] = out.get(ident, 0.0) + float(s.get("points") or 0)
    return out


def luck_table(db: Session, last: int = 6,
               min_minutes_per_gw: float = LUCK_MIN_MINUTES_PER_GW,
               live: Callable[[int, bool], dict[int, dict]] | None = None,
               status: Callable[[], RoundStatus | None] | None = None) -> dict:
    """Ai may, ai xui trong `last` vòng đã đá xong gần nhất.

    điểm đáng được = điểm tiên tri + bonus thật; may/xui = điểm thật − điểm đáng được.
    Bonus để nguyên số thật ở cả hai vế (tiên tri không chấm bonus), nên phần chênh
    chỉ còn hai nguồn, trả về riêng từng nguồn:
      * tấn công: bàn/kiến tạo thật (cả 11m hỏng) so với xG/xA cầu thủ tạo ra;
      * phòng ngự: sạch lưới/bàn thua thật so với xG đối thủ tạo ra lúc cầu thủ
        còn trên sân.
    Chỉ tính cầu thủ đá trung bình ≥ `min_minutes_per_gw` phút mỗi vòng trong cửa
    sổ — người đá ít thì vài pha may là đủ đứng đầu bảng.
    """
    from app import scoring
    from app.models import Team
    from app.services.common import planning_start_gw, projections_for_gw

    live = live or fetch_live
    last = max(1, min(int(last), 38))
    rs = round_state(db, status)
    window = sorted(rs.finished)[-last:]

    players = {p.id: p for p in db.scalars(select(Player)).all()}
    teams = dict(db.execute(select(Team.id, Team.short_name)).all())

    agg: dict[int, dict] = {}
    ok: list[int] = []
    failed: list[int] = []
    for gw in window:
        try:
            data = live(gw, rs.finished[gw])
        except Exception as exc:          # một vòng hỏng không kéo sập cả bảng
            log.warning("Không lấy được /event/%s/live/: %s", gw, exc)
            failed.append(gw)
            continue
        ok.append(gw)
        for pid, el in data.items():
            stats, explain = el.get("stats") or {}, el.get("explain") or []
            mins = int(stats.get("minutes") or 0)
            p = players.get(pid)
            if mins <= 0 or p is None:
                continue
            op = oracle_points(stats, explain, p.element_type)
            pts = _points_by_identifier(explain)
            a = agg.setdefault(pid, {
                "minutes": 0, "games": 0, "actual": 0.0, "bonus": 0.0, "oracle": 0.0,
                "attack_luck": 0.0, "defence_luck": 0.0,
                "goals": 0, "assists": 0, "xg": 0.0, "xa": 0.0,
            })
            a["minutes"] += mins
            a["games"] += 1
            a["actual"] += float(stats.get("total_points") or 0)
            a["bonus"] += pts.get("bonus", 0.0)
            a["oracle"] += op["total"]
            a["attack_luck"] += (sum(pts.get(i, 0.0) for i in _ATTACK_IDS)
                                 - op["goals"] - op["assists"])
            a["defence_luck"] += (sum(pts.get(i, 0.0) for i in _DEFENCE_IDS)
                                  - op["clean_sheet"] - op["conceded"])
            a["goals"] += int(stats.get("goals_scored") or 0)
            a["assists"] += int(stats.get("assists") or 0)
            a["xg"] += float(stats.get("expected_goals") or 0)
            a["xa"] += float(stats.get("expected_assists") or 0)

    min_minutes = round(min_minutes_per_gw * len(ok))
    # Vòng đang đá dở (FPL chưa chốt): chưa vào bảng, nhưng trang cần biết để
    # nói rõ "vòng gần nhất" là vòng nào.
    in_progress = rs.current if rs.current is not None and rs.current not in rs.finished else None
    next_gw = planning_start_gw(db)
    next_xp = {pid: pp.xp for pid, pp in projections_for_gw(db, next_gw).items()}

    rows = []
    for pid, a in agg.items():
        if a["minutes"] < max(1, min_minutes):
            continue
        p = players[pid]
        deserved = a["oracle"] + a["bonus"]
        rows.append({
            "id": pid,
            "name": p.web_name,
            "team": teams.get(p.team_id, "?"),
            "position": POSITION_LABEL.get(p.element_type, "?"),
            "price": round((p.now_cost or 0) / 10, 1),
            "ownership": round(float(p.selected_by_percent or 0), 1),
            "status": p.status,
            "chance_next": p.chance_of_playing_next_round,
            "minutes": a["minutes"],
            "games": a["games"],
            "actual": round(a["actual"]),
            "bonus": round(a["bonus"]),
            "deserved": round(deserved, 1),
            "luck": round(a["actual"] - deserved, 1),
            "attack_luck": round(a["attack_luck"], 1),
            "defence_luck": round(a["defence_luck"], 1),
            "goals": a["goals"],
            "xg": round(a["xg"], 2),
            "assists": a["assists"],
            "xa": round(a["xa"], 2),
            "next_xp": None if pid not in next_xp else round(next_xp[pid], 2),
        })
    rows.sort(key=lambda r: (r["luck"], -r["deserved"]))

    return {
        "season": scoring.SEASON,
        "window": last,
        "gameweeks": ok,
        "gameweeks_failed": failed,
        "min_minutes": min_minutes,
        "next_gameweek": next_gw,
        "in_progress_gameweek": in_progress,
        "players": rows,
    }


# ------------------------------------------------------- xuất dòng đã khoá ----
SNAPSHOT_FIELDS = (
    "gameweek", "player_id", "team_id", "element_type", "model_version",
    "p_start", "xmins", "xp", "p_haul", "baseline_market_xp",
    "actual_points", "actual_minutes", "actual_started",
)


def snapshot_rows(db: Session) -> dict:
    """Mọi dự báo đã đóng băng của các vòng đã đá xong trong mùa, dạng bảng gọn.

    Để chạy thử một thay đổi engine trên đúng thứ mô hình đã nói TRƯỚC deadline
    (vd. chia lại P(đá chính) theo đội) mà không cần quyền đọc DB production.
    Chỉ đọc; không có gì ở đây không hiện sẵn trên trang dưới dạng khác.
    `team_id` là CLB hiện tại của cầu thủ — người đổi CLB giữa mùa sẽ lệch đội
    ở những vòng trước khi chuyển.
    """
    from app import scoring

    season = scoring.SEASON
    finished = [
        g for (g,) in db.execute(
            select(Gameweek.id).where(Gameweek.finished.is_(True))
        ).all()
    ]
    players = {
        pid: (team, pos) for pid, team, pos in db.execute(
            select(Player.id, Player.team_id, Player.element_type)
        ).all()
    }
    snaps = db.scalars(
        select(ProjectionSnapshot).where(
            ProjectionSnapshot.season == season,
            ProjectionSnapshot.gameweek.in_(finished or [-1]),
        ).order_by(ProjectionSnapshot.gameweek, ProjectionSnapshot.player_id)
    ).all()

    def f(x, nd=4):
        return None if x is None else round(float(x), nd)

    rows = []
    for s in snaps:
        team, pos = players.get(s.player_id, (None, None))
        rows.append([
            s.gameweek, s.player_id, team, pos, s.model_version,
            f(s.p_start), f(s.xmins, 2), f(s.xp), f(s.p_haul), f(s.baseline_market_xp),
            s.actual_points, s.actual_minutes,
            None if s.actual_started is None else bool(s.actual_started),
        ])
    return {
        "season": season,
        "gameweeks": sorted({r[0] for r in rows}),
        "fields": list(SNAPSHOT_FIELDS),
        "rows": rows,
    }

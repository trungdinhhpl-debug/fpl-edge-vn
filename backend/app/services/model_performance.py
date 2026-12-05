"""Model Performance — đo chất lượng dự báo bằng kết quả thật.

Mọi chỉ số ở đây cần **kết quả đã xảy ra**. Mùa 2026/27 chưa đá vòng nào (hạn vòng
1: 2026-08-21), nên hôm nay **không một ô nào có số** — và đó là câu trả lời đúng,
không phải lỗi. Mỗi chỉ số vì thế trả về `status` + `unlock`: điều kiện cụ thể để
nó có số, thay vì một dấu gạch ngang không giải thích gì.

Ba trạng thái, cố tình phân biệt:

  * `ok`             — có số, kèm `n` là cỡ mẫu.
  * `no_data`        — chỉ số này đo được, nhưng chưa đủ dữ liệu. `unlock` nói cần gì.
  * `not_applicable` — chỉ số này **không định nghĩa được** cho cột đó. Ví dụ Brier
                       P(start) cho baseline "FPL form": form là một con số điểm,
                       nó không phát ra xác suất ra sân nào để mà chấm. Gộp nó vào
                       `no_data` sẽ khiến người đọc chờ một con số không bao giờ tới.

Điều kiện nền: dự báo phải được **đóng băng trước deadline** (`ProjectionSnapshot`).
`player_projections` bị xoá và ghi lại mỗi lần chạy engine, nên nếu không chụp
trước thì sau vòng đấu không còn gì để so — xem docstring của bảng đó.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.services.common import iso_utc
from app.models import (
    Gameweek,
    Player,
    PlayerGameweekStat,
    PlayerProjection,
    ProjectionSnapshot,
)

# Chỉ chấm những cầu thủ mô hình thật sự dự báo là có ra sân. Gộp cả 500 cầu thủ
# xP≈0 vào sẽ làm MAE trông rất đẹp mà không nói gì về chất lượng: đoán "0 điểm"
# cho một hậu vệ dự bị hầu như luôn đúng.
MIN_XMINS_FOR_SCORING = 20.0

# Cỡ mẫu tối thiểu để công bố một chỉ số. Spearman trên 3 cầu thủ là số vô nghĩa.
MIN_SAMPLE = 30


@dataclass
class Metric:
    """Một ô trong bảng: hoặc có số, hoặc nói rõ vì sao chưa có."""

    label: str
    value: float | None = None
    n: int = 0
    status: str = "no_data"
    unlock: str = ""
    better: str = "high"        # high | low — hướng nào là tốt hơn
    note: str = ""
    display: str = ""           # số đã định dạng cho người đọc, nếu cần

    def as_dict(self) -> dict:
        return {
            "label": self.label,
            "value": None if self.value is None else round(self.value, 4),
            "n": self.n,
            "status": self.status,
            "unlock": self.unlock,
            "better": self.better,
            "note": self.note,
            "display": self.display,
        }


def _na(label: str, why: str, better: str = "high") -> Metric:
    return Metric(label=label, status="not_applicable", unlock=why, better=better)


# ------------------------------------------------------------ toán thống kê ----
def spearman(pred: list[float], actual: list[float]) -> float | None:
    """Tương quan hạng Spearman = Pearson trên hạng, có xử lý đồng hạng.

    Đồng hạng phải nhận hạng trung bình, không phải thứ tự xuất hiện: rất nhiều cầu
    thủ cùng 2 điểm, xử lý sai thì hệ số phụ thuộc vào thứ tự đọc từ database.
    """
    n = len(pred)
    if n < 3 or len(actual) != n:
        return None

    def ranks(xs: list[float]) -> list[float]:
        order = sorted(range(n), key=lambda i: xs[i])
        out = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and xs[order[j + 1]] == xs[order[i]]:
                j += 1
            avg = (i + j) / 2.0 + 1.0
            for k in range(i, j + 1):
                out[order[k]] = avg
            i = j + 1
        return out

    rp, ra = ranks(pred), ranks(actual)
    mp, ma = sum(rp) / n, sum(ra) / n
    num = sum((rp[i] - mp) * (ra[i] - ma) for i in range(n))
    dp = math.sqrt(sum((rp[i] - mp) ** 2 for i in range(n)))
    da = math.sqrt(sum((ra[i] - ma) ** 2 for i in range(n)))
    if dp == 0 or da == 0:
        return None
    return num / (dp * da)


def mae(pred: list[float], actual: list[float]) -> float | None:
    if not pred:
        return None
    return sum(abs(p - a) for p, a in zip(pred, actual)) / len(pred)


def rmse(pred: list[float], actual: list[float]) -> float | None:
    if not pred:
        return None
    return math.sqrt(sum((p - a) ** 2 for p, a in zip(pred, actual)) / len(pred))


def top_k_precision(pred: list[float], actual: list[float], k: int = 10) -> float | None:
    """Trong k người mô hình xếp cao nhất, bao nhiêu phần trăm thuộc top-k thật.

    Đồng điểm ở biên top-k thật được tính là thuộc top-k (nếu không, hai cầu thủ
    cùng điểm sẽ được đối xử khác nhau chỉ vì thứ tự sắp xếp).
    """
    n = len(pred)
    if n < k or len(actual) != n:
        return None
    pred_top = sorted(range(n), key=lambda i: -pred[i])[:k]
    cutoff = sorted(actual, reverse=True)[k - 1]
    hit = sum(1 for i in pred_top if actual[i] >= cutoff)
    return hit / k


def brier(probs: list[float], outcomes: list[bool]) -> float | None:
    """Brier score = trung bình (xác suất − kết quả)². Càng THẤP càng tốt."""
    if not probs:
        return None
    return sum((p - (1.0 if o else 0.0)) ** 2 for p, o in zip(probs, outcomes)) / len(probs)


def calibration_error(probs: list[float], outcomes: list[bool],
                      bins: int = 10) -> tuple[float | None, list[dict]]:
    """Sai số hiệu chuẩn kỳ vọng (ECE) + chi tiết từng khoảng.

    Chia xác suất dự báo thành các khoảng, so tần suất xảy ra THẬT trong mỗi khoảng
    với xác suất trung bình mà mô hình nói. Mô hình hiệu chuẩn tốt thì "nói 20%" sẽ
    xảy ra khoảng 20% số lần. ECE là bình quân gia quyền của độ lệch đó — càng
    THẤP càng tốt. Trả kèm từng khoảng vì một ECE gộp có thể che mất việc mô hình
    quá tự tin ở đầu trên và quá dè dặt ở đầu dưới.
    """
    if not probs:
        return None, []
    buckets: list[list[tuple[float, bool]]] = [[] for _ in range(bins)]
    for p, o in zip(probs, outcomes):
        idx = min(bins - 1, max(0, int(p * bins)))
        buckets[idx].append((p, o))

    total = len(probs)
    ece = 0.0
    detail = []
    for i, b in enumerate(buckets):
        if not b:
            continue
        avg_p = sum(x[0] for x in b) / len(b)
        freq = sum(1 for x in b if x[1]) / len(b)
        ece += (len(b) / total) * abs(avg_p - freq)
        detail.append({
            "bin": f"{i / bins:.0%}–{(i + 1) / bins:.0%}",
            "n": len(b),
            "predicted": round(avg_p, 4),
            "observed": round(freq, 4),
        })
    return ece, detail


# --------------------------------------------------------------- chụp ảnh ------
def _log_baseline_failure(exc: Exception) -> None:
    """Baseline hỏng thì ghi log rồi đi tiếp — không được kéo theo snapshot chính.

    Mất baseline làm mất một cột so sánh; mất snapshot làm mất VĨNH VIỄN khả năng
    chấm vòng đó. Hai mức thiệt hại khác hẳn nhau nên không gộp chung try/except.
    """
    import logging

    logging.getLogger(__name__).warning(
        "Không tính được baseline kèo: %s — snapshot vẫn được ghi.", exc
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def capture_snapshots(db: Session, gameweek: int | None = None) -> dict:
    """Đóng băng dự báo của vòng sắp tới, kèm baseline chụp cùng lúc.

    Gọi được nhiều lần: trước deadline thì cập nhật (dự báo mới nhất trước giờ
    chốt là bản đáng chấm), sau deadline thì **khoá** và không sửa nữa. Việc khoá
    chính là điều bảo đảm chống data leakage — một lần chạy sau khi biết đội hình
    ra sân không thể lặng lẽ sửa lại dự báo.
    """
    from app import scoring

    season = scoring.SEASON
    if gameweek is None:
        nxt = db.scalar(select(Gameweek).where(Gameweek.is_next.is_(True)))
        if nxt is None:
            nxt = db.scalars(
                select(Gameweek).where(Gameweek.finished.is_(False))
                .order_by(Gameweek.id)
            ).first()
        if nxt is None:
            return {"ok": False, "reason": "Không xác định được vòng sắp tới."}
        gameweek = nxt.id

    gw_row = db.get(Gameweek, gameweek)
    deadline = _aware(gw_row.deadline_time) if gw_row else None
    past_deadline = bool(deadline and _now() >= deadline)

    projs = db.scalars(
        select(PlayerProjection).where(PlayerProjection.gameweek == gameweek)
    ).all()
    if not projs:
        return {"ok": False, "reason": f"Chưa có dự báo cho GW{gameweek}."}

    # Baseline kèo tính NGAY TẠI ĐÂY, cùng lượt với dự báo chính: chụp lệch thời
    # điểm là so gian lận (một bên biết tin đội hình muộn hơn bên kia).
    market_xp: dict[tuple[int, int], float] = {}
    try:
        from app.engine.projections import build_projections

        market_xp = build_projections(
            db, horizon=1, market_only=True, persist=False
        ).get("xp", {})
    except Exception as exc:      # baseline hỏng không được làm hỏng snapshot chính
        market_xp = {}
        _log_baseline_failure(exc)

    players = {p.id: p for p in db.scalars(select(Player)).all()}
    existing = {
        s.player_id: s
        for s in db.scalars(
            select(ProjectionSnapshot).where(
                ProjectionSnapshot.season == season,
                ProjectionSnapshot.gameweek == gameweek,
            )
        ).all()
    }

    written = locked = skipped = 0
    for pr in projs:
        row = existing.get(pr.player_id)
        if row is not None and row.is_locked:
            skipped += 1
            continue
        if row is None:
            row = ProjectionSnapshot(
                season=season, gameweek=gameweek, player_id=pr.player_id
            )
            db.add(row)
        p = players.get(pr.player_id)
        row.captured_at = _now()
        row.deadline_time = deadline
        row.model_version = pr.model_version or settings.model_version
        row.xp = pr.xp
        row.p_start = pr.p_start
        row.p_haul = pr.p_haul
        row.xmins = pr.xmins
        row.baseline_form = float(p.form) if p and p.form is not None else None
        # None khi trận không có kèo — không lấy mô hình nội bộ điền vào chỗ đó
        row.baseline_market_xp = market_xp.get((pr.player_id, gameweek))
        row.is_locked = past_deadline
        written += 1
        if past_deadline:
            locked += 1

    db.flush()
    return {
        "ok": True,
        "season": season,
        "gameweek": gameweek,
        "written": written,
        "locked": locked,
        "skipped_already_locked": skipped,
        "deadline": iso_utc(deadline) if deadline else None,
        "past_deadline": past_deadline,
    }


CAPTAIN_PICKS_PER_LIST = 3


def capture_captain_picks(db: Session, gameweek: int | None = None,
                          top_n: int = CAPTAIN_PICKS_PER_LIST) -> dict:
    """Đóng băng lựa chọn đội trưởng của cả bốn bảng xếp hạng.

    Trang Đội trưởng tính tại chỗ mỗi lần mở, nên nếu không lưu thì sau vòng đấu
    không còn biết hệ thống đã khuyên ai. Lưu `top_n` người mỗi bảng để đo được cả
    "chọn đúng số 1" lẫn "người hay nhất có nằm trong nhóm đầu ta đưa ra".
    """
    from app import scoring
    from app.models import CaptainPick
    from app.services.captains import captain_ranking

    season = scoring.SEASON
    if gameweek is None:
        nxt = db.scalar(select(Gameweek).where(Gameweek.is_next.is_(True)))
        if nxt is None:
            nxt = db.scalars(
                select(Gameweek).where(Gameweek.finished.is_(False))
                .order_by(Gameweek.id)
            ).first()
        if nxt is None:
            return {"ok": False, "reason": "Không xác định được vòng sắp tới."}
        gameweek = nxt.id

    gw_row = db.get(Gameweek, gameweek)
    deadline = _aware(gw_row.deadline_time) if gw_row else None
    past_deadline = bool(deadline and _now() >= deadline)

    try:
        board = captain_ranking(db, gameweek, limit=max(top_n, 3))
    except Exception as exc:
        _log_baseline_failure(exc)
        return {"ok": False, "reason": f"Không dựng được bảng đội trưởng: {exc}"}

    existing = {
        (c.list_kind, c.rank): c
        for c in db.scalars(
            select(CaptainPick).where(
                CaptainPick.season == season, CaptainPick.gameweek == gameweek
            )
        ).all()
    }

    written = skipped = 0
    for kind, block in (board.get("lists") or {}).items():
        for c in (block.get("players") or [])[:top_n]:
            rank = int(c.get("rank") or 0)
            if rank <= 0:
                continue
            row = existing.get((kind, rank))
            if row is not None and row.is_locked:
                skipped += 1
                continue
            if row is None:
                row = CaptainPick(
                    season=season, gameweek=gameweek, list_kind=kind, rank=rank
                )
                db.add(row)
            row.player_id = int(c["id"])
            row.captain_xp = float(c.get("captain_xp") or 0.0)
            row.ceiling = float(c.get("ceiling") or 0.0)
            row.projected_eo = c.get("projected_eo")
            row.captured_at = _now()
            row.deadline_time = deadline
            row.is_locked = past_deadline
            row.model_version = settings.model_version
            written += 1

    db.flush()
    return {
        "ok": True,
        "season": season,
        "gameweek": gameweek,
        "written": written,
        "skipped_already_locked": skipped,
        "lists": sorted((board.get("lists") or {}).keys()),
        "top_n": top_n,
        "past_deadline": past_deadline,
    }


def captain_hit_rate(db: Session) -> dict:
    """Tỷ lệ chọn đúng đội trưởng, tính riêng cho từng bảng xếp hạng.

    Định nghĩa "đúng": lựa chọn số 1 ghi điểm cao nhất trong **toàn bộ cầu thủ mà
    mô hình dự báo sẽ ra sân** ở vòng đó (xMins ≥ ngưỡng chấm điểm).

    Đây là một cái bar CỐ TÌNH khó, và bản đầu đã định nghĩa sai theo hướng dễ: lấy
    "cao nhất trong 3 người ta tự lưu", tức chỉ kiểm #1 có hơn #2 và #3 — tự chấm
    mình, con số sẽ đẹp mà không nói được gì. Không dùng "cao nhất trong đội của
    bạn" vì đội hình lúc deadline không được lưu; một định nghĩa cần dữ liệu không
    có sẽ ra một con số không kiểm được.

    Vì bar khó, `hit_rate` sẽ nhỏ và `top_n_hit_rate` (người hay nhất có nằm trong
    nhóm đầu ta đưa ra) mới là số nên đọc để so giữa các bảng xếp hạng.
    """
    from app import scoring
    from app.models import CaptainPick

    picks = db.scalars(
        select(CaptainPick).where(CaptainPick.season == scoring.SEASON)
    ).all()
    if not picks:
        return {"n_gameweeks": 0, "by_list": {}, "picks_archived": 0}

    snaps = db.scalars(
        select(ProjectionSnapshot).where(
            ProjectionSnapshot.season == scoring.SEASON,
            ProjectionSnapshot.actual_points.is_not(None),
        )
    ).all()
    actual = {(r.gameweek, r.player_id): float(r.actual_points or 0) for r in snaps}
    if not actual:
        return {"n_gameweeks": 0, "by_list": {}, "picks_archived": len(picks)}

    # Mẫu so sánh: TOÀN BỘ cầu thủ mô hình dự báo sẽ ra sân ở vòng đó — không phải
    # chỉ mấy người ta tự đề xuất.
    best_by_gw: dict[int, float] = {}
    pool_size: dict[int, int] = {}
    for r in snaps:
        if (r.xmins or 0) < MIN_XMINS_FOR_SCORING:
            continue
        pts = float(r.actual_points or 0)
        best_by_gw[r.gameweek] = max(best_by_gw.get(r.gameweek, pts), pts)
        pool_size[r.gameweek] = pool_size.get(r.gameweek, 0) + 1

    by_gw: dict[int, list] = {}
    for p in picks:
        by_gw.setdefault(p.gameweek, []).append(p)

    out: dict[str, dict] = {}
    scored_gws: set[int] = set()
    for gw, rows in by_gw.items():
        best = best_by_gw.get(gw)
        if best is None or pool_size.get(gw, 0) < 2:
            continue
        scored_gws.add(gw)
        for kind in {r.list_kind for r in rows}:
            k = out.setdefault(kind, {"hit": 0, "top_n_hit": 0, "n": 0})
            k["n"] += 1
            top1 = next(
                (r for r in rows if r.list_kind == kind and r.rank == 1), None
            )
            if top1 and actual.get((gw, top1.player_id)) == best:
                k["hit"] += 1
            group = [
                actual.get((gw, r.player_id))
                for r in rows if r.list_kind == kind
            ]
            if best in [g for g in group if g is not None]:
                k["top_n_hit"] += 1

    return {
        "n_gameweeks": len(scored_gws),
        "picks_archived": len(picks),
        "comparison_pool": (
            f"Cao nhất trong toàn bộ cầu thủ có xMins ≥ {MIN_XMINS_FOR_SCORING} của "
            f"vòng đó (cỡ mẫu mỗi vòng: "
            f"{min(pool_size.values()) if pool_size else 0}–"
            f"{max(pool_size.values()) if pool_size else 0} cầu thủ). Bar cố tình khó: "
            f"chọn đúng người ghi cao nhất trong vài trăm người là chuyện hiếm, nên "
            f"đọc `top_n_hit_rate` để so giữa các bảng."
        ),
        "by_list": {
            kind: {
                "hit_rate": (v["hit"] / v["n"]) if v["n"] else None,
                "top_n_hit_rate": (v["top_n_hit"] / v["n"]) if v["n"] else None,
                "n": v["n"],
            }
            for kind, v in out.items()
        },
    }


def fill_outcomes(db: Session, gameweek: int | None = None) -> dict:
    """Đổ kết quả thật vào snapshot, từ `player_gameweek_stats`.

    Chỉ đổ cho vòng đã `finished`: điểm giữa vòng còn đổi (bonus chốt muộn, VAR,
    điều chỉnh dữ liệu), chấm mô hình bằng số chưa chốt là tự tạo nhiễu.
    """
    from app import scoring

    season = scoring.SEASON
    q = select(Gameweek).where(Gameweek.finished.is_(True))
    if gameweek is not None:
        q = q.where(Gameweek.id == gameweek)
    finished_gws = [g.id for g in db.scalars(q).all()]
    if not finished_gws:
        return {"ok": False, "reason": "Chưa có vòng nào kết thúc."}

    filled = 0
    missing_stats = 0
    for gw in finished_gws:
        stats = {
            s.player_id: s
            for s in db.scalars(
                select(PlayerGameweekStat).where(PlayerGameweekStat.gameweek == gw)
            ).all()
        }
        if not stats:
            missing_stats += 1
            continue
        rows = db.scalars(
            select(ProjectionSnapshot).where(
                ProjectionSnapshot.season == season,
                ProjectionSnapshot.gameweek == gw,
            )
        ).all()
        for r in rows:
            s = stats.get(r.player_id)
            if s is None:
                # không có dòng thống kê = không nằm trong đội hình đăng ký
                r.actual_points = 0
                r.actual_minutes = 0
                r.actual_started = False
            else:
                r.actual_points = int(s.total_points or 0)
                r.actual_minutes = int(s.minutes or 0)
                r.actual_started = bool((s.starts or 0) > 0)
            r.outcome_filled_at = _now()
            filled += 1

    db.flush()
    return {
        "ok": True,
        "gameweeks": finished_gws,
        "filled": filled,
        "gameweeks_without_stats": missing_stats,
        "note": (
            "Cần đồng bộ chi tiết (`player_gameweek_stats`) mới có kết quả từng "
            "vòng; đồng bộ nhanh không lấy bảng đó."
        ) if missing_stats else "",
    }


def market_baseline_status() -> dict:
    """Baseline kèo: cùng engine, chỉ khác nguồn sức mạnh đội.

    Nhà cái không ra giá cho điểm FPL của từng cầu thủ, nên mọi baseline kèo ở cấp
    cầu thủ đều phải đi qua một mô hình phân bổ. Cách trung thực nhất là dùng ĐÚNG
    engine hiện tại và chỉ thay một thứ: sức mạnh đội lấy hoàn toàn từ kèo
    (`market_weight = 1.0`) thay vì pha với mô hình nội bộ. Nhờ vậy chênh lệch đo
    được đúng là "sức mạnh đội đến từ đâu", không lẫn khác biệt về cách tính.

    Chỉ tính cho trận CÓ kèo. Trận không có kèo thì engine rơi về mô hình nội bộ,
    và một baseline như thế thật ra là chính mô hình đội lốt.
    """
    return {
        "wired": True,
        "definition": (
            "Cùng engine, chỉ khác một chỗ: sức mạnh đội lấy hoàn toàn từ kèo "
            "(market_weight = 1.0, không hạ trọng số theo độ mỏng thị trường). "
            "Chỉ tính cho trận có kèo; trận không có kèo để trống."
        ),
        "why_not_yet": "",
        # Cảnh báo phải đọc TRƯỚC khi so hai cột, không phải sau.
        "caveat": (
            f"Đây là baseline YẾU về mặt phân biệt: mô hình chính đã pha "
            f"{settings.odds_market_weight:.0%} kèo rồi, nên chuyển sang 100% kèo chỉ "
            f"dịch phần {1 - settings.odds_market_weight:.0%} còn lại. Đo trên GW1: "
            f"chênh lệch xP trung bình 0.074 điểm, lớn nhất 0.675. Hai cột gần nhau "
            f"KHÔNG có nghĩa 'mô hình chỉ ngang nhà cái' — nghĩa là mô hình đã CHỨA "
            f"nhà cái. Muốn tách hẳn thì phải đặt odds_market_weight = 0 cho cột mô "
            f"hình, và đó là một câu hỏi khác."
        ),
    }


# ------------------------------------------------------------- bảng chỉ số ----
@dataclass
class _Scored:
    """Tập mẫu đã có cả dự báo lẫn kết quả."""

    xp: list[float] = field(default_factory=list)
    form: list[float] = field(default_factory=list)
    actual: list[float] = field(default_factory=list)
    p_start: list[float] = field(default_factory=list)
    started: list[bool] = field(default_factory=list)
    p_haul: list[float] = field(default_factory=list)
    hauled: list[bool] = field(default_factory=list)
    n_form: int = 0
    gameweeks: set[int] = field(default_factory=set)
    # baseline kèo chỉ có ở trận có kèo, nên nó có tập mẫu RIÊNG — ghép cặp
    # (dự báo, kết quả) tại chỗ thay vì căn theo chỉ số của danh sách chính
    market_pairs: list[tuple[float, float]] = field(default_factory=list)


def _collect(db: Session) -> _Scored:
    from app import scoring

    rows = db.scalars(
        select(ProjectionSnapshot).where(
            ProjectionSnapshot.season == scoring.SEASON,
            ProjectionSnapshot.actual_points.is_not(None),
        )
    ).all()
    out = _Scored()
    for r in rows:
        if (r.xmins or 0) < MIN_XMINS_FOR_SCORING:
            continue
        actual = float(r.actual_points or 0)
        out.xp.append(r.xp)
        out.actual.append(actual)
        out.p_start.append(r.p_start)
        out.started.append(bool(r.actual_started))
        out.p_haul.append(r.p_haul)
        out.hauled.append(actual >= 10)
        out.gameweeks.add(r.gameweek)
        if r.baseline_form is not None:
            out.form.append(r.baseline_form)
            out.n_form += 1
        else:
            out.form.append(float("nan"))
        if r.baseline_market_xp is not None:
            out.market_pairs.append((r.baseline_market_xp, actual))
    return out


def _need(n: int, what: str) -> str:
    return (
        f"Cần ít nhất {MIN_SAMPLE} quan sát đã có kết quả (hiện {n}). {what}"
    )


def _is_degenerate(xs: list[float]) -> bool:
    """Dự báo không có phương sai thì không phải một dự báo.

    FPL đặt lại `form` về 0 cho MỌI cầu thủ khi mùa mới mở (khác với tổng cả-mùa,
    vẫn giữ số của mùa trước — một bất đối xứng dễ sập bẫy). Trước vòng 1 cột
    baseline form vì thế là hằng số 0: Spearman không định nghĩa được, còn MAE/RMSE
    vẫn ra số nhưng chúng chỉ đang đo điểm trung bình của giải, không đo baseline
    nào cả. In những con số đó ra là mời người đọc so mô hình với một cột rỗng.
    """
    if len(xs) < 2:
        return True
    first = xs[0]
    return all(x == first for x in xs)


def scored_model_versions(db: Session) -> list[dict]:
    """Phiên bản engine ĐÃ SINH RA từng vòng đã chấm — không phải phiên bản đang chạy.

    Chỉ số ở trang này đo những dự báo bị ĐÓNG BĂNG trước deadline. Engine đổi sau
    đó thì các con số vẫn mô tả engine cũ, nhưng đầu trang lại in phiên bản của mã
    đang chạy — nên người đọc kết luận "engine hiện tại đạt Spearman 0.25" cho một
    engine chưa từng được đo. Thực tế 2026-08-26: vòng 1 được chấm là bộ do
    `xp-0.6.0` đóng băng, trong khi mã đang chạy là `xp-0.9.0`; giữa hai mốc đó
    engine đã thay prior phút thi đấu, thêm nền lịch sử cầu thủ và vá λ bàn thua.

    Trả về từng vòng kèm nhãn của chính nó, để trang nói được điều đúng.
    """
    # Nhập tại chỗ như phần còn lại của file: `scoring.SEASON` được `load_rules`
    # cập nhật TẠI CHỖ khi đồng bộ, nên buộc `from app import scoring` ở đây.
    from app import scoring

    rows = db.execute(
        select(
            ProjectionSnapshot.gameweek,
            ProjectionSnapshot.model_version,
            func.count(ProjectionSnapshot.id),
        )
        .where(
            ProjectionSnapshot.season == scoring.SEASON,
            ProjectionSnapshot.actual_points.is_not(None),
        )
        .group_by(ProjectionSnapshot.gameweek, ProjectionSnapshot.model_version)
        .order_by(ProjectionSnapshot.gameweek)
    ).all()
    out = [
        {"gameweek": gw, "model_version": mv, "scored": n}
        for gw, mv, n in rows
    ]
    running = settings.model_version
    stale = sorted({r["model_version"] for r in out if r["model_version"] != running})
    for r in out:
        r["is_running_version"] = r["model_version"] == running
    if stale:
        out.append({
            "note": (
                "Các chỉ số dưới đây đo engine đã đóng băng dự báo, KHÔNG phải "
                f"engine đang chạy ({running}). Phiên bản đã được chấm: "
                + ", ".join(stale)
                + ". Đừng đọc chúng như đánh giá của mã hiện tại."
            )
        })
    return out


def observed_bonus_pool(db: Session) -> dict:
    """Quỹ bonus THỰC TẾ mỗi trận, đo từ kết quả — không phải hằng số giả định.

    `engine/bonus.allocate` chia đúng `BONUS_POOL_PER_MATCH = 6.0` mỗi trận, và có
    test cưỡng chế tổng bằng 6. Nhưng 6 là giá trị PHỔ BIẾN NHẤT, không phải giá
    trị trung bình: hoà BPS làm FPL trao thêm. Đo vòng 1 mùa 2026/27 — 8/10 trận
    đúng 6, một trận [3,2,2,2] = 9, một trận [3,2,1,1] = 7, tổng 64 thay vì 60.

    Chưa đủ cơ sở để đổi hằng số từ một vòng, nên chỗ này ĐO chứ không sửa. Khi
    `matches` đủ lớn mà `mean` vẫn nằm trên 6 một cách ổn định thì mới chỉnh —
    và lúc đó đây chính là bằng chứng.
    """
    from app.engine.bonus import BONUS_POOL_PER_MATCH
    from app.models import PlayerGameweekStat

    rows = db.execute(
        select(
            PlayerGameweekStat.fixture_id,
            func.sum(PlayerGameweekStat.bonus),
        )
        .where(PlayerGameweekStat.bonus > 0)
        .group_by(PlayerGameweekStat.fixture_id)
    ).all()
    totals = [float(t or 0) for _, t in rows]
    if not totals:
        return {
            "assumed": BONUS_POOL_PER_MATCH,
            "matches": 0,
            "status": "chưa có dữ liệu",
            "note": (
                "Cần `player_gameweek_stats` — bật SYNC_PLAYERS_DETAIL và đợi một "
                "vòng kết thúc."
            ),
        }
    mean = sum(totals) / len(totals)
    return {
        "assumed": BONUS_POOL_PER_MATCH,
        "observed_mean": round(mean, 3),
        "observed_total": round(sum(totals), 1),
        "matches": len(totals),
        "exactly_six": sum(1 for t in totals if abs(t - 6.0) < 1e-9),
        "above_six": sum(1 for t in totals if t > 6.0 + 1e-9),
        "shortfall_pct": round(100 * (mean - BONUS_POOL_PER_MATCH) / BONUS_POOL_PER_MATCH, 2),
        "note": (
            "Quỹ 6 điểm là giá trị phổ biến nhất, không phải trung bình — hoà BPS "
            "làm FPL trao thêm. Đây là số ĐO ĐƯỢC; hằng số chỉ nên đổi khi mẫu đủ "
            "lớn, không phải sau một vòng."
        ),
    }


def player_metrics(db: Session) -> dict:
    """Sáu chỉ số dự báo cầu thủ × ba cột (mô hình / form FPL / kèo)."""
    s = _collect(db)
    n = len(s.xp)
    ready = n >= MIN_SAMPLE
    unlock = _need(n, "Snapshot được chấm sau khi vòng đấu kết thúc.")

    # cặp (dự báo, thực tế) chỉ gồm những dòng có baseline form
    form_pairs = [
        (f, a) for f, a in zip(s.form, s.actual) if not math.isnan(f)
    ]
    fp = [x[0] for x in form_pairs]
    fa = [x[1] for x in form_pairs]
    form_degenerate = _is_degenerate(fp) if fp else True
    form_ready = len(fp) >= MIN_SAMPLE and not form_degenerate
    if form_degenerate and len(fp) >= MIN_SAMPLE:
        form_unlock = (
            "Cột này chưa có thông tin: FPL đặt lại `form` về 0 cho MỌI cầu thủ khi "
            "mùa mới mở, nên trước vòng 1 nó là hằng số. MAE/RMSE vẫn ra số nhưng "
            "chúng chỉ đo điểm trung bình của giải, không đo baseline nào — nên để "
            "trống. Cột sẽ có số sau vài vòng, khi `form` bắt đầu phân hoá."
        )
    else:
        form_unlock = _need(
            len(fp), "Baseline form được đóng băng cùng lúc với dự báo."
        )

    mk = market_baseline_status()
    mkt_pred = [x[0] for x in s.market_pairs]
    mkt_act = [x[1] for x in s.market_pairs]
    mk_degenerate = _is_degenerate(mkt_pred) if mkt_pred else True
    mk_ready = len(mkt_pred) >= MIN_SAMPLE and not mk_degenerate
    if not mkt_pred:
        mk_unlock = (
            "Chưa có trận nào có kèo trong số đã chấm. Baseline này chỉ tính cho "
            "trận CÓ kèo — trận không có kèo thì engine rơi về mô hình nội bộ, và "
            "một baseline như vậy thật ra là chính mô hình đội lốt."
        )
    elif mk_degenerate:
        mk_unlock = (
            f"Baseline kèo không có phương sai trên {len(mkt_pred)} quan sát — kiểm tra "
            f"lại dữ liệu kèo."
        )
    else:
        mk_unlock = _need(len(mkt_pred), "Baseline kèo được đóng băng cùng lúc với dự báo.")

    def model(label: str, fn, better: str = "high", note: str = "") -> Metric:
        if not ready:
            return Metric(label=label, status="no_data", unlock=unlock, better=better,
                          note=note)
        v = fn()
        if v is None:
            return Metric(label=label, status="no_data", unlock=unlock, better=better,
                          note=note)
        return Metric(label=label, value=v, n=n, status="ok", better=better, note=note)

    def base_form(label: str, fn, better: str = "high") -> Metric:
        if not form_ready:
            return Metric(label=label, status="no_data", unlock=form_unlock,
                          better=better)
        v = fn()
        if v is None:
            return Metric(label=label, status="no_data", unlock=form_unlock,
                          better=better)
        return Metric(label=label, value=v, n=len(fp), status="ok", better=better)

    def base_market(label: str, fn=None, better: str = "high") -> Metric:
        if fn is None or not mk_ready:
            return Metric(label=label, status="no_data", unlock=mk_unlock,
                          better=better)
        v = fn()
        if v is None:
            return Metric(label=label, status="no_data", unlock=mk_unlock,
                          better=better)
        return Metric(
            label=label, value=v, n=len(mkt_pred), status="ok", better=better,
            note="Chỉ gồm trận có kèo.",
        )

    ece, ece_detail = (
        calibration_error(s.p_haul, s.hauled) if ready else (None, [])
    )

    rows = [
        {
            "metric": "Spearman rank correlation",
            "explain": (
                "Tương quan hạng giữa xP và điểm thật. Đo khả năng XẾP ĐÚNG THỨ TỰ "
                "cầu thủ — thứ quyết định chọn ai, chứ không phải đoán đúng con số."
            ),
            "model": model("Spearman", lambda: spearman(s.xp, s.actual)).as_dict(),
            "baseline_form": base_form("Spearman", lambda: spearman(fp, fa)).as_dict(),
            "baseline_market": base_market(
                "Spearman", lambda: spearman(mkt_pred, mkt_act)
            ).as_dict(),
        },
        {
            "metric": "MAE xP",
            "explain": "Sai số tuyệt đối trung bình giữa xP và điểm thật, đơn vị điểm.",
            "model": model("MAE", lambda: mae(s.xp, s.actual), "low").as_dict(),
            "baseline_form": base_form("MAE", lambda: mae(fp, fa), "low").as_dict(),
            "baseline_market": base_market(
                "MAE", lambda: mae(mkt_pred, mkt_act), "low"
            ).as_dict(),
        },
        {
            "metric": "RMSE",
            "explain": (
                "Căn bậc hai của bình phương sai số. Trừng phạt sai lớn nặng hơn MAE, "
                "nên nó bắt được những lần bỏ sót cầu thủ bùng nổ."
            ),
            "model": model("RMSE", lambda: rmse(s.xp, s.actual), "low").as_dict(),
            "baseline_form": base_form("RMSE", lambda: rmse(fp, fa), "low").as_dict(),
            "baseline_market": base_market(
                "RMSE", lambda: rmse(mkt_pred, mkt_act), "low"
            ).as_dict(),
        },
        {
            "metric": "Top-10 precision",
            "explain": (
                "Trong 10 cầu thủ mô hình xếp cao nhất, bao nhiêu phần trăm thật sự "
                "thuộc top 10 điểm của vòng đó."
            ),
            "model": model(
                "Top-10", lambda: top_k_precision(s.xp, s.actual, 10)
            ).as_dict(),
            "baseline_form": base_form(
                "Top-10", lambda: top_k_precision(fp, fa, 10)
            ).as_dict(),
            "baseline_market": base_market(
                "Top-10", lambda: top_k_precision(mkt_pred, mkt_act, 10)
            ).as_dict(),
        },
        {
            "metric": "Brier score P(start)",
            "explain": (
                "Chấm xác suất đá chính: trung bình (xác suất − kết quả)². Càng thấp "
                "càng tốt; 0.25 là mức của việc luôn đoán 50%."
            ),
            "model": model(
                "Brier", lambda: brier(s.p_start, s.started), "low"
            ).as_dict(),
            "baseline_form": _na(
                "Brier",
                "Chỉ số `form` của FPL là một con số điểm, nó không phát ra xác suất "
                "đá chính nào để chấm. Không phải chưa có dữ liệu — không định nghĩa được.",
                "low",
            ).as_dict(),
            "baseline_market": _na(
                "Brier",
                "Kèo ra giá cho kết quả trận, không ra giá cho việc một cầu thủ có đá "
                "chính hay không.",
                "low",
            ).as_dict(),
        },
        {
            "metric": "Calibration P(10+)",
            "explain": (
                "Sai số hiệu chuẩn (ECE) của xác suất đạt 10+ điểm: khi mô hình nói "
                "20%, chuyện đó có xảy ra khoảng 20% số lần không."
            ),
            "model": (
                Metric(label="ECE", value=ece, n=n, status="ok", better="low").as_dict()
                if ready and ece is not None
                else Metric(label="ECE", status="no_data", unlock=unlock,
                            better="low").as_dict()
            ),
            "baseline_form": _na(
                "ECE",
                "`form` không phát ra xác suất đạt 10+ điểm.",
                "low",
            ).as_dict(),
            "baseline_market": _na(
                "ECE",
                "Kèo không ra giá cho mốc điểm FPL của từng cầu thủ.",
                "low",
            ).as_dict(),
        },
    ]

    return {
        "rows": rows,
        "sample": {
            "n_scored": n,
            "gameweeks_scored": sorted(s.gameweeks),
            "min_xmins": MIN_XMINS_FOR_SCORING,
            "min_sample": MIN_SAMPLE,
            "note": (
                f"Chỉ chấm cầu thủ có xMins ≥ {MIN_XMINS_FOR_SCORING}. Gộp cả những "
                f"người mô hình dự báo gần như không ra sân sẽ làm MAE trông rất đẹp "
                f"mà không nói gì về chất lượng: đoán 0 điểm cho hậu vệ dự bị hầu như "
                f"luôn đúng."
            ),
        },
        "calibration_bins": ece_detail,
        "baseline_market": market_baseline_status(),
    }


def _captain_metric(cap: dict) -> dict:
    """Ô hit-rate đội trưởng: lấy bảng EV làm số chính, kèm lý do nếu chưa có."""
    ev = (cap.get("by_list") or {}).get("ev")
    archived = cap.get("picks_archived", 0)
    if ev and ev.get("n") and ev.get("hit_rate") is not None:
        return Metric(
            label="Hit rate",
            value=ev["hit_rate"],
            n=ev["n"],
            status="ok",
            display=f"{ev['hit_rate']:.0%}",
            note=(
                f"Bảng EV. Người hay nhất nằm trong nhóm đầu: "
                f"{ev['top_n_hit_rate']:.0%}."
                if ev.get("top_n_hit_rate") is not None else "Bảng EV."
            ),
        ).as_dict()
    if archived == 0:
        why = (
            "Chưa lưu được lựa chọn đội trưởng nào. Việc lưu chạy trong mỗi lần đồng "
            "bộ — nếu vẫn trống thì bảng đội trưởng chưa dựng được cho vòng tới."
        )
    else:
        why = (
            f"Đã lưu {archived} lựa chọn nhưng chưa vòng nào có kết quả để chấm."
        )
    return Metric(label="Hit rate", status="no_data", unlock=why).as_dict()


def decision_metrics(db: Session) -> dict:
    """Sáu chỉ số chất lượng QUYẾT ĐỊNH — khuyến nghị đã lưu, chấm bằng điểm thật.

    Phần chấm nằm ở `services/decision_grading.py`. Ở đây chỉ dựng ô: có số thì
    kèm cỡ mẫu và từng khuyến nghị đã chấm; chưa có thì nói đúng lý do và mốc
    cụ thể ("sớm nhất chấm được khi GW14 kết thúc"), không phải một câu chung chung.
    """
    from app.models import OptimizationRun
    from app.services.decision_grading import (
        SAME_DECISION_OVERLAP,
        WILDCARD_WINDOW,
        grade_all,
        independent,
        pending_reason,
        version_key,
    )

    cap = captain_hit_rate(db)
    runs = db.scalars(select(OptimizationRun.kind)).all()
    by_kind: dict[str, int] = {}
    for kind in runs:
        by_kind[kind] = by_kind.get(kind, 0) + 1

    finished = set(db.scalars(
        select(Gameweek.id).where(Gameweek.finished.is_(True))
    ).all())
    reports = grade_all(db)

    def small(n: int) -> str:
        return (" Mẫu còn nhỏ — đọc như giai thoại, chưa phải bằng chứng."
                if n < 10 else "")

    def details(items) -> list[dict]:
        return [g.as_dict() for g in sorted(items, key=lambda g: -g.gw)[:8]]

    # --- chuyển nhượng -------------------------------------------------------
    tr = reports["next_gw"]
    moves = [g for g in tr.graded if not g.extra.get("roll")]
    rolls = len(tr.graded) - len(moves)
    tr_why = pending_reason(tr, finished, "Cần chạy tối ưu chuyển nhượng ở trang Đội của tôi.")
    if tr.graded and not moves:
        tr_why = (f"{rolls} khuyến nghị đã chấm đều là giữ nguyên đội — chưa có "
                  f"chuyển nhượng nào để chấm. " + tr_why)
    if moves:
        nets = [g.value for g in moves]
        total = sum(nets)
        mean_net = total / len(nets)
        net_metric = Metric(
            label="Điểm ròng", value=mean_net, n=len(nets), status="ok",
            display=f"{mean_net:+.1f} điểm/lần",
            note=(f"Tổng {total:+.0f} điểm qua {len(nets)} khuyến nghị có chuyển "
                  f"nhượng" + (f"; {rolls} lần khuyên giữ nguyên không tính" if rolls else "")
                  + "." + small(len(nets))),
        )
        wins = sum(1 for v in nets if v > 0)
        ties = sum(1 for v in nets if v == 0)
        rate_metric = Metric(
            label="Tỷ lệ", value=wins / len(nets), n=len(nets), status="ok",
            display=f"{wins / len(nets):.0%}",
            note=(f"{wins}/{len(nets)} lần hơn giữ nguyên"
                  + (f", {ties} lần hoà" if ties else "") + "." + small(len(nets))),
        )
    else:
        net_metric = Metric(label="Điểm ròng", status="no_data", unlock=tr_why)
        rate_metric = Metric(label="Tỷ lệ", status="no_data", unlock=tr_why)

    # --- Free Hit / Wildcard: hơn mốc trung bình FPL ---------------------------
    def vs_average(rep, label: str, how: str, unit: str) -> Metric:
        """Trung bình trên các QUYẾT ĐỊNH ĐỘC LẬP, không trên từng lần bấm."""
        if not rep.graded:
            return Metric(label=label, status="no_data",
                          unlock=pending_reason(rep, finished, how))
        clusters = independent(rep.graded)
        gains = [c.value for c in clusters]
        mean_gain = sum(gains) / len(gains)
        beat = sum(1 for v in gains if v > 0)
        merged = (
            f" từ {len(rep.graded)} đội đã chấm — đội cùng vòng, cùng phiên bản engine, "
            f"chung ≥{SAME_DECISION_OVERLAP}/15 cầu thủ tính là một"
            if len(clusters) < len(rep.graded) else ""
        )
        return Metric(
            label=label, value=mean_gain, n=len(gains), status="ok",
            display=f"{mean_gain:+.1f} điểm{unit}",
            note=(f"{len(gains)} quyết định độc lập{merged}. Hơn trung bình FPL "
                  f"{beat}/{len(gains)}." + small(len(gains))),
        )

    def by_version(rep) -> list[dict]:
        """Kết quả tách theo phiên bản engine — số của engine cũ không nói gì về
        engine đang chạy, gộp chung thì người đọc sẽ gán nó cho engine mới."""
        groups: dict[str, list] = {}
        for c in independent(rep.graded):
            groups.setdefault(c.version, []).append(c)
        return [
            {
                "version": v,
                "value": round(sum(c.value for c in cs) / len(cs), 1),
                "decisions": len(cs),
                "runs": sum(len(c.members) for c in cs),
                "current": v == settings.model_version,
            }
            for v, cs in sorted(groups.items(), key=lambda kv: version_key(kv[0]))
        ]

    def current_engine_note(rep, what: str) -> str:
        if not rep.graded:
            return ""
        if any(g.debug.get("model_version") == settings.model_version for g in rep.graded):
            return ""
        newest = max((g.debug.get("model_version") or "?" for g in rep.graded), key=version_key)
        return (f"Engine đang chạy ({settings.model_version}) chưa có {what} nào được "
                f"chấm — mới nhất là {newest}. Các số dưới đây đo engine cũ.")

    def cluster_details(rep) -> list[dict]:
        out = []
        for c in sorted(independent(rep.graded), key=lambda c: -c.gw)[:8]:
            head = c.members[0]
            k = len(c.members)
            if k == 1:
                label = head.label
            else:
                # Nhãn đội đầu ghi điểm của RIÊNG đội đó — đặt cạnh số trung bình cụm
                # thì phải nói rõ, không người đọc sẽ thấy hai con số vênh nhau.
                vals = [g.value for g in c.members]
                label = (f"{k} đội gần trùng, từ {min(vals):+.0f} đến {max(vals):+.0f}, "
                         f"lấy trung bình · đội đầu: {head.label}")
            out.append({"gw": c.gw, "value": round(c.value, 1),
                        "label": f"{label} · {c.version}"})
        return out

    fh = reports["free_hit"]
    wc = reports["wildcard"]
    rows = [
        {
            "metric": "Điểm transfer ròng sau hit",
            "explain": (
                "Điểm thật của cầu thủ vào trừ cầu thủ ra ở đúng vòng được khuyên, "
                "TRỪ 4 điểm mỗi hit. Số dương nghĩa là chuyển nhượng đã bù được phí. "
                "Chỉ chấm khuyến nghị lưu trước deadline; bấm nhiều lần cùng một đội "
                "ra cùng một khuyến nghị tính là một."
            ),
            "result": net_metric.as_dict(),
            "details": details(moves),
        },
        {
            "metric": "Tỷ lệ transfer tốt hơn roll",
            "explain": (
                "Bao nhiêu phần trăm khuyến nghị chuyển nhượng thật sự hơn việc GIỮ "
                "NGUYÊN đội và cất free transfer — tức điểm ròng sau hit lớn hơn 0."
            ),
            "result": rate_metric.as_dict(),
        },
        {
            "metric": "Captain top pick hit rate",
            "explain": (
                "Bao nhiêu phần trăm số vòng mà lựa chọn đội trưởng số 1 là người ghi "
                "điểm cao nhất TRONG NHÓM ỨNG VIÊN đã xét. Không dùng 'cao nhất trong "
                "đội của bạn' vì đội hình lúc deadline không được lưu — một định nghĩa "
                "cần dữ liệu không có sẽ chỉ ra một con số không kiểm được."
            ),
            "result": _captain_metric(cap),
            "by_list": cap.get("by_list", {}),
            "note": (
                "Lưu cả bốn bảng (EV / An toàn / Ceiling / Đuổi hạng) nên khi có dữ "
                "liệu sẽ so được chiến lược nào thắng, thay vì chỉ một con số gộp."
            ),
        },
        {
            "metric": "Điểm Free Hit tăng thêm",
            "explain": (
                "Điểm thật của đội Free Hit được đề xuất (có thay người tự động và băng "
                "đội phó như luật FPL), trừ điểm TRUNG BÌNH của mọi người chơi FPL ở "
                "đúng vòng đó. Không trừ đội của bạn: Free Hit Lab không nhận đội hình "
                "của bạn, nên con số đó không có trong dữ liệu."
            ),
            "result": vs_average(
                fh, "Điểm tăng thêm",
                "Cần chạy Free Hit Lab cho vòng bạn định dùng chip.", "",
            ).as_dict(),
            "details": cluster_details(fh),
            "by_version": by_version(fh),
            "note": current_engine_note(fh, "đội Free Hit"),
        },
        {
            "metric": f"Wildcard gain sau {WILDCARD_WINDOW} vòng",
            "explain": (
                f"Tổng điểm thật của đội Wildcard được đề xuất qua {WILDCARD_WINDOW} "
                f"vòng kể từ vòng dùng chip, trừ tổng điểm trung bình FPL các vòng đó. "
                f"Đội đứng yên, không chuyển nhượng; vòng đầu dùng đúng đội hình đã "
                f"khuyên, các vòng sau xếp XI + băng theo xP đã đóng băng trước deadline "
                f"vòng đó. Mốc là trung bình FPL vì công cụ Wildcard không nhận đội cũ "
                f"của bạn."
            ),
            "result": vs_average(
                wc, f"Gain {WILDCARD_WINDOW} vòng",
                "Cần chạy tối ưu Wildcard cho vòng bạn định dùng chip.",
                f"/{WILDCARD_WINDOW} vòng",
            ).as_dict(),
            "details": cluster_details(wc),
            "by_version": by_version(wc),
            "note": current_engine_note(wc, "đội Wildcard"),
        },
        {
            "metric": "Bench order points gained",
            "explain": (
                "Điểm thu được nhờ thứ tự ghế dự bị được đề xuất, so với thứ tự bạn "
                "đang đặt, khi có cầu thủ không ra sân và autosub kích hoạt."
            ),
            "result": Metric(
                label="Điểm thu được",
                status="no_data",
                unlock=(
                    "Cần thứ tự ghế dự bị BẠN thật sự đặt lúc deadline để so với "
                    "thứ tự được đề xuất — dữ liệu đó chưa được lưu."
                ),
            ).as_dict(),
        },
    ]
    return {
        "rows": rows,
        "runs_archived": by_kind,
        "runs_graded": {k: len(r.graded) for k, r in reports.items()},
        "gameweeks_finished": len(finished),
        "captain_picks_archived": cap.get("picks_archived", 0),
        "captain_pool": cap.get("comparison_pool", ""),
    }


def model_performance(db: Session) -> dict:
    """Toàn bộ trang Model Performance."""
    from app import scoring

    snapshots = db.scalar(
        select(ProjectionSnapshot).where(ProjectionSnapshot.season == scoring.SEASON)
    )
    n_snapshots = len(
        db.scalars(
            select(ProjectionSnapshot.id).where(
                ProjectionSnapshot.season == scoring.SEASON
            )
        ).all()
    )
    n_scored = len(
        db.scalars(
            select(ProjectionSnapshot.id).where(
                ProjectionSnapshot.season == scoring.SEASON,
                ProjectionSnapshot.actual_points.is_not(None),
            )
        ).all()
    )
    finished = db.scalars(select(Gameweek).where(Gameweek.finished.is_(True))).all()

    return {
        "season": scoring.SEASON,
        # Phiên bản engine ĐANG CHẠY — KHÔNG phải phiên bản đã sinh ra các chỉ số
        # bên dưới. Hai thứ này lệch nhau bất cứ khi nào engine đổi sau một vòng đã
        # chấm, và mặc định người đọc sẽ gán kết quả cũ cho engine mới.
        "model_version": settings.model_version,
        "scored_model_versions": scored_model_versions(db),
        "state": {
            "snapshots": n_snapshots,
            "snapshots_scored": n_scored,
            "gameweeks_finished": len(finished),
            "archiving_active": snapshots is not None,
        },
        "bonus_pool": observed_bonus_pool(db),
        "player_forecasting": player_metrics(db),
        "decisions": decision_metrics(db),
        "how_it_works": [
            "Dự báo được ĐÓNG BĂNG trước deadline vào bảng `projection_snapshots`, "
            "rồi khoá lại khi deadline qua. Không có bước này thì các chỉ số ở đây "
            "vĩnh viễn không đo được: `player_projections` bị xoá và ghi lại mỗi lần "
            "chạy engine, nên dự báo cũ không còn tồn tại để so.",
            "Kết quả thật được đổ vào sau khi vòng đấu `finished` — không dùng điểm "
            "giữa vòng, vì bonus chốt muộn và dữ liệu còn được điều chỉnh.",
            f"Chỉ chấm cầu thủ có xMins ≥ {MIN_XMINS_FOR_SCORING}, và chỉ công bố chỉ "
            f"số khi có ít nhất {MIN_SAMPLE} quan sát.",
            "Ô ghi 'không áp dụng' là chỉ số KHÔNG định nghĩa được cho cột đó (vd "
            "Brier P(start) cho baseline form), khác với 'chưa có dữ liệu' — nếu gộp "
            "hai thứ, người đọc sẽ chờ một con số không bao giờ tới.",
        ],
    }

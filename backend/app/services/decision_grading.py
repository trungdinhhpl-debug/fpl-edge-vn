"""Chấm các khuyến nghị đã lưu — chuyển nhượng, Free Hit, Wildcard — bằng điểm thật.

Mỗi lần ai đó bấm tối ưu, `optimization_runs` lưu cả đầu vào lẫn kết quả. Module
này lấy lại các khuyến nghị đó khi vòng đấu đã xong và hỏi một câu duy nhất: làm
đúng như được khuyên thì được bao nhiêu điểm THẬT?

Một khuyến nghị chỉ được chấm khi đủ ba điều kiện:

  * lưu TRƯỚC deadline của vòng nó nói tới. Lưu sau deadline là đã biết một phần
    kết quả (đội hình ra sân, có khi cả bàn thắng) — chấm vào là tự chấm đề đã
    biết đáp án;
  * vòng đó đã kết thúc VÀ đã có `player_gameweek_stats` (điểm từng cầu thủ);
  * không trùng. Bấm mười lần cùng một đội ra cùng một khuyến nghị là MỘT quyết
    định, không phải mười — đếm mười là bơm cỡ mẫu.

Mốc so sánh chỉ dùng thứ đo được. Free Hit Lab và Wildcard không nhận đội hình của
người dùng, nên "đội thật của bạn" không có trong dữ liệu; mốc là điểm trung bình
của mọi người chơi FPL ở đúng vòng đó (`average_entry_score`). So với một con số
phải đoán thì chỉ ra một con số không kiểm được.
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Gameweek,
    OptimizationRun,
    Player,
    PlayerGameweekStat,
    ProjectionSnapshot,
)
from app.optimizer.constraints import TRANSFER_HIT_COST, XI_MAX, XI_MIN, XI_SIZE

# Wildcard được chấm trên đúng chừng này vòng kể từ vòng dùng chip.
WILDCARD_WINDOW = 5

Week = dict[int, tuple[int, int]]          # player_id -> (điểm, phút) của một vòng


@dataclass
class Graded:
    gw: int              # vòng (đầu tiên) được chấm
    value: float         # điểm ròng / điểm hơn mốc
    label: str           # mô tả ngắn cho giao diện
    extra: dict = field(default_factory=dict)
    # Thiết lập + đội hình + điểm từng vòng — chỉ cho endpoint soi lỗi, quá nặng
    # để đi kèm trang Performance.
    debug: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"gw": self.gw, "value": round(self.value, 1), "label": self.label,
                **self.extra}


@dataclass
class KindReport:
    kind: str
    saved: int = 0               # số dòng trong optimization_runs
    distinct: int = 0            # sau khi bỏ trùng
    unreadable: int = 0          # JSON hỏng hoặc solver không ra lời giải
    after_deadline: int = 0
    no_baseline: int = 0         # vòng xong nhưng FPL chưa có điểm trung bình
    waiting: list[int] = field(default_factory=list)   # vòng CUỐI mỗi khuyến nghị cần
    graded: list[Graded] = field(default_factory=list)


# ------------------------------------------------------------------ dữ liệu ----
def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _weeks(db: Session) -> tuple[dict[int, Week], set[int]]:
    """Điểm + phút từng cầu thủ của mọi vòng ĐÃ XONG có số liệu, và tập vòng đã xong.

    Cộng theo trận: vòng đôi có hai dòng cho một cầu thủ. Không có dòng nghĩa là
    không ra sân (bảng ghi từ `/event/live/`, phủ toàn bộ cầu thủ đã đá).
    """
    finished = set(db.scalars(select(Gameweek.id).where(Gameweek.finished.is_(True))).all())
    weeks: dict[int, dict[int, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    if finished:
        rows = db.execute(
            select(PlayerGameweekStat.gameweek, PlayerGameweekStat.player_id,
                   PlayerGameweekStat.total_points, PlayerGameweekStat.minutes)
            .where(PlayerGameweekStat.gameweek.in_(finished))
        ).all()
        for gw, pid, pts, mins in rows:
            cell = weeks[gw][pid]
            cell[0] += int(pts or 0)
            cell[1] += int(mins or 0)
    return (
        {gw: {pid: (c[0], c[1]) for pid, c in d.items()} for gw, d in weeks.items()},
        finished,
    )


def _snapshot_xp(db: Session, gw: int, ids: list[int]) -> dict[int, float]:
    """xP đã đóng băng trước deadline vòng `gw` — thứ mô hình biết LÚC ĐÓ."""
    from app import scoring

    rows = db.scalars(
        select(ProjectionSnapshot).where(
            ProjectionSnapshot.season == scoring.SEASON,
            ProjectionSnapshot.gameweek == gw,
            ProjectionSnapshot.player_id.in_(ids or [-1]),
        )
    ).all()
    floor = datetime.min.replace(tzinfo=timezone.utc)

    def rank(r: ProjectionSnapshot) -> tuple[bool, datetime]:
        # bản đã khoá thắng; cùng trạng thái thì lấy bản chụp sau cùng
        return bool(r.is_locked), _aware(r.captured_at) or floor

    best: dict[int, ProjectionSnapshot] = {}
    for r in rows:
        if r.player_id not in best or rank(r) > rank(best[r.player_id]):
            best[r.player_id] = r
    return {pid: float(r.xp or 0.0) for pid, r in best.items()}


# ------------------------------------------------------------ luật ra sân ----
def _legal(xi: list[int], pos: dict[int, int]) -> bool:
    counts: dict[int, int] = defaultdict(int)
    for p in xi:
        counts[pos.get(p, 0)] += 1
    return all(XI_MIN[t] <= counts[t] <= XI_MAX[t] for t in XI_MIN)


def play_week(starting: list[int], bench: list[int], captain: int | None,
              vice: int | None, pos: dict[int, int], week: Week) -> int:
    """Điểm thật của một đội hình theo luật FPL: thay người tự động + băng đội phó.

    Thay người: cầu thủ đá chính 0 phút được thay bằng người dự bị ĐẦU TIÊN (theo
    thứ tự ghế) có ra sân mà giữ được sơ đồ hợp lệ — thủ môn chỉ thay được thủ môn
    vì thiếu thủ môn là sơ đồ không hợp lệ. Băng đội trưởng chuyển sang đội phó nếu
    đội trưởng không đá phút nào.
    """
    def pts(p: int) -> int:
        return week.get(p, (0, 0))[0]

    def mins(p: int) -> int:
        return week.get(p, (0, 0))[1]

    xi = list(starting)
    subs = list(bench)
    for i, p in enumerate(list(xi)):
        if mins(p) > 0:
            continue
        for s in subs:
            if mins(s) == 0:
                continue
            trial = xi[:i] + [s] + xi[i + 1:]
            if _legal(trial, pos):
                xi = trial
                subs.remove(s)
                break

    total = sum(pts(p) for p in xi)
    if captain is not None and mins(captain) > 0 and captain in xi:
        total += pts(captain)
    elif vice is not None and mins(vice) > 0 and vice in xi:
        total += pts(vice)
    return total


def best_xi(squad: list[int], pos: dict[int, int],
            xp: dict[int, float]) -> tuple[list[int], list[int], int | None, int | None]:
    """XI + ghế dự bị + đội trưởng/phó theo xP — cách mô hình tự xếp đội mỗi vòng.

    Tham lam là tối ưu ở đây: lấp số tối thiểu mỗi vị trí bằng người xP cao nhất
    của vị trí đó, rồi lấp chỗ còn lại bằng người xP cao nhất chưa chạm trần vị trí.
    """
    order = sorted(squad, key=lambda p: -xp.get(p, 0.0))
    xi: list[int] = []
    counts: dict[int, int] = defaultdict(int)
    for t, need in XI_MIN.items():
        for p in [q for q in order if pos.get(q) == t][:need]:
            xi.append(p)
            counts[t] += 1
    for p in order:
        if len(xi) >= XI_SIZE:
            break
        t = pos.get(p, 0)
        if p not in xi and counts[t] < XI_MAX.get(t, 0):
            xi.append(p)
            counts[t] += 1
    bench = sorted((p for p in order if p not in xi), key=lambda p: pos.get(p) != 1)
    leaders = sorted(xi, key=lambda p: -xp.get(p, 0.0))
    return (xi, bench, leaders[0] if leaders else None,
            leaders[1] if len(leaders) > 1 else None)


# ------------------------------------------------------------------- đọc run ----
def _ids(rows) -> list[int]:
    out = []
    for r in rows or []:
        pid = r.get("id") if isinstance(r, dict) else r
        if isinstance(pid, int):
            out.append(pid)
    return out


def _runs(db: Session, kind: str) -> tuple[int, list[tuple]]:
    """(số dòng, [(lúc lưu, params, result, start_gw, run)]) — sớm nhất trước."""
    rows = db.scalars(
        select(OptimizationRun).where(OptimizationRun.kind == kind)
        .order_by(OptimizationRun.created_at, OptimizationRun.id)
    ).all()
    out = []
    for r in rows:
        try:
            params = json.loads(r.params_json or "{}")
            result = json.loads(r.result_json or "{}")
        except (TypeError, ValueError):
            params, result = None, None
        out.append((_aware(r.created_at), params, result, r.start_gw, r))
    return len(rows), out


def _names(db: Session) -> tuple[dict[int, str], dict[int, int]]:
    rows = db.execute(select(Player.id, Player.web_name, Player.element_type)).all()
    return {i: n for i, n, _ in rows}, {i: t for i, _, t in rows}


# -------------------------------------------------------------------- chấm ----
def grade_all(db: Session) -> dict[str, KindReport]:
    weeks, finished = _weeks(db)
    gws = {g.id: g for g in db.scalars(select(Gameweek)).all()}
    names, pos = _names(db)

    def deadline(gw: int) -> datetime | None:
        g = gws.get(gw)
        return _aware(g.deadline_time) if g else None

    def average(gw: int) -> int | None:
        g = gws.get(gw)
        # FPL ghi 0 cho tới khi vòng xong — 0 là "chưa có", không phải điểm thật
        return g.average_entry_score if g and g.average_entry_score else None

    def ready(gw: int) -> bool:
        return gw in finished and bool(weeks.get(gw))

    def who(ids: list[int]) -> str:
        return ", ".join(names.get(i, f"#{i}") for i in ids)

    reports = {k: KindReport(k) for k in ("next_gw", "free_hit", "wildcard")}

    for kind, rep in reports.items():
        rep.saved, runs = _runs(db, kind)
        seen: set[tuple] = set()
        for created, params, result, start_gw, run in runs:
            if not isinstance(result, dict) or result.get("status") not in (None, "Optimal"):
                rep.unreadable += 1
                continue

            if kind == "next_gw":
                gw = int(result.get("gameweek") or start_gw)
                ins, outs = _ids(result.get("transfers_in")), _ids(result.get("transfers_out"))
                key = (gw, tuple(sorted(_ids((params or {}).get("squad_ids")))),
                       tuple(sorted(ins)), tuple(sorted(outs)))
                last = gw
            elif kind == "free_hit":
                gw = int(result.get("gameweek") or start_gw)
                squad = _ids(result.get("squad_ids")) or (
                    _ids(result.get("starting")) + _ids(result.get("bench")))
                key = (gw, tuple(sorted(squad)), result.get("captain"))
                last = gw
            else:
                window = result.get("gameweeks") or [start_gw]
                gw = int(window[0])
                squad = _ids(result.get("squad_ids")) or (
                    _ids(result.get("starting")) + _ids(result.get("bench")))
                key = (gw, tuple(sorted(squad)))
                last = gw + WILDCARD_WINDOW - 1

            if key in seen:
                continue           # bản sớm nhất đã được xét — runs sắp theo thời gian
            seen.add(key)
            rep.distinct += 1

            dl = deadline(gw)
            if dl is not None and created is not None and created >= dl:
                rep.after_deadline += 1
                continue
            span = list(range(gw, last + 1))
            if not all(ready(g) for g in span):
                rep.waiting.append(last)
                continue

            if kind == "next_gw":
                week = weeks[gw]
                gain = sum(week.get(i, (0, 0))[0] for i in ins) \
                    - sum(week.get(o, (0, 0))[0] for o in outs)
                hit = int(result.get("hit_cost")
                          if result.get("hit_cost") is not None
                          else TRANSFER_HIT_COST * int(result.get("hits") or 0))
                net = gain - hit
                roll = not ins
                label = (
                    "giữ nguyên, cất lượt chuyển" if roll
                    else f"ra {who(outs)} → vào {who(ins)}"
                    + (f" (−{hit})" if hit else "")
                )
                rep.graded.append(Graded(gw, float(net), label, {
                    "roll": roll, "gain": gain, "hit_cost": hit,
                    "n_transfers": len(ins),
                }))
                continue

            avgs = [average(g) for g in span]
            if any(a is None for a in avgs):
                rep.no_baseline += 1
                continue

            starting = _ids(result.get("starting"))
            bench = _ids(result.get("bench"))
            captain, vice = result.get("captain"), result.get("vice_captain")
            if len(starting) != XI_SIZE:
                rep.unreadable += 1
                continue

            if kind == "free_hit":
                got = play_week(starting, bench, captain, vice, pos, weeks[gw])
                avg = avgs[0]
                # Không in kèm xP dự báo: `xi_xp` của các lần chạy cũ là giá trị hàm
                # mục tiêu (bị núm EO bơm lên tới ~107), đặt cạnh điểm thật sẽ đọc
                # nhầm thành "mô hình tự tin gấp đôi".
                rep.graded.append(Graded(gw, float(got - avg),
                    f"đội Free Hit {got}đ, trung bình FPL {avg}đ · {settings_text(kind, params)}",
                    {"points": got, "average": avg},
                    _debug(run, params, result, [gw], weeks, names, pos, [got])))
                continue

            # Wildcard: vòng đầu dùng đúng đội hình đã khuyên; các vòng sau mô hình
            # tự xếp lại XI + băng từ xP ĐÃ ĐÓNG BĂNG trước deadline vòng đó — như
            # một người dùng nghe theo nó, không phải nhìn kết quả rồi mới xếp.
            squad = starting + bench
            per_week = []
            for g in span:
                if g == gw:
                    per_week.append(play_week(starting, bench, captain, vice, pos, weeks[g]))
                    continue
                xp = _snapshot_xp(db, g, squad)
                if xp:
                    xi, bn, c, v = best_xi(squad, pos, xp)
                else:
                    xi, bn, c, v = starting, bench, captain, vice
                per_week.append(play_week(xi, bn, c, v, pos, weeks[g]))
            total = sum(per_week)
            avg_sum = sum(avgs)
            rep.graded.append(Graded(gw, float(total - avg_sum),
                f"đội Wildcard {total}đ qua GW{gw}–GW{last}, trung bình FPL {avg_sum}đ"
                f" · {settings_text(kind, params)}",
                {"points": total, "average": avg_sum, "last_gw": last},
                _debug(run, params, result, span, weeks, names, pos, per_week,
                       averages=avgs)))

    return reports



# ------------------------------------------------------- quyết định độc lập ----
# Hai đội cùng vòng, cùng phiên bản engine, chung từ chừng này cầu thủ trở lên là
# MỘT quyết định. Đo trên production 05/12/2026: 25 đội Wildcard GW1 chung trung
# bình 9,8/15 người, B.Fernandes làm đội trưởng ở 26/30 đội — bấm thử lần lượt
# chế độ × EO ra những đội gần như y hệt, và đếm từng cái là bơm cỡ mẫu lên gấp đôi.
SAME_DECISION_OVERLAP = 12


@dataclass
class Cluster:
    gw: int
    version: str
    members: list[Graded]

    @property
    def value(self) -> float:
        return sum(g.value for g in self.members) / len(self.members)


def independent(graded: list[Graded]) -> list[Cluster]:
    """Gộp các đội gần trùng thành một quyết định; giá trị cụm = trung bình thành viên.

    Duyệt theo thứ tự lưu (graded đã sắp theo thời gian); mỗi đội vào cụm ĐẦU TIÊN
    cùng vòng, cùng engine, chung ≥ SAME_DECISION_OVERLAP cầu thủ với đội mở cụm.
    """
    clusters: list[tuple[set[int], Cluster]] = []
    for g in graded:
        ids = {p["id"] for p in g.debug.get("squad", [])}
        version = g.debug.get("model_version") or "?"
        for head, c in clusters:
            if c.gw == g.gw and c.version == version and \
                    len(head & ids) >= SAME_DECISION_OVERLAP:
                c.members.append(g)
                break
        else:
            clusters.append((ids, Cluster(g.gw, version, [g])))
    return [c for _, c in clusters]


def version_key(v: str) -> tuple:
    """'xp-0.10.0' -> (0, 10, 0): so đúng thứ tự, không theo chữ (0.10 sau 0.9)."""
    out = []
    for part in (v or "").replace("xp-", "").split("."):
        out.append(int(part) if part.isdigit() else -1)
    return tuple(out)


# ------------------------------------------------------------ thiết lập ----
MODE_VI = {"max_ep": "tối đa điểm", "balanced": "cân bằng", "aggressive": "đuổi hạng"}


def settings_text(kind: str, params: dict | None) -> str:
    """Thiết lập người dùng đã chọn, gọn một dòng — để đọc được VÌ SAO một đội lạ.

    Một đội Wildcard khoá ba người hay nghiêng hẳn ra khỏi đám đông là quyết định
    của người bấm, không phải của mô hình; điểm của nó không nói gì về mô hình
    nếu không ghi kèm điều đó.
    """
    p = params or {}
    parts = [MODE_VI.get(p.get("mode"), p.get("mode") or "?")]
    if kind == "wildcard" and p.get("horizon"):
        parts.append(f"tối ưu {p['horizon']} vòng")
    if p.get("budget") not in (None, 1000):
        parts.append(f"£{p['budget'] / 10:.1f}m")
    if p.get("locked"):
        parts.append(f"khoá {len(p['locked'])}")
    if p.get("excluded"):
        parts.append(f"loại {len(p['excluded'])}")
    if p.get("eo_weight"):
        parts.append(f"EO {p['eo_weight']:+g}")
    if p.get("gameweek") and kind == "free_hit":
        parts.append("chọn vòng tay")
    return ", ".join(parts)


def _debug(run, params: dict | None, result: dict, span: list[int],
           weeks: dict[int, Week], names: dict[int, str], pos: dict[int, int],
           per_week: list[int], averages: list[int] | None = None) -> dict:
    rows = {r.get("id"): r for r in (result.get("starting") or []) + (result.get("bench") or [])
            if isinstance(r, dict)}
    starting = set(_ids(result.get("starting")))
    squad = []
    for pid in _ids(result.get("starting")) + _ids(result.get("bench")):
        r = rows.get(pid, {})
        squad.append({
            "id": pid, "name": names.get(pid, f"#{pid}"), "pos": pos.get(pid),
            "price": r.get("price"), "xp_next": r.get("xp"),
            "xp_horizon": r.get("xp_horizon"),
            "starter": pid in starting,
            "captain": pid == result.get("captain"),
            "points": [weeks.get(g, {}).get(pid, (0, 0))[0] for g in span],
            "minutes": [weeks.get(g, {}).get(pid, (0, 0))[1] for g in span],
        })
    return {
        "run_id": run.id,
        "created_at": iso(run.created_at),
        "model_version": run.model_version,
        "settings": {k: (params or {}).get(k) for k in
                     ("mode", "horizon", "budget", "eo_weight", "league_id",
                      "locked", "excluded", "gameweek")},
        "gameweeks": span,
        "team_points": per_week,
        "averages": averages,
        "total_cost": result.get("total_cost"),
        "squad": squad,
    }


def iso(dt: datetime | None) -> str | None:
    dt = _aware(dt)
    return dt.isoformat() if dt else None


def graded_runs(db: Session, kind: str) -> dict:
    """Mọi khuyến nghị `kind` đã chấm, kèm thiết lập + đội hình + điểm từng vòng.

    Chỉ đọc. Để soi vì sao một loại khuyến nghị thắng/thua mà không cần quyền đọc
    DB production — cùng tinh thần với `/api/model/oracle/snapshots`. Không có dữ
    liệu người dùng: `optimization_runs` không lưu Team ID, và đội Free Hit /
    Wildcard là đội do mô hình dựng.
    """
    rep = grade_all(db)[kind]
    return {
        "kind": kind,
        "saved": rep.saved,
        "distinct": rep.distinct,
        "after_deadline": rep.after_deadline,
        "waiting": sorted(rep.waiting),
        "graded": [{**g.as_dict(), **g.debug} for g in rep.graded],
    }


def pending_reason(rep: KindReport, finished: set[int], how_to_get: str) -> str:
    """Vì sao CHƯA có số — nói đúng nguyên nhân, kèm mốc cụ thể."""
    k = rep.kind
    if rep.saved == 0:
        return (f"Chưa có khuyến nghị `{k}` nào được lưu. {how_to_get} Mỗi lần chạy, "
                f"hệ thống lưu vào `optimization_runs` và chấm khi vòng đó kết thúc.")
    parts = [f"Đã lưu {rep.saved} lần chạy `{k}` — {rep.distinct} khuyến nghị khác "
             f"nhau sau khi bỏ trùng."]
    if rep.waiting:
        soonest = min(rep.waiting)
        if soonest in finished:
            parts.append(f"GW{soonest} đã xong nhưng chưa có điểm từng cầu thủ — sẽ "
                         f"chấm sau lượt đồng bộ tới.")
        else:
            parts.append(f"{len(rep.waiting)} khuyến nghị đang chờ vòng đấu; sớm nhất "
                         f"chấm được khi GW{soonest} kết thúc.")
    if rep.after_deadline:
        parts.append(f"{rep.after_deadline} khuyến nghị lưu SAU deadline của vòng nó "
                     f"nói tới nên không chấm (lúc đó đã biết một phần kết quả).")
    if rep.no_baseline:
        parts.append(f"{rep.no_baseline} khuyến nghị chờ FPL công bố điểm trung bình "
                     f"của vòng.")
    if rep.unreadable:
        parts.append(f"{rep.unreadable} lần chạy không có lời giải dùng được.")
    return " ".join(parts)

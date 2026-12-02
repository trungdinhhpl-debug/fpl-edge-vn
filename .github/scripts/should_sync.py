"""Lượt chạy này có nên đồng bộ không? In `run=true|false` vào $GITHUB_OUTPUT.

Vì sao có file này (đo 02/12/2026 trên 300 lượt chạy từ 03/09):
  * Lịch `0 */6 * * *` của GitHub chạy trễ TRUNG BÌNH 3,5 giờ, có lúc bỏ hẳn
    lượt — khoảng cách giữa hai lần đồng bộ lên tới 24,9 giờ (16 lần > 12 giờ).
  * Lúc chốt đội, dữ liệu trên web đã cũ 1–7 giờ (GW7, GW9 cũ hơn 7 giờ): tin
    họp báo, cờ chấn thương và kèo cuối tuần không vào được xP lẫn bản dự báo
    đóng băng để chấm mô hình.

Cách sửa: lịch chạy MỖI GIỜ (repo công khai nên phút chạy Actions miễn phí),
nhưng chỉ đồng bộ thật khi:
  1. sắp tới deadline (trong 3 giờ tới) và lần đồng bộ trước đã hơn 1,5 giờ; hoặc
  2. dữ liệu đã cũ hơn 7,5 giờ (nhịp định kỳ, giữ quota kèo ~3 lượt/ngày).

Không cài thư viện gì — chạy bằng python3 có sẵn trên máy GitHub, xong trong vài
giây, để lượt "không cần" gần như không tốn gì.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import datetime, timezone

FPL_BOOTSTRAP = "https://fantasy.premierleague.com/api/bootstrap-static/"
META_URL = os.getenv(
    "SYNC_META_URL", "https://fpl-edge-backend.onrender.com/api/meta/version"
)
STALE_HOURS = float(os.getenv("SYNC_STALE_HOURS", "7.5"))
PRE_DEADLINE_HOURS = float(os.getenv("SYNC_PRE_DEADLINE_HOURS", "3"))
PRE_DEADLINE_MIN_GAP_HOURS = float(os.getenv("SYNC_PRE_DEADLINE_MIN_GAP_HOURS", "1.5"))
# Đồng bộ mất ~2–5 phút; bắt đầu sát quá thì bản chụp rơi SAU deadline.
LATEST_START_BEFORE_DEADLINE_HOURS = 0.25
# Render không trả lời được thì không biết dữ liệu cũ bao nhiêu: chỉ chạy ở mấy
# giờ cố định, để một sự cố của Render không biến thành 24 lượt đồng bộ/ngày
# (mỗi lượt tốn 3 credit kèo).
FALLBACK_HOURS_UTC = {0, 8, 16}

UA = {"User-Agent": "FPL-Edge-VN/0.1 (independent fan project; sync gate)"}


def _get_json(url: str, timeout: float) -> dict:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def decide(now: datetime, next_deadline: datetime | None,
           data_as_of: datetime | None) -> tuple[bool, str]:
    """Quyết định thuần — tách riêng để test được không cần mạng."""
    to_dl = None if next_deadline is None else (next_deadline - now).total_seconds() / 3600
    if data_as_of is None:
        if now.hour in FALLBACK_HOURS_UTC:
            return True, "không đọc được thời điểm dữ liệu → chạy theo giờ dự phòng"
        if to_dl is not None and LATEST_START_BEFORE_DEADLINE_HOURS < to_dl <= PRE_DEADLINE_HOURS:
            return True, "không đọc được thời điểm dữ liệu, nhưng sắp tới deadline"
        return False, "không đọc được thời điểm dữ liệu, chưa tới giờ dự phòng"

    age = (now - data_as_of).total_seconds() / 3600
    if (
        to_dl is not None
        and LATEST_START_BEFORE_DEADLINE_HOURS < to_dl <= PRE_DEADLINE_HOURS
        and age >= PRE_DEADLINE_MIN_GAP_HOURS
    ):
        return True, f"còn {to_dl:.1f} giờ tới deadline, dữ liệu đã cũ {age:.1f} giờ"
    if age >= STALE_HOURS:
        return True, f"dữ liệu đã cũ {age:.1f} giờ (ngưỡng {STALE_HOURS:g})"
    dl_txt = "" if to_dl is None else f", còn {to_dl:.1f} giờ tới deadline"
    return False, f"dữ liệu mới {age:.1f} giờ{dl_txt} — bỏ qua lượt này"


def main() -> int:
    now = _parse(os.getenv("GATE_NOW")) or datetime.now(timezone.utc)

    if os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch":
        run, reason = True, "chạy tay (workflow_dispatch)"
    else:
        next_deadline = None
        try:
            boot = _get_json(FPL_BOOTSTRAP, 60)
            nxt = next((e for e in boot.get("events", []) if e.get("is_next")), None)
            next_deadline = _parse(nxt.get("deadline_time")) if nxt else None
        except Exception as exc:          # FPL lỗi thì vẫn còn nhịp định kỳ
            print(f"::warning::Không đọc được lịch FPL: {exc}")

        data_as_of = None
        try:
            # Render free ngủ dậy mất ~50 giây
            meta = _get_json(META_URL, 150)
            data_as_of = _parse((meta.get("season_state") or {}).get("data_as_of"))
        except Exception as exc:
            print(f"::warning::Không đọc được thời điểm dữ liệu từ backend: {exc}")

        run, reason = decide(now, next_deadline, data_as_of)

    print(f"run={'true' if run else 'false'} — {reason}")
    out = os.getenv("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"run={'true' if run else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

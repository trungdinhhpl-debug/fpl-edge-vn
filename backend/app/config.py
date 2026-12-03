"""Application configuration.

All secrets come from the environment / .env — never hard-coded.
Sensible defaults let the whole stack run locally with zero external services
(SQLite + in-memory cache), while production can point at Postgres + Redis.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---- App ----
    app_name: str = "FPL Edge VN"
    environment: str = "development"       # development | production
    debug: bool = True
    timezone: str = "Asia/Ho_Chi_Minh"

    # ---- API ----
    api_prefix: str = "/api"
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"

    # ---- Database ----
    # dev default = local SQLite file (no server needed);
    # prod = postgresql+psycopg://user:pass@host:5432/dbname
    database_url: str = "sqlite:///./fpl_edge.db"

    # ---- Cache ----
    # leave empty to use the built-in in-memory TTL cache
    redis_url: str = ""
    cache_ttl_seconds: int = 900

    # ---- External data sources ----
    fpl_base_url: str = "https://fantasy.premierleague.com/api"
    fpl_request_delay_ms: int = 120       # politeness delay between element-summary calls
    http_timeout_seconds: float = 20.0

    # The Odds API (optional) — probability provider. Empty => internal model fallback.
    odds_api_key: str = ""
    # Giá của việc TIÊU một free transfer bây giờ, tính bằng điểm. Đây là GIÁ TRỊ
    # QUYỀN CHỌN của việc chờ thêm tin đội hình — không phải một lượng suy ra được
    # từ dự báo. Kế toán FT thuần xP cho thấy giữ lại không mua thêm nước nào, chỉ
    # trì hoãn nước tốt nhất một vòng; nên phần còn lại đúng là giá của thông tin.
    # Sẽ đo được từ projection_snapshots sau vài chục vòng (bao nhiêu % số lần nước
    # tốt nhất đổi giữa lần chụp đầu và deadline). Xem services/transfer_verdict.py.
    ft_option_value: float = 0.8

    # how far to trust bookmaker consensus over the internal model, 0..1
    odds_market_weight: float = 0.7
    # Số nhà cái để trọng số trên đạt mức đầy đủ. Trận ít nhà cái ra giá hơn thì
    # trọng số hạ theo tỷ lệ (dốc tuyến tính), vì đồng thuận mỏng là bằng chứng
    # yếu hơn. Đặt = 1 để trở lại hành vi cũ (luôn dùng trọng số đầy đủ).
    odds_full_support_books: int = 8
    # Also pull the Asian handicap (`spreads`). It is the sharpest of the three
    # markets, but a request costs (markets x regions) credits, so this takes a
    # sync from 2 to 3 against the monthly quota.
    odds_include_handicap: bool = True
    # Relative weights of the three markets in the joint fit of (lam_home,
    # lam_away). Each market contributes the MEAN squared error over its own
    # lines, so these are true relative weights regardless of how many lines a
    # book hangs. See app/providers/probability.py.
    odds_weight_1x2: float = 1.0
    odds_weight_totals: float = 1.0
    odds_weight_handicap: float = 1.0
    # Dixon–Coles low-score correlation. Negative lifts 0-0 / 1-1 and trims
    # 1-0 / 0-1; -0.13 is the estimate from the original paper's English league
    # sample. It is a constant, not a fitted parameter — one match's prices
    # cannot identify it. Set 0 to fall back to an independent double-Poisson.
    odds_dixon_coles_rho: float = -0.13
    # Region nhà cái dùng cho MỌI lệnh gọi The Odds API. Credit tính theo
    # (số thị trường × số region), nên thêm region là nhân đôi chi phí.
    odds_region: str = "uk"

    # ---- Kèo ghi bàn theo cầu thủ (player_goal_scorer_anytime) ----
    # Tốn 1 credit MỖI TRẬN (tài liệu: credit = số thị trường × số region, và kèo
    # cầu thủ chỉ lấy được qua endpoint /events/{id}/odds, mỗi lần một trận). Kèo
    # đội hiện đã tốn 3 credit mỗi lần đồng bộ; ~10 trận một vòng nghĩa là phần này
    # tốn ~10 credit mỗi lượt lấy. Với gói 500/tháng thì nó PHẢI có ngân sách.
    odds_player_goals_enabled: bool = True
    # Số trận tối đa lấy trong MỘT lượt đồng bộ.
    odds_player_goals_max_fixtures: int = 10
    # Chỉ gọi lại một trận sau bấy nhiêu giờ kể từ lần lấy thành công gần nhất của
    # chính trận đó. Lịch đồng bộ 6 tiếng vì thế vẫn chỉ tốn ~10 credit mỗi ngày.
    odds_player_goals_min_refresh_hours: float = 24.0
    # Dừng lấy kèo cầu thủ khi quota còn ít hơn mức này. Kèo ĐỘI quan trọng hơn vì
    # nó đổi λ của mọi cầu thủ, nên nó được ưu tiên phần quota còn lại.
    odds_player_goals_reserve_credits: int = 30
    # Điều kiện áp dụng của kèo: unknown | appears | any.
    #
    # "unknown" là MẶC ĐỊNH CÓ CHỦ Ý. The Odds API không phát hành luật thanh toán,
    # nên ta không biết giá là P(ghi bàn) hay P(ghi bàn | ra sân) — hai cách hiểu
    # cho ra số bàn kỳ vọng khác nhau rõ rệt với cầu thủ có rủi ro ra sân. Khi chưa
    # xác minh thì kèo chỉ được HIỂN THỊ tham khảo, không đưa vào xP.
    #
    # Phần lớn nhà cái ghi "hoàn tiền nếu cầu thủ không ra sân" -> đặt "appears"
    # SAU KHI tự xác minh trên trang điều khoản của nhà cái mình dùng.
    odds_player_goals_condition: str = "unknown"
    # Kèo cũ hơn bấy nhiêu giờ thì CHỈ hiển thị, không đưa vào xP. Đội hình, chấn
    # thương và cả tỷ lệ cược đổi trong tuần; một giá lấy từ ba ngày trước mô tả một
    # trận đấu khác với trận sắp đá. Giá trị này phải LỚN HƠN
    # ODDS_PLAYER_GOALS_MIN_REFRESH_HOURS, nếu không thì mọi giá đều cũ ngay khi vừa
    # qua ngưỡng làm mới.
    odds_player_goals_max_age_hours: float = 72.0
    # Trọng số của thị trường khi pha với mô hình cho thành phần ghi bàn, 0..1.
    # **GIẢ ĐỊNH CHƯA KIỂM CHỨNG** — đặt bằng trọng số kèo ở cấp đội
    # (`odds_market_weight`) vì chưa có cơ sở nào để chọn khác; sẽ đo được từ
    # `projection_snapshots` sau vài chục vòng đã đóng.
    odds_player_goals_weight: float = 0.7

    # ---- Vai trò chiến thuật & điểm yếu đối thủ theo vị trí ----
    # Đường dẫn tệp JSON khai vai trò chiến thuật từng cầu thủ (LW/RW/ST/AM/CM/DM/
    # LB/RB/LWB/RWB/CB/GK). FPL API KHÔNG có dữ liệu này và nó **không được suy ra
    # từ nhãn GK/DEF/MID/FWD** — xem app/engine/roles.py. Rỗng = tính năng tắt, hệ
    # số điều chỉnh theo vị trí đúng bằng 1.0 và giao diện nói "Chưa đủ dữ liệu".
    player_roles_json: str = ""
    # Lấy vai trò từ API công khai của Premier League (app/providers/pl_positions.py).
    #
    # BẬT theo quyết định của người vận hành (2026-09-09). Hai điều kiện kèm theo,
    # ghi ở đây để lần sau không phải tra lại:
    #   * robots.txt của premierleague.com cho phép crawl (chỉ chặn tham số truy vấn);
    #   * Điều khoản sử dụng giới hạn ở "private and personal use" và nói phát hành
    #     lại cần chấp thuận bằng văn bản — nên giao diện LUÔN ghi nguồn
    #     ("Nguồn vai trò: Premier League …") ở mọi chỗ hiện vai trò.
    # Đặt false để tắt lại mà không phải sửa code.
    pl_positions_enabled: bool = True
    # Ép dùng một compSeason id cụ thể; để 0 = tự lấy mùa mới nhất từ API.
    pl_positions_season_id: int = 0
    # Số quả 11m THỰC TẾ từng cầu thủ đã đá (app/providers/pl_penalties.py), cùng
    # nguồn và cùng điều khoản với vai trò ở trên. FPL chỉ phát xG TỔNG (gồm 11m) và
    # không có số quả 11m đã đá, nên thiếu nguồn này thì engine chỉ trừ được một tỷ
    # lệ trung bình — người đá nhiều hơn mức đó bị thổi phồng xG bóng sống. Tắt thì
    # engine quay về cách trừ theo tỷ lệ cũ, không lỗi gì.
    pl_penalties_enabled: bool = True
    # Bật phần điều chỉnh theo vị trí. Tắt thì hệ số luôn 1.0 dù có tệp vai trò.
    positional_adjustment_enabled: bool = True

    # ---- Pre-season down-weighting ----
    # The FPL API publishes neither managers nor transfer history, so a club that
    # changed manager and a player who changed club cannot be detected from it.
    # These lists are maintained by hand; an empty list means NOBODY HAS TOLD US,
    # which season_state reports explicitly rather than implying nothing changed.
    # Defaults below are the 2026/27 lists, verified 2026-08-05. They are
    # season-specific data living in code because no API provides them; replace
    # them each season, or override per-environment with the env vars.
    #
    # New managers (Premier League official manager line-up + Flashscore, plus
    # Sky/NBC for Newcastle):
    #   BOU Marco Rose · CHE Xabi Alonso · COV Frank Lampard · CRY Pierre Sage
    #   FUL Alvaro Arbeloa · HUL Sergej Jakirovic · IPS Gary O'Neil
    #   LIV Andoni Iraola · MCI Enzo Maresca · NEW Matthias Jaissle
    #   NFO Oliver Glasner · TOT Roberto De Zerbi (bổ nhiệm 31/03/2026, tức phần
    #   lớn mẫu mùa trước vẫn dưới HLV khác)
    new_manager_clubs: str = "BOU,CHE,COV,CRY,FUL,HUL,IPS,LIV,MCI,NEW,NFO,TOT"
    # Players who moved BETWEEN Premier League clubs in summer 2026. Arrivals
    # from abroad are deliberately absent: they have zero Premier League minutes
    # and the model already estimates them by role. Every id below was
    # cross-checked against live FPL data — each player's current club matches
    # the reported destination, so the list is not taken on the report's word.
    #   43 Tielemans AVL→MUN · 162 Andrey Santos CHE→MUN · 325 Darlow LEE→MUN
    #   455 Tonali NEW→TOT · 112 Van Hecke BHA→TOT · 498 Senesi BOU→TOT
    #   40 Rogers AVL→CHE · 136 Welbeck BHA→CHE · 101 Henderson BRE→CHE
    #   200 Lacroix CRY→CHE · 481 Anderson NFO→MCI · 104 Onyeka BRE→COV
    #   259 Diop FUL→IPS · 260 Wilson FUL→LEE
    new_signing_players: str = ("43,162,325,455,112,498,40,136,101,200,481,"
                                "104,259,260")
    # How far last season's sample still describes the player. Lower = the
    # minutes model shrinks harder toward the positional prior.
    prior_weight_new_manager: float = 0.6
    prior_weight_new_signing: float = 0.4

    # ---- Nguồn "chuyên gia" (app/providers/fpl_experts.py) ----
    # Bao nhiêu người dẫn đầu bảng xếp hạng tổng được lấy đội hình để tính đồng
    # thuận. Mỗi người tốn MỘT lệnh gọi API, nên con số này là đánh đổi trực tiếp
    # giữa độ mịn của đồng thuận và thời gian đồng bộ (100 người ≈ 12 giây ở mức
    # `fpl_request_delay_ms` mặc định).
    expert_top_manager_count: int = 100
    # Lấy đồng thuận nhóm dẫn đầu khi đồng bộ. Tắt thì trang Chuyên gia chỉ còn
    # nguồn mô hình của FPL, và nói rõ là đã bị tắt.
    expert_fetch_top_managers: bool = True

    # Understat (optional, Phase 2). Empty => rely on FPL's own xG/xA.
    understat_enabled: bool = False

    # Championship data for newly-promoted clubs (free CSV, no key).
    # Only used to rank the promoted sides against each other — see
    # app/providers/championship.py. Set false to drop the feature entirely.
    championship_enabled: bool = True
    # how strongly Championship dominance carries over (0 = ignore, 1 = full)
    championship_damping: float = 0.35

    # ---- Ingestion / jobs ----
    auto_sync_on_startup: bool = True      # run a sync if the DB looks empty
    enable_scheduler: bool = False         # APScheduler background refresh
    # Số liệu thật từng trận (`player_gameweek_stats`). Nguồn là /event/{gw}/live/
    # — một lệnh cho cả vòng, không phải ~700 lệnh element-summary — nên bật mặc
    # định. Không có bảng này thì xMins không có "recent games", xG theo từng trận
    # trống, và fill_outcomes không chấm được dự báo sau mỗi vòng.
    sync_players_detail: bool = True

    # ---- Modelling ----
    projection_horizon: int = 8            # gameweeks the engine projects ahead
    montecarlo_iterations: int = 10_000
    # PHẢI tăng khi engine đổi cách tính, vì `projection_snapshots` và
    # `captain_picks` gắn nhãn này vào từng dự báo đã đóng băng. Hai bản dự báo do
    # hai engine khác nhau tạo ra mà mang cùng nhãn thì trang Model Performance
    # không phân biệt được — tức chính công cụ đo chất lượng mô hình mất tác dụng.
    #
    # 0.4.0 (2026-08-06): luật BPS theo mùa + quy đổi BPS mang từ mùa trước; viết
    #   lại mô hình bonus thành chia quỹ 6 điểm mỗi trận; bảo toàn tổng bàn thắng
    #   của đội theo λ; khớp Monte Carlo với giải tích ở 5 chỗ (điểm ra sân đủ 60
    #   phút, sạch lưới, bàn thua, tần suất bonus, mẫu số share); đồng thuận nhà cái
    #   chuyển sang trung vị + hạ trọng số khi thị trường mỏng.
    # 0.5.0 (2026-08-07): viết lại toàn bộ phần lịch thi đấu theo 6 bước. Prior đội
    #   bóng thành phép gộp 5 nguồn có trọng số (45/25/15/10/5) với chuẩn hoá lại
    #   khi thiếu nguồn; hiệu chỉnh theo đối thủ bằng IPF khi có xG theo trận; λ
    #   chuyển sang dạng log cộng 10 số hạng (thêm đội hình, ngày nghỉ, mật độ) và
    #   λ_against dùng chung một công thức với λ_for; blend kèo chuyển từ trung bình
    #   CỘNG sang trung bình HÌNH HỌC, kèm hệ số hiệu chuẩn toàn cục lan sang các
    #   trận chưa có giá. λ của MỌI trận đổi -> xP đổi theo.
    # 0.6.0 (2026-08-11): tách chấm 11m khỏi bóng sống — tỷ lệ đo ở cấp GIẢI (cấp
    #   cầu thủ không đủ mẫu), người đá đọc từ `penalties_order`, phần 11m co giãn
    #   theo độ khó trận yếu hơn bóng sống, và bỏ `pen_bump` vốn đếm hai lần. Vòng
    #   đôi: thêm xoay tua (tương quan âm giữa hai lần đá chính, giữ nguyên biên
    #   duyên nên xP không đổi — chỉ phương sai đổi) và mệt mỏi ở trận thứ hai.
    # 0.10.0 (2026-09-09): thành phần GHI BÀN của xP được thay theo hai nguồn mới —
    #   điểm yếu phòng ngự của đối thủ theo TRỤC VỊ TRÍ (đo bằng xG bị cho phép, so
    #   tương đối trong nội bộ từng đối thủ để không đếm hai lần phần λ đã biết) và
    #   kèo `player_goal_scorer_anytime` (loại biên trong nội bộ từng nhà cái, đồng
    #   thuận bằng trung vị, chuyển sang số bàn kỳ vọng qua TỪNG kịch bản phút).
    #   Công thức: xP_mới = xP_cũ + (bàn mới − bàn cũ) × điểm mỗi bàn; chỉ thành
    #   phần ghi bàn đổi. Không có nguồn nào thì xP giống hệt 0.9.0 — nhưng nhãn vẫn
    #   phải tăng, vì hai bản dự báo cùng nhãn mà khác cách tính sẽ làm trang Model
    #   Performance mất tác dụng.
    # 0.11.0 (2026-10-20): xG bóng sống trừ đúng SỐ QUẢ 11m THẬT từng cầu thủ đã đá
    #   (API Premier League) ở cả mẫu mùa này lẫn nền mùa trước, thay cho trừ một tỷ
    #   lệ trung bình; tỷ lệ 11m của giải cũng đếm thật thay vì suy từ số quả hỏng.
    #   Share ghi bàn của Monte Carlo dùng cùng thước đo. Thiếu nguồn thì quay về
    #   cách cũ.
    # 0.12.0 (2026-10-20): phần 11m co giãn theo λ của trận so với NỀN GIẢI với độ
    #   co giãn ĐO ĐƯỢC 0.95 (140 đội-mùa, 708 quả) — trước là 0.5 đặt tay và so với
    #   trung bình của chính đội, nên người đá 11m của đội yếu được cộng quá tay. Trừ
    #   −2 điểm cho số quả 11m HỎNG kỳ vọng (tỷ lệ vào đo được 81%).
    # 0.13.0 (2026-10-20): số hạng đội hình (lineup) lấy đội hình tham chiếu là 11
    #   người đá nhiều phút nhất mùa này (tiền mùa mới theo giá), và người vắng nhường
    #   suất cho người kế tiếp. Bản cũ lấy 11 người đắt nhất ở mọi thời điểm: Brighton
    #   có 4/11 người đắt nhất chấn thương từ đầu mùa (0 phút) nên λ tấn công bị nhân
    #   0.64 và λ đối thủ 1.56; đội đắt mà khoẻ (Brentford, Arsenal) được cộng oan.
    #   Cùng nguyên tắc cho thành phần "chất lượng đội hình" của prior đội (theo
    #   phút, không theo giá) và xếp vai trò theo giá (người chấn thương xếp sau).
    #   KIẾN TẠO: xA quy về thang kiến tạo FPL (~1.4 lần, đo tại chỗ), trộn 20% kiến
    #   tạo thật (backtest 2 mùa: −2.3% deviance), và tổng kiến tạo đội = λ × kiến
    #   tạo mỗi bàn của giải (~0.92) thay vì ≈ 0.63λ. Bàn thắng KHÔNG trộn bàn thật —
    #   backtest không thấy lợi ích nào.
    # 0.14.0 (2026-10-21): share bàn thắng/kiến tạo của Monte Carlo dựng từ KỲ VỌNG
    #   GIẢI TÍCH của từng trận, quy về share khi có mặt, rồi chỉnh vài vòng cho
    #   trung bình khớp đúng kỳ vọng đó. Share cũ dựng từ tổng cả mùa, tức đã gồm
    #   sẵn số phút từng được đá, và MC nhân thêm xác suất ra sân: trụ cột ôm phần
    #   của người đá luân phiên (GW8, xP > 2.5, bàn MC/giải tích: hậu vệ 1.34, tiền
    #   vệ 1.17, tiền đạo 1.15; kiến tạo 1.24/1.15/1.08 -> cả sáu về 0.98–1.01).
    #   xP KHÔNG đổi một chữ số; ceiling, P(haul), phương sai đổi.
    # 0.15.0 (2026-12-02): DefCon tính đuôi TRONG từng kịch bản phút (đá chính /
    #   vào thay) thay vì trên phút trung bình, phân phối âm nhị thức r=5 thay
    #   Poisson, co tỷ lệ/90 về prior 270 phút thay 540. Dự báo đóng băng GW1–12:
    #   DefCon mô hình 0.069 vs thật 0.212 điểm/người/trận (MID 0.022 vs 0.163).
    #   Backtest GW3–12: log-loss DEF 0.440 -> 0.311, MID 0.270 -> 0.151, tỷ lệ
    #   vượt ngưỡng DEF 6.8% -> 11.0% (thật 10.9%). Xem xpoints.DEFCON_NB_DISPERSION.
    # 0.16.0 (2026-12-02): sạch lưới & trừ điểm thủng lưới coi λ là BẤT ĐỊNH (âm
    #   nhị thức k=6) và chỉ đếm bàn thua lúc cầu thủ CÒN TRÊN SÂN (phần trận khi
    #   đã đá đủ 60'). Đo GW1–12: sạch lưới 0.346 vs thật 0.446 điểm/người/trận dù
    #   λ cấp đội không lệch (1.45 vs 1.40). Thật/mới: GK 0.283/0.289, DEF 0.297/
    #   0.298, MID 0.345/0.325 (cũ ~0.25 cả ba). Xem xpoints.CS_LAMBDA_SHAPE.
    # 0.17.0 (2026-12-03): bảo toàn suất đá chính — P(đá chính) của mỗi đội được
    #   chia lại (cộng một hằng số trên logit) cho đúng 1 thủ môn + 10 cầu thủ
    #   ngoài sân mỗi trận. Trước đó chấm riêng từng người: GW14 tổng mỗi đội chỉ
    #   9.85 (Sunderland 7.82), suất của người chấn thương biến mất. Chạy thử trên
    #   dự báo đóng băng GW1–12 (n=3.763): Spearman tốt hơn 10/12 vòng (+0.004),
    #   RMSE 2.883 -> 2.874, top-10 15.0% -> 15.8%, log-loss đá chính 0.306 ->
    #   0.298. Xem xmins.rebalance_team_starts.
    # 0.18.0 (2026-12-03): phút thi đấu bắt kịp người vừa đổi vai trò. Vòng kế
    #   tiếp dùng tín hiệu "nhanh": 3 trận gần nhất, trọng số 1 ; 0,2 ; 0,04, làm
    #   mượt k=1; đá chính mà rời sân trước 60' tính 0,5. Vòng xa hơn trộn dần về
    #   cách cũ (h=2: 50%, h≥3: 25% nhanh). Dự báo đóng băng GW2–12 (n=5.430):
    #   log-loss đá chính 0.386 -> 0.356, Spearman xP từng vòng 0.404 -> 0.438
    #   (10/11 vòng), RMSE 2.836 -> 2.812; nhóm vừa đổi vai trò 0.19 -> 0.31. Đếm
    #   bằng cờ đá chính thật của FPL thì TỆ HƠN (0.395). Xem xmins.FAST_RECENT_*.
    model_version: str = "xp-0.18.0"

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def db_url(self) -> str:
        """Normalised SQLAlchemy URL.

        Managed Postgres providers (Railway, Render, Supabase, Neon, Heroku) hand
        out `postgres://` or `postgresql://` URLs; SQLAlchemy 2 + psycopg 3 needs
        the `postgresql+psycopg://` driver prefix. Normalise so the raw provider
        URL works as-is in DATABASE_URL.
        """
        url = self.database_url
        if url.startswith("postgres://"):
            return "postgresql+psycopg://" + url[len("postgres://"):]
        if url.startswith("postgresql://") and "+psycopg" not in url:
            return "postgresql+psycopg://" + url[len("postgresql://"):]
        return url

    @property
    def is_sqlite(self) -> bool:
        return self.db_url.startswith("sqlite")


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()

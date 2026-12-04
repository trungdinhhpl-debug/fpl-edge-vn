"use client";
import Link from "next/link";
import { useMemo, useState } from "react";
import { Telescope } from "lucide-react";
import {
  CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from "recharts";
import { useApi } from "@/lib/api";
import {
  Badge, Button, Card, CardContent, CardHeader, CardTitle, ErrorBox, Input, Select, Spinner,
  Stat,
} from "@/components/ui";
import { PosTag } from "@/components/fpl";

/** Siêu tiên tri — ai đang may, ai đang xui; và mô hình còn cách trần bao xa.
 *
 * "Siêu tiên tri" biết trước số liệu chỉ có sau tiếng còi (phút, xG/xA, xG đối thủ
 * tạo ra, thẻ, cứu thua, DefCon) và tính ra số điểm cầu thủ ĐÁNG ĐƯỢC. Điểm thật
 * trừ điểm đáng được là phần may rủi — thứ không lặp lại ở vòng sau. Nó không bao
 * giờ là đầu vào dự báo: trước deadline những số đó chưa tồn tại.
 */

// Ba slot đầu của bảng màu phân loại — qua kiểm tra mọi cặp (mù màu và mắt
// thường) ở cả hai chế độ. Chế độ sáng có hai màu dưới 3:1 so với nền, nên mọi
// thanh/đường đều có số in bên cạnh hoặc bảng số đi kèm.
const VIZ_CSS = `
.oracle-viz { --s1: #257de0; --s2: #f47230; --s3: #00b894; }
.dark .oracle-viz { --s1: #338ced; --s2: #e76624; --s3: #00a888; }
`;
const UNLUCKY = "var(--s1)";
const LUCKY = "var(--s2)";

const WINDOWS = [1, 4, 6, 10];
const POSITIONS = ["ALL", "GK", "DEF", "MID", "FWD"] as const;
const SORTS = [
  { key: "luck", label: "Tổng" },
  { key: "attack_luck", label: "Dứt điểm" },
  { key: "defence_luck", label: "Thủng lưới" },
] as const;
type SortKey = (typeof SORTS)[number]["key"];

const STATUS_LABEL: Record<string, string> = {
  d: "chưa chắc đá", i: "chấn thương", s: "treo giò", u: "không đá", n: "không đá",
};

export default function OraclePage() {
  return (
    <div className="oracle-viz space-y-4">
      <style>{VIZ_CSS}</style>
      <div>
        <h1 className="flex items-center gap-2 text-2xl font-bold">
          <Telescope className="h-6 w-6 text-primary" /> Siêu tiên tri
        </h1>
        <p className="max-w-3xl text-sm text-muted-foreground">
          Điểm FPL trộn hai thứ: cầu thủ chơi hay đến đâu, và bóng có chịu vào lưới
          hay không. Trang này tách hai thứ đó ra. Với từng cầu thủ, nó tính số điểm{" "}
          <b className="text-foreground">đáng được</b> từ chất lượng cơ hội trong các
          trận đã đá, rồi so với điểm thật. Phần chênh là{" "}
          <b className="text-foreground">may hay xui</b> — thứ thường không lặp lại ở
          vòng sau.
        </p>
      </div>

      <HowToRead />
      <LuckSection />
      <HowToUse />
      <ModelSection />
    </div>
  );
}

// ------------------------------------------------------------------ cách đọc ----
function HowToRead() {
  return (
    <div className="grid gap-3 md:grid-cols-3">
      <div className="rounded-md border bg-card p-3 text-sm">
        <div className="font-semibold text-foreground">Điểm đáng được</div>
        <p className="mt-1 text-muted-foreground">
          Số điểm cầu thủ sẽ có nếu bàn thắng và bàn thua đến đúng như chất lượng cơ
          hội: xG, xA của cầu thủ, và xG đối thủ tạo ra lúc cầu thủ còn trên sân. Phút
          ra sân, bonus, thẻ, cứu thua, DefCon giữ nguyên số thật.
        </p>
      </div>
      <div className="rounded-md border bg-card p-3 text-sm">
        <div className="flex items-center gap-2 font-semibold text-foreground">
          <span className="inline-block h-2.5 w-2.5 rounded-sm" style={{ background: UNLUCKY }} />
          Xui (số âm)
        </div>
        <p className="mt-1 text-muted-foreground">
          Có cơ hội tốt mà điểm thấp: sút nhiều không vào, hoặc đội thủng lưới dù đối
          thủ chẳng tạo được gì. Nếu vẫn đá chính, điểm thường nhích lên lại.
        </p>
      </div>
      <div className="rounded-md border bg-card p-3 text-sm">
        <div className="flex items-center gap-2 font-semibold text-foreground">
          <span className="inline-block h-2.5 w-2.5 rounded-sm" style={{ background: LUCKY }} />
          May (số dương)
        </div>
        <p className="mt-1 text-muted-foreground">
          Điểm cao hơn cơ hội: vài cú sút khó đều vào, hoặc giữ sạch lưới dù bị ép.
          Khó lặp lại — điểm thường hạ nhiệt.
        </p>
      </div>
    </div>
  );
}

// ------------------------------------------------------------- bảng may/xui ----
function LuckSection() {
  const [last, setLast] = useState(6);
  const [pos, setPos] = useState<(typeof POSITIONS)[number]>("ALL");
  const [by, setBy] = useState<SortKey>("luck");
  const [q, setQ] = useState("");
  const [shown, setShown] = useState(10);
  const { data, error, reload, loading } = useApi<any>(`/api/model/oracle/luck?last=${last}`);

  const all: any[] = data?.players ?? [];
  const rows = useMemo(
    () => all.filter((r) => pos === "ALL" || r.position === pos),
    [all, pos],
  );
  const asc = useMemo(() => [...rows].sort((a, b) => a[by] - b[by]), [rows, by]);
  const maxAbs = Math.max(1, ...rows.map((r) => Math.abs(r[by])));
  const query = fold(q.trim());
  const matches = query ? asc.filter((r) => fold(r.name).includes(query)) : [];
  const unlucky = asc.filter((r) => r[by] < 0).slice(0, shown);
  const lucky = [...asc].reverse().filter((r) => r[by] > 0).slice(0, shown);
  const big = all.filter((r) => Math.abs(r.luck) >= 5).length;
  const gws: number[] = data?.gameweeks ?? [];

  return (
    <Card>
      <CardHeader className="space-y-3">
        <div>
          <CardTitle className="text-base">Ai đang may, ai đang xui</CardTitle>
          {data && gws.length > 0 && (
            <p className="text-sm text-muted-foreground">
              {all.length} cầu thủ đá trung bình từ 60 phút mỗi vòng trong {rangeLabel(gws)}.{" "}
              {big > 0 && (
                <>
                  <b className="text-foreground">{big} người</b> có điểm thật lệch từ 5
                  điểm trở lên so với điểm đáng được.
                </>
              )}
            </p>
          )}
        </div>

        <div className="flex flex-wrap items-end gap-3 text-sm">
          <Field label="Số vòng gần nhất">
            <Segmented
              options={WINDOWS.map((w) => ({ value: String(w), label: `${w}` }))}
              value={String(last)}
              onChange={(v) => { setLast(Number(v)); setShown(10); }}
            />
          </Field>
          <Field label="Vị trí">
            <Segmented
              options={POSITIONS.map((p) => ({ value: p, label: p === "ALL" ? "Tất cả" : p }))}
              value={pos}
              onChange={(v) => { setPos(v as any); setShown(10); }}
            />
          </Field>
          <Field label="May/xui ở khâu nào">
            <Select aria-label="May/xui ở khâu nào" value={by} onChange={(e) => setBy(e.target.value as SortKey)} className="h-8 text-xs">
              {SORTS.map((s) => <option key={s.key} value={s.key}>{s.label}</option>)}
            </Select>
          </Field>
          <Field label="Tìm cầu thủ (chấm đội của bạn)" className="min-w-[180px] flex-1">
            <Input
              aria-label="Tìm cầu thủ"
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="vd. Salah"
              className="h-8 text-xs"
            />
          </Field>
          {loading && data && <span className="pb-1.5 text-xs text-muted-foreground">đang tải…</span>}
        </div>
      </CardHeader>

      <CardContent className="space-y-3">
        {error && <ErrorBox error={String(error)} onRetry={reload} />}
        {!data && !error && <Spinner label="Đang lấy số liệu sau trận của từng vòng…" />}
        {data?.gameweeks_failed?.length > 0 && (
          <Badge className="bg-caution/15 text-caution">
            thiếu số liệu vòng {data.gameweeks_failed.join(", ")}
          </Badge>
        )}
        {data && (data.in_progress_gameweek || last === 1) && (
          <p className="rounded-md bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
            {data.in_progress_gameweek && (
              <>
                Vòng {data.in_progress_gameweek} chưa được FPL chốt điểm nên chưa vào bảng —
                sẽ tự có ngay khi FPL chốt cả vòng.{" "}
              </>
            )}
            {last === 1 && (
              <>
                Một vòng chỉ là một trận: dùng để hiểu vì sao điểm vòng vừa rồi cao hay
                thấp, chưa đủ để quyết định mua bán.
              </>
            )}
          </p>
        )}

        {data && (
          query ? (
            <LuckList
              title={`Kết quả tìm “${q.trim()}”`}
              note={matches.length === 0
                ? "Không thấy — có thể cầu thủ đá chưa đủ 60 phút mỗi vòng, hoặc khác vị trí đang lọc."
                : "Xếp từ xui nhất tới may nhất."}
              rows={matches} by={by} maxAbs={maxAbs} nextGw={data.next_gameweek}
            />
          ) : (
            <>
              <div className="grid gap-6 lg:grid-cols-2">
                <LuckList
                  title="Xui nhất — điểm thấp hơn cơ hội"
                  note={last === 1
                    ? "Có cơ hội tốt mà điểm thấp ở vòng này."
                    : "Đáng giữ, đáng cân nhắc mua — nếu vẫn đá chính và lịch không quá khó."}
                  rows={unlucky} by={by} maxAbs={maxAbs} nextGw={data.next_gameweek}
                />
                <LuckList
                  title="May nhất — điểm cao hơn cơ hội"
                  note={last === 1
                    ? "Điểm vòng này cao hơn cơ hội tạo ra."
                    : "Đừng đuổi theo chuỗi điểm này; nó thường không kéo dài."}
                  rows={lucky} by={by} maxAbs={maxAbs} nextGw={data.next_gameweek}
                />
              </div>
              {(unlucky.length === shown || lucky.length === shown) && (
                <div className="flex justify-center">
                  <Button variant="outline" size="sm" onClick={() => setShown((n) => n + 10)}>
                    Xem thêm 10 người mỗi cột
                  </Button>
                </div>
              )}
            </>
          )
        )}

        {data && (
          <div className="flex flex-wrap gap-4 border-t pt-3 text-xs text-muted-foreground">
            <LegendDot color={UNLUCKY} label="xui: điểm thật thấp hơn điểm đáng được" />
            <LegendDot color={LUCKY} label="may: điểm thật cao hơn điểm đáng được" />
            <span>
              Thanh dài nhất = {maxAbs.toFixed(1)} điểm. “Dứt điểm” là bàn/kiến tạo (cả
              11m hỏng) so với xG/xA; “thủng lưới” là sạch lưới/bàn thua so với xG đối thủ.
            </span>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

function LuckList({ title, note, rows, by, maxAbs, nextGw }: {
  title: string; note: string; rows: any[]; by: SortKey; maxAbs: number; nextGw?: number;
}) {
  return (
    <div>
      <div className="font-semibold text-foreground">{title}</div>
      <p className="text-xs text-muted-foreground">{note}</p>
      <ol className="mt-1 divide-y">
        {rows.map((r) => <LuckRow key={r.id} r={r} by={by} maxAbs={maxAbs} nextGw={nextGw} />)}
      </ol>
    </div>
  );
}

function LuckRow({ r, by, maxAbs, nextGw }: {
  r: any; by: SortKey; maxAbs: number; nextGw?: number;
}) {
  const v: number = r[by];
  const status = r.status && r.status !== "a" ? STATUS_LABEL[r.status] ?? r.status : null;
  return (
    <li className="py-2.5">
      <div className="flex items-baseline justify-between gap-2">
        <div className="flex min-w-0 items-center gap-1.5">
          <Link href={`/players/${r.id}`} className="truncate font-medium hover:text-primary">
            {r.name}
          </Link>
          <PosTag pos={r.position} />
          {status && (
            <Badge className="bg-caution/15 text-caution">
              {status}{r.chance_next != null ? ` · ${r.chance_next}%` : ""}
            </Badge>
          )}
        </div>
        <span className="shrink-0 font-semibold tabular-nums text-foreground">
          {signed(v)} <span className="text-xs font-normal text-muted-foreground">điểm</span>
        </span>
      </div>
      <div className="text-xs text-muted-foreground">
        {r.team} · £{r.price.toFixed(1)} · {r.ownership.toFixed(1)}% sở hữu · {r.games} trận
      </div>
      <LuckBar value={v} maxAbs={maxAbs}
               title={`Thật ${r.actual} · đáng được ${r.deserved.toFixed(1)} · dứt điểm ${signed(r.attack_luck)} · thủng lưới ${signed(r.defence_luck)}`} />
      <div className="flex flex-wrap gap-x-3 text-xs tabular-nums text-muted-foreground">
        <span>thật <b className="text-foreground">{r.actual}</b> / đáng được{" "}
          <b className="text-foreground">{r.deserved.toFixed(1)}</b></span>
        <span>dứt điểm {signed(r.attack_luck)}</span>
        <span>thủng lưới {signed(r.defence_luck)}</span>
        {r.position !== "GK" && <span>bàn {r.goals} / xG {r.xg.toFixed(1)}</span>}
        {r.next_xp != null && nextGw && (
          <span>xP GW{nextGw} <b className="text-foreground">{r.next_xp.toFixed(1)}</b></span>
        )}
      </div>
    </li>
  );
}

/** Thanh phân kỳ quanh 0: âm (xui) mọc sang trái, dương (may) sang phải. */
function LuckBar({ value, maxAbs, title }: { value: number; maxAbs: number; title: string }) {
  const w = (Math.min(1, Math.abs(value) / maxAbs) * 50).toFixed(2);
  const neg = value < 0;
  return (
    <div className="relative my-1.5 h-2.5 w-full rounded-sm bg-muted/40" role="img"
         aria-label={`${neg ? "xui" : "may"} ${Math.abs(value).toFixed(1)} điểm`} title={title}>
      <div className="absolute -inset-y-0.5 left-1/2 w-px bg-muted-foreground/60" />
      <div
        className={`absolute inset-y-0 ${neg ? "right-1/2 rounded-l" : "left-1/2 rounded-r"}`}
        style={{ width: `${w}%`, background: neg ? UNLUCKY : LUCKY }}
      />
    </div>
  );
}

// ------------------------------------------------------------- cách dùng ----
function HowToUse() {
  const tips = [
    ["Đừng đuổi theo điểm nóng.",
     "Người ở cột “may” thường hạ nhiệt. Đừng tốn lượt chuyển, càng đừng nhận −4, chỉ vì vài vòng điểm cao."],
    ["Đừng vội bán người đang xui.",
     "Cơ hội vẫn đến đều thì điểm thường quay lại. Bán vì mất suất, chấn thương hay lịch khó — không bán vì vài vòng tịt ngòi."],
    ["Tìm hàng ít người có.",
     "Người xui, giá mềm, ít người sở hữu: đám đông chấm bằng điểm thật nên đang bỏ qua họ. Khi họ nổ, bạn vượt hạng."],
    ["Chấm đội của chính bạn.",
     "Gõ tên từng cầu thủ vào ô tìm. Cả đội đang âm nhiều nghĩa là đội đang xui, không phải chọn sai — đừng đập đi làm lại."],
  ];
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Dùng bảng này khi chọn đội thế nào</CardTitle>
      </CardHeader>
      <CardContent className="grid gap-3 text-sm sm:grid-cols-2">
        {tips.map(([h, b]) => (
          <div key={h}>
            <div className="font-medium text-foreground">{h}</div>
            <p className="text-muted-foreground">{b}</p>
          </div>
        ))}
        <div className="rounded-md bg-muted/40 p-3 text-xs text-muted-foreground sm:col-span-2">
          <b className="text-foreground">Giới hạn.</b> xP của trang đã tính từ xG/xA chứ
          không từ điểm thật, nên tự nó ít bị may/xui đánh lừa — bảng này giúp nhất khi
          đọc bảng điểm, form, và quyết định của người khác. Vài chân sút giỏi thật vượt
          xG mùa nào cũng vậy; vài vòng thì chưa đủ để phân biệt giỏi với may. Phần
          thủng lưới thuộc về cả hàng thủ: hậu vệ xui thường vì cả đội xui. Bonus giữ
          nguyên số thật ở cả hai vế, nên không bao giờ bị tính là may.
        </div>
      </CardContent>
    </Card>
  );
}

// ------------------------------------------------------- mô hình vs trần ----
function ModelSection() {
  const { data, error, reload } = useApi<any>("/api/model/oracle");
  const [open, setOpen] = useState(false);

  const title = (
    <CardHeader>
      <CardTitle className="text-base">Mô hình của trang đoán giỏi đến đâu</CardTitle>
      <p className="text-sm text-muted-foreground">
        Thước đo: xếp đúng thứ tự cầu thủ theo điểm thật đến mức nào (hệ số Spearman —
        1 là đúng hoàn toàn, 0 là như bốc thăm). Chấm trên dự báo đã khoá trước
        deadline của các vòng đã đá.
      </p>
    </CardHeader>
  );

  if (error) {
    return (
      <Card>{title}<CardContent><ErrorBox error={String(error)} onRetry={reload} /></CardContent></Card>
    );
  }
  if (!data) {
    return <Card>{title}<CardContent><Spinner label="Đang chấm các vòng đã đá…" /></CardContent></Card>;
  }

  const ladder: any[] = data.ladder ?? [];
  const byKey: Record<string, any> = Object.fromEntries(ladder.map((x) => [x.key, x]));
  const sample = data.sample ?? {};
  const gap = data.gap;

  if (!sample.n) {
    return (
      <Card>
        {title}
        <CardContent className="text-sm text-muted-foreground">
          Chưa có dự báo đã khoá nào để chấm.
          {sample.gameweeks_failed?.length > 0 && (
            <> Không lấy được số liệu sau trận của vòng {sample.gameweeks_failed.join(", ")}.</>
          )}
        </CardContent>
      </Card>
    );
  }

  const tiles = [
    ["form", "Chỉ nhìn form FPL"],
    ["model", "Mô hình FPL Edge"],
    ["model_minutes", "Mô hình + biết trước ai đá"],
    ["oracle", "Siêu tiên tri (trần)"],
  ];

  return (
    <Card>
      {title}
      <CardContent className="space-y-4">
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          {tiles.map(([k, label]) => (
            <Stat key={k} label={label} value={num(byKey[k]?.spearman)}
                  className={k === "model" ? "ring-1 ring-primary/40" : undefined} />
          ))}
        </div>
        <p className="max-w-3xl text-sm text-muted-foreground">
          Ngay cả khi biết trước mọi số liệu sau trận, xếp hạng vẫn không hoàn hảo (
          {num(byKey.oracle?.spearman)}) vì bóng có vào lưới hay không là may rủi — chính
          phần bảng trên đo. Mô hình đang ở {num(byKey.model?.spearman)}.
          {gap && (
            <> Biết trước ai được đá chính, đá bao lâu sẽ lấp{" "}
              <b className="text-foreground">{pct(gap.minutes_closed)}</b> khoảng cách tới
              trần; phần còn lại là đoán chất lượng cơ hội.</>
          )}{" "}
          Tính trên {sample.n} lượt cầu thủ-trận, {rangeLabel(sample.gameweeks)}.
        </p>

        <details className="rounded-md border" onToggle={(e) => setOpen((e.target as HTMLDetailsElement).open)}>
          <summary className="cursor-pointer select-none px-3 py-2 text-sm font-medium">
            Xem chi tiết kỹ thuật
          </summary>
          {open && <ModelDetails data={data} />}
        </details>
      </CardContent>
    </Card>
  );
}

const SERIES = [
  { key: "model_vs_actual", name: "Mô hình · chấm bằng điểm thật", color: "var(--s1)" },
  { key: "model_vs_oracle", name: "Mô hình · chấm bằng điểm đáng được", color: "var(--s2)" },
  { key: "oracle_vs_actual", name: "Siêu tiên tri · chấm bằng điểm thật", color: "var(--s3)" },
];

function ModelDetails({ data }: { data: any }) {
  const ladder: any[] = data.ladder ?? [];
  const sample = data.sample ?? {};
  const gap = data.gap;
  const ruler = data.ruler ?? {};
  const perGw: any[] = data.by_gameweek ?? [];

  return (
    <div className="space-y-6 border-t px-3 py-4">
      <div className="flex flex-wrap gap-4 text-xs text-muted-foreground">
        <span>Mùa: <b className="text-foreground">{data.season}</b></span>
        <span>Engine đã khoá: <b className="text-foreground">{(sample.model_versions ?? []).join(", ")}</b></span>
        {sample.gameweeks_failed?.length > 0 && (
          <Badge className="bg-caution/15 text-caution">
            thiếu số liệu vòng {sample.gameweeks_failed.join(", ")}
          </Badge>
        )}
        {sample.actual_mismatch > 0 && (
          <Badge className="bg-caution/15 text-caution">
            {sample.actual_mismatch} dòng điểm thật lệch trang Chất lượng mô hình
          </Badge>
        )}
      </div>

      {/* bậc thang */}
      <section className="space-y-2">
        <h3 className="text-sm font-semibold">Bậc thang: biết càng nhiều, xếp hạng càng đúng</h3>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b text-left text-xs text-muted-foreground">
                <th className="px-2 py-2 font-medium">Dự báo</th>
                <th className="w-[34%] px-2 py-2 font-medium">Spearman (gộp mọi vòng)</th>
                <th className="px-2 py-2 font-medium">TB từng vòng</th>
                <th className="px-2 py-2 font-medium">Top-10 đúng mỗi vòng</th>
                <th className="px-2 py-2 font-medium">Sai số TB (điểm)</th>
              </tr>
            </thead>
            <tbody>
              {ladder.map((x) => (
                <tr key={x.key} className="border-b align-top last:border-0">
                  <td className="px-2 py-2.5">
                    <div className="font-medium text-foreground">{x.label}</div>
                    <div className="mt-0.5 max-w-xs text-xs text-muted-foreground">{x.explain}</div>
                  </td>
                  <td className="px-2 py-2.5">
                    <ValueBar value={x.spearman} emphasis={x.key === "model"} n={x.n}
                              blank={x.blank_reason} />
                  </td>
                  <td className="px-2 py-2.5 tabular-nums">{num(x.spearman_gw_mean)}</td>
                  <td className="px-2 py-2.5 tabular-nums">{pct(x.top10_gw_mean)}</td>
                  <td className="px-2 py-2.5 tabular-nums">{num(x.mae, 2)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="text-xs text-muted-foreground">
          Sai số TB của siêu tiên tri không về 0 vì nó không biết cú sút có vào hay
          không, và không tính điểm thưởng.
        </p>
      </section>

      {/* khoảng hụt */}
      {gap && (
        <section className="space-y-2">
          <h3 className="text-sm font-semibold">Khoảng cách từ mô hình tới trần, lấp được bao nhiêu</h3>
          <div className="flex items-baseline justify-between text-xs text-muted-foreground">
            <span>Mô hình <b className="tabular-nums text-foreground">{num(gap.model)}</b></span>
            <span>Siêu tiên tri <b className="tabular-nums text-foreground">{num(gap.oracle)}</b></span>
          </div>
          <div className="flex h-7 w-full gap-[2px] overflow-hidden rounded" role="img"
               aria-label={`Phút thật lấp ${pct(gap.minutes_closed)} khoảng hụt, còn lại ${pct(gap.remaining)}`}>
            {gap.minutes_closed > 0 && (
              <div className="flex items-center justify-center bg-[var(--s1)] text-xs font-medium text-white"
                   style={{ width: `${gap.minutes_closed * 100}%` }}
                   title={`Biết trước phút thật: lấp ${pct(gap.minutes_closed)}`}>
                {gap.minutes_closed >= 0.12 ? pct(gap.minutes_closed) : ""}
              </div>
            )}
            <div className="flex flex-1 items-center justify-center bg-muted text-xs font-medium text-muted-foreground"
                 title={`Phần còn lại: ${pct(gap.remaining)}`}>
              {pct(gap.remaining)}
            </div>
          </div>
          <div className="flex flex-wrap gap-4 text-xs text-muted-foreground">
            <LegendDot color="var(--s1)" label={`Biết trước phút thật — ${pct(gap.minutes_closed)}`} />
            <LegendDot color="hsl(var(--muted))"
                       label={`Còn lại — ${pct(gap.remaining)}: chất lượng cơ hội, sạch lưới, thẻ/cứu thua/DefCon`} />
          </div>
        </section>
      )}

      {/* thước chấm */}
      <section className="space-y-3">
        <h3 className="text-sm font-semibold">Thước chấm ít nhiễu</h3>
        <p className="text-sm text-muted-foreground">
          Chấm mô hình bằng điểm đáng được thay vì điểm thật thì phần may rủi bị lọc
          bớt, nên con số ít nhảy giữa các vòng — một cải tiến nhỏ hiện ra sau ít vòng hơn.
        </p>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <Stat label="Mô hình · chấm bằng điểm thật" value={num(ruler.model_vs_actual)}
                sub={spread(ruler.sd_vs_actual)} />
          <Stat label="Mô hình · chấm bằng điểm đáng được" value={num(ruler.model_vs_oracle)}
                sub={spread(ruler.sd_vs_oracle)} />
          <Stat label="Form FPL · chấm bằng điểm thật" value={num(ruler.form_vs_actual)} />
          <Stat label="Form FPL · chấm bằng điểm đáng được" value={num(ruler.form_vs_oracle)} />
        </div>
        <div>
          <div className="mb-1 text-xs text-muted-foreground">Spearman từng vòng</div>
          <ResponsiveContainer width="100%" height={260}>
            <LineChart data={perGw} margin={{ top: 8, right: 16, left: -8, bottom: 0 }}>
              <CartesianGrid stroke="hsl(var(--border))" strokeOpacity={0.6} vertical={false} />
              <XAxis dataKey="gameweek" tickFormatter={(g) => `GW${g}`}
                     tick={{ fontSize: 12 }} stroke="hsl(var(--muted-foreground))" />
              <YAxis domain={[0, 1]} ticks={[0, 0.25, 0.5, 0.75, 1]}
                     tick={{ fontSize: 12 }} stroke="hsl(var(--muted-foreground))" />
              <Tooltip
                formatter={(v: any) => (typeof v === "number" ? v.toFixed(3) : "—")}
                labelFormatter={(g) => `Vòng ${g}`}
                contentStyle={{
                  background: "hsl(var(--card))", border: "1px solid hsl(var(--border))",
                  borderRadius: 8, fontSize: 12, color: "hsl(var(--card-foreground))",
                }}
              />
              <Legend wrapperStyle={{ fontSize: 12 }} />
              {SERIES.map((s) => (
                <Line key={s.key} type="monotone" dataKey={s.key} name={s.name}
                      stroke={s.color} strokeWidth={2} dot={{ r: 4, strokeWidth: 0, fill: s.color }}
                      activeDot={{ r: 6 }} connectNulls />
              ))}
            </LineChart>
          </ResponsiveContainer>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-xs">
            <thead>
              <tr className="border-b text-left text-muted-foreground">
                <th className="px-2 py-1.5 font-medium">Vòng</th>
                <th className="px-2 py-1.5 font-medium">Engine</th>
                <th className="px-2 py-1.5 font-medium">n</th>
                <th className="px-2 py-1.5 font-medium">Form</th>
                <th className="px-2 py-1.5 font-medium">Mô hình</th>
                <th className="px-2 py-1.5 font-medium">Mô hình + phút thật</th>
                <th className="px-2 py-1.5 font-medium">Siêu tiên tri</th>
                <th className="px-2 py-1.5 font-medium">Mô hình · đích đáng được</th>
              </tr>
            </thead>
            <tbody>
              {perGw.map((g) => (
                <tr key={g.gameweek} className="border-b tabular-nums last:border-0">
                  <td className="px-2 py-1.5">GW{g.gameweek}</td>
                  <td className="px-2 py-1.5 text-muted-foreground">{g.model_version}</td>
                  <td className="px-2 py-1.5">{g.n}</td>
                  <td className="px-2 py-1.5">{num(g.form_vs_actual)}</td>
                  <td className="px-2 py-1.5">{num(g.model_vs_actual)}</td>
                  <td className="px-2 py-1.5">{num(g.model_minutes_vs_actual)}</td>
                  <td className="px-2 py-1.5">{num(g.oracle_vs_actual)}</td>
                  <td className="px-2 py-1.5">{num(g.model_vs_oracle)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {/* định nghĩa */}
      <section className="space-y-1.5 text-sm text-muted-foreground">
        <h3 className="text-sm font-semibold text-foreground">Siêu tiên tri tính điểm thế nào</h3>
        {(data.oracle_definition ?? []).map((s: string, i: number) => <p key={`d${i}`}>• {s}</p>)}
        <div className="pt-2 font-medium text-foreground">Cần biết khi đọc</div>
        {(data.caveats ?? []).map((s: string, i: number) => <p key={`c${i}`}>• {s}</p>)}
      </section>
    </div>
  );
}

// ----------------------------------------------------------------- phụ trợ ----
function Field({ label, children, className }: {
  label: string; children: React.ReactNode; className?: string;
}) {
  return (
    <div className={`flex flex-col gap-1 ${className ?? ""}`}>
      <span className="text-xs text-muted-foreground">{label}</span>
      {children}
    </div>
  );
}

function Segmented({ options, value, onChange }: {
  options: { value: string; label: string }[]; value: string; onChange: (v: string) => void;
}) {
  return (
    <div className="inline-flex w-fit overflow-hidden rounded-md border" role="group">
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          aria-pressed={o.value === value}
          onClick={() => onChange(o.value)}
          className={`h-8 px-3 text-xs font-medium transition ${
            o.value === value ? "bg-primary text-primary-foreground" : "hover:bg-muted"
          }`}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

/** Thanh ngang 0..1 kèm số. Mô hình tô màu chính, các bậc khác màu trung tính. */
function ValueBar({ value, emphasis, n, blank }: {
  value: number | null; emphasis: boolean; n: number; blank?: string;
}) {
  if (value === null || value === undefined) {
    return <span className="text-xs text-muted-foreground">{blank || `chưa đủ dữ liệu (n = ${n})`}</span>;
  }
  const w = Math.max(0, Math.min(1, value)) * 100;
  return (
    <div className="flex items-center gap-2" title={`Spearman ${value.toFixed(3)} · n = ${n}`}>
      <div className="h-3 flex-1 rounded-r bg-muted/40">
        <div className={`h-3 rounded-r ${emphasis ? "bg-primary" : "bg-muted-foreground/50"}`}
             style={{ width: `${w}%` }} />
      </div>
      <span className="w-12 text-right font-semibold tabular-nums text-foreground">{value.toFixed(3)}</span>
    </div>
  );
}

function LegendDot({ color, label }: { color: string; label: string }) {
  return (
    <span className="flex items-center gap-1.5">
      <span className="inline-block h-2.5 w-2.5 shrink-0 rounded-sm" style={{ background: color }} />
      {label}
    </span>
  );
}

function signed(x: number) {
  if (Math.abs(x) < 0.05) return "0.0";
  return `${x > 0 ? "+" : "−"}${Math.abs(x).toFixed(1)}`;
}

/** Bỏ dấu để gõ "ruben" vẫn ra "Rúben". */
function fold(s: string) {
  return s.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
}

function num(x: number | null | undefined, digits = 3) {
  return x === null || x === undefined ? "—" : x.toFixed(digits);
}

function pct(x: number | null | undefined) {
  return x === null || x === undefined ? "—" : `${Math.round(x * 100)}%`;
}

/** Độ lệch chuẩn của Spearman giữa các vòng; cần ≥ 3 vòng mới có nghĩa. */
function spread(sd: number | null | undefined) {
  return sd === null || sd === undefined
    ? "dao động giữa các vòng: cần ≥ 3 vòng"
    : `dao động giữa các vòng ±${sd.toFixed(3)}`;
}

function rangeLabel(gws: number[] | undefined) {
  if (!gws || gws.length === 0) return "—";
  return gws.length === 1 ? `vòng ${gws[0]}` : `GW${gws[0]}–${gws[gws.length - 1]} (${gws.length} vòng)`;
}

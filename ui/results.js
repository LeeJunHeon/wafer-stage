/* results.js - 측정 결과 탭 3칸: 왼쪽(230px) 측정 기록 · 가운데(늘어남) 그래프 + 표 · 오른쪽(270px) 저장한 파일 · NAS · 측정 조건.
   기록은 디스크에서 읽는다(/api/results). 그래프는 자동 측정 탭과 같은 부품이고 한 번에 3개까지 넣는다.
   그래프에 넣은 샘플은 체크 목록과 표의 이름 앞에 그 선 색의 짧은 선을 붙인다. 반복 측정은 모든 회차를 같은 색으로 그리고, 표는 첫 회차로 계산한다. */
"use strict";

const rs = { list: [], rec: null, id: null, picks: [], pts: {} };

function buildResults() {
  rs.listEl = h("div", { class: "reclist fill" });
  rs.samples = h("div", { class: "picklist" });
  const left = h("div", { class: "panel fill", id: "rs-left" }, h("div", { class: "row" }, h("h3", { text: "측정 기록" }), h("span", { class: "sp" }), tk(btn("새로고침", loadResults, "sm"), "results.refresh")),
    rs.listEl, h("h4", { class: "h4", text: "샘플 (3개까지)" }), rs.samples);
  rs.graph = rtGraph();
  rs.tbody = h("tbody", {});
  rs.save = busyBtn("이미지 저장", saveResultPng);
  rs.saved = h("span", { class: "small nowrap grow" });
  rs.wmap = tk(btn("웨이퍼 지도", openWaferMap, "hidden"), "rs.wmap");             // 웨이퍼 측정 기록만
  const mid = h("div", { class: "panel fill", id: "rs-mid" },
    h("div", { class: "row" }, rs.gtitle = h("h3", { text: "온도별 저항" }), h("span", { class: "sp" }), rs.saved, rs.wmap, rs.save),
    h("div", { class: "fill gwrap" }, rs.graph.el),
    h("div", { class: "tscroll rtable" }, h("table", { class: "tb" }, rs.thead = h("thead", {}), rs.tbody)),
    rs.note = h("div", { class: "small" }));
  rs.files = h("div", { class: "grp" });
  rs.nas = h("div", { class: "grp" });
  rs.cond = h("div", { class: "grp" });
  const right = h("div", { class: "panel", id: "rs-right" }, h("h3", { text: "저장 파일" }), rs.files, h("h3", { text: "NAS 복사" }), rs.nas, h("h3", { text: "측정 조건" }), rs.cond);
  setKids($("#tab-results"), left, mid, h("div", { class: "colwrap fill" }, right));       // 오른쪽 칸은 내용 높이만큼, 넘치면 그 칸 안에서 스크롤
  renderRecord();
}

async function loadResults(keep) {
  const j = await getJson("/api/results");
  rs.list = Array.isArray(j) ? j : [];
  renderRecList();
  if (keep !== true && rs.id == null && rs.list.length) pickRecord(rs.list[0].id);
}
function renderRecList() {
  setKids(rs.listEl, ...(rs.list.length ? rs.list.map((r) => h("div", { class: "rec" + (r.id === rs.id ? " on" : ""), onclick: () => pickRecord(r.id) },
    fmtWhen(r.started) + " · 묶음 " + r.batch + " · " + r.n + "개")) : [h("div", { class: "small empty", text: "측정 기록 없음" })]));
}
async function pickRecord(id) {
  rs.id = id; rs.rec = null; rs.picks = []; rs.pts = {};
  renderRecList();
  const j = await getJson("/api/results/record?id=" + encodeURIComponent(id));
  if (!j || j.ok === false || rs.id !== id) { if (rs.id === id) { rs.rec = null; renderRecord(); toast("측정 기록 읽기 실패"); } return; }
  rs.rec = j;
  const have = j.samples.filter((s) => s.n > 0);
  rs.picks = have.slice(0, 1).map((s) => s.id);                 // 처음에는 첫 샘플 하나
  renderRecord();
  syncResultPoints();
}
function openResult(recId) {                                    // 자동 측정 탭 [결과 보기]: 방금 끝난 기록을 골라서 연다
  setTab("results");
  rs.id = null;
  loadResults(true).then(() => { if (recId && rs.list.some((r) => r.id === recId)) pickRecord(recId); else if (rs.list.length) pickRecord(rs.list[0].id); });
}
function togglePick(id) {
  const i = rs.picks.indexOf(id);
  if (i >= 0) rs.picks.splice(i, 1);
  else { rs.picks.push(id); if (rs.picks.length > 3) rs.picks.shift(); }     // 4번째를 고르면 가장 먼저 고른 것이 빠진다
  renderRecord(); syncResultPoints();
}
async function syncResultPoints() {
  const id = rs.id;
  for (const sid of rs.picks.slice()) {
    if (rs.pts[sid]) continue;
    const j = await getJson("/api/results/points?id=" + encodeURIComponent(id) + "&sample=" + sid);
    if (rs.id !== id) return;
    rs.pts[sid] = j && j.points ? j.points : [];
  }
  drawResultGraph();
}
const pickColor = (sid) => { const i = rs.picks.indexOf(sid); return i < 0 ? null : G_COLORS[i % 3]; };      // 그래프에 넣은 순서대로 색
function drawResultGraph() {
  const rec = rs.rec;
  if (!rec) { rs.graph.set([]); return; }
  rs.graph.set(rs.picks.map((sid) => { const s = rec.samples.find((x) => x.id === sid); return { name: s ? s.name : String(sid), points: rs.pts[sid] || [], color: pickColor(sid), main: false }; }),
    rec.mode === "hold" ? { x: "time" } : null);                 // 기록 모드(히트건 사용 끔): 저항–시간
}
function resultTitle() {                                          // 그림으로 저장할 때 그래프 위에 넣는 한 줄
  const rec = rs.rec, c = rec.cond || {};
  return [fmtDate(rec.started), "묶음 " + rec.batch, c.meter_volt != null ? Number(c.meter_volt).toFixed(2) + " V" : null, c.meter_four_wire == null ? null : c.meter_four_wire ? "4단자" : "2단자"].filter(Boolean).join(" · ");
}
const COND_ROWS = [["meter_volt", "측정 전압", "V"], ["meter_four_wire", "4단자", ""], ["meter_avg_count", "평균", "회"], ["meter_nplc", "NPLC", ""], ["meter_ilim_a", "전류 한도", "A"], ["meter_relimit", "범위 바꿀 때 한도 다시 걸기", ""],
  ["run_start_c", "시작 온도", "°C"], ["run_heater_off_c", "가열 끝 온도", "°C"], ["run_cool_end_c", "냉각 끝 온도", "°C"], ["run_repeat", "반복", "회"], ["run_read_mode", "읽기 방식", ""], ["run_interval_s", "측정 간격", "s"],
  ["run_heat_mode", "가열 방식", ""], ["run_rate_by", "속도 정하는 방법", ""], ["run_heat_time_s", "가열 시간", "s"], ["run_cool_time_s", "냉각 시간", "s"],
  ["run_point_step_c", "목표 점 간격", "°C"], ["run_heat_rate_c_min", "가열 속도", "°C/분"], ["run_cool_mode", "냉각 방식", ""],
  ["cool_rate_separate", "냉각 속도 따로", ""], ["run_cool_rate_c_min", "냉각 속도", "°C/분"],
  ["heater_lead_c", "목표선 기다림 폭", "°C"], ["run_fan_during_cool", "냉각 중 송풍", ""],
  ["run_cooler_mode", "쿨러", ""], ["run_cooler_during_heat", "가열 중 쿨러", ""], ["contact_mode", "접촉 방식", ""], ["contact_z_mm", "접촉 높이", "mm"],
  ["run_heater_use", "히트건 사용", ""], ["run_hold_s", "기록 시간", "s"], ["contact_check", "접촉 확인", ""], ["contact_max_ohm", "접촉 판정 상한", "Ω"], ["contact_min_ohm", "금속 판 판정 하한", "Ω"]];
const COOLER_NAMES = { zone: "샘플 아래 구역", all: "전체", none: "사용 안 함" };
const CONTACT_NAMES = { fixed: "고정 높이", search: "전기 탐색" };
const HEAT_NAMES = { ramp: "가열 속도 제어", full: "계속 가열" };
const COOL_NAMES = { ramp: "냉각 속도 제어", free: "자연 냉각" };
const RATE_BY_NAMES = { step: "점 간격", time: "걸리는 시간" };
const READ_MODE_NAMES = { seq: "순차", sync: "동시" };
/* 점 간격 칸: "0.15 · 0.16 °C" (가열 · 냉각 평균 몇 °C 마다 1점). 말풍선에 점 수까지 */
function spacingCell(sp) {
  const v = (x) => (x && x.dc != null ? x.dc.toFixed(2) : "—");
  const td = h("td", { class: "num", text: sp ? v(sp.heat) + " · " + v(sp.cool) + " °C" : "—" });
  if (sp) tip(td, { title: "점 간격", text: spacingText(sp).split(" / ").join("\n") });
  return td;
}
function renderRecord() {
  const rec = rs.rec;
  setOff(rs.save, !rec ? "기록 고르기 필요" : !rs.picks.length ? "샘플 고르기 필요" : "");
  rs.wmap.classList.toggle("hidden", !(rec && rec.wafer && rec.samples.some((x) => x.spot && x.spot.rel)));
  const hold = !!(rec && rec.mode === "hold");                   // 기록 모드: 그래프 저항–시간 · 표는 평균 · ± % · 1분당 변화 · 온도 · 끊긴 읽기
  rs.gtitle.textContent = hold ? "시간별 저항" : "온도별 저항";
  const hsig = hold ? "hold" : "rt";
  if (rs.hsig !== hsig) {
    rs.hsig = hsig;
    const th = (t, num) => h("th", { class: num ? "num" : null, text: t });
    setKids(rs.thead, h("tr", {}, ...(hold
      ? [th("샘플"), th("저항 평균", 1), th("흔들림", 1), th("1분당 변화", 1), th("최소 · 최대", 1), th("온도 평균", 1), th("점 · 끊긴 읽기", 1)]
      : [th("샘플"), th("시작 온도 저항", 1), th("최고 온도 저항", 1), th("저항비", 1), th("가열 전이 온도", 1), th("냉각 전이 온도", 1), th("차이", 1), th("점 간격 가열 · 냉각", 1)])));
  }
  rs.note.textContent = hold ? "히트건 사용 안 함 · 그 자리 온도에서 기록 시간 동안 저항 기록 · 흔들림 = 표준편차 ÷ 평균"
    : "전이 온도 = 저항이 가장 빨리 변하는 온도" + (rec && rec.samples.some((s) => s.cycles > 1) ? " · 반복 측정은 첫 회차 기준" : "");
  if (!rec) {
    setKids(rs.samples, small("기록 선택 시 표시"));
    setKids(rs.tbody); setKids(rs.files, small("—")); setKids(rs.nas, small("—")); setKids(rs.cond, small("—"));
    rs.graph.set([]); rs.saved.textContent = "";
    return;
  }
  setKids(rs.samples, ...rec.samples.map((s) => {
    const c = tk(h("input", { type: "checkbox", checked: rs.picks.includes(s.id), disabled: !s.n, onchange: () => togglePick(s.id) }), "rs.pick"), col = pickColor(s.id);
    if (!s.n) c._why = "기록된 점 없음";
    return h("label", { class: "chk" }, c, h("span", {}, col ? swatch(col) : null, s.name + (s.status !== "완료" ? " · " + s.status : "") + (s.cycles > 1 ? " · " + s.cycles + "회" : "")));
  }));
  const e2 = (v) => (v == null ? "—" : fmtOhm2(v)), t1 = (v) => (v == null ? "—" : v.toFixed(1) + " °C");
  setKids(rs.tbody, ...rec.samples.map((s) => {
    const a = s.sum || {}, col = pickColor(s.id);
    if (hold) {
      const hd = a.hold || {}, pc = (v, d) => (v == null ? "—" : d ? signedPct(v, d) : v.toFixed(1) + " %");      // 1분당 변화는 부호(0 이면 부호 없음)
      return h("tr", { class: rs.picks.includes(s.id) ? "sel" : "", onclick: () => { if (s.n) togglePick(s.id); } },
        h("td", {}, col ? swatch(col) : null, s.name + (s.status !== "완료" ? " · " + s.status + (s.reason ? " · " + s.reason : "") : "")),
        h("td", { class: "num", text: e2(hd.r_mean) }), h("td", { class: "num", text: pc(hd.r_sd_pct) }), h("td", { class: "num", text: pc(hd.drift_pct_min, 2) }),
        h("td", { class: "num", text: e2(hd.r_min) + " · " + e2(hd.r_max) }), h("td", { class: "num", text: t1(hd.t_mean) }),
        h("td", { class: "num", text: (hd.n == null ? "—" : hd.n) + " · " + ((hd.n_open || 0) + (hd.n_miss || 0)) }));
    }
    return h("tr", { class: rs.picks.includes(s.id) ? "sel" : "", onclick: () => { if (s.n) togglePick(s.id); } }, h("td", {}, col ? swatch(col) : null, s.name + (s.status !== "완료" ? " · " + s.status + (s.reason ? " · " + s.reason : "") : "")),
      h("td", { class: "num", text: e2(a.r_start) }), h("td", { class: "num", text: e2(a.r_peak) }), h("td", { class: "num", text: a.ratio == null ? "—" : a.ratio >= 100 ? Math.round(a.ratio).toLocaleString() : a.ratio.toFixed(1) }),
      h("td", { class: "num", text: t1(a.t_heat) }), h("td", { class: "num", text: t1(a.t_cool) }), h("td", { class: "num", text: t1(a.hyst) }), spacingCell(a.spacing));
  }));
  setKids(rs.files, h("div", { class: "small path", text: rec.folder }), h("div", { class: "flist" }, ...rec.files.map((f) => h("div", { text: f }))),
    h("div", { class: "row" }, tk(btn("폴더 열기", () => api("result_open_folder", { id: rec.id })), "rs.folder")));
  const nas = rec.nas;
  setKids(rs.nas, ...(!nas || !nas.dir ? [small("PC 에만 저장")] : [
    h("div", { class: "small path", text: nas.dir }),
    h("div", {}, h("i", { class: "dot " + (nas.ok ? "ok" : "warn") }), " ", nas.ok ? "완료" : "실패" + (nas.pending && nas.pending.length ? " · " + nas.pending.length + "개 남음" : "")),
    h("div", { class: "row" }, busyBtn("재복사", async () => { const r = await api("result_nas_copy", { id: rec.id }); if (r.ok) toast("NAS 복사 완료 · " + r.result.copied + "개"); pickRecordKeep(rec.id); }))]));
  const c = rec.cond || {};
  setKids(rs.cond, h("div", { class: "kv" }, ...COND_ROWS.filter(([k]) => c[k] != null).flatMap(([k, name, unit]) => {
    let v = c[k];
    if (typeof v === "boolean") v = v ? "켬" : "끔";
    else if (k === "run_cooler_mode") v = COOLER_NAMES[v] || v;
    else if (k === "contact_mode") v = CONTACT_NAMES[v] || v;
    else if (k === "run_heat_mode") v = HEAT_NAMES[v] || v;
    else if (k === "run_cool_mode") v = COOL_NAMES[v] || v;
    else if (k === "run_rate_by") v = RATE_BY_NAMES[v] || v;
    else if (k === "run_read_mode") v = READ_MODE_NAMES[v] || v;
    return [h("span", { class: "small", text: name }), h("span", { text: v + (unit ? " " + unit : "") })];
  })));
  drawResultGraph();
}
async function pickRecordKeep(id) {                             // 같은 기록을 다시 읽는다(고른 샘플은 그대로)
  const j = await getJson("/api/results/record?id=" + encodeURIComponent(id));
  if (j && j.ok !== false && rs.id === id) { rs.rec = j; renderRecord(); }
}
async function saveResultPng() {
  if (!rs.rec) return;
  const blob = await rs.graph.toPng(resultTitle());
  if (!blob) { toast("이미지 생성 실패"); return; }
  try {
    const r = await fetch("/api/results/png?id=" + encodeURIComponent(rs.rec.id), { method: "POST", headers: { "Content-Type": "image/png" }, body: blob });
    const j = await r.json();
    if (j.ok) { rs.saved.textContent = "저장 완료 · " + j.result.path; rs.saved.title = j.result.path; pickRecordKeep(rs.rec.id); } else toast(j.msg || "이미지 저장 실패");
  } catch (e) { toast("이미지 저장 실패"); }
}

/* ---- [웨이퍼 지도]: 측정 점마다 핀 사각형을 값으로 채운다(가열 전이 온도 · 냉각 전이 온도 · 시작 온도 저항 · 기록 평균 저항). 색은 옅음 → 진함 한 가지 ·
   값 없음 = 회색 테두리만. 색 막대 · 축 제목 · 눈금은 그림 밖 · 그림 안에는 글 없음 · 점에 마우스를 올리면 이름과 값.
   그림은 viewBox 그대로 창 크기에 맞춰 줄인다(app.css .wmap-svg - 1210 × 655 에서 아래가 잘렸다) · 기록 모드 기록(sum 에 hold 만)은 기록 평균 저항이 처음 값 ---- */
const WMAP_VALS = [["t_heat", "가열 전이 온도", "°C"], ["t_cool", "냉각 전이 온도", "°C"], ["r_start", "시작 온도 저항", "Ω"], ["r_hold", "기록 평균 저항", "Ω"]];
const WMAP_LOG = { r_start: true, r_hold: true };
function wmapRaw(x, key) {                                      // 점 하나의 값(없으면 null)
  const sm = x.sum || {};
  return key === "r_hold" ? (sm.hold || {}).r_mean : sm[key];
}
const WMAP_LO = [232, 240, 251], WMAP_HI = [11, 58, 117];
function wmapColor(f) { const c = WMAP_LO.map((a, i) => Math.round(a + (WMAP_HI[i] - a) * f)); return "rgb(" + c.join(",") + ")"; }
function openWaferMap() {
  const rec = rs.rec;
  if (!rec || !rec.wafer) return;
  const spots = rec.samples.filter((x) => x.spot && x.spot.rel);
  const holdOnly = spots.some((x) => x.sum && x.sum.hold) && !spots.some((x) => ["t_heat", "t_cool", "r_start"].some((k) => wmapRaw(x, k) != null));
  const st = { key: holdOnly ? "r_hold" : "t_heat" };
  const sel = tk(h("select", { onchange: () => { st.key = sel.value; draw(); } }, ...WMAP_VALS.map(([k, n]) => h("option", { value: k, text: n, selected: k === st.key }))), "rs.wmapVal");
  sel.value = st.key;
  const box = h("div", { class: "wmap" });
  const draw = () => {
    const [key, label, unit] = WMAP_VALS.find((v) => v[0] === st.key);
    const W = 560, H = 470, L = 64, T = 12, P = 400, CB = L + P + 28;           // 그림 400 × 400 · 왼쪽 눈금 · 축 제목 · 오른쪽 색 막대
    const d = Number(rec.wafer.d_mm) || 100, half = Math.ceil(d / 2 / 10) * 10 + 5, sc = P / (2 * half);
    const X = (x) => L + (x + half) * sc, Y = (y) => T + (half - y) * sc;      // 웨이퍼 기준 mm(+Y 안쪽 = 위)
    const logv = !!WMAP_LOG[key];
    const pts = spots;
    const val = (x) => { const v = wmapRaw(x, key); return v == null || !isFinite(v) || (logv && v <= 0) ? null : logv ? Math.log10(v) : v; };
    const vs = pts.map(val).filter((v) => v != null);
    let lo = vs.length ? Math.min(...vs) : 0, hi = vs.length ? Math.max(...vs) : 1;
    if (hi - lo < 1e-9) { lo -= 0.5; hi += 0.5; }
    const fmt = (v) => (logv ? fmtOhm2(Math.pow(10, v)) : v.toFixed(1) + " " + unit);
    const pin = rec.wafer.pin_mm || [10, 2], u0 = rec.wafer.long_rel || [1, 0], un = Math.hypot(u0[0], u0[1]) || 1;
    const u = [u0[0] / un, u0[1] / un], v = [-u[1], u[0]];
    const svg = svgEl("svg", { width: W, height: H, viewBox: "0 0 " + W + " " + H, class: "wmap-svg" });
    svg.append(svgEl("rect", { x: L, y: T, width: P, height: P, fill: "#FFFFFF", stroke: "#D0D4DA", "stroke-width": 1 }));
    svg.append(svgEl("circle", { cx: X(0), cy: Y(0), r: d / 2 * sc, fill: "none", stroke: "#8A9099", "stroke-width": 1 }));
    for (const x of pts) {
      const [cx, cy] = x.spot.rel, a = pin[0] / 2, b = pin[1] / 2, q = val(x);
      const pp = [[-a, -b], [a, -b], [a, b], [-a, b]].map(([s1, s2]) => X(cx + s1 * u[0] + s2 * v[0]) + "," + Y(cy + s1 * u[1] + s2 * v[1])).join(" ");
      const poly = svgEl("polygon", { points: pp, fill: q == null ? "none" : wmapColor((q - lo) / (hi - lo)), stroke: q == null ? "#8A9099" : "#1F2329", "stroke-width": q == null ? 1 : 0.5 });
      tip(poly, { title: x.name, text: label + " · " + (q == null ? "값 없음" + (x.status !== "완료" ? " · " + x.status : "") : fmt(q)) + "\n웨이퍼 X " + cx.toFixed(1) + " · Y " + cy.toFixed(1) + " mm" });
      svg.append(poly);
    }
    for (let t = -Math.floor(half / 25) * 25; t <= half; t += 25) {            // 눈금(그림 밖)
      svg.append(svgEl("text", { x: X(t), y: T + P + 14, "font-size": 11, "text-anchor": "middle", fill: "#5B6270", text: String(t) }));
      svg.append(svgEl("text", { x: L - 6, y: Y(t) + 4, "font-size": 11, "text-anchor": "end", fill: "#5B6270", text: String(t) }));
    }
    svg.append(svgEl("text", { x: L + P / 2, y: T + P + 32, "font-size": 12, "text-anchor": "middle", fill: "#1F2329", text: "웨이퍼 X(mm)" }));
    svg.append(svgEl("text", { x: 14, y: T + P / 2, "font-size": 12, "text-anchor": "middle", fill: "#1F2329", transform: "rotate(-90 14 " + (T + P / 2) + ")", text: "웨이퍼 Y(mm)" }));
    const N = 24, bh = P / N;                                                  // 색 막대: 위 = 큰 값
    for (let i = 0; i < N; i++) svg.append(svgEl("rect", { x: CB, y: T + i * bh, width: 14, height: bh + 0.5, fill: wmapColor(1 - (i + 0.5) / N) }));
    svg.append(svgEl("rect", { x: CB, y: T, width: 14, height: P, fill: "none", stroke: "#D0D4DA" }));
    if (vs.length) {
      svg.append(svgEl("text", { x: CB + 18, y: T + 10, "font-size": 11, fill: "#1F2329", text: fmt(hi) }));
      svg.append(svgEl("text", { x: CB + 18, y: T + P, "font-size": 11, fill: "#1F2329", text: fmt(lo) }));
    }
    svg.append(svgEl("text", { x: CB, y: T + P + 32, "font-size": 12, fill: "#1F2329", text: label }));
    const nv = vs.length;
    setKids(box, svg, h("div", { class: "small", text: "점 " + pts.length + "개 · 값 있음 " + nv + "개 · 회색 테두리 = 값 없음 · 웨이퍼 지름 " + d.toFixed(1) + " mm" }));
  };
  openDialog("웨이퍼 지도 · " + fmtDate(rec.started) + " · 묶음 " + rec.batch, h("div", { class: "col" }, h("div", { class: "row" }, small("값"), sel), box), [btn("닫기", closeDialog)]);
  draw();
}

TABS.results = { build: buildResults, render: () => {}, show: () => loadResults() };

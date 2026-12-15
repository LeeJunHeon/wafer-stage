/* VO₂ 자동 측정 프로그램 화면 - 빌드 없는 JS. 서버가 상태의 주인이고, 화면은 요청만 보낸다(바뀌는 것은 서버 상태가 와야 바뀐다).
   core.js: 도우미 · 서버 요청 · 비상정지(걸기 · 해제 확인) · 알림 · 말풍선 · 탭 · 상태줄 · 경보 띠 · 사진 칸 · 서버 연결. 탭 화면은 TABS 에 등록한다. */
"use strict";

const $ = (s, r = document) => r.querySelector(s);
function _fill(e, attrs, kids) {
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") e.setAttribute("class", v);
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v === true) e.setAttribute(k, "");
    else e.setAttribute(k, v);
  }
  e.append(..._kids(kids));
  return e;
}
/* 자식 목록: 배열은 펴고, null · undefined · false 는 그리지 않는다("null" 글자가 화면에 나오지 않게). */
function _kids(kids) { return kids.flat(Infinity).filter((c) => c != null && c !== false).map((c) => (c.nodeType ? c : document.createTextNode(String(c)))); }
function h(tag, attrs, ...kids) { return _fill(document.createElement(tag), attrs, kids); }
function svgEl(tag, attrs, ...kids) { return _fill(document.createElementNS("http://www.w3.org/2000/svg", tag), attrs, kids); }
/* 안의 내용을 통째로 바꾼다. replaceChildren 을 바로 쓰지 않는다(null 을 넘기면 "null" 글자가 된다). */
function setKids(el, ...kids) { el.replaceChildren(..._kids(kids)); return el; }
function btn(text, fn, cls) { return h("button", { class: "btn " + (cls || ""), type: "button", text, onclick: fn }); }
/* 조작 끄기 · 켜기 한 곳: why(까닭 글)가 있으면 끄고 그 글을 말풍선에(ui/tips.js "꺼짐 · 까닭") · 없으면 켬. 화면 아래 이유 글과 같은 글을 쓴다 */
function setOff(el, why) { el.disabled = !!why; el._why = why || ""; return el; }
function small(text) { return h("span", { class: "small", text }); }

let S = null;                       // 서버 상태
let tab = "prep";
let wsOpen = false, lastMsg = 0;
const TABS = {};                    // 이름 → {build(), render(), show()} (탭 파일이 등록한다)

/* ---------- 서버 요청 ---------- */
async function api(name, args, quiet) {
  try {
    const r = await fetch("/api/cmd/" + name, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(args || {}) });
    const j = await r.json();
    if (!j.ok && j.msg && !quiet) toast(j.msg);              // 거절 이유(서버가 준 한 문장)
    return j;
  } catch (e) {
    if (!quiet) toast("서버 전송 실패");
    return { ok: false, msg: "서버 전송 실패" };
  }
}
async function getJson(url) {
  try {
    const r = await fetch(url, { cache: "no-store" });
    if (!r.ok) return null;
    return await r.json();
  } catch (e) { return null; }
}
async function putSettings(patch) {
  try {
    const r = await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(patch) });
    const j = await r.json();
    if (!r.ok || j.ok === false) { toast(j.msg || "설정 저장 실패"); return false; }
    return true;
  } catch (e) { toast("설정 저장 실패"); return false; }
}

/* ---------- 비상정지 ----------
   거는 쪽: 버튼 pointerdown 즉시 · Esc 즉시(입력 칸 안이어도) · 확인 없음 · WS 응답을 기다리지 않는다. 정지 상태가 아닐 때 Esc 는 언제나 정지.
   푸는 쪽: 정지 중에는 같은 자리의 버튼이 [비상정지 중 · 해제] 가 된다. 그 버튼이나 Esc → 확인 창 "비상정지 해제?" →
            [해제] · Enter 로 해제, [취소] · Esc 로 창만 닫는다(정지 유지). 정지 직후 2초(S.estop_hold)는 해제를 받지 않는다(서버도 거절한다).
   키를 누르고 있어서 생기는 반복 입력(e.repeat)은 무시한다. */
let lastEstop = 0;
function estop() {
  const now = performance.now();
  if (now - lastEstop < 300) return;
  lastEstop = now;
  fetch("/api/estop", { method: "POST", keepalive: true }).catch(() => {});
}
/* "정지 중"은 서버 상태가 살아 있을 때만 믿는다. 상태를 못 받고 있으면(연결 끊김) Esc · 버튼은 해제를 묻지 않고 정지를 보낸다 */
const stateLive = () => wsOpen && (!lastMsg || Date.now() - lastMsg <= 4000);
const estopLocked = () => !!(S && S.estop_locked) && stateLive();
/* 확인 창: 비상정지 해제 하나에만 쓴다(다른 일에는 확인 창을 띄우지 않는다). 다른 창(#dlg) 위에 따로 뜬다 */
let confirmOk = null;                                         // 확인 창이 떠 있으면 [확인] 때 할 일(없으면 null)
function openConfirm(title, okText, fn) {
  let done = false;
  confirmOk = () => { if (done) return; done = true; closeConfirm(); fn(); };
  const ok = btn(okText, () => { if (confirmOk) confirmOk(); }, "on");
  setKids($("#confirm"), h("div", { class: "box" }, h("h3", { text: title }), h("div", { class: "foot" }, btn("취소", closeConfirm), ok)));
  $("#confirm").classList.remove("hidden");
  if (document.activeElement && document.activeElement.blur) document.activeElement.blur();      // 입력 칸에 남은 초점이 Enter 를 가져가지 않게
}
function closeConfirm() { confirmOk = null; $("#confirm").classList.add("hidden"); }
async function releaseEstop() {
  try {
    const r = await fetch("/api/estop/release", { method: "POST" });
    const j = await r.json();
    if (!j.ok && j.msg) toast(j.msg);                        // 예) 비상정지 직후 · 2초 뒤 해제 가능
  } catch (e) { toast("서버 전송 실패"); }
}
function askRelease() {
  if (!estopLocked() || S.estop_hold || confirmOk) return;   // 정지 직후 2초는 받지 않는다
  openConfirm("비상정지 해제?", "해제", releaseEstop);
}
$("#estop").addEventListener("pointerdown", (e) => { e.preventDefault(); if (estopLocked()) askRelease(); else estop(); });
$("#estop").addEventListener("keydown", (e) => { e.preventDefault(); });                 // Enter · Space 로 눌리지 않는다(Esc 가 비상정지)
document.addEventListener("keydown", (e) => {                                            // 입력 칸 안이어도(캡처 단계)
  if (e.key === "Escape") {
    e.preventDefault(); e.stopPropagation();
    if (e.repeat) return;
    if (!estopLocked()) { closeConfirm(); estop(); return; }                             // 정지 상태가 아니면 언제나 정지
    if (confirmOk) closeConfirm(); else askRelease();                                    // 정지 중: 확인 창을 닫거나(정지 유지) 해제를 묻는다
  } else if (e.key === "Enter" && confirmOk) {
    if ($("#confirm").contains(document.activeElement)) return;                          // 창 안의 버튼에 초점이 있으면 그 버튼이 눌린다
    e.preventDefault(); e.stopPropagation();
    if (!e.repeat) confirmOk();
  }
}, true);
/* 비상정지 버튼 · 위쪽 띠를 서버 상태(estop_locked · estop_hold)에 맞춘다 */
function renderEstop() {
  const b = $("#estop"), locked = !!S.estop_locked;
  if (b.dataset.locked !== String(locked)) {
    b.dataset.locked = String(locked);
    b.classList.toggle("locked", locked);
    setKids(b, ...(locked ? ["비상정지 중 · 해제"] : ["비상정지", h("small", { text: "Esc" })]));
  }
  /* 정지 직후 2초: 해제 버튼을 꺼 둔다(흐린 글 · 눌러도 askRelease 가 받지 않는다). disabled 속성은 쓰지 않는다 -
     비상정지 버튼이 눌리지 않는 상태로 남는 일이 없게(상태가 끊기면 이 버튼은 다시 정지를 보낸다) */
  b.classList.toggle("hold", locked && !!S.estop_hold);
  const a = S.alarms.find((x) => x.code === "estop");
  const band = $("#estop-band");
  if (a && band.textContent !== a.text) band.textContent = a.text;
  band.classList.toggle("hidden", !locked);
  if (!locked && confirmOk) closeConfirm();                  // 다른 길로 풀렸으면 확인 창을 닫는다
}

/* ---------- 알림(쌓이지 않는다) ---------- */
let toastT = null;
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.remove("hidden");
  clearTimeout(toastT);
  toastT = setTimeout(() => t.classList.add("hidden"), 3000);
}

/* ---------- 창: 제목 · 내용(넘치면 내용만 안에서 스크롤) · 아래에 항상 보이는 버튼 줄. 높이는 화면 높이 − 80px 를 넘지 않는다
   창이 떠 있어도 위 띠(비상정지 버튼)와 비상정지 띠는 창 위에 보이고 눌린다(메뉴만 잠긴다). Esc 는 언제나 비상정지.
   opts.cls = 창 상자에 붙일 class(큰 창) · opts.render = 서버 상태가 올 때마다 창 내용을 고치는 함수(창이 떠 있는 동안만) ---------- */
let dlgRender = null, dlgOnClose = null;
function openDialog(title, body, buttons, opts) {
  const o = opts || {};
  if (dlgOnClose) { const f = dlgOnClose; dlgOnClose = null; f(); }    // 앞 창이 다른 창에 밀려 닫힌다(기다리던 쪽에 알린다)
  dlgOnClose = o.onClose || null;
  setKids($("#dlg"), h("div", { class: "box " + (o.cls || "") }, h("h3", { text: title }), h("div", { class: "dlg-body" }, body), h("div", { class: "dlg-foot" }, buttons)));
  $("#dlg").classList.remove("hidden");
  $("#app").classList.add("dlg-open");
  dlgRender = o.render || null;
  if (dlgRender && S) dlgRender();
}
function closeDialog() {
  dlgRender = null;
  if (dlgOnClose) { const f = dlgOnClose; dlgOnClose = null; f(); }
  $("#dlg").classList.add("hidden"); $("#app").classList.remove("dlg-open");
}
/* ---------- 자동 이동 전 확인 창 · 종료 확인 창 ----------
   apiMove(name, args): 서버에 move_plan 을 묻고(내용은 서버가 지금 설정 · 상태의 숫자로 만든다) 계획이 있으면 [취소] [진행] 창 → [진행] 일 때만 명령.
   계획이 없으면(확인 필요 없음 · 설정 "자동 이동 전 확인" 끔) 바로 명령. Enter · Space 로는 [진행] 이 눌리지 않는다(눌러서만). Esc 는 언제나 비상정지. */
function noEnter(b) { b.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") e.preventDefault(); }); return b; }
function planBody(plan) {
  return h("div", { class: "plan" },
    plan.warn_top ? h("div", { class: "st-err plan-top", text: plan.warn_top }) : null,
    plan.purpose ? h("div", { text: plan.purpose }) : null,
    plan.samples ? h("div", { text: plan.samples }) : null,                                  // 측정: 잴 샘플 이름 · 저장 위치 · 이전 데이터 옮김
    plan.where ? h("div", { class: "small", text: "저장 · " + plan.where }) : null,
    plan.redo ? h("div", { class: "small", text: plan.redo }) : null,
    plan.photo ? h("div", { class: plan.photo_old ? "st-warn" : "small", text: plan.photo + (plan.photo_old && plan.photo !== "사진 없음" ? " · 1시간 넘음" : "") }) : null,   // 측정 시작 · 재개: 사진 시각(1시간 넘으면 주의 색)
    plan.changes ? h("div", { class: "small", text: plan.changes }) : null,                 // 이어서 잴 때: 바뀐 위치 · 접촉 조건
    plan.read_warn ? h("div", { class: "st-warn", text: plan.read_warn }) : null,
    h("ol", {}, ...(plan.steps || []).map((s) => h("li", { text: s }))),
    plan.note ? h("div", { class: "small", text: plan.note }) : null,
    plan.warn ? h("div", { class: "st-warn", text: plan.warn }) : null);
}
let planBusy = false;
async function apiMove(name, args) {
  if (planBusy) return { ok: false, msg: "확인 창 열림" };
  const p = await api("move_plan", { name, args: args || {} });
  if (!p.ok) return p;
  if (!p.result) return api(name, args);
  planBusy = true;
  return new Promise((resolve) => {
    let done = false;
    const finish = (go) => { if (done) return; done = true; planBusy = false; closeDialog(); resolve(go ? api(name, args) : { ok: false, cancelled: true }); };
    openDialog(p.result.title, planBody(p.result), [noEnter(btn("취소", () => finish(false))), noEnter(btn("진행", () => finish(true), "on"))],
      { onClose: () => finish(false) });
    if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
  });
}
/* 창 X(서버가 state.quit_ask 를 올린다): "프로그램 종료" + 닫을 때 하는 일. [종료] = app_quit · [취소] = 아무것도 바꾸지 않음 */
let quitSeen = null;
async function askQuit() {
  const p = await api("quit_plan", {}, true);
  if (!p.ok) return;
  openDialog(p.result.title, planBody(p.result),
    [noEnter(btn("취소", closeDialog)), noEnter(btn("종료", () => { closeDialog(); api("app_quit"); }, "on"))]);
  if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
}
function renderQuit() {
  const n = S.quit_ask || 0;
  if (quitSeen === null) { quitSeen = n; return; }                // 처음 받은 값(다시 이어진 화면)은 창을 띄우지 않는다
  if (n !== quitSeen) { quitSeen = n; askQuit(); }
}


/* ---------- 말풍선(공용) - 0.3초 뒤에 뜨고, 떠나면 닫힌다. 화면 밖으로 나가지 않는다. 브라우저 기본 title 은 쓰지 않는다(느리고 작다).
   tip(el, 내용) = 그 요소에 글을 붙인다(내용 = 글 · {title, text, hint} · 그것을 돌려주는 함수). 조작(버튼 · 체크 · 선택 · 숫자 칸)의 글은
   ui/tips.js 의 표 한 곳에서 찾는다(tipOf - 키 = tk(el, 키) 또는 버튼 글). 마우스 아래 요소를 문서 전체에서 한 번에 본다(요소마다 듣지 않는다 -
   다시 그려도 그대로) · 꺼진 조작은 pointer-events 가 없어(app.css) 그 위치 아래의 꺼진 조작을 직접 찾아 꺼진 까닭과 같이 띄운다. ---------- */
let tipT = null, tipFor = null, tipRaf = 0, tipEv = null;
/* 같은 조작인지(다시 그려 요소가 바뀌어도 - 상태 줄 · 측정 표 버튼은 상태가 올 때마다 새로 만든다) */
const tipSig = (el) => (el ? (el.dataset ? el.dataset.tipk || "" : "") + "|" + (el.tagName === "BUTTON" ? el.textContent.trim() : el.tagName) : "");
function hideTip() { clearTimeout(tipT); tipT = null; tipFor = null; $("#tip").classList.add("hidden"); }
function showTip(el) {
  const o = typeof tipOf === "function" ? tipOf(el) : null;
  if (!o || !(o.title || o.text)) return;
  const t = $("#tip");
  setKids(t, o.title ? h("b", { text: o.title }) : null, o.text || "", o.hint ? h("span", { class: "hint", text: o.hint }) : null);
  t.style.left = "0px"; t.style.top = "0px";
  t.classList.remove("hidden");
  const r = el.getBoundingClientRect(), w = t.offsetWidth, hh = t.offsetHeight;
  const vw = document.documentElement.clientWidth, vh = document.documentElement.clientHeight;
  const x = Math.max(8, Math.min(r.left, vw - w - 8));       // 오른쪽 · 왼쪽 끝을 넘지 않는다
  let y = r.bottom + 4;
  if (y + hh > vh - 8) y = Math.max(8, r.top - hh - 4);      // 아래에 자리가 없으면 위에
  t.style.left = Math.round(x) + "px"; t.style.top = Math.round(y) + "px";
}
function tip(el, content) { el._tip = content; el.classList.add("tipped"); return el; }
/* 마우스 아래의 말풍선 대상: ① 그 자리의 꺼진 조작(pointer-events 없음 - 이벤트는 감싼 요소가 받는다) ② 요소에서 위로 올라가며 글이 있는 것
   (label 은 안의 조작) */
function tipTarget(ev) {
  const t = ev.target;
  if (!t || !t.closest || t.closest("#tip")) return null;
  /* 꺼진 조작: 마우스 아래 요소의 자식만 보지 않고 화면 전체에서(감싸는 요소가 아닌 것이 이벤트를 받아도 - 겹친 칸 · 창) */
  for (const d of document.querySelectorAll("button:disabled, input:disabled, select:disabled")) {
    const r = d.getBoundingClientRect();
    if (r.width && ev.clientX >= r.left && ev.clientX <= r.right && ev.clientY >= r.top && ev.clientY <= r.bottom && hasTip(d)) return d;
  }
  for (let e = t; e && e !== document.body; e = e.parentElement) {
    if (e.tagName === "LABEL") { const c = e.querySelector("input, select"); if (c && hasTip(c)) return c; }
    if (hasTip(e)) return e;
  }
  return null;
}
document.addEventListener("mousemove", (ev) => {
  tipEv = ev;
  if (tipRaf) return;
  tipRaf = requestAnimationFrame(() => {
    tipRaf = 0;
    const el = tipEv ? tipTarget(tipEv) : null;
    if (el === tipFor) return;
    if (el && tipFor && !tipFor.isConnected && tipSig(el) === tipSig(tipFor)) { tipFor = el; return; }     // 다시 그려진 같은 조작 - 기다림 · 말풍선 그대로
    hideTip();
    if (!el) return;
    tipFor = el;
    tipT = setTimeout(tipFire, 300);
  });
}, true);
/* 0.3초 뒤: 그사이 다시 그려졌으면(마우스는 그대로) 그 자리의 같은 조작을 다시 찾아 띄운다 */
function tipFire() {
  let el = tipFor;
  if (el && !el.isConnected && tipEv) {
    const now = tipTarget(tipEv);
    el = now && tipSig(now) === tipSig(el) ? now : null;
    tipFor = el;
  }
  if (el && el.isConnected) showTip(el);
}
document.addEventListener("mouseout", (ev) => { if (!ev.relatedTarget) hideTip(); });     // 창 밖으로 나감
document.addEventListener("pointerdown", hideTip, true);
document.addEventListener("scroll", hideTip, true);

/* ---------- [찾아보기]: 이 컴퓨터의 폴더 선택 창을 띄우고 고른 경로를 입력 칸에 넣는다. 취소하면 그대로.
   창으로 실행했을 때만 쓸 수 있다(S.can_pick_folder) - 쓸 수 없으면 쓰는 쪽이 버튼을 숨긴다. ---------- */
function browseBtn(input, cls) {
  const b = btn("찾아보기", async () => {
    if (b.dataset.busy) return;
    b.dataset.busy = "1";
    try {
      const r = await api("pick_folder", { start: input.value });
      if (r.ok && r.result.path) { input.value = r.result.path; input.dispatchEvent(new Event("change")); }
    } finally { b.dataset.busy = ""; }
  }, cls);
  return b;
}

/* ---------- 탭 ---------- */
const TAB_NAMES = ["prep", "measure", "results", "manual"];
document.querySelectorAll("#tabs .tab").forEach((b) => b.addEventListener("click", () => setTab(b.dataset.tab)));
function setTab(t) {
  tab = t;
  document.querySelectorAll("#tabs .tab").forEach((b) => b.classList.toggle("on", b.dataset.tab === t));
  for (const p of TAB_NAMES) $("#tab-" + p).classList.toggle("hidden", p !== t);
  const m = TABS[t];
  if (m && m.show) m.show();
  if (S) renderTab();
}

/* ---------- 표시 도우미 ---------- */
const f1 = (v) => (v == null ? "—" : Number(v).toFixed(1));
const f2 = (v) => (v == null ? "—" : Number(v).toFixed(2));
const f3 = (v) => (v == null ? "—" : Number(v).toFixed(3));
function fmtOhm(v) {                                        // GΩ 까지(안 닿은 핀 586 MΩ ~ 6.2 GΩ · 서버 contact.ohm_text 와 같은 단위)
  if (v == null) return "—";
  const a = Math.abs(v);
  return a >= 1e9 ? (v / 1e9).toPrecision(4) + " GΩ" : a >= 1e6 ? (v / 1e6).toPrecision(4) + " MΩ" : a >= 1e3 ? (v / 1e3).toPrecision(4) + " kΩ" : v.toPrecision(4) + " Ω";
}
function fmtOhm2(v) {                                       // 짧게(표 · 한 줄 안내용)
  if (v == null) return "—";
  const a = Math.abs(v);
  return a >= 1e9 ? (v / 1e9).toPrecision(3) + " GΩ" : a >= 1e6 ? (v / 1e6).toPrecision(3) + " MΩ" : a >= 1e3 ? (v / 1e3).toPrecision(3) + " kΩ" : v.toPrecision(3) + " Ω";
}
function fmtDur(sec) {
  if (sec == null) return "—";
  const s = Math.max(0, Math.round(sec));
  return s >= 60 ? Math.floor(s / 60) + "분" + (s % 60 ? " " + (s % 60) + "초" : "") : s + "초";
}
function fmtWhen(epoch) {                                   // 11-11 13:20
  if (!epoch) return "";
  const d = new Date(epoch * 1000), p = (n) => String(n).padStart(2, "0");
  return p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " + p(d.getHours()) + ":" + p(d.getMinutes());
}
function fmtClock(epoch) {                                  // 13:47
  if (!epoch) return "";
  const d = new Date(epoch * 1000), p = (n) => String(n).padStart(2, "0");
  return p(d.getHours()) + ":" + p(d.getMinutes());
}
function fmtDate(epoch) {                                   // 2026-11-12 09:50
  if (!epoch) return "";
  const d = new Date(epoch * 1000), p = (n) => String(n).padStart(2, "0");
  return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " + p(d.getHours()) + ":" + p(d.getMinutes());
}
/* 그래프 선과 같은 색의 짧은 선(12px) - 이름 앞에 붙여 어느 선인지 알려 준다 */
/* 가열 · 냉각 결과 한 줄(서버 analysis.curve_stats): 점 수 · 속도 · 점 간격 흔들림 · 역전 · 목표선 차이 */
function curveText(cv, k) {
  const x = cv && cv[k];
  if (!x || !x.n) return "";
  return (k === "heat" ? "가열" : "냉각") + " " + x.n + "점 · " + (x.rate_c_min == null ? "—" : x.rate_c_min.toFixed(1)) + " °C/분 · 간격 ±" +
    (x.step_sd == null ? "—" : x.step_sd.toFixed(3)) + " · 역전 " + x.rev_n + "회" + (x.sp_err_mean == null ? "" : " · 목표선 차이 " + x.sp_err_mean.toFixed(2) + " °C") +
    rippleText(x);
}
/* 흔들림 꼬리(서버 analysis.ripple → curve_stats rip_*): " · 흔들림 ±1.23 °C(주기 23.4 s)" · 값이 없으면 "" */
function rippleText(x) {
  if (!x || x.rip_sd == null) return "";
  return " · 흔들림 ±" + x.rip_sd.toFixed(2) + " °C" + (x.rip_period_s == null ? "" : "(주기 " + x.rip_period_s.toFixed(1) + " s)");
}
/* 점 간격 한 줄: {heat:{n, dc}, cool:{n, dc}} → "가열 점 120개 · 평균 0.15 °C 마다 1점 · 냉각 …" (서버 analysis.spacing 이 계산한 값) */
function spacingText(sp, which) {
  if (!sp) return "";
  const one = (k, name) => { const x = sp[k]; return x && x.n ? name + " 점 " + x.n + "개 · 평균 " + (x.dc == null ? "—" : x.dc.toFixed(2)) + " °C 마다 1점" : ""; };
  return (which ? [one(which, which === "heat" ? "가열" : "냉각")] : [one("heat", "가열"), one("cool", "냉각")]).filter(Boolean).join(" / ");
}
/* 가열 · 냉각 속도(°C/분 - 서버 config.heat_rate_c_min · cool_rate_c_min 과 같은 식). iv = 읽기 간격 키.
   속도 정하는 방법 점 간격 = 목표 점 간격 ÷ 읽기 간격 × 60 · 걸리는 시간 = 온도 차 ÷ 가열 · 냉각 시간 × 60(냉각 속도 따로는 안 씀) */
function byTime(c) { return c.run_rate_by === "time"; }
/* 한 점의 주기(s - 서버 config.period_s 와 같은 식): 측정 간격이고 읽기 방식 동시면 max(저항 읽기 예상, 온도 횟수 × 온도 읽기 시간) · 그 밖에는 c[iv]
   저항 읽기 예상 = 평균 횟수 × NPLC ÷ 전원 주파수 × 변환 배수 + 통신 여유 · 온도 횟수 = 저항 읽기 예상 ÷ 온도 읽기 시간(1~5) */
function period(c, iv) {
  iv = iv || "run_interval_s";
  if (iv !== "run_interval_s" || c.run_read_mode !== "sync") return Number(c[iv]);
  const r = Math.max(1, Math.floor(Number(c.meter_avg_count))) * Number(c.meter_nplc) / Number(c.line_hz) * Number(c.meter_conv_factor) + Number(c.read_overhead_s);
  const td = Number(c.temp_read_s), n = Math.max(1, Math.min(5, Math.floor(r / Math.max(1e-6, td))));
  return Math.max(r, n * td);
}
function heatRate(c, iv) {
  if (byTime(c)) return (Number(c.run_heater_off_c) - Number(c.run_start_c)) / Math.max(1e-6, Number(c.run_heat_time_s)) * 60;
  return Number(c.run_point_step_c) / Math.max(1e-6, period(c, iv)) * 60;
}
function coolRate(c, iv) {
  if (byTime(c)) return (Number(c.run_heater_off_c) - Number(c.run_cool_end_c)) / Math.max(1e-6, Number(c.run_cool_time_s)) * 60;
  return c.cool_rate_separate ? Number(c.run_cool_rate_c_min) : heatRate(c, iv);
}
/* 보여 줄 목표 점 간격(°C - 서버 config.point_step_c): 점 간격이면 그대로 · 걸리는 시간이면 가열 속도 × 읽기 간격 ÷ 60 */
function pointStep(c, iv) { return byTime(c) ? heatRate(c, iv) * period(c, iv) / 60 : Number(c.run_point_step_c); }
/* 예상 한 줄(측정 조건 창 · 온도 시험 창): 점 수(가열 · 냉각) · 속도 · 시간. times = 샘플 수 × 반복(자동 측정) · iv = 읽기 간격 키 */
/* 부호 붙은 % 글: 반올림해서 0 이면 부호 없이 "0.00 %"(음수 0 "-0.00" 을 내지 않는다) */
function signedPct(v, d) {
  if (v == null || !isFinite(v)) return "—";
  const s = Number(v).toFixed(d);
  return Number(s) === 0 ? (0).toFixed(d) + " %" : (v > 0 ? "+" : "") + s + " %";
}
/* 기록 모드(히트건 사용 끔) 요약 한 줄: "912 kΩ ± 0.8 % · 1분당 +0.12 % · 66점" (서버 analysis.hold_summary) */
function holdText(hd, brief) {
  if (!hd || !hd.n) return "";
  const t = fmtOhm2(hd.r_mean) + (hd.r_sd_pct != null ? " ± " + hd.r_sd_pct.toFixed(1) + " %" : "");
  if (brief) return t;
  return t + (hd.drift_pct_min != null ? " · 1분당 " + signedPct(hd.drift_pct_min, 2) : "") + " · " + hd.n + "점"
    + (hd.n_open ? " · 접촉 불량 " + hd.n_open + "점" : "") + (hd.n_miss ? " · 못 쓴 읽기 " + hd.n_miss : "");
}
function expectText(c, times, iv) {
  iv = iv || "run_interval_s";
  if (iv === "run_interval_s" && c.run_heater_use === false) {     // 기록 모드: 샘플마다 기록 시간 · 점 수 · 이동 포함(샘플마다 이동 · 접촉 약 30 s 로 본다)
    const n = Math.max(1, times || 1), hs = Number(c.run_hold_s), dt = period(c, iv);
    if (!(hs > 0) || !(dt > 0)) return "예상 시간 · 값 확인 필요";
    return "샘플 " + n + "개 × 기록 " + hs + " s · 점 약 " + Math.round(hs / dt + 1) + "개씩 · 이동 포함 약 " + fmtDur(n * (hs + 30));
  }
  const hr = heatRate(c, iv), cr = coolRate(c, iv), dt = period(c, iv);
  const hs = Math.max(0, c.run_heater_off_c - c.run_start_c), cs = Math.max(0, c.run_heater_off_c - c.run_cool_end_c);
  const heat = c.run_heat_mode === "ramp" ? (byTime(c) ? Number(c.run_heat_time_s) : hs / hr * 60) + Number(c.run_heat_hold_s || 0) : null;   // 서버 config.heat_time_s
  const cool = c.run_cool_mode === "ramp" ? (byTime(c) ? Number(c.run_cool_time_s) : cs / cr * 60) : null;                                     // 서버 config.cool_time_s
  if (![heat, cool, hr, cr].every((v) => v == null || isFinite(v))) return "예상 시간 · 값 확인 필요";
  const one = heat != null && cool != null ? heat + cool : null;
  const pts = (span, rate) => Math.round(span / (rate * dt / 60));
  let t = "예상 · 가열 " + (heat == null ? "계속 가열 —" : pts(hs, hr) + "점 " + fmtDur(heat) + " (" + hr.toFixed(1) + " °C/분)") +
    " · 냉각 " + (cool == null ? "자연 냉각 —" : pts(cs, cr) + "점 " + fmtDur(cool) + " (" + cr.toFixed(1) + " °C/분)");
  if (times && times > 1 && one != null) t += " · 전체 " + times + "회 " + fmtDur(one * times);
  else if (one != null) t += " · 합 " + fmtDur(one);
  return t;
}
function swatch(color, width) { return h("i", { class: "swatch", style: "border-top-color:" + color + ";border-top-width:" + (width || 2) + "px" }); }
/* 3×3 호모그래피로 점 하나를 옮긴다(스테이지 X · Y → 판 mm 등). 못 옮기면 null */
function applyH(H, x, y) {
  if (!H) return null;
  const w = H[2][0] * x + H[2][1] * y + H[2][2];
  if (!isFinite(w) || Math.abs(w) < 1e-12) return null;
  return [(H[0][0] * x + H[0][1] * y + H[0][2]) / w, (H[1][0] * x + H[1][1] * y + H[1][2]) / w];
}
/* 스테이지 X · Y → 화면 판 mm: 바탕 자리 q 를 q = xy − c(q) 로 되풀이(c = 보정 점 보정량의 거리 가중 평균 - 서버 geometry.warp_shift 와 같은 식) →
   coords.to_view(바탕 자리 → 화면 판 mm). warp 가 없거나 비면 그대로 to_view. 변환이 없으면 null */
function warpShift(q, w) {
  let sx = 0, sy = 0, sw = 0;
  for (let i = 0; i < w.pts.length; i++) {
    const d = Math.max(Math.hypot(q[0] - w.pts[i][0], q[1] - w.pts[i][1]), 1e-6), k = 1 / Math.pow(d, w.pow);
    sx += k * w.res[i][0]; sy += k * w.res[i][1]; sw += k;
  }
  return sw > 0 ? [sx / sw, sy / sw] : [0, 0];
}
function stageToView(x, y) {
  const co = (S && S.prep && S.prep.coords) || {}, w = co.warp;
  let q = [x, y];
  if (w && w.pts && w.pts.length) {
    for (let i = 0; i < (w.iters || 12); i++) { const c = warpShift(q, w); q = [x - c[0], y - c[1]]; }
  }
  return applyH(co.to_view, q[0], q[1]);
}
const DOT = { "연결": "ok", "연결 중": "warn", "오류": "err", "끊김": "off" };
const dotOf = (d) => DOT[d.state] || "off";
/* TEC 출력 한 마디 "꺼짐 / 가열 30.0 % / 냉각 15.0 % / 켜짐 0 V"(state.heater.tec) - 상태줄 · 온도 시험 진행 줄 */
function tecText(ht) {
  const t = (ht && ht.tec) || {}, p = Number(t.pct || 0);
  return !t.output ? "꺼짐" : p > 0 ? "가열 " + p.toFixed(1) + " %" : p < 0 ? "냉각 " + (-p).toFixed(1) + " %" : "켜짐 0 V";
}
const devOk = (k) => S && S.devices[k].state === "연결";
const running = () => !!(S && S.run && S.run.active);
const touring = () => !!(S && S.tour && S.tour.active);            // 자동 순회 중(수동 제어 탭) - 서버가 손으로 하는 이동 · 릴레이 · 측정 · 설정을 막는다

/* ====================================================================
   아래 상태줄(장비 상태는 여기 한 곳) · 경보 띠
   ==================================================================== */
function renderStatus() {
  const s = S, c = s.cfg || {};
  const dev = (k, label) => h("span", { class: "item", "data-tipk": "st." + k }, h("i", { class: "dot " + dotOf(s.devices[k]) }), label);
  const mv = s.move;
  const pos = s.pos;
  let posEl;
  if (mv) {
    const t = mv.target || {};
    const pend = mv.pending ? " · 다음 " + mv.pending.axis.toUpperCase() + " " + (mv.pending.mm > 0 ? "+" : "") + mv.pending.mm + " mm" : "";
    posEl = h("span", { class: "item st-warn", "data-tipk": "st.pos" }, "이동 중 → X " + f2(t.x) + " Y " + f2(t.y) + " Z " + f2(t.z) + pend);
  } else {
    posEl = h("span", { class: "item", "data-tipk": "st.pos" }, "핀 X " + f2(pos.x) + " Y " + f2(pos.y) + " Z " + f2(pos.z) + " mm");
  }
  /* 히트건: 꺼짐 / 송풍(바람만 · 열선 끈 뒤 식히는 중) / 가열(열선 켜짐). 쿨러: 켜진 쿨러 릴레이 번호 */
  const ht = s.heater || {}, unknown = s.relays.every((r) => r == null);
  const heaterTxt = unknown ? "—" : ht.element ? "가열" : ht.fan ? "송풍" : "꺼짐";
  const heaterOn = !!(ht.element || ht.fan);
  const cool = (c.cooler_relays || []).filter((n) => s.relays[n - 1]);
  const port = s.devices.stage.target ? "(" + s.devices.stage.target + ")" : "";
  const tec = c.heat_source === "tec";
  /* 가열 장치 TEC: 장비 점 하나(전원 장치 + LINX 면 극성 보드 - 나쁜 쪽) · 가열 장치 칸 "TEC 꺼짐 / 가열 n % / 냉각 n %" · 차단 = TEC 차단 온도 */
  let heatEl, tecDev = null, maxC = c.heater_max_c != null ? c.heater_max_c : 110;
  if (tec) {
    const t = ht.tec || {}, rank = { err: 3, warn: 2, off: 1, ok: 0 };
    const keys = c.tec_polarity_mode === "linx" ? ["psu", "tecpol"] : ["psu"];
    const dot = keys.map((k) => dotOf(s.devices[k])).sort((a, b) => rank[b] - rank[a])[0];
    tecDev = h("span", { class: "item", "data-tipk": "st.tec" }, h("i", { class: "dot " + dot }), "TEC");
    heatEl = h("span", { class: "item " + (t.output ? "st-warn" : ""), "data-tipk": "st.heater" },
      "TEC " + tecText(ht));
    maxC = c.tec_max_c != null ? c.tec_max_c : 100;
  } else {
    heatEl = h("span", { class: "item " + (heaterOn ? "st-warn" : ""), "data-tipk": "st.heater" }, "히트건 " + heaterTxt);
  }
  setKids($("#status"), 
    dev("stage", "스테이지" + port), dev("k2110", "온도계"), dev("k2450", "저항계"), dev("camera", "카메라"), tecDev,
    posEl,
    heatEl,
    h("span", { class: "item", "data-tipk": "st.cooler" }, "쿨러 " + (unknown ? "—" : cool.length ? "켜짐 " + cool.join("·") : "꺼짐")),
    h("span", { class: "safety", "data-tipk": "st.safety" }, "차단 " + maxC + " °C · 통신 감시 " + ((c.watchdog_ms || 2000) / 1000) + "초"));
}
let alarmSig = "";
function renderAlarms() {
  const list = S.alarms.filter((a) => a.code !== "estop");   // 비상정지는 위쪽 띠와 버튼이 알린다(같은 상태를 두 곳에 보여 주지 않는다). 해제도 위 버튼 하나로
  const sig = JSON.stringify(list.map((a) => [a.code, a.text, a.level]));
  if (sig === alarmSig) return;
  alarmSig = sig;
  setKids($("#alarms"), ...list.map((a) => h("div", { class: "alarm " + a.level }, h("span", { class: "grow", text: a.text }),
    a.dismiss ? tk(btn("지우기", () => api("alarm_clear", { code: a.code }), "sm"), "alarm.clear") : null)));
}

/* ====================================================================
   사진 칸: 비율(ar = 가로 ÷ 세로)을 지켜 칸 안에 맞춘다. 위 · 왼쪽부터 채우고 남는 자리는 패널 바탕색(opts.center 면 칸 가운데).
   사진이 들어갈 크기 그대로 상자(1px 테두리 · 옅은 바탕)를 항상 그린다: 사진이 없으면 안내 글을 상자 가운데에, 있으면 사진을 그 안에.
   svg 덧그림은 사진과 같은 크기(좌표는 쓰는 쪽이 viewBox 로 정한다). toFrac(ev) = 사진 안 위치(0~1).
   ==================================================================== */
/* 사진 칸 둘레(사진 밖 띠)의 방향 글(문 기준 - 위 안쪽 · 아래 문 · 왼쪽 · 오른쪽). 글은 서버가 준다(state.prep.view.dirs) */
const DIR_PAD = 16, DIR_BOXES = [];
/* 화면 방향이 바뀌면 그림을 다시 받게 하는 꼬리표(서버가 회전한 그림 - 주소가 같으면 브라우저가 다시 받지 않는다) */
function vq() { const c = (S && S.cfg) || {}; return "&r=" + (c.view_rot || 0) + (c.view_flip ? "f" : ""); }
/* 스테이션 켠 뒤 100 % 유지 중이면 한 줄(아니면 "") - 수동 제어 · 온도 시험 · 자동 측정이 같이 쓴다 */
function bootText(ht) {
  return ht && ht.boot_left > 0 ? "스테이션 켜는 중 · " + Math.ceil(ht.boot_left) + "초 뒤 출력 적용" : "";
}
/* 전원 맞춤 한 줄(펌웨어 V18 heater.sync - 온도 시험 창 · 수동 제어 히트건 칸): {text, warn} · 모르면 null · 돌리기가 있으면 끝에 " · 돌리기 382 ‰" */
const SYNC_NAMES = { 0: "없음", 1: "영점 모듈", 2: "전선" };
function syncText(ht) {
  const z = ht && ht.sync;
  if (!z || z.src == null) return null;
  const name = SYNC_NAMES[z.src] || "기준 모름";
  if (z.src === 0) return { text: "전원 맞춤 · 없음" + (z.trim ? " · 보정 " + z.trim + " ppm" : "") + (z.rot ? " · 돌리기 " + z.rot + " ‰" : ""), warn: false };
  if (z.lock) return { text: "전원 맞춤 · " + name + " · 잠김 · " + (z.hz == null ? "—" : Number(z.hz).toFixed(2) + " Hz") + " · 위상 " + (z.off == null ? "—" : z.off + " ‰"), warn: false };
  return { text: "전원 맞춤 · " + name + " · 신호 없음" + (z.src === 2 && z.amp != null ? "(세기 " + z.amp + ")" : ""), warn: true };
}
function setSyncLine(el, ht) {
  const s = syncText(ht);
  el.textContent = s ? s.text : "";
  el.className = (el.dataset.cls || "small") + (s && s.warn ? " st-warn" : "");
}
function renderDirs() {
  const d = (S && S.prep && S.prep.view && S.prep.view.dirs) || null;
  for (const pb of DIR_BOXES) for (const k of ["top", "bottom", "left", "right"]) { const t = d ? d[k] : ""; if (pb.dirs[k].textContent !== t) pb.dirs[k].textContent = t; }
}
function photoBox(opts) {
  opts = opts || {};
  const img = h("img", { alt: "", draggable: "false", class: "hidden" });
  const svg = svgEl("svg", { preserveAspectRatio: "none", class: "hidden" });
  const note = h("div", { class: "photo-note", text: opts.note || "" });
  const inner = h("div", { class: "photo-in" }, img, svg, note);      // 상자: 사진이 없어도 사진 크기 그대로 보인다
  const box = h("div", { class: "photo-box " + (opts.cls || "") }, inner);
  const pb = { box, inner, img, svg, note, ar: opts.ar || 1, w: 0, h: 0, url: "" };
  const pad = opts.dirs ? DIR_PAD : 0;                     // 방향 글 띠(사진 밖)
  if (opts.dirs) {
    pb.dirs = {};
    for (const k of ["top", "bottom", "left", "right"]) { pb.dirs[k] = h("div", { class: "pdir " + k }); box.append(pb.dirs[k]); }
    box.classList.add("with-dirs");
    DIR_BOXES.push(pb);
  }
  pb.fit = () => {
    /* 칸의 실제 크기(소수)를 내림해서 쓴다. clientHeight 는 반올림이라 실제보다 클 수 있고, 그러면 상자의 아래 테두리 한 줄이 칸 밖으로 나가 잘린다.
       상자 크기(w × hh)는 테두리를 포함한다(box-sizing: border-box). 방향 글이 있으면 둘레 DIR_PAD 를 비운다. */
    const rc = box.getBoundingClientRect(), cw = Math.floor(rc.width) - 2 * pad, ch = Math.floor(rc.height) - 2 * pad;
    if (cw <= 0 || ch <= 0) return;
    const w = Math.floor(Math.min(cw, ch * pb.ar)), hh = Math.floor(w / pb.ar);
    if (opts.center) { inner.style.left = pad + Math.floor((cw - w) / 2) + "px"; inner.style.top = pad + Math.floor((ch - hh) / 2) + "px"; }
    else if (pad) { inner.style.left = pad + "px"; inner.style.top = pad + "px"; }
    if (pb.dirs) {                                         // 글은 사진 가장자리 바깥 띠의 가운데
      const L = parseFloat(inner.style.left) || 0, T = parseFloat(inner.style.top) || 0;
      Object.assign(pb.dirs.top.style, { left: L + "px", width: w + "px", top: (T - pad) + "px" });
      Object.assign(pb.dirs.bottom.style, { left: L + "px", width: w + "px", top: (T + hh) + "px" });
      Object.assign(pb.dirs.left.style, { top: T + "px", height: hh + "px", left: (L - pad) + "px" });
      Object.assign(pb.dirs.right.style, { top: T + "px", height: hh + "px", left: (L + w) + "px" });
    }
    if (w === pb.w && hh === pb.h) return;
    pb.w = w; pb.h = hh;
    inner.style.width = w + "px"; inner.style.height = hh + "px";
    if (opts.onfit) opts.onfit(pb);
  };
  new ResizeObserver(pb.fit).observe(box);
  pb.setAr = (ar) => { if (ar > 0 && Math.abs(ar - pb.ar) > 1e-6) { pb.ar = ar; pb.w = 0; if (pb.relayout) pb.relayout(); pb.fit(); } };
  pb.show = (url) => {                                     // url 이 없으면 빈 상자 + 가운데 안내 글
    if (url && url.startsWith("/api/img/")) url += vq();   // 서버가 화면 방향으로 돌린 그림
    const has = !!url;
    if (has && url !== pb.url) img.src = url;
    pb.url = has ? url : "";
    img.classList.toggle("hidden", !has); svg.classList.toggle("hidden", !has); note.classList.toggle("hidden", has);
    pb.fit();
  };
  pb.setNote = (t) => { note.textContent = t; };
  pb.toFrac = (ev) => {                                    // 테두리 안쪽(사진이 그려진 영역) 기준
    const r = inner.getBoundingClientRect(), bw = inner.clientLeft, bh = inner.clientTop;
    return [(ev.clientX - r.left - bw) / Math.max(1, inner.clientWidth), (ev.clientY - r.top - bh) / Math.max(1, inner.clientHeight)];
  };
  return pb;
}

/* 사진 + 조작 칸(400px): 조작 칸을 사진 바로 오른쪽(16px)에 붙인다. 사진 칸의 폭을 "사진이 실제로 차지하는 폭"으로 정해
   큰 창에서도 조작 칸이 사진에서 멀어지지 않는다(남는 자리는 조작 칸 오른쪽). 조작 칸이 넘치면 그 칸 안에서만 스크롤한다. */
const CTL_W = 400, SPLIT_GAP = 16, PHOTO_MIN_W = 440;
function photoSplit(pb, ctl) {
  ctl.classList.add("ctl");
  const el = h("div", { class: "split fill" }, pb.box, ctl);
  pb.relayout = () => {
    const w = el.clientWidth, hh = el.clientHeight;
    if (!w || !hh) return;
    const pw = Math.max(Math.min(PHOTO_MIN_W, w - SPLIT_GAP - CTL_W), Math.floor(Math.min(w - SPLIT_GAP - CTL_W, hh * pb.ar)));
    if (pb.box.style.width !== pw + "px") pb.box.style.width = pw + "px";
  };
  new ResizeObserver(pb.relayout).observe(el);
  return el;
}

/* ====================================================================
   서버 연결 · 그리기
   ==================================================================== */
function renderTab() {
  const m = TABS[tab];
  if (!m || !m.render) return;
  try { m.render(); } catch (e) { console.error(e); toast("화면 표시 실패 · " + String(e && e.message ? e.message : e).slice(0, 60)); }
}
function render() {
  renderEstop(); renderStatus(); renderAlarms(); renderTab(); renderQuit(); renderDirs();
  if (dlgRender) { try { dlgRender(); } catch (e) { console.error(e); } }
}
function showOffline(on) { $("#offline").classList.toggle("hidden", !on); }
function connectWS() {
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  ws.onopen = () => { wsOpen = true; };
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.type !== "state") return;
    S = m.state; lastMsg = Date.now(); wsOpen = true;
    showOffline(false);
    render();
  };
  ws.onclose = () => { wsOpen = false; showOffline(true); setTimeout(connectWS, 1000); };       // 자동으로 다시 잇는다
  ws.onerror = () => { try { ws.close(); } catch (e) { /* 이미 닫힘 */ } };
}
setInterval(() => { if (lastMsg && Date.now() - lastMsg > 4000) showOffline(true); }, 1000);       // 서버가 1 초마다 보낸다 - 4 초 조용하면 끊김

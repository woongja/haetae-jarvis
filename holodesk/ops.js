// 자비스 Holodesk — Operations 화면: 지금 자비스가 무엇을 하는지(상태, 작업, 작업마다의 에이전트)를 오브 양옆에 보여 준다.
//
// 구성
//   - 작업 카드(lane): 제목 · 요약 · 상태 칩 · 경과 + 에이전트 그래프(자비스 노드 → 일꾼 노드들). 글자는 모두 DOM(textContent 로만).
//   - 간선/펄스는 화면 전체 캔버스 한 장(#opscv)에 그린다: 일하는 동안 점선이 흐르고, 일꾼이 한 단계 끝낼 때마다 자비스 쪽으로 펄스가 돌아온다.
//   - 카드는 오브 양옆에 최대 3개씩(6개). 6개를 넘으면 앞의 4개만 카드로, 나머지는 "외 N건" 간단 목록.
//   - 승인이 필요한 작업은 맨 위에 주황 글로우로 고정. 끝난 작업은 카드를 잠깐 반짝인 뒤 "완료 n" 칩(마우스를 올리면 저장 경로 목록)으로 접힌다.
//   - 대기 중 스트립(오브 위): 뇌 상태 · 진행/대기/승인 개수 · 완료 칩.
// 성능: 30 fps 상한, 진행 중인 에이전트나 펄스가 있을 때만 그린다. prefers-reduced-motion 이면 점선/펄스 없이 정적 간선을 변화가 있을 때만 그린다.

const RESULT_DIR = '~/Desktop/Haetae Results/';
const reduced = matchMedia('(prefers-reduced-motion: reduce)');
const ACTIVE = new Set(['running', 'queued', 'needs_confirm', 'awaiting_approval']);
const WAITING = new Set(['needs_confirm', 'awaiting_approval']);   // 사용자 승인을 기다리는 상태(승인은 문자/CLI/전화로만)
const CHIP = {
  running: ['진행 중', 'run'], queued: ['대기', 'run'], needs_confirm: ['확인 필요', 'warn'], awaiting_approval: ['승인 대기', 'warn'], done: ['완료', 'ok'], partial: ['일부 완료', 'warn'],
  failed: ['실패', 'bad'], timeout: ['시간 초과', 'bad'], denied: ['거절', 'bad'], expired: ['만료', 'bad'], cancelled: ['취소', 'dim'], interrupted: ['중단', 'dim'], login_required: ['로그인 필요', 'warn'],
};
const ROLE = { orchestrator: '자비스', collector: '수집', writer: '글쓰기', analyst: '분석', deep: '심층', 'web-fetch': '웹', worker: '작업' };
const PHYSICAL = new Set(['mouse', 'touch', 'pen']);   // 로그인 창 버튼: 마우스/터치/펜 클릭만(손동작/합성/키보드 거절). 방해물일 뿐 사람 증명이 아님(memory.js 와 같은 규칙)
const BRAIN = { idle: '휴식', listening: '듣는 중', heard: '호출 인식', thinking: '생각 중', speaking: '말하는 중', muted: '음소거', 'paused-call': '통화 중', unavailable: '마이크 없음' };
// 뇌 상태 아이콘(고정 문자열 SVG): 휴식=달, 듣는 중=마이크, 생각 중=점 셋, 말하는 중=파형
const svg = (inner) => `<svg viewBox="0 0 14 14" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round">${inner}</svg>`;
const ICON = {
  idle: svg('<path d="M11 8.5A4.5 4.5 0 1 1 5.5 3 3.5 3.5 0 0 0 11 8.5Z"/>'),
  listening: svg('<rect x="5" y="1.5" width="4" height="7" rx="2"/><path d="M3 7a4 4 0 0 0 8 0M7 11v2"/>'),
  heard: svg('<rect x="5" y="1.5" width="4" height="7" rx="2"/><path d="M3 7a4 4 0 0 0 8 0M7 11v2"/>'),
  thinking: svg('<circle cx="3" cy="7" r="1" fill="currentColor"/><circle cx="7" cy="7" r="1" fill="currentColor"/><circle cx="11" cy="7" r="1" fill="currentColor"/>'),
  speaking: svg('<path d="M2 6v2M5 4v6M8 2.5v9M11 5v4"/>'),
  muted: svg('<path d="M2 12 12 2"/><rect x="5" y="1.5" width="4" height="7" rx="2"/>'),
};
ICON['paused-call'] = ICON.muted;
const MAX_CARDS = 6, CARDS_WHEN_MANY = 4, MAX_NODES = 4;
const FLASH_MS = 3500;

const lanes = new Map();      // id -> { root, parts, nodes: Map, side, task }
const finished = new Map();   // id -> { title, status, exported, at } (완료 칩 목록)
const opened = new Set();
const pulses = [];            // { lane, agent, t0 }
const lastSteps = new Map();  // `${task}/${agent}` -> steps
let cols = null, cv = null, ctx = null, strip = null, compact = null;
let brain = 'idle', glob = {};
let raf = 0, last = 0, wantAnim = false;
let tasksNow = [];

const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
const fmt = (s) => { const m = Math.floor(s / 60), r = s % 60; return m >= 60 ? `${Math.floor(m / 60)}:${String(m % 60).padStart(2, '0')}:${String(r).padStart(2, '0')}` : `${m}:${String(r).padStart(2, '0')}`; };

// ---------------------------------------------------------------- 마운트
export function mountOps(stage) {
  cols = { l: document.querySelector('.ops-left'), r: document.querySelector('.ops-right') };
  cv = document.getElementById('opscv');
  ctx = cv.getContext('2d');
  sizeCanvas();
  let sw = window.innerWidth, sh = window.innerHeight;
  window.addEventListener('resize', () => {                 // 크기가 실제로 바뀔 때만 다시 맞춘다
    if (window.innerWidth === sw && window.innerHeight === sh) return;
    sw = window.innerWidth; sh = window.innerHeight;
    sizeCanvas();
    kick();
  });
  document.addEventListener('visibilitychange', () => (document.hidden ? stopLoop() : kick()));
  strip = el('div', 'ops-strip');
  strip.innerHTML = '<span class="os-brain"><i class="os-ico"></i><b>휴식</b></span><span class="os-cnt os-run" hidden></span><span class="os-cnt os-q" hidden></span><span class="os-cnt os-ap" hidden></span><span class="os-sess" hidden></span>'
    + '<span class="os-done" hidden><button type="button" class="os-donebtn" data-touch="done-chip" aria-expanded="false"></button><div class="os-pop" hidden></div></span>';
  stage.prepend(strip);
  pendingBox = el('div', 'ops-pending');
  pendingBox.hidden = true;
  strip.after(pendingBox);
  strip.querySelector('.os-donebtn').addEventListener('click', (e) => {
    e.stopPropagation();
    const pop = strip.querySelector('.os-pop');
    pop.hidden = !pop.hidden;
    e.currentTarget.setAttribute('aria-expanded', String(!pop.hidden));
  });
  document.addEventListener('click', (e) => { if (!e.target.closest('.os-done')) { const p = strip.querySelector('.os-pop'); p.hidden = true; } });
  compact = el('div', 'ops-compact');
  compact.hidden = true;
  setBrainState('idle');
}

function sizeCanvas() {
  const dpr = 1;   // 얇은 선과 점이라 1 로 충분하다(GPU 부담을 줄인다)
  cv.width = Math.round(window.innerWidth * dpr);
  cv.height = Math.round(window.innerHeight * dpr);
}

export function setBrainState(s) {
  brain = s;
  if (!strip) return;
  const b = strip.querySelector('.os-brain');
  b.dataset.state = s;
  b.querySelector('b').textContent = BRAIN[s] ?? '휴식';
  b.querySelector('.os-ico').innerHTML = ICON[s] ?? ICON.idle;
  refreshBrainFromGlobal();
}

/** 음성 쪽이 대기인데 데몬이 생각 중이면(작업 조율 등) 뇌 상태를 '생각 중'으로 */
function refreshBrainFromGlobal() {
  if (strip && glob.stale) {
    strip.querySelector('.os-brain b').textContent = '작업 상태 갱신 중단';
    return;
  }
  if (!strip || brain !== 'idle' || glob.brain !== 'thinking') return;
  const b = strip.querySelector('.os-brain');
  b.dataset.state = 'thinking';
  b.querySelector('b').textContent = BRAIN.thinking;
  b.querySelector('.os-ico').innerHTML = ICON.thinking;
}

// ---------------------------------------------------------------- 데이터 정리
const shortModel = (m) => (m || '').replace(/^claude-/, '').split('-')[0];   // claude-haiku-5-5 -> haiku

function normalize(t) {
  const final = !ACTIVE.has(t.status);
  const all = (t.agents ?? []).map((a) => ({ ...a }));
  const orch = all.find((a) => a.role === 'orchestrator') ?? null;      // 데몬은 오케스트레이터("main")도 agents 에 싣는다
  let agents = all.filter((a) => a.role !== 'orchestrator');
  if (!agents.length) {                      // schema 1: 작업 하나짜리 그래프
    agents = [{ id: 'w', role: 'worker', status: t.status === 'running' ? 'running' : t.status === 'queued' ? 'queued' : t.status === 'done' || t.status === 'partial' ? 'done' : WAITING.has(t.status) ? 'waiting' : 'failed',
      current: t.current, steps: t.steps, model: '', recent: t.recent }];
  }
  if (final) agents = agents.map((a) => ({ ...a, status: t.status === 'done' || t.status === 'partial' ? 'done' : a.status === 'done' ? 'done' : 'failed', current: '' }));
  return { ...t, agents, orch };
}

const rank = (t) => (WAITING.has(t.status) ? 0 : t.status === 'running' ? 1 : 2);

// ---------------------------------------------------------------- 카드
function buildLane() {
  const root = el('article', 'lane');
  const head = el('button', 'lane-head');
  head.type = 'button';
  head.dataset.touch = 'lane-toggle';
  const title = el('span', 'lane-title');
  const chip = el('span', 'chip');
  const elapsed = el('span', 'lane-el');
  head.append(title, chip, elapsed);
  const sum = el('p', 'lane-sum');
  const graph = el('div', 'graph');
  const orch = el('div', 'node orch');
  orch.append(el('span', 'orch-glyph', '웅'), el('span', 'orch-lbl', '자비스'));
  graph.append(orch);
  const confirm = el('p', 'lane-confirm', '문자로 온 코드로 승인');
  const detail = el('div', 'lane-detail');
  const cancel = el('button', 'lane-cancel', '취소');
  cancel.type = 'button';
  cancel.dataset.touch = 'task-cancel';
  // 로그인 창 열기: id 만 보낸다. 도메인은 데몬이 작업 기록에서 정한다. data-touch 없음 = 손동작으로는 못 누른다.
  const loginBox = el('div', 'lane-login');
  const loginTxt = el('p', 'lane-login-txt');
  const loginBtn = el('button', 'lane-login-btn', '로그인 창 열기');
  loginBtn.type = 'button';
  loginBox.hidden = true;
  loginBox.append(loginTxt, loginBtn);
  loginBtn.addEventListener('click', async (e) => {
    if (!e.isTrusted || !PHYSICAL.has(e.pointerType)) { loginTxt.textContent = '마우스나 터치로 직접 눌러야 해요.'; return; }
    loginBtn.disabled = true;
    const r = await openLogin(root.dataset.id);
    loginBtn.disabled = false;
    loginTxt.dataset.msg = '1';                      // 결과 문구는 다음 갱신이 덮어쓰지 않는다
    loginTxt.textContent = r?.detail || (r?.ok ? '로그인 창을 열었어요.' : '창을 열지 못했어요');
  });
  const next = el('p', 'lane-next');
  next.hidden = true;
  root.append(head, sum, next, graph, confirm, detail, loginBox, cancel);
  let armed = 0;
  cancel.addEventListener('click', () => {        // 두 번 눌러야 취소: 첫 번째는 확인, 3초 안에 다시 누르면 보낸다
    if (!armed) {
      cancel.textContent = '정말 취소?'; cancel.classList.add('armed');
      armed = setTimeout(() => { armed = 0; cancel.textContent = '취소'; cancel.classList.remove('armed'); }, 3000);
      return;
    }
    clearTimeout(armed); armed = 0; cancel.textContent = '취소 요청 중…'; cancel.disabled = true;
    cancelTask(root.dataset.id).then((r) => { cancel.disabled = false; cancel.textContent = r?.ok ? '취소됨' : (r?.detail || '취소하지 못했어요'); cancel.classList.remove('armed'); });
  });
  head.addEventListener('click', () => {
    const id = root.dataset.id;
    if (opened.has(id)) opened.delete(id); else opened.add(id);
    root.classList.toggle('open', opened.has(id));
    kick();
  });
  return { root, title, chip, elapsed, sum, next, graph, orch, confirm, detail, cancel, loginBox, loginTxt, nodes: new Map(), more: null };
}

function buildNode(a) {
  const n = el('div', 'node worker');
  const top = el('div', 'n-top');
  top.append(el('span', 'n-role'), el('span', 'n-model'), el('span', 'n-steps'), el('span', 'n-mark'));
  n.append(top, el('div', 'n-act'));
  return n;
}

function paintNode(n, a, laneStatus) {
  n.dataset.status = a.status;
  n.dataset.agent = a.id;
  n.querySelector('.n-role').textContent = ROLE[a.role] ?? ROLE.worker;
  const model = n.querySelector('.n-model');
  model.textContent = shortModel(a.model);
  model.hidden = !a.model;
  n.querySelector('.n-mark').textContent = a.status === 'done' ? '✓' : a.status === 'failed' ? '✕' : '';
  n.querySelector('.n-act').textContent = a.status === 'done' ? '완료' : a.status === 'failed' ? '실패' : a.status === 'queued' ? '대기' : a.status === 'waiting' ? '승인 기다리는 중' : a.current || a.description || '…';
  n.querySelector('.n-steps').textContent = a.steps ? `${a.steps}단계` : '';
}

function paintLane(L, t, now) {
  const [label, kind] = CHIP[t.status] ?? [t.status_ko || t.status, 'dim'];
  L.root.dataset.id = t.id;
  L.root.dataset.status = t.status;
  L.root.dataset.kind = kind;
  L.root.classList.toggle('open', opened.has(t.id));
  L.root.classList.toggle('pinned', WAITING.has(t.status));
  L.title.textContent = t.title || '(제목 없음)';
  L.chip.textContent = label;
  L.chip.dataset.kind = kind;
  L.sum.textContent = t.summary;
  L.sum.hidden = !t.summary;
  L.next.textContent = t.next ? `다음: ${t.next}` : '';
  L.next.hidden = !t.next;
  L.confirm.hidden = glob.stale || !WAITING.has(t.status);
  L.cancel.hidden = !ACTIVE.has(t.status);
  const lg = t.status === 'login_required' ? t.login : null;
  if (!lg) { delete L.loginTxt.dataset.msg; }
  L.loginBox.hidden = !lg;
  if (lg && !L.loginTxt.dataset.msg) L.loginTxt.textContent = `${lg.domain || '이 사이트'} ${lg.kind === 'human' ? '직접 확인이 필요해요' : '로그인이 필요해요'}`;
  L.elapsed.dataset.base = String(t.elapsed_s);
  L.elapsed.dataset.at = String(now);
  L.elapsed.dataset.live = ACTIVE.has(t.status) ? '1' : '0';
  tickElapsed(L.elapsed, now);
  L.orch.dataset.status = t.orch ? (t.orch.status === 'failed' ? 'failed' : t.status === 'running' && t.orch.status === 'running' ? 'running' : t.status) : (t.status === 'running' ? 'running' : t.status);
  L.orch.title = t.orch ? `${shortModel(t.orch.model) || '자비스'}${t.orch.current ? ` · ${t.orch.current}` : ''}` : '';

  // 일꾼 노드: 진행 중인 것을 먼저, 최대 MAX_NODES 개 + "+n"
  const sorted = [...t.agents].sort((a, b) => (a.status === 'running' ? 0 : a.status === 'waiting' ? 1 : 2) - (b.status === 'running' ? 0 : b.status === 'waiting' ? 1 : 2));
  const shown = sorted.slice(0, MAX_NODES);
  const ids = new Set(shown.map((a) => a.id));
  for (const [id, n] of L.nodes) if (!ids.has(id)) { n.remove(); L.nodes.delete(id); }
  shown.forEach((a, i) => {
    let n = L.nodes.get(a.id);
    if (!n) { n = buildNode(a); n.classList.add('enter'); L.nodes.set(a.id, n); L.graph.append(n); }
    n.style.gridRow = String(i + 1);
    paintNode(n, a, t.status);
    const key = `${t.id}/${a.id}`;
    const prev = lastSteps.get(key);
    if ((prev !== undefined && a.steps > prev) || (prev !== undefined && a.status === 'done' && L.nodes.get(a.id).dataset.was !== 'done')) pulses.push({ lane: t.id, agent: a.id, t0: performance.now() / 1000 });
    n.dataset.was = a.status;
    lastSteps.set(key, a.steps);
  });
  L.orch.style.gridRow = `1 / span ${Math.max(1, shown.length + (t.agents.length > shown.length ? 1 : 0))}`;
  if (t.agents.length > shown.length) {
    L.more ??= el('div', 'node more');
    L.more.textContent = `+${t.agents.length - shown.length}`;
    L.more.style.gridRow = String(shown.length + 1);
    if (!L.more.isConnected) L.graph.append(L.more);
  } else if (L.more?.isConnected) L.more.remove();
  // 펼쳤을 때: 에이전트별 최근 활동
  L.detail.replaceChildren(...[...(t.orch ? [t.orch] : []), ...t.agents].map((a) => {
    const box = el('div', 'd-agent');
    box.append(el('b', null, `${ROLE[a.role] ?? ROLE.worker}${a.model ? ` · ${shortModel(a.model)}` : ''}${a.description ? ` — ${a.description}` : ''}`));
    const ul = el('ul');
    ul.append(...(a.recent.length ? a.recent : a.current ? [a.current] : ['—']).slice(-5).map((r) => el('li', null, r)));
    box.append(ul);
    return box;
  }));
}

function tickElapsed(e, now) {
  const v = Number(e.dataset.base) + (e.dataset.live === '1' ? Math.max(0, (now - Number(e.dataset.at)) / 1000) : 0);
  e.textContent = fmt(Math.floor(v));
}

async function openLogin(id) {
  const token = document.querySelector('meta[name="holodesk-token"]')?.content ?? '';
  try {
    const r = await fetch('/api/browser_login', { method: 'POST', cache: 'no-store', headers: { 'X-Holodesk-Token': token, 'Content-Type': 'application/json' }, body: JSON.stringify({ id }) });
    return await r.json();
  } catch (_) { return { ok: false, detail: '연결하지 못했어요' }; }
}

async function cancelTask(id) {
  const token = document.querySelector('meta[name="holodesk-token"]')?.content ?? '';
  try {
    const r = await fetch('/api/task_cancel', { method: 'POST', cache: 'no-store', headers: { 'X-Holodesk-Token': token, 'Content-Type': 'application/json' }, body: JSON.stringify({ id }) });
    return await r.json();
  } catch (_) { return { ok: false, detail: '연결하지 못했어요' }; }
}

// ---------------------------------------------------------------- 알림/흔적
function toast(text, kind) {
  const box = document.getElementById('toasts');
  if (!box) return;
  const t = el('div', `toast ${kind}`, text);
  box.append(t);
  setTimeout(() => { t.classList.add('out'); setTimeout(() => t.remove(), 500); }, 4200);
}

function trail(target) {
  if (reduced.matches || !document.body.classList.contains('convo') || !target) return;
  const from = document.querySelector('.orb-cv')?.getBoundingClientRect();
  const to = target.getBoundingClientRect();
  if (!from) return;
  const x0 = from.left + from.width / 2, y0 = from.top + from.height / 2, x1 = to.left + 40, y1 = to.top + 22;
  for (let i = 0; i < 12; i++) {
    const d = el('i', 'trail-dot');
    document.body.append(d);
    const bend = (Math.random() - 0.5) * 120;
    d.animate([{ transform: `translate(${x0}px, ${y0}px) scale(1)`, opacity: 0 }, { transform: `translate(${(x0 + x1) / 2 + bend}px, ${(y0 + y1) / 2 - 40}px) scale(1.2)`, opacity: 0.9, offset: 0.5 },
      { transform: `translate(${x1}px, ${y1}px) scale(0.4)`, opacity: 0 }], { duration: 900 + Math.random() * 300, delay: i * 45, easing: 'ease-in-out' }).finished.then(() => d.remove(), () => d.remove());
  }
}

// ---------------------------------------------------------------- 갱신
export function updateTasks(tasks, g = {}, first = false) {
  if (!cols) return;
  const now = Date.now();
  glob = g || {};
  setBrainState(brain);
  tasksNow = tasks.map(normalize);
  const active = tasksNow.filter((t) => ACTIVE.has(t.status)).sort((a, b) => rank(a) - rank(b));
  const finals = tasksNow.filter((t) => !ACTIVE.has(t.status));

  // 끝난 작업 -> 완료 칩 목록 (피드에서 사라지면 목록에서도 지운다)
  const finalIds = new Set(finals.map((t) => t.id));
  for (const id of [...finished.keys()]) if (!finalIds.has(id)) finished.delete(id);
  for (const t of finals) {
    if (!finished.has(t.id)) finished.set(t.id, { title: t.title, status: t.status, exported: t.exported, at: now });
    const L = lanes.get(t.id);
    if (L && !L.leaving) {                                    // 카드가 보이는 동안 끝났다: 반짝이고 토스트, 잠시 뒤 칩으로 접힌다
      paintLane(L, t, now);
      L.root.classList.remove('flash'); void L.root.offsetWidth; L.root.classList.add('flash');
      if (!first) toast(t.status === 'done' ? `작업 완료 · ${t.title}` : `작업 ${(CHIP[t.status] ?? ['끝남'])[0]} · ${t.title}`, t.status === 'done' ? 'ok' : t.status === 'partial' ? 'warn' : 'bad');
      L.leaving = true;
      setTimeout(() => { L.root.classList.add('leaving'); setTimeout(() => { L.root.remove(); lanes.delete(t.id); layout(); renderStrip(); kick(); }, 600); }, FLASH_MS);
    }
  }

  // 카드 대상: 6개 이하면 전부, 넘으면 앞 4개 + 간단 목록
  const many = active.length > MAX_CARDS;
  const cards = many ? active.slice(0, CARDS_WHEN_MANY) : active;
  const rest = many ? active.slice(CARDS_WHEN_MANY) : [];
  const cardIds = new Set(cards.map((t) => t.id));
  for (const t of cards) {
    let L = lanes.get(t.id);
    if (!L) {
      L = buildLane();
      lanes.set(t.id, L);
      if (!first) setTimeout(() => trail(L.root), 50);
    }
    L.leaving = false;
    L.root.classList.remove('leaving');
    paintLane(L, t, now);
  }
  for (const [id, L] of [...lanes]) {                          // 카드에서 빠진 작업(간단 목록으로 내려갔거나 피드에서 사라짐)
    if (cardIds.has(id) || L.leaving || finalIds.has(id)) continue;
    L.root.remove();
    lanes.delete(id);
  }
  cardOrder = cards.map((t) => t.id);
  layout();
  renderCompact(rest, now);
  renderStrip(active);
  document.body.classList.toggle('ops-on', active.length > 0);
  wantAnim = active.some((t) => t.agents.some((a) => a.status === 'running')) || pulses.length > 0;
  kick();
}

let cardOrder = [];

/** 왼쪽/오른쪽 번갈아: 0 왼쪽, 1 오른쪽, 2 왼쪽 … (승인 필요가 맨 앞이라 맨 위에 온다) */
function layout() {
  const left = [], right = [];
  cardOrder.forEach((id, i) => { const L = lanes.get(id); if (L) (i % 2 === 0 ? left : right).push(L); });
  for (const [c, arr] of [[cols.l, left], [cols.r, right]]) {
    const want = arr.map((L) => L.root);
    // 이미 올바른 순서면 건드리지 않는다(애니메이션 유지)
    const cur = [...c.children].filter((x) => x.classList.contains('lane'));
    if (cur.length !== want.length || cur.some((x, i) => x !== want[i])) c.prepend(...want);
  }
  // 끝나서 잠깐 남은 카드(leaving)는 그대로 둔다
}

function renderCompact(rest, now) {
  if (!rest.length) { compact.hidden = true; compact.remove(); return; }
  compact.hidden = false;
  if (!compact.isConnected) cols.r.append(compact);
  const head = el('div', 'cmp-head', `외 ${rest.length}건`);
  compact.replaceChildren(head, ...rest.map((t) => {
    const [label, kind] = CHIP[t.status] ?? [t.status, 'dim'];
    const row = el('div', 'cmp-row');
    row.dataset.kind = kind;
    row.append(el('span', 'cmp-title', t.title || '(제목 없음)'), el('span', 'chip', label), el('span', 'cmp-el', fmt(t.elapsed_s)));
    row.querySelector('.chip').dataset.kind = kind;
    return row;
  }));
}

let pendingBox = null;
/** 음성 승인 대기 목록: 번호는 데몬이 approve_voice 에서 받는 번호와 같다. 글자는 textContent 로만 넣는다. */
function renderPending() {
  if (!pendingBox) return;
  const list = !glob.stale && Array.isArray(glob.pending) ? glob.pending : [];
  pendingBox.hidden = !list.length;
  if (!list.length) { pendingBox.replaceChildren(); return; }
  const head = el('div', 'pend-head', list.length > 1 ? '음성으로 승인: "자비스, 1번 승인" / "자비스, 2번 거절"' : '음성으로 승인: "자비스, 승인" / "자비스, 거절"');
  const rows = list.map((p) => {
    const row = el('div', 'pend-row');
    const pay = p.kind === 'payment';
    const handle = p.id ? `${p.id} · ` : '';
    row.append(el('span', 'pend-n', `${p.n}번`), el('span', 'pend-title', handle + (p.title || '(제목 없음)')),
      el('span', 'pend-note', pay ? '문자 코드로 확인' : p.kind === 'tool' ? '읽어 드린 뒤 "자비스, 승인"으로 확인' : ''));
    return row;
  });
  pendingBox.replaceChildren(head, ...rows);
}

function renderStrip(active = tasksNow.filter((t) => ACTIVE.has(t.status))) {
  if (!strip) return;
  const n = (st) => active.filter((t) => t.status === st).length;
  const sp = strip.querySelector('.os-sess');
  const pct = glob.session_token_pct;
  sp.hidden = !(typeof pct === 'number' && pct > 0);
  sp.textContent = typeof pct === 'number' ? `세션 ${Math.round(pct)}%` : '';
  const set = (cls, label, v) => { const e = strip.querySelector(cls); e.hidden = !v; e.textContent = v ? `${label} ${v}` : ''; };
  set('.os-run', '진행', n('running'));
  set('.os-q', '대기열', n('queued'));
  set('.os-ap', '승인 대기', n('needs_confirm'));
  renderPending();
  const wrap = strip.querySelector('.os-done');
  const btn = strip.querySelector('.os-donebtn');
  wrap.hidden = finished.size === 0;
  btn.textContent = `완료 ${finished.size}`;
  const pop = strip.querySelector('.os-pop');
  pop.replaceChildren(...[...finished.values()].reverse().map((f) => {
    const row = el('div', 'pop-row');
    const [label, kind] = CHIP[f.status] ?? [f.status, 'dim'];
    const top = el('div', 'pop-top');
    const chip = el('span', 'chip', label);
    chip.dataset.kind = kind;
    top.append(el('span', 'pop-title', f.title || '(제목 없음)'), chip);
    row.append(top);
    if ((f.status === 'done' || f.status === 'partial') && f.exported.length) row.append(el('div', 'pop-file', `${RESULT_DIR}${f.exported[0]}${f.exported.length > 1 ? ` 외 ${f.exported.length - 1}개` : ''}`));
    return row;
  }));
  document.body.classList.toggle('ops-has-done', finished.size > 0);
}

// ---------------------------------------------------------------- 캔버스: 간선, 펄스
function kick() {
  if (raf || document.hidden) return;
  raf = requestAnimationFrame(frame);
}
function stopLoop() { cancelAnimationFrame(raf); raf = 0; }

function frame(ts) {
  raf = 0;
  const animated = wantAnim && !reduced.matches;
  if (!animated || ts - last >= 1000 / 30 - 2) {
    last = ts;
    drawEdges(ts / 1000);
    const now = Date.now();
    for (const L of lanes.values()) if (L.elapsed.dataset.live === '1') tickElapsed(L.elapsed, now);
  }
  if (reduced.matches) pulses.length = 0;
  wantAnim = [...lanes.values()].some((L) => [...L.nodes.values()].some((n) => n.dataset.status === 'running')) || pulses.length > 0;
  if (wantAnim && !reduced.matches) kick();
}

const COL = { running: '94,231,240', done: '109,240,177', failed: '255,122,133', queued: '120,150,158', waiting: '255,181,71' };

function bez(p0, p1, t) {                         // 가로로 완만한 S 곡선
  const mx = (p0.x + p1.x) / 2;
  const u = 1 - t;
  return { x: u * u * u * p0.x + 3 * u * u * t * mx + 3 * u * t * t * mx + t * t * t * p1.x, y: u * u * u * p0.y + 3 * u * u * t * p0.y + 3 * u * t * t * p1.y + t * t * t * p1.y };
}

function drawEdges(t) {
  ctx.clearRect(0, 0, cv.width, cv.height);
  const calm = reduced.matches;
  const orb = document.querySelector('.orb-cv')?.getBoundingClientRect();
  ctx.globalCompositeOperation = 'lighter';
  for (const L of lanes.values()) {
    if (L.leaving && L.root.classList.contains('leaving')) continue;
    const o = L.orch.getBoundingClientRect();
    if (!o.width) continue;
    const colr = L.root.parentElement.getBoundingClientRect();          // 열 밖으로 스크롤된 카드의 선은 자른다
    ctx.save();
    ctx.beginPath(); ctx.rect(colr.left - 8, colr.top, colr.width + 16, colr.height); ctx.clip();
    const p0 = { x: o.right, y: o.top + o.height / 2 };
    if (orb && L.root.dataset.status === 'running' && !calm) {          // 자비스 오브에서 이 작업으로 이어지는 옅은 에너지 선
      const toLeft = o.left + o.width / 2 < orb.left;
      ctx.strokeStyle = 'rgba(94,231,240,0.10)'; ctx.lineWidth = 1; ctx.setLineDash([2, 6]); ctx.lineDashOffset = -t * 20;
      ctx.beginPath(); ctx.moveTo(toLeft ? o.right : o.left, o.top + o.height / 2); ctx.lineTo(toLeft ? orb.left + 24 : orb.right - 24, orb.top + orb.height / 2); ctx.stroke();
    }
    for (const n of L.nodes.values()) {
      const r = n.getBoundingClientRect();
      if (!r.width) continue;
      const st = n.dataset.status;
      const col = COL[st] ?? COL.queued;
      const p1 = { x: r.left, y: r.top + r.height / 2 };
      const start = { x: o.right, y: o.top + o.height / 2 };
      ctx.beginPath();
      ctx.moveTo(start.x, start.y);
      const mx = (start.x + p1.x) / 2;
      ctx.bezierCurveTo(mx, start.y, mx, p1.y, p1.x, p1.y);
      ctx.lineWidth = st === 'running' ? 1.6 : 1;
      ctx.strokeStyle = `rgba(${col},${st === 'running' ? 0.7 : st === 'done' ? 0.28 : 0.3})`;
      if (st === 'running' && !calm) { ctx.setLineDash([5, 5]); ctx.lineDashOffset = -t * 36; }    // 자비스 -> 일꾼 (일을 내려 보냄)
      else ctx.setLineDash(st === 'queued' || st === 'waiting' ? [2, 4] : []);
      ctx.stroke();
      ctx.setLineDash([]);
    }
    ctx.restore();
  }
  // 펄스: 일꾼이 한 단계를 끝내고 자비스에게 돌려보낸다
  if (!calm) {
    for (let i = pulses.length - 1; i >= 0; i--) {
      const p = pulses[i];
      const age = t - p.t0;
      const L = lanes.get(p.lane);
      const n = L?.nodes.get(p.agent);
      if (age > 0.8 || !n) { pulses.splice(i, 1); continue; }
      const o = L.orch.getBoundingClientRect(), r = n.getBoundingClientRect();
      const q = bez({ x: r.left, y: r.top + r.height / 2 }, { x: o.right, y: o.top + o.height / 2 }, age / 0.8);
      const col = COL[n.dataset.status] ?? COL.running;
      ctx.fillStyle = `rgba(${col},${0.35 * (1 - age / 0.8)})`; ctx.beginPath(); ctx.arc(q.x, q.y, 7, 0, 7); ctx.fill();
      ctx.fillStyle = `rgba(${col},${1 - age / 1.2})`; ctx.beginPath(); ctx.arc(q.x, q.y, 2.6, 0, 7); ctx.fill();
    }
  }
  ctx.globalCompositeOperation = 'source-over';
}

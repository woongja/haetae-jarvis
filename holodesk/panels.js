// 자비스 Holodesk — 패널 레지스트리와 기본 패널(시계, 날씨, 오늘 일정).
//
// 확장 지점: 새 패널은 registerPanel({ id, title, x, y, mount(body), unmount() })
// 으로 추가한다. Stage 2(스캔 → Tripo 홀로그램)와 Stage 3(조합 카드)도
// 같은 방식으로 패널을 붙이면 집기/이동/크기 조절이 자동으로 적용된다.

const TZ = 'Asia/Seoul';
const SEOUL = { lat: 37.5665, lon: 126.978 };
const WEATHER_REFRESH_MS = 15 * 60 * 1000;
const TODAY_REFRESH_MS = 60 * 1000;
const USAGE_REFRESH_MS = 30 * 1000;
const USAGE_STALE_MIN = 30; // 이 시간(분) 넘게 안 갱신되면 경고색
const FETCH_TIMEOUT_MS = 8000;

const SCALE_MIN = 0.5;
const SCALE_MAX = 2.5;

// 레이아웃 격자: 바깥 여백 / 패널 사이 간격 / 상단 바 아래 / 하단 힌트 위. 4 의 배수.
const MARGIN = 32;
const GAP = 24;
const TOP = 80;       // 상단 스트립(12 + 48) + 20
const BOTTOM = 72;    // 하단 힌트(16 + 40) + 16
const COL_W = 320;
const VOICE_W = 480;
const LAYOUT_KEY = 'holodesk.layout.v1';

/** @type {Map<string, {id:string, el:HTMLElement, cx:number, cy:number, s:number, def:object}>} */
const panels = new Map();
let desk = null;
let zTop = 1;

export function initDesk(container) {
  desk = container;
  let rt = 0;
  window.addEventListener('resize', () => {
    relayout();
    panels.forEach(clampIntoView);
    clearTimeout(rt);
    rt = setTimeout(settleLayout, 250);   // 창 크기가 바뀐 뒤: 저장된 위치가 겹치거나 화면 밖이면 자동으로 기본 자리로
  });
}

// ---- 저장된 위치 (화면 비율로 저장해서 해상도가 달라져도 화면 안에 남는다)
function loadLayout() {
  try {
    const o = JSON.parse(localStorage.getItem(LAYOUT_KEY) || '{}');
    return o && typeof o === 'object' ? o : {};
  } catch (_) { return {}; }
}
function saveLayout() {
  const o = {};
  for (const p of panels.values()) {
    const c = p.el.classList.contains('collapsed');
    if (p.user) {
      o[p.id] = { fx: +(p.cx / window.innerWidth).toFixed(4), fy: +(p.cy / window.innerHeight).toFixed(4), s: +p.s.toFixed(3), c };
    } else if (c !== !!p.def.collapsed) {
      o[p.id] = { c };   // 위치는 기본 배치를 따르고 접힘 상태만 기억한다
    }
  }
  try { localStorage.setItem(LAYOUT_KEY, JSON.stringify(o)); } catch (_) { /* 저장 불가면 이번 세션만 */ }
}

/** 사용자가 옮기거나 크기/접기를 바꾼 패널을 기억한다. */
export function commitLayout(p) {
  if (!p) return;
  p.user = true;
  saveLayout();
}

/** 저장된 위치를 지우고 기본 배치로 되돌린다. */
export function resetLayout() {
  try { localStorage.removeItem(LAYOUT_KEY); } catch (_) { /* ignore */ }
  for (const p of panels.values()) {
    p.user = false;
    p.s = 1;
    p.el.classList.toggle('collapsed', !!p.def.collapsed);
    p.el.querySelector('.panel-title')?.setAttribute('aria-expanded', String(!p.def.collapsed));
  }
  relayout();
  panels.forEach(render);
}

/**
 * 저장된 위치 자동 복구(별도 "초기화" 버튼 없음): 화면 밖으로 나간 패널은 화면 안으로 당기고,
 * 그래도 다른 패널과 겹치면 저장을 지우고 기본 자리로 돌려보낸다. 불러올 때와 창 크기가 바뀐 뒤에 부른다.
 */
export function settleLayout() {
  let changed = false;
  for (const p of panels.values()) {
    if (!p.user) continue;
    const before = [p.cx, p.cy];
    clampIntoView(p);
    if (Math.abs(before[0] - p.cx) > 1 || Math.abs(before[1] - p.cy) > 1) changed = true;
  }
  relayoutNow();
  const rects = () => [...panels.values()].map((p) => ({ p, r: p.el.getBoundingClientRect() }));
  const overlap = (a, b) => a.left < b.right - 2 && b.left < a.right - 2 && a.top < b.bottom - 2 && b.top < a.bottom - 2;
  for (let pass = 0; pass < 3; pass++) {
    const rs = rects();
    const bad = rs.find(({ p, r }) => p.user && rs.some((o) => o.p !== p && overlap(r, o.r)));
    if (!bad) break;
    bad.p.user = false;                 // 저장된 위치를 버리고 기본 배치로
    changed = true;
    relayoutNow();
  }
  if (changed) saveLayout();
}

// 기본 배치: 왼쪽 열 / 오른쪽 열은 위에서부터 쌓고, 음성 패널은 아래 가운데. 사용자가 옮긴 패널은 건드리지 않는다.
let layoutQueued = false;
function relayout() {
  if (layoutQueued) return;
  layoutQueued = true;
  requestAnimationFrame(() => { layoutQueued = false; relayoutNow(); });
}
export function relayoutNow() {
  const W = window.innerWidth, H = window.innerHeight;
  const y = { left: TOP, right: TOP };
  for (const p of panels.values()) {
    if (p.def.dock === 'bottom') {
      p.el.style.width = `${Math.max(320, Math.min(VOICE_W, W - 2 * (MARGIN + COL_W + GAP)))}px`;
    }
  }
  for (const p of panels.values()) {
    if (p.user) continue;
    let dock = p.def.dock ?? 'left';
    // 자리가 모자라면(작은 화면) 반대쪽 열로: 펼쳐진 패널은 200px, 접힌 알약은 60px 이상 남아야 한다
    const need = p.el.classList.contains('collapsed') ? 60 : 200;
    if (p.def.altDock && H - BOTTOM - y[dock] < need && H - BOTTOM - y[p.def.altDock] > H - BOTTOM - y[dock]) dock = p.def.altDock;
    if (p.def.fill && dock !== 'bottom') {
      // 남은 세로 공간을 채운다(대화 기록). 접힌 패널은 제목 줄만.
      const avail = Math.max(160, H - BOTTOM - y[dock]);
      p.el.style.setProperty('--fill-h', `${avail}px`);
    }
    const w = p.el.offsetWidth * p.s, h = p.el.offsetHeight * p.s;
    if (dock === 'bottom') {
      p.cx = W / 2;
      p.cy = H - BOTTOM - h / 2;
    } else {
      p.cx = dock === 'right' ? W - MARGIN - w / 2 : MARGIN + w / 2;
      p.cy = y[dock] + h / 2;
      y[dock] += h + GAP;
    }
    render(p);
  }
}

export function registerPanel(def) {
  if (!desk) throw new Error('initDesk() 먼저 호출해야 합니다');
  const el = document.createElement('section');
  el.className = 'panel glass';
  el.dataset.panelId = def.id;
  const dwell = def.refresh ? ' data-touch-dwell data-dwell="refresh"' : '';   // 제목 위에 오래 머물면 새로고침
  el.innerHTML = `<div class="panel-title" role="button" tabindex="0" aria-expanded="true" data-touch="title"${dwell}>`
    + `<span class="pt-title">${escapeHtml(def.title)}</span><span class="pt-sum"></span>`
    + '<svg class="pt-caret" viewBox="0 0 12 12" width="12" height="12" aria-hidden="true"><path d="M2 4.5 6 8.5 10 4.5" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg></div>'
    + '<div class="panel-fold"><div class="panel-body"></div></div>';
  desk.appendChild(el);
  if (def.wide) el.classList.add('wide');
  if (def.fill) el.classList.add('fill');
  if (def.compact) el.classList.add('compact');
  const p = { id: def.id, el, cx: window.innerWidth / 2, cy: window.innerHeight / 2, s: 1, def, user: false };
  const saved = loadLayout()[def.id];
  if (saved && Number.isFinite(saved.fx) && Number.isFinite(saved.fy)) {
    p.user = true;
    p.cx = saved.fx * window.innerWidth;
    p.cy = saved.fy * window.innerHeight;
    p.s = 1;   // 크기 조절 없음: 예전에 저장된 크기는 무시하고 기본 크기로
  }
  if (saved && typeof saved.c === 'boolean') {
    el.classList.toggle('collapsed', saved.c);
  } else if (def.collapsed) {
    el.classList.add('collapsed');   // 기본으로 접혀 있는 패널(대화 기록)
  }
  panels.set(def.id, p);
  def.mount?.(el.querySelector('.panel-body'));
  const title = el.querySelector('.panel-title');
  const syncAria = () => title.setAttribute('aria-expanded', String(!el.classList.contains('collapsed')));
  syncAria();
  render(p);
  enableMouse(p);
  const toggle = () => {
    p.userToggled = true;               // 사용자가 직접 바꿨으면 자동 펴기/접기는 더 건드리지 않는다
    el.classList.toggle('collapsed');
    syncAria();
    if (p.user) { clampIntoView(p); commitLayout(p); } else { saveLayout(); }
    render(p);
  };
  title.addEventListener('click', () => { if (!title._dragged) toggle(); title._dragged = false; });
  title.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); toggle(); } });
  title.addEventListener('holodesk-refresh', () => def.refresh?.());
  // 내용 높이가 바뀌면(데이터 도착, 접기) 쌓인 배치를 다시 계산한다. transform 은 감지하지 않는다.
  new ResizeObserver(() => { relayout(); render(p); }).observe(el);
  relayout();
  return p;
}

export function unregisterPanel(id) {
  const p = panels.get(id);
  if (!p) return;
  p.def.unmount?.();
  p.el.remove();
  panels.delete(id);
}

export function getPanel(id) { return panels.get(id); }

/** 코드가 패널을 펴거나 접는다(예: 작업이 생기면 펴기). 사용자가 직접 바꾼 패널은 건드리지 않고, 저장도 하지 않는다. */
export function setCollapsed(id, collapsed) {
  const p = panels.get(id);
  if (!p || p.userToggled) return;
  p.el.classList.toggle('collapsed', collapsed);
  p.el.querySelector('.panel-title')?.setAttribute('aria-expanded', String(!collapsed));
}

/** 접힌 패널(알약)에 보이는 핵심 값. 예: 9° / 21:32 / 14%. */
export function setSummary(id, text) {
  const el = panels.get(id)?.el.querySelector('.pt-sum');
  if (el && el.textContent !== text) el.textContent = text;
}

/** 화면 좌표(px)에서 가장 위에 있는 패널을 찾는다. 변형(transform)된 상자 기준. */
export function hitTest(x, y) {
  let best = null;
  let bestZ = -Infinity;
  for (const p of panels.values()) {
    const r = p.el.getBoundingClientRect();
    if (x >= r.left && x <= r.right && y >= r.top && y <= r.bottom) {
      const z = Number(p.el.style.zIndex || 0);
      if (z > bestZ) { best = p; bestZ = z; }
    }
  }
  return best;
}

export function bringToFront(p) { p.el.style.zIndex = String(++zTop); }

export function moveTo(p, cx, cy) {
  p.cx = cx;
  p.cy = cy;
  clampIntoView(p);
}

export function scaleTo(p, s) {
  p.s = Math.min(SCALE_MAX, Math.max(SCALE_MIN, s));
  render(p);
}

export function setHover(ids) {
  for (const p of panels.values()) p.el.classList.toggle('hover', ids.has(p.id));
}

export function setGrabbed(ids) {
  for (const p of panels.values()) p.el.classList.toggle('grabbed', ids.has(p.id));
}

// 패널 전체(크기 조절 반영)가 화면 안에 남도록 중심을 제한한다. 영역: 좌우 8px, 상단 바 아래 ~ 하단 힌트 위.
function clampIntoView(p) {
  const W = window.innerWidth, H = window.innerHeight;
  const hw = (p.el.offsetWidth * p.s) / 2, hh = (p.el.offsetHeight * p.s) / 2;
  const minX = 8 + hw, maxX = W - 8 - hw, minY = 88 + hh, maxY = H - 56 - hh;
  p.cx = maxX < minX ? W / 2 : Math.min(maxX, Math.max(minX, p.cx));
  p.cy = maxY < minY ? (88 + H - 56) / 2 : Math.min(maxY, Math.max(minY, p.cy));
  render(p);
}

function render(p) {
  const w = p.el.offsetWidth;
  const h = p.el.offsetHeight;
  p.el.style.transform = `translate(${p.cx - w / 2}px, ${p.cy - h / 2}px) scale(${p.s})`;
}

// 마우스 대체 입력(카메라 없이 테스트할 때): 드래그 이동, 휠 크기 조절.
function enableMouse(p) {
  let drag = null;
  let pend = null;   // 제목에서 시작한 포인터: 4px 넘게 움직이면 끌기, 아니면 클릭(접기/펴기)
  const title = () => p.el.querySelector('.panel-title');
  const begin = (e) => {
    drag = { dx: e.clientX - p.cx, dy: e.clientY - p.cy };
    bringToFront(p);
    p.el.setPointerCapture(e.pointerId);
    p.el.classList.add('grabbed');
  };
  p.el.addEventListener('pointerdown', (e) => {
    // 일반 버튼/입력칸(예: 기억 승인·거절)은 끌기를 시작하지 않는다: setPointerCapture 가 click 을 패널로 가로챔.
    if (e.target.closest?.('button:not([data-touch]), a, input, textarea, select, label')) return;
    const t = e.target.closest?.('[data-touch]');
    if (t && t !== title()) return;      // 그 밖의 버튼은 클릭으로 처리
    if (t) { t._dragged = false; pend = { x: e.clientX, y: e.clientY, id: e.pointerId }; return; }
    begin(e);
  });
  p.el.addEventListener('pointermove', (e) => {
    if (pend && Math.hypot(e.clientX - pend.x, e.clientY - pend.y) > 4) { title()._dragged = true; begin(e); pend = null; }
    if (drag) moveTo(p, e.clientX - drag.dx, e.clientY - drag.dy);
  });
  const end = () => { pend = null; if (drag) commitLayout(p); drag = null; p.el.classList.remove('grabbed'); };
  p.el.addEventListener('pointerup', end);
  p.el.addEventListener('pointercancel', end);
  // 휠/트랙패드 크기 조절은 없앴다 (2026-12-06 사용자 요청: 트랙패드 스크롤에 크기가 멋대로 바뀜).
}

// ---------------------------------------------------------------- 기본 패널

export function registerDefaultPanels() {
  registerPanel(todayPanel());     // 시계·날씨·사용량은 상단 스트립(strip.js)으로 옮겼다
}

function todayPanel() {
  let timer = 0;
  let reload = () => {};
  const dismissBtn = (key, kind, a, b) =>
    `<button type="button" class="dismiss" data-touch="dismiss" data-key="${escapeHtml(key)}" data-kind="${kind}" `
    + `data-a="${escapeHtml(a)}" data-b="${escapeHtml(b)}" aria-label="치우기">✕</button>`;
  return {
    id: 'today',
    title: '오늘 일정',
    compact: true,
    dock: 'left',
    refresh: () => reload(),
    mount(body) {
      body.addEventListener('click', (e) => {
        const b = e.target.closest?.('[data-touch="dismiss"]');
        if (!b) return;
        dismissItem(b.dataset.key);
        // 감시 알림은 화면에서만 치운다 (brain/watch.py 기록은 그대로, 24시간 뒤 자연히 빠짐)
        if (b.dataset.kind === 'watch') { reload(); return; }
        serverDismiss(b.dataset.kind, b.dataset.a, b.dataset.b).finally(() => reload());
      });
      body.innerHTML = '<div class="sub">일정 불러오는 중…</div>';
      const load = async () => {
        const watchLine = await loadWatchLine();   // 일정 파일이 깨져도 감시 알림은 따로 보인다
        try {
          // Phase 3 캘린더 연동이 이 파일을 갱신한다. 스키마: { date, count, events:[{time,title}] }
          const data = await fetchJson('data/today.json', { cache: 'no-store' });
          const events = Array.isArray(data.events) ? data.events : [];
          const count = Number.isFinite(data.count) ? data.count : events.length;
          setSummary('today', `${count}건`);
          const list = events.slice(0, 4).map((e) =>
            `<li><time>${escapeHtml(e.time ?? '')}</time>${escapeHtml(e.title ?? '')}</li>`).join('');
          // 자비스 통화 요청 대기 수 (brain/callreq.py가 갱신). 없거나 못 읽으면 표시하지 않는다.
          let reqLine = '';
          try {
            const req = await fetchJson('data/requests.json', { cache: 'no-store' });
            const n = Number.isFinite(req.pending) ? req.pending : 0;
            const items = (Array.isArray(req.items) ? req.items : [])
              .map((r) => ({ key: `req:${r.ts ?? ''}:${r.reason ?? ''}`, ts: String(r.ts ?? ''), reason: r.reason ?? '' }))
              .filter((r) => !isDismissed(r.key));
            const shown = Math.max(0, n - ((Array.isArray(req.items) ? req.items.length : 0) - items.length));
            if (shown > 0) {
              reqLine = `<div class="sub">통화 요청 대기 ${shown}건</div>`;
              if (items.length) {
                reqLine += `<ul class="events">${items.map((r) =>
                  `<li class="has-x"><span>${escapeHtml(r.reason)}</span>${dismissBtn(r.key, 'request', r.ts, r.reason)}</li>`).join('')}</ul>`;
              }
            }
          } catch (_) { /* optional */ }
          // 예약 알림 (brain/reminders.py가 갱신). 다음 3건만, 시각은 "12/06 09:00" 형태. 없으면 표시하지 않는다.
          let remLine = '';
          try {
            const rem = await fetchJson('data/reminders.json', { cache: 'no-store' });
            const ups = (Array.isArray(rem.upcoming) ? rem.upcoming : []).slice(0, 3)
              .filter((r) => !isDismissed(`rem:${r.at ?? ''}:${r.reason ?? ''}`)).map((r) => {
                const m = /^\d{4}-(\d{2})-(\d{2})T(\d{2}:\d{2})$/.exec(String(r.at ?? ''));
                const when = m ? `${m[1]}/${m[2]} ${m[3]}` : String(r.at ?? '');
                return `<li class="has-x"><span><time>${escapeHtml(when)}</time>${escapeHtml(r.reason ?? '')}</span>`
                  + `${dismissBtn(`rem:${r.at ?? ''}:${r.reason ?? ''}`, 'reminder', String(r.at ?? ''), String(r.reason ?? ''))}</li>`;
              }).join('');
            if (ups) remLine = `<div class="sub">예약 알림</div><ul class="events">${ups}</ul>`;
          } catch (_) { /* optional */ }
          body.innerHTML = `
            <div class="big">${count}<small>건</small></div>
            <div class="sub">${count === 0 ? '오늘 일정이 없어요' : `오늘 일정 ${count}건`}</div>
            ${list ? `<ul class="events">${list}</ul>` : ''}${reqLine}${remLine}${watchLine}`;
        } catch (err) {
          console.warn('[holodesk] 일정 파일 실패:', err);
          body.innerHTML = '<div class="err">일정 파일을 읽지 못했어요.</div><div class="sub">data/today.json 확인</div>' + watchLine;
        }
        render(panels.get('today'));
      };
      reload = load;
      load();
      timer = setInterval(load, TODAY_REFRESH_MS);
    },
    unmount() { clearInterval(timer); },
  };
}


// 자율 관찰 알림 (brain/watch.py W1이 갱신). 외부 메일 글이라 escapeHtml 필수.
// 감지 시각(at)이 24시간 지난 항목은 감시 작업이 멈춰 파일이 안 바뀌어도 화면에서 뺀다. 없으면 ''.
const WATCH_SHOW_MS = 24 * 3600 * 1000;
async function loadWatchLine() {
  try {
    const w = await fetchJson('data/watch.json', { cache: 'no-store' });
    const now = Date.now();
    const hits = (w.enabled && Array.isArray(w.items) ? w.items : [])
      .filter((h) => { const t = Date.parse(h.at ?? ''); return Number.isFinite(t) && now - t < WATCH_SHOW_MS; })
      .map((h) => ({ ...h, k: `watch:${h.key ?? ''}` })).filter((h) => !isDismissed(h.k)).slice(0, 4);
    let tasksLine = '';
    try {   // W2 자동 조사 (brain/tasks.py가 갱신): 제목·상태·시각·파일 이름만
      const t = await fetchJson('data/watch_tasks.json', { cache: 'no-store' });
      const rows = (Array.isArray(t.tasks) ? t.tasks : []).slice(0, 3);
      if (rows.length) {
        tasksLine = `<div class="sub">감시 조사</div><ul class="events">${rows.map((r) =>
          `<li><span><time>${escapeHtml(r.at ?? '')}</time>${escapeHtml(r.item ?? '')} · ${escapeHtml(r.status_ko ?? '')}`
          + `${(Array.isArray(r.files) && r.files.length) ? `<small class="why">${escapeHtml(r.files.join(', '))}</small>` : ''}</span></li>`).join('')}</ul>`;
      }
    } catch (_) { /* optional */ }
    if (!hits.length) return tasksLine;
    const x = (key) => `<button type="button" class="dismiss" data-touch="dismiss" data-key="${escapeHtml(key)}" `
      + `data-kind="watch" data-a="" data-b="" aria-label="치우기">✕</button>`;
    return `<div class="sub">감시 알림 ${hits.length}건</div><ul class="events">${hits.map((h) =>
      `<li class="has-x"><span><time>${escapeHtml(h.time ?? '')}</time>${escapeHtml(h.from ?? '')} · `
      + `${escapeHtml(h.subject ?? '')}<small class="why">${escapeHtml(h.reason ?? '')}</small></span>${x(h.k)}</li>`).join('')}</ul>` + tasksLine;
  } catch (_) { return ''; }
}

// 에어터치로 "치운" 항목. UI 에서만 숨긴다(brain 의 큐/알림 파일은 건드리지 않음). 14일 뒤 정리.
const DISMISS_KEY = 'holodesk.dismissed';
const DISMISS_TTL_MS = 14 * 24 * 3600 * 1000;
function loadDismissed() {
  try {
    const o = JSON.parse(localStorage.getItem(DISMISS_KEY) || '{}');
    const now = Date.now();
    for (const k of Object.keys(o)) if (!(now - o[k] < DISMISS_TTL_MS)) delete o[k];
    return o;
  } catch (_) { return {}; }
}
export function dismissItem(key) {
  const o = loadDismissed();
  o[key] = Date.now();
  try { localStorage.setItem(DISMISS_KEY, JSON.stringify(o)); } catch (_) { /* 저장 불가면 이번 세션만 */ }
  memDismissed.add(key);
}
const memDismissed = new Set();
function isDismissed(key) { return memDismissed.has(key) || Object.hasOwn(loadDismissed(), key); }

/** 서버(server.py)가 있으면 brain 의 큐에서도 실제로 완료 처리한다. 실패해도 화면에서는 이미 숨겼다. */
async function serverDismiss(kind, a, b) {
  const token = document.querySelector('meta[name="holodesk-token"]')?.content ?? '';
  if (!token || token.startsWith('__')) return;
  try {
    await fetch('/api/dismiss', {
      method: 'POST', cache: 'no-store',
      headers: { 'X-Holodesk-Token': token, 'Content-Type': 'application/json' },
      body: JSON.stringify({ kind, a, b }),
    });
  } catch (_) { /* 서버 없음: UI 숨김만 */ }
}

async function fetchJson(url, opts = {}) {
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(), FETCH_TIMEOUT_MS);
  try {
    const res = await fetch(url, { ...opts, signal: ctrl.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } finally {
    clearTimeout(t);
  }
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[c]);
}

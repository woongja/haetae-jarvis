// 자비스 Holodesk — "기억 승인" 패널: 메일/웹에서 나온 기억 후보(격리)를 승인하거나 거절한다.
// 주의: 아래 클릭 검사는 실수와 우발적 호출을 막는 방해물이지 "사람이 눌렀다"는 증명이 아니다.
//   손쉬운 사용(Accessibility) 권한이 있는 프로세스는 isTrusted 클릭과 pointerType 까지 위조할 수 있다. 진짜 방어선은 데몬의 두 단계/속도 제한/잠금이다.
// 안전 규칙(memory-builder 사양):
//   - 마우스/터치/펜 클릭만 받는다: event.isTrusted 이고 pointerType 이 mouse|touch|pen 일 때만. 손동작(합성 클릭)·키보드·음성은 거절(방해물일 뿐, 사람 증명이 아님).
//     이 버튼에는 data-touch 를 달지 않아 에어터치 대상도 아니고, voice.js / gesture.js / hands.js 와 연결하지 않는다.
//   - 두 단계: 첫 클릭이 서버에서 일회용 nonce 를 받고(60초), 두 번째 클릭이 그 nonce 로 확정한다.
//   - 본문(메일/웹에서 온 글)은 textContent 로만 넣는다. SSE/음성으로는 보내지 않는다(이 패널은 일반 fetch 로만 읽는다).

import * as Panels from './panels.js';

const token = document.querySelector('meta[name="holodesk-token"]')?.content ?? '';
const REFRESH_MS = 30000;
const ARM_MS = 8000;
const PHYSICAL = new Set(['mouse', 'touch', 'pen']);

let list = null, note = null, panelEl = null;
let items = [];
let showFailure = false;
let armed = null;    // { key, approve, nonce, timer, btn, label }
const picked = new Set();   // 골라 승인할 항목 id
const BATCH_MAX = 20;      // 서버 MEM_BATCH_MAX 와 같다

const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };

async function api(path, init) {
  const r = await fetch(path, { cache: 'no-store', ...init, headers: { 'X-Holodesk-Token': token, 'Content-Type': 'application/json', ...(init?.headers ?? {}) } });
  let j = {};
  try { j = await r.json(); } catch (_) { /* 본문 없음 */ }
  return { ok: r.ok, status: r.status, j };
}

function say(text) { if (note) note.textContent = text; }

function disarm() {
  if (!armed) return;
  clearTimeout(armed.timer);
  armed.btn.textContent = armed.label;
  armed.btn.classList.remove('armed');
  armed = null;
}

// ids: 한 항목([id]) 또는 여러 항목(골라 승인 / 남은 것 모두 거절). 두 단계 nonce 는 정확히 그 집합에 묶인다.
async function press(e, ids, approve, btn, label) {
  if (!e.isTrusted || !PHYSICAL.has(e.pointerType)) {                  // 손동작/합성/키보드 클릭은 거절
    say('마우스나 터치로 직접 눌러야 해요. 손동작과 음성으로는 승인할 수 없어요.');
    return;
  }
  if (!ids.length) { say(approve ? '승인할 항목을 먼저 골라 주세요.' : '거절할 항목이 없어요.'); return; }
  say('');
  const hashes = Object.fromEntries(items.filter(x => ids.includes(x.id)).map(x => [x.id, x.change_hash]));
  const key = JSON.stringify([...ids].sort().map(id => [id, hashes[id]]));
  const body = (extra) => JSON.stringify(ids.length === 1 ? { id: ids[0], approve, hashes, ...extra } : { ids, approve, hashes, ...extra });
  if (armed && armed.key === key && armed.approve === approve) {      // 두 번째 클릭: 확정
    const { nonce } = armed;
    disarm();
    btn.disabled = true;
    const r = await api('/api/memory/resolve', { method: 'POST', body: body({ nonce }) });
    btn.disabled = false;
    const n = ids.length === 1 ? (r.ok ? 1 : 0) : (r.j.done ?? 0);
    const failed = r.j.failed ?? (r.status === 503 ? 1 : 0);
    const done = n ? (approve ? `${n}건 기억으로 저장했어요.` : `${n}건 거절했어요.`) : '';
    showFailure = failed > 0;
    if (failed) say(`${done} ${failed}건 처리에 실패했어요. 기억 내용을 확인해 주세요.`.trim());
    else say(done || r.j.error || '이미 처리됐거나 없는 항목');
    await load();                                                      // render() drops only ids that are gone (resolved)
    return;
  }
  disarm();                                                            // 첫 클릭: 서버가 일회용 확인값을 준다
  const r = await api('/api/memory/resolve', { method: 'POST', body: body({}) });
  if (!r.ok || !r.j.confirm) { say('이미 처리됐거나 없는 항목'); await load(); return; }
  btn.textContent = approve ? `한 번 더 눌러 ${ids.length}건 승인` : `한 번 더 눌러 ${ids.length}건 거절`;
  btn.classList.add('armed');
  armed = { key, approve, nonce: r.j.confirm, btn, label, timer: setTimeout(disarm, ARM_MS) };
}

function render() {
  disarm();
  for (const id of [...picked]) if (!items.some((x) => x.id === id)) picked.delete(id);
  const bar = el('div', 'mq-bar');                                                         // "전부 승인" 버튼은 일부러 없다(외부 글 일괄 주입 방지)
  const pickOk = el('button', 'mq-ok', '고른 것 승인'); pickOk.type = 'button';
  const restNo = el('button', 'mq-no', '남은 것 모두 거절'); restNo.type = 'button';
  pickOk.addEventListener('click', (e) => press(e, [...picked].slice(0, BATCH_MAX), true, pickOk, '고른 것 승인'));
  restNo.addEventListener('click', (e) => press(e, items.filter((x) => !picked.has(x.id)).map((x) => x.id).slice(0, BATCH_MAX),
                                                false, restNo, '남은 것 모두 거절'));
  bar.append(pickOk, restNo);
  list.replaceChildren(...(items.length > 1 ? [bar] : []), ...items.map((it) => {
    const row = el('div', 'mq');
    const pick = el('input', 'mq-pick'); pick.type = 'checkbox'; pick.checked = picked.has(it.id);
    pick.setAttribute('aria-label', '골라 승인');
    pick.addEventListener('click', (e) => {                            // selection also needs a real pointer click
      if (!e.isTrusted || !PHYSICAL.has(e.pointerType)) { e.preventDefault(); say('마우스나 터치로 직접 골라 주세요.'); return; }
      disarm();                                                        // a changed selection never reuses an armed confirm
      if (pick.checked) picked.add(it.id); else picked.delete(it.id);
    });
    if (items.length > 1) row.append(pick);
    const change = el('p', 'mq-text', [
      [it.op, it.target, it.ref].filter(Boolean).join(' · '),
      '기존  ' + (it.old_text || '없음'),
      '변경 후  ' + (it.new_text || (it.op === 'delete' ? '삭제' : '없음')),
      '요청  ' + it.text,
    ].join('\n'));
    change.style.whiteSpace = 'pre-wrap';
    row.append(change);                                              // 메일/웹에서 온 글: textContent
    row.append(el('p', 'mq-meta', [it.short_id, it.domain, it.date, it.origin].filter(Boolean).join(' · ')));
    const act = el('div', 'mq-act');
    const ok = el('button', 'mq-ok', '승인'); ok.type = 'button';
    const no = el('button', 'mq-no', '거절'); no.type = 'button';
    ok.addEventListener('click', (e) => press(e, [it.id], true, ok, '승인'));
    no.addEventListener('click', (e) => press(e, [it.id], false, no, '거절'));
    act.append(ok, no);
    row.append(act);
    return row;
  }));
  Panels.setSummary('memory', items.length ? `${items.length}건` : '없음');
  panelEl?.classList.toggle('mem-none', items.length === 0 && !showFailure);
}

async function load() {
  if (!token || !list) return;
  try {
    const r = await api('/api/memory/pending');
    if (r.ok && Array.isArray(r.j.items)) {
      const previous = new Map(items.map(x => [x.id, x.change_hash]));
      items = r.j.items.filter((x) => x && typeof x.id === 'string' && typeof x.text === 'string');
      for (const x of items) if (previous.get(x.id) !== x.change_hash) picked.delete(x.id);
      render();
    }
  } catch (_) { /* 서버가 없으면 그대로 */ }
}

export function memoryPanelDef() {
  return {
    id: 'memory',
    title: '기억 승인',
    dock: 'right',
    compact: true,
    collapsed: true,
    mount(body) {
      body.innerHTML = '<div class="mq-list"></div><p class="mq-note" aria-live="polite"></p><p class="mq-hint">마우스나 터치로만 승인할 수 있어요.</p>';
      list = body.querySelector('.mq-list');
      note = body.querySelector('.mq-note');
      panelEl = body.closest('.panel');
      panelEl.classList.add('mem-none');
      load();
      setInterval(load, REFRESH_MS);
    },
  };
}

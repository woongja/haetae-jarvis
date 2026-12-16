// 자비스 Holodesk — 상시 음성의 화면. 마이크는 서버(listener.py)가 연다. 이 파일은 상태를 보여 줄 뿐이다.
// 흐름: GET /api/events (SSE) → 오브/자막/로그/마이크 표시. 제어: POST /api/mute, /api/stop.
// 토큰은 같은 출처 index.html 의 meta 에서만 읽는다.

import { Orb } from './orb.js';
import { Wings } from './wings.js';
import * as Ops from './ops.js';
import * as FlowMap from './flowmap.js';

const token = (() => {
  const t = document.querySelector('meta[name="holodesk-token"]')?.content ?? '';
  return t && !t.startsWith('__') ? t : '';
})();

const CAPTION_FADE_MS = 4000;   // 다 말한 뒤 4초 (거품 HUD 와 같다)
const RECONNECT_MS = 2000;

// 마이크 표시는 글자 없이 "MIC ON / MIC OFF" 하나. 나머지는 점의 모양과 색으로: 듣는 중=깜빡이는 점, 후속 창=점을 두른 얇은 카운트다운 고리,
// 응답 중=주황 점, 사용 불가=빨간 점(이유는 마우스를 올렸을 때 툴팁으로만). OFF = 음소거 / 통화 중 / 사용 불가 / 서버 없음.
const MIC_ON_STATES = ['idle', 'listening', 'heard', 'thinking', 'speaking'];
const REASON = { muted: '음소거', 'paused-call': 'FaceTime 통화 중', offline: '음성 서버 연결이 끊겼어요', off: '음성 서버가 없어요', starting: '시작하는 중' };

const ui = {};
let pill = null;
let orb = null;
let wings = null;
let convoTimer = 0;
let micLv = 0;
let ttsLv = 0;
let state = 'starting';
let muted = false;
let winEnd = 0;
let ring = null;       // 마이크 점을 두른 SVG 카운트다운 고리
let detail = '';        // 호출어 없이 듣는 창이 끝나는 시각(performance.now 기준)
let bargeOn = false;   // 답하는 중에도 끼어들기를 듣는 중
let micOpen = false;   // 서버가 보고한 실제 마이크 스트림 상태
let fadeTimer = 0;
let abort = null;

function api(path, body) {
  return fetch(path, {
    method: 'POST', cache: 'no-store',
    headers: { 'X-Holodesk-Token': token, 'Content-Type': 'application/json' },
    body: JSON.stringify(body ?? {}),
  });
}

/** 이 화면이 보이고 포커스가 있는지 서버에 알린다(5 s 하트비트 + 바뀔 때). 거품 HUD 는 이 동안 자막 패널을 숨겨 자막이 두 번 나오지 않게 한다. */
export function startPresence() {
  const send = () => { if (token) api('/api/presence', { visible: document.visibilityState === 'visible' && document.hasFocus() }).catch(() => {}); };
  send();
  setInterval(send, 5000);
  document.addEventListener('visibilitychange', send);
  window.addEventListener('focus', send);
  window.addEventListener('blur', send);
}

/** 화면 가운데 무대: 오브 + 실시간 자막. 패널이 아니라 고정 요소(#stage)다. */
export function mountStage(stage) {
  const size = Math.round(Math.min(340, Math.max(220, window.innerHeight * 0.36)));  // 히어로 코어
  stage.innerHTML = `
    <div class="orb-row"><canvas class="orb-cv" aria-hidden="true"></canvas></div>
    <div class="stage-text">
      <div class="cap-frame" aria-live="polite">
        <div class="dlg dlg-you"><div class="dlg-in"><p class="cap-you"></p></div></div>
        <div class="dlg dlg-bot"><div class="dlg-in"><p class="cap-bot"></p></div></div>
      </div>
      <p class="tele"></p>
      <button type="button" class="stopbtn" data-touch="stop" hidden>그만</button>
    </div>`;
  ui.stage = stage;
  Ops.mountOps(stage);
  ui.you = stage.querySelector('.cap-you');
  ui.bot = stage.querySelector('.cap-bot');
  ui.frame = stage.querySelector('.cap-frame');
  ui.tele = stage.querySelector('.tele');
  ui.stop = stage.querySelector('.stopbtn');
  const row = stage.querySelector('.orb-row');
  row.style.width = row.style.height = `${size}px`;
  orb = new Orb(stage.querySelector('.orb-cv'), size);
  wings = new Wings(row, size, window.innerWidth);
  orb.extras.push(wings);
  ui.stop.addEventListener('click', () => token && api('/api/stop'));
  applyState({ state: token ? 'starting' : 'off' });
  if (token) connect();
}

/** 상단 바의 마이크 표시(항상 보인다)와 음소거 버튼. */
export function bindTopbar(pillEl, muteBtn) {
  pill = pillEl;
  ring = pillEl.querySelector('.ring-c');
  muteBtn.addEventListener('click', toggleMute);
  render();
}

export function toggleMute() {
  if (token) api('/api/mute', { on: !muted });
}

export function stopSpeaking() {
  if (token && (state === 'speaking' || state === 'thinking')) api('/api/stop');
}

function render() {
  const on = MIC_ON_STATES.includes(state) && micOpen;
  const inWindow = on && ['idle', 'listening', 'heard'].includes(state) && winEnd - performance.now() > 0;
  orb?.setWindow(inWindow);
  if (pill) {
    pill.dataset.state = state;
    pill.dataset.mic = on ? 'on' : 'off';
    pill.dataset.window = inWindow ? 'on' : 'off';
    pill.querySelector('.mic-text').textContent = on ? 'MIC ON' : 'MIC OFF';
    pill.title = state === 'unavailable' ? (detail || '마이크를 쓸 수 없어요')
      : REASON[state] ?? (on ? '' : '서버에 마이크가 없어요');
    if (!inWindow) ring?.getAnimations().forEach((x) => x.cancel());
  }
  const mb = document.getElementById('mute');
  if (mb) { mb.textContent = muted ? '음소거 해제' : '음소거'; mb.setAttribute('aria-pressed', String(muted)); }
}

/** 후속 창 카운트다운: 점을 두른 얇은 고리가 창이 닫히는 시각까지 줄어든다. */
function startRing(ms) {
  if (!ring || reducedMotion.matches) return;
  ring.getAnimations().forEach((x) => x.cancel());
  ring.animate([{ strokeDashoffset: 0 }, { strokeDashoffset: 62.8 }], { duration: ms, easing: 'linear', fill: 'forwards' });
}

function applyState(ev) {
  if (ev.state === 'searching') ev = { ...ev, state: 'thinking' };   // 화면 UI 는 생각 중과 같게 그린다("찾는 중"은 거품 HUD 용)
  state = ev.state;
  detail = ev.detail ?? '';
  muted = !!ev.muted;
  micOpen = ev.mic === true;
  bargeOn = ev.barge === true;
  if (state === 'muted' || state === 'paused-call' || state === 'offline' || state === 'off') winEnd = 0;
  orb?.setState(state);
  Ops.setBrainState(state);
  wings?.setState(state);
  setConvo(['heard', 'thinking', 'speaking'].includes(state) ? 'now' : state === 'listening' ? 'soon' : 'off');
  if (state === 'idle' || state === 'muted' || state === 'paused-call') orb?.setLevel(0);
  if (ui.bot && botTarget.length <= botShown && !['speaking', 'thinking'].includes(state)) ui.bot.classList.remove('typing');   // 다 말했으면 ▼ 표시
  if (ui.stage) {
    ui.stage.dataset.state = state;
    ui.stop.hidden = !['speaking', 'thinking'].includes(state);
  }
  render();
}

/** 화면 표시용: 출처 목록·마크다운 링크·URL 은 글자로 보여 주지 않는다 (소리도 이미 걸러서 읽는다). */
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');

function clean(t) {
  return t.replace(/\n+\s*(Sources?|출처)\s*:[\s\S]*$/i, '').replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/https?:\/\/\S+/g, '').replace(/[*_`#>]+/g, '').replace(/\s+/g, ' ').trim();
}

let botRaw = '';
let botTarget = '';     // 지금까지 받은(정리한) 답 전체
let botShown = 0;       // 타자기로 보여 준 글자 수
let typeTimer = 0;

/** 타자기 스트리밍: 뒤처질수록 빨라진다(밀리면 따라잡는다). reduced-motion 이면 한 번에. */
function typeTick() {
  typeTimer = 0;
  if (!ui.bot) return;
  const backlog = botTarget.length - botShown;
  if (backlog > 0) {
    const step = reducedMotion.matches ? backlog : Math.max(1, Math.floor(backlog / 25));   // 한 글자 ~30 ms, 밀리면 남은 글자의 1/25 씩
    botShown = Math.min(botTarget.length, botShown + step);
    fitTail(ui.bot, botTarget.slice(0, botShown));
  }
  ui.bot.classList.toggle('typing', botTarget.length > botShown || ui.stage.dataset.state === 'speaking' || ui.stage.dataset.state === 'thinking');
  refreshFrame();
  if (botTarget.length > botShown) typeTimer = setTimeout(typeTick, reducedMotion.matches ? 0 : 30);
}

/** 두 줄에 맞춘다: 넘치면 앞 글자를 덜어 내고 "…" 를 붙여 가장 새 말이 보이게 한다. */
let tailCut = 0;
function fitTail(el, full) {
  if (full.length < tailCut) tailCut = 0;                       // 새 답이 시작됐다
  el.textContent = tailCut ? `…${full.slice(tailCut)}` : full;
  while (el.scrollHeight > el.clientHeight + 1 && tailCut < full.length) {
    tailCut = Math.min(full.length, tailCut + Math.max(1, Math.ceil((el.scrollHeight - el.clientHeight) / 25) * 6));
    el.textContent = `…${full.slice(tailCut)}`;
  }
}

function setBot(text) {
  botTarget = text;
  if (botShown > text.length) botShown = text.length;
  if (!typeTimer) typeTick();
}

function refreshFrame() {
  ui.frame?.classList.toggle('has', !!(ui.you.textContent || ui.bot.textContent));
}

/** 대화 모드: 양옆 패널은 물러나고(흐려짐) 날개가 들어온다. 말소리만 잠깐 잡힌 경우(listening)는 0.3초 뒤에야 들어와 깜빡이지 않게 한다. */
function setConvo(mode) {
  clearTimeout(convoTimer);
  const apply = (on) => {
    document.body.classList.toggle('convo', on);
    wings?.setActive(on);
    orb?.kick();
  };
  if (mode === 'now') apply(true);
  else if (mode === 'soon') convoTimer = setTimeout(() => apply(true), 300);
  else convoTimer = setTimeout(() => apply(false), 600);   // 대화가 끝나면 0.6초 뒤 날개가 들어가고 패널이 돌아온다
}

function clearCaptions() {
  botRaw = '';
  wings?.setCommand('');
  clearTimeout(fadeTimer);
  ui.stage.classList.remove('fading');
  ui.you.textContent = '';
  ui.bot.textContent = '';
  botTarget = '';
  botShown = 0;
  tailCut = 0;
  ui.bot.classList.remove('typing');
  refreshFrame();
}

function scheduleFade() {
  clearTimeout(fadeTimer);
  fadeTimer = setTimeout(() => {
    ui.stage.classList.add('fading');
    fadeTimer = setTimeout(clearCaptions, 900);
  }, CAPTION_FADE_MS);
}

function setTele(t) {
  if (!ui.tele || !t) return;
  const parts = [];
  if (t.latency_ms != null) parts.push(`응답 ${(t.latency_ms / 1000).toFixed(1)}초`);
  if (t.stt_ms != null) parts.push(`받아쓰기 ${(t.stt_ms / 1000).toFixed(1)}초`);
  if (t.model) parts.push(t.model);
  ui.tele.textContent = parts.join(' · ');
}

function onEvent(ev) {
  FlowMap.onEvent(ev);                     // 흐름 지도: tasks / pulse / state / snapshot
  switch (ev.type) {
    case 'snapshot':
      winEnd = ev.window > 0 ? performance.now() + ev.window * 1000 : 0;
      applyState(ev);
      if (winEnd) startRing(ev.window * 1000);
      setTele(ev.telemetry);
      Ops.updateTasks(ev.tasks ?? [], ev.global ?? {}, true);
      break;
    case 'state': applyState(ev); break;
    case 'window':
      winEnd = ev.remaining > 0 ? performance.now() + ev.remaining * 1000 : 0;
      render();
      if (winEnd) startRing(ev.remaining * 1000);
      break;
    case 'level':
      orb?.setLevel(ev.v);
      if (ev.src === 'tts') ttsLv = ev.v; else micLv = ev.v;
      wings?.setLevels(micLv, ttsLv);
      break;
    case 'wake': orb?.setState('heard'); break;
    case 'partial':
      winEnd = 0;
      clearCaptions();
      refreshFrame();                      // 사용자 말은 자막으로 보이지 않는다
      break;
    case 'reply':
      ui.stage.classList.remove('fading');
      botRaw += ev.text;
      setBot(clean(botRaw));
      break;
    case 'turn': botShown = Math.max(botShown, botTarget.length - 8); setBot(botTarget); scheduleFade(); break;
    case 'telemetry': setTele(ev); break;
    case 'hands': window.holodesk?.setHands?.(!!ev.on); break;
    case 'tasks': Ops.updateTasks(ev.tasks ?? [], ev.global ?? {}); break;
    case 'notice': ui.tele.textContent = ev.text; break;
    default: break;
  }
}

async function connect() {
  for (;;) {
    abort = new AbortController();
    try {
      const r = await fetch('/api/events', { headers: { 'X-Holodesk-Token': token }, cache: 'no-store', signal: abort.signal });
      if (r.status === 401) { location.reload(); return; }   // 서버가 다시 시작돼 토큰이 바뀜: 새 토큰을 받으러 새로고침
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const reader = r.body.getReader();
      const dec = new TextDecoder();
      let buf = '';
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let i;
        while ((i = buf.indexOf('\n\n')) >= 0) {
          const block = buf.slice(0, i);
          buf = buf.slice(i + 2);
          const line = block.split('\n').find((l) => l.startsWith('data:'));
          if (!line) continue;
          try { onEvent(JSON.parse(line.slice(5))); } catch (_) { /* 깨진 이벤트는 건너뜀 */ }
        }
      }
    } catch (_) { /* 서버 재시작 등: 아래에서 재연결 */ }
    applyState({ state: 'offline' });
    await new Promise((res) => setTimeout(res, RECONNECT_MS));
  }
}

// ---- 키보드: M = 음소거 토글, Space = 말하는 중이면 멈춤
document.addEventListener('keydown', (e) => {
  if (e.target.closest?.('input, textarea') || e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.code === 'KeyM' && !e.repeat) { e.preventDefault(); toggleMute(); }
  else if (e.code === 'Space' && ['speaking', 'thinking'].includes(state)) { e.preventDefault(); stopSpeaking(); }
});

// 호출어 없이 듣는 창의 카운트다운(마이크 알약)
setInterval(() => { if (winEnd) render(); }, 250);

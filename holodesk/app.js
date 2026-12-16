// 자비스 Holodesk — 진입점. 카메라 켜기/끄기와 프레임 루프를 맡는다.
//
// 개인정보: 카메라는 사용자가 "홀로데스크 시작"을 누를 때만 켜지고,
// 끄기 버튼 / Esc / 페이지 이탈 시 모든 트랙을 stop() 한다.
// MediaRecorder 를 쓰지 않으며 프레임을 네트워크로 보내지 않는다.

import * as Panels from './panels.js';
import { HandTracker, GestureEngine, makeMapper } from './hands.js';
import * as Voice from './voice.js';
import { mountStrip } from './strip.js';
import { memoryPanelDef } from './memory.js';
import { mountFlowMap } from './flowmap.js';

const video = document.getElementById('cam');
const canvas = document.getElementById('overlay');
const toggleBtn = document.getElementById('toggle');
const statusEl = document.getElementById('status');

Panels.initDesk(document.getElementById('desk'));
Panels.registerDefaultPanels();
mountStrip();
Panels.registerPanel(memoryPanelDef());
Voice.mountStage(document.getElementById('stage'));
Voice.startPresence();
mountFlowMap();
requestAnimationFrame(() => Panels.settleLayout());
setTimeout(() => Panels.settleLayout(), 1500);   // 날씨·일정이 채워져 높이가 정해진 뒤 한 번 더

const tracker = new HandTracker();
const gestures = new GestureEngine(canvas);

let stream = null;
let rafId = 0;
let running = false;
let starting = false;
let lastVideoTime = -1;
let lastTs = 0;
let lastHandSeen = 0;    // 손이 마지막으로 보인 시각
let lastDetectAt = 0;
const IDLE_AFTER_MS = 2000; // 이 시간 동안 손이 없으면 추론을 10 Hz 로 낮춘다 (whisper.cpp Metal 과 GPU 공유)
const IDLE_INTERVAL_MS = 100;
let session = 0; // stop() 이 올리면 진행 중이던 start() 는 결과를 버린다

function setStatus(text, kind = '') {
  statusEl.textContent = text;
  statusEl.className = `status ${kind}`;
}

function setButton(on) {
  toggleBtn.textContent = on ? '핸드 트래킹 OFF' : '핸드 트래킹 ON';   // 누르면 하는 동작
  toggleBtn.classList.toggle('live', on);
  toggleBtn.setAttribute('aria-pressed', String(on));
  }

async function start() {
  if (running || starting) return;
  setButton(true); // 시작 중에도 '끄기'로 취소할 수 있게
  starting = true;
  const my = ++session;
  const cancelled = () => my !== session;
  try {
    if (!navigator.mediaDevices?.getUserMedia) {
      throw Object.assign(new Error('getUserMedia 없음'), { name: 'NotSupportedError' });
    }
    setStatus('핸드 트래킹: 카메라 권한 요청 중…');
    const s = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: 'user', width: { ideal: 1280 }, height: { ideal: 720 } },
      audio: false,
    });
    if (cancelled()) { s.getTracks().forEach((t) => t.stop()); return; } // 권한 대기 중에 껐음
    stream = s;
    video.srcObject = stream;
    await waitForMetadata(video);
    await video.play();
    if (cancelled()) return;
    document.body.classList.add('cam-on');

    // 카메라가 켜진 뒤 모델을 불러온다. 실패하면 카메라를 끄고, 패널은 계속 동작.
    try {
      await tracker.init((msg) => { if (!cancelled()) setStatus(msg); });
    } catch (err) {
      if (cancelled()) return;
      console.error('[holodesk] 손 추적 초기화 실패:', err);
      stop(); // 프레임을 쓰는 곳이 없으니 카메라를 바로 끈다
      setStatus('핸드 트래킹을 불러오지 못해 카메라를 껐어요. 마우스로 패널을 옮길 수 있어요.', 'warn');
      return;
    }
    if (cancelled()) return; // 로딩 중에 사용자가 껐음

    running = true;
    lastVideoTime = -1;
    lastHandSeen = performance.now();
    setButton(true);
    setStatus('핸드 트래킹 켜짐', 'live');
    rafId = requestAnimationFrame(loop);
  } catch (err) {
    if (cancelled()) return;
    console.warn('[holodesk] 카메라 시작 실패:', err);
    stop();
    setStatus(cameraErrorText(err), 'warn');
  } finally {
    if (!cancelled()) starting = false;
  }
}

function stop() {
  session++;
  const wasActive = running || starting;
  starting = false;
  cancelAnimationFrame(rafId);
  rafId = 0;
  if (stream) {
    stream.getTracks().forEach((t) => t.stop());
    stream = null;
  }
  video.pause();
  video.srcObject = null;
  document.body.classList.remove('cam-on');
  gestures.reset();
  running = false;
  setButton(false);
  if (wasActive) setStatus('핸드 트래킹 꺼짐');
}

function loop() {
  if (!running) return;
  rafId = requestAnimationFrame(loop);
  if (video.videoWidth === 0 || video.readyState < 2) return;
  if (video.currentTime === lastVideoTime) return;
  const nowMs = performance.now();
  if (nowMs - lastHandSeen > IDLE_AFTER_MS && nowMs - lastDetectAt < IDLE_INTERVAL_MS) return;
  lastVideoTime = video.currentTime;
  lastDetectAt = nowMs;
  // detectForVideo 는 단조 증가하는 타임스탬프가 필요하다.
  const ts = Math.max(performance.now(), lastTs + 1);
  lastTs = ts;
  try {
    const result = tracker.detect(video, ts);
    if (result?.landmarks?.length) lastHandSeen = nowMs;
    gestures.update(result, makeMapper(video), ts);
  } catch (err) {
    console.error('[holodesk] 추론 오류:', err);
  }
}

function waitForMetadata(v) {
  if (v.readyState >= 1 && v.videoWidth > 0) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const t = setTimeout(() => reject(new Error('카메라 응답 없음')), 10000);
    v.addEventListener('loadedmetadata', () => { clearTimeout(t); resolve(); }, { once: true });
  });
}

function cameraErrorText(err) {
  switch (err?.name) {
    case 'NotAllowedError':
    case 'SecurityError':
      return '카메라 권한이 거부됐어요. 브라우저 주소창의 카메라 설정을 허용해 주세요.';
    case 'NotFoundError':
    case 'OverconstrainedError':
      return '사용할 수 있는 카메라를 찾지 못했어요.';
    case 'NotReadableError':
      return '다른 앱이 카메라를 쓰고 있어요. 그 앱을 닫고 다시 시도하세요.';
    case 'NotSupportedError':
      return '이 브라우저에서는 카메라를 쓸 수 없어요. http://127.0.0.1:8765 로 열었는지 확인하세요.';
    default:
      return `카메라를 켜지 못했어요: ${err?.message ?? err}`;
  }
}

toggleBtn.addEventListener('click', () => (running || starting || stream ? stop() : start()));
Voice.bindTopbar(document.getElementById('mic-pill'), document.getElementById('mute'));
document.getElementById('help').addEventListener('click', () => document.body.classList.toggle('hint-on'));

// 터치 디버그(핀치 비율, 상태 기계, 히트 대상): ?debug=1 이거나 D 키
gestures.debug = new URLSearchParams(location.search).get('debug') === '1';
document.addEventListener('keydown', (e) => {
  if (e.code === 'KeyD' && !e.repeat && !e.metaKey && !e.ctrlKey && !e.altKey && !e.target.closest?.('input, textarea')) gestures.debug = !gestures.debug;
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') { Voice.stopSpeaking(); if (running || starting || stream) stop(); }
});
window.addEventListener('pagehide', stop);
document.addEventListener('visibilitychange', () => {
  // 탭을 떠나면 카메라를 끈다 (백그라운드에서 켜져 있지 않게).
  if (document.hidden && (running || starting || stream)) stop();
});

// 확장 지점(Stage 2/3): 콘솔이나 다른 모듈에서 접근.
window.holodesk = { setHands: (on) => { if (on && !(running || starting || stream)) start(); else if (!on && (running || starting || stream)) stop(); }, start, stop, panels: Panels, gestures, tracker };

// 디버그: ?debug=1 이면 합성 랜드마크로 제스처를 주입하는 window.holodesk.synth 를 붙인다 (카메라 불필요).
if (new URLSearchParams(location.search).get('debug') === '1') {
  import('./synth.js').then((m) => { window.holodesk.synth = m.makeSynth(gestures); });
}

// 하단 힌트: 처음 한 번만 10초 보이고, 이후엔 화면 아래 가운데에 마우스를 올릴 때만 보인다.
try {
  if (!localStorage.getItem('holodesk.hint.seen')) {
    document.body.classList.add('hint-on');
    setTimeout(() => { document.body.classList.remove('hint-on'); localStorage.setItem('holodesk.hint.seen', '1'); }, 10000);
  }
} catch (_) { /* 저장 불가면 힌트는 호버로만 */ }

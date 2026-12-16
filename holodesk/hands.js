// 자비스 Holodesk — MediaPipe 손 추적과 제스처(집기/이동/두 손 크기 조절).
// 모든 추론은 브라우저 안(WASM/WebGL)에서 돈다. 영상 프레임은 어디로도 보내지 않는다.

import * as Panels from './panels.js';
import { PressMachine, OneEuro2D, PINCH_ON, PINCH_OFF, pinchRatio } from './gesture.js';

// 고정 버전(0.10.14)을 vendor/ 에 같은 출처로 둔다. 해시는 vendor/SHA256SUMS.
// CSP(index.html)가 외부 스크립트를 막으므로 CDN 에서 직접 불러오지 않는다.
const TASKS_VISION_VERSION = '0.10.14';
const VENDOR = new URL(`./vendor/tasks-vision-${TASKS_VISION_VERSION}/`, import.meta.url);
const TASKS_VISION_URL = new URL('vision_bundle.mjs', VENDOR).href;
const WASM_BASE = new URL('wasm', VENDOR).href;
const MODEL_URL = new URL('./vendor/models/hand_landmarker.task', import.meta.url).href;

// 랜드마크 인덱스
const WRIST = 0, THUMB_TIP = 4, INDEX_TIP = 8, MIDDLE_MCP = 9;
const FINGERTIPS = [4, 8, 12, 16, 20];
const PRESS_FLASH_MS = 280;

// 집기 판정: 엄지-검지 거리 / 손 크기(손목-중지 MCP). 진입/해제 임계값을 달리 둬서 떨림 방지.
const RATIO_ALPHA = 0.5;   // 비율 EMA
const POINT_ALPHA = 0.45;  // 좌표 EMA (작을수록 더 부드럽고 느림)
const MAX_MISSING = 4;     // 이만큼 프레임 연속 안 보이면 손을 놓은 것으로 처리
const MATCH_FRAC = 0.3;    // 이전 프레임 손과 같은 손으로 볼 최대 거리(화면 짧은 변 비율)

let visionModule = null;

export class HandTracker {
  constructor() {
    this.landmarker = null;
    this._initP = null;
  }

  // 동시에 여러 번 불려도(시작→끄기→재시작) 로딩은 한 번만 한다.
  init(onStatus = () => {}) {
    this._onStatus = onStatus; // 진행 메시지는 가장 최근 호출자에게
    this._initP ??= this._load((msg) => this._onStatus(msg)).catch((err) => {
      this._initP = null;
      throw err;
    });
    return this._initP;
  }

  async _load(onStatus) {
    onStatus('손 추적 라이브러리 불러오는 중…');
    visionModule ??= await import(TASKS_VISION_URL);
    const { FilesetResolver, HandLandmarker } = visionModule;
    const fileset = await FilesetResolver.forVisionTasks(WASM_BASE);
    onStatus('손 추적 모델 불러오는 중…');
    const opts = (delegate) => ({
      baseOptions: { modelAssetPath: MODEL_URL, delegate },
      runningMode: 'VIDEO',
      numHands: 2,
      minHandDetectionConfidence: 0.5,
      minHandPresenceConfidence: 0.5,
      minTrackingConfidence: 0.5,
    });
    try {
      this.landmarker = await HandLandmarker.createFromOptions(fileset, opts('GPU'));
    } catch (err) {
      console.warn('[holodesk] GPU delegate 실패, CPU 로 재시도:', err);
      this.landmarker = await HandLandmarker.createFromOptions(fileset, opts('CPU'));
    }
  }

  detect(video, timestampMs) {
    if (!this.landmarker) return null;
    return this.landmarker.detectForVideo(video, timestampMs);
  }
}

/** object-fit: cover + 좌우 반전으로 그린 비디오에서 정규화 좌표 → 화면 px. */
export function makeMapper(video) {
  const vw = video.videoWidth, vh = video.videoHeight;
  const W = window.innerWidth, H = window.innerHeight;
  const scale = Math.max(W / vw, H / vh);
  const dw = vw * scale, dh = vh * scale;
  const ox = (W - dw) / 2, oy = (H - dh) / 2;
  return (lm) => ({ x: ox + (1 - lm.x) * dw, y: oy + lm.y * dh });
}

export class GestureEngine {
  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.tracks = [];          // { id, pt:{x,y}, tips:[{x,y}], ratio, pinching, missing, grab }
    this.nextId = 1;
    this.holdState = new Map(); // panelId → { sig, ...드래그/스케일 기준값 }
    this.lastEvents = [];
    this.debug = false;         // 터치 디버그: 핀치 비율, 상태, 히트 대상, 히트 좌표 표시
    this.onPinch = null;        // 확장 지점: (event) => void, event = { type:'down'|'up', x, y, panel }
    this.resize();
    window.addEventListener('resize', () => this.resize());
  }

  resize() {
    const dpr = window.devicePixelRatio || 1;
    this.canvas.width = Math.round(window.innerWidth * dpr);
    this.canvas.height = Math.round(window.innerHeight * dpr);
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  reset() {
    for (const t of this.tracks) { this.release(t); this.clearTouchHover(t); t.machine.reset(); }
    this.tracks = [];
    this.holdState.clear();
    Panels.setGrabbed(new Set());
    Panels.setHover(new Set());
    this.clear();
  }

  clear() { this.ctx.clearRect(0, 0, window.innerWidth, window.innerHeight); }

  /** @param result HandLandmarkerResult, @param map 정규화→화면 변환 */
  update(result, map, now = performance.now()) {
    this.now = now;
    const detections = (result?.landmarks ?? []).map((lms) => {
      const p = lms.map(map);
      const handSize = dist(p[WRIST], p[MIDDLE_MCP]) || 1;
      return {
        ratio: pinchRatio(p[THUMB_TIP], p[INDEX_TIP], p[WRIST], p[MIDDLE_MCP]),
        palm: p[MIDDLE_MCP],
        size: handSize,
        pt: mid(p[THUMB_TIP], p[INDEX_TIP]),
        tip: p[INDEX_TIP],
        tips: FINGERTIPS.map((i) => p[i]),
      };
    });

    this.matchTracks(detections);
    this.applyPinch();
    this.applyHolds();
    this.updateHover();
    this.updateTouchHover();
    this.draw();
    if (this.debug) this.drawDebug(); else this.hideDebug();
  }

  // 결과 배열 순서는 프레임마다 바뀔 수 있으므로, 이전 위치와 가장 가까운 손끼리 짝짓는다.
  matchTracks(dets) {
    const maxD = MATCH_FRAC * Math.min(window.innerWidth, window.innerHeight);
    const pairs = [];
    this.tracks.forEach((t, ti) => dets.forEach((d, di) => pairs.push({ ti, di, d: dist(t.pt, d.pt) })));
    pairs.sort((a, b) => a.d - b.d);
    const usedT = new Set(), usedD = new Set();
    for (const { ti, di, d } of pairs) {
      if (d > maxD || usedT.has(ti) || usedD.has(di)) continue;
      usedT.add(ti); usedD.add(di);
      const t = this.tracks[ti], det = dets[di];
      t.pt = lerpPt(t.pt, det.pt, POINT_ALPHA);
      t.tips = det.tips.map((p, i) => lerpPt(t.tips[i] ?? p, p, POINT_ALPHA));
      t.ratio = t.ratio + (det.ratio - t.ratio) * RATIO_ALPHA;
      t.tipF = t.tipFilter.filter(det.tip, this.now);
      t.palmF = lerpPt(t.palmF, det.palm, 0.5);
      t.size += (det.size - t.size) * 0.3;
      t.missing = 0;
    }
    // 사라진 손
    for (let i = this.tracks.length - 1; i >= 0; i--) {
      if (usedT.has(i)) continue;
      const t = this.tracks[i];
      if (++t.missing > MAX_MISSING) {
        this.release(t);
        this.clearTouchHover(t);
        t.machine.reset();
        this.tracks.splice(i, 1);
      }
    }
    // 새 손
    dets.forEach((det, di) => {
      if (usedD.has(di)) return;
      const tipFilter = new OneEuro2D();
      this.tracks.push({
        id: this.nextId++, pt: det.pt, tips: det.tips, ratio: det.ratio,
        pinching: false, missing: 0, grab: null,
        tipFilter, tipF: tipFilter.filter(det.tip, this.now), palmF: det.palm, size: det.size,
        machine: new PressMachine(), touchEl: null,
      });
    });
  }

  applyPinch() {
    for (const t of this.tracks) {
      if (t.missing > 0) continue; // 안 보이는 동안은 상태 유지
      // 핀치 on/off 히스테리시스(gesture.js PINCH_ON/OFF): 손 크기로 정규화한 비율 기준.
      let edge = null;
      if (!t.pinching && t.ratio < PINCH_ON) { t.pinching = true; edge = 'down'; }
      else if (t.pinching && t.ratio > PINCH_OFF) { t.pinching = false; edge = 'up'; }
      if (edge === 'down') this.onPinch?.({ type: 'down', x: t.pt.x, y: t.pt.y, panel: null });

      // 누르기/잡기 판정은 gesture.js 상태 기계가 한다.
      const events = t.machine.update({
        t: this.now, pinching: t.pinching, tip: t.tipF, palm: t.palmF, scale: t.size, targetAt: touchTargetAt,
      });
      for (const e of events) {
        this.lastEvents.unshift(`${(this.now / 1000).toFixed(1)} ${e.type}${e.via ? ':' + e.via : ''}`);
        this.lastEvents.length = Math.min(this.lastEvents.length, 4);
        if (e.type === 'grab') {
          const panel = Panels.hitTest(e.anchor.x, e.anchor.y) ?? Panels.hitTest(t.pt.x, t.pt.y);
          if (panel) { t.grab = panel; Panels.bringToFront(panel); }
        } else if (e.type === 'release') {
          this.release(t);
        } else if (e.type === 'press') {
          this.press(e);
        }
      }
      if (edge === 'up') {
        this.onPinch?.({ type: 'up', x: t.pt.x, y: t.pt.y, panel: t.grab?.id ?? null });
        this.release(t);
      }
    }
  }

  /** 터치 대상에 클릭을 보낸다. 마우스 클릭과 같은 핸들러를 쓴다. */
  press(e) {
    let el = e.target.key;
    if (!el?.isConnected) el = touchTargetAt(e.x, e.y)?.key; // 패널이 다시 그려졌으면 다시 찾는다
    if (!el) return;
    el.classList.add('touch-pressed');
    setTimeout(() => el.classList.remove('touch-pressed'), PRESS_FLASH_MS);
    if (e.via === 'dwell' && el.dataset.dwell === 'refresh') {   // 제목 위 긴 머물기 = 새로고침(접기가 아니다)
      el.dispatchEvent(new CustomEvent('holodesk-refresh'));
    } else {
      el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
    }
    this.onPress?.({ via: e.via, el });
  }

  updateTouchHover() {
    const hovered = new Set();
    for (const t of this.tracks) {
      if (t.missing > 0) { this.clearTouchHover(t); continue; }
      const tg = touchTargetAt(t.tipF.x, t.tipF.y);
      const el = tg?.key ?? null;
      if (t.touchEl && t.touchEl !== el) t.touchEl.classList.remove('touch-hover');
      t.touchEl = el;
      if (el) hovered.add(el);
    }
    hovered.forEach((el) => el.classList.add('touch-hover'));
  }

  clearTouchHover(t) {
    t.touchEl?.classList.remove('touch-hover');
    t.touchEl = null; // 호버 표시만 지운다. 상태 기계는 트랙이 사라질 때만 리셋(프레임 하나 놓쳐도 잡기 유지)
  }

  release(t) {
    if (t.grab) Panels.commitLayout(t.grab); // 옮기거나 크기를 바꾼 패널 위치를 기억
    t.pinching = false;
    t.grab = null;
  }

  // 패널별로 잡고 있는 손을 모아 이동(한 손) 또는 크기 조절(두 손)을 적용한다.
  // 잡은 손 구성이 바뀌면 기준값을 다시 잡아서 패널이 튀지 않게 한다.
  applyHolds() {
    const holders = new Map();
    for (const t of this.tracks) {
      // 잠깐 안 보이는 손은 제외: 오래된 좌표로 스케일이 튀지 않게 기준값을 바로 다시 잡는다.
      if (!t.grab || t.missing > 0) continue;
      if (!holders.has(t.grab.id)) holders.set(t.grab.id, { panel: t.grab, hands: [] });
      holders.get(t.grab.id).hands.push(t);
    }
    for (const id of this.holdState.keys()) if (!holders.has(id)) this.holdState.delete(id);

    for (const [id, { panel, hands }] of holders) {
      const [a, b] = hands;
      const sig = hands.map((h) => h.id).join(',');
      let st = this.holdState.get(id);
      if (!st || st.sig !== sig) {
        st = b
          ? { sig, d0: Math.max(dist(a.pt, b.pt), 1), s0: panel.s, m0: mid(a.pt, b.pt), c0: { x: panel.cx, y: panel.cy } }
          : { sig, off: { x: panel.cx - a.pt.x, y: panel.cy - a.pt.y } };
        this.holdState.set(id, st);
      }
      if (b) {
        const m = mid(a.pt, b.pt);
        // 두 손 크기 조절은 없앴다 (2026-12-06 사용자 요청). 두 손으로 잡으면 옮기기만 한다.
        Panels.moveTo(panel, st.c0.x + (m.x - st.m0.x), st.c0.y + (m.y - st.m0.y));
      } else {
        Panels.moveTo(panel, a.pt.x + st.off.x, a.pt.y + st.off.y);
      }
    }
    Panels.setGrabbed(new Set(holders.keys()));
  }

  updateHover() {
    const ids = new Set();
    for (const t of this.tracks) {
      if (t.grab || t.missing > 0) continue;
      const p = Panels.hitTest(t.pt.x, t.pt.y);
      if (p) ids.add(p.id);
    }
    Panels.setHover(ids);
  }

  /** 터치 디버그: 히트 테스트 좌표에 십자, 핀치 비율/상태/히트 대상을 글자로. */
  drawDebug() {
    const ctx = this.ctx;
    const el = this.dbgEl ??= (() => {
      const e = document.createElement('pre');
      e.id = 'touchdebug';
      document.body.appendChild(e);
      return e;
    })();
    el.style.display = 'block';
    const lines = [];
    for (const t of this.tracks) {
      if (t.missing > 0) { lines.push(`손 #${t.id}: 안 보임 (${t.missing}프레임)`); continue; }
      const anchor = t.machine.anchorAt(this.now - 120) ?? t.tipF;
      const describe = (x, y) => {
        const hit = document.elementFromPoint(x, y);
        const tg = hit?.closest?.('[data-touch]');
        return `${hit ? `${hit.tagName.toLowerCase()}${hit.className && typeof hit.className === 'string' ? '.' + hit.className.split(' ')[0] : ''}` : '없음'}${tg ? ` ⇒ [data-touch=${tg.dataset.touch}]` : ''}`;
      };
      const mv = t.machine.lastMoved;
      lines.push(
        `손 #${t.id}  비율 ${t.ratio.toFixed(2)}  (쥠 <${PINCH_ON}, 풂 >${PINCH_OFF})  핀치=${t.pinching ? '예' : '아니오'}  손크기 ${Math.round(t.size)}px`,
        `  상태 ${t.machine.state}${t.machine.state === 'pending' && mv ? `  손바닥 이동 ${Math.round(mv.moved)}/${Math.round(mv.limit)}px` : ''}  dwell ${(t.machine.dwellProgress * 100) | 0}%`,
        `  커서 (${Math.round(t.tipF.x)}, ${Math.round(t.tipF.y)}) → ${describe(t.tipF.x, t.tipF.y)}`,
        `  120ms 전 (${Math.round(anchor.x)}, ${Math.round(anchor.y)}) → ${describe(anchor.x, anchor.y)}`,
      );
      // 히트 좌표: 빨강 십자 = 지금 커서, 초록 십자 = 120ms 전(핀치 때 쓰는 지점), 파랑 점 = 손바닥
      const cross = (p, col) => { ctx.strokeStyle = col; ctx.lineWidth = 1.5; ctx.beginPath(); ctx.moveTo(p.x - 14, p.y); ctx.lineTo(p.x + 14, p.y); ctx.moveTo(p.x, p.y - 14); ctx.lineTo(p.x, p.y + 14); ctx.stroke(); };
      cross(t.tipF, '#ff4d6d'); cross(anchor, '#5cff8a');
      ctx.fillStyle = '#5c9dff'; ctx.beginPath(); ctx.arc(t.palmF.x, t.palmF.y, 5, 0, 7); ctx.fill();
    }
    lines.push(`최근 이벤트: ${this.lastEvents.join(' | ') || '없음'}`);
    const txt = lines.join('\n');
    if (el.textContent !== txt) el.textContent = txt;
  }

  hideDebug() { if (this.dbgEl) this.dbgEl.style.display = 'none'; }

  draw() {
    const ctx = this.ctx;
    this.clear();
    for (const t of this.tracks) {
      if (t.missing > 0) continue;
      ctx.globalAlpha = 0.9;
      // 손가락 끝 커서
      for (const [i, p] of t.tips.entries()) {
        const main = i <= 1; // 엄지, 검지
        ctx.beginPath();
        ctx.arc(p.x, p.y, main ? 6 : 3.5, 0, Math.PI * 2);
        ctx.fillStyle = main ? '#38f3ff' : 'rgba(56,243,255,0.55)';
        ctx.shadowColor = '#38f3ff';
        ctx.shadowBlur = main ? 12 : 4;
        ctx.fill();
      }
      ctx.shadowBlur = 0;
      // 에어터치 커서: 평활된 검지 끝. 터치 대상 위면 주황, 체류(dwell) 진행은 호 모양으로.
      const over = !!t.touchEl;
      ctx.beginPath();
      ctx.arc(t.tipF.x, t.tipF.y, 11, 0, Math.PI * 2);
      ctx.strokeStyle = over ? '#ffb547' : 'rgba(255,255,255,0.8)';
      ctx.lineWidth = over ? 3 : 1.5;
      ctx.stroke();
      const dp = t.machine.dwellProgress;
      if (dp > 0) {
        ctx.beginPath();
        ctx.arc(t.tipF.x, t.tipF.y, 18, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * dp);
        ctx.strokeStyle = '#ffb547';
        ctx.lineWidth = 3;
        ctx.stroke();
      }
      // 엄지-검지 연결선
      const [th, ix] = t.tips;
      ctx.beginPath();
      ctx.moveTo(th.x, th.y);
      ctx.lineTo(ix.x, ix.y);
      ctx.strokeStyle = t.pinching ? '#ffffff' : 'rgba(56,243,255,0.5)';
      ctx.lineWidth = t.pinching ? 2 : 1;
      ctx.stroke();
      // 집기 링: 비율이 임계값에 가까울수록 링이 채워진다
      const closeness = Math.max(0, Math.min(1, (PINCH_OFF + 0.2 - t.ratio) / (PINCH_OFF + 0.2 - PINCH_ON)));
      ctx.beginPath();
      ctx.arc(t.pt.x, t.pt.y, 14, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * closeness);
      ctx.strokeStyle = t.pinching ? '#ffffff' : '#38f3ff';
      ctx.lineWidth = 2;
      ctx.stroke();
      if (t.pinching) {
        ctx.beginPath();
        ctx.arc(t.pt.x, t.pt.y, 5, 0, Math.PI * 2);
        ctx.fillStyle = '#ffffff';
        ctx.fill();
      }
    }
    ctx.globalAlpha = 1;
  }
}

/** 화면 좌표 아래의 터치 대상. data-touch 요소, data-touch-dwell 이 있으면 체류 입력 허용. */
function touchTargetAt(x, y) {
  const el = document.elementFromPoint(x, y)?.closest?.('[data-touch]');
  return el ? { key: el, dwell: el.hasAttribute('data-touch-dwell') } : null;
}

function dist(a, b) { return Math.hypot(a.x - b.x, a.y - b.y); }
function mid(a, b) { return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 }; }
function lerpPt(a, b, k) { return { x: a.x + (b.x - a.x) * k, y: a.y + (b.y - a.y) * k }; }

// 작업 흐름 지도 코어: 그리기 없이 상태만 다룬다(노드 테스트 가능).
// 입력: tasks 이벤트(작업 노드), pulse 이벤트(도구 호출 한 번 = 자비스/작업 노드에서 정거장으로 가는 점).
// 펄스는 이름만 온다: 정거장 id + 결과(ok|deny|wait). 질의/경로/내용은 이 화면에 오지 않는다.

export const STATIONS = [
  { id: 'user', label: '사용자' }, { id: 'memory', label: '기억' }, { id: 'files', label: '파일' }, { id: 'web', label: '웹' },
  { id: 'mail', label: '메일·일정' }, { id: 'browser', label: '브라우저' }, { id: 'screen', label: '화면' }, { id: 'mac', label: 'Mac 제어' },
];
const IDS = new Set(STATIONS.map((s) => s.id));
const OUTCOMES = new Set(['ok', 'deny', 'wait']);
const LIVE = new Set(['running', 'queued', 'needs_confirm', 'awaiting_approval']);
const TASK_ID = /^t-\d{8}-\d{6}(-\d{1,3})?$/;

export const TRAVEL_S = 0.7;     // 점이 노드에서 정거장까지 가는 시간
export const FADE_S = { ok: 1.4, deny: 2.2 };
export const WAIT_S = 20;        // 승인 대기 깜박임이 다음 결과 없이 이어지는 최대 시간
export const MAX_PULSES = 60;

export class FlowState {
  constructor() {
    this.workers = new Map();                       // task id -> {id, label, private}
    this.pulses = [];                               // {actor, station, outcome, t0}
    this.stations = new Map(STATIONS.map((s) => [s.id, { kind: '', at: 0, waitUntil: 0 }]));
  }

  setTasks(tasks) {
    const keep = new Set();
    for (const t of Array.isArray(tasks) ? tasks : []) {
      if (!t || typeof t.id !== 'string' || !TASK_ID.test(t.id) || !LIVE.has(t.status)) continue;
      keep.add(t.id);
      const priv = t.private === true;
      this.workers.set(t.id, { id: t.id, private: priv, label: priv ? '비공개' : String(t.title || '작업').slice(0, 8), status: t.status });
    }
    for (const id of [...this.workers.keys()]) if (!keep.has(id)) this.workers.delete(id);
  }

  /** @returns {boolean} 받아들였나 */
  addPulse(ev, now) {
    if (!ev || !IDS.has(ev.station) || !OUTCOMES.has(ev.outcome)) return false;
    const actor = ev.actor === 'brain' ? 'brain' : (typeof ev.actor === 'string' && TASK_ID.test(ev.actor) ? ev.actor : null);
    if (!actor) return false;
    if (actor !== 'brain' && !this.workers.has(actor)) this.workers.set(actor, { id: actor, private: true, label: '작업', status: 'running' });   // 작업 목록보다 펄스가 먼저 온 경우
    this.pulses.push({ actor, station: ev.station, outcome: ev.outcome, t0: now });
    if (this.pulses.length > MAX_PULSES) this.pulses.splice(0, this.pulses.length - MAX_PULSES);
    return true;
  }

  /** 시간을 진행시킨다: 도착한 점은 정거장 상태로 바뀌고 지나간 점은 지운다. */
  update(now) {
    this.pulses = this.pulses.filter((p) => {
      if (now - p.t0 < TRAVEL_S) return true;
      const st = this.stations.get(p.station);
      st.kind = p.outcome;
      st.at = p.t0 + TRAVEL_S;
      st.waitUntil = p.outcome === 'wait' ? st.at + WAIT_S : 0;      // 결과가 오면 대기 표시는 끝난다
      return false;
    });
  }

  /** 정거장을 칠할 때 쓰는 값: {kind, glow 0..1, blink: 승인 대기 중 깜박임 켜짐 여부} */
  look(id, now) {
    const st = this.stations.get(id);
    if (!st || !st.kind) return { kind: '', glow: 0, blink: false };
    if (st.kind === 'wait') {
      if (now >= st.waitUntil) return { kind: '', glow: 0, blink: false };
      return { kind: 'wait', glow: 1, blink: Math.floor((now - st.at) / 0.4) % 2 === 0 };
    }
    const k = (now - st.at) / FADE_S[st.kind];
    return k >= 1 ? { kind: '', glow: 0, blink: false } : { kind: st.kind, glow: 1 - k, blink: false };
  }

  /** 지금 다시 그려야 하나: 움직이는 점, 사라지는 불빛, 깜박임이 없으면 false(루프를 멈춘다: 한가할 때 CPU 0). */
  active(now) {
    if (this.pulses.length) return true;
    for (const id of IDS) if (this.look(id, now).kind) return true;
    return false;
  }
}

/** 노드 좌표(논리 해상도 w x h). 가운데 자비스, 가장자리 타원에 정거장 8개(사용자이 맨 위), 안쪽 고리에 작업 노드. */
export function layout(w, h, workerIds) {
  const cx = w / 2, cy = h / 2;
  const rx = w * 0.4, ry = h * 0.38;
  const stations = {};
  STATIONS.forEach((s, i) => {
    const a = -Math.PI / 2 + (i * 2 * Math.PI) / STATIONS.length;
    stations[s.id] = { x: Math.round(cx + rx * Math.cos(a)), y: Math.round(cy + ry * Math.sin(a)) };
  });
  const workers = {};
  const n = workerIds.length;
  workerIds.forEach((id, i) => {
    const a = Math.PI / 2 + (i * 2 * Math.PI) / Math.max(n, 1) + Math.PI / n;
    workers[id] = { x: Math.round(cx + w * 0.17 * Math.cos(a)), y: Math.round(cy + h * 0.2 * Math.sin(a)) };
  });
  return { center: { x: Math.round(cx), y: Math.round(cy) }, stations, workers };
}

/** 점의 위치: from -> to 를 진행률 k(0..1)로. */
export function along(from, to, k) {
  const c = Math.max(0, Math.min(1, k));
  return { x: Math.round(from.x + (to.x - from.x) * c), y: Math.round(from.y + (to.y - from.y) * c) };
}

// 자비스 Holodesk — 에어터치 제스처 상태 기계 (순수 JS, DOM 없음).
// node --test holodesk/test/gesture.test.mjs 로 검증한다.
//
// 누르기(press)와 잡기(grab)의 구분:
//   - 터치 대상([data-touch]) 위에서 핀치 시작 → 보류(pending).
//       손바닥(중지 뿌리)이 손 크기의 0.4배 안에서만 움직인 채 놓았다 → press (쥐고 있던 시간은 1.2초까지 허용).
//       손바닥이 그보다 더 움직였거나 1.2초 넘게 쥐고 있었다 → grab (패널 이동으로 넘어감).
//       움직임을 손끝이 아니라 손바닥으로 재는 이유: 핀치할 때 검지 끝은 손 크기의 절반 가까이 움직인다.
//   - 터치 대상이 아닌 곳에서 핀치 시작 → 바로 grab (기존 동작 그대로).
//   - 60 ms(약 2프레임) 미만의 핀치는 노이즈로 보고 버린다(디바운스). press 직후 250 ms 는 재입력 무시.
//   - 대기 중(핀치 아님) 손가락 끝이 dwell 허용 대상 위에 900 ms 머물면 press(via:'dwell').

// 핀치 판정: 엄지-검지 거리 / 손 크기(손목-중지 뿌리). 손 크기로 나누므로 손이 멀거나 가까워도 같은 값.
export const PINCH_ON = 0.35;
export const PINCH_OFF = 0.50;

export function pinchRatio(thumb, index, wrist, mcp) {
  return Math.hypot(thumb.x - index.x, thumb.y - index.y) / (Math.hypot(wrist.x - mcp.x, wrist.y - mcp.y) || 1);
}

/** 히스테리시스: ON 아래로 내려가야 쥠, OFF 위로 올라가야 풂. 그 사이에서는 상태 유지. */
export class PinchHysteresis {
  constructor(on = PINCH_ON, off = PINCH_OFF) { this.on = on; this.off = off; this.pinching = false; }
  update(ratio) {
    if (!this.pinching && ratio < this.on) this.pinching = true;
    else if (this.pinching && ratio > this.off) this.pinching = false;
    return this.pinching;
  }
}

export const CFG = Object.freeze({
  PRESS_MAX_MS: 1200,   // 이 안에 제자리에서 놓으면 press
  PRESS_MIN_MS: 60,
  MOVE_PX: 30,          // 손 크기를 모를 때의 이동 한계
  MOVE_FRAC: 0.4,       // 손 크기(px)에 대한 비율
  MOVE_MIN_PX: 24,
  COOLDOWN_MS: 250,
  ANCHOR_LAG_MS: 120,   // 핀치 시작 직전 위치로 대상을 정한다(핀치하는 동안 끝점이 흔들리므로)
  DWELL_MS: 900,
  DWELL_RADIUS_PX: 40,
  DWELL_REARM_MS: 1500,
  HISTORY_MS: 500,
});

/** One Euro 필터(Casiez 2012). 느리게 움직일 땐 강하게 평활, 빠르면 지연을 줄인다. 단위: t=ms, 값=px. */
export class OneEuro {
  constructor({ minCutoff = 1.0, beta = 0.015, dCutoff = 1.0 } = {}) {
    this.minCutoff = minCutoff;
    this.beta = beta;
    this.dCutoff = dCutoff;
    this.reset();
  }

  reset() { this.x = null; this.dx = 0; this.t = null; }

  static alpha(cutoff, dtSec) {
    const tau = 1 / (2 * Math.PI * cutoff);
    return 1 / (1 + tau / dtSec);
  }

  filter(value, tMs) {
    if (this.x === null) { this.x = value; this.t = tMs; return value; }
    const dt = Math.max((tMs - this.t) / 1000, 1e-3);
    this.t = tMs;
    const rawD = (value - this.x) / dt;
    this.dx += OneEuro.alpha(this.dCutoff, dt) * (rawD - this.dx);
    const cutoff = this.minCutoff + this.beta * Math.abs(this.dx);
    this.x += OneEuro.alpha(cutoff, dt) * (value - this.x);
    return this.x;
  }
}

/** 2D 점용 래퍼. */
export class OneEuro2D {
  constructor(opts) { this.fx = new OneEuro(opts); this.fy = new OneEuro(opts); }
  reset() { this.fx.reset(); this.fy.reset(); }
  filter(p, t) { return { x: this.fx.filter(p.x, t), y: this.fy.filter(p.y, t) }; }
}

const dist = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);

/**
 * 손 하나당 하나. 매 프레임 update() 를 부르면 이벤트 배열을 돌려준다.
 *   { type:'press', target, via:'pinch'|'dwell', x, y }
 *   { type:'grab', anchor }  — 엔진이 패널 잡기를 시작해도 된다
 *   { type:'release' }   — 잡기 끝
 * targetAt(x, y) → { key, dwell?:boolean } | null
 */
export class PressMachine {
  constructor(cfg = {}) {
    this.cfg = { ...CFG, ...cfg };
    this.state = 'idle';        // idle | pending | grabbing
    this.hist = [];
    this.down = null;           // { t, anchor, target }
    this.lastPressT = -Infinity;
    this.dwell = null;          // { key, t0, p0 }
    this.dwellBlock = null;     // { key, until }
  }

  /** 0..1, 링 그리기용. */
  get dwellProgress() {
    return this.dwell ? Math.min(1, this.dwell.progress ?? 0) : 0;
  }

  reset() {
    this.state = 'idle'; this.hist = []; this.down = null; this.dwell = null;
  }

  update({ t, pinching, tip, palm, scale, targetAt }) {
    const c = this.cfg;
    const out = [];
    this.hist.push({ t, p: tip, q: palm ?? tip });
    while (this.hist.length > 1 && t - this.hist[0].t > c.HISTORY_MS) this.hist.shift();

    if (this.state === 'idle') {
      if (pinching) {
        this.dwell = null;
        if (t - this.lastPressT < c.COOLDOWN_MS) return out; // 디바운스: 누른 직후 무시(손은 여전히 핀치 중)
        const anchor = this.anchorAt(t - c.ANCHOR_LAG_MS);
        const target = targetAt(anchor.x, anchor.y);
        if (target) {
          this.state = 'pending';
          this.down = { t, anchor, target, palm0: this.anchorAt(t - c.ANCHOR_LAG_MS, 'q'), limit: scale ? Math.max(c.MOVE_MIN_PX, c.MOVE_FRAC * scale) : c.MOVE_PX };
        } else {
          this.state = 'grabbing';
          out.push({ type: 'grab', anchor });
        }
      } else {
        this.updateDwell(t, tip, targetAt, out);
      }
      return out;
    }

    if (this.state === 'pending') {
      const { t: t0, anchor, target, palm0, limit } = this.down;
      const dt = t - t0;
      const moved = dist(palm ?? tip, palm0);     // 손끝이 아니라 손바닥의 이동
      this.lastMoved = { moved, limit };
      if (!pinching) {
        this.state = 'idle';
        this.down = null;
        if (dt >= c.PRESS_MIN_MS && dt <= c.PRESS_MAX_MS && moved <= limit) {
          this.lastPressT = t;
          out.push({ type: 'press', target, via: 'pinch', x: anchor.x, y: anchor.y });
        }
      } else if (dt > c.PRESS_MAX_MS || moved > limit) {
        this.state = 'grabbing';
        this.down = null;
        out.push({ type: 'grab', anchor });
      }
      return out;
    }

    // grabbing
    if (!pinching) {
      this.state = 'idle';
      out.push({ type: 'release' });
    }
    return out;
  }

  anchorAt(tt, key = 'p') {
    let best = this.hist[0];
    for (const h of this.hist) { if (h.t <= tt) best = h; else break; }
    return best[key];
  }

  updateDwell(t, tip, targetAt, out) {
    const c = this.cfg;
    const tg = targetAt(tip.x, tip.y);
    const key = tg?.dwell ? tg.key : null;
    if (this.dwellBlock && (key !== this.dwellBlock.key || t >= this.dwellBlock.until)) this.dwellBlock = null;
    if (!key || this.dwellBlock) { this.dwell = null; return; }
    if (!this.dwell || this.dwell.key !== key || dist(tip, this.dwell.p0) > c.DWELL_RADIUS_PX) {
      this.dwell = { key, t0: t, p0: tip, progress: 0 };
      return;
    }
    this.dwell.progress = (t - this.dwell.t0) / c.DWELL_MS;
    if (t - this.dwell.t0 >= c.DWELL_MS) {
      this.lastPressT = t;
      this.dwellBlock = { key, until: t + c.DWELL_REARM_MS };
      this.dwell = null;
      out.push({ type: 'press', target: tg, via: 'dwell', x: tip.x, y: tip.y });
    }
  }
}

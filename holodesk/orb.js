// 자비스 코어 — 화면 중앙의 히어로 오브(canvas 2D). 외부 라이브러리 없음.
// GPU 부담을 줄이려고: 최대 340 px 캔버스, rAF 를 프레임 간격으로 제한(말하는 중 30fps, 대기 12fps),
// 탭이 가려지면 멈추고, prefers-reduced-motion 이면 상태/음량이 바뀔 때만 다시 그린다.

const COLORS = {
  cyan: [94, 231, 240], amber: [255, 181, 71], white: [255, 255, 255],
  grey: [120, 150, 158], danger: [255, 122, 133],
};
const SIZE = 128;
const reduced = matchMedia('(prefers-reduced-motion: reduce)');

export class Orb {
  /** size: CSS px. 그리기 좌표는 항상 128 단위이고 size/128 배로 확대한다. */
  constructor(canvas, size = SIZE) {
    this.cv = canvas;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    canvas.width = Math.round(size * dpr);
    canvas.height = Math.round(size * dpr);
    canvas.style.width = `${size}px`;
    canvas.style.height = `${size}px`;
    this.ctx = canvas.getContext('2d');
    this.ctx.scale((dpr * size) / SIZE, (dpr * size) / SIZE);
    this.state = 'idle';
    this.target = 0;     // 목표 음량(0..1)
    this.level = 0;      // 부드럽게 따라가는 음량
    this.t0 = performance.now();
    this.heardAt = -1e9;
    this.raf = 0;
    this.last = 0;
    this.dirty = true;
    this.window = false;   // 호출어 없이 듣는 창이 열려 있음
    this.extras = [];      // 같은 rAF 루프에서 그릴 것들(대화 날개)
    document.addEventListener('visibilitychange', () => (document.hidden ? this.halt() : this.kick()));
    reduced.addEventListener?.('change', () => this.kick());
    this.kick();
  }

  setState(s) {
    if (s === this.state) return;
    this.state = s;
    if (s === 'heard') this.heardAt = performance.now();
    this.dirty = true;
    this.kick();
  }

  /** 후속 대화 창: 호출어 없이 모든 말이 brain 으로 간다 -> 눈에 띄는 흰 점선 고리로 알린다. */
  setWindow(on) {
    if (on === this.window) return;
    this.window = on;
    this.dirty = true;
    this.kick();
  }

  setLevel(v) {
    this.target = Math.max(0, Math.min(1, v));
    if (reduced.matches || this.extras.some((x) => x.visible)) { if (reduced.matches) this.dirty = true; this.kick(); }
  }

  /** 정지 상태(음소거 등)는 한 번만 그리고 멈춘다. */
  get animated() {
    return !reduced.matches && (this.extras.some((x) => x.visible) || !['muted', 'paused-call', 'unavailable', 'offline', 'off'].includes(this.state));
  }

  kick() {
    if (this.raf || document.hidden) return;
    this.raf = requestAnimationFrame((t) => this.frame(t));
  }

  halt() { cancelAnimationFrame(this.raf); this.raf = 0; }

  frame(ts) {
    this.raf = 0;
    const fps = this.state === 'idle' ? 12 : 30;
    if (ts - this.last >= 1000 / fps - 2 || this.dirty) {
      this.last = ts;
      this.level += (this.target - this.level) * 0.35;
      if (!this.animated) this.level = this.target * (reduced.matches ? 1 : 0);
      const t = (ts - this.t0) / 1000;
      this.draw(t);
      for (const x of this.extras) x.draw(t);
      this.dirty = false;
    }
    if (this.animated) this.kick();
  }

  color() {
    switch (this.state) {
      case 'speaking': return COLORS.amber;
      case 'heard': return COLORS.white;
      case 'muted': case 'paused-call': case 'offline': case 'off': return COLORS.grey;
      case 'unavailable': return COLORS.amber;
      default: return COLORS.cyan;
    }
  }

  draw(t) {
    const c = this.ctx, s = this.state, lv = this.level;
    const col = this.color();
    const rgba = (a) => `rgba(${col[0]},${col[1]},${col[2]},${a})`;
    const cx = SIZE / 2, cy = SIZE / 2;
    const dead = ['muted', 'paused-call', 'unavailable', 'offline', 'off'].includes(s);
    c.clearRect(0, 0, SIZE, SIZE);

    // 바깥 후광
    const halo = c.createRadialGradient(cx, cy, 8, cx, cy, 62);
    halo.addColorStop(0, rgba(dead ? 0.1 : 0.28 + lv * 0.25));
    halo.addColorStop(1, rgba(0));
    c.fillStyle = halo;
    c.beginPath(); c.arc(cx, cy, 62, 0, 7); c.fill();

    // 방사형 스파이크(음량 반응): 마이크(듣는 중) 또는 TTS(말하는 중) 음량이 각 스파이크로 퍼진다
    const N = 72;
    if (!this.spikes) this.spikes = new Float32Array(N);
    const active = !dead && (s === 'listening' || s === 'speaking');
    for (let i = 0; i < N; i++) {
      const noise = 0.5 + 0.5 * Math.sin(i * 2.399 + t * 11) * Math.sin(i * 0.7 - t * 6.3);
      const want = active ? lv * (0.3 + 0.7 * noise) : (dead ? 0 : 0.04 + 0.03 * Math.sin(i * 0.5 + t));
      const k = want > this.spikes[i] ? 0.55 : 0.18;
      this.spikes[i] += (want - this.spikes[i]) * k;
      const a = (i / N) * Math.PI * 2 - Math.PI / 2;
      const r0 = 52, r1 = r0 + 1.5 + this.spikes[i] * 9.5;
      c.lineWidth = 1.4;
      c.strokeStyle = rgba(dead ? 0.15 : 0.35 + this.spikes[i] * 0.65);
      c.beginPath();
      c.moveTo(cx + Math.cos(a) * r0, cy + Math.sin(a) * r0);
      c.lineTo(cx + Math.cos(a) * r1, cy + Math.sin(a) * r1);
      c.stroke();
    }

    // 바깥 눈금 고리: 천천히 회전
    const rot = t * 0.05;
    for (let i = 0; i < 90; i++) {
      const a = rot + (i / 90) * Math.PI * 2;
      const len = i % 5 === 0 ? 4 : 2;
      c.lineWidth = 1;
      c.strokeStyle = rgba(dead ? 0.15 : i % 5 === 0 ? 0.55 : 0.28);
      c.beginPath();
      c.moveTo(cx + Math.cos(a) * 46, cy + Math.sin(a) * 46);
      c.lineTo(cx + Math.cos(a) * (46 + len), cy + Math.sin(a) * (46 + len));
      c.stroke();
    }

    // 중간 분절 호 고리: 반대 방향으로 회전, 생각 중엔 빠르게
    const rot2 = -t * (s === 'thinking' ? 1.5 : 0.22);
    c.lineWidth = 2.2;
    c.lineCap = 'round';
    for (let k = 0; k < 6; k++) {
      const a0 = rot2 + k * (Math.PI / 3);
      c.strokeStyle = rgba(dead ? 0.2 : s === 'thinking' ? 0.9 : 0.55);
      c.beginPath(); c.arc(cx, cy, 36, a0, a0 + Math.PI / 3 - 0.35); c.stroke();
    }
    c.lineCap = 'butt';

    // 안쪽 얇은 고리 + 코어
    c.lineWidth = 1;
    c.strokeStyle = rgba(dead ? 0.3 : 0.5 + lv * 0.4);
    c.beginPath(); c.arc(cx, cy, 27 + (dead ? 0 : lv * 3), 0, 7); c.stroke();
    const breath = s === 'idle' ? 1.6 * Math.sin(t * 1.1) : 0;
    const r = dead ? 9 : 13 + breath + lv * 9 + (s === 'thinking' ? 1.5 * Math.sin(t * 5) : 0);
    const g = c.createRadialGradient(cx, cy, 0, cx, cy, r * 2.2);
    g.addColorStop(0, rgba(dead ? 0.55 : 1));
    g.addColorStop(0.35, rgba(dead ? 0.25 : 0.55));
    g.addColorStop(1, rgba(0));
    c.fillStyle = g;
    c.beginPath(); c.arc(cx, cy, r * 2.2, 0, 7); c.fill();
    c.fillStyle = `rgba(255,255,255,${dead ? 0.35 : 0.85})`;
    c.beginPath(); c.arc(cx, cy, r * 0.42, 0, 7); c.fill();

    if (this.window && !dead) {
      c.save();
      c.setLineDash([3, 4]);
      c.lineWidth = 1.8;
      c.strokeStyle = `rgba(255,255,255,${0.55 + 0.25 * Math.sin(t * 3)})`;
      c.translate(cx, cy); c.rotate(-t * 0.3);
      c.beginPath(); c.arc(0, 0, 60.5, 0, 7); c.stroke();
      c.restore();
    }

    // 호출어 인식: 퍼져 나가는 흰 고리
    const since = (performance.now() - this.heardAt) / 1000;
    if (since < 0.9) {
      c.lineWidth = 2;
      c.strokeStyle = `rgba(255,255,255,${0.85 * (1 - since / 0.9)})`;
      c.beginPath(); c.arc(cx, cy, 20 + since * 42, 0, 7); c.stroke();
    }

    // 음소거: 사선, 통화 중: 일시정지 막대
    if (s === 'muted') {
      c.lineWidth = 3; c.strokeStyle = `rgba(${COLORS.danger.join(',')},0.9)`;
      c.beginPath(); c.moveTo(cx - 22, cy + 22); c.lineTo(cx + 22, cy - 22); c.stroke();
    } else if (s === 'paused-call') {
      c.fillStyle = `rgba(${COLORS.amber.join(',')},0.9)`;
      c.fillRect(cx - 8, cy - 10, 5, 20); c.fillRect(cx + 3, cy - 10, 5, 20);
    }
  }
}

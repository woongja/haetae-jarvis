import test from 'node:test';
import assert from 'node:assert/strict';
import { PressMachine, OneEuro, CFG, PinchHysteresis, pinchRatio, PINCH_ON, PINCH_OFF } from '../gesture.js';

const BTN = { x0: 100, y0: 100, x1: 200, y1: 160 };
const targetAt = (x, y) => (x >= BTN.x0 && x <= BTN.x1 && y >= BTN.y0 && y <= BTN.y1
  ? { key: 'btn', dwell: false } : null);
const dwellAt = (x, y) => (targetAt(x, y) ? { key: 'btn', dwell: true } : null);

// 30 fps 시뮬레이션. steps = [{ms, pinching, tip}] 구간을 프레임으로 펼친다.
function run(m, segs, tAt = targetAt, t0 = 1000) {
  const ev = [];
  let t = t0;
  for (const s of segs) {
    const n = Math.max(1, Math.round(s.ms / 33));
    for (let i = 0; i < n; i++) {
      const tip = typeof s.tip === 'function' ? s.tip(i / n) : s.tip;
      const palm = typeof s.palm === 'function' ? s.palm(i / n) : s.palm;
      ev.push(...m.update({ t, pinching: s.pinching, tip, palm, scale: s.scale, targetAt: tAt }).map((e) => ({ ...e, t })));
      t += 33;
    }
  }
  return ev;
}
const on = { x: 150, y: 130 };

test('quick pinch-release on target = press', () => {
  const ev = run(new PressMachine(), [{ ms: 100, pinching: false, tip: on }, { ms: 130, pinching: true, tip: on }, { ms: 100, pinching: false, tip: on }]);
  assert.equal(ev.filter((e) => e.type === 'press').length, 1);
  assert.equal(ev.filter((e) => e.type === 'grab').length, 0);
  assert.equal(ev.find((e) => e.type === 'press').target.key, 'btn');
});

test('very long hold (> 1.2 s) on target = grab, no press', () => {
  const ev = run(new PressMachine(), [{ ms: 1500, pinching: true, tip: on }, { ms: 100, pinching: false, tip: on }]);
  assert.equal(ev.filter((e) => e.type === 'press').length, 0);
  assert.deepEqual(ev.map((e) => e.type), ['grab', 'release']);
});

test('pinch then move > 30 px = grab, no press', () => {
  const ev = run(new PressMachine(), [
    { ms: 100, pinching: true, tip: on },
    { ms: 200, pinching: true, tip: (f) => ({ x: on.x + 80 * f, y: on.y }) },
    { ms: 100, pinching: false, tip: { x: on.x + 80, y: on.y } }]);
  assert.deepEqual(ev.map((e) => e.type), ['grab', 'release']);
});

test('pinch off target = immediate grab (old behaviour)', () => {
  const ev = run(new PressMachine(), [{ ms: 66, pinching: true, tip: { x: 500, y: 500 } }, { ms: 66, pinching: false, tip: { x: 500, y: 500 } }]);
  assert.deepEqual(ev.map((e) => e.type), ['grab', 'release']);
});

test('debounce: 1-frame pinch blip does nothing', () => {
  const m = new PressMachine();
  const ev = run(m, [{ ms: 66, pinching: false, tip: on }, { ms: 1, pinching: true, tip: on }, { ms: 66, pinching: false, tip: on }]);
  assert.equal(ev.length, 0);
});

test('pinch motion of the fingertip does not shift the target (anchor lag)', () => {
  // 손가락 끝이 핀치하며 버튼 밖으로 25 px 미끄러져도, 핀치 직전 위치(버튼 안)로 판정한다.
  const m = new PressMachine();
  const ev = run(m, [
    { ms: 300, pinching: false, tip: { x: 190, y: 130 } },
    { ms: 130, pinching: true, tip: { x: 215, y: 130 } },
    { ms: 66, pinching: false, tip: { x: 215, y: 130 } }]);
  assert.equal(ev.filter((e) => e.type === 'press').length, 1);
});

test('cooldown: second quick pinch within 250 ms is ignored', () => {
  const ev = run(new PressMachine(), [
    { ms: 100, pinching: true, tip: on }, { ms: 66, pinching: false, tip: on },
    { ms: 66, pinching: true, tip: on }, { ms: 66, pinching: false, tip: on }]);
  assert.equal(ev.filter((e) => e.type === 'press').length, 1);
});

test('dwell presses after 900 ms on a dwell target, once', () => {
  const m = new PressMachine();
  const ev = run(m, [{ ms: 2000, pinching: false, tip: on }], dwellAt);
  const p = ev.filter((e) => e.type === 'press');
  assert.equal(p.length, 1);
  assert.equal(p[0].via, 'dwell');
});

test('dwell re-arms after leaving the target', () => {
  const m = new PressMachine();
  const ev = run(m, [
    { ms: 1200, pinching: false, tip: on }, { ms: 200, pinching: false, tip: { x: 600, y: 600 } },
    { ms: 1200, pinching: false, tip: on }], dwellAt);
  assert.equal(ev.filter((e) => e.type === 'press').length, 2);
});

test('no dwell on non-dwell target (destructive actions need a pinch)', () => {
  const ev = run(new PressMachine(), [{ ms: 3000, pinching: false, tip: on }]);
  assert.equal(ev.length, 0);
});

test('dwell resets if finger drifts > radius', () => {
  const ev = run(new PressMachine(), [{ ms: 1500, pinching: false, tip: (f) => ({ x: 110 + 80 * f, y: 130 }) }], dwellAt);
  assert.equal(ev.length, 0);
});

test('OneEuro cuts jitter but follows a real move', () => {
  const f = new OneEuro();
  let seed = 7;
  const rnd = () => ((seed = (seed * 16807) % 2147483647) / 2147483647 - 0.5) * 8; // ±4 px
  let rawVar = 0, outVar = 0, n = 0;
  for (let i = 0; i < 90; i++) {
    const v = 300 + rnd();
    const o = f.filter(v, i * 33);
    if (i > 15) { rawVar += (v - 300) ** 2; outVar += (o - 300) ** 2; n++; }
  }
  assert.ok(outVar / n < 0.4 * (rawVar / n), `jitter ${Math.sqrt(outVar / n)} vs ${Math.sqrt(rawVar / n)}`);
  // 빠른 이동: 0.5초 안에 300 px 이동하면 90% 이상 따라간다
  const g = new OneEuro();
  let o = 0;
  for (let i = 0; i <= 15; i++) o = g.filter(i * 20, i * 33);
  assert.ok(o > 0.85 * 300, `lag: ${o}`);
});

test('dropped frame mid-grab does not turn the release into a press', () => {
  const m = new PressMachine();
  // 엔진은 손이 안 보이는 프레임엔 update 를 부르지 않는다 -> 시간 공백만 생긴다.
  const ev = run(m, [{ ms: 1500, pinching: true, tip: on }]);
  const ev2 = run(m, [{ ms: 100, pinching: true, tip: on }, { ms: 100, pinching: false, tip: on }], targetAt, 1000 + 1500 + 66);
  assert.deepEqual([...ev, ...ev2].map((e) => e.type), ['grab', 'release']);
});

// ---- 실제 손에서 에어터치가 안 눌리던 문제: 핀치할 때 검지 끝이 크게 움직여도 손바닥이 제자리면 press 여야 한다
test('fingertip travels 70 px while pinching but the palm stays: still a press (not a grab)', () => {
  const palm = { x: 150, y: 330 };                    // 손바닥(중지 뿌리)은 제자리
  const ev = run(new PressMachine(), [
    { ms: 300, pinching: false, tip: on, palm, scale: 200 },
    { ms: 150, pinching: true, tip: (f) => ({ x: on.x - 70 * f, y: on.y + 30 * f }), palm, scale: 200 },   // 검지가 엄지 쪽으로 70 px
    { ms: 100, pinching: false, tip: { x: on.x - 70, y: on.y + 30 }, palm, scale: 200 }]);
  assert.deepEqual(ev.map((e) => e.type), ['press']);
});

test('slow deliberate tap (hold 800 ms, still hand) is a press', () => {
  const palm = { x: 150, y: 330 };
  const ev = run(new PressMachine(), [
    { ms: 300, pinching: false, tip: on, palm, scale: 200 }, { ms: 800, pinching: true, tip: on, palm, scale: 200 },
    { ms: 100, pinching: false, tip: on, palm, scale: 200 }]);
  assert.deepEqual(ev.map((e) => e.type), ['press']);
});

test('palm travel beyond 0.4 x hand size while pinched = grab', () => {
  const palm0 = { x: 150, y: 330 };
  const ev = run(new PressMachine(), [
    { ms: 300, pinching: false, tip: on, palm: palm0, scale: 200 },
    { ms: 100, pinching: true, tip: on, palm: palm0, scale: 200 },
    { ms: 300, pinching: true, tip: (f) => ({ x: on.x + 120 * f, y: on.y }), palm: (f) => ({ x: palm0.x + 120 * f, y: palm0.y }), scale: 200 },
    { ms: 100, pinching: false, tip: { x: on.x + 120, y: on.y }, palm: { x: palm0.x + 120, y: palm0.y }, scale: 200 }]);
  assert.deepEqual(ev.map((e) => e.type), ['grab', 'release']);
});

test('pinch ratio is normalised by hand size (same hand at 2x distance = same ratio)', () => {
  const hand = (k) => ({ thumb: { x: 100 * k, y: 100 * k }, index: { x: 130 * k, y: 100 * k }, wrist: { x: 100 * k, y: 300 * k }, mcp: { x: 100 * k, y: 200 * k } });
  const a = hand(1), b = hand(2.5);
  const ra = pinchRatio(a.thumb, a.index, a.wrist, a.mcp), rb = pinchRatio(b.thumb, b.index, b.wrist, b.mcp);
  assert.ok(Math.abs(ra - 0.3) < 1e-9); assert.ok(Math.abs(ra - rb) < 1e-9);
});

test('pinch hysteresis: on < 0.35, off > 0.50, holds in between, no chatter', () => {
  const h = new PinchHysteresis();
  assert.equal(PINCH_ON, 0.35); assert.equal(PINCH_OFF, 0.5);
  const seq = [0.6, 0.45, 0.34, 0.4, 0.49, 0.45, 0.51, 0.45, 0.36, 0.4];
  const out = seq.map((r) => h.update(r));
  assert.deepEqual(out, [false, false, true, true, true, true, false, false, false, false]);
});

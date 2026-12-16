// 디버그 전용(?debug=1): 합성 손 랜드마크를 GestureEngine.update 에 주입한다. 카메라 없이 누르기/잡기를 검증.
// 시간은 가짜 시계로 33 ms 씩 진행하므로 실제로 기다리지 않는다.

const HAND = 100; // 손목-중지 MCP 거리(px). ratio 100% = 엄지-검지 거리가 100 px.

export function makeSynth(engine) {
  let t = performance.now();
  let tip = { x: 20, y: 20 };
  let ratio = 1;
  const log = [];
  engine.onPress = (e) => log.push({ press: e.via, label: e.el.dataset.touch, key: e.el.dataset.key ?? null });

  const pm0 = () => { const p = palmOverride ?? { x: tip.x, y: tip.y + HAND }; return { x: p.x, y: p.y + HAND }; };
  const W = () => window.innerWidth, H = () => window.innerHeight;
  const map = (lm) => ({ x: lm.x * W(), y: lm.y * H() });

  let palmOverride = null;
  function frame(newTip, newRatio) {
    tip = newTip ?? tip;
    ratio = newRatio ?? ratio;
    const pts = Array.from({ length: 21 }, () => ({ x: tip.x / W(), y: tip.y / H() }));
    pts[0] = { x: pm0().x / W(), y: pm0().y / H() };
    const pm = palmOverride ?? { x: tip.x, y: tip.y + HAND };
    pts[9] = { x: pm.x / W(), y: pm.y / H() };
    pts[8] = { x: tip.x / W(), y: tip.y / H() };
    pts[4] = { x: (tip.x - ratio * HAND) / W(), y: tip.y / H() };
    t += 33;
    engine.update({ landmarks: [pts] }, map, t);
  }
  const frames = (n, tp, r) => { for (let i = 0; i < n; i++) frame(tp?.(i / n), r); };
  const center = (sel) => {
    const r = document.querySelector(sel).getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
  };
  const glide = (to, n = 8) => {
    const from = tip;
    frames(n, (f) => ({ x: from.x + (to.x - from.x) * f, y: from.y + (to.y - from.y) * f }), 1);
    frame(to, 1);
  };

  return {
    log,
    frame,
    /** 손을 selector 중앙까지 옮겨 holdMs 동안 핀치 후 뗀다. holdMs<=300 → press. */
    press(sel, holdMs = 130) {
      glide(center(sel));
      frames(6, null, 1);                         // 호버
      frames(Math.max(2, Math.round(holdMs / 33)), null, 0.1); // 핀치(비율 EMA 가 따라오도록 여러 프레임)
      frames(4, null, 1);                         // 놓기
    },
    /** 핀치 없이 selector 위에 ms 만큼 머물기 (dwell). */
    dwell(sel, ms = 1100) {
      glide(center(sel));
      frames(Math.round(ms / 33), null, 1);
      glide({ x: 20, y: H() - 20 }, 4);
    },
    /** selector 중앙(패널 본문 등)을 핀치로 잡고 (dx,dy) 만큼 끌었다 놓기. */
    drag(sel, dx, dy) {
      const from = center(sel);
      glide(from);
      frames(4, null, 0.1);
      frames(12, (f) => ({ x: from.x + dx * f, y: from.y + dy * f }), 0.1);
      frames(4, null, 1);
      glide({ x: 20, y: H() - 20 }, 4);
    },
    /** 실제 손 흉내: 손바닥(중지 뿌리)은 제자리, 핀치할 때 검지 끝이 엄지 쪽으로 70 px 움직인다. holdMs 동안 쥔다. */
    tapReal(sel, holdMs = 450) {
      const c = center(sel);
      palmOverride = { x: c.x, y: c.y + 120 };
      glide(c);
      frames(6, null, 1);
      const n = Math.max(3, Math.round(holdMs / 33));
      for (let i = 0; i < n; i++) frame({ x: c.x - 70 * Math.min(1, i / 4), y: c.y + 25 * Math.min(1, i / 4) }, 0.15);
      frames(4, () => ({ x: c.x - 70, y: c.y + 25 }), 1);
      palmOverride = null;
    },
    away() { glide({ x: 20, y: H() - 20 }, 4); },
  };
}

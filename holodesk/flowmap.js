// 작업 흐름 지도(화면): 가운데 빛나는 W 오브(자비스), 둘레의 유리 노드 8개(정거장), 안쪽을 도는 작업 노드.
// 도구를 한 번 쓸 때마다 빛 알갱이가 곡선을 따라 노드에서 정거장으로 가고, 막히면 붉은 섬광, 승인 대기면 호박색 고리, 끝나면 옅어진다.
// 움직임이 없고 자비스가 한가하면 루프가 멈춘다(CPU 0). 60 fps 상한. 움직임 줄이기를 켜면 곡선 이동 없이 도착 효과만 보인다.
// 색은 아래 PAL 한 곳에서 바꾼다. 글자는 fillText 로만 그린다(이벤트의 글자는 모두 서버가 정한 이름이다).

import { FlowState, STATIONS, layout, TRAVEL_S } from './flowmap-core.js';

const W = 1600, H = 900;                       // 논리 좌표(화면에 맞춰 배율을 곱한다)
const PAL = {
  bg0: '#050a18', bg1: '#0b1230', grid: 'rgba(120,140,255,0.045)', star: 'rgba(190,205,255,',
  glassFill: 'rgba(26,36,86,0.42)', edgeA: '#8b7bff', edgeB: '#3fa8ff', line: 'rgba(122,142,255,0.28)',
  ink: '#d9e1ff', dim: '#8a97d6', icon: '#cfd8ff',
  ok: ['#a99bff', '#4aa8ff'], deny: '#ff4d6d', wait: '#ffb454', brain: ['#9a7bff', '#3a8dff'],
};
const reduced = matchMedia('(prefers-reduced-motion: reduce)');
const state = new FlowState();
let root = null, canvas = null, ctx = null, raf = 0, last = 0, brainState = 'idle', open = false;
let scale = 1, ox = 0, oy = 0, phase = 0, lastT = 0, stars = null;

const now = () => performance.now() / 1000;
const ease = (k) => (k < 0.5 ? 4 * k * k * k : 1 - ((-2 * k + 2) ** 3) / 2);
const busy = () => brainState === 'thinking' || brainState === 'speaking';

export function mountFlowMap(host = document.body) {
  root = document.createElement('div');
  root.id = 'flowmap';
  root.hidden = true;
  root.setAttribute('role', 'dialog');
  root.setAttribute('aria-label', '작업 흐름 지도');
  canvas = document.createElement('canvas');
  canvas.className = 'fm-canvas';
  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'fm-close';
  close.textContent = '닫기';
  close.addEventListener('click', () => toggle(false));
  root.append(canvas, close);
  host.append(root);
  ctx = canvas.getContext('2d');

  const btn = document.createElement('button');
  btn.type = 'button';
  btn.id = 'flowmap-toggle';
  btn.className = 'fm-toggle';
  btn.dataset.touch = 'flowmap';
  btn.textContent = '흐름 지도';
  btn.setAttribute('aria-expanded', 'false');
  btn.addEventListener('click', () => toggle());
  host.append(btn);
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && open) toggle(false);
    else if ((e.key === 'm' || e.key === 'M') && !e.metaKey && !e.ctrlKey && !e.altKey && !/^(INPUT|TEXTAREA)$/.test(e.target?.tagName ?? '')) toggle();
  });
  let rt = 0;
  window.addEventListener('resize', () => { if (!open) return; clearTimeout(rt); rt = setTimeout(() => { fit(); draw(now()); }, 80); });
}

function toggle(force) {
  open = force ?? !open;
  root.hidden = !open;
  document.getElementById('flowmap-toggle')?.setAttribute('aria-expanded', String(open));
  if (open) { fit(); draw(now()); kick(); }
}

/** voice.js 가 SSE 이벤트를 그대로 넘긴다. */
export function onEvent(ev) {
  if (!ev) return;
  if (ev.type === 'tasks' || ev.type === 'snapshot') state.setTasks(ev.tasks ?? []);
  else if (ev.type === 'pulse') state.addPulse(ev, now());
  else if (ev.type === 'state') brainState = ev.state;
  if (open && (ev.type === 'pulse' || ev.type === 'tasks' || ev.type === 'snapshot' || ev.type === 'state')) { if (ev.type !== 'pulse') draw(now()); kick(); }
}

function fit() {
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const cw = window.innerWidth, ch = window.innerHeight;
  canvas.width = Math.round(cw * dpr);
  canvas.height = Math.round(ch * dpr);
  scale = Math.min(cw / W, ch / H);
  ox = (cw - W * scale) / 2;
  oy = (ch - H * scale) / 2;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  stars = null;
}

function kick() {
  if (raf || !open || document.hidden) return;
  last = 0;
  raf = requestAnimationFrame(frame);
}

const wantsFrames = (t) => state.active(t) || busy();

function frame(ts) {
  raf = 0;
  if (!open) return;
  if (ts - last < 1000 / 60 - 1) { raf = requestAnimationFrame(frame); return; }   // 60 fps 상한
  last = ts;
  const t = now();
  const dt = lastT ? Math.min(t - lastT, 0.1) : 0;
  lastT = t;
  state.update(t);
  if (wantsFrames(t) && !reduced.matches) phase += dt * 0.35;                       // 작업 노드는 움직이는 동안에만 돈다
  draw(t);
  if (wantsFrames(t)) { if (reduced.matches) setTimeout(() => { raf = 0; kick(); }, 250); else raf = requestAnimationFrame(frame); }
  else lastT = 0;
}

document.addEventListener('visibilitychange', () => { if (document.hidden) { cancelAnimationFrame(raf); raf = 0; } else kick(); });

// ------------------------------------------------------------ 그리기
function makeStars() {                                           // 고정 별: 다시 그릴 때마다 같은 자리(깜박임 없음)
  let s = 7;
  const rnd = () => ((s = (s * 16807) % 2147483647) / 2147483647);
  stars = Array.from({ length: 140 }, () => ({ x: rnd() * W, y: rnd() * H, r: 0.5 + rnd() * 1.1, a: 0.15 + rnd() * 0.5 }));
}

function glow(x, y, r, c0, c1, a = 1) {
  const g = ctx.createRadialGradient(x, y, 0, x, y, r);
  g.addColorStop(0, c0); g.addColorStop(1, c1);
  ctx.globalAlpha = a; ctx.fillStyle = g;
  ctx.beginPath(); ctx.arc(x, y, r, 0, 7); ctx.fill();
  ctx.globalAlpha = 1;
}

function curve(a, b) {                                           // 가운데에서 나가는 선은 살짝 휘게
  const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
  const dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx, dy) || 1;
  return { a, b, c: { x: mx - (dy / len) * len * 0.12, y: my + (dx / len) * len * 0.12 } };
}
function at(cv, k) {
  const u = 1 - k;
  return { x: u * u * cv.a.x + 2 * u * k * cv.c.x + k * k * cv.b.x, y: u * u * cv.a.y + 2 * u * k * cv.c.y + k * k * cv.b.y };
}

function icon(id, x, y) {                                        // 얇은 선 아이콘(28x28 안)
  ctx.save();
  ctx.translate(x, y);
  ctx.strokeStyle = PAL.icon; ctx.lineWidth = 1.8; ctx.lineCap = 'round'; ctx.lineJoin = 'round';
  ctx.beginPath();
  switch (id) {
    case 'user': ctx.arc(0, -5, 5, 0, 7); ctx.moveTo(-10, 12); ctx.quadraticCurveTo(0, 0, 10, 12); break;
    case 'memory': ctx.ellipse(0, -8, 10, 4, 0, 0, 7); ctx.moveTo(-10, -8); ctx.lineTo(-10, 6); ctx.ellipse(0, 6, 10, 4, 0, Math.PI, 0, true); ctx.lineTo(10, -8); ctx.moveTo(-10, -1); ctx.ellipse(0, -1, 10, 4, 0, Math.PI, 0, true); break;
    case 'files': ctx.moveTo(-8, -12); ctx.lineTo(3, -12); ctx.lineTo(9, -6); ctx.lineTo(9, 12); ctx.lineTo(-8, 12); ctx.closePath(); ctx.moveTo(3, -12); ctx.lineTo(3, -6); ctx.lineTo(9, -6); break;
    case 'web': ctx.arc(0, 0, 11, 0, 7); ctx.moveTo(-11, 0); ctx.lineTo(11, 0); ctx.ellipse(0, 0, 5, 11, 0, 0, 7); break;
    case 'mail': ctx.rect(-12, -8, 24, 16); ctx.moveTo(-12, -8); ctx.lineTo(0, 2); ctx.lineTo(12, -8); break;
    case 'browser': ctx.rect(-12, -9, 24, 18); ctx.moveTo(-12, -3); ctx.lineTo(12, -3); ctx.moveTo(-8, -6); ctx.lineTo(-7.9, -6); break;
    case 'screen': ctx.rect(-12, -9, 24, 15); ctx.moveTo(-5, 12); ctx.lineTo(5, 12); ctx.moveTo(0, 6); ctx.lineTo(0, 12); break;
    case 'mac': ctx.rect(-5, -5, 10, 10); ctx.arc(-8, -8, 3, 0, 7); ctx.moveTo(11, -8); ctx.arc(8, -8, 3, 0, 7); ctx.moveTo(-5, 8); ctx.arc(-8, 8, 3, 0, 7); ctx.moveTo(11, 8); ctx.arc(8, 8, 3, 0, 7); break;
    default: ctx.arc(0, 0, 3, 0, 7);
  }
  ctx.stroke();
  ctx.restore();
}

function node(x, y, r, look, t) {                                // 유리 노드 한 개
  if (look.kind === 'ok') glow(x, y, r * 2.4, `rgba(122,130,255,${0.5 * look.glow})`, 'rgba(74,168,255,0)');
  if (look.kind === 'deny') glow(x, y, r * 2.8, `rgba(255,77,109,${0.7 * look.glow})`, 'rgba(255,77,109,0)');
  if (look.kind === 'wait') {
    const k = ((t - 0) % 1.2) / 1.2;                              // 호박색 고리가 퍼져 나간다
    ctx.strokeStyle = PAL.wait; ctx.lineWidth = 2; ctx.globalAlpha = (1 - k) * 0.9;
    ctx.beginPath(); ctx.arc(x, y, r + k * r * 0.9, 0, 7); ctx.stroke();
    ctx.globalAlpha = 1;
    glow(x, y, r * 2, 'rgba(255,180,84,0.25)', 'rgba(255,180,84,0)');
  }
  ctx.fillStyle = PAL.glassFill;
  ctx.beginPath(); ctx.arc(x, y, r, 0, 7); ctx.fill();
  const g = ctx.createLinearGradient(x - r, y - r, x + r, y + r);
  g.addColorStop(0, look.kind === 'deny' ? PAL.deny : PAL.edgeA);
  g.addColorStop(1, look.kind === 'wait' ? PAL.wait : look.kind === 'deny' ? PAL.deny : PAL.edgeB);
  ctx.strokeStyle = g; ctx.lineWidth = look.kind ? 2.2 : 1.5;
  ctx.beginPath(); ctx.arc(x, y, r, 0, 7); ctx.stroke();
}

function text(s, x, y, c, size) {
  ctx.font = `${size}px -apple-system, "Apple SD Gothic Neo", "Noto Sans KR", sans-serif`;
  ctx.textAlign = 'center';
  ctx.fillStyle = c;
  ctx.fillText(s, x, y);
}

function draw(t) {
  if (!ctx) return;
  ctx.save();
  ctx.clearRect(0, 0, window.innerWidth, window.innerHeight);
  const bg = ctx.createRadialGradient(window.innerWidth / 2, window.innerHeight / 2, 0, window.innerWidth / 2, window.innerHeight / 2, Math.max(window.innerWidth, window.innerHeight) * 0.75);
  bg.addColorStop(0, PAL.bg1); bg.addColorStop(1, PAL.bg0);
  ctx.fillStyle = bg; ctx.fillRect(0, 0, window.innerWidth, window.innerHeight);
  ctx.translate(ox, oy); ctx.scale(scale, scale);

  ctx.strokeStyle = PAL.grid; ctx.lineWidth = 1;                                  // 얇은 격자
  ctx.beginPath();
  for (let x = 0; x <= W; x += 80) { ctx.moveTo(x, 0); ctx.lineTo(x, H); }
  for (let y = 0; y <= H; y += 80) { ctx.moveTo(0, y); ctx.lineTo(W, y); }
  ctx.stroke();
  if (!stars) makeStars();
  for (const s of stars) { ctx.fillStyle = `${PAL.star}${s.a})`; ctx.beginPath(); ctx.arc(s.x, s.y, s.r, 0, 7); ctx.fill(); }

  const ids = [...state.workers.keys()].slice(0, 8);
  const L = layout(W, H, []);
  const c = L.center;
  const wpos = {};
  ids.forEach((id, i) => {
    const a = Math.PI / 2 + (i * 2 * Math.PI) / ids.length + phase;
    wpos[id] = { x: c.x + W * 0.19 * Math.cos(a), y: c.y + H * 0.22 * Math.sin(a) };
  });
  const from = (actor) => (actor === 'brain' ? c : wpos[actor] ?? c);

  ctx.lineWidth = 1.2;                                                            // 휜 선
  for (const s of STATIONS) {
    const cv = curve(c, L.stations[s.id]);
    const g = ctx.createLinearGradient(c.x, c.y, L.stations[s.id].x, L.stations[s.id].y);
    g.addColorStop(0, 'rgba(154,123,255,0.35)'); g.addColorStop(1, 'rgba(63,168,255,0.18)');
    ctx.strokeStyle = g; ctx.beginPath(); ctx.moveTo(cv.a.x, cv.a.y); ctx.quadraticCurveTo(cv.c.x, cv.c.y, cv.b.x, cv.b.y); ctx.stroke();
  }
  for (const id of ids) {
    const cv = curve(c, wpos[id]);
    ctx.strokeStyle = PAL.line; ctx.beginPath(); ctx.moveTo(cv.a.x, cv.a.y); ctx.quadraticCurveTo(cv.c.x, cv.c.y, cv.b.x, cv.b.y); ctx.stroke();
  }

  for (const s of STATIONS) {                                                     // 정거장
    const p = L.stations[s.id];
    node(p.x, p.y, 38, state.look(s.id, t), t);
    icon(s.id, p.x, p.y);
    text(s.label, p.x, p.y + 64, PAL.ink, 17);
  }

  for (const id of ids) {                                                         // 작업 노드(도는 중)
    const p = wpos[id], w = state.workers.get(id);
    node(p.x, p.y, 17, { kind: '' }, t);
    glow(p.x, p.y, 7, 'rgba(180,170,255,0.9)', 'rgba(120,140,255,0)');
    text(w.label, p.x, p.y + 38, PAL.dim, 14);
  }

  const pulse = busy() && !reduced.matches ? 1 + 0.04 * Math.sin(t * 3) : 1;      // 자비스 W 오브
  glow(c.x, c.y, 120 * pulse, busy() ? 'rgba(130,110,255,0.42)' : 'rgba(110,100,255,0.22)', 'rgba(60,140,255,0)');
  const og = ctx.createRadialGradient(c.x - 16, c.y - 20, 4, c.x, c.y, 62 * pulse);
  og.addColorStop(0, '#c9bdff'); og.addColorStop(0.45, PAL.brain[0]); og.addColorStop(1, PAL.brain[1]);
  ctx.fillStyle = og; ctx.beginPath(); ctx.arc(c.x, c.y, 58 * pulse, 0, 7); ctx.fill();
  ctx.strokeStyle = 'rgba(255,255,255,0.55)'; ctx.lineWidth = 1.5; ctx.beginPath(); ctx.arc(c.x, c.y, 58 * pulse, 0, 7); ctx.stroke();
  ctx.font = '700 54px -apple-system, "SF Pro Display", sans-serif'; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
  ctx.fillStyle = '#fff'; ctx.shadowColor = 'rgba(190,170,255,0.9)'; ctx.shadowBlur = 14;
  ctx.fillText('W', c.x, c.y + 3);
  ctx.shadowBlur = 0; ctx.textBaseline = 'alphabetic';

  ctx.globalCompositeOperation = 'lighter';                                       // 빛 알갱이 + 꼬리
  for (const p of state.pulses) {
    const dst = L.stations[p.station];
    const cv = curve(from(p.actor), dst);
    const k = ease(Math.min(1, (t - p.t0) / TRAVEL_S));
    const col = p.outcome === 'deny' ? ['255,77,109', '255,160,175'] : p.outcome === 'wait' ? ['255,180,84', '255,226,170'] : ['140,130,255', '120,200,255'];
    if (reduced.matches) { glow(dst.x, dst.y, 16, `rgba(${col[1]},0.8)`, `rgba(${col[0]},0)`); continue; }
    for (let j = 9; j >= 0; j--) {
      const q = at(cv, Math.max(0, k - j * 0.03));
      glow(q.x, q.y, 14 - j * 1, `rgba(${col[j ? 0 : 1]},${j ? 0.5 - j * 0.045 : 1})`, `rgba(${col[0]},0)`);
    }
  }
  ctx.globalCompositeOperation = 'source-over';
  ctx.restore();
}

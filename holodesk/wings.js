// 자비스 대화 날개 — 오브 양옆의 에너지 시각화 (canvas 2D 두 장, 라이브러리 없음).
//   왼쪽(청록) = 내 목소리: 마이크 음량 막대 스펙트럼 + 오브로 흘러드는 입자 + HUD 괄호 안의 명령 글자
//   오른쪽(주황) = 자비스: TTS 음량 스펙트럼 + 오브에서 퍼져 나가는 입자,
//                  생각 중에는 데이터 줄 · 흐르는 16진 눈금 · 오브와 이어진 호
// 그리기는 Orb 의 rAF 루프(30/12 fps 상한)에 얹혀서 돈다. 대기 중에는 아무것도 그리지 않는다.
// prefers-reduced-motion: 입자·흐름 없이 막대만 음량이 바뀔 때 다시 그린다.

const CYAN = '94,231,240';
const AMBER = '255,181,71';
const reduced = matchMedia('(prefers-reduced-motion: reduce)');

function makeSpectrum(n) { return new Float32Array(n); }
const follow = (cur, target, dt, up = 0.03, down = 0.2) => cur + (target - cur) * (1 - Math.exp(-dt / (target > cur ? up : down)));   // 공격 30 ms, 해제 200 ms

export class Wings {
  /** @param root .orb-row (position:relative, 오브 캔버스와 같은 크기). 안에 날개 두 개를 만든다. */
  constructor(root, orbSize, viewportW) {
    this.root = root;
    this.orb = orbSize;
    // 날개 폭: 가운데 빈 공간(양옆 패널 열 사이)에 들어가게
    this.w = Math.round(Math.max(150, Math.min(280, (viewportW - orbSize) / 2 - 356)));
    this.dpr = Math.min(1.5, window.devicePixelRatio || 1);
    this.left = this.make('wing wing-left');
    this.right = this.make('wing wing-right');
    this.cmd = document.createElement('div');
    this.cmd.className = 'wing-cmd';
    this.cmd.innerHTML = '<span class="wing-cmd-text"></span>';
    root.appendChild(this.cmd);
    this.cmd.style.width = `${this.w}px`;
    this.cmdText = this.cmd.firstChild;
    this.state = 'idle';
    this.mic = 0; this.tts = 0;
    this.micS = 0; this.ttsS = 0;
    this.bars = Math.floor(this.w / 5);           // 막대 폭 2.5 px + 간격 2.5 px
    this.S = { l: this.newSide(), r: this.newSide() };
    this.last = 0;
    this.pulse = document.getElementById('pulse');   // 화면 가장자리 비네트(음량 동기)
    this.pulseV = -1;
    this.on = false;
    this.offAt = 0;
  }

  make(cls) {
    const c = document.createElement('canvas');
    c.className = cls;
    c.width = Math.round(this.w * this.dpr);
    c.height = Math.round(this.orb * this.dpr);
    c.style.width = `${this.w}px`;
    c.style.height = `${this.orb}px`;
    c.setAttribute('aria-hidden', 'true');
    this.root.appendChild(c);
    c.ctx = c.getContext('2d');
    c.ctx.scale(this.dpr, this.dpr);
    return c;
  }

  get visible() { return this.on || performance.now() - this.offAt < 700; }

  /** 대화 중인지. true 면 날개가 들어오고, false 면 600 ms 뒤 완전히 사라진다(그리기 중단). */
  setActive(on) {
    if (on === this.on) return;
    this.on = on;
    if (!on) this.offAt = performance.now();
    this.root.classList.toggle('convo', on);
  }

  newSide() {
    return { spec: makeSpectrum(this.bars), peak: makeSpectrum(this.bars), hold: makeSpectrum(this.bars), parts: [], shocks: [],
             slow: 0, lastBurst: 0, quietSince: 0, armed: true };
  }

  setState(s) { this.state = s; }
  setLevels(mic, tts) { this.mic = mic ?? this.mic; this.tts = tts ?? this.tts; }
  setCommand(text) { this.cmdText.textContent = text || ''; this.cmd.classList.toggle('has', !!text); }

  /** Orb 루프에서 부른다. */
  draw(t) {
    if (!this.visible) { this.setPulse(0, 'l'); return; }
    const dt = Math.min(0.1, Math.max(0.001, t - this.last || 0.033));
    this.last = t;
    const s = this.state;
    this.micS = follow(this.micS, this.mic, dt);
    this.ttsS = follow(this.ttsS, this.tts, dt);
    const userLv = s === 'listening' || s === 'heard' ? this.micS : s === 'thinking' ? this.micS * 0.15 : 0;
    const botLv = s === 'speaking' ? this.ttsS : 0;
    this.drawSide(this.left.ctx, t, dt, 'l', userLv, s === 'listening' || s === 'heard' ? 1 : 0.3);
    this.drawSide(this.right.ctx, t, dt, 'r', botLv, s === 'speaking' ? 1 : s === 'thinking' ? 0.8 : 0.25);
    const act = Math.max(userLv, botLv);
    this.setPulse(act, botLv > userLv ? 'r' : 'l');
  }

  /** 화면 가장자리 비네트: 음량에 맞춰 숨 쉰다 (reduced-motion 이면 끈다). */
  setPulse(v, side) {
    if (!this.pulse) return;
    const o = reduced.matches || !this.on ? 0 : Math.min(0.85, v * 0.95);
    if (Math.abs(o - this.pulseV) > 0.02 || o === 0 && this.pulseV !== 0) {
      this.pulseV = o;
      this.pulse.style.opacity = o.toFixed(2);
    }
    if (this.pulse.dataset.side !== side) this.pulse.dataset.side = side;
  }

  drawSide(c, t, dt, side, lv, presence) {
    const W = this.w, H = this.orb;
    const left = side === 'l';
    const col = left ? CYAN : AMBER;
    const S = this.S[side];
    const n = this.bars;
    const cy = H / 2;
    const xAt = (i) => (left ? W - 4 - i * 5 : 4 + i * 5);   // 오브 쪽에서 바깥으로 i 번째
    const thinking = this.state === 'thinking' && !left;
    const calm = reduced.matches;
    c.clearRect(0, 0, W, H);

    // 발화 시작(onset) 감지: 충격파 고리 + 음절 정점 버스트
    S.slow = follow(S.slow, lv, dt, 0.25, 0.25);
    if (!calm) {
      if (lv < 0.12) { S.quietSince = S.quietSince || t; if (t - S.quietSince > 0.4) S.armed = true; } else S.quietSince = 0;
      if (S.armed && lv > 0.3) { S.armed = false; S.shocks.push(t); }
      if (lv - S.slow > 0.2 && t - S.lastBurst > 0.12 && S.parts.length < 160) {
        S.lastBurst = t;
        for (let k = 0; k < 14; k++) S.parts.push({ ph: Math.random() * 0.1, v: 1.8 + Math.random() * 1.6, y0: (Math.random() - 0.5) * H * 0.8 });
      }
    }

    // 바닥 기준선 + 스캔라인 스윕
    c.globalCompositeOperation = 'source-over';
    c.strokeStyle = `rgba(${col},${0.2 * presence})`;
    c.lineWidth = 1;
    c.beginPath(); c.moveTo(left ? 0 : W, cy); c.lineTo(left ? W : 0, cy); c.stroke();
    if (!calm && presence > 0.2) {
      const f = (t * 0.7) % 1;
      const x = left ? f * W : W - f * W;                   // 왼쪽은 오브로, 오른쪽은 바깥으로 쓸어 간다
      const g = c.createLinearGradient(x - (left ? 36 : -36), 0, x, 0);
      g.addColorStop(0, `rgba(${col},0)`); g.addColorStop(0.85, `rgba(${col},${0.12 * presence})`); g.addColorStop(1, `rgba(${col},${0.02 * presence})`);
      c.fillStyle = g; c.fillRect(Math.min(x, x - (left ? 36 : -36)), 0, 36, H);
    }

    // 충격파: 오브 중심에서 퍼지는 고리 (이 날개 좌표계로는 오브 중심이 캔버스 밖)
    const ox = left ? W + this.orb / 2 + 8 : -this.orb / 2 - 8;
    for (let i = S.shocks.length - 1; i >= 0; i--) {
      const age = t - S.shocks[i];
      if (age > 0.9) { S.shocks.splice(i, 1); continue; }
      const R = this.orb / 2 + 8 + age * 300;
      c.lineWidth = 3.2 - age * 2.4;
      c.strokeStyle = `rgba(${col},${0.8 * (1 - age / 0.9)})`;
      c.beginPath(); c.arc(ox, cy, R, left ? Math.PI - 0.9 : -0.9, left ? Math.PI + 0.9 : 0.9); c.stroke();
    }

    // 스펙트럼: 2-3배 높이, 빠른 반응(attack 30 ms / release 200 ms), 피크 홀드 캡, 가산 블렌딩 글로우
    c.globalCompositeOperation = 'lighter';
    for (let i = 0; i < n; i++) {
      const env = Math.exp(-(i / n) * 1.5);
      const noise = calm ? 0.8 : 0.4 + 0.6 * Math.abs(Math.sin(i * 1.9 + t * (left ? 13 : 10)) * Math.cos(i * 0.6 - t * 5.3));
      const want = Math.min(1, lv * env * noise * 1.5);
      S.spec[i] = follow(S.spec[i], want, dt);
      if (S.spec[i] >= S.peak[i]) { S.peak[i] = S.spec[i]; S.hold[i] = t; }
      else if (t - S.hold[i] > 0.25) S.peak[i] = Math.max(S.spec[i], S.peak[i] - 1.3 * dt);   // 0.25 s 머문 뒤 떨어진다
      const h = 4 + S.spec[i] * H * 0.95;
      const x = xAt(i);
      const a = (0.3 + 0.7 * env) * presence;
      c.fillStyle = `rgba(${col},${0.10 * a})`; c.fillRect(x - 3.5, cy - h / 2 - 2, 7, h + 4);          // 번짐
      c.fillStyle = `rgba(${col},${0.22 * a})`; c.fillRect(x - 2.4, cy - h / 2, 4.8, h);
      c.fillStyle = `rgba(${col},${0.95 * a})`; c.fillRect(x - 1.25, cy - h / 2, 2.5, h);             // 심지
      const ph = 4 + S.peak[i] * H * 0.95;
      if (ph > h + 3) { c.fillStyle = `rgba(255,255,255,${0.75 * a})`; c.fillRect(x - 1.25, cy - ph / 2 - 2, 2.5, 2); c.fillRect(x - 1.25, cy + ph / 2, 2.5, 2); }
    }
    c.globalCompositeOperation = 'source-over';
    if (calm) return;      // 정지 화면: 막대(와 캡)만

    // 오브와 이어진 호
    if (thinking || (left && (this.state === 'listening' || this.state === 'heard'))) {
      c.lineWidth = 1.8;
      for (let k = 0; k < 3; k++) {
        const R = this.orb / 2 + 14 + k * 16;
        const a0 = (left ? Math.PI : 0) + Math.sin(t * (1.6 + k * 0.5) + k) * 0.55;
        c.strokeStyle = `rgba(${col},${0.6 - k * 0.12})`;
        c.beginPath(); c.arc(ox, cy, R, a0 - 0.5, a0 + 0.5); c.stroke();
      }
    }

    // 생각 중: 데이터 줄 + 흐르는 16진 눈금
    if (thinking) {
      c.setLineDash([6, 5]);
      c.lineWidth = 1;
      for (let k = -3; k <= 3; k++) {
        if (k === 0) continue;
        c.strokeStyle = `rgba(${AMBER},${0.4 - Math.abs(k) * 0.05})`;
        c.lineDashOffset = -t * (70 + k * 10);
        c.beginPath(); c.moveTo(6, cy + k * 18); c.lineTo(W - 20 - Math.abs(k) * 14, cy + k * 18); c.stroke();
      }
      c.setLineDash([]);
      c.font = '10px ui-monospace, Menlo, monospace';
      c.fillStyle = `rgba(${AMBER},0.75)`;
      for (let k = 0; k < 7; k++) {
        const y = ((t * 55 + k * 46) % (H + 20)) - 10;
        const v = ((Math.floor(t * 8 + k * 13) * 2654435761) >>> 0).toString(16).slice(0, 6).toUpperCase();
        c.globalAlpha = Math.max(0, 1 - Math.abs(y - cy) / (H * 0.6));
        c.fillText(`0x${v}`, W - 66, y);
      }
      c.globalAlpha = 1;
    }

    // 입자 스트림: 왼쪽은 오브로 흘러들고 오른쪽은 오브에서 퍼진다. 개수·속도 2배, 정점에서 버스트.
    const P = S.parts;
    const flow = left ? (this.state === 'listening' || this.state === 'heard' ? 0.4 + lv * 1.2 : 0.05)
      : (this.state === 'speaking' ? 0.4 + lv * 1.2 : thinking ? 0.5 : 0.05);
    if (P.length < 110 && Math.random() < Math.min(1, flow * 1.4)) P.push({ ph: 0, v: 0.6 + Math.random() * 1.2, y0: (Math.random() - 0.5) * H * 0.75 });
    c.globalCompositeOperation = 'lighter';
    for (let i = P.length - 1; i >= 0; i--) {
      const p = P[i];
      p.ph += 0.9 * dt * p.v * (0.6 + flow * 1.8);
      if (p.ph >= 1) { P.splice(i, 1); continue; }
      const x = p.ph * W;
      const y = cy + p.y0 * (left ? 1 - p.ph * p.ph : 0.12 + 0.88 * p.ph);
      const a = Math.sin(Math.PI * p.ph) * (0.9 * presence + 0.1);
      c.fillStyle = `rgba(${col},${(a * 0.25).toFixed(3)})`; c.beginPath(); c.arc(x, y, 4, 0, 7); c.fill();   // 번짐
      c.fillStyle = `rgba(${col},${a.toFixed(3)})`; c.beginPath(); c.arc(x, y, 1.7, 0, 7); c.fill();
    }
    c.globalCompositeOperation = 'source-over';
  }
}

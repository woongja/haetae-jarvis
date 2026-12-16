// 자비스 Holodesk — 상단 스트립: 시각, 날짜, 날씨, Claude 5시간/주간 사용량. 한 줄, 모노스페이스, 낮은 대비.
// (예전의 큰 시계·날씨·사용량 패널을 대신한다.) 사용량의 초기화 시각은 마우스를 올리면 툴팁으로.

import { usageView } from './usage.js';

const TZ = 'Asia/Seoul';
const SEOUL = { lat: 37.5665, lon: 126.978 };
const WEATHER_URL = 'https://api.open-meteo.com/v1/forecast'
  + `?latitude=${SEOUL.lat}&longitude=${SEOUL.lon}`
  + '&current=temperature_2m,apparent_temperature,weather_code&timezone=Asia%2FSeoul&forecast_days=1';
const WMO = { 0: '맑음', 1: '대체로 맑음', 2: '구름 조금', 3: '흐림', 45: '안개', 48: '안개', 51: '이슬비', 53: '이슬비', 55: '이슬비', 61: '약한 비', 63: '비', 65: '강한 비',
  71: '약한 눈', 73: '눈', 75: '강한 눈', 80: '소나기', 81: '소나기', 82: '강한 소나기', 95: '뇌우', 96: '뇌우', 99: '뇌우' };
const glyph = (c) => (c === 0 || c === 1 ? '☀︎' : c <= 3 ? '☁︎' : c <= 48 ? '≋' : c <= 67 || (c >= 80 && c <= 82) ? '☂︎' : c <= 77 ? '❄︎' : '⚡︎');

const timeFmt = new Intl.DateTimeFormat('ko-KR', { timeZone: TZ, hour: '2-digit', minute: '2-digit', hour12: false });
const dateFmt = new Intl.DateTimeFormat('ko-KR', { timeZone: TZ, month: 'numeric', day: 'numeric', weekday: 'short' });
const resetFmt = new Intl.DateTimeFormat('ko-KR', { timeZone: TZ, month: 'numeric', day: 'numeric', weekday: 'short', hour: '2-digit', minute: '2-digit', hour12: false });
const $ = (id) => document.getElementById(id);

function countdown(ms) {
  if (ms <= 0) return '곧 초기화';
  const m = Math.floor(ms / 60000), d = Math.floor(m / 1440), h = Math.floor((m % 1440) / 60);
  return d > 0 ? `${d}일 ${h}시간 후` : h > 0 ? `${h}시간 ${m % 60}분 후` : `${m}분 후`;
}

let usage = null;
let syncNote = '';

function drawUsage() {
  const v = usageView(usage);
  const age = v.ageMin === null ? '갱신 시각 모름' : `${v.ageMin}분 전 갱신`;
  for (const [id, key, label] of [['s-use5', 'five_hour', '5시간'], ['s-use7', 'seven_day', '주간']]) {
    const el = $(id);
    if (!el) continue;
    const w = v[key === 'five_hour' ? 'five' : 'seven'];
    el.querySelector('b').textContent = w.pct === null ? '--%' : w.expired ? '초기화됨' : `${Math.round(w.pct)}%`;
    el.querySelector('i').style.width = `${w.shown ?? 0}%`;
    el.dataset.level = w.pct === null || w.expired ? '' : w.pct >= 90 ? 'crit' : w.pct >= 70 ? 'warn' : '';
    el.dataset.stale = (w.pct === null || w.expired || v.stale) ? '1' : '';
    el.title = w.pct === null ? `${label} 사용량: 데이터 없음 · ${age}`
      : (w.expired ? `${label}: 창이 초기화됐어요 (0% 추정, 새 값 대기)`
        : `${label} ${Math.round(w.pct)}% 사용 · ${w.resetsAt ? `초기화 ${countdown(w.resetsAt - Date.now())} (${resetFmt.format(new Date(w.resetsAt))})` : '초기화 시각 모름'}`)
        + ` · ${age}${v.stale ? ' (오래됨)' : ''}${syncNote ? ` · ${syncNote}` : ''}`;
  }
}

/** 서버에 사용량 갱신을 부탁한다. 서버가 비용 0 경로를 먼저 쓰고 probe 는 자동 30분/수동 5분에 한 번만 돌린다. */
async function syncUsage(manual) {
  const token = document.querySelector('meta[name="holodesk-token"]')?.content ?? '';
  if (!token || token.startsWith('__')) return null; // 서버 없이 정적으로 연 경우
  try {
    const r = await fetch('/api/usage/sync', {
      method: 'POST', cache: 'no-store',
      headers: { 'X-Holodesk-Token': token, 'Content-Type': 'application/json' },
      body: JSON.stringify({ manual: manual === true }),
    });
    return r.ok ? await r.json() : null;
  } catch (_) { return null; }
}

async function fetchJson(url, opts = {}) {
  const ctl = new AbortController();
  const t = setTimeout(() => ctl.abort(), 8000);
  try {
    const r = await fetch(url, { ...opts, signal: ctl.signal });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return await r.json();
  } finally { clearTimeout(t); }
}

export function mountStrip() {
  const tick = () => { const n = new Date(); $('s-time').textContent = timeFmt.format(n); $('s-date').textContent = dateFmt.format(n); };
  tick();
  setInterval(tick, 10000);
  const loadWeather = async () => {
    try {
      const c = (await fetchJson(WEATHER_URL)).current;
      $('s-wi').textContent = glyph(c.weather_code);
      $('s-temp').textContent = `${Math.round(c.temperature_2m)}°`;
      $('s-weather').title = `서울 ${WMO[c.weather_code] ?? `코드 ${c.weather_code}`} · 체감 ${Math.round(c.apparent_temperature)}°`;
    } catch (_) { $('s-weather').title = '날씨를 불러오지 못했어요'; }
  };
  const reloadUsage = async () => {
    try { const j = await fetchJson('data/usage.json', { cache: 'no-store' }); if (j && typeof j === 'object') usage = j; } catch (_) { /* 이전 값 유지 */ }
    drawUsage();
  };
  // 화면이 보일 때만, 값이 오래됐거나 창이 지났을 때만 서버에 갱신을 부탁한다.
  const loadUsage = async (manual = false) => {
    await reloadUsage();
    if (document.visibilityState !== 'visible' || (!manual && !usageView(usage).needsSync)) return;
    const r = await syncUsage(manual);
    if (manual) {
      syncNote = !r ? '새로고침 실패' : r.status === 'rate_limited' ? `${Math.ceil(r.retry_after / 60)}분 뒤 다시 가능` : r.status === 'running' ? '갱신 중' : '';
      drawUsage();
    }
    if (r && (r.status === 'started' || r.status === 'running' || r.ingested)) {
      for (const ms of [4000, 10000]) setTimeout(reloadUsage, ms); // probe 는 몇 초 걸린다
    }
  };
  $('s-use-refresh')?.addEventListener('click', () => loadUsage(true));
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') loadUsage(); });
  loadWeather(); loadUsage();
  setInterval(loadWeather, 15 * 60 * 1000);
  setInterval(() => loadUsage(), 30 * 1000);
  setInterval(drawUsage, 30 * 1000);
}

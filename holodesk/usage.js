// 자비스 Holodesk — Claude 사용량 표시 로직 (DOM 없음, node 로 테스트 가능).
// 서버측 collect_usage.staleness()/effective_pct() 와 같은 기준: 창 초기화 시각이 지나면 0% 간주, 30분 넘게 갱신 없으면 오래됨.

export const STALE_MIN = 30;

function windowView(w, now) {
  const pct = w && Number.isFinite(w.used_pct) ? Math.min(100, Math.max(0, w.used_pct)) : null;
  const t = w?.resets_at ? Date.parse(w.resets_at) : NaN;
  const expired = pct !== null && Number.isFinite(t) && t <= now;
  return { pct, expired, resetsAt: Number.isFinite(t) ? t : null, shown: pct === null ? null : (expired ? 0 : pct) };
}

export function usageView(data, now = Date.now()) {
  const upd = data?.updated_at ? Date.parse(data.updated_at) : NaN;
  const ageMin = Number.isFinite(upd) ? Math.max(0, Math.floor((now - upd) / 60000)) : null;
  const five = windowView(data?.five_hour, now);
  const seven = windowView(data?.seven_day, now);
  const stale = ageMin === null || ageMin >= STALE_MIN;
  // 서버에 갱신을 부탁할 가치가 있는가: 오래됐거나, 창이 지나 옛 값만 남았을 때
  const needsSync = stale || five.expired || seven.expired;
  return { ageMin, stale, five, seven, needsSync };
}

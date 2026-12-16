// node holodesk/test/usage.test.mjs
import assert from 'node:assert/strict';
import { usageView, STALE_MIN } from '../usage.js';

const now = Date.parse('2026-12-07T01:00:00Z');
const iso = (m) => new Date(now - m * 60000).toISOString();
const fut = (m) => new Date(now + m * 60000).toISOString();

let v = usageView({ updated_at: iso(5), five_hour: { used_pct: 86, resets_at: fut(60) }, seven_day: { used_pct: 40, resets_at: fut(5000) } }, now);
assert.equal(v.five.shown, 86); assert.equal(v.five.expired, false); assert.equal(v.stale, false); assert.equal(v.needsSync, false);

v = usageView({ updated_at: iso(5), five_hour: { used_pct: 86, resets_at: iso(1) }, seven_day: { used_pct: 40, resets_at: fut(5000) } }, now);
assert.equal(v.five.expired, true); assert.equal(v.five.shown, 0); assert.equal(v.needsSync, true); assert.equal(v.seven.expired, false);

v = usageView({ updated_at: iso(STALE_MIN), five_hour: { used_pct: 10, resets_at: fut(60) } }, now);
assert.equal(v.stale, true); assert.equal(v.ageMin, STALE_MIN); assert.equal(v.seven.pct, null);

v = usageView(null, now);
assert.equal(v.stale, true); assert.equal(v.ageMin, null); assert.equal(v.five.pct, null); assert.equal(v.needsSync, true);

v = usageView({ updated_at: 'junk', five_hour: { used_pct: 'x' } }, now);
assert.equal(v.ageMin, null); assert.equal(v.five.pct, null);
console.log('usage.test.mjs ok');

import test from 'node:test';
import assert from 'node:assert/strict';
import { FlowState, STATIONS, layout, along, TRAVEL_S, WAIT_S, FADE_S, MAX_PULSES } from '../flowmap-core.js';

const TID = 't-20261205-101526';

test('a pulse travels, lands on its station with the outcome, then fades', () => {
  const s = new FlowState();
  assert.equal(s.active(0), false);                                  // 한가하면 그릴 것이 없다
  assert.ok(s.addPulse({ actor: 'brain', station: 'web', outcome: 'ok' }, 10));
  assert.equal(s.active(10), true);
  s.update(10 + TRAVEL_S / 2); assert.equal(s.pulses.length, 1);     // 아직 가는 중
  s.update(10 + TRAVEL_S + 0.01); assert.equal(s.pulses.length, 0);
  assert.equal(s.look('web', 10 + TRAVEL_S + 0.01).kind, 'ok');
  assert.ok(s.look('web', 10 + TRAVEL_S + 0.5).glow < 1);
  assert.equal(s.look('web', 10 + TRAVEL_S + FADE_S.ok + 0.1).kind, '');   // 다 옅어짐
  assert.equal(s.active(10 + TRAVEL_S + FADE_S.ok + 0.1), false);          // 루프가 멈춘다
});

test('deny is red and lasts longer; wait blinks until a result arrives or it times out', () => {
  const s = new FlowState();
  s.addPulse({ actor: 'brain', station: 'mail', outcome: 'deny' }, 0); s.update(1);
  assert.equal(s.look('mail', 1).kind, 'deny');
  assert.ok(FADE_S.deny > FADE_S.ok);
  s.addPulse({ actor: 'brain', station: 'mac', outcome: 'wait' }, 2); s.update(3);
  const a = s.look('mac', 3.0).blink, b = s.look('mac', 3.5).blink;
  assert.notEqual(a, b);                                              // 깜박인다
  assert.equal(s.look('mac', 3 + WAIT_S + 1).kind, '');               // 결과가 없어도 무한히 깜박이지 않는다
  s.addPulse({ actor: 'brain', station: 'mac', outcome: 'wait' }, 4); s.update(5);
  s.addPulse({ actor: 'brain', station: 'mac', outcome: 'ok' }, 6); s.update(7);
  assert.equal(s.look('mac', 7).kind, 'ok');                          // 결과가 오면 대기는 끝
});

test('rejects bad stations, outcomes and actors; unknown task actor gets a private placeholder node', () => {
  const s = new FlowState();
  for (const bad of [null, {}, { actor: 'brain', station: 'evil', outcome: 'ok' }, { actor: 'brain', station: 'web', outcome: 'x' },
                     { actor: '../x', station: 'web', outcome: 'ok' }, { actor: 5, station: 'web', outcome: 'ok' }, { station: 'web', outcome: 'ok' }]) {
    assert.equal(s.addPulse(bad, 0), false, JSON.stringify(bad));
  }
  assert.equal(s.pulses.length, 0);
  assert.ok(s.addPulse({ actor: TID, station: 'files', outcome: 'ok' }, 0));
  assert.equal(s.workers.get(TID).private, true);                     // 제목을 모르면 비공개 모양
});

test('worker nodes follow live tasks; private tasks show no title', () => {
  const s = new FlowState();
  s.setTasks([{ id: TID, title: '시장 조사 보고서 작성', status: 'running' }, { id: 't-20261205-101527', title: '엄마 병원 메일', status: 'running', private: true },
              { id: 't-20261205-101528', title: '끝난 일', status: 'done' }, { id: 'bad id', status: 'running' }, null]);
  assert.deepEqual([...s.workers.keys()], [TID, 't-20261205-101527']);
  assert.equal(s.workers.get(TID).label, '시장 조사 보고서'.slice(0, 8));
  const p = s.workers.get('t-20261205-101527');
  assert.equal(p.label, '비공개'); assert.ok(!JSON.stringify(p).includes('엄마'));
  s.setTasks([]); assert.equal(s.workers.size, 0);
  s.setTasks('nope'); assert.equal(s.workers.size, 0);
});

test('pulse list is capped', () => {
  const s = new FlowState();
  for (let i = 0; i < MAX_PULSES + 40; i++) s.addPulse({ actor: 'brain', station: 'web', outcome: 'ok' }, 0);
  assert.equal(s.pulses.length, MAX_PULSES);
});

test('layout puts every station inside the frame, user on top, and workers inside the ring', () => {
  const L = layout(480, 270, [TID, 't-20261205-101527']);
  for (const st of STATIONS) {
    const p = L.stations[st.id];
    assert.ok(p.x > 20 && p.x < 460 && p.y > 8 && p.y < 262, st.id);
  }
  assert.ok(L.stations.user.y < L.center.y);
  for (const id of [TID, 't-20261205-101527']) assert.ok(Math.abs(L.workers[id].x - L.center.x) < 100 && Math.abs(L.workers[id].y - L.center.y) < 70);
  assert.deepEqual(layout(480, 270, []).workers, {});
  assert.deepEqual(along({ x: 0, y: 0 }, { x: 10, y: 20 }, 0.5), { x: 5, y: 10 });
  assert.deepEqual(along({ x: 0, y: 0 }, { x: 10, y: 20 }, 9), { x: 10, y: 20 });
});

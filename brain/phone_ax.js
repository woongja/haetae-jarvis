// 자비스 phone: Accessibility helper (JXA, run by /usr/bin/osascript -l JavaScript).
// Read-only commands: probe, snap, menu, watch. Acting commands: press, menuclick, activate.
// Every command prints one JSON line on stdout (watch prints one line per change).
// Called only from brain/phone.py. No secrets pass through argv.
ObjC.import('Foundation');

function out(o) {
  const s = JSON.stringify(o) + "\n";
  $.NSFileHandle.fileHandleWithStandardOutput.writeData($(s).dataUsingEncoding($.NSUTF8StringEncoding));
}

const SE = Application('System Events');

function str(f) {
  try {
    const v = f();
    if (v === null || v === undefined) return '';
    if (typeof v === 'string') return v;
    if (typeof v === 'number' || typeof v === 'boolean') return String(v);
    return '';
  } catch (e) { return ''; }
}

function proc(name) {
  // byName() on a process that is not running is slow to fail (~1.5 s); check the list first.
  try {
    if (SE.processes.name().indexOf(name) < 0) return null;
    return SE.processes.byName(name);
  } catch (e) { return null; }
}

function batch(list, prop, n) {
  // One Apple event for a property across all elements; per-element fallback if it fails.
  try {
    const v = list[prop]();
    if (Array.isArray(v) && v.length === n) return v;
  } catch (e) {}
  const out = [];
  for (let i = 0; i < n; i++) {
    try { out.push(list[i][prop]()); } catch (e) { out.push(null); }
  }
  return out;
}

function clean(v) {
  if (v === null || v === undefined) return '';
  if (typeof v === 'string') return v;
  if (typeof v === 'number' || typeof v === 'boolean') return String(v);
  return '';
}

function actionList(list, n) {
  let names = null, descs = null;
  try { names = list.actions.name(); } catch (e) {}
  try { descs = list.actions.description(); } catch (e) {}
  const out = [];
  for (let i = 0; i < n; i++) {
    const ns = (names && names[i]) || [];
    const ds = (descs && descs[i]) || [];
    out.push(ns.map((x, j) => clean(x).split('\n')[0] + '|' + clean(ds[j])));
  }
  return out;
}

function walkKids(list, path, acc, depth, cap) {
  if (acc.length >= cap || depth > 14) return;
  let n = 0;
  try { n = list.length; } catch (e) { n = 0; }
  if (!n) return;
  const r = batch(list, 'role', n), sr = batch(list, 'subrole', n), nm = batch(list, 'name', n),
        d = batch(list, 'description', n), t = batch(list, 'title', n), v = batch(list, 'value', n);
  const a = actionList(list, n);
  for (let i = 0; i < n; i++) {
    if (acc.length >= cap) return;
    acc.push({ p: path.concat([i]), r: clean(r[i]), sr: clean(sr[i]), n: clean(nm[i]), d: clean(d[i]),
               t: clean(t[i]), v: clean(v[i]), a: a[i] });
    let kids = null;
    try { kids = list[i].uiElements; } catch (e) { kids = null; }
    if (kids) walkKids(kids, path.concat([i]), acc, depth + 1, cap);
  }
}

function snapProc(name, cap, onlyDialogs) {
  const p = proc(name);
  if (!p) return { running: false, windows: 0, nodes: [] };
  const w = p.windows;
  let n = 0;
  try { n = w.length; } catch (e) { n = 0; }
  const acc = [];
  if (!onlyDialogs) {
    walkKids(w, [], acc, 0, cap);
    return { running: true, windows: n, nodes: acc };
  }
  // NotificationCenter keeps desktop widgets as windows (subrole AXUnknown); banners and
  // alerts come in a separate "Notification Center" window. Walk only the non-widget ones.
  const sr = batch(w, 'subrole', n), nm = batch(w, 'name', n);
  for (let i = 0; i < n; i++) {
    const s = clean(sr[i]), m = clean(nm[i]);
    if (s === 'AXUnknown' && m.indexOf('Notification') < 0 && m.indexOf('알림') < 0) continue;
    acc.push({ p: [i], r: 'AXWindow', sr: s, n: m, d: '', t: '', v: '', a: [] });
    walkKids(w[i].uiElements, [i], acc, 1, cap);
  }
  return { running: true, windows: n, nodes: acc };
}

function resolve(name, path) {
  const p = proc(name);
  if (!p) throw new Error('process not running: ' + name);
  let el = p.windows[path[0]];
  for (let k = 1; k < path.length; k++) el = el.uiElements[path[k]];
  return el;
}

function menuOf(p, titles) {
  const items = p.menuBars[0].menuBarItems;
  for (const t of titles) {
    try {
      const m = items.byName(t).menus[0];
      m.menuItems.length;
      return m;
    } catch (e) {}
  }
  throw new Error('menu not found: ' + titles.join('/'));
}

function menuItems(m, withSubs) {
  const list = m.menuItems;
  const n = list.length;
  const names = batch(list, 'name', n), en = batch(list, 'enabled', n);
  let marks = null;
  try { marks = list.attributes.byName('AXMenuItemMarkChar').value(); } catch (e) { marks = null; }
  const out = [];
  for (let i = 0; i < n; i++) {
    let mk = marks && marks.length === n ? marks[i] : null;
    if (mk === null) { try { mk = list[i].attributes.byName('AXMenuItemMarkChar').value(); } catch (e) { mk = ''; } }
    const o = { i: i, name: clean(names[i]), enabled: en[i], mark: clean(mk) };
    if (withSubs.indexOf(o.name) >= 0) {
      try {
        const subs = list[i].menus();
        if (subs.length > 0) o.sub = menuItems(subs[0], []);
      } catch (e) {}
    }
    out.push(o);
  }
  return out;
}

function run(argv) {
  const cmd = argv[0];
  try {
    if (cmd === 'probe') {
      const p = proc('NotificationCenter');
      const n = p ? p.windows.length : -1;
      out({ ok: true, notification_windows: n });
    } else if (cmd === 'snap') {
      const names = (argv[1] || 'NotificationCenter').split(',');
      const cap = parseInt(argv[2] || '300', 10);
      const r = {};
      for (const n of names) r[n] = snapProc(n, cap, n === 'NotificationCenter' && argv[3] !== 'all');
      out({ ok: true, procs: r });
    } else if (cmd === 'press') {
      const el = resolve(argv[1], JSON.parse(argv[2]));
      const want = argv[3] || '';
      let done = false;
      if (want) {
        const acts = el.actions();
        for (let k = 0; k < acts.length; k++) {
          const n = str(() => acts[k].name());
          const d = str(() => acts[k].description());
          if (n.indexOf(want) >= 0 || d === want) { acts[k].perform(); done = true; break; }
        }
      }
      // Named action requested but not found: do NOT fall back to AXPress (the tree may have
      // changed and the element could be something else).
      if (!done && !want) { el.actions.byName('AXPress').perform(); done = true; }
      out({ ok: done, error: done ? undefined : 'action not found: ' + want });
    } else if (cmd === 'menu') {
      const p = proc(argv[1]);
      if (!p) { out({ ok: false, error: 'not running' }); return; }
      const m = menuOf(p, argv[2].split(','));
      out({ ok: true, items: menuItems(m, (argv[3] || '').split(',')) });
    } else if (cmd === 'menuclick') {
      const p = proc(argv[1]);
      if (!p) { out({ ok: false, error: 'not running' }); return; }
      const m = menuOf(p, argv[2].split(','));
      const path = JSON.parse(argv[3]);
      let it = m.menuItems[path[0]];
      if (path.length > 1) it = it.menus[0].menuItems[path[1]];
      it.click();
      out({ ok: true });
    } else if (cmd === 'hide') {
      const p = proc(argv[1]);
      if (p) p.visible = false;
      out({ ok: true, running: !!p });
    } else if (cmd === 'activate') {
      Application(argv[1]).activate();
      out({ ok: true });
    } else if (cmd === 'watch') {
      // Poll NotificationCenter (cheap when it has no windows); emit only on change.
      const interval = parseFloat(argv[1] || '0.8');
      const cap = parseInt(argv[2] || '120', 10);
      let last = '';
      let beat = Date.now();
      while (true) {
        const s = snapProc('NotificationCenter', cap, true);
        const sig = JSON.stringify(s.nodes.map(n => [n.r, n.n, n.d, n.t, n.v, n.a.length]));
        if (sig !== last) {
          last = sig;
          out({ ok: true, ev: 'nc', ts: Date.now(), snap: s });
        } else if (Date.now() - beat > 60000) {
          out({ ok: true, ev: 'beat', ts: Date.now() });
          beat = Date.now();
        }
        delay(interval);
      }
    } else {
      out({ ok: false, error: 'unknown command' });
    }
  } catch (e) {
    out({ ok: false, error: String(e), code: (e && e.errorNumber) || null });
  }
}

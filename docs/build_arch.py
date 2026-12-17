"""Render docs/architecture-{ko,en}.png from one HTML template (headless Chrome)."""
import html, pathlib, subprocess

T = {
 "ko": dict(
  io="입출력", io_items=[("음성","Holodesk · 웨이크워드 “해태”"),("HUD","말풍선 · 승인 카드"),("전화","FaceTime 오디오"),("문자","iMessage 승인 코드"),("CLI","터미널 명령"),("화면","Eye · 실시간 동행")],
  brain="브레인", b1=("브레인 세션","Claude Code · 답하고 요청만"), b2=("데몬 규칙","외부 내용 격리 · 의도 검증"), b3=("승인 게이트","판단은 코드가 · AI는 승인 불가"),
  harness="하네스 · 모든 도구 호출 검사 (허용 없이 차단만)", orch=("작업 오케스트레이터","작업마다 별도 프로세스 · 전용 폴더"), subs="서브에이전트 · 수집 · 작성 · 분석",
  run="실행", run_items=[("브라우저","허락한 사이트만"),("메일·일정","Gmail · 캘린더"),("Mac·크롬","파일 · 앱 · 탭"),("앱 조작","손쉬운 사용"),("웹 검색","조사 작업")],
  mem=("기억","Obsidian 볼트 · 그래프 기억"), mem2="외부에서 온 기억은 격리 후 승인", out=("결과 폴더","작업 결과물 · 덮어쓰기 없음"),
  estop="긴급 정지  ⌃⌥⌘ 1초 — 모든 층 즉시 정지",
  inner="내부 보안", inner_sub="하네스 차단 · 작업 격리 · 기억 격리 · 승인 게이트",
  outer="외부 보안", outer_sub="외부 내용 격리 · 보내기·쓰기 승인 · 사이트 범위 · 내부망 차단",
  card="보안 원칙", rules=["판단은 코드가, AI는 제안만","메일·웹·화면을 읽은 뒤엔 권한이 줄어든다","보내기·쓰기는 한 번 묻고, 결제는 문자 승인","만드는 쪽과 검증하는 쪽을 나눈다"],
  legend=[("io","입출력"),("core","코어·실행"),("sec","보안·승인"),("store","저장소"),("zin","내부 보안"),("zout","외부 보안")], font="Pretendard"),
 "en": dict(
  io="Input / Output", io_items=[("Voice","Holodesk · wake word “Haetae”"),("HUD","bubble · approval cards"),("Phone","FaceTime audio"),("SMS","iMessage approval code"),("CLI","terminal commands"),("Screen","Eye · live companion")],
  brain="Brain", b1=("Brain session","Claude Code · answers, only requests"), b2=("Daemon rules","external-content taint · intent check"), b3=("Approval gate","code decides · AI can't approve"),
  harness="Harness · every tool call checked (deny-only)", orch=("Task orchestrator","one process + folder per task"), subs="Subagents · collect · write · analyze",
  run="Actions", run_items=[("Browser","allowed sites only"),("Mail · Calendar","Gmail · Calendar"),("Mac · Chrome","files · apps · tabs"),("App control","Accessibility"),("Web search","research tasks")],
  mem=("Memory","Obsidian vault · graph memory"), mem2="external facts quarantined until approved", out=("Results folder","task outputs · never overwritten"),
  estop="Emergency stop  ⌃⌥⌘ 1 s — halts every layer",
  inner="Internal security", inner_sub="harness deny · task isolation · memory quarantine · approval gate",
  outer="External security", outer_sub="external-content taint · send/write approval · site scope · no local network",
  card="Security principles", rules=["Code decides; the AI only proposes","Reading mail, web or screen lowers privileges","Sends ask once; payments need an SMS code","Builders and verifiers are kept separate"],
  legend=[("io","I/O"),("core","core · actions"),("sec","security · approval"),("store","storage"),("zin","internal security"),("zout","external security")], font="Pretendard"),
}

CSS = """
:root{--bg:#0a0e16;--panel:#0f1522;--io:#22d3ee;--core:#34d399;--sec:#fb7185;--store:#a78bfa;--wire:#f59e0b;--zin:#60a5fa;--zout:#fbbf24;--txt:#e5e7eb;--dim:#94a3b8}
*{box-sizing:border-box;margin:0}body{background:var(--bg);color:var(--txt);font-family:'%(font)s',-apple-system,sans-serif;width:1600px;padding:48px}
.frame{border:2px dashed var(--zout);border-radius:18px;padding:40px;background:radial-gradient(#1a2233 1px,transparent 1px) 0 0/22px 22px}
.lab{font-weight:700;font-size:16px;letter-spacing:.02em;margin:0 0 12px 4px}
.row{display:flex;gap:16px}.box{flex:1;border:2px solid;border-radius:12px;padding:16px 10px;text-align:center}
.box b{display:block;font-size:20px;margin-bottom:6px}.box span{font-size:14px;color:var(--dim)}
.io{border-color:var(--io);background:#0c2733}.core{border-color:var(--core);background:#0b2a22}.sec{border-color:var(--sec);background:#2e1520}.store{border-color:var(--store);background:#1e1838}
.layer{border:2px dashed;border-radius:16px;padding:20px;margin-top:8px}
.arrow{text-align:center;color:#64748b;font-size:26px;line-height:34px}
.main{display:flex;gap:24px;align-items:stretch}.left{flex:1}.right{width:330px;display:flex;flex-direction:column;gap:16px;justify-content:center}.right .box{flex:none;padding:26px 10px}
.sub{margin-top:14px;border:1px solid #475569;border-radius:10px;padding:12px;text-align:center;background:#111827;font-size:17px}
.estop{margin-top:26px;border:2px solid var(--sec);border-radius:12px;padding:14px;text-align:center;font-weight:700;font-size:19px;color:#fecdd3;background:#3b0d18}
.legend{display:flex;gap:26px;margin-top:22px;font-size:14px;color:var(--dim)}.legend i{display:inline-block;width:14px;height:14px;border:2px solid;border-radius:3px;margin-right:6px;vertical-align:-2px}
.card{margin-top:28px;border:1px solid #1f2937;border-radius:14px;padding:24px 28px;background:var(--panel)}
.card h3{font-size:20px;margin-bottom:12px}.card h3:before{content:'● ';color:var(--sec)}.card li{font-size:17px;color:#cbd5e1;margin:6px 0 6px 20px}
.zone{display:flex;justify-content:space-between;align-items:baseline;margin:0 4px 18px}.zone b{font-size:19px}.zone span{font-size:14px;color:var(--dim)}
.inner{border:2px dashed var(--zin);border-radius:18px;padding:22px;margin:6px 0;background:rgba(96,165,250,.04)}
"""

def box(cls, t, s): return f'<div class="box {cls}"><b>{html.escape(t)}</b><span>{html.escape(s)}</span></div>'

def page(d):
    io = "".join(box("io", *x) for x in d["io_items"])
    run = "".join(box("core", *x) for x in d["run_items"])
    leg = "".join(f'<span><i style="border-color:var(--{c});border-style:{'dashed' if c.startswith('z') else 'solid'}"></i>{html.escape(n)}</span>' for c, n in d["legend"])
    rules = "".join(f"<li>{html.escape(r)}</li>" for r in d["rules"])
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>{CSS % d}</style></head><body><div class="frame">
<div class="zone"><b style="color:var(--zout)">{d['outer']}</b><span>{html.escape(d['outer_sub'])}</span></div>
<div class="lab" style="color:var(--io)">{d['io']}</div><div class="row">{io}</div>
<div class="arrow">▼</div>
<div class="inner"><div class="zone"><b style="color:var(--zin)">{d['inner']}</b><span>{html.escape(d['inner_sub'])}</span></div>
<div class="main"><div class="left">
 <div class="layer" style="border-color:var(--core)"><div class="lab" style="color:var(--core)">{d['brain']}</div>
  <div class="row">{box('core',*d['b1'])}{box('core',*d['b2'])}{box('sec',*d['b3'])}</div></div>
 <div class="arrow">▼</div>
 <div class="layer" style="border-color:var(--sec)"><div class="lab" style="color:var(--sec)">{d['harness']}</div>
  <div class="row">{box('core',*d['orch'])}</div><div class="sub">{html.escape(d['subs'])}</div></div>
 </div><div class="right">{box('store',*d['mem'])}<div style="font-size:14px;color:var(--dim);text-align:center;margin-top:-8px">{html.escape(d['mem2'])}</div>{box('store',*d['out'])}</div></div></div>
<div class="arrow">▼</div>
<div class="lab" style="color:var(--core)">{d['run']}</div><div class="row">{run}</div>
<div class="estop">{html.escape(d['estop'])}</div>
<div class="legend">{leg}</div></div></body></html>"""

here = pathlib.Path(__file__).parent
chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
for lang, d in T.items():
    h = here / f"architecture-{lang}.html"
    h.write_text(page(d), encoding="utf-8")
    subprocess.run([chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=2",
                    f"--screenshot={here / f'architecture-{lang}.png'}", "--window-size=1600,1150", h.as_uri()],
                   check=True, capture_output=True, timeout=60)
    print("ok", lang)

#!/usr/bin/env python3
"""Claude 사용량 수집기 -> holodesk/data/usage.json (stdlib only, run: python3 -I collect_usage.py).

공식 CLI 출력만 쓴다. OAuth 토큰/키체인/비공개 엔드포인트는 건드리지 않는다.

모드
  (기본) --probe      `claude -p` 로 작은 haiku 질문 1회 -> stream-json 의 rate_limit_event 파싱
  --statusline        Claude Code statusLine 입력(stdin JSON)의 rate_limits 를 기록.
                      --chain "CMD" 를 주면 같은 stdin 을 CMD 에 넘겨 그 출력을 그대로 내보낸다.
  --stdin-event       stdin 의 JSON 한 개(rate_limit_event 또는 statusline 입력)를 기록

  --ingest            (brain 데몬이 쓴다) ~/.openjarvis/brain/tasks/*.stdout.jsonl 에서 더 새로운 rate_limit_event 를 찾아 기록 (비용 0)
  --if-stale          usage.json 이 30분보다 오래됐을 때만: ingest -> 그래도 오래됐으면 probe

재사용: from collect_usage import write_usage; write_usage(event_dict)
  staleness(data, now) / effective_pct(window, now): UI/doctor/tasks 가 같은 기준을 쓴다 (창 초기화 = 0% 간주).
  event_dict 는 stream-json 의 rate_limit_event 줄, 또는 statusLine 입력 JSON 어느 쪽이든 된다.
  값을 하나도 못 읽으면 파일을 건드리지 않고 None 을 돌려준다.
"""
import datetime
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "data", "usage.json")
TASK_LOGS = os.path.join(os.path.expanduser("~"), ".openjarvis", "brain", "tasks")
EXTRA_KEYS = ("status", "rateLimitType", "overageStatus", "isUsingOverage")  # extra 에 남기는 필드 (단순 타입만)
TAIL_BYTES = 1024 * 1024        # 로그는 끝 1MB 만 읽는다
MAX_LOG_BYTES = 256 * 1024 * 1024  # 이보다 큰 로그는 건너뛴다
_ingest_cache = {}              # (path, mtime_ns, size) -> (event, at)
STALE_MIN = 30  # 이보다 오래 갱신 안 됐으면 "오래됨" (UI 회색, probe 후보)


def _parse_iso(x):
    try:
        d = datetime.datetime.fromisoformat(str(x).replace("Z", "+00:00"))
        return d if d.tzinfo else d.astimezone()
    except (TypeError, ValueError):
        return None


def effective_pct(w, now=None):
    """창 하나의 '지금 의미 있는' 사용률. 초기화 시각이 지났으면 0 (저장된 값은 옛 창의 것)."""
    if not isinstance(w, dict) or w.get("used_pct") is None:
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    r = _parse_iso(w.get("resets_at"))
    if r is not None and r <= now:
        return 0.0
    try:
        return float(w["used_pct"])
    except (TypeError, ValueError):
        return None


def staleness(data, now=None):
    """-> {age_min:int|None, stale:bool, five_hour:{pct,expired}, seven_day:{pct,expired}}"""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    data = data if isinstance(data, dict) else {}
    upd = _parse_iso(data.get("updated_at"))
    age = None if upd is None else max(0, int((now - upd).total_seconds() // 60))
    out = {"age_min": age, "stale": age is None or age >= STALE_MIN}
    for k in ("five_hour", "seven_day"):
        w = data.get(k)
        r = _parse_iso(w.get("resets_at")) if isinstance(w, dict) else None
        out[k] = {"pct": effective_pct(w, now), "expired": bool(r is not None and r <= now)}
    return out


def _iso(epoch):
    if epoch is None:
        return None
    return datetime.datetime.fromtimestamp(float(epoch), datetime.timezone.utc).isoformat()


def _window(pct, resets_at):
    if pct is None:
        return None
    return {"used_pct": round(float(pct), 1), "resets_at": _iso(resets_at)}


def parse_event(ev):
    """-> (windows dict, source, extra) ; windows 는 five_hour / seven_day 키."""
    if not isinstance(ev, dict):
        return {}, None, {}
    wins, extra, source = {}, {}, None
    info = ev.get("rate_limit_info")
    if isinstance(info, dict):  # stream-json. utilization 은 0.0~1.0 비율 (SDK 문서)
        source = "stream-json rate_limit_event"
        uw = info.get("unifiedWindows") or {}
        for key in ("five_hour", "seven_day"):
            w = uw.get(key)
            if isinstance(w, dict) and w.get("utilization") is not None:
                wins[key] = _window(w["utilization"] * 100, w.get("resetsAt"))
        # 모델별 창(예: seven_day_opus)이 unifiedWindows 에 실리면 그대로 extra 로 보존
        for key, w in uw.items():
            if key not in ("five_hour", "seven_day") and isinstance(w, dict) and w.get("utilization") is not None \
                    and isinstance(key, str) and len(key) <= 40:
                extra[key] = _window(w["utilization"] * 100, w.get("resetsAt"))
        for k in EXTRA_KEYS:
            v = info.get(k)
            if isinstance(v, (bool, int, float)):
                extra[k] = v
            elif isinstance(v, str):
                extra[k] = v[:40]
    rl = ev.get("rate_limits")
    if isinstance(rl, dict):  # statusLine 입력. used_percentage 는 0~100
        source = "statusline rate_limits"
        for key in ("five_hour", "seven_day"):
            w = rl.get(key)
            if isinstance(w, dict) and w.get("used_percentage") is not None:
                wins[key] = _window(w["used_percentage"], w.get("resets_at"))
        sl = rl.get("spend_limit")
        if isinstance(sl, dict):
            extra["spend_limit"] = {k: (v[:40] if isinstance(v, str) else v) for k, v in sl.items()
                                    if k in ("used_percentage", "resets_at", "used_usd", "limit_usd", "period")
                                    and isinstance(v, (str, int, float))}
    return wins, source, extra


def write_usage(event_dict, out_path=OUT, at=None):
    """at: 이벤트가 실제로 생긴 시각(aware datetime). 주면 updated_at 에 쓰고, 이미 더 새로운 기록이 있으면 덮지 않는다."""
    wins, source, extra = parse_event(event_dict)
    if not wins:
        return None
    try:
        with open(out_path, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, ValueError):
        prev = {}
    if at is not None:
        pu = _parse_iso(prev.get("updated_at"))
        if pu is not None and pu >= at:
            return None
    stamp = at if at is not None else datetime.datetime.now(datetime.timezone.utc)
    data = {
        "updated_at": stamp.astimezone().isoformat(timespec="seconds"),
        "five_hour": wins.get("five_hour") or prev.get("five_hour"),
        "seven_day": wins.get("seven_day") or prev.get("seven_day"),
        "extra": extra,
        "source": source,
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(out_path), prefix=".usage-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, out_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return data


def find_claude():
    p = os.environ.get("CLAUDE_BIN") or shutil.which("claude")
    if p:
        return p
    for c in (os.path.expanduser("~/.local/bin/claude"), "/opt/homebrew/bin/claude", "/usr/local/bin/claude"):
        if os.access(c, os.X_OK):
            return c
    return None


def run_probe(timeout=90, out_path=OUT):
    """작은 haiku 질문 1회 -> 마지막 rate_limit_event 기록. 성공하면 data, 못 읽으면 None. 사용량을 조금 쓴다."""
    exe = find_claude()
    if not exe:
        return None
    cmd = [exe, "-p", "ok", "--model", "haiku", "--output-format", "stream-json", "--verbose",
           "--no-session-persistence", "--setting-sources", "", "--tools", ""]
    home = os.path.expanduser("~")
    env = {"PATH": os.pathsep.join([os.path.dirname(exe), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]),
           "HOME": home, "LANG": os.environ.get("LANG", "en_US.UTF-8"),
           # without USER the macOS keychain lookup fails and claude answers "Not logged in" (2026-12-13)
           "USER": os.environ.get("USER") or os.path.basename(home), "LOGNAME": os.environ.get("LOGNAME") or os.path.basename(home)}
    with tempfile.TemporaryDirectory(prefix="usage-probe-") as cwd:  # 프로젝트 CLAUDE.md 등을 읽지 않게 빈 폴더에서 실행
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env, cwd=cwd)
    last = None
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "rate_limit_event":
            last = ev
    return write_usage(last, out_path) if last else None


def _tail_best_event(path, st):
    """로그 끝 TAIL_BYTES 안에서 가장 새로운 rate_limit_event -> (event, at). (path, mtime, size) 로 캐시."""
    key = (path, st.st_mtime_ns, st.st_size)
    if key in _ingest_cache:
        return _ingest_cache[key]
    best, best_at = None, None
    with open(path, "rb") as fh:
        start = max(0, st.st_size - TAIL_BYTES)
        fh.seek(start)
        data = fh.read(TAIL_BYTES)
    lines = data.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # 잘린 첫 줄
    fallback = datetime.datetime.fromtimestamp(st.st_mtime, datetime.timezone.utc)
    for line in lines:
        if '"rate_limit_event"' not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict) or not parse_event(ev)[0]:
            continue
        at = _parse_iso(ev.get("written_at")) or fallback  # written_at 없으면 파일 수정 시각
        if best_at is None or at > best_at:
            best, best_at = ev, at
    if len(_ingest_cache) > 64:
        _ingest_cache.clear()
    _ingest_cache[key] = (best, best_at)
    return best, best_at


def ingest_logs(log_dir=TASK_LOGS, out_path=OUT, max_files=8):
    """작업 프로세스 로그의 rate_limit_event 중 usage.json 보다 새로운 것을 반영한다 (비용 0).
    brain 데몬이 작업 종료 때 부른다 (Holodesk 서버는 부르지 않는다). 최근 수정된 max_files 개의 끝 1MB 만 읽는다."""
    try:
        files = sorted(glob.glob(os.path.join(log_dir, "*.stdout.jsonl")), key=os.path.getmtime, reverse=True)[:max_files]
    except OSError:
        return None
    best, best_at = None, None
    for f in files:
        try:
            st = os.stat(f)
            if st.st_size > MAX_LOG_BYTES:
                continue
            ev, at = _tail_best_event(f, st)
        except OSError:
            continue
        if ev is not None and (best_at is None or at > best_at):
            best, best_at = ev, at
    return write_usage(best, out_path, at=best_at) if best else None


def probe():
    data = run_probe()
    if data is None:
        print("rate_limit_event 를 못 읽었어요 (claude 없음/응답 없음)", file=sys.stderr)
        return 1
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def if_stale(out_path=OUT):
    def cur():
        try:
            with open(out_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}
    if not staleness(cur())["stale"]:
        return cur()
    ingest_logs(out_path=out_path)
    if staleness(cur())["stale"]:
        run_probe(out_path=out_path)
    return cur()


def statusline(chain):
    raw = sys.stdin.read()
    try:
        write_usage(json.loads(raw))
    except Exception:
        pass  # 상태줄은 절대 깨지면 안 된다
    if chain:
        try:
            r = subprocess.run(chain, shell=True, input=raw, capture_output=True, text=True, timeout=10)
            sys.stdout.write(r.stdout)
        except Exception:
            pass
    return 0


def main(argv):
    if "--statusline" in argv:
        chain = argv[argv.index("--chain") + 1] if "--chain" in argv and argv.index("--chain") + 1 < len(argv) else None
        return statusline(chain)
    if "--stdin-event" in argv:
        d = write_usage(json.loads(sys.stdin.read()))
        print(json.dumps(d, ensure_ascii=False, indent=2) if d else "no data")
        return 0 if d else 1
    if "--ingest" in argv:
        d = ingest_logs()
        print(json.dumps(d, ensure_ascii=False, indent=2) if d else "새 이벤트 없음")
        return 0
    if "--if-stale" in argv:
        print(json.dumps(if_stale(), ensure_ascii=False, indent=2))
        return 0
    return probe()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

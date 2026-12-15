#!/usr/bin/env python3
"""종료 작업의 영속 큐와 일회성 로컬 사용량 대조. macOS·Linux·Windows 공용(Windows는 Python 3.8+)."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

KINDS = ("in", "out", "cr", "cw", "th")
_ACCOUNT_UNSET = object()
_account_cache = _ACCOUNT_UNSET
_antigravity_cache = _ACCOUNT_UNSET


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _try_lock(stream):
    """워커 단일 실행 잠금(비차단). 잡았으면 True, 다른 워커가 쥐고 있으면 False.
    POSIX는 flock, Windows는 msvcrt 바이트 잠금 — 둘 다 프로세스가 죽으면 OS가 풀어 준다."""
    if sys.platform == "win32":
        import msvcrt
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def read_json(path, default=None):
    try:
        # Windows 기본 인코딩(cp949)이 아니라 항상 UTF-8 — 작업 파일·.claude.json은 UTF-8이다
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# 큐·캐시 디렉터리 권한. POSIX는 0700. Windows의 Python 3.13+는 mode=0o700을 '만든 주체(OWNER RIGHTS)만' ACL로
# 바꾸는데, 관리자 권한 프로세스가 만들면 주체가 Administrators 그룹이 되어 일반 권한 훅·플러셔가 폴더를 못 읽는다
# (실기 실측: pending이 비어 보여 설치 보고·종료 큐가 처리되지 않음). Windows에서는 사용자 프로필 ACL을 그대로 상속한다.
def _dir_mode():
    return 0o777 if sys.platform == "win32" else 0o700


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=_dir_mode())
    fd, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        if sys.platform != "win32":   # 디렉터리 fsync는 POSIX 전용 (Windows는 디렉터리를 열 수 없다)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def normalize(u, agent):
    if agent == "codex-cli":
        return {"in": max(0, int(u.get("input_tokens") or 0) - int(u.get("cached_input_tokens") or 0)),
                "out": int(u.get("output_tokens") or 0), "cr": int(u.get("cached_input_tokens") or 0),
                "cw": int(u.get("cache_write_input_tokens") or 0),
                "th": int(u.get("reasoning_output_tokens") or 0)}
    details = u.get("output_tokens_details") or {}
    return {"in": int(u.get("input_tokens") or 0), "out": int(u.get("output_tokens") or 0),
            "cr": int(u.get("cache_read_input_tokens") or 0), "cw": int(u.get("cache_creation_input_tokens") or 0),
            "th": int(details.get("thinking_tokens") or 0) if isinstance(details, dict) else 0}


def snapshot(path, agent, sid, run_id, *, quiet_seconds=0, limit=None):
    if agent == "antigravity":
        return _antigravity_module().snapshot(path, sid, run_id, quiet_seconds=quiet_seconds, limit=limit)
    result = {"agent": agent, "session_id": sid, "run_id": run_id,
              "source": "transcript", "complete": False, "samples": []}
    if not path or not path.is_file():
        return {**result, "issue": "missing_source"}
    before = path.stat()
    if time.time() - before.st_mtime < quiet_seconds:
        return {**result, "issue": "active_deferred"}
    acc = defaultdict(lambda: {k: 0 for k in KINDS})
    samples = []
    current_model = "unknown"
    incomplete = False
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                ev = json.loads(line)
            except ValueError:
                incomplete = True
                continue
            if not isinstance(ev, dict):
                continue
            pl = ev.get("payload")
            if agent == "codex-cli":
                if isinstance(pl, dict) and ev.get("type") == "turn_context" and pl.get("model"):
                    current_model = str(pl["model"])[:60]
                if not isinstance(pl, dict) or pl.get("type") != "token_count":
                    continue
                info = pl.get("info") or {}
                usage = info.get("total_token_usage") if isinstance(info, dict) else None
                if not isinstance(usage, dict):
                    continue
                value = normalize(usage, agent)
                model = current_model
            else:
                msg = ev.get("message")
                if ev.get("type") != "assistant" or not isinstance(msg, dict) or msg.get("model") == "<synthetic>":
                    continue
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue
                model = str(msg.get("model") or "unknown")[:60]
                for k, n in normalize(usage, agent).items():
                    acc[model][k] += n
                value = dict(acc[model])
            try:
                ts = datetime.fromisoformat(str(ev.get("timestamp") or "").replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    raise ValueError
                ts = ts.astimezone(timezone.utc).isoformat()
            except ValueError:
                incomplete = True
                continue
            point = {"ts": ts, "model": model, "cum": value}
            if samples and samples[-1]["ts"] > ts:
                incomplete = True
            if (samples and samples[-1]["model"] == model and samples[-1]["ts"][:13] == ts[:13]
                    and all(value[k] >= samples[-1]["cum"][k] for k in KINDS)):
                samples[-1] = point
            else:
                samples.append(point)
    after = path.stat()
    if (after.st_mtime_ns, after.st_size) != (before.st_mtime_ns, before.st_size):
        return {**result, "issue": "active_deferred"}
    if len(samples) > 4000:
        return {**result, "issue": "source_too_large"}
    result.update(samples=samples, complete=not incomplete)
    if incomplete:
        result["issue"] = "incomplete_source"
    return result


def frontend():
    if sys.platform == "win32":
        # ps가 없다. Windows 수집기(report.ps1)가 이미 판별·캐시한 값을 --frontend로 넘긴다 — 못 받았을 때의 기본값.
        return "cli"
    try:
        output = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True,
                                text=True, timeout=0.5, check=False).stdout
        parents = {}
        for line in output.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) == 3:
                parents[int(parts[0])] = (int(parts[1]), parts[2])
        pid = os.getppid()
        for _ in range(10):
            pid, command = parents.get(pid, (0, ""))
            if "/Applications/Claude.app/" in command or "/Applications/Codex.app/" in command:
                return "app"
            if ("claude" in command and (" -p" in command or " --print" in command)) or "codex exec " in command:
                return "auto"
            if not pid:
                break
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return "cli"


def _account_module():
    """collector/account.py를 이 파일 옆에서 불러온다(sys.path 의존 없음). 없거나 깨졌으면 None."""
    global _account_cache
    if _account_cache is _ACCOUNT_UNSET:
        module = None
        try:
            path = Path(__file__).with_name("account.py")
            if path.is_file():
                spec = importlib.util.spec_from_file_location("madison_collector_account", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
        except Exception:
            module = None
        _account_cache = module
    return _account_cache


def _antigravity_module():
    global _antigravity_cache
    if _antigravity_cache is _ACCOUNT_UNSET:
        spec = importlib.util.spec_from_file_location("madison_antigravity", Path(__file__).with_name("antigravity.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _antigravity_cache = module
    return _antigravity_cache


# ── 세션 누적 토큰 추출 — report.sh의 extract_tokens(jq)와 같은 규칙의 Python 구현 ──
# Windows 수집기(report.ps1)가 turn_done에서 `worker.py tokens`로 부른다. 결과는 세션 **누적** 맵 {model: {in,out,cr,cw,th}}.
#   Claude : assistant 줄의 최상위 message.usage만 모델별 합산(iterations[]는 같은 값의 반복이라 제외), <synthetic> 제외,
#            사이드체인(서브에이전트) 포함, 파싱 안 되는 줄은 무시.
#   Codex  : 마지막 token_count의 info.total_token_usage(세션 누적 카운터). cached_input_tokens는 input의 부분집합이라 분리.
# jq와 다른 점은 하나: 숫자가 아닌 usage 값(문자열 등)이 든 줄을 jq는 전체 실패로 처리하지만 여기서는 그 줄만 건너뛴다.
# 큰 전사본(수십 MB)을 매 턴 전부 다시 읽지 않도록 (오프셋, 직전 바이트 해시, 누적값)을 캐시하고 덧붙은 부분만 읽는다.
# 캐시가 맞지 않으면(파일이 줄었거나 앞부분이 바뀜) 처음부터 다시 읽는다 — 결과는 항상 전체 읽기와 같다.
_TOKEN_CACHE_VERSION = 1
_SIG_BYTES = 256
_CHUNK_BYTES = 4 * 1024 * 1024   # 한 번에 읽는 양 = 메모리 상한이자 체크포인트 간격


def _num(value):
    """jq의 `// 0`: null·false는 0. 숫자는 그대로. jq가 에러를 내는 값(문자열·true·배열)은 None."""
    if value is None or value is False:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if float(value).is_integer() else value


def _claude_usage(ev):
    """assistant 줄 하나 → (모델, {in,out,cr,cw,th}) 또는 None(집계 대상 아님)."""
    if not isinstance(ev, dict) or ev.get("type") != "assistant":
        return None
    msg = ev.get("message")
    if not isinstance(msg, dict):
        return None
    model = msg.get("model")
    if model == "<synthetic>":
        return None
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return None
    key = "unknown" if model is None or model is False else model   # jq `.message.model // "unknown"`
    if not isinstance(key, str):
        return None
    details = usage.get("output_tokens_details")
    if details is None or details is False:
        thinking = None
    elif isinstance(details, dict):
        thinking = details.get("thinking_tokens")
    else:
        return None
    values = [_num(usage.get("input_tokens")), _num(usage.get("output_tokens")), _num(usage.get("cache_read_input_tokens")),
              _num(usage.get("cache_creation_input_tokens")), _num(thinking)]
    if any(v is None for v in values):
        return None
    return key, dict(zip(KINDS, values))


def _codex_usage(ev):
    """token_count 줄 하나 → 누적 사용량 {in,out,cr,cw,th} 또는 None."""
    if not isinstance(ev, dict):
        return None
    pl = ev.get("payload")
    if not isinstance(pl, dict) or pl.get("type") != "token_count":
        return None
    info = pl.get("info")
    usage = info.get("total_token_usage") if isinstance(info, dict) else None
    if not isinstance(usage, dict):
        return None
    values = [_num(usage.get(k)) for k in ("input_tokens", "cached_input_tokens", "output_tokens",
                                           "cache_write_input_tokens", "reasoning_output_tokens")]
    if any(v is None for v in values):
        return None
    inp, cached, out, cw, th = values
    return {"in": max(0, inp - cached), "out": out, "cr": cached, "cw": cw, "th": th}


def _json_lines(chunks):
    for raw in chunks:
        raw = raw.strip()
        if not raw:
            continue
        try:
            yield json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue


def _fold_claude(acc, events):
    for ev in events:
        item = _claude_usage(ev)
        if item:
            model, delta = item
            cur = acc.setdefault(model, {k: 0 for k in KINDS})
            for k in KINDS:
                cur[k] += delta[k]


def _fold_codex(last, events):
    for ev in events:
        usage = _codex_usage(ev)
        if usage:
            last = usage
    return last


def _signature(path, end):
    with path.open("rb") as stream:
        start = max(0, end - _SIG_BYTES)
        stream.seek(start)
        return hashlib.sha1(stream.read(end - start)).hexdigest()


def _token_cache_file(cache_dir, agent, path):
    if not cache_dir:
        return None
    digest = hashlib.sha1(os.path.abspath(path).encode("utf-8", errors="replace")).hexdigest()[:16]
    return Path(cache_dir) / ("tokens-%s-%s.json" % (agent, digest))


def _save_token_state(cache_file, agent, path, offset, acc, last):
    """체크포인트: (오프셋, 그 앞 256바이트 해시, 누적값)을 한 파일에 원자적으로 쓴다. 실패해도 계산은 계속한다."""
    if cache_file is None or offset <= 0:
        return
    try:
        state = {"v": _TOKEN_CACHE_VERSION, "agent": agent, "path": os.path.abspath(path), "offset": offset,
                 "sig": _signature(path, offset)}
        if agent == "claude-code":
            state["acc"] = acc
        else:
            state["last"] = last
        atomic_json(cache_file, state)
    except (OSError, ValueError):
        pass


def scan_tokens(agent, path, cache_dir=None, chunk_size=_CHUNK_BYTES):
    """전사본의 세션 누적 토큰. Claude는 {model: {...}} 전체, Codex는 마지막 누적 {in,out,cr,cw,th}(없으면 None)를 돌려준다.
    Claude 결과가 비면 None.
    전사본은 chunk_size 단위로 읽고(메모리는 청크 하나 + 잘린 줄 조각), 청크마다 캐시를 체크포인트한다 — 제한 시간에 걸려
    프로세스가 중간에 끊겨도 다음 호출이 마지막 체크포인트부터 이어서 읽는다."""
    path = Path(path)
    cache_file = _token_cache_file(cache_dir, agent, path)
    offset, acc, last = 0, {}, None
    if cache_file is not None:
        state = read_json(cache_file, None)
        try:
            if (isinstance(state, dict) and state.get("v") == _TOKEN_CACHE_VERSION and state.get("agent") == agent
                    and state.get("path") == os.path.abspath(path) and 0 < state["offset"] <= path.stat().st_size
                    and state.get("sig") == _signature(path, state["offset"])):
                offset = state["offset"]
                acc = state["acc"] if agent == "claude-code" else {}
                last = state["last"] if agent == "codex-cli" else None
        except (OSError, KeyError, TypeError, ValueError):
            offset, acc, last = 0, {}, None
    pending = b""   # 마지막 개행 뒤의 조각 — 아직 완성되지 않은 줄(다음 청크와 이어지거나, 쓰는 중인 마지막 줄)
    with path.open("rb") as stream:
        stream.seek(offset)
        while True:
            block = stream.read(chunk_size)
            if not block:
                break
            data = pending + block   # data는 항상 offset에서 시작한다
            chunks = data.split(b"\n")
            pending = chunks.pop()
            complete = _json_lines(chunks)
            if agent == "claude-code":
                _fold_claude(acc, complete)
            else:
                last = _fold_codex(last, complete)
            offset += len(data) - len(pending)
            _save_token_state(cache_file, agent, path, offset, acc, last)
    # 개행 없이 끝난 마지막 줄이 이미 완성된 JSON이면 jq처럼 포함한다 (캐시에는 넣지 않는다 — 다음에 다시 읽는다)
    if pending.strip():
        if agent == "claude-code":
            acc = json.loads(json.dumps(acc))
            _fold_claude(acc, _json_lines([pending]))
        else:
            last = _fold_codex(last, _json_lines([pending]))
    if agent == "claude-code":
        return acc or None
    return last


def _tail_lines(path, count, block=65536):
    """`tail -n count`와 같은 마지막 줄들 (바이트)."""
    with Path(path).open("rb") as stream:
        stream.seek(0, 2)
        pos = stream.tell()
        buf = b""
        while pos > 0 and buf.count(b"\n") <= count:
            step = min(block, pos)
            pos -= step
            stream.seek(pos)
            buf = stream.read(step) + buf
    lines = buf.split(b"\n")
    if pos > 0:
        lines = lines[1:]   # 블록 경계에서 잘린 첫 조각
    if lines and lines[-1] == b"":
        lines.pop()
    return lines[-count:] if count else []


def tokens_detail(agent, path, model="", cache_dir=None):
    """report.ps1용 한 번의 호출 결과: 누적 토큰 맵 + 훅에 없을 때의 모델·effort 폴백(report.sh와 같은 규칙).
    Claude 모델 폴백: 전사본 마지막 60줄에서 <synthetic>이 아닌 마지막 assistant의 모델.
    Codex 모델·effort 폴백: 마지막 200줄의 마지막 turn_context(payload.model / payload.effort)."""
    effort = ""
    if agent == "claude-code":
        if not model:
            for ev in reversed(list(_json_lines(_tail_lines(path, 60)))):
                msg = ev.get("message") if isinstance(ev, dict) and ev.get("type") == "assistant" else None
                if isinstance(msg, dict) and msg.get("model") != "<synthetic>":
                    model = msg.get("model") if isinstance(msg.get("model"), str) else ""
                    break
        cum = scan_tokens(agent, path, cache_dir)
    else:
        contexts = [ev for ev in _json_lines(_tail_lines(path, 200)) if isinstance(ev, dict) and ev.get("type") == "turn_context"]
        payload = contexts[-1].get("payload") if contexts else None
        payload = payload if isinstance(payload, dict) else {}
        if not model and isinstance(payload.get("model"), str):
            model = payload["model"]
        raw_effort = payload.get("effort")
        effort = raw_effort.get("level") if isinstance(raw_effort, dict) else raw_effort
        effort = effort if isinstance(effort, str) else ""
        usage = scan_tokens(agent, path, cache_dir)
        cum = {model or "unknown": usage} if usage else None
    return {"model": model or "", "effort": effort, "cum": cum}


class Worker:
    def __init__(self, directory, user_root=None):
        self.directory = Path(directory)
        self.user_root = Path(user_root) if user_root else Path.home()
        self.queue = self.directory / "pending"
        self.release = read_json(self.directory / "version.json", {})
        self.env = {}
        for line in (self.directory / "env").read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                self.env[key] = value.strip().strip("\"'")

    def request(self, route, body=None):
        data = json.dumps(body, separators=(",", ":")).encode() if body is not None else None
        req = urllib.request.Request(self.env["MADISON_URL"].rstrip("/") + route, data=data,
                                     headers={"Authorization": "Bearer " + self.env["MADISON_TOKEN"],
                                              "Content-Type": "application/json",
                                              # Cloudflare can reject urllib's library-default signature (1010).
                                              "User-Agent": "MADISON-Collector/" + self.release.get("version", "unknown")})
        with urllib.request.urlopen(req, timeout=5) as response:
            return json.load(response)

    def enqueue(self, agent, hook, client=None, account_hint=""):
        """client: 호출자가 이미 판별한 프런트엔드(Windows 수집기). 없으면 직접 판별한다.
        account_hint: 호출자가 이미 구한 계정 — 이 프로세스에서 계정 규칙이 못 찾았을 때만 쓴다."""
        if not isinstance(hook.get("session_id"), str) or not hook["session_id"]:
            raise ValueError("세션 ID 없음")
        job_id = str(uuid.uuid4())
        client = client if client in ("cli", "app", "ide", "auto") else frontend()
        job = {"kind": "end", "id": job_id, "agent": agent, "ts": utcnow(), "frontend": client,
               "hook": {k: hook[k] for k in ("session_id", "transcript_path", "cwd", "reason", "model") if k in hook}}
        # 계정은 에이전트 env가 있는 지금(훅 프로세스)에만 알 수 있다 — 전송은 env 없는 launchd 플러셔에서 하므로
        # 큐에 담아 둔다. 모르면 키를 두지 않는다(옛 job과 같은 모양).
        account = self.account_for(agent, client == "auto") or (account_hint if isinstance(account_hint, str) else "")
        if account:
            job["account"] = account
        atomic_json(self.queue / (job_id + ".json"), job)

    def account_for(self, agent, headless):
        try:
            module = _account_module()
            if module is None:
                return ""
            return module.resolve(agent, os.environ, home=self.user_root, headless=headless,
                                  cache_dir=self.directory / "cache") or ""
        except Exception:
            return ""

    def schedule_audit(self, force=False):
        done = read_json(self.directory / "audit-done.json", {})
        if not force and done.get("revision") == self.release.get("audit_revision"):
            return
        path = self.queue / "audit.json"
        if not path.exists():
            atomic_json(path, {"kind": "audit", "id": str(uuid.uuid4()), "finished": [],
                               "revision": self.release["audit_revision"]})

    def install(self):
        atomic_json(self.queue / "install.json", {"kind": "install", "id": str(uuid.uuid4())})

    def send_end(self, path, job):
        hook = job["hook"]
        if not job.get("sent"):
            client = job["frontend"]
            if job["agent"] == "codex-cli":
                client = ""
                try:
                    with Path(hook["transcript_path"]).open(encoding="utf-8", errors="replace") as stream:
                        meta = json.loads(stream.readline()).get("payload", {})
                    client = {"Codex Desktop": "app", "codex-desktop": "app", "codex_desktop": "app",
                              "codex-tui": "cli", "cli": "cli", "codex_exec": "auto", "exec": "auto"}.get(meta.get("originator"), "")
                except (OSError, ValueError, KeyError):
                    pass
            cwd = hook.get("cwd") or ""
            project, branch, origin = Path(cwd).name, "", ""
            if cwd and Path(cwd).is_dir():
                def git(*args):
                    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                                          encoding="utf-8", errors="replace", timeout=3, check=False).stdout.strip()
                top = git("rev-parse", "--show-toplevel")
                if top:
                    project, branch, origin = Path(top).name, git("branch", "--show-current"), git("remote", "get-url", "origin")
            detail = {"reason": hook.get("reason") or "other", "frontend": client,
                      "collection_mode": "hooks", "model": hook.get("model") or ""}
            account = job.get("account")
            if isinstance(account, str) and account:   # 옛 job(키 없음)은 그대로 — 계정 미상
                detail["account"] = account
            self.request("/api/events", {"agent": job["agent"], "session_id": hook["session_id"],
                         "event": "session_end", "event_id": "shutdown-" + job["id"], "ts": job["ts"],
                         "project": project, "branch": branch, "origin": origin, "detail": detail})
            job["sent"] = True
            atomic_json(path, job)
        snap = snapshot(Path(hook["transcript_path"]) if hook.get("transcript_path") else None,
                        job["agent"], hook["session_id"], "end-" + job["id"])
        result = self.request("/api/collector/reconcile", snap)
        if result["status"] in ("active_deferred", "incomplete_source"):
            return False
        return True

    def inventory(self):
        claude = self.user_root / ".claude"
        codex = Path(os.environ.get("CODEX_HOME", str(self.user_root / ".codex")))
        paths = {}
        duplicate = set()
        for p in (claude / "projects").glob("*/*.jsonl"):
            key = ("claude-code", p.stem)
            if key in paths:
                duplicate.add(key)
            paths[key] = p
        totals = {}
        state_dbs = sorted(codex.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
        if state_dbs:
            try:
                with sqlite3.connect(state_dbs[0].as_uri() + "?mode=ro", uri=True) as db:
                    for sid, filename, total in db.execute("SELECT id,rollout_path,tokens_used FROM threads"):
                        paths[("codex-cli", sid)] = Path(filename)
                        totals[sid] = total
            except sqlite3.Error:
                pass
        for root in (codex / "sessions", codex / "archived_sessions"):
            for p in root.rglob("*.jsonl"):
                sid = p.stem[-36:]
                paths.setdefault(("codex-cli", sid), p)
        # Hook-observed paths are authoritative: no guessing CLI transcript
        # locations or attributing unrelated Gemini CLI logs to Antigravity.
        for p in (self.directory / "antigravity").glob("*.json"):
            record = read_json(p, {})
            if record.get("sid") and record.get("transcript_path"):
                paths[("antigravity", record["sid"])] = Path(record["transcript_path"])
        config = read_json(self.user_root / ".claude.json", {})
        cache = {}
        for project in config.get("projects", {}).values():
            if isinstance(project, dict) and project.get("lastSessionId"):
                cache[project["lastSessionId"]] = project.get("lastModelUsage") or {}
        info = {"claude_transcripts": sum(a == "claude-code" for a, _ in paths),
                "claude_last_sessions": len(cache), "claude_stats_cache": (claude / "stats-cache.json").exists(),
                "claude_insights_cache": (claude / "usage-data").is_dir(),
                "codex_state_db": bool(state_dbs), "codex_sessions": len(totals),
                "antigravity_transcripts": sum(a == "antigravity" for a, _ in paths),
                "duplicate_transcripts": len(duplicate)}
        return paths, duplicate, totals, cache, info

    def audit(self, path, job):
        if not job.get("started"):
            self.request("/api/collector/status", {"action": "audit_started", "version": self.release["version"], "run_id": job["id"]})
            job["started"] = True
            atomic_json(path, job)
        sessions = self.request("/api/collector/sessions")["sessions"]
        paths, duplicate, totals, cache, info = self.inventory()
        known = {(r["agent"], r["session_id"]) for r in sessions}
        info["untracked_local_sessions"] = len(set(paths) - known)
        completed = set(job["finished"])
        for index, row in enumerate(sessions):
            if index % 8 == 0:
                self.drain_ends()
            agent, sid = row["agent"], row["session_id"]
            key = agent + ":" + sid
            if key in completed:
                continue
            try:
                snap = snapshot(paths.get((agent, sid)), agent, sid, job["id"], quiet_seconds=600)
            except (OSError, ValueError, TypeError):
                snap = {"agent": agent, "session_id": sid, "run_id": job["id"], "source": "transcript",
                        "complete": False, "samples": [], "issue": "source_read_error"}
            if (agent, sid) in duplicate:
                snap.update(complete=False, issue="duplicate_sources")
            if snap.get("issue") == "missing_source":
                if agent == "codex-cli" and sid in totals:
                    snap.update(source="local_db", issue="aggregate_only", local_total=totals[sid])
                elif agent == "claude-code" and sid in cache:
                    snap.update(source="last_session_cache", issue="aggregate_only", model_usage=cache[sid])
            if agent == "codex-cli" and snap["samples"] and sid in totals:
                last = snap["samples"][-1]["cum"]
                if totals[sid] != last["in"] + last["cr"] + last["out"]:
                    snap.update(complete=False, issue="local_db_conflict")
            self.request("/api/collector/reconcile", snap)
            completed.add(key)
            job["finished"] = sorted(completed)
            atomic_json(path, job)
        self.request("/api/collector/status", {"action": "audit_finished", "version": self.release["version"],
                                               "run_id": job["id"], "inventory": info})
        atomic_json(self.directory / "audit-done.json", {"revision": job["revision"], "run_id": job["id"], "finished_at": utcnow()})
        return True

    def drain_ends(self):
        for path in sorted(self.queue.glob("*.json")):
            job = read_json(path)
            if job and job.get("kind") == "end" and self.send_end(path, job):
                path.unlink(missing_ok=True)

    def send_antigravity_event(self, path, job):
        body = job["event"]
        if not job.get("prepared"):
            cwd = job.get("cwd") or ""
            body["project"] = Path(cwd).name if cwd else ""
            if cwd and Path(cwd).is_dir():
                def git(*args):
                    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                                          encoding="utf-8", errors="replace", timeout=3, check=False).stdout.strip()
                top = git("rev-parse", "--show-toplevel")
                if top:
                    body.update(project=Path(top).name, branch=git("branch", "--show-current"),
                                origin=git("remote", "get-url", "origin"), subdir=git("rev-parse", "--show-prefix").rstrip("/"))
            if body["event"] in ("turn_done", "turn_update", "session_end"):
                transcript = Path(job["transcript_path"]) if job.get("transcript_path") else None
                data = _antigravity_module().transcript_summary(transcript, limit=job.get("transcript_size"))
                if body["event"] == "session_end":
                    # The reconciliation below retains original sample hours.
                    data.pop("tokens", None)
                body["detail"].update(data)
            job["prepared"] = True
            atomic_json(path, job)
        if not job.get("sent"):
            self.request("/api/events", body)
            job["sent"] = True
            atomic_json(path, job)
        if body["event"] == "session_end":
            snap = snapshot(Path(job["transcript_path"]) if job.get("transcript_path") else None,
                            "antigravity", body["session_id"], "end-" + job["id"], limit=job.get("transcript_size"))
            snap.update(account_observed=body["detail"].get("account_observed") is True,
                        account=body["detail"].get("account", ""))
            result = self.request("/api/collector/reconcile", snap)
            if result["status"] in ("active_deferred", "incomplete_source"):
                return False
        return True

    def run(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / "worker.lock").open("a") as lock:
            if not _try_lock(lock):
                return
            if (self.directory / "antigravity").is_dir():
                _antigravity_module().reap_exited(self.directory)
            for _ in range(2):
                paths = sorted(self.queue.glob("*.json"), key=lambda p: (p.name in ("install.json", "audit.json"), p.name == "audit.json", p.name))
                for path in paths:
                    job = read_json(path)
                    if not job:
                        continue
                    try:
                        if job["kind"] == "end":
                            done = self.send_end(path, job)
                        elif job["kind"] == "antigravity_event":
                            done = self.send_antigravity_event(path, job)
                        elif job["kind"] == "install":
                            self.request("/api/collector/status", {"action": "installed", "version": self.release["version"]})
                            self.schedule_audit()
                            done = True
                        elif job["kind"] == "audit":
                            done = self.audit(path, job)
                        else:
                            done = False
                        if done:
                            path.unlink(missing_ok=True)
                    except Exception as exc:
                        detail = type(exc).__name__
                        if isinstance(exc, urllib.error.HTTPError):
                            detail += " HTTP " + str(exc.code)
                            ray = exc.headers.get("cf-ray") if exc.headers else None
                            if ray:
                                detail += " Cloudflare Ray " + ray[:100]
                        print("MADISON 작업 보류:", job.get("kind"), detail, file=sys.stderr)
                        return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("enqueue", "run", "installed", "audit", "tokens"))
    parser.add_argument("agent", nargs="?", choices=("claude-code", "codex-cli"))
    parser.add_argument("transcript", nargs="?", help="tokens: 전사본 경로")
    parser.add_argument("--mad-dir", type=Path, default=Path.home() / ".claude/madison")
    parser.add_argument("--frontend", choices=("cli", "app", "ide", "auto"), help="enqueue: 호출자가 이미 판별한 프런트엔드")
    parser.add_argument("--model", default="", help="tokens: 훅이 준 모델(없으면 전사본에서 찾는다)")
    parser.add_argument("--cache-dir", type=Path, help="tokens: 증분 캐시 폴더")
    parser.add_argument("--detail", action="store_true", help="tokens: 모델·effort 폴백까지 담은 객체로 출력")
    args = parser.parse_args()
    if args.command == "tokens":
        # 네트워크·env 없이 전사본만 읽는다 (훅의 hot path). 출력은 ASCII JSON — 인코딩 걱정 없이 파이프로 받는다.
        if not args.agent or not args.transcript:
            parser.error("tokens <agent> <transcript> 가 필요합니다")
        try:
            result = tokens_detail(args.agent, args.transcript, args.model, args.cache_dir)
        except OSError:
            return
        if args.detail:
            print(json.dumps({k: v for k, v in result.items() if v not in (None, "")}, separators=(",", ":")))
        elif result["cum"]:
            print(json.dumps(result["cum"], separators=(",", ":")))
        return
    worker = Worker(args.mad_dir)
    if args.command == "enqueue":
        if not args.agent:
            parser.error("에이전트가 필요합니다")
        worker.enqueue(args.agent, json.load(sys.stdin), client=args.frontend,
                       account_hint=os.environ.get("MADISON_ACCOUNT_HINT", ""))
    elif args.command == "installed":
        worker.install()
    elif args.command == "audit":
        worker.schedule_audit(force=True)
        worker.run()
    else:
        worker.run()


if __name__ == "__main__":
    main()

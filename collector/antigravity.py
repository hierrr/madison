#!/usr/bin/env python3
"""Antigravity CLI hooks and process-exit observer (macOS/Linux, stdlib only).

The synchronous hook only writes a durable local job and returns ``{}``; it
never grants tool permission, injects model input, or waits for HTTP. A detached
worker delivers jobs, and one local observer notices the CLI process exiting.
"""
import argparse
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

AGENT = "antigravity"
KINDS = ("in", "out", "cr", "cw", "th")
# PreToolUse deliberately omitted: its required permission decision would
# change native approval behavior (an empty response denies the tool in 1.5.22).
HOOKS = ("SessionStart", "PreInvocation", "PostToolUse", "PostInvocation", "Stop")
# A session whose agy process was never identified cannot report its exit.
# End it after this much hook silence between turns; a later hook starts a
# new generation.
OWNERLESS_QUIET_SECONDS = 3600


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".antigravity-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def process_table():
    """PID + birth time prevents a recycled PID keeping an old session alive.

    None means the process lookup failed, and must never be treated as exit.
    Commands stay in memory; only an owner's PID/start/frontend is persisted.
    """
    try:
        done = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart=,command="],
                              capture_output=True, text=True, timeout=1, check=False,
                              env={**os.environ, "LC_ALL": "C"})
        if done.returncode:
            return None
        rows = {}
        for line in done.stdout.splitlines():
            fields = line.strip().split(None, 7)
            if len(fields) == 8:
                rows[int(fields[0])] = {"ppid": int(fields[1]), "start": " ".join(fields[2:7]),
                                        "command": fields[7]}
        return rows
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def owner_process(table=None, parent=None):
    table = process_table() if table is None else table
    if table is None:
        return None
    pid = os.getppid() if parent is None else parent
    for _ in range(16):
        row = table.get(pid)
        if not row:
            break
        # ps joins argv with spaces and never quotes, so this is not shell
        # syntax: shlex.split failed on prompts with an unmatched quote or a
        # trailing backslash and lost the owner (no session_end, 2026-12-16).
        argv = row["command"].split()
        if argv and Path(argv[0]).name == "agy":
            automatic = any(a in ("-p", "--print", "--prompt") or a.startswith(("--print=", "--prompt="))
                            for a in argv[1:])
            return {"pid": pid, "start": row["start"], "frontend": "auto" if automatic else "cli"}
        pid = row["ppid"]
        if pid <= 1:
            break
    return None


def process_start(pid):
    """Recheck one PID while holding its session lock: None=unknown, ''=gone."""
    try:
        done = subprocess.run(["ps", "-p", str(int(pid)), "-o", "lstart="], capture_output=True,
                              text=True, timeout=1, check=False, env={**os.environ, "LC_ALL": "C"})
        if done.returncode == 0:
            return " ".join(done.stdout.split()) or None
        if done.returncode == 1 and not done.stdout.strip():
            return ""
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def state_path(directory, sid):
    return Path(directory) / "antigravity" / (hashlib.sha256(sid.encode()).hexdigest() + ".json")


@contextlib.contextmanager
def state_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def queue_event(directory, state, event, detail=None):
    ts = utcnow()
    identity = str(uuid.uuid4())
    body = {"agent": AGENT, "session_id": state["sid"], "event": event, "ts": ts,
            "event_id": "antigravity-" + identity,
            "detail": {"frontend": state.get("frontend", "unknown"), "collection_mode": "hooks",
                       "model": state.get("model", ""), **(detail or {})}}
    if event in ("prompt", "turn_done", "turn_update"):
        marker = state.get("user_marker") or state.get("turn", 0)
        turn_id = hashlib.sha256(json.dumps([state["sid"], state.get("generation"), marker]).encode()).hexdigest()
        body["detail"]["turn_id"] = turn_id
    if event in ("session_start", "session_end", "prompt", "turn_done", "turn_update"):
        turn = body["detail"].get("turn_id", "")
        if event == "turn_update":
            turn = [turn, state.get("stop_sequence", 0)]
        key = json.dumps([state["sid"], state.get("generation"), event, turn], sort_keys=True)
        body["event_id"] = "antigravity-" + hashlib.sha256(key.encode()).hexdigest()
    body["detail"].update(account_observed=True, account=state.get("account", ""))
    job = {"kind": "antigravity_event", "id": identity, "event": body,
           "cwd": state.get("cwd", ""), "transcript_path": state.get("transcript_path", "")}
    if event in ("turn_done", "turn_update", "session_end") and job["transcript_path"]:
        job["transcript_size"] = 0
        try:
            job["transcript_size"] = Path(job["transcript_path"]).stat().st_size
        except OSError:
            pass
    # Chronological names preserve prompt/Stop order even if several hooks queue
    # while the hub is unavailable. Event IDs remain unchanged on retry.
    path = Path(directory) / "pending" / ("agy-" + str(time.time_ns()) + "-" + identity + ".json")
    atomic_json(path, job)
    return path


def account_for(headless=False):
    try:
        spec = importlib.util.spec_from_file_location("antigravity_account", Path(__file__).with_name("account.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.resolve(AGENT, os.environ, headless=headless)
    except Exception:
        return ""


def handle_hook(directory, name, payload, owner=None):
    if name not in HOOKS or not isinstance(payload, dict):
        return False
    sid = payload.get("conversationId")
    if not isinstance(sid, str) or not sid or len(sid) > 160:
        return False
    path = state_path(directory, sid)
    with state_lock(path):
        state = read_json(path, {})
        current_owner = owner if owner is not None else owner_process()
        # Only a different known owner is a resume. An owner found after a
        # failed lookup is the same run and must not restart the session.
        new = not state or state.get("ended") or (current_owner and state.get("owner") not in (None, current_owner))
        if new:
            state = {"sid": sid, "generation": str(uuid.uuid4()), "turn_active": False, "turn": 0}
        if new or name in ("PreInvocation", "Stop"):
            # Empty means unknown now, not permission to keep an old account.
            state["account"] = account_for(bool(current_owner and current_owner["frontend"] == "auto"))
        if current_owner:
            state.update(owner=current_owner, frontend=current_owner["frontend"])
        root_sid = payload.get("rootConversationId")
        if isinstance(root_sid, str) and root_sid and root_sid != sid:
            state["frontend"] = "auto"
            state["subagent"] = True
        state["model"] = str(payload.get("modelName") or state.get("model") or "")[:60]
        paths = payload.get("workspacePaths")
        cwd = payload.get("cwd") or (paths[0] if isinstance(paths, list) and paths else "")
        if isinstance(cwd, str) and cwd:
            state["cwd"] = cwd
        if isinstance(payload.get("transcriptPath"), str) and payload["transcriptPath"]:
            state["transcript_path"] = payload["transcriptPath"]
        emitted = False
        if new:
            queue_event(directory, state, "session_start")
            emitted = True
        if name == "PreInvocation":
            prompt = str(payload.get("lastUserInput") or "")[:600]
            # PreInvocation runs repeatedly for one user turn. A completed Stop
            # arms the next turn; changed user text also recognizes interruption.
            signature = hashlib.sha256(prompt.encode()).hexdigest()
            marker = last_user_marker(state.get("transcript_path"))
            new_user = marker is not None and marker != state.get("user_marker")
            if new_user or (marker is None and (not state.get("turn_active") or
                                                (prompt and signature != state.get("prompt_hash")))):
                state.update(turn_active=True, prompt_hash=signature, user_marker=marker,
                             turn=state.get("turn", 0) + 1, stop_sequence=0)
                queue_event(directory, state, "heartbeat" if state.get("subagent") else "prompt",
                            {} if state.get("subagent") else {"prompt": prompt})
                emitted = True
            elif not state.get("turn_active"):
                # A Stop hook can force continuation without a new user turn.
                queue_event(directory, state, "heartbeat")
                state["turn_active"] = True
                emitted = True
        elif name in ("PostToolUse", "PostInvocation"):
            now = time.time()
            if now - state.get("heartbeat_at", 0) >= 60:
                tool = payload.get("toolCall")
                detail = {"tool": str(tool.get("name") or "")[:120]} if isinstance(tool, dict) else {}
                queue_event(directory, state, "heartbeat", detail)
                state["heartbeat_at"] = now
                emitted = True
        elif name == "Stop":
            # A non-idle Stop can be followed by background work. Keep the turn
            # open until Antigravity confirms idle; never call this SessionEnd.
            if payload.get("fullyIdle") is not False and state.get("turn_active"):
                state["stop_sequence"] = state.get("stop_sequence", 0) + 1
                queue_event(directory, state, "turn_update" if state["stop_sequence"] > 1 else "turn_done",
                            {"termination_reason": str(payload.get("terminationReason") or "")[:80]})
                state["turn_active"] = False
                emitted = True
        atomic_json(path, state)
    return emitted


def last_user_marker(filename):
    """User step IDs distinguish repeated identical prompts from model loops."""
    if not filename:
        return None
    try:
        with Path(filename).open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 262144))
            raw = stream.read().splitlines()
        for line in reversed(raw):
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if (isinstance(row, dict) and row.get("type") == "USER_INPUT"
                    and row.get("source") == "USER_EXPLICIT" and isinstance(row.get("step_index"), int)):
                return [row["step_index"], row.get("created_at") or ""]
    except OSError:
        pass
    return None


def transcript_data(path, *, limit=None):
    """Read the CLI's observed transcript_full.jsonl format.

    input_tokens is already non-cached input. output_tokens includes reasoning;
    thinking text is not a count and is never used to estimate thinking tokens.
    Repeated step records are updates, not independent model invocations.
    """
    rows, malformed = {}, False
    if not path or not Path(path).is_file():
        return [], True
    def lines(stream):
        while True:
            remaining = None if limit is None else limit - stream.tell()
            if remaining is not None and remaining <= 0:
                return
            line = stream.readline() if remaining is None else stream.readline(remaining)
            if not line:
                return
            yield line
    with Path(path).open("rb") as stream:
        for index, line in enumerate(lines(stream)):
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                malformed = True
                continue
            if not isinstance(row, dict):
                continue
            if row.get("type") != "PLANNER_RESPONSE":
                continue
            step = row.get("step_index")
            key = step if isinstance(step, int) and not isinstance(step, bool) else "line-" + str(index)
            rows[key] = row
    samples, cumulative = [], {}
    for row in rows.values():
        if row.get("status") != "DONE":
            malformed = True
            continue
        fields = {"in": "input_tokens", "out": "output_tokens", "cr": "cache_read_tokens",
                  "cw": "cache_write_tokens", "th": "thinking_tokens"}
        if not any(field in row for field in fields.values()):
            continue
        counts = {k: row.get(field, 0) for k, field in fields.items()}
        if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in counts.values()):
            malformed = True
            continue
        try:
            ts = datetime.fromisoformat(str(row.get("created_at") or "").replace("Z", "+00:00"))
            if ts.tzinfo is None:
                raise ValueError
        except ValueError:
            malformed = True
            continue
        model = str(row.get("model") or "unknown")[:60]
        total = cumulative.setdefault(model, {k: 0 for k in KINDS})
        for key, value in counts.items():
            total[key] += value
        samples.append({"ts": ts.astimezone(timezone.utc).isoformat(), "model": model,
                        "cum": dict(total), "content": str(row.get("content") or "")})
    return samples, malformed


def snapshot(path, sid, run_id, *, quiet_seconds=0, limit=None):
    result = {"agent": AGENT, "session_id": sid, "run_id": run_id,
              "source": "transcript", "complete": False, "samples": []}
    if not path or not Path(path).is_file():
        return {**result, "issue": "missing_source"}
    before = Path(path).stat()
    if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 0 or before.st_size < limit):
        return {**result, "issue": "incomplete_source"}
    if time.time() - before.st_mtime < quiet_seconds:
        return {**result, "issue": "active_deferred"}
    samples, malformed = transcript_data(path, limit=limit)
    after = Path(path).stat()
    if (limit is None and (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)) or (
            limit is not None and (after.st_size < limit or before.st_ino != after.st_ino)):
        return {**result, "issue": "active_deferred"}
    if len(samples) > 4000:
        return {**result, "issue": "source_too_large"}
    points = [{k: v for k, v in sample.items() if k != "content"} for sample in samples]
    malformed |= any(a["ts"] > b["ts"] for a, b in zip(points, points[1:]))
    result.update(samples=points, complete=not malformed)
    if malformed:
        result["issue"] = "incomplete_source"
    return result


def transcript_summary(path, *, limit=None):
    samples, _ = transcript_data(path, limit=limit)
    if not samples:
        return {}
    cumulative = {sample["model"]: sample["cum"] for sample in samples}
    text = next((sample["content"] for sample in reversed(samples) if sample["content"]), "")
    if len(text) > 2000:
        text = text[:1500] + " …(중략)… " + text[-500:]
    return {"tokens": {"v": 1, "cum": cumulative}, "summary": text, "model": samples[-1]["model"]}


def reap_exited(directory, table=None):
    """Queue an end when a previously observed agy owner is gone, or when a
    session without a known owner has been quiet for OWNERLESS_QUIET_SECONDS."""
    table = process_table() if table is None else table
    active = False
    emitted = False
    for path in (Path(directory) / "antigravity").glob("*.json"):
        with state_lock(path):
            state = read_json(path, {})
            owner = state.get("owner")
            if state.get("ended") or not state.get("sid"):
                continue
            if not isinstance(owner, dict) or isinstance(owner.get("pid"), bool) or not isinstance(owner.get("pid"), int):
                # Only a session idle between turns: a running turn is already
                # shown as signal-lost by the hub TTL, and a long tool call
                # without hooks must not be cut. Every hook write refreshes
                # the file, so its age is hook silence.
                if state.get("turn_active"):
                    continue
                try:
                    quiet = time.time() - path.stat().st_mtime
                except OSError:
                    continue
                if quiet >= OWNERLESS_QUIET_SECONDS:
                    queue_event(directory, state, "session_end", {"reason": "owner_unknown_idle"})
                    emitted = True
                    state["ended"] = True
                    atomic_json(path, state)
                continue
            if table is None:
                # A failed lookup is never treated as exit.
                active = True
                continue
            row = table.get(owner.get("pid"))
            if row and row.get("start") == owner.get("start"):
                active = True
                continue
            # A resume hook may have replaced the owner after the full table
            # snapshot was read. Recheck the latest owner under the same lock
            # before treating absence or a birth-time mismatch as process exit.
            current = process_start(owner.get("pid"))
            if current is None or current == owner.get("start"):
                active = True
                continue
            queue_event(directory, state, "session_end", {"reason": "process_exit"})
            emitted = True
            state["ended"] = True
            atomic_json(path, state)
    return active, emitted


def kick(directory):
    for script, args in ((Path(__file__).with_name("worker.py"), ["run"]),
                         (Path(__file__), ["watch"])):
        if script.is_file():
            subprocess.Popen([sys.executable, str(script), *args, "--mad-dir", str(directory)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             close_fds=True, start_new_session=True)


def watch(directory):
    path = Path(directory) / "antigravity-watch.lock"
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        while True:
            active, emitted = reap_exited(directory)
            # The existing queue worker owns network retries and event ordering.
            if emitted:
                subprocess.Popen([sys.executable, str(Path(__file__).with_name("worker.py")),
                                  "run", "--mad-dir", str(directory)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 close_fds=True, start_new_session=True)
            if not active:
                return
            time.sleep(3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("hook", "watch"))
    parser.add_argument("event", nargs="?", choices=HOOKS)
    parser.add_argument("--mad-dir", type=Path, default=Path.home() / ".claude/madison")
    args = parser.parse_args()
    if args.command == "hook":
        try:
            if os.environ.get("MADISON_SUPPRESS") != "1" and (args.mad_dir / "env").is_file():
                handle_hook(args.mad_dir, args.event, json.load(sys.stdin))
                kick(args.mad_dir)
        except Exception:
            pass
        # Empty response keeps all native permission and continuation behavior.
        print("{}")
    else:
        watch(args.mad_dir)


if __name__ == "__main__":
    main()

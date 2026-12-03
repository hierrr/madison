"""이벤트 수신(폴드)과 현재 상태 조립 — IMPLEMENTATION.md §4·§5의 규칙 구현."""
import json
import re
import logging
from datetime import datetime, timedelta, timezone

from . import accounts, tokens, usage
from .config import CFG

log = logging.getLogger("madison.state")

# 전이 완결 규칙 (§4.1): 모든 이벤트가 상태를 정의한다
STATE_OF = {
    "session_start": "working",
    "prompt": "working",
    "tool_start": "working",
    "heartbeat": "working",
    "turn_done": "awaiting_input",
    "turn_update": "awaiting_input",  # continuation after an already-counted turn
    "idle": "awaiting_input",
    "permission_request": "needs_approval",
    "session_end": "ended",
}

KNOWN_EVENTS = set(STATE_OF)


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


# 사람이 친 지시가 아닌데 UserPromptSubmit으로 들어와 prompt 이벤트가 되는 주입 메시지(백그라운드 완료 알림·시스템 주입·
# 슬래시 명령 출력·다른 세션/에이전트가 보낸 메시지)의 시작 태그 — '사람 지시가 아닌 프롬프트'의 단일 정의로 세션 현황·요약·리포트가 함께 쓴다.
# Codex 앱의 <send_user_message_question_reply>는 에이전트 질문에 사람이 답한 입력이라 일부러 넣지 않았다.
NOTIFICATION_PREFIXES = ("<task-notification",)                           # 백그라운드 작업 알림
MESSAGE_PREFIXES = ("<cross-session-message", "<agent-message")           # 다른 세션·에이전트가 보낸 메시지
INJECTED_PREFIXES = (NOTIFICATION_PREFIXES + ("<system-reminder", "<command", "<local-command")
                     + MESSAGE_PREFIXES)
PROMPT_CAP = 600   # sessions.last_prompt에 보존하는 지시 길이 — events 원문과 견줄 때도 같은 길이로 자른다


def is_injected(text) -> bool:
    return isinstance(text, str) and text.lstrip().startswith(INJECTED_PREFIXES)


SYNTHETIC_MODEL = "<synthetic>"   # Claude Code가 API 응답 없이 로컬 생성한 메시지의 model 표식
# Codex 데스크톱 앱이 사용자 몰래 돌리는 보조 프롬프트의 서명 — "다음 입력 제안"(fork 세션)과 "프로젝트 추천 생성"(startup 세션)
APP_GENERATED_RE = re.compile(
    r"app-generated request|hyperpersonalized suggestions for what this user can do with Codex", re.I)


def _real_model(payload: dict) -> str:
    """이벤트가 실은 model. "<synthetic>"(인증 만료·API 오류 등)은 실제 모델이 아니므로 빈 값."""
    m = str(payload.get("model") or "")
    return "" if m == SYNTHETIC_MODEL else m


def ingest(c, device_id: int, ev: dict) -> str:
    """이벤트 1건 수신. 반환: inserted | duplicate | ignored.
    미지의 event 값도 저장은 하되(§14-3) 상태 폴드는 알려진 것만."""
    event = str(ev.get("event") or "")
    session_id = str(ev.get("session_id") or "unknown")
    agent = str(ev.get("agent") or "claude-code")
    ts_device = str(ev.get("ts") or utcnow())
    ts_hub = utcnow()
    payload = ev.get("detail") or {}
    project = ev.get("project")
    branch = ev.get("branch")
    event_id = ev.get("event_id")

    origin = (str(ev.get("origin") or "")[:200]) or None      # git remote — 개명·동명 저장소 구분 키
    subdir = (str(ev.get("subdir") or "")[:200]) or None      # 저장소 안 상대 경로 — 모노리포 하위 서비스 식별
    cur = c.execute(
        "INSERT OR IGNORE INTO events (device_id, agent, session_id, event_id, event,"
        " ts_device, ts_hub, project, branch, payload, origin, subdir) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (device_id, agent, session_id, event_id, event, ts_device, ts_hub,
         project, branch, json.dumps(payload, ensure_ascii=False), origin, subdir),
    )
    if cur.rowcount == 0:
        return "duplicate"  # event_id UNIQUE — 재전송 중복 흡수 (§5)

    def _nn_int(v):
        return v if isinstance(v, int) and v >= 0 else None

    bg = payload.get("bg") if isinstance(payload, dict) else None
    bg_kind = str(payload.get("bg_kind") or "") if isinstance(payload, dict) else ""
    bg_set = _nn_int(payload.get("bg_set")) if isinstance(payload, dict) else None
    bg_agents = _nn_int(payload.get("bg_agents")) if isinstance(payload, dict) else None
    bg_shells = _nn_int(payload.get("bg_shells")) if isinstance(payload, dict) else None

    def _bg_sql():
        """bg 갱신용 (sets, args) 조각. bg_set류 절대값(스냅샷) 우선, 없으면 종류별 가감."""
        if bg_set is not None:
            s = ["bg_count=?", "bg_agents=?", "bg_shells=?", "bg_ts=?"]
            return s, [bg_set, bg_agents if bg_agents is not None else 0,
                       bg_shells if bg_shells is not None else 0, ts_hub]
        d = 1 if bg == "start" else -1
        s = [f"bg_count=MAX(0, COALESCE(bg_count,0) + {d})", "bg_ts=?"]
        if bg_kind == "agent":
            s.insert(1, f"bg_agents=MAX(0, COALESCE(bg_agents,0) + {d})")
        elif bg_kind == "shell":
            s.insert(1, f"bg_shells=MAX(0, COALESCE(bg_shells,0) + {d})")
        return s, [ts_hub]

    if event not in KNOWN_EVENTS:
        # subagent_stop 등 상태 전이 없는 부가 이벤트 — bg 카운터만 반영 (§4.1)
        if bg_set is not None or bg in ("start", "stop"):
            bsets, bargs = _bg_sql()
            c.execute(
                f"UPDATE sessions SET {', '.join(bsets)}, last_seen_hub=?"
                " WHERE device_id=? AND agent=? AND session_id=?",
                bargs + [ts_hub, device_id, agent, session_id],
            )
            c.execute("UPDATE devices SET last_seen_at=? WHERE id=?", (ts_hub, device_id))
            return "inserted"
        return "ignored"

    row = c.execute(
        "SELECT * FROM sessions WHERE device_id=? AND agent=? AND session_id=?",
        (device_id, agent, session_id),
    ).fetchone()

    new_state = STATE_OF[event]
    if row is None:
        c.execute(
            "INSERT INTO sessions (device_id, agent, session_id, project, branch, state,"
            " state_ts, state_since, started_at, last_seen_hub) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (device_id, agent, session_id, project, branch, new_state,
             ts_device, ts_hub, ts_hub, ts_hub),
        )
        row = c.execute(
            "SELECT * FROM sessions WHERE device_id=? AND agent=? AND session_id=?",
            (device_id, agent, session_id),
        ).fetchone()

    sets, args = ["last_seen_hub=?"], [ts_hub]

    # 상태 갱신은 ts_device 가드(§5 폴드 정렬) — 스풀 지연 도착이 상태를 역행시키지 않게
    fresh = (row["state_ts"] or "") <= ts_device
    if fresh:
        if new_state != row["state"]:
            sets += ["state=?", "state_since=?"]
            args += [new_state, ts_hub]
        sets += ["state_ts=?"]
        args += [ts_device]
        if project:
            sets += ["project=?"]; args += [project]
        if branch:
            sets += ["branch=?"]; args += [branch]

    # 프런트엔드(cli/app/auto/ide): 세션 판정(sessions.frontend)이 '자동화인가'의 단일 기준이다 — 태스크·리포트·이력·
    # _by_session은 물론 시간·일 원장(fold)도 아래 UPDATE 이후 저장된 이 값을 쓴다. 판정 규칙은 둘뿐:
    # payload 값(수집기가 claude -p·codex exec 부모 프로세스를 감지해 auto로 보낸다), 그리고 Codex 앱 자동 생성 prompt.
    # 허브 워커는 MADISON_SUPPRESS=1이라 이벤트 자체를 안 보내므로(report.sh·report.ps1 모두 조기 종료) 프로젝트 이름 규칙은 두지 않는다.
    # 수집기가 출처를 못 가린 'unknown'은 이미 아는 값을 덮지 않는다.
    frontend = str(payload.get("frontend") or "")[:20]
    # Codex 앱이 백그라운드로 돌리는 자동 세션(다음 메시지 제안·프로젝트 추천 생성)은 사용자 세션이 아니라
    # 헤드리스 실행이므로 auto로 분류한다. 수집기는 fork 세션에 originator가 없어 unknown으로 보낸다(2026-10-16 실측).
    if event == "prompt" and agent == "codex-cli" and APP_GENERATED_RE.search(str(payload.get("prompt") or "")[:400]):
        frontend = "auto"
    known = row["frontend"] and row["frontend"] != "unknown"
    if frontend and not (frontend == "unknown" and known):
        sets += ["frontend=?"]; args += [frontend]
    # 로그인 계정 — 수집기가 detail.account에 싣는다(정해졌을 때만; ingest의 payload는 detail 그대로다).
    # 구형 수집기의 빈 값은 기존 값을 지킨다. account_observed=True는 명시적 조회 결과이므로
    # 미상으로도 갱신한다. 지연 도착(fresh 아님)은 세션 값을 덮지 않는다.
    # 이벤트 자신의 값은 아래 원장 귀속(ledger_account)이 따로 쓰므로 지연 도착 이벤트도 자기 계정으로 계상된다.
    acct = accounts.normalize(payload.get("account")) if isinstance(payload, dict) else ""
    account_observed = payload.get("account_observed") is True
    if (acct or account_observed) and fresh:
        sets += ["account=?"]; args += [acct]
    if payload.get("collection_mode"):
        sets += ["collection_mode=?"]; args += [str(payload["collection_mode"])[:20]]
    # 세션 이름(/rename·앱 제목·자동 제목·Codex thread_name): 실려 오면 최신값. 빈 값은 무시 —
    # 이름을 지우는 신호는 없고, 전사본 없이 뜨는 이벤트(session_start 등)가 기존 이름을 비우면 안 된다
    if payload.get("session_name"):
        sets += ["session_name=?"]; args += [str(payload["session_name"])[:120]]

    # 모델·에포트: 어떤 이벤트든 실려 오면 최신값으로 반영.
    # 단 "<synthetic>"은 무시 — 구버전 수집기가 실어 와도 마지막 실제 모델을 지킨다.
    model = _real_model(payload)
    if model:
        sets += ["model=?"]; args += [model[:60]]
    eff = payload.get("effort")
    if isinstance(eff, dict):  # 훅에 따라 {"level": "max"} 객체 형태 (실측)
        eff = eff.get("level")
    if eff:
        sets += ["effort=?"]; args += [str(eff)[:20]]

    # 이벤트별 부가 필드 (카운터·요약은 지연 도착과 무관하게 반영)
    if event == "prompt":
        # 새 지시 → 요약 무효화 (요약 품질을 위해 원문을 넉넉히 보존). 주입 메시지는 지시가 아니라 건너뛴다
        if not is_injected(payload.get("prompt")):
            sets += ["last_prompt=?", "task_summary=NULL"]
            args += [str(payload.get("prompt", ""))[:PROMPT_CAP]]
    elif event in ("turn_done", "turn_update"):
        # 턴 수는 에이전트 종류와 무관하게 완료 이벤트 기준으로 통일한다.
        if event == "turn_done":
            sets += ["turns=turns+1"]
        sets += ["last_summary=?", "current_tool=NULL"]
        args += [str(payload.get("summary", ""))[:300]]
    elif event == "idle":
        sets += ["current_tool=NULL"]
    elif event == "tool_start" and fresh:
        sets += ["current_tool=?"]; args += [str(payload.get("tool", ""))[:60]]
    elif event == "permission_request":
        sets += ["approval_msg=?"]; args += [str(payload.get("message", ""))[:300]]
    elif event == "session_start":
        # 부활 규칙 (§4.1): ended 필드 클리어
        sets += ["ended_at=NULL", "end_reason=NULL"]
    elif event == "session_end" and fresh:
        sets += ["ended_at=?", "end_reason=?", "bg_count=0", "bg_agents=0", "bg_shells=0"]
        args += [ts_hub, str(payload.get("reason", ""))[:60]]

    # 백그라운드 카운터 (서브에이전트·bg 셸) — 상태 전이와 독립.
    # 단 session_end는 무조건 0 리셋이 우선 (종료 시점 스냅샷은 곧 죽을 작업 목록).
    if event != "session_end" and (bg_set is not None or bg in ("start", "stop")):
        bsets, bargs = _bg_sql()
        sets += bsets; args += bargs

    args += [device_id, agent, session_id]
    c.execute(
        f"UPDATE sessions SET {', '.join(sets)} WHERE device_id=? AND agent=? AND session_id=?",
        args,
    )

    # 토큰 폴드 — 수집기가 실은 세션 누적을 델타로 바꿔 시간·일 원장에 가산 (실패해도 ingest는 계속).
    # frontend는 payload가 아니라 위 UPDATE 이후 세션에 저장된 판정(ledger_key).
    if event in ("turn_done", "turn_update", "session_end") and isinstance(payload.get("tokens"), dict):
        try:
            sess = c.execute("SELECT project, frontend, account FROM sessions WHERE device_id=? AND agent=? AND session_id=?",
                             (device_id, agent, session_id)).fetchone()
            proj, fe = tokens.ledger_key(project, sess)
            tokens.fold(c, device_id, agent, session_id,
                        project=proj,
                        model=_real_model(payload) or str(row["model"] or ""),
                        frontend=fe,
                        ts_device=ts_device, ts_hub=ts_hub,
                        tokens=payload["tokens"], count_turn=(event == "turn_done"),
                        account=tokens.ledger_account(acct, sess, observed=account_observed))
        except Exception:
            log.exception("token fold 실패 (device=%s session=%s)", device_id, session_id)

    c.execute("UPDATE devices SET last_seen_at=? WHERE id=?", (ts_hub, device_id))
    return "inserted"


def _age_min(now: datetime, ts: str | None) -> int | None:
    dt = _parse_ts(ts) if ts else None
    return int((now - dt).total_seconds() // 60) if dt else None


def is_unconfirmed(st: str, frontend, seen_min: int, dev_online: bool, ttl: int) -> bool:
    """'신호 없음' 판정 (§4.1) — 현황 오버레이·이력 탭 stale 필터·수동 종료 사유(lost/manual)가 모두 이 규칙 하나를 쓴다.
    working은 TTL 초과, 대기 상태(awaiting_input·needs_approval)는 사람이 기다리는 게 정상이라 기기 오프라인일 때만.
    헤드리스(frontend=auto) 세션은 기다릴 사람이 없어 대기 상태가 실제일 수 없으므로 종료 전까지 상태와 무관하게 TTL로 판정한다
    (2026-10-14: session_end를 잃은 claude -p 세션이 awaiting_input에 남아, 기기가 온라인인 한 대시보드에서 끝낼 수 없었던 사례)."""
    if st == "ended":
        return False
    if (st == "working" or frontend == "auto") and seen_min > ttl:
        return True
    return st in ("awaiting_input", "needs_approval") and not dev_online


def assemble(c, include_usage: bool = True) -> dict:
    """GET /api/state 응답 — 세션·기기·주의필요·핸드오프·KPI·스파크.
    include_usage=False면 kpi.usage(계정 이메일·폴더 절대경로가 든 한도 슬롯)를 비운다 — 수집기(device) 토큰 응답용."""
    now = datetime.now(timezone.utc)
    ttl = CFG.ttl_stale_min

    devices = {}
    for d in c.execute("SELECT * FROM devices WHERE revoked=0 ORDER BY name"):
        age = _age_min(now, d["last_seen_at"])
        devices[d["id"]] = {
            "id": d["id"], "name": d["name"],
            "last_seen_min": age,
            "online": age is not None and age <= CFG.device_online_min,
            "week_turns": 0, "total_turns": 0, "spark": [],
        }

    # 기기별 전체 누적 턴 — sessions.turns 합산 (turn_done마다 증분되는 카운터라
    # events 스캔보다 싸고, 이벤트 보존 정리(EVENT_RETENTION_DAYS)와 무관하게 남는다)
    for r in c.execute(
        "SELECT device_id, SUM(turns) AS n FROM sessions"
        " WHERE COALESCE(frontend,'') != 'auto' GROUP BY device_id"
    ):
        if r["device_id"] in devices:
            devices[r["device_id"]]["total_turns"] = r["n"] or 0

    # 기기별 최근 7일 turn_done 스파크
    for d in devices.values():
        rows = c.execute(
            "SELECT date(ts_hub, 'localtime') AS day, COUNT(*) AS n FROM events e"
            " WHERE device_id=? AND event='turn_done'"
            "   AND ts_hub >= datetime('now', '-7 days')"
            " AND NOT EXISTS (SELECT 1 FROM sessions x WHERE x.device_id=e.device_id AND x.agent=e.agent AND x.session_id=e.session_id AND x.frontend='auto')"
            " GROUP BY day", (d["id"],),
        ).fetchall()
        by_day = {r["day"]: r["n"] for r in rows}
        days = [(now.astimezone().date() - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
        d["spark"] = [{"day": day, "n": by_day.get(day, 0)} for day in days]
        d["week_turns"] = sum(by_day.values())

    hide_before = (now - timedelta(hours=CFG.ended_hide_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sessions = []
    for s in c.execute(
        "SELECT rowid AS row_id, * FROM sessions WHERE NOT (state='ended' AND ended_at < ?)"
        " ORDER BY last_seen_hub DESC", (hide_before,),
    ):
        dev = devices.get(s["device_id"])
        if dev is None:
            continue
        seen_min = _age_min(now, s["last_seen_hub"]) or 0
        # unconfirmed 오버레이 (§4.1) — 규칙은 is_unconfirmed 한 곳 (이력 탭 stale 필터·종료 사유도 같은 규칙)
        unconfirmed = is_unconfirmed(s["state"], s["frontend"], seen_min, dev["online"], ttl)
        # bg 표시 감쇠: 종료 훅 유실로 카운터가 남아도 2시간 지나면 배지를 내린다
        bg_n = s["bg_count"] or 0
        bg_ag = s["bg_agents"] or 0
        bg_sh = s["bg_shells"] or 0
        if bg_n > 0 or bg_ag > 0 or bg_sh > 0:
            bg_age = _age_min(now, s["bg_ts"])
            if bg_age is None or bg_age > 120:
                bg_n = bg_ag = bg_sh = 0
        sessions.append({
            "id": s["row_id"],
            "device": dev["name"], "agent": s["agent"], "session_id": s["session_id"],
            "project": s["project"], "branch": s["branch"],
            "state": s["state"], "unconfirmed": unconfirmed,
            "state_min": _age_min(now, s["state_since"]) or 0,
            "seen_min": seen_min,
            "last_prompt": s["last_prompt"], "last_summary": s["last_summary"],
            "task_summary": s["task_summary"], "session_name": s["session_name"],
            "model": s["model"], "effort": s["effort"], "frontend": s["frontend"],
            "collection_mode": s["collection_mode"],
            "approval_msg": s["approval_msg"], "current_tool": s["current_tool"],
            "turns": s["turns"], "end_reason": s["end_reason"],
            "bg_count": bg_n, "bg_agents": bg_ag, "bg_shells": bg_sh,
            "partial": s["agent"] != "claude-code" and s["collection_mode"] != "hooks",
        })

    order = {"needs_approval": 0, "awaiting_input": 1}
    attention = sorted(
        (s for s in sessions if s["state"] in order and not s["unconfirmed"]),
        key=lambda s: (order[s["state"]], -s["state_min"]),
    )

    # KPI: 오늘 완료 턴 + 어제 같은 시각까지와 비교
    today = c.execute(
        "SELECT COUNT(*) AS n FROM events e WHERE event='turn_done'"
        " AND date(ts_hub,'localtime') = date('now','localtime')"
        " AND NOT EXISTS (SELECT 1 FROM sessions x WHERE x.device_id=e.device_id AND x.agent=e.agent AND x.session_id=e.session_id AND x.frontend='auto')").fetchone()["n"]
    ydelta = c.execute(
        "SELECT COUNT(*) AS n FROM events e WHERE event='turn_done'"
        " AND date(ts_hub,'localtime') = date('now','localtime','-1 day')"
        " AND time(ts_hub,'localtime') <= time('now','localtime')"
        " AND NOT EXISTS (SELECT 1 FROM sessions x WHERE x.device_id=e.device_id AND x.agent=e.agent AND x.session_id=e.session_id AND x.frontend='auto')").fetchone()["n"]
    spark12 = c.execute(
        "SELECT strftime('%Y-%m-%dT%H', ts_hub, 'localtime') AS h, COUNT(*) AS n"
        " FROM events e WHERE event='turn_done' AND ts_hub >= datetime('now','-12 hours')"
        " AND NOT EXISTS (SELECT 1 FROM sessions x WHERE x.device_id=e.device_id AND x.agent=e.agent AND x.session_id=e.session_id AND x.frontend='auto')"
        " GROUP BY h").fetchall()
    by_hour = {r["h"]: r["n"] for r in spark12}
    hours = []
    local_now = now.astimezone()
    for i in range(11, -1, -1):
        h = (local_now - timedelta(hours=i)).strftime("%Y-%m-%dT%H")
        hours.append({"hour": h[-2:] + "시", "n": by_hour.get(h, 0)})

    handoffs = []
    for h in c.execute(
        "SELECT h.*, fd.name AS from_name, td.name AS to_name FROM handoffs h"
        " LEFT JOIN devices fd ON fd.id = h.from_device"
        " JOIN devices td ON td.id = h.to_device"
        " WHERE h.status IN ('pending','delivered','in_progress')"
        " ORDER BY h.id DESC LIMIT 10"):
        handoffs.append({
            "id": h["id"], "hf": f"HF-{h['id']:03d}",
            "from": h["from_name"], "to": h["to_name"],
            "repo": h["repo"], "branch": h["branch"], "doc_path": h["doc_path"],
            "summary": h["summary"], "doc": h["doc"], "status": h["status"],
            "created_at": h["created_at"], "delivered_at": h["delivered_at"],
        })

    active = [s for s in sessions if s["state"] != "ended"]
    return {
        "generated_at": utcnow(),
        "ttl_min": ttl,
        "devices": list(devices.values()),
        "sessions": sessions,
        "attention": attention,
        "handoffs": handoffs,
        "kpi": {
            "attention": len(attention),
            "approval": sum(1 for s in attention if s["state"] == "needs_approval"),
            "awaiting": sum(1 for s in attention if s["state"] == "awaiting_input"),
            "working": sum(1 for s in active if s["state"] == "working" and not s["unconfirmed"]),
            "unconfirmed": sum(1 for s in active if s["unconfirmed"]),
            "devices_online": sum(1 for d in devices.values() if d["online"]),
            "devices_total": len(devices),
            "today_turns": today,
            "yesterday_turns_same_time": ydelta,
            "spark12": hours,
            "usage": usage.snapshot() if (CFG.usage_enabled and include_usage) else None,
        },
    }


_FEED_FROM = (
    " FROM events e JOIN devices d ON d.id=e.device_id"
    " LEFT JOIN sessions s ON s.device_id=e.device_id AND s.agent=e.agent"
    "   AND s.session_id=e.session_id"
)


def _feed_conds(device: str = "", project: str = "", days: int = 0,
                noauto: bool = False) -> tuple[list[str], list]:
    """이벤트 피드 공용 WHERE 조각. '(unknown)'은 UI의 빈 프로젝트 표기와 같은 의미."""
    conds, args = ["e.event != 'heartbeat'"], []
    if noauto:
        conds.append("(s.frontend IS NULL OR s.frontend != 'auto')")
    if device:
        conds.append("d.name = ?"); args.append(device)
    if project == "(unknown)":
        conds.append("(e.project IS NULL OR e.project = '')")
    elif project:
        conds.append("e.project = ?"); args.append(project)
    if days > 0:
        conds.append("e.ts_hub >= datetime('now', ?)"); args.append(f"-{int(days)} days")
    return conds, args


def feed(c, limit: int = 50, offset: int = 0, device: str = "", project: str = "",
         days: int = 0, noauto: bool = False) -> list[dict]:
    conds, args = _feed_conds(device, project, days, noauto)
    rows = c.execute(
        "SELECT e.id AS eid, e.ts_hub, e.event, e.agent, e.session_id, e.project,"
        " d.name AS device, e.payload, s.task_summary, s.last_prompt, s.frontend,"
        " s.rowid AS srow"
        + _FEED_FROM +
        " WHERE " + " AND ".join(conds) +
        " ORDER BY e.id DESC LIMIT ? OFFSET ?",
        args + [limit if limit > 0 else -1, max(offset, 0)],  # limit 0 = 무제한
    ).fetchall()
    out = []
    for r in rows:
        try:
            payload = json.loads(r["payload"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        # 태스크 = 세션의 작업 요약. 내용 = 이벤트 고유 정보만(원문 출력·프롬프트는 싣지 않음)
        task = r["task_summary"] or r["last_prompt"] or ""
        note = (payload.get("message") or payload.get("tool")
                or payload.get("reason") or payload.get("source") or "")
        out.append({
            "id": r["eid"],
            "ts": r["ts_hub"], "event": r["event"], "device": r["device"],
            "agent": r["agent"], "session_id": r["session_id"],
            "project": r["project"], "frontend": r["frontend"],
            "sid_num": r["srow"],
            "task": str(task)[:120],
            "note": str(note)[:120],
        })
    return out


def feed_page(c, page: int, per: int, device: str = "", project: str = "",
              days: int = 0, noauto: bool = False) -> dict:
    """이벤트 탭용 페이지 응답 — 필터를 서버에서 걸고 해당 페이지만 싣는다.
    facets(드롭다운 옵션)는 기간·선택 필터와 무관하게 탭 범위(비heartbeat·noauto) 전체 기준."""
    conds, args = _feed_conds(device, project, days, noauto)
    total = c.execute(
        "SELECT COUNT(*)" + _FEED_FROM + " WHERE " + " AND ".join(conds), args
    ).fetchone()[0]
    pages = max(1, -(-total // per))
    page = min(max(page, 1), pages)
    rows = feed(c, limit=per, offset=(page - 1) * per,
                device=device, project=project, days=days, noauto=noauto)
    fconds, fargs = _feed_conds(noauto=noauto)
    fwhere = " WHERE " + " AND ".join(fconds)
    devices = [r[0] for r in c.execute(
        "SELECT DISTINCT d.name" + _FEED_FROM + fwhere + " ORDER BY d.name", fargs)]
    projects = [r[0] or "(unknown)" for r in c.execute(
        "SELECT DISTINCT COALESCE(e.project,'')" + _FEED_FROM + fwhere +
        " ORDER BY 1", fargs)]
    return {"rows": rows, "total": total, "page": page, "pages": pages,
            "facets": {"devices": devices, "projects": sorted(set(projects))}}

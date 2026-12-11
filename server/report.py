"""일일/주간/월간 업무 리포트 + 사용 메트릭.

일일: events(prompt/turn_done/turn_update)를 프로젝트 → 세션 → 턴(지시·응답 짝)으로 묶어 업무일지 마크다운으로 요약한다.
주간·월간: 저장된 **일일 업무일지**를 재료로 종합한다 — 원본 로그를 다시 읽지 않는다. 기간이 길수록
로그가 상한을 넘겨 뒷부분이 통째로 잘리던 문제가 없어지고, 일일에서 정한 서비스·주제 이름이 그대로 이어진다.
에이전트 사용 메트릭(세션·턴·활동시간·시간대·잔디)도 여기서 집계한다.

이름 공간은 registry.Registry 스냅샷으로 받는다(순수 함수 유지 — DB·LLM은 reporting이 주입).
- 최상위 서비스명은 레지스트리(확정 + 제안 중)에서만 나온다. 모델이 새 이름이 필요하면 **제안**으로 내고,
  코드가 접수·검증한다(닫힌 이름 공간을 사람이 .env로만 키우던 구조의 대체 — 2026-08-28).
- 출력 형식·금칙어는 프롬프트 문구가 아니라 validate()가 결정적으로 검사한다.
"""
import datetime
import json
import re

from . import state
from .config import CFG
from .registry import Registry

EMPTY_MD = "이 기간에 기록된 작업이 없습니다."

# 프롬프트 판 — 문구를 바꾸면 올린다. reports.prompt_version에 기록되어 "어느 판으로 만든 리포트인지" 남는다.
PROMPT_VERSION = "2026-12-01.1"

# 주간·월간 분량 상한 — 프롬프트 문구와 period_shape() 검사가 같은 값을 쓴다(2026-12-01: 주간이 월간보다 3배
# 길던 문제를 주간에 먼저 고쳤더니 이번엔 월간이 주간보다 길어져, 간결 형식을 두 기간 공통으로 올림).
PERIOD_LINE_MAX = 120                      # 줄당 글자 수(불릿 뒤 본문)
PERIOD_MAX_DETAILS = {"week": 4, "month": 2}   # 4칸 과제 하나에 딸린 8칸 세부 줄 수
MONTH_MAX_TOPICS = 4                       # 월간 서비스 하나의 4칸 주제 수

# 내용 없는 응답 — 알림만 받고 할 일이 없던 턴의 정형 문구. 걸러내지 않으면 자리만 차지한다
# (2026-08-27 일일: 45턴 중 13턴).
_EMPTY_RESPONSES = ("no response requested",)

# 주입 메시지(state.is_injected)는 지시에서 빼되 두 종류는 배경 맥락(notes)으로 살린다: task-notification은
# <summary>의 제목과 <event> 본문 발췌, cross-session-message·agent-message는 보낸 쪽 이름과 본문 발췌.
# 이어지는 응답의 대상('무슨 데이터'·'어느 기능')이 그날의 지시·응답에서 빠져 있을 때 이름을
# 되찾아 준다(2026-08-23 일일 리포트에 대상 없는 '데이터 재수집'만 남은 사례). 제목이 내부
# 라벨뿐인 알림은 본문의 원시 단서(스크립트·경로·인자)가 유일한 식별 재료다(2026-09-01:
# 재료가 알림 1턴뿐인 날, 라벨이 그대로 과제명이 된 사례).
_NOTE_SUMMARY = re.compile(r"<summary>(.*?)</summary>", re.S)
_NOTE_EVENT = re.compile(r"<event>(.*?)</event>", re.S)
_NOTE_LABEL = re.compile(r'"([^"]{4,})"')
NOTE_TITLE_CLIP = 120
NOTE_DETAIL_CLIP = 200

# 로그 한 줄 상한 — 지시는 훅이 600자로 보내고, 응답은 2,000자(2026-08-28 결정: 실측 p95 2,272자,
# 200자 상한은 글자의 18.6%만 보존했다). 초과분은 머리·꼬리를 남긴다.
PROMPT_CLIP = 600
RESPONSE_CLIP = 2000
RESPONSE_TAIL = 500
BLOCK_BUDGET = 120_000   # 프로젝트 블록당 문자 예산 — 응답 2,000자 기준 하루가 여유 있게 들어가고, 넘치면 압축


def _note(text):
    """알림 원문 → (제목, 본문 발췌). 제목이 따옴표로 묶여 있으면 그 제목만 취해
    같은 작업의 시작·종료 알림이 제목 기준 한 줄로 합쳐지게 한다."""
    m = _NOTE_SUMMARY.search(text)
    if not m:
        return "", ""
    s = " ".join(m.group(1).split())
    q = _NOTE_LABEL.search(s)
    e = _NOTE_EVENT.search(text)
    return (q.group(1) if q else s).strip(), (" ".join(e.group(1).split()).strip() if e else "")


# 다른 세션·에이전트가 보낸 메시지는 사용자 지시가 아니다 — 지시에서 빼고 알림(notes)으로만 남긴다.
# 제목은 보낸 쪽 이름(from-name, 없으면 from), 본문은 태그 안쪽.
_MSG_ATTR = {k: re.compile(r'(?<![\w-])' + k + r'="([^"]*)"') for k in ("from-name", "from")}
_MSG_BODY = re.compile(r"^<[\w-]+[^>]*>(.*?)(?:</[\w-]+>)?\s*$", re.S)


def _message_note(text):
    """다른 세션·에이전트 메시지 원문 → (보낸 쪽, 본문)."""
    head = text.split(">", 1)[0]
    title = ""
    for k in ("from-name", "from"):
        m = _MSG_ATTR[k].search(head)
        if m and m.group(1).strip():
            title = " ".join(m.group(1).split())
            break
    b = _MSG_BODY.match(text.strip())
    return title, " ".join((b.group(1) if b else "").split())


def _real_response(text):
    t = text.strip().lower().rstrip(".!")
    return bool(t) and not any(t.startswith(x) for x in _EMPTY_RESPONSES)


# 제외 프로젝트 이름 매칭 — 표기 차이('a-b'/'a b'/'a_b'/'ab')를 허용하되 단어 경계를 지킨다
# (부분 문자열 매치는 짧은 이름에서 오삭제를 폭증시킨다). 뒤쪽 경계는 영숫자만 막는다 —
# 한국어는 이름 뒤에 조사가 바로 붙어('acme를', 'acme의') 한글까지 막으면 언급이 그대로 샌다.
_WORD = "0-9A-Za-z가-힣"
_TAIL = "0-9A-Za-z"


def _excl_pattern(name):
    parts = [re.escape(x) for x in re.split(r"[^0-9A-Za-z가-힣]+", name) if x]
    if not parts:
        return None
    return re.compile(rf"(?<![{_WORD}])" + r"[\s_\-.]*".join(parts) + rf"(?![{_TAIL}])", re.I)


_EXCL_RES = tuple(p for p in (_excl_pattern(n) for n in CFG.report_exclude_projects) if p)
EXCL_MASK = "[제외 프로젝트]"


def mask_excluded(text):
    """제외 프로젝트 이름이 언급된 부분을 가린다. 줄 전체를 버리지 않는다 — 긴 지시가 제외 프로젝트를
    한 번 언급했다는 이유로 통째로 사라지던 문제(리뷰 2026-08-28). 이름이 다른 프로젝트 섹션을 타고
    요약에 되살아나는 것은 여전히 막는다."""
    for pat in _EXCL_RES:
        text = pat.sub(EXCL_MASK, text)
    return text


def mentions_excluded(text) -> bool:
    return any(p.search(text) for p in _EXCL_RES)


def clip(text, n=RESPONSE_CLIP, tail=0):
    """로그 한 줄 상한. 잘렸으면 잘렸다고 표시 — 표시가 없으면 모델이 '로그가 중간에 잘려 있다'며
    본문 대신 안내문을 쓰거나 남은 프로젝트를 통째로 건너뛴다(2026-08-26 일일 리포트 사고).
    tail>0이면 머리와 꼬리를 남긴다(응답: 결론은 앞에, 남은 일·다음 단계는 끝에 오는 구조)."""
    if len(text) <= n:
        return text
    if tail and n > tail:
        return text[:n - tail].rstrip() + " …(중략)… " + text[-tail:].lstrip()
    return text[:n].rstrip() + " …(이하 생략)"


_clip = clip   # 하위 호환


_BULLET = re.compile(r"^\s*[-*+] ")


def strip_meta(md):
    """모델이 붙인 머리말·맺음말을 잘라내고 불릿 마크다운만 남긴다.
    불릿이 하나도 없으면(작업 없음 안내 등) 원문 그대로 둔다."""
    lines = md.splitlines()
    at = [i for i, line in enumerate(lines) if _BULLET.match(line)]
    if not at:
        return md.strip()
    return "\n".join(lines[at[0]:at[-1] + 1]).strip()


_INDENT = re.compile(r"^( *)[-*+] ")


# 직전 일지에서 '아직 이어지는 세부'를 나타내는 표지 — 여러 날 도는 작업(러너·배치·이관)의
# 대상 이름이 세부에만 있을 때, 이 줄들이 다음 날 리포트에 정체성을 이어 준다.
_ONGOING = re.compile(r"(진행 중|예정|예상|대기(?!열)|보류|감시|미완|남음|재개)")


def topics(md, max_indent=4, ongoing_cap=12):
    """업무일지에서 주제 수준(들여쓰기 ≤ max_indent) 불릿만 — 직전 일지를 맥락으로 넣을 때 쓴다.
    세부(8칸 이상)는 넣지 않는다: 어제 한 일이 오늘 한 일로 되살아나는 것을 막는다.
    예외로 **계속 진행 중임을 나타내는 세부**(예정·대기·감시 등, _ONGOING)는 주제 바로 아래
    한 줄씩 남긴다 — 오늘 로그가 내부 라벨뿐인 알림 턴만 있어도 그 작업의 제품 수준 이름을
    이어받게 한다(2026-09-01: 라벨이 그대로 과제명이 된 사례)."""
    out = []
    n = 0
    for line in md.splitlines():
        m = _INDENT.match(line)
        if not m:
            continue
        if len(m.group(1)) <= max_indent:
            out.append(line.rstrip())
        elif n < ongoing_cap and _ONGOING.search(line):
            out.append(" " * (max_indent + 4) + "- " + clip(line[m.end():].strip(), 120))
            n += 1
    return "\n".join(out)


# 알림 라벨 토큰 처리용 일반어 두 벌 — 검색 키에서는 순수 잡음만 거르고(라벨의 '러너'·'배치'도
# 과거 일지를 찾는 데는 유효한 단서), 과제명 검사에서는 더 넓게 걸러 대상 없는 일반어 조합
# ('배치 러너 운영')이 라벨 유래 판정을 피해가지 못하게 한다.
_STOP_SEARCH = frozenset(
    ("로그 감시 오류 알림 이벤트 단계 전환 중단 재개 대기 시작 종료 완료 실패 성공 상태 진행"
     " monitor event error log alert").split())
_STOP_NAME = _STOP_SEARCH | frozenset(
    ("작업 배치 러너 운영 관리 점검 처리 대응 실행 자동 수집 정리"
     " task job runner stage batch run daily").split())


def _words(text):
    return re.findall(r"[0-9A-Za-z가-힣]+", text.lower())


def _label_keys(work):
    """알림 제목(' — ' 앞)에서 과거 일지 검색 키 추출 — 잡음어를 뺀 토큰과 인접 2어절('페이즈 2')."""
    keys = set()
    for v in work.values():
        for s in v["sessions"]:
            for t in s["turns"]:
                for n in t["notes"]:
                    w = _words(n.split(" — ", 1)[0])
                    keys.update(x for x in w if len(x) >= 2 and x not in _STOP_SEARCH)
                    keys.update(f"{a} {b}" for a, b in zip(w, w[1:])
                                if a not in _STOP_SEARCH and b not in _STOP_SEARCH)
    return keys


def archive_snippets(c, work, day, skip_day=None, days_back=90, cap=6):
    """오늘 알림 라벨의 키로 **과거 일일 일지**를 검색해, 라벨과 제품 수준 과제명을 잇는 발췌를
    돌려준다(최신순, (서비스, 과제)당 한 줄). 별도 기억 저장소를 두지 않는 이유(2026-09-01 결정):
    명명 규칙(내부 라벨은 괄호 보조)으로 일지 자체가 자가 색인 용어집이 되고, 일지는 이미 검증·
    보관·사람 확인을 거치는 정본이라 오염 관리가 따로 필요 없다. 새 테이블/컬럼은 결정적 코드가
    읽어야 할 때만 만든다 — 모델이 해석할 지식은 저장하지 않고 산출물에서 파생시킨다."""
    keys = _label_keys(work)
    if not keys:
        return []
    out, seen = [], set()
    for r in c.execute(
            "SELECT day, markdown FROM reports WHERE range='day' AND day < ? AND day >= date(?, ?)"
            " AND COALESCE(markdown,'') NOT IN ('', ?) ORDER BY day DESC",
            (day, day, f"-{days_back} days", EMPTY_MD)):
        if r["day"] == skip_day:                       # 직전 일지는 주제 목록으로 이미 들어간다
            continue
        top = topic = ""
        for line in r["markdown"].splitlines():
            m = _INDENT.match(line)
            if not m:
                continue
            indent, text = len(m.group(1)), line[m.end():].strip()
            if indent == 0:
                top, topic = text, ""
                continue
            if indent == 4:
                topic = text
            low = line.lower()
            if not any(k in low for k in keys) or (top, topic) in seen:
                continue
            seen.add((top, topic))
            path = " > ".join(x for x in (top, topic) if x)
            out.append(f"- [{r['day']}] {path}" + ("" if text == topic else ": " + clip(text, 160)))
            if len(out) >= cap:
                return out
    return out


def top_level_names(md) -> list:
    """최상위(들여쓰기 0) 불릿의 이름들 — 서비스명 검증·표시용."""
    out = []
    for line in md.splitlines():
        m = _INDENT.match(line)
        if m and len(m.group(1)) == 0:
            out.append(line[m.end():].strip())
    return out


def _pred(range_):
    """ts_hub(UTC 저장)를 로컬 날짜로 환산한 윈도우 조건. 파라미터는 _params로.
    week의 day는 그 주 월요일, month의 day는 그 달 1일로 정규화되어 들어온다(달력 고정)."""
    if range_ == "week":
        return "date(ts_hub,'localtime') BETWEEN date(?) AND date(?,'+6 days')"
    if range_ == "month":
        return "date(ts_hub,'localtime') BETWEEN date(?) AND date(?,'+1 month','-1 day')"
    return "date(ts_hub,'localtime') = date(?)"


def _params(range_, day):
    return (day, day) if range_ in ("week", "month") else (day,)


def period_days(range_, day, today):
    """기간에 속하는 로컬 날짜 목록(오늘까지). week=월요일 기준 7일, month=1일 기준 그 달."""
    d = datetime.date.fromisoformat(day)
    if range_ == "week":
        end = d + datetime.timedelta(days=6)
    elif range_ == "month":
        end = (d.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1)
    else:
        end = d
    end = min(end, datetime.date.fromisoformat(today))
    return [(d + datetime.timedelta(days=i)).isoformat() for i in range((end - d).days + 1)]


def _weekday(day):
    return "월화수목금토일"[datetime.date.fromisoformat(day).weekday()]


# ── 일일 원재료: 프로젝트 → 세션 → 턴 ─────────────────

def gather(c, range_, day):
    """프로젝트별 작업 원재료 — {project: {sessions, turns, n_sessions, repo}}.
    sessions = [{key, device, session_id, start, end, turns: [{prompts, notes, response}]}] (세션·턴 모두 시간순).
    repo = git remote(origin)가 잡힌 자체 저장소인가 — 매핑 없는 저장소의 블록 머리 문구를 가른다.
    key(S1, S2 …)는 프롬프트의 세션 표기 — 모델의 배치(assignments)가 이 키로 돌아온다.
    한 턴 = 지시(들) → 응답. 같은 세션에서 응답이 붙기 전까지의 지시는 한 턴에 모은다(알림이 쌓이거나
    실행 중 지시를 이어 보낸 경우). 지시도 응답도 없는 턴(알림만 받고 빈 응답)은 버린다.
    지시·응답이 하나도 없는 프로젝트, REPORT_EXCLUDE_PROJECTS 프로젝트, 자동화 세션은 제외."""
    pred = _pred(range_)
    skip = ("",) + CFG.report_exclude_projects
    # 제외 프로젝트의 세션이 다른 디렉터리(상위·형제 cwd)에서 낸 이벤트는 다른 project로 라벨돼
    # 이벤트 단위 필터를 빠져나간다 — 세션의 소속 프로젝트로도 한 번 더 거른다
    excl = CFG.report_exclude_projects
    sess_excl = (f" AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.device_id=e.device_id"
                 f" AND s.agent=e.agent AND s.session_id=e.session_id"
                 f" AND s.project IN ({','.join('?' * len(excl))}))" if excl else "")
    rows = c.execute(
        f"SELECT e.project, e.event, e.agent, e.session_id, e.device_id, e.payload, e.origin, d.name AS device,"
        f" strftime('%m/%d %H:%M', e.ts_hub, 'localtime') AS t"
        f" FROM events e LEFT JOIN devices d ON d.id=e.device_id"
        f" WHERE e.event IN ('prompt','turn_done','turn_update')"
        f"   AND COALESCE(e.project,'') NOT IN ({','.join('?' * len(skip))})"
        f"{sess_excl}"
        f"   AND {pred} AND {NOT_AUTO} ORDER BY e.ts_hub, e.id",
        skip + excl + _params(range_, day)).fetchall()
    proj = {}
    identified_turns = {}
    for r in rows:
        p = proj.setdefault(r["project"], {"sess": {}, "turns": 0, "repo": False})
        p["repo"] = p["repo"] or bool(r["origin"])
        s = p["sess"].setdefault(
            (r["device_id"], r["session_id"]),
            {"device": r["device"] or "?", "session_id": r["session_id"],
             "start": r["t"], "end": r["t"], "turns": []})
        s["end"] = r["t"]
        pl = json.loads(r["payload"] or "{}")
        turn_id = pl.get("turn_id")
        turn_key = (r["device_id"], r["agent"], r["session_id"], turn_id) if isinstance(turn_id, str) and turn_id else None
        if r["event"] == "turn_update":
            # A forced continuation updates the original response, without adding
            # another user turn or attaching it to a newer prompt.
            target = identified_turns.get(turn_key)
            if target is None and turn_key is not None:
                # The original turn may belong to yesterday. Keep today's final
                # result as response-only material, without another completed turn.
                target = {"prompts": [], "notes": [], "response": None}
                s["turns"].append(target)
                identified_turns[turn_key] = target
            if target is not None:
                resp = mask_excluded((pl.get("summary") or "").strip())
                target["response"] = clip(resp if _real_response(resp) else "", RESPONSE_CLIP, RESPONSE_TAIL)
            continue
        cur = s["turns"][-1] if s["turns"] and s["turns"][-1]["response"] is None else None
        if r["event"] == "prompt":
            t = mask_excluded((pl.get("prompt") or "").strip())
            if not t:
                continue
            if cur is None:
                cur = {"prompts": [], "notes": [], "response": None}
                s["turns"].append(cur)
            if state.is_injected(t):
                # 알림 두 종류만 배경 맥락(notes)으로 살리고 나머지 주입 메시지는 버린다
                if t.lstrip().startswith(state.NOTIFICATION_PREFIXES):
                    title, detail = _note(t)
                elif t.lstrip().startswith(state.MESSAGE_PREFIXES):
                    title, detail = _message_note(t.lstrip())
                else:
                    continue
                head = clip(title, NOTE_TITLE_CLIP)
                if head and not any(x.startswith(head) for x in cur["notes"]):
                    cur["notes"].append(head + (" — " + clip(detail, NOTE_DETAIL_CLIP) if detail else ""))
            else:
                cur["prompts"].append(clip(t, PROMPT_CLIP))
        else:
            p["turns"] += 1
            resp = mask_excluded((pl.get("summary") or "").strip())
            if not _real_response(resp):
                resp = ""
            if cur is None:
                cur = {"prompts": [], "notes": [], "response": None}
                s["turns"].append(cur)
            cur["response"] = clip(resp, RESPONSE_CLIP, RESPONSE_TAIL)
        if turn_key is not None and cur is not None:
            identified_turns[turn_key] = cur
    out = {}
    n = 0
    for name, p in proj.items():
        sessions = []
        for s in p["sess"].values():
            turns = [t for t in s["turns"] if t["prompts"] or t["response"]]
            for t in turns:
                t["response"] = t["response"] or ""
            if turns:
                n += 1
                sessions.append({**s, "key": f"S{n}", "turns": turns})
        if sessions:
            out[name] = {"sessions": sessions, "turns": p["turns"], "n_sessions": len(sessions), "repo": p["repo"]}
    return out


def active_projects(c, days=120, min_events=20):
    """최근 로그에 실제로 나타난 프로젝트(빈도순). 잡다한 임시 디렉터리명이 끼지 않게 최소 이벤트 수로 거른다."""
    return [r["project"] for r in c.execute(
        f"SELECT project, COUNT(*) n FROM events e"
        f" WHERE COALESCE(project,'') != ''"
        f"   AND ts_hub >= datetime('now',?) AND {NOT_AUTO}"
        f" GROUP BY project HAVING n >= ? ORDER BY n DESC", (f"-{days} days", min_events))
        if r["project"] not in CFG.report_exclude_projects]


# ── 렌더링·압축 ───────────────────────────────────────

def _render_turn(t):
    if t["prompts"]:
        head = "- 지시: " + " / ".join(t["prompts"])
        if t["notes"]:
            head += "  (알림: " + "; ".join(t["notes"]) + ")"
    elif t["notes"]:
        head = "- 알림: " + "; ".join(t["notes"])
    else:
        head = "- (지시 기록 없음)"
    return head + ("\n  응답: " + t["response"] if t["response"] else "")


def _render_session(s):
    head = f"[{s.get('key', 'S?')} · {s['device']} · {s['start']}~{s['end']} · 턴 {len(s['turns'])}]"
    if s.get("digest"):
        return head + " (압축 요약)\n" + s["digest"]
    return "\n".join([head] + [_render_turn(t) for t in s["turns"]])


def _render_block(p, v, reg: Registry):
    svc, strength = reg.service(p), reg.strength(p)
    if strength == "weak":
        head = (f"=== 서비스: {svc} (약한 기본값 — 이 디렉터리는 잡동사니라 내용이 다른 서비스면 그 서비스로 배치)"
                f" | 프로젝트: {p} (세션 {v['n_sessions']}, 턴 {v['turns']}) ===")
    elif strength == "none" and v.get("repo"):
        # 새 저장소의 첫 작업(초기 구성·권한·배포 준비)이 '알려진 서비스'인 코드 호스팅 운영 서비스로 흘러가던
        # 오배치 방지 — 자체 저장소는 그 자체가 프로젝트다
        head = (f"=== 서비스: {svc} (매핑 없음 · 자체 저장소 — 프로젝트명 그대로. 저장소 구성·권한·배포 같은 운영 작업도"
                f" 이 프로젝트 소속, 작업 대상이 목록의 다른 서비스 제품 자체일 때만 그 이름으로)"
                f" | 프로젝트: {p} (세션 {v['n_sessions']}, 턴 {v['turns']}) ===")
    elif strength == "none":
        head = (f"=== 서비스: {svc} (매핑 없음 — 프로젝트명 그대로; 알려진 서비스에 해당하면 그 이름으로)"
                f" | 프로젝트: {p} (세션 {v['n_sessions']}, 턴 {v['turns']}) ===")
    else:
        head = f"=== 서비스: {svc} | 프로젝트: {p} (세션 {v['n_sessions']}, 턴 {v['turns']}) ==="
    return "\n\n".join([head] + [_render_session(s) for s in v["sessions"]])


def digest_prompt(project, s):
    n = max(8, min(30, len(s["turns"]) // 3))
    return (
        f"아래는 프로젝트 '{project}'의 한 세션에서 AI 코딩 에이전트에게 준 지시와 응답의 시간순 기록이다.\n"
        f"나중에 업무일지로 정리할 재료로 쓰이도록 **시간순 불릿 {n}개 이내**로 압축하라.\n"
        "- 무엇을 했고(대상 데이터·화면·기능 이름 포함) 어떤 결정·결과·수치가 나왔는지, 최종 상태가 무엇인지 보존한다.\n"
        "- 대기·확인·잡담·되묻기 응답은 버린다. 방향이 바뀐 작업은 과정 대신 최종 상태로 적는다.\n"
        "- 머리말·맺음말 없이 불릿만 출력한다. 첫 글자는 반드시 '- '.\n\n"
        + _render_session(s))


def compress(work, llm, budget=BLOCK_BUDGET, reg: Registry | None = None):
    """블록이 예산을 넘는 프로젝트는 긴 세션부터 llm(prompt)→str 압축 요약(digest)으로 바꿔 예산 안에 넣는다.
    잘라내지 않는다 — 상한으로 뒷부분을 버리면 그날 오후 작업이 통째로 사라진다(2026-08-27 사고).
    llm이 빈 문자열을 돌려주면 그 세션은 원문을 유지하고 다음 세션으로 넘어간다."""
    reg = reg or Registry.from_env()
    for p, v in work.items():
        for s in sorted(v["sessions"], key=lambda x: -len(_render_session(x))):
            if len(_render_block(p, v, reg)) <= budget:
                break
            if s.get("digest") or len(s["turns"]) < 3:
                continue
            d = strip_meta(llm(digest_prompt(p, s)))
            if d:
                s["digest"] = d


# ── 프롬프트 ──────────────────────────────────────────

_AUDIENCE = (
    "읽는 사람은 프로덕트/프로젝트 매니저·오너다 —\n"
    "개발 구현 디테일이 아니라 **제품에 무엇이 달라졌고 어디까지 왔는지**를 명확하고 간결하게 서술한다.\n\n"
)

_STRUCTURE_HEAD = (
    "구조 — 헤더 없이 전부 불릿, 3단계 중첩:\n"
    "- **최상위 불릿(들여쓰기 0)** = 서비스명. 아래 '서비스 목록'의 표기를 **그대로** 쓴다 — 바꾸거나 줄이거나\n"
    "  괄호 부연·볼드를 붙이지 않는다. **서로 다른 서비스는 절대 합치지 않는다**(접두어가 같아도 별개).\n"
    "  보고할 내용이 없는 서비스는 최상위 불릿 자체를 만들지 않는다.\n"
    "- **4칸 들여쓴 불릿** = 과제/기능/영역 (예: 결제, 모바일앱, 워커 배치).\n"
    "- **8칸 들여쓴 불릿** = 구체적으로 한 일."
)
_STRUCTURE = _STRUCTURE_HEAD + " 더 세부는 12칸.\n\n"               # 일일
_STRUCTURE_PERIOD = _STRUCTURE_HEAD + " 12칸은 쓰지 않는다.\n\n"     # 주간·월간 — period_shape()가 검사

_STYLE = (
    "서술 규칙:\n"
    "- 프로덕트/프로젝트 매니저·오너가 읽는 보고서다. 함수명·변수명·파일명·내부 구현 용어를 쓰지\n"
    "  말고, **무엇이 달라졌는지 / 어떤 결정이 났는지 / 어디까지 진행됐는지**로 표현한다.\n"
    "- 간결한 명사구·완료형. `주제; 세부`, `→ 결과·전환` 표기를 활용해도 좋다.\n"
    "- 핸드오프·환경 설정·도구 정비처럼 수단·프로세스 성격의 작업은 **무엇에 대한 작업이었는지**\n"
    "  (대상 기능·과제)를 반드시 함께 적는다 — '기기 간 작업 이관'처럼 대상 없이 수단만 적지 않는다.\n"
    "- 각 항목은 그 리포트만 읽고도 무엇에 대한 작업인지 알 수 있어야 한다 — '데이터 수집',\n"
    "  '전량 분석', '오류 수정'처럼 **대상이 빠진 표기 금지**. 무슨 데이터·어느 화면·어느 기능인지를\n"
    "  항목이나 그 상위 불릿에 드러낸다.\n"
    "- 잡담·질문·메타 대화·시스템 알림·불완전 지시는 제외. 실제 수행·결정한 것만, 추측 금지.\n"
    "- 상태 표현을 보존한다 — 검토·권장·예정·진행 중인 것을 결정·완료로 격상하지 않는다.\n\n"
)


def _services_note(reg: Registry, allow_proposals=True):
    lines = []
    for s in reg.services:
        hint = " — ".join(x for x in (s.get("description") or "", "; ".join(s.get("cues") or [])) if x)
        lines.append(f"- {s['name']}" + (f" — {hint}" if hint else ""))
    for s in reg.proposed:
        lines.append(f"- {s['name']} (제안 중, 미확정)" + (f" — {s.get('description')}" if s.get("description") else ""))
    tail = ("목록에 없는 **새 서비스가 분명히 필요하면** proposals에 이름·설명·근거를 넣고 본문에서 그 이름을 최상위로 쓴다\n"
            "(그 이름이 서비스 목록에 등록된다 — 이름은 노션 업무일지 표기처럼 짧고 안정적으로). 저장소·디렉터리 이름은\n"
            "제안하지 않는다 — 매핑 없는 프로젝트는 블록 머리의 프로젝트명이 이미 최상위 기본값이다.\n"
            "**한 저장소 안의 작업은 그 저장소의 서비스(매핑이 없으면 프로젝트명) 소속이다** — 저장소 초기 구성·브랜치 규칙·\n"
            "권한·배포 연결·이력 재작성·공개 정보 점검처럼 저장소 운영 성격이어도 코드 호스팅·인프라 같은 운영 서비스로\n"
            "옮기지 않는다(그런 서비스는 여러 저장소·기기에 걸친 작업용). 다른 서비스로 옮기는 것은 작업 대상이 그 서비스의\n"
            "제품·인프라 자체일 때뿐이다.\n"
            if allow_proposals else
            "목록에 없는 이름은 최상위로 쓰지 않는다 — 업무일지에 이미 적힌 최상위 표기만 그대로 쓴다. 제안·부연·표기 설명을\n"
            "본문에 넣지 않는다. 각 항목의 서비스 배치도 업무일지의 것을 그대로 따른다 — 서비스 목록의 설명·단서를 근거로\n"
            "다른 서비스로 옮기지 않는다.\n")
    return ("서비스 목록 — 최상위 불릿은 이 표기 중 하나여야 한다. 항목의 **작업 대상**이 로그 블록의 서비스와 다르면\n"
            "(예: 어느 서비스 저장소를 열어둔 채 다른 서비스의 결함을 처리) 대상 서비스 아래에 둔다. 단서가 적힌 서비스는\n"
            "그 단서로 식별하고, 같은 세션에서 앞 지시가 밝힌 대상이 뒤 작업에도 이어지는지 흐름으로 판단한다.\n"
            + tail + "\n".join(lines) + "\n\n")


# 일일 구조화 출력 — 본문(markdown) + 세션별 배치(assignments) + 새 서비스 제안(proposals)
DOC_SCHEMA = {
    "type": "object",
    "properties": {
        "assignments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "session": {"type": "string", "description": "로그의 세션 표기 (S1, S2 …)"},
                    "service": {"type": "string", "description": "이 세션의 작업을 둔 최상위 서비스명"},
                    "task": {"type": "string", "description": "4칸 과제명"},
                    "evidence": {"type": "string", "description": "왜 그 서비스인지 한 줄 근거"},
                },
                "required": ["session", "service", "task", "evidence"],
                "additionalProperties": False,
            },
        },
        "proposals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "kind": {"type": "string", "enum": ["product", "tool", "ops"]},
                    "description": {"type": "string"},
                    "cues": {"type": "array", "items": {"type": "string"}},
                    "evidence": {"type": "string", "description": "근거 세션과 인용"},
                },
                "required": ["name", "kind", "description", "cues", "evidence"],
                "additionalProperties": False,
            },
        },
        "markdown": {"type": "string", "description": "업무일지 마크다운 — 불릿만"},
    },
    "required": ["assignments", "proposals", "markdown"],
    "additionalProperties": False,
}


def _corrections_note(corrections):
    """사람의 교정 사례 — 모델의 자기 메모보다 우선하는 기억. 같은 프로젝트·비슷한 작업은 이 결정을 따른다."""
    if not corrections:
        return ""
    lines = [f"- {c.get('day', '')} 프로젝트 '{c.get('project', '')}'의 세션을 '{c.get('before_service', '')}'에서"
             f" '{c.get('after_service', '')}'(으)로 옮김" + (f" — {c['reason']}" if c.get("reason") else "")
             for c in corrections[:20]]
    return ("사람의 교정 기록 — 이전 리포트에서 사람이 배치를 바로잡은 사례다. **같은 프로젝트의 비슷한 작업은 이 결정을 따른다**\n"
            "(서비스 목록의 단서보다 우선):\n" + "\n".join(lines) + "\n\n")


def build_day_prompt(day, work, reg: Registry | None = None, prev=None, corrections=(), archive=()):
    """하루치 원재료(gather → compress) → 업무일지 요청 (LLM 1회 호출, DOC_SCHEMA 구조화 출력).
    prev=(날짜, 직전 업무일지 md): 주제 목록만 넣어 이어지는 작업의 이름·묶음을 잇게 한다.
    corrections: 사람의 재라벨 기록 — 같은 프로젝트의 배치 판단에 우선 적용.
    archive: 과거 일지 발췌(archive_snippets) — 알림 라벨이 가리키는 과제의 이름 단서."""
    reg = reg or Registry.from_env()
    blocks = [_render_block(p, v, reg)
              for p, v in sorted(work.items(), key=lambda kv: (reg.service(kv[0]), kv[0]))]
    head = (
        f"아래는 하루({day}) 동안 AI 코딩 에이전트에게 준 지시와 그 응답을 프로젝트 → 세션 → 시간순으로\n"
        "모은 것이다. 이걸 **업무일지용 마크다운**으로 정리하라. " + _AUDIENCE
    )
    context = ""
    if prev:
        context = (
            f"직전 업무일지({prev[0]})의 주제 목록 — 오늘 작업의 맥락이다. 8칸 들여쓴 줄은 어제 기준\n"
            f"**진행 중이던 세부**로, 오늘 항목의 대상·이름을 식별하는 단서다:\n{topics(prev[1])}\n"
            "오늘 항목이 이 주제의 연장이면 **같은 서비스·기능 이름을 이어 쓰고** 하나의 흐름으로 묶는다.\n"
            "이 목록의 일을 오늘 한 일로 다시 쓰지는 않는다 — 오늘 로그에 있는 것만 쓴다.\n\n"
        )
    if archive:
        context += (
            "과거 일지에서 찾은 관련 항목 — 오늘 알림·백그라운드 작업의 라벨이 가리키는 **실제 과제를\n"
            "식별하는 단서**다. 여기 적힌 일을 오늘 한 일로 다시 쓰지는 않는다:\n"
            + "\n".join(archive) + "\n\n"
        )
    rules = (
        "일일 정리 규칙 (세션·턴의 나열이 아니라 과제 단위 정리):\n"
        "- 한 세션의 지시·응답은 **하나의 이어지는 작업 흐름**이다. 턴마다 항목을 만들지 말고, 그 흐름이\n"
        "  무엇을 위한 작업이었는지(과제·대상)를 4칸 주제로 잡고 세부를 8칸·12칸에 둔다.\n"
        "- 4칸 주제는 **과제 단위**다. 한 과제의 검증·수정·되돌림·후속 검토·운영 방식 검토는 그 과제\n"
        "  하나 아래에 둔다 — 단계나 작업 성격(검토/운영/데이터)마다 주제를 쪼개지 않는다.\n"
        "  하루 종일 한 과제를 다뤘으면 4칸 주제가 한둘인 것이 정상이다.\n"
        "- 같은 서비스/과제를 여러 세션에서 다뤘으면 **하나로 합쳐** 결과 중심으로 정리한다.\n"
        "- 구현 중 방향 전환·보류·취소가 있었으면 과정을 늘어놓지 말고 최종 상태로 표기한다\n"
        "  (예: '~ 구현 → 접근 변경', '~ 시도 → 보류', '~ 추가했다 제거').\n\n"
    )
    log_notes = (
        "로그 읽는 법:\n"
        "- '지시:'는 사람이 준 지시, '응답:'은 그 턴의 에이전트 마지막 응답이다. 둘은 한 짝이다.\n"
        "- '알림:'으로 시작하는 턴은 백그라운드 작업이 보낸 알림('제목 — 본문 발췌')이고 뒤의 응답이\n"
        "  그 결과 처리다. 알림은 응답의 **대상·맥락을 식별하는 데만** 쓰고, 지시·응답에 없는 일을\n"
        "  알림만 보고 항목으로 만들지 않는다. 알림 제목은 자동화가 붙인 **내부 라벨**이다 — 과제·항목\n"
        "  이름으로 그대로 쓰지 말고, 응답·본문 발췌·직전 주제에서 확인되는 제품 수준의 대상으로\n"
        "  명명한다(내부 라벨은 필요하면 괄호 보조로만).\n"
        "- '(압축 요약)' 세션은 긴 세션을 미리 불릿으로 줄인 것이다 — 원문 턴과 같은 무게로 다룬다.\n"
        "- 항목이 길면 '…(중략)…'·'…(이하 생략)'이 붙어 있다. 드러난 범위까지 반영하되 잘림 자체는 언급하지\n"
        "  않고 되묻지 않는다.\n\n"
    )
    output = (
        "출력(JSON):\n"
        "- markdown: 업무일지 본문. 머리말·맺음말·헤더 없이 불릿만, 들여쓰기 0/4/8/12칸.\n"
        "- assignments: 로그의 **모든 세션**(S1, S2 …)에 대해 어느 서비스·과제 아래 두었는지와 근거 한 줄.\n"
        "  세션 하나가 두 서비스에 걸치면 주된 것 하나를 적는다.\n"
        "- proposals: 목록에 없는 새 서비스가 필요할 때만. 없으면 빈 배열.\n\n"
    )
    return (head + context + _STRUCTURE + rules + _STYLE + log_notes + _services_note(reg)
            + _corrections_note(corrections) + output + "로그:\n" + "\n\n".join(blocks))


def build_period_prompt(range_, day, dailies, reg: Registry | None = None, corrections=()):
    """주간·월간: 일일 업무일지 모음 → 종합 보고 요청 (LLM 1회 호출, 텍스트 출력).
    dailies = [(날짜, 업무일지 md)] 날짜순. 원본 로그가 아니라 일일 결과를 재료로 쓴다.
    corrections: 기간 내 사람의 재라벨 기록 — 일일에서 바로잡은 배치를 종합이 단서로 되돌리지 않게 한다."""
    reg = reg or Registry.from_env()
    label = {"week": "한 주(월~일)", "month": "한 달"}[range_]
    kind = {"week": "주간보고", "month": "월간보고"}[range_]
    head = (
        f"아래는 {label}({day} 시작) 동안의 **일일 업무일지**를 날짜순으로 모은 것이다. 각 업무일지는\n"
        "서비스 > 과제 > 세부의 3단계 불릿이다. 이걸 **" + kind + "용 마크다운**으로 종합하라. " + _AUDIENCE
    )
    structure = (
        _STRUCTURE_PERIOD
        + "- 최상위 서비스명은 업무일지의 최상위 불릿에 적힌 표기를 그대로 쓰고, 날짜가 달라도 같은 서비스명이면\n"
          "  하나로 합친다.\n\n"
    )
    terse = (
        "간결 형식 (중요 — 회의에서 한눈에 읽히는 보고다. 일일 일지를 줄여 옮긴 것이 아니다):\n"
        "- 서비스(0칸) → 과제(4칸) → 세부(8칸)까지만. **12칸 금지.** 한 줄로 끝나는 과제는 세부 없이\n"
        "  4칸 한 줄로 쓴다: `과제; 한 일 → 결과·상태`. 작은 서비스는 과제 한 줄이면 된다.\n"
        f"- 각 줄은 짧은 명사구다 — 60자 안팎, 길어도 {PERIOD_LINE_MAX}자를 넘기지 않는다. 문장·긴 괄호 나열을 쓰지 않는다.\n"
        "- 남길 것: 무엇이 달라졌는지와 상태(완료·배포·대기·보류). 수치는 핵심 전후 한 쌍만 (예: '응답 800ms → 200ms').\n"
        "- 뺄 것: 원인 분석·조사 경위, 검토·기각·권고의 과정, 담당자 전달·안내, 검증 절차, 사고 경과, 남은 일 목록.\n"
        "  미완료는 따로 줄을 만들지 말고 줄 끝에 `→ 배포 대기`·`→ 결정 대기`처럼 상태로만 붙인다.\n"
        "- 예 (형식만 참고, 서비스명은 서비스 목록의 것을 쓴다):\n"
        "```\n"
        "- 서비스A\n"
        "    - 결제\n"
        "        - 정기결제; 카드 변경, 실패 재시도 → 배포\n"
        "        - 환불 정책 개편 → 결정 대기\n"
        "    - 앱 2.1.0; 다크 모드, 최소 지원 OS 상향 → 출시 대기\n"
        "    - 검색 유입; 목록 페이지 추가, 공유 미리보기 태그 정비\n"
        "```\n\n"
    )
    rules = terse + {
        "week": (
            "주간 종합 규칙:\n"
            f"- 세부는 과제당 {PERIOD_MAX_DETAILS['week']}줄 이내. 같은 서비스의 비슷한 과제는 영역 하나로 묶는다\n"
            "  (예: 보안 작업 여럿 → '보안' 아래 세부로).\n"
            "- 여러 날에 걸친 같은 과제는 일일의 주제 이름을 이어 받아 하나로 묶는다. 지엽적 수정은 묶거나 생략한다.\n"
            "- 한 주 동안 만들고 고치고 번복한 일은 **주말 기준 최종 상태 한 줄**로 (예: 색을 3번 바꿨어도 '색상 체계 확정').\n"
            "- 항목 수는 일일 합계보다 훨씬 적어야 정상이고, 전체가 한 화면에 들어오는 분량을 지향한다.\n\n"
        ),
        "month": (
            "월간 종합 규칙 (주간보다 한 단계 더 포괄적인 종합):\n"
            "- 일·주 단위 사건이 아니라 **한 달의 성과와 진척**을 쓴다. 여러 과제가 하나의 방향이면 묶어서\n"
            "  '무엇이 어디까지 왔는지' 한 줄로 쓴다 (예: '결제 개편; 설계부터 구현까지 → 배포 완료').\n"
            f"- 서비스당 주제 {MONTH_MAX_TOPICS}개 이내, 주제당 세부 {PERIOD_MAX_DETAILS['month']}줄 이내. "
            "지엽적 수정·시행착오·중간 과정은 쓰지 않는다.\n"
            "- 분량은 주간 한 주치보다 짧아야 한다 — 기간이 길다고 길어지면 실패다.\n\n"
        ),
    }[range_]
    body = "\n\n".join(f"=== {d} ({_weekday(d)}) ===\n{md}" for d, md in dailies)
    return (head + structure + rules + _STYLE + _services_note(reg, allow_proposals=False)
            + _corrections_note(corrections)
            + "출력: 머리말·맺음말·헤더 없이 불릿만, 들여쓰기 0/4/8칸.\n\n업무일지:\n" + body)


# ── 검증 ──────────────────────────────────────────────

# 모델이 본문에 섞는 메타 문구 — 잘림·되묻기·안내. 프롬프트 금지문 대신 여기서 잡는다.
_META_RE = re.compile(r"(로그가\s*(부족|없|잘려|잘림|중간)|기록이\s*(부족|없|잘려)|보내\s*주(세요|시면)|추가로 제공|확인 가능한 범위(까지|만)|…\(중략\)…|\(이하 생략\))")
_HEADER_RE = re.compile(r"^\s*#{1,6}\s")


def validate(md: str, allowed_names, block_services=()) -> list:
    """업무일지 형식 검사 — 위반 목록(빈 리스트 = 통과). 결정적이라 프롬프트 문구보다 믿을 수 있다.
    allowed_names: 최상위에 허용된 서비스명(확정 + 제안 중 + 이번 제안). block_services: 로그 블록의 서비스명."""
    problems = []
    allowed = set(allowed_names) | set(block_services)
    lines = md.splitlines()
    if not any(_BULLET.match(x) for x in lines):
        return ["불릿이 없음"]
    top_children = {}
    current = None
    for i, line in enumerate(lines, 1):
        if not line.strip():
            continue
        if _HEADER_RE.match(line):
            problems.append(f"{i}행: 헤더(#) 사용")
            continue
        m = _INDENT.match(line)
        if not m:
            problems.append(f"{i}행: 불릿이 아닌 줄 — {line.strip()[:40]}")
            continue
        indent = len(m.group(1))
        if indent % 4 or indent > 16:
            problems.append(f"{i}행: 들여쓰기 {indent}칸 (0/4/8/12만 허용)")
        text = line[m.end():].strip()
        if indent == 0:
            current = text
            top_children.setdefault(text, 0)
            if text not in allowed:
                problems.append(f"{i}행: 서비스 목록에 없는 최상위 '{text}'")
            if "**" in text or "(" in text:
                problems.append(f"{i}행: 최상위 서비스명에 부연·볼드 — '{text[:40]}'")
        elif current is not None:
            top_children[current] += 1
        if _META_RE.search(text):
            problems.append(f"{i}행: 메타 문구(잘림·되묻기·안내) — {text[:40]}")
        if mentions_excluded(text):
            problems.append(f"{i}행: 제외 프로젝트 이름 언급")
    for name, n in top_children.items():
        if n == 0:
            problems.append(f"빈 최상위 '{name}' (세부 없음)")
    return problems


def label_only_topics(md, work, corpus="") -> list:
    """4칸 과제명이 **사람 지시 없는 세션의 알림 제목**에서만 유래했는지 — validate()류의 위반 목록.
    프롬프트의 명명 규칙('알림 제목은 내부 라벨, 과제명 금지')을 결정적으로 뒷받침한다.
    오탐을 줄이는 두 장치: 검사 범위를 알림+응답뿐인 세션의 라벨 토큰으로 좁히고(지시가 있는
    세션은 지시가 대상을 명명), 괄호 안은 면제한다(허용된 '괄호 보조' 표기가 합법적 탈출구).
    corpus: 응답 외에 이름의 출처로 인정할 텍스트(직전 주제·과거 발췌·서비스 단서)."""
    suspects, explained = set(), set(_words(corpus))
    for v in work.values():
        for s in v["sessions"]:
            only_notes = all(not t["prompts"] for t in s["turns"])
            for t in s["turns"]:
                explained.update(_words(" ".join(t["prompts"]) + " " + (t["response"] or "")))
                if only_notes:
                    for n in t["notes"]:
                        suspects.update(w for w in _words(n.split(" — ", 1)[0])
                                        if len(w) >= 2 and w not in _STOP_NAME)
    suspects -= explained
    if not suspects:
        return []
    problems = []
    for i, line in enumerate(md.splitlines(), 1):
        m = _INDENT.match(line)
        if not m or len(m.group(1)) != 4:
            continue
        bad = [w for w in _words(re.sub(r"\([^)]*\)", " ", line[m.end():])) if w in suspects]
        if bad:
            problems.append(f"{i}행: 과제명이 알림의 내부 라벨에서만 유래 — '{line[m.end():].strip()[:40]}'"
                            f" (라벨 토큰: {', '.join(sorted(bad))})")
    return problems


def period_shape(md: str, range_: str) -> list:
    """주간·월간 분량 형식 검사 — validate()와 같은 위반 목록. 12칸은 두 프롬프트 모두 금지했지만 문구만으로는
    지켜지지 않았다(2026-11 월간에 12칸 7줄, 11/23 주간은 12칸 101줄로 251줄). 줄 길이·과제당 세부 수는 두 기간
    공통으로, 서비스당 주제 수는 월간만 잰다."""
    problems = []
    max_details = PERIOD_MAX_DETAILS.get(range_)
    service, topics = "", 0
    task, details = "", 0

    def end_task():
        if max_details is not None and details > max_details:
            problems.append(f"과제 세부 {details}줄({max_details}줄 이하) — '{task[:30]}'")

    def end_service():
        if range_ == "month" and topics > MONTH_MAX_TOPICS:
            problems.append(f"서비스 주제 {topics}개({MONTH_MAX_TOPICS}개 이하) — '{service[:30]}'")

    for i, line in enumerate(md.splitlines(), 1):
        m = _INDENT.match(line)
        if not m:
            continue
        indent, text = len(m.group(1)), line[m.end():].strip()
        if indent >= 12:
            problems.append(f"{i}행: 12칸 세부 단계 — '{text[:30]}'")
        elif indent == 0:
            end_task(); end_service()
            service, topics, task, details = text, 0, "", 0
        elif indent <= 4:
            end_task()
            topics, task, details = topics + 1, text, 0
        else:
            details += 1
        if len(text) > PERIOD_LINE_MAX:
            problems.append(f"{i}행: 줄이 김({len(text)}자, {PERIOD_LINE_MAX}자 이하) — '{text[:30]}'")
    end_task(); end_service()
    return problems


_SHAPE_MARKS = ("12칸 세부 단계", "줄이 김", "과제 세부", "서비스 주제")   # period_shape() 위반 표지


def repair_prompt(md: str, problems: list, period: bool = False) -> str:
    """period: 주간·월간 — 12칸을 쓰지 않으므로 어떤 위반을 고치든 0/4/8칸 기준으로 지시한다."""
    shape = any(k in p for p in problems for k in _SHAPE_MARKS)
    return ("아래 업무일지 마크다운에 형식 위반이 있다. **내용은 바꾸지 말고** 위반만 고쳐 같은 형식으로 다시 출력하라.\n"
            "위반 목록:\n" + "\n".join(f"- {p}" for p in problems) +
            f"\n\n규칙: 헤더 없이 불릿만, 들여쓰기 {'0/4/8' if period or shape else '0/4/8/12'}칸, 최상위는 서비스 목록의 표기 그대로(부연·볼드 없이),\n"
            "잘림·되묻기·안내 문구 없이, 세부 없는 최상위는 삭제. '내부 라벨에서만 유래' 위반은 세부 내용은 그대로\n"
            "두고 **그 항목의 이름만** 응답·직전 주제·과거 발췌에서 확인되는 대상으로 바꾼다(라벨은 괄호 보조로 유지 가능).\n"
            + ("분량 위반은 해당 부분만 줄이거나 합친다 — 이 위반에 한해 내용 축약을 허용한다. '12칸 세부 단계'는 그 줄을\n"
               "위 8칸 줄에 `;`·`,`로 합치거나 지엽적이면 뺀다. '줄이 김'은 그 줄을 대상·결과·상태만 남긴 짧은 명사구로\n"
               "줄인다. '과제 세부'는 그 과제의 세부를 합치거나 지엽적인 줄을 빼 상한 안으로 줄인다. '서비스 주제'는 그 서비스의\n"
               "비슷한 주제를 합치거나 지엽적인 주제를 빼 상한 안으로 줄인다.\n" if shape else "")
            + "\n업무일지:\n" + md)


# ── 폴백 ──────────────────────────────────────────────

def fallback_md(work, reg: Registry | None = None):
    """일일 LLM 실패/미가용 시 — 원재료 기반 최소 마크다운(요약 없이 나열)."""
    reg = reg or Registry.from_env()
    out, seen = [], None
    for p, v in sorted(work.items(), key=lambda kv: (reg.service(kv[0]), kv[0])):
        if reg.service(p) != seen:                     # 같은 서비스로 매핑된 프로젝트는 한 불릿 아래로
            seen = reg.service(p)
            out.append(f"- {seen}")
        lines = [t["response"] or " / ".join(t["prompts"])
                 for s in v["sessions"] for t in s["turns"]]
        out += ["    - " + x[:100] for x in lines[:6]]
    return "\n".join(out).strip() or EMPTY_MD


def fallback_period_md(dailies):
    """주간·월간 LLM 실패 시 — 일일 업무일지를 날짜 아래 그대로 나열."""
    out = []
    for d, md in dailies:
        out.append(f"- {d} ({_weekday(d)})")
        out += ["    " + line for line in md.splitlines() if line.strip()]
    return "\n".join(out).strip() or EMPTY_MD


# 자동화(frontend='auto') 세션의 이벤트 제외 — 리포트의 '자동화인가'는 이 세션 판정 하나다(프로젝트 이름으로
# 워커 디렉터리를 따로 거르지 않는다: 워커는 이벤트를 안 보내고, 새더라도 claude -p / codex exec 감지로 auto가 된다).
# 분 단위로 도는 상시 감시 잡이 수치를 압도해
# 사람 작업 메트릭이 무의미해지는 것을 방지. 리포트 본문(gather)에서도 제외한다(2026-08-18 사용자 결정
# — 반복 자동화는 업무일지에 쓸 내용이 아님).
NOT_AUTO = (" NOT EXISTS (SELECT 1 FROM sessions s WHERE s.device_id=e.device_id"
            " AND s.agent=e.agent AND s.session_id=e.session_id AND s.frontend='auto')")
# 실질 세션 = 프롬프트를 받았거나 턴을 돈 세션. 프롬프트·턴 없이 뜬 no-op 세션(모델 프로브 등)은
# turn_done이 없어 턴 수엔 애초에 안 잡히지만, 세션 수·활동시간·프로젝트 수는 아무 이벤트나
# 세므로 여기서 제외해야 부풀지 않는다.
SUBSTANTIVE = (" EXISTS (SELECT 1 FROM sessions s2 WHERE s2.device_id=e.device_id"
               " AND s2.agent=e.agent AND s2.session_id=e.session_id"
               " AND (s2.turns>0 OR COALESCE(s2.last_prompt,'')!=''))")


def last_event_at(c, day):
    """그날(로컬) 사람 세션의 마지막 지시·응답 시각(UTC ISO) — 저장된 일일 리포트가 그보다 오래됐으면 재생성 대상."""
    return last_event_in(c, "day", day)


def last_event_in(c, range_, day):
    """기간 안 사람 세션의 마지막 지시·응답 시각(UTC ISO). 없으면 None."""
    return c.execute(
        f"SELECT MAX(ts_hub) m FROM events e WHERE event IN ('prompt','turn_done','turn_update')"
        f" AND {_pred(range_)} AND {NOT_AUTO}", _params(range_, day)).fetchone()["m"]


def metrics(c, range_, day, reg: Registry | None = None):
    """활동 메트릭 — 윈도우 집계 + 프로젝트·서비스·기기/시간대 분포 + 잔디(최근 364일=52주, 윈도우 무관).
    잔디 기간은 52주 고정 — EVENT_RETENTION_DAYS를 유한하게 두면 그보다 짧게 유지할 것.
    자동화 세션은 전 수치에서 제외."""
    reg = reg or Registry.from_env()
    pred = _pred(range_)
    pr = _params(range_, day)
    turns = c.execute(
        f"SELECT COUNT(*) n FROM events e WHERE event='turn_done' AND {pred} AND {NOT_AUTO}",
        pr).fetchone()["n"]
    sessions = c.execute(
        f"SELECT COUNT(*) n FROM (SELECT DISTINCT device_id, session_id FROM events e"
        f" WHERE {pred} AND {NOT_AUTO} AND {SUBSTANTIVE})", pr).fetchone()["n"]
    projects = c.execute(
        f"SELECT COUNT(DISTINCT project) n FROM events e"
        f" WHERE COALESCE(project,'') != '' AND {pred} AND {NOT_AUTO} AND {SUBSTANTIVE}",
        pr).fetchone()["n"]
    # 활동 시간 ≈ 이벤트가 있는 30분 슬롯 수 × 0.5h (연속 몰입시간 근사)
    slots = c.execute(
        f"SELECT COUNT(*) n FROM (SELECT DISTINCT strftime('%Y%m%d%H',ts_hub,'localtime'),"
        f" CAST(strftime('%M',ts_hub,'localtime') AS INTEGER)/30 FROM events e"
        f" WHERE {pred} AND {NOT_AUTO} AND {SUBSTANTIVE})", pr).fetchone()["n"]
    per_project = [dict(r) for r in c.execute(
        f"SELECT project, COUNT(*) turns FROM events e WHERE event='turn_done'"
        f" AND COALESCE(project,'') != '' AND {pred} AND {NOT_AUTO}"
        f" GROUP BY project ORDER BY turns DESC", pr)]
    per_service: dict = {}
    for r in per_project:
        per_service[reg.service(r["project"])] = per_service.get(reg.service(r["project"]), 0) + r["turns"]
    per_device = [dict(r) for r in c.execute(
        f"SELECT d.name AS device, COUNT(*) turns FROM events e"
        f" JOIN devices d ON d.id=e.device_id"
        f" WHERE event='turn_done' AND {pred} AND {NOT_AUTO}"
        f" GROUP BY d.name ORDER BY turns DESC", pr)]
    hourly = {r["h"]: r["n"] for r in c.execute(
        f"SELECT strftime('%H',ts_hub,'localtime') h, COUNT(*) n FROM events e"
        f" WHERE event='turn_done' AND {pred} AND {NOT_AUTO} GROUP BY h", pr)}
    streak = {r["d"]: r["n"] for r in c.execute(
        f"SELECT date(ts_hub,'localtime') d, COUNT(*) n FROM events e"
        f" WHERE event='turn_done' AND ts_hub >= datetime('now','-365 days') AND {NOT_AUTO}"
        f" GROUP BY d")}
    return {
        "range": range_, "day": day,
        "turns": turns, "sessions": sessions, "projects": projects,
        "active_hours": round(slots * 0.5, 1),
        "per_project": per_project,
        "per_service": [{"service": k, "turns": v} for k, v in sorted(per_service.items(), key=lambda kv: -kv[1])],
        "per_device": per_device,
        "hourly": [{"hour": f"{i:02d}", "n": hourly.get(f"{i:02d}", 0)} for i in range(24)],
        "streak": streak,
    }

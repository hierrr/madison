#!/bin/bash
# MADISON collector 설치 — 멱등 (IMPLEMENTATION.md §8.3)
# 사용: curl -fsSL http://<허브IP>:16000/install.sh | bash -s -- --name studio --secret <등록암호> --hub http://<허브IP>:16000
# 옵션: --hub <URL> — 이 기기가 보고를 보낼 허브 주소. 첫 설치엔 필수, 재실행 시 생략하면 기존 값 유지.
#   · 기본은 내부망 직결(http://<허브IP>:16000, 허브 기기 자신은 http://127.0.0.1:16000)
#   · 터널 호스트(https://…)는 허브와 다른 망에서 보고하는 기기(이동형 노트북 등)에만
#   · 설치를 대행하는 에이전트에게: 허브에 터널이 있어도 내부망 상주 기기는 내부망 주소를 쓰고,
#     이 기기가 망 밖으로 나가는지 애매하면 사용자에게 확인할 것
# 옵션: --no-codex / --no-antigravity (해당 수집 제외)
# Claude Code·Codex·Antigravity CLI 수집이 기본이다.
set -euo pipefail

HUB=""
HUB_EXPLICIT=0
NAME=""
SECRET="${MADISON_ENROLL_SECRET:-}"
WITH_CODEX=1
WITH_ANTIGRAVITY=1
while [ $# -gt 0 ]; do
  case "$1" in
    --name) NAME="$2"; shift 2 ;;
    --secret) SECRET="$2"; shift 2 ;;
    --hub) HUB="$2"; HUB_EXPLICIT=1; shift 2 ;;
    --with-codex) WITH_CODEX=1; shift ;;   # 하위호환 — 이제 기본값
    --no-codex) WITH_CODEX=0; shift ;;
    --no-antigravity) WITH_ANTIGRAVITY=0; shift ;;
    *) echo "알 수 없는 옵션: $1" >&2; exit 1 ;;
  esac
done

MAD_DIR="$HOME/.claude/madison"
ENV_FILE="$MAD_DIR/env"
SETTINGS="$HOME/.claude/settings.json"
SKILLS_DIR="$HOME/.claude/skills"
note() { printf '\033[36m[MADISON]\033[0m %s\n' "$*"; }

# 재설치/갱신: --hub 미지정이면 이미 등록된 env의 MADISON_URL을 그대로 쓴다
if [ -z "$HUB" ] && [ -f "$ENV_FILE" ]; then
  SAVED_URL=$(sed -n 's/^MADISON_URL=//p' "$ENV_FILE" | head -1)
  [ -n "$SAVED_URL" ] && HUB="$SAVED_URL"
fi
# 기본값으로 터널을 조용히 잡지 않는다 — 첫 설치는 --hub 명시가 필수
if [ -z "$HUB" ]; then
  {
    echo "--hub <허브 주소>가 필요합니다."
    echo "  · 기본은 내부망 직결: --hub http://<허브IP>:16000 (허브 기기 자신은 http://127.0.0.1:16000)"
    echo "  · 터널 호스트(https://…)는 허브와 다른 망에서 보고할 기기(이동형 노트북 등)에만 권장"
    echo "  · 에이전트가 설치 중이라면: 이 기기가 허브와 같은 내부망에 상주하는지 애매할 때 사용자에게 확인"
  } >&2
  exit 1
fi

command -v jq >/dev/null 2>&1 || { echo "jq가 필요합니다: brew install jq" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "python3가 필요합니다" >&2; exit 1; }

mkdir -p "$MAD_DIR/throttle" "$MAD_DIR/locks" "$MAD_DIR/bin" "$MAD_DIR/pending" "$MAD_DIR/cache" "$SKILLS_DIR/handoff" "$SKILLS_DIR/pickup"
chmod 700 "$MAD_DIR/pending" "$MAD_DIR/cache"   # cache: account.py의 로그인 정보 요약 캐시(키 꼬리 해시 포함)

# ── 1) 파일 배치 (로컬 체크아웃이면 복사, 아니면 허브에서 다운로드) ──
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-/nonexistent}")" 2>/dev/null && pwd || echo /nonexistent)"
fetch() { # $1 상대경로 → $2 대상. 실패 시 대상을 건드리지 않고 1을 반환한다 (if/|| 안에서 errexit가 꺼져도 안전하도록 명시 처리)
  local staged
  staged=$(mktemp "$(dirname "$2")/.madison-download.XXXXXX") || return 1
  if [ -f "$SRC_DIR/$1" ]; then
    cp "$SRC_DIR/$1" "$staged" || { rm -f "$staged"; return 1; }
  else
    curl -fsSL -m 10 "$HUB/collector/$1" -o "$staged" || { rm -f "$staged"; return 1; }
  fi
  mv "$staged" "$2" || { rm -f "$staged"; return 1; }
}
# account.py를 가장 먼저 받는다 — report.sh·worker.py가 이 파일을 옆에서 불러 쓰므로, 못 받으면 아무것도 교체하기 전에
# 중단한다(새 훅이 계정 규칙 없이 돌거나 구·신 파일이 섞이는 것을 막는다). fetch는 실패 시 대상을 건드리지 않는다.
fetch account.py "$MAD_DIR/account.py" || { echo "account.py를 받지 못했습니다 — 기존 파일을 바꾸지 않고 설치를 중단합니다 (허브 연결 확인 후 재실행)" >&2; exit 1; }
# launchd 잡의 실행 파일명 = 로그인 항목 표시 이름이므로, 잡 스크립트는 madison-* 스텁명으로 배치한다
fetch antigravity.py "$MAD_DIR/antigravity.py"
fetch worker.py "$MAD_DIR/worker.py"
fetch version.json "$MAD_DIR/version.json"
fetch report.sh "$MAD_DIR/report.sh"
fetch flush.sh "$MAD_DIR/bin/madison-flush"
fetch skills/handoff/SKILL.md "$SKILLS_DIR/handoff/SKILL.md"
fetch skills/pickup/SKILL.md "$SKILLS_DIR/pickup/SKILL.md"
TMPL="$(mktemp)"; fetch hooks.template.json "$TMPL"
chmod 700 "$MAD_DIR/report.sh" "$MAD_DIR/bin/madison-flush"
note "collector 파일 배치 완료"

# ── 2) 등록 — env에 토큰이 이미 있으면 생략 (§8.3 멱등) ──
if [ -f "$ENV_FILE" ] && grep -q '^MADISON_TOKEN=..*' "$ENV_FILE" 2>/dev/null; then
  # --hub를 명시하고 재실행하면 재등록 없이 보고 주소만 전환한다 (내부망↔터널)
  SAVED_URL=$(sed -n 's/^MADISON_URL=//p' "$ENV_FILE" | head -1)
  if [ "$HUB_EXPLICIT" = "1" ] && [ -n "$SAVED_URL" ] && [ "$SAVED_URL" != "$HUB" ]; then
    TMP_ENV=$(mktemp)
    sed "s|^MADISON_URL=.*|MADISON_URL=$HUB|" "$ENV_FILE" > "$TMP_ENV" && cat "$TMP_ENV" > "$ENV_FILE"
    rm -f "$TMP_ENV"
    note "보고 주소 변경: $SAVED_URL → $HUB (토큰 유지)"
  fi
  note "이미 등록된 기기 — enroll 생략"
else
  [ -n "$NAME" ] || { echo "--name <기기명> 필요" >&2; exit 1; }
  [ -n "$SECRET" ] || { echo "--secret <등록암호> 또는 MADISON_ENROLL_SECRET 필요" >&2; exit 1; }
  RESP=$(curl -fsS -m 10 -H 'Content-Type: application/json' -X POST "$HUB/api/enroll" \
    --data-binary "$(jq -cn --arg n "$NAME" --arg s "$SECRET" '{name:$n, secret:$s}')") \
    || { echo "등록 실패 — 허브 응답 없음 또는 거절" >&2; exit 1; }
  TOKEN=$(printf '%s' "$RESP" | jq -r '.token // empty')
  [ -n "$TOKEN" ] || { echo "등록 실패: $RESP" >&2; exit 1; }
  umask 177
  {
    echo "MADISON_URL=$HUB"
    echo "MADISON_TOKEN=$TOKEN"
    echo "MADISON_DEVICE=$NAME"
    echo "MADISON_DEBUG=0"
  } > "$ENV_FILE"
  umask 022
  note "기기 '$NAME' 등록 완료 (토큰은 $ENV_FILE, chmod 600)"
fi

# ── 3) 전역 훅 병합 — 이미 동일하면 no-op, 다른 도구 훅은 보존 ──
python3 - "$SETTINGS" "$TMPL" <<'PY'
import json, sys, time
from pathlib import Path

settings_path, tmpl_path = Path(sys.argv[1]), Path(sys.argv[2])
settings = json.loads(settings_path.read_text()) if settings_path.exists() else {}
tmpl = json.loads(tmpl_path.read_text())["hooks"]

hooks = settings.setdefault("hooks", {})
changed = False
for event, entries in tmpl.items():
    existing = hooks.setdefault(event, [])
    for entry in entries:
        wanted = entry["hooks"][0]
        cmd = wanted["command"]
        found = next((h for e in existing if isinstance(e, dict)
                      for h in e.get("hooks", []) if isinstance(h, dict) and h.get("command") == cmd), None)
        if found is None:
            existing.append(entry)
            changed = True
        elif event == "SessionEnd" and found.get("timeout") != wanted.get("timeout"):
            found["timeout"] = wanted["timeout"]
            changed = True

if changed:
    if settings_path.exists():
        backup = settings_path.with_name(f"settings.json.bak-madison-{time.strftime('%Y%m%d%H%M%S')}")
        backup.write_text(settings_path.read_text())
    settings_path.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
    print("[MADISON] 전역 훅 설치됨 (기존 설정은 .bak-madison-* 백업)")
else:
    print("[MADISON] 전역 훅 이미 최신 — 변경 없음")
PY
rm -f "$TMPL"

# ── 4) 스풀 플러셔 launchd 잡 (macOS) ──
if [ "$(uname)" = "Darwin" ]; then
  PLIST="$HOME/Library/LaunchAgents/dev.madison.flush.plist"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>dev.madison.flush</string>
  <key>ProgramArguments</key><array>
    <string>$MAD_DIR/bin/madison-flush</string>
  </array>
  <key>StartInterval</key><integer>300</integer>
  <key>WatchPaths</key><array><string>$MAD_DIR/pending</string></array>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$MAD_DIR/flush.log</string>
  <key>StandardErrorPath</key><string>$MAD_DIR/flush.log</string>
</dict></plist>
EOF
  launchctl bootout "gui/$(id -u)/dev.madison.flush" 2>/dev/null || true
  sleep 1
  launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null \
    || { sleep 1; launchctl bootstrap "gui/$(id -u)" "$PLIST"; }
  note "종료 작업 감시·스풀 플러셔 등록 (즉시 처리, 재시도 5분 주기)"

  # 서버에서 제거된 구형 P3 태스크 폴러 정리 — 라벨이 기기마다 달라 plist 내용(api/tasks)으로 식별한다.
  grep -l 'api/tasks' "$HOME/Library/LaunchAgents"/*.plist 2>/dev/null | while IFS= read -r OLD_PLIST; do
    OLD_LBL=$(/usr/libexec/PlistBuddy -c 'Print :Label' "$OLD_PLIST" 2>/dev/null || basename "$OLD_PLIST" .plist)
    launchctl bootout "gui/$(id -u)/$OLD_LBL" 2>/dev/null || true
    rm -f "$OLD_PLIST"
    note "구형 태스크 폴러 제거: $OLD_LBL"
  done || true
fi

# ── 5) Codex lifecycle hooks (기본 — --no-codex로 제외) ──
if [ "$WITH_CODEX" = "1" ]; then
  CODEX_DIR="${CODEX_HOME:-$HOME/.codex}"
  CODEX_HOOKS="$CODEX_DIR/hooks.json"
  mkdir -p "$CODEX_DIR"
  CTMPL="$(mktemp)"; fetch codex-hooks.template.json "$CTMPL"

  # Codex에서도 /handoff·/pickup을 쓸 수 있게 같은 스킬(SKILL.md 호환)을 설치한다 — 에이전트 선택은 사용자 몫.
  mkdir -p "$CODEX_DIR/skills/handoff" "$CODEX_DIR/skills/pickup"
  cp "$SKILLS_DIR/handoff/SKILL.md" "$CODEX_DIR/skills/handoff/SKILL.md"
  cp "$SKILLS_DIR/pickup/SKILL.md" "$CODEX_DIR/skills/pickup/SKILL.md"
  note "Codex에도 /handoff·/pickup 스킬 설치"

  # 기존 사용자 훅을 보존하며 MADISON 훅만 멱등 병합한다.
  python3 - "$CODEX_HOOKS" "$CTMPL" <<'PY'
import json, sys, time, tomllib
from pathlib import Path

hooks_path, tmpl_path = Path(sys.argv[1]), Path(sys.argv[2])
doc = json.loads(hooks_path.read_text()) if hooks_path.exists() else {}
tmpl = json.loads(tmpl_path.read_text())
hooks = doc.setdefault("hooks", {})
changed = False

for event, entries in tmpl["hooks"].items():
    existing = hooks.setdefault(event, [])
    for entry in entries:
        wanted = entry["hooks"][0]
        cmd = wanted["command"]
        found = None
        for group in existing:
            if not isinstance(group, dict):
                continue
            for handler in group.get("hooks", []):
                if isinstance(handler, dict) and handler.get("command") == cmd:
                    found = handler
                    break
            if found is not None:
                break
        if found is None:
            existing.append(entry)
            changed = True
        elif found != wanted:
            found.clear()
            found.update(wanted)
            changed = True

if changed:
    if hooks_path.exists():
        backup = hooks_path.with_name(f"hooks.json.bak-madison-{time.strftime('%Y%m%d%H%M%S')}")
        backup.write_text(hooks_path.read_text())
    hooks_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    print("[MADISON] Codex lifecycle hooks 설치됨 (기존 훅 보존)")
else:
    print("[MADISON] Codex lifecycle hooks 이미 최신 — 변경 없음")

config_path = hooks_path.with_name("config.toml")
if config_path.exists():
    try:
        # hooks.state는 Codex의 신뢰 해시 저장소일 뿐 훅 정의가 아니다 — 그 외 키가 있을 때만 안내
        if any(k != "state" for k in tomllib.loads(config_path.read_text()).get("hooks", {})):
            print("[MADISON] 참고: config.toml inline hooks도 있어 Codex가 두 소스를 병합합니다")
    except tomllib.TOMLDecodeError:
        pass
PY
  rm -f "$CTMPL"

  # 구버전 MADISON notify 체이닝을 제거하고, 설치 전에 보존했던 사용자 notify를 복원한다.
  # bare notify를 TOML 끝에 붙여 다른 테이블 안으로 들어갔던 과거 설치 오류도 함께 정리한다.
  if [ -f "$CODEX_DIR/config.toml" ]; then
    python3 - "$CODEX_DIR/config.toml" "$MAD_DIR" <<'PY'
import json, re, sys, time, tomllib
from pathlib import Path

cfg_path, mad_dir = Path(sys.argv[1]), Path(sys.argv[2])
original_text = cfg_path.read_text()
lines = original_text.splitlines(keepends=True)
# 래퍼 경로는 다른 프로그램(Computer Use 등)이 --previous-notify 인자로 JSON 이스케이프(\/)해
# 품고 있을 수 있어 전체 경로 대신 파일명으로 매칭한다 — 파일명은 MADISON 고유라 오탐 없음.
kept = [line for line in lines if not (re.match(r"^\s*notify\s*=", line) and "codex-notify-wrapper.sh" in line)]
text = "".join(kept)

orig_file = mad_dir / "codex-orig-notify.json"
saved = []
if orig_file.exists():
    try:
        value = json.loads(orig_file.read_text())
        if isinstance(value, list) and all(isinstance(x, str) for x in value):
            saved = value
    except (json.JSONDecodeError, OSError):
        pass

parsed = tomllib.loads(text)
if saved and not parsed.get("notify"):
    notify_line = "notify = " + json.dumps(saved, ensure_ascii=False) + "\n"
    current = text.splitlines(keepends=True)
    insert_at = next((i for i, line in enumerate(current) if line.lstrip().startswith("[")), len(current))
    current.insert(insert_at, notify_line)
    text = "".join(current)

# 쓰기 전에 최종 TOML을 다시 검증한다.
tomllib.loads(text)
if text != original_text:
    backup = cfg_path.with_name(f"config.toml.bak-madison-{time.strftime('%Y%m%d%H%M%S')}")
    backup.write_text(original_text)
    cfg_path.write_text(text)
    print("[MADISON] 기존 Codex notify 체이닝 제거 및 사용자 notify 복원 (config 백업 생성)")
PY
  fi

  # 60초 history watcher는 lifecycle hooks와 중복되므로 정확한 기존 MADISON 작업만 제거한다.
  if [ "$(uname)" = "Darwin" ]; then
    launchctl bootout "gui/$(id -u)/dev.madison.codexwatch" 2>/dev/null || true
    rm -f "$HOME/Library/LaunchAgents/dev.madison.codexwatch.plist"
  fi
  rm -f "$MAD_DIR/bin/madison-codex-watch" "$MAD_DIR/codex-notify-wrapper.sh"

  if command -v codex >/dev/null 2>&1; then
    if codex features list 2>/dev/null | awk '$1 == "hooks" && $3 == "true" { found=1 } END { exit !found }'; then
      note "Codex hooks 기능 확인됨"
    else
      note "경고: 이 Codex 버전에서 hooks 활성화를 확인하지 못함 — Codex 업데이트 필요"
    fi
  fi
  note "Codex에서 /hooks를 열어 새 MADISON command hooks를 검토·신뢰해야 합니다"
fi

# ── 5a) Antigravity CLI named hooks (macOS/Linux) ──
if [ "$WITH_ANTIGRAVITY" = "1" ] && { command -v agy >/dev/null 2>&1 || [ -x "$HOME/.local/bin/agy" ] ||
    { [ -f "$HOME/.gemini/config/hooks.json" ] && grep -q '"madison"' "$HOME/.gemini/config/hooks.json"; }; }; then
  AGY_CONFIG="$HOME/.gemini/config"
  mkdir -p "$AGY_CONFIG/skills/handoff" "$AGY_CONFIG/skills/pickup"
  ATMPL="$(mktemp)"; fetch antigravity-hooks.template.json "$ATMPL"
  python3 - "$AGY_CONFIG/hooks.json" "$ATMPL" <<'PY'
import json, sys, time
from pathlib import Path

path, template = map(Path, sys.argv[1:])
doc = json.loads(path.read_text()) if path.exists() else {}
if not isinstance(doc, dict):
    raise ValueError("Antigravity hooks.json은 JSON 객체여야 합니다")
wanted = json.loads(template.read_text())["madison"]
if isinstance(doc.get("madison"), dict) and doc["madison"].get("enabled") is False:
    wanted["enabled"] = False  # 사용자가 끈 리포터를 재설치로 다시 켜지 않는다
if doc.get("madison") != wanted:
    if path.exists():
        path.with_name("hooks.json.bak-madison-" + time.strftime("%Y%m%d%H%M%S")).write_text(path.read_text())
    doc["madison"] = wanted
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    print("[MADISON] Antigravity CLI 훅 설치됨 (기존 named hooks 보존)")
else:
    print("[MADISON] Antigravity CLI 훅 이미 최신 — 변경 없음")
PY
  rm -f "$ATMPL"
  cp "$SKILLS_DIR/handoff/SKILL.md" "$AGY_CONFIG/skills/handoff/SKILL.md"
  cp "$SKILLS_DIR/pickup/SKILL.md" "$AGY_CONFIG/skills/pickup/SKILL.md"
  note "Antigravity CLI에도 /handoff·/pickup 스킬 설치"
fi

# ── 5b) hermes 리포터 플러그인 갱신 (이미 설치된 기기만) ──
# 최초 설치는 수동(env·토큰 기입, config 활성화 필요)이라 건드리지 않는다.
# 코드 파일 3개만 교체하고 env·state.json·spool.jsonl(토큰·런타임 상태)은 절대 만지지 않는다.
# 어떤 단계가 실패해도 설치 전체를 중단하지 않는다.
HERMES_PLUGIN="$HOME/.hermes/plugins/madison"
if [ -f "$HERMES_PLUGIN/plugin.yaml" ]; then
  # 이전 실행이 남긴 임시 파일·스테이징 폴더 정리
  rm -rf "$HERMES_PLUGIN"/.madison-download.* "$HERMES_PLUGIN"/.madison-stage.* 2>/dev/null || true
  # 전부 성공해야만 교체한다 (all-or-nothing) — 먼저 플러그인 디렉터리 안 스테이징 폴더에 받는다
  HERMES_UPDATED=0
  HERMES_STAGE=$(mktemp -d "$HERMES_PLUGIN/.madison-stage.XXXXXX" 2>/dev/null || true)
  if [ -n "$HERMES_STAGE" ] && [ -d "$HERMES_STAGE" ]; then
    HERMES_UPDATED=1
    for f in __init__.py madison_common.py plugin.yaml; do
      if ! fetch "hermes/$f" "$HERMES_STAGE/$f"; then
        HERMES_UPDATED=0
        break
      fi
    done
    if [ "$HERMES_UPDATED" = "1" ]; then
      chmod 644 "$HERMES_STAGE"/__init__.py "$HERMES_STAGE"/madison_common.py "$HERMES_STAGE"/plugin.yaml 2>/dev/null || HERMES_UPDATED=0
    fi
    if [ "$HERMES_UPDATED" = "1" ]; then
      for f in __init__.py madison_common.py plugin.yaml; do
        mv -f "$HERMES_STAGE/$f" "$HERMES_PLUGIN/$f" || HERMES_UPDATED=0
      done
    fi
    rm -rf "$HERMES_STAGE"
  fi
  if [ "$HERMES_UPDATED" != "1" ]; then
    note "경고: hermes 플러그인 갱신 실패 — 기존 파일 유지, 리로드 생략 (허브 연결·권한 확인 후 재실행)"
  else
    HERMES_VER=$(sed -n 's/^version:[[:space:]]*//p' "$HERMES_PLUGIN/plugin.yaml" 2>/dev/null | head -1 || true)
    HERMES_INFO=""
    if command -v hermes >/dev/null 2>&1; then
      HERMES_INFO=$(hermes plugins info madison </dev/null 2>/dev/null || true)
    fi
    if grep -q '^Status: enabled' <<<"$HERMES_INFO"; then
      # 비활성화 → 활성화가 실행 중 게이트웨이에 핫리로드된다 (curl | bash의 stdin을 먹지 않도록 </dev/null)
      if ! hermes plugins disable madison </dev/null >/dev/null 2>&1; then
        note "경고: hermes 플러그인 파일은 갱신했으나 리로드 실패 — 'hermes plugins disable madison && hermes plugins enable madison' 실행 필요"
      elif hermes plugins enable madison </dev/null >/dev/null 2>&1 || { sleep 1; hermes plugins enable madison </dev/null >/dev/null 2>&1; }; then
        note "hermes 리포터 플러그인 갱신·리로드 (v${HERMES_VER:-?})"
      else
        note "경고: hermes 플러그인이 현재 비활성화 상태입니다 (게이트웨이에 보고되지 않음) — 'hermes plugins enable madison' 을 실행하세요"
      fi
    else
      note "hermes 리포터 플러그인 파일 갱신 (v${HERMES_VER:-?}) — 리로드 없이 파일만 교체함 (hermes CLI 없음 또는 플러그인 비활성)"
    fi
  fi
fi

# ── 6) 검증 + 안내 ──
python3 "$MAD_DIR/worker.py" installed
if [ "$(uname)" = "Darwin" ]; then
  launchctl kickstart "gui/$(id -u)/dev.madison.flush" 2>/dev/null || true
else
  note "백그라운드 처리기를 cron/systemd로 실행해야 합니다: python3 $MAD_DIR/worker.py run"
fi
. "$ENV_FILE"
CURL_STATUS=0
CODE=$(curl -sS -m 5 -o /dev/null -w '%{http_code}' \
  -H "Authorization: Bearer $MADISON_TOKEN" "$MADISON_URL/api/collector/status" 2>/dev/null) || CURL_STATUS=$?
if [ "$CURL_STATUS" -eq 0 ] && [ "$CODE" = "200" ]; then
  note "허브 연결 확인 (GET /api/collector/status → 200)"
else
  note "경고: 허브 연결 확인 실패 (HTTP=${CODE:-000}, curl=$CURL_STATUS) — 네트워크/토큰 확인 필요"
fi
note "설치 완료. 유의사항:"
note "  · 로컬 사용량 일회성 대조는 백그라운드 처리기가 실행합니다. 결과는 GET /api/collector/results로 확인하세요"
note "  · 이미 열려 있는 Claude Code/Codex/Antigravity 세션은 재시작해야 새 훅이 적용됩니다"
if [ "$WITH_ANTIGRAVITY" = "1" ]; then
  note "  · Antigravity는 턴 완료와 CLI 프로세스 종료를 구분합니다. 별도 권한 승인 대기 신호는 제공되지 않습니다"
fi
note "  · Codex CLI에서 /hooks를 열어 MADISON 훅을 신뢰하세요"
case "$MADISON_URL" in
  https://*)
    note "보고 경로: 터널 경유 ($MADISON_URL)"
    note "  · 이 기기가 허브와 같은 내부망에 상주한다면 내부망 직결을 권장합니다 —"
    note "    --hub http://<허브IP>:16000 로 재실행하면 재등록 없이 주소만 바뀝니다"
    note "  · 대시보드: 허브의 대시보드 호스트 (Access/SSO 로그인)"
    ;;
  *)
    note "보고 경로: 내부망 직결 ($MADISON_URL)"
    note "  · 이 기기를 망 밖에서도 쓴다면(이동형 노트북 등) 허브에 터널을 구성한 뒤"
    note "    --hub https://<터널 API 호스트> 로 재실행하면 재등록 없이 주소만 바뀝니다"
    note "  · 대시보드: 허브 기기에서 http://127.0.0.1:16000 (다른 기기는 ssh -L 16000:127.0.0.1:16000 <허브>)"
    ;;
esac

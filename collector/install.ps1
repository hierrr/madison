# MADISON collector 설치 — Windows 베타 (IMPLEMENTATION.md §8.5) ※ 실기(Windows 10 21H1·PowerShell 5.1·Python 3.14)에서 검증 중 — 베타
# Windows PowerShell 5.1 호환 (PowerShell 7도 동작). 이 파일은 UTF-8 BOM으로 저장돼 있어야 한다 —
# 5.1은 BOM 없는 파일을 시스템 ANSI(한국어 윈도우는 CP949)로 읽어 한글 문자열이 깨진다.
# 사용: powershell에서
#   irm https://<허브 API 호스트>/install.ps1 -OutFile install.ps1
#   $env:MADISON_ENROLL_SECRET = "<등록암호>"      # 셸 히스토리에 암호를 남기지 않으려면 -Secret 대신 이 방식
#   .\install.ps1 -Name office-pc -Hub https://<허브 API 호스트>
# -Hub는 첫 설치에 필수 — 기본은 내부망 직결, 터널 호스트(https://…)는 허브와 다른 망에서
# 보고하는 기기에만. 에이전트가 설치 중이고 어느 쪽인지 애매하면 사용자에게 확인할 것.
# 실행 정책 때문에 막히면: powershell -ExecutionPolicy Bypass -File .\install.ps1 -Name … -Hub …
# WSL에서 Claude Code를 쓰는 경우 이 스크립트 대신 리눅스용 install.sh를 사용(정식 경로).
param(
    [string]$Name = "",
    [string]$Secret = $env:MADISON_ENROLL_SECRET,
    [string]$Hub = "",
    [switch]$NoCodex
)
$ErrorActionPreference = "Stop"
# PS 5.1은 환경에 따라 TLS 1.2가 꺼져 있어 https 터널 호스트 접속이 실패할 수 있다
try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch {}

# 변수명 주의: PowerShell 변수는 대소문자를 구분하지 않는다($Settings와 $settings는 같은 변수).
$Utf8NoBom = New-Object System.Text.UTF8Encoding $false
$Utf8Bom = New-Object System.Text.UTF8Encoding $true
$MadDir = Join-Path $env:USERPROFILE ".claude\madison"
$EnvFile = Join-Path $MadDir "env"
$SettingsPath = Join-Path $env:USERPROFILE ".claude\settings.json"
$SkillsDir = Join-Path $env:USERPROFILE ".claude\skills"

function Note([string]$msg) { Write-Host "[MADISON] $msg" }

# env는 BOM 없는 UTF-8이다. Get-Content 기본(ANSI/CP949)으로 읽으면 한글이 든 값(예: 사용자별 Python 경로)이 깨진다.
function Read-EnvLines { return @([System.IO.File]::ReadAllLines($EnvFile, $Utf8NoBom)) }

# ── JSON 헬퍼 ──────────────────────────────────────────────
# 5.1의 ConvertFrom-Json은 -AsHashtable이 없고 PSCustomObject를 돌려줘 병합·재직렬화가 불편하다.
# 5.1은 JavaScriptSerializer로 읽어 순서 있는 사전·배열로 풀어 쓴다 (사용자의 기존 설정 순서·값 보존).
function ConvertTo-Plain($value) {
    if ($value -is [System.Collections.IDictionary]) {
        $d = [ordered]@{}
        foreach ($k in $value.Keys) { $d["$k"] = ConvertTo-Plain $value[$k] }
        return $d
    }
    if (($value -is [System.Collections.IEnumerable]) -and ($value -isnot [string])) {
        $list = @()
        foreach ($x in $value) { $list += ,(ConvertTo-Plain $x) }
        return ,$list
    }
    return $value
}

function Read-JsonDoc([string]$path) {
    if (-not (Test-Path -LiteralPath $path)) { return [ordered]@{} }
    $text = [System.IO.File]::ReadAllText($path, $Utf8NoBom)   # BOM이 있으면 감지해서 벗긴다
    if (-not $text.Trim()) { return [ordered]@{} }
    try {
        if ($PSVersionTable.PSVersion.Major -ge 7) {
            $raw = $text | ConvertFrom-Json -AsHashtable
        } else {
            Add-Type -AssemblyName System.Web.Extensions
            $serializer = New-Object System.Web.Script.Serialization.JavaScriptSerializer
            $serializer.MaxJsonLength = [int]::MaxValue
            $serializer.RecursionLimit = 256
            $raw = $serializer.DeserializeObject($text)
        }
    } catch {
        throw "$path 를 JSON으로 읽지 못했습니다 — 파일은 수정하지 않았습니다 ($($_.Exception.Message))"
    }
    $doc = ConvertTo-Plain $raw
    if ($doc -isnot [System.Collections.IDictionary]) { throw "$path 의 최상위가 JSON 객체가 아닙니다 — 파일은 수정하지 않았습니다" }
    return $doc
}

function Write-JsonDoc([string]$path, $doc, [int]$depth) {
    # BOM 없는 UTF-8 + LF — 5.1의 Set-Content/Out-File 기본(ANSI·UTF-16)을 쓰면 한글이 깨지거나 BOM이 붙는다
    $json = ($doc | ConvertTo-Json -Depth $depth) + "`n"
    [System.IO.File]::WriteAllText($path, $json, $Utf8NoBom)
}

function Backup-File([string]$path) {
    if (Test-Path -LiteralPath $path) { Copy-Item -LiteralPath $path "$path.bak-madison-$(Get-Date -Format yyyyMMddHHmmss)" }
}

# 훅 병합 — 같은 command가 이미 있으면 값만 제자리 갱신하고, 없으면 그룹을 추가한다 (다른 도구의 훅은 건드리지 않음)
function Find-HookHandler($groups, [string]$cmd) {
    foreach ($g in @($groups)) {
        if (($g -isnot [System.Collections.IDictionary]) -or (-not $g.Contains("hooks"))) { continue }
        foreach ($h in @($g["hooks"])) {
            if (($h -is [System.Collections.IDictionary]) -and $h.Contains("command") -and ("$($h["command"])" -eq $cmd)) { return $h }
        }
    }
    return $null
}

function Merge-Hook($hooksNode, [string]$hookName, $wanted, [string]$legacyCmd, [string]$matcher) {
    if ((-not $hooksNode.Contains($hookName)) -or ($null -eq $hooksNode[$hookName])) { $hooksNode[$hookName] = @() }
    $groups = $hooksNode[$hookName]
    $found = Find-HookHandler $groups $wanted["command"]
    $changed = $false
    if (($null -eq $found) -and $legacyCmd) {
        # 경로 표기를 바꾸기 전 형식(역슬래시)으로 설치된 훅은 중복 추가하지 않고 command만 새 형식으로 바꾼다
        $found = Find-HookHandler $groups $legacyCmd
        if ($null -ne $found) { $found["command"] = $wanted["command"]; $changed = $true }
    }
    if ($null -eq $found) {
        $entry = [ordered]@{}
        if ($matcher) { $entry["matcher"] = $matcher }
        $entry["hooks"] = @($wanted)
        $hooksNode[$hookName] = @($groups) + ,$entry
        return $true
    }
    foreach ($k in @($wanted.Keys)) {
        if ((-not $found.Contains($k)) -or ("$($found[$k])" -ne "$($wanted[$k])")) { $found[$k] = $wanted[$k]; $changed = $true }
    }
    # async 필드는 Codex가 아직 미지원("skipping async hook" 경고와 함께 훅 자체가 스킵됨) — 구버전이 남긴 것은 제거
    if ($found.Contains("async")) { $found.Remove("async"); $changed = $true }
    return $changed
}

# 재설치/갱신: -Hub 미지정이면 이미 등록된 env의 MADISON_URL을 그대로 쓴다
$hubExplicit = [bool]$Hub
if (-not $Hub -and (Test-Path -LiteralPath $EnvFile)) {
    $savedUrl = Read-EnvLines | Where-Object { $_ -match '^MADISON_URL=(.+)$' } |
        ForEach-Object { $Matches[1].Trim().Trim('"') } | Select-Object -First 1
    if ($savedUrl) { $Hub = $savedUrl }
}
# 기본값으로 터널을 조용히 잡지 않는다 — 첫 설치는 -Hub 명시가 필수
if (-not $Hub) {
    throw ("-Hub <허브 주소>가 필요합니다 — 기본은 내부망 직결(-Hub http://<허브IP>:16000), " +
        "터널 호스트(https://…)는 망 밖에서 보고할 기기에만. 애매하면 사용자에게 확인하세요.")
}
$Hub = $Hub.TrimEnd("/")

New-Item -ItemType Directory -Force -Path $MadDir, (Join-Path $MadDir "throttle"), (Join-Path $MadDir "cache"), $SkillsDir | Out-Null  # cache: 계정 규칙의 로그인 요약 캐시

# 허브에서 파일을 받아 UTF-8로 저장한다. report.ps1은 BOM이 있어야 5.1이 한글을 바르게 읽고, 나머지는 BOM 없이 둔다.
# 실패하면 대상 파일을 건드리지 않는다.
function Save-HubFile([string]$rel, [string]$dest, [bool]$withBom) {
    $tmp = "$dest.madison-download"
    try {
        Invoke-WebRequest -Uri "$Hub/collector/$rel" -OutFile $tmp -UseBasicParsing -TimeoutSec 15
        $text = [System.IO.File]::ReadAllText($tmp, $Utf8NoBom)
        if (-not $text.Trim()) { throw "허브가 빈 파일을 돌려줬습니다: $rel" }
        $enc = if ($withBom) { $Utf8Bom } else { $Utf8NoBom }
        [System.IO.File]::WriteAllText($dest, $text, $enc)
    } finally {
        Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
    }
}

# 진짜 Python 3 찾기 — worker.py(토큰 집계·종료 큐·사용량 대조)가 필요로 한다. 윈도우에는 %LOCALAPPDATA%\Microsoft\WindowsApps\python.exe라는
# 스토어 연결용 가짜 실행 파일이 있어 이것을 진짜로 오인하면 안 된다 — 경로로 거르고, 실제로 실행해 버전까지 확인한다.
function Find-RealPython {
    $candidates = New-Object System.Collections.ArrayList
    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($launcher) {
        try {
            $exe = (& $launcher.Source -3 -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
            if ($exe) { [void]$candidates.Add("$exe".Trim()) }
        } catch {}
    }
    foreach ($name in @("python.exe", "python3.exe")) {
        foreach ($cmd in @(Get-Command $name -All -ErrorAction SilentlyContinue)) { [void]$candidates.Add($cmd.Source) }
    }
    foreach ($pattern in @("$env:ProgramFiles\Python3*\python.exe", "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe", "${env:ProgramFiles(x86)}\Python3*\python.exe")) {
        foreach ($f in @(Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue | Sort-Object FullName -Descending)) { [void]$candidates.Add($f.FullName) }
    }
    foreach ($c in $candidates) {
        if (-not $c -or -not (Test-Path -LiteralPath $c)) { continue }
        if ($c -match '\\Microsoft\\WindowsApps\\python[0-9.]*\.exe$') { continue }   # 스토어 연결용 가짜 (진짜 스토어 Python은 하위 폴더에 있어 통과)
        try {
            $ver = "$(& $c -c 'import sys; print(sys.version_info[0] * 100 + sys.version_info[1])' 2>$null)".Trim()
            if ($LASTEXITCODE -eq 0 -and [int]$ver -ge 308) { return $c }   # worker.py는 3.8 이상
        } catch {}
    }
    return ""
}

# env 파일의 KEY=VALUE 한 줄을 바꾸거나(없으면 추가) 지운다($value가 $null). LF·BOM 없는 UTF-8을 유지한다.
function Set-EnvValue([string]$key, $value) {
    $lines = @(Read-EnvLines | Where-Object { $_ -notmatch "^$key=" })
    if ($null -ne $value) { $lines += "$key=$value" }
    [System.IO.File]::WriteAllText($EnvFile, (($lines -join "`n") + "`n"), $Utf8NoBom)
}

# 1) 파일 배치
$reportPath = Join-Path $MadDir "report.ps1"
Save-HubFile "report.ps1" $reportPath $true
Note "report.ps1 배치 완료 (계정 규칙은 report.ps1에 포함 — 별도 파일 없음)"

# worker.py·account.py·version.json — install.sh와 같은 파일. account.py를 가장 먼저 받는다(worker.py가 옆에서 불러 쓰므로
# 못 받으면 아무것도 교체하기 전에 중단). Python이 없으면 이 파일들 없이도 이벤트 보고는 동작한다(토큰 집계·대조만 꺼짐).
$pythonExe = Find-RealPython
if ($pythonExe) {
    foreach ($f in @("account.py", "antigravity.py", "worker.py", "version.json")) {
        Save-HubFile $f (Join-Path $MadDir $f) $false
    }
    Note "Python 확인: $pythonExe — worker.py·account.py·version.json 배치 완료"
} else {
    Note "경고: Python 3(3.8 이상)을 찾지 못했습니다 — 토큰 집계·사용량 대조가 비활성입니다 (이벤트 보고는 정상). python.org에서 설치(모든 사용자·PATH 추가) 후 이 스크립트를 다시 실행하세요. 스토어 연결용 python.exe는 쓸 수 없습니다"
}

# /handoff·/pickup 스킬 — install.sh와 같은 내용. Claude Code는 %USERPROFILE%\.claude\skills\, Codex는 아래 4)에서 복사.
foreach ($skill in @("handoff", "pickup")) {
    $skillDir = Join-Path $SkillsDir $skill
    New-Item -ItemType Directory -Force -Path $skillDir | Out-Null
    Save-HubFile "skills/$skill/SKILL.md" (Join-Path $skillDir "SKILL.md") $false
}
Note "/handoff·/pickup 스킬 설치 ($SkillsDir)"

# 2) 등록 (env에 토큰 있으면 생략 — 멱등)
# env는 LF·BOM 없는 UTF-8로 쓴다 — Git Bash에서 `source`하는 스킬이 있어 CRLF·BOM이 있으면 값이 깨진다.
$enrolled = (Test-Path -LiteralPath $EnvFile) -and ((Read-EnvLines | Where-Object { $_ -match "^MADISON_TOKEN=.+" }) -ne $null)
if (-not $enrolled) {
    if (-not $Name -or -not $Secret) { throw "-Name 과 -Secret(또는 환경변수 MADISON_ENROLL_SECRET)이 필요합니다" }
    $enrollBody = [System.Text.Encoding]::UTF8.GetBytes((@{ name = $Name; secret = $Secret } | ConvertTo-Json -Compress))
    try {
        $resp = Invoke-RestMethod -Uri "$Hub/api/enroll" -Method Post -ContentType "application/json; charset=utf-8" `
            -Body $enrollBody -TimeoutSec 15
    } catch {
        throw "등록 실패 — 허브 응답 없음 또는 거절 (같은 이름이 이미 등록돼 있으면 409): $($_.Exception.Message)"
    }
    if (-not $resp.token) { throw "등록 실패: 허브 응답에 토큰이 없습니다" }
    $envText = (@(
        "MADISON_URL=$Hub"
        "MADISON_TOKEN=$($resp.token)"
        "MADISON_DEVICE=$Name"
        "MADISON_DEBUG=0"
    ) -join "`n") + "`n"
    [System.IO.File]::WriteAllText($EnvFile, $envText, $Utf8NoBom)
    Note "기기 '$Name' 등록 완료 (토큰은 $EnvFile)"
} else {
    # -Hub를 명시하고 재실행하면 재등록 없이 보고 주소만 전환한다 (내부망↔터널)
    $savedUrl = Read-EnvLines | Where-Object { $_ -match '^MADISON_URL=(.+)$' } |
        ForEach-Object { $Matches[1].Trim().Trim('"') } | Select-Object -First 1
    if ($hubExplicit -and $savedUrl -and $savedUrl -ne $Hub) {
        $lines = Read-EnvLines | ForEach-Object {
            if ($_ -match '^MADISON_URL=') { "MADISON_URL=$Hub" } else { $_ }
        }
        [System.IO.File]::WriteAllText($EnvFile, (($lines -join "`n") + "`n"), $Utf8NoBom)
        Note "보고 주소 변경: $savedUrl → $Hub (토큰 유지)"
    }
    Note "이미 등록된 기기 — enroll 생략"
}

# 훅·플러셔가 쓸 Python 경로를 env에 기록한다. 슬래시+따옴표 — 스킬이 Git Bash로 `source`해도 공백 있는 경로가 안전하다.
if ($pythonExe) { Set-EnvValue "MADISON_PYTHON" ('"' + $pythonExe.Replace("\", "/") + '"') }
else { Set-EnvValue "MADISON_PYTHON" $null }

# 3) 전역 훅 병합
# 훅 명령의 경로는 슬래시(/)로 쓴다 — Claude Code가 훅을 Git Bash로 실행하든 cmd·PowerShell로 실행하든,
# 사용자 이름에 한글·공백이 있어도(따옴표로 감쌈) 역슬래시 이스케이프 문제가 없다. 기기별 절대경로라 달라도 무방.
$reportCmdPath = $reportPath.Replace("\", "/")
function New-HookCommand([string]$path, [string]$ev, [string]$agent) {
    $cmd = "powershell -NoProfile -ExecutionPolicy Bypass -File `"$path`" $ev"
    if ($agent) { $cmd += " $agent" }
    return $cmd
}
function New-Handler([string]$cmd, $timeout, [string]$statusMessage) {
    $handler = [ordered]@{ type = "command"; command = $cmd }
    if ($timeout) { $handler["timeout"] = $timeout }
    if ($statusMessage) { $handler["statusMessage"] = $statusMessage }
    return $handler
}

# Claude Code 훅 이벤트 → report.ps1 이벤트명 (hooks.template.json과 같은 목록)
$claudeEvents = [ordered]@{
    SessionStart = "session_start"; UserPromptSubmit = "prompt"; PreToolUse = "tool_start"
    PostToolUse = "heartbeat"; PermissionRequest = "permission_request"
    Stop = "turn_done"; SubagentStop = "subagent_stop"; SessionEnd = "session_end"
}
$settingsDoc = Read-JsonDoc $SettingsPath
if ((-not $settingsDoc.Contains("hooks")) -or ($null -eq $settingsDoc["hooks"])) { $settingsDoc["hooks"] = [ordered]@{} }
if ($settingsDoc["hooks"] -isnot [System.Collections.IDictionary]) { throw "$SettingsPath 의 hooks가 객체가 아닙니다 — 파일은 수정하지 않았습니다" }
$claudeHooks = $settingsDoc["hooks"]
$changed = $false
foreach ($hookName in $claudeEvents.Keys) {
    $ev = $claudeEvents[$hookName]
    $timeout = if ($hookName -eq "SessionEnd") { 10 } else { $null }   # install.sh와 동일
    $wanted = New-Handler (New-HookCommand $reportCmdPath $ev "") $timeout ""
    if (Merge-Hook $claudeHooks $hookName $wanted (New-HookCommand $reportPath $ev "") "") { $changed = $true }
}
# Notification은 matcher 필수 (idle_prompt만 — 오탐 방지)
$idleWanted = New-Handler (New-HookCommand $reportCmdPath "idle" "") $null ""
if (Merge-Hook $claudeHooks "Notification" $idleWanted (New-HookCommand $reportPath "idle" "") "idle_prompt") { $changed = $true }
if ($changed) {
    Backup-File $SettingsPath
    Write-JsonDoc $SettingsPath $settingsDoc 12
    Note "전역 훅 설치됨 (기존 설정은 .bak-madison-* 백업)"
} else { Note "전역 훅 이미 최신" }

# 4) Codex lifecycle hooks — 기존 hooks.json과 병합
if (-not $NoCodex) {
    $codexDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE ".codex" }
    $codexHooksPath = Join-Path $codexDir "hooks.json"
    New-Item -ItemType Directory -Force -Path $codexDir | Out-Null

    # Codex에서도 /handoff·/pickup을 쓸 수 있게 같은 스킬을 설치한다 (install.sh와 동일)
    foreach ($skill in @("handoff", "pickup")) {
        $dir = Join-Path $codexDir "skills\$skill"
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        Copy-Item -LiteralPath (Join-Path $SkillsDir "$skill\SKILL.md") -Destination (Join-Path $dir "SKILL.md") -Force
    }
    Note "Codex에도 /handoff·/pickup 스킬 설치"

    # Codex에는 Claude의 Notification/idle_prompt·SubagentStop 훅이 없으므로(codex-hooks.template.json) MADISON은 추가하지 않는다.
    $codexEvents = [ordered]@{
        SessionStart = "session_start"; UserPromptSubmit = "prompt"; PreToolUse = "tool_start"
        PostToolUse = "heartbeat"; PermissionRequest = "permission_request"
        Stop = "turn_done"; SessionEnd = "session_end"
    }
    $codexDoc = Read-JsonDoc $codexHooksPath
    if ((-not $codexDoc.Contains("hooks")) -or ($null -eq $codexDoc["hooks"])) { $codexDoc["hooks"] = [ordered]@{} }
    if ($codexDoc["hooks"] -isnot [System.Collections.IDictionary]) { throw "$codexHooksPath 의 hooks가 객체가 아닙니다 — 파일은 수정하지 않았습니다" }
    $codexChanged = $false
    foreach ($hookName in $codexEvents.Keys) {
        $ev = $codexEvents[$hookName]
        # 윈도우는 훅마다 powershell.exe 기동(저사양 실측 약 0.85초)이 붙고, SessionStart는 이벤트 전송과
        # 인계 조회로 허브(터널) 요청이 두 번이라(각 약 1초) 3초 제한을 넘긴다(실기 실측).
        # Stop은 토큰 계산(worker.py, 약 0.7초)까지 더해 단독 약 2.7초이고, 다른 훅·세션 처리와 겹치면 5초를
        # 넘겨 이벤트가 끊길 수 있다(실기 실측, 간헐) — SessionStart·Stop은 10초.
        # UserPromptSubmit도 한동안 쉰 뒤 첫 실행에서는 powershell 기동이 느려 5초를 넘겨 실패한다(실기 실측, 간헐) — 10초.
        # SessionEnd는 Codex 상한이 3초라 그대로.
        $hookTimeout = if ($hookName -in @("SessionStart", "Stop", "UserPromptSubmit")) { 10 } elseif ($hookName -eq "SessionEnd") { 3 } else { 5 }
        $status = if ($hookName -eq "SessionStart") { "Reporting session start to MADISON" } else { "" }
        $wanted = New-Handler (New-HookCommand $reportCmdPath $ev "codex-cli") $hookTimeout $status
        if (Merge-Hook $codexDoc["hooks"] $hookName $wanted (New-HookCommand $reportPath $ev "codex-cli") "") { $codexChanged = $true }
    }
    if ($codexChanged) {
        Backup-File $codexHooksPath
        Write-JsonDoc $codexHooksPath $codexDoc 12
        Note "Codex lifecycle hooks 설치됨 — Codex에서 /hooks 신뢰 필요"
    } else { Note "Codex lifecycle hooks 이미 최신" }
}

# 5) 스풀 플러셔 — Task Scheduler 5분 주기 (이름 있는 태스크: \MADISON\madison-flush)
# 로그온한 사용자 권한으로 실행(관리자 불필요). 노트북이면 배터리 상태에서도 돌도록 설정한다.
# powershell.exe -WindowStyle Hidden은 콘솔 창이 잠깐 떴다가 숨는다(5분마다 깜빡임 — 실기 실측). wscript로
# 숨김 상태(창 스타일 0)에서 시작해 창이 아예 뜨지 않게 한다. 토스트 알림이 필요해 로그온 세션에서 돌아야 하므로
# "로그온 여부와 관계없이 실행"(세션 0)은 쓰지 않는다. VBS는 ANSI로 읽히므로 내용은 ASCII만 쓰고,
# 한글이 들어갈 수 있는 사용자 경로는 실행 시점에 %USERPROFILE%로 푼다.
$flushVbs = Join-Path $MadDir "flush-hidden.vbs"
$vbsBody = @(
    "' MADISON spool flusher launcher: starts PowerShell hidden from the start (no console flash).",
    "Set sh = CreateObject(""WScript.Shell"")",
    "p = sh.ExpandEnvironmentStrings(""%USERPROFILE%"") & ""\.claude\madison\report.ps1""",
    "sh.Run ""powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """""" & p & """""" __flush"", 0, True"
) -join "`r`n"
[System.IO.File]::WriteAllText($flushVbs, $vbsBody + "`r`n", (New-Object System.Text.ASCIIEncoding))
$flushArgs = "//B //Nologo `"$flushVbs`""
$taskOk = $false
try {
    $action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument $flushArgs
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
        -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
    $taskSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    Register-ScheduledTask -TaskName "madison-flush" -TaskPath "\MADISON\" -Action $action -Trigger $trigger `
        -Settings $taskSettings -Description "MADISON 스풀 플러셔·핸드오프 알림 (5분 주기)" -Force | Out-Null
    $taskOk = $true
} catch {
    Note "경고: 작업 스케줄러 등록(Register-ScheduledTask) 실패 — schtasks로 재시도합니다: $($_.Exception.Message)"
}
if (-not $taskOk) {
    # 5.1은 인자 속 따옴표를 \" 로 직접 이스케이프해야 schtasks가 /TR을 한 덩어리로 받는다
    $tr = "wscript.exe //B //Nologo \`"$flushVbs\`""
    # EAP=Stop에서 네이티브 명령의 stderr를 2>&1로 받으면 5.1이 예외를 던지므로 이 호출만 Continue로 낮춘다
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { $out = (& schtasks /Create /F /SC MINUTE /MO 5 /TN "MADISON\madison-flush" /TR $tr 2>&1 | Out-String).Trim() }
    finally { $ErrorActionPreference = $prevEap }
    if ($LASTEXITCODE -eq 0) { $taskOk = $true } else { Note "경고: schtasks 등록도 실패 — $out" }
}
if ($taskOk) { Note "스풀 플러셔 등록 (Task Scheduler, 5분 주기)" }
else { Note "경고: 스풀 플러셔 미등록 — 허브가 끊긴 동안 쌓인 이벤트는 다음 훅 발화 때 함께 전송되고, 핸드오프 토스트 알림은 오지 않습니다" }

# 워커 설치 보고 — install.sh의 `worker.py installed`와 같다. 작업 파일만 만들고, 실제 보고·사용량 대조 예약은 플러셔의
# `worker.py run`이 맥과 같은 값(version.json)으로 한다. 곧바로 한 번 돌리도록 태스크를 즉시 실행시킨다.
if ($pythonExe) {
    try {
        $env:PYTHONUTF8 = "1"
        & $pythonExe -X utf8 (Join-Path $MadDir "worker.py") installed --mad-dir $MadDir
        if ($LASTEXITCODE -ne 0) { throw "worker.py installed 종료 코드 $LASTEXITCODE" }
        Note "worker 설치 보고·사용량 대조 작업 예약 (플러셔가 5분 안에 처리)"
        if ($taskOk) { try { Start-ScheduledTask -TaskPath "\MADISON\" -TaskName "madison-flush" } catch {} }
    } catch { Note "경고: worker.py installed 실패 — $($_.Exception.Message)" }
}

# 6) 허브 연결 확인 (install.sh와 동일: GET /api/collector/status → 200)
try {
    $cfgLines = Read-EnvLines
    $tok = ($cfgLines | Where-Object { $_ -match '^MADISON_TOKEN=(.+)$' } | ForEach-Object { $Matches[1].Trim().Trim('"') } | Select-Object -First 1)
    $url = ($cfgLines | Where-Object { $_ -match '^MADISON_URL=(.+)$' } | ForEach-Object { $Matches[1].Trim().Trim('"') } | Select-Object -First 1)
    Invoke-RestMethod -Uri "$url/api/collector/status" -Headers @{ Authorization = "Bearer $tok" } -TimeoutSec 5 | Out-Null
    Note "허브 연결 확인 (GET /api/collector/status → 200)"
    # Python이 있으면 worker.py가 맥과 같은 값으로 설치 버전을 보고한다(위). 없을 때만 — 기기 탭에 "기존 수집기"로 잘못
    # 표시되지 않도록 — 설치기가 대신 보고하고, 토큰 대조(worker)가 없는 윈도우 수집기임을 버전 문자열에 남긴다.
    if (-not $pythonExe) { try {
        $rel = Invoke-RestMethod -Uri "$url/collector/version.json" -TimeoutSec 5
        $ver = "$($rel.version) Windows"
        $statusBody = [System.Text.Encoding]::UTF8.GetBytes((@{ action = "installed"; version = $ver } | ConvertTo-Json -Compress))
        Invoke-RestMethod -Uri "$url/api/collector/status" -Method Post -Headers @{ Authorization = "Bearer $tok" } `
            -ContentType "application/json; charset=utf-8" -Body $statusBody -TimeoutSec 5 | Out-Null
        Note "수집기 버전 보고 ($ver)"
    } catch {
        Note "경고: 수집기 버전 보고 실패 — 기기 탭에 '기존 수집기'로 보일 수 있음 ($($_.Exception.Message))"
    } }
} catch {
    Note "경고: 허브 연결 확인 실패 — 네트워크/토큰 확인 필요 ($($_.Exception.Message))"
}

Note "설치 완료 — 열려 있는 Claude Code/Codex 세션은 재시작해야 훅이 적용됩니다"
Note "Antigravity CLI 수집은 현재 macOS/Linux에서 지원합니다. Windows에서는 WSL의 install.sh를 사용하세요"
if (-not $NoCodex) { Note "Codex에서 /hooks를 열어 MADISON 훅을 검토·신뢰하세요" }
if ($Hub -like "https://*") {
    Note "보고 경로: 터널 경유 ($Hub) — 허브와 같은 내부망 상주 기기라면 -Hub http://<허브IP>:16000 로 재실행해 내부망 직결 권장 (재등록 없음)"
    Note "대시보드: 허브의 대시보드 호스트 (Access/SSO 로그인)"
} else {
    Note "보고 경로: 내부망 직결 ($Hub) — 망 밖에서도 쓰는 기기라면 터널 구성 후 -Hub https://<터널 API 호스트> 로 재실행 (재등록 없음)"
    Note "대시보드: 허브 기기에서 http://127.0.0.1:16000"
}

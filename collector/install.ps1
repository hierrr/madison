# MADISON collector 설치 — Windows 베타 (IMPLEMENTATION.md §8.5) ※ 실기기 미검증
# 사용: powershell에서
#   irm http://<허브IP>:16000/install.ps1 -OutFile install.ps1
#   .\install.ps1 -Name office-pc -Secret <등록암호> -Hub http://<허브IP>:16000
# -Hub는 첫 설치에 필수 — 기본은 내부망 직결, 터널 호스트(https://…)는 허브와 다른 망에서
# 보고하는 기기에만. 에이전트가 설치 중이고 어느 쪽인지 애매하면 사용자에게 확인할 것.
# WSL에서 Claude Code를 쓰는 경우 이 스크립트 대신 리눅스용 install.sh를 사용(정식 경로).
param(
    [string]$Name = "",
    [string]$Secret = $env:MADISON_ENROLL_SECRET,
    [string]$Hub = "",
    [switch]$NoCodex
)
$ErrorActionPreference = "Stop"
$MadDir = Join-Path $env:USERPROFILE ".claude\madison"
$EnvFile = Join-Path $MadDir "env"
$Settings = Join-Path $env:USERPROFILE ".claude\settings.json"

# 재설치/갱신: -Hub 미지정이면 이미 등록된 env의 MADISON_URL을 그대로 쓴다
$hubExplicit = [bool]$Hub
if (-not $Hub -and (Test-Path $EnvFile)) {
    $savedUrl = Get-Content $EnvFile | Where-Object { $_ -match '^MADISON_URL=(.+)$' } |
        ForEach-Object { $Matches[1].Trim('"') } | Select-Object -First 1
    if ($savedUrl) { $Hub = $savedUrl }
}
# 기본값으로 터널을 조용히 잡지 않는다 — 첫 설치는 -Hub 명시가 필수
if (-not $Hub) {
    throw ("-Hub <허브 주소>가 필요합니다 — 기본은 내부망 직결(-Hub http://<허브IP>:16000), " +
        "터널 호스트(https://…)는 망 밖에서 보고할 기기에만. 애매하면 사용자에게 확인하세요.")
}

New-Item -ItemType Directory -Force -Path $MadDir, (Join-Path $MadDir "throttle"), (Join-Path $MadDir "cache") | Out-Null  # cache: 계정 규칙의 로그인 요약 캐시

# 1) 파일 배치
Invoke-WebRequest -Uri "$Hub/collector/report.ps1" -OutFile (Join-Path $MadDir "report.ps1") -TimeoutSec 15
Write-Host "[MADISON] report.ps1 배치 완료 (계정 규칙은 report.ps1에 포함 — 별도 파일 없음)"

# 2) 등록 (env에 토큰 있으면 생략 — 멱등)
$enrolled = (Test-Path $EnvFile) -and ((Get-Content $EnvFile -Raw) -match "MADISON_TOKEN=.+")
if (-not $enrolled) {
    if (-not $Name -or -not $Secret) { throw "-Name 과 -Secret 이 필요합니다" }
    $resp = Invoke-RestMethod -Uri "$Hub/api/enroll" -Method Post -ContentType "application/json" `
        -Body (@{ name = $Name; secret = $Secret } | ConvertTo-Json) -TimeoutSec 15
    @(
        "MADISON_URL=$Hub"
        "MADISON_TOKEN=$($resp.token)"
        "MADISON_DEVICE=$Name"
        "MADISON_DEBUG=0"
    ) | Set-Content $EnvFile
    Write-Host "[MADISON] 기기 '$Name' 등록 완료"
} else {
    # -Hub를 명시하고 재실행하면 재등록 없이 보고 주소만 전환한다 (내부망↔터널)
    $savedUrl = Get-Content $EnvFile | Where-Object { $_ -match '^MADISON_URL=(.+)$' } |
        ForEach-Object { $Matches[1].Trim('"') } | Select-Object -First 1
    if ($hubExplicit -and $savedUrl -and $savedUrl -ne $Hub) {
        (Get-Content $EnvFile) | ForEach-Object {
            if ($_ -match '^MADISON_URL=') { "MADISON_URL=$Hub" } else { $_ }
        } | Set-Content $EnvFile
        Write-Host "[MADISON] 보고 주소 변경: $savedUrl → $Hub (토큰 유지)"
    }
    Write-Host "[MADISON] 이미 등록된 기기 — enroll 생략"
}

# 3) 전역 훅 병합 (Windows는 절대경로 명령 — 기기별로 달라도 무방)
$reportPath = Join-Path $MadDir "report.ps1"
$cmdFor = { param($ev) "powershell -NoProfile -ExecutionPolicy Bypass -File `"$reportPath`" $ev" }
$events = @{
    SessionStart = "session_start"; UserPromptSubmit = "prompt"; PreToolUse = "tool_start"
    PostToolUse = "heartbeat"; PermissionRequest = "permission_request"
    Stop = "turn_done"; SessionEnd = "session_end"
}
$settings = if (Test-Path $Settings) { Get-Content $Settings -Raw | ConvertFrom-Json -AsHashtable } else { @{} }
if (-not $settings.hooks) { $settings.hooks = @{} }
$changed = $false
foreach ($hookName in $events.Keys) {
    $cmd = & $cmdFor $events[$hookName]
    $entry = @{ hooks = @(@{ type = "command"; command = $cmd }) }
    if (-not $settings.hooks[$hookName]) { $settings.hooks[$hookName] = @() }
    $present = $settings.hooks[$hookName] | Where-Object { $_.hooks.command -contains $cmd }
    if (-not $present) { $settings.hooks[$hookName] += $entry; $changed = $true }
}
# Notification은 matcher 필수 (idle_prompt만 — 오탐 방지)
$idleCmd = & $cmdFor "idle"
if (-not ($settings.hooks.Notification | Where-Object { $_.hooks.command -contains $idleCmd })) {
    if (-not $settings.hooks.Notification) { $settings.hooks.Notification = @() }
    $settings.hooks.Notification += @{ matcher = "idle_prompt"; hooks = @(@{ type = "command"; command = $idleCmd }) }
    $changed = $true
}
if ($changed) {
    if (Test-Path $Settings) { Copy-Item $Settings "$Settings.bak-madison-$(Get-Date -Format yyyyMMddHHmmss)" }
    $settings | ConvertTo-Json -Depth 10 | Set-Content $Settings
    Write-Host "[MADISON] 전역 훅 설치됨 (백업 생성)"
} else { Write-Host "[MADISON] 전역 훅 이미 최신" }

# 4) Codex lifecycle hooks — 기존 hooks.json과 병합
if (-not $NoCodex) {
    $codexDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE ".codex" }
    $codexHooksPath = Join-Path $codexDir "hooks.json"
    New-Item -ItemType Directory -Force -Path $codexDir | Out-Null
    $codexDoc = if (Test-Path $codexHooksPath) { Get-Content $codexHooksPath -Raw | ConvertFrom-Json -AsHashtable } else { @{} }
    if (-not $codexDoc.hooks) { $codexDoc.hooks = @{} }
    $codexChanged = $false
    foreach ($hookName in $events.Keys) {
        $eventName = $events[$hookName]
        $cmd = "powershell -NoProfile -ExecutionPolicy Bypass -File `"$reportPath`" $eventName codex-cli"
        $hookTimeout = if ($hookName -in @("SessionStart", "SessionEnd")) { 3 } else { 5 }
        # async 필드는 Codex가 아직 미지원("skipping async hook" 경고와 함께 훅 자체가 스킵됨) — 동기 + 짧은 timeout만 쓴다.
        $handler = @{ type = "command"; command = $cmd; timeout = $hookTimeout }
        $entry = @{ hooks = @($handler) }
        if (-not $codexDoc.hooks[$hookName]) { $codexDoc.hooks[$hookName] = @() }
        $found = $null
        foreach ($group in @($codexDoc.hooks[$hookName])) {
            foreach ($h in @($group.hooks)) {
                if ("$($h.command)" -eq $cmd) { $found = $h; break }
            }
            if ($found) { break }
        }
        if (-not $found) { $codexDoc.hooks[$hookName] += $entry; $codexChanged = $true }
        elseif ("$($found.type)" -ne "command" -or $found.timeout -ne $hookTimeout -or [bool]$found.async) {
            # 같은 command가 이미 있으면 내용만 제자리 갱신 (구버전이 남긴 async 제거 포함) — install.sh와 동일
            $found.type = "command"; $found.timeout = $hookTimeout
            if ($found.Contains("async")) { $found.Remove("async") }
            $codexChanged = $true
        }
    }
    # Codex에는 Claude의 Notification/idle_prompt 훅이 없으므로 MADISON은 추가하지 않는다.
    if ($codexChanged) {
        if (Test-Path $codexHooksPath) { Copy-Item $codexHooksPath "$codexHooksPath.bak-madison-$(Get-Date -Format yyyyMMddHHmmss)" }
        $codexDoc | ConvertTo-Json -Depth 12 | Set-Content $codexHooksPath
        Write-Host "[MADISON] Codex lifecycle hooks 설치됨 — Codex에서 /hooks 신뢰 필요"
    } else { Write-Host "[MADISON] Codex lifecycle hooks 이미 최신" }
}

# 5) 스풀 플러셔 — Task Scheduler 5분 주기 (이름 있는 태스크: MADISON\madison-flush)
schtasks /Create /F /SC MINUTE /MO 5 /TN "MADISON\madison-flush" `
    /TR "powershell -NoProfile -ExecutionPolicy Bypass -File `"$reportPath`" __flush" | Out-Null
Write-Host "[MADISON] 스풀 플러셔 등록 (Task Scheduler, 5분 주기)"

Write-Host "[MADISON] 설치 완료 — 열려 있는 Claude Code/Codex 세션은 재시작해야 훅이 적용됩니다"
Write-Host "[MADISON] Antigravity CLI 수집은 현재 macOS/Linux에서 지원합니다. Windows에서는 WSL의 install.sh를 사용하세요"
if (-not $NoCodex) { Write-Host "[MADISON] Codex에서 /hooks를 열어 MADISON 훅을 검토·신뢰하세요" }
if ($Hub -like "https://*") {
    Write-Host "[MADISON] 보고 경로: 터널 경유 ($Hub) — 허브와 같은 내부망 상주 기기라면 -Hub http://<허브IP>:16000 로 재실행해 내부망 직결 권장 (재등록 없음)"
    Write-Host "[MADISON] 대시보드: 허브의 대시보드 호스트 (Access/SSO 로그인)"
} else {
    Write-Host "[MADISON] 보고 경로: 내부망 직결 ($Hub) — 망 밖에서도 쓰는 기기라면 터널 구성 후 -Hub https://<터널 API 호스트> 로 재실행 (재등록 없음)"
    Write-Host "[MADISON] 대시보드: 허브 기기에서 http://127.0.0.1:16000"
}

# MADISON Claude Code / Codex collector — Windows 베타 (IMPLEMENTATION.md §8.5) ※ 실기(Windows 10 21H1·PowerShell 5.1·Python 3.14)에서 검증 중 — 베타
# 원칙은 report.sh와 동일: 어떤 경우에도 세션을 방해하지 않는다(항상 exit 0).
# Windows PowerShell 5.1 호환. UTF-8 BOM으로 저장돼 있어야 한다(5.1은 BOM 없는 파일을 ANSI/CP949로 읽어 한글이 깨진다).
# 인코딩 원칙: stdin·stdout은 UTF-8 바이트로 직접 읽고 쓰고, 스풀·전송 JSON은 비ASCII를 \uXXXX로 이스케이프한 순수 ASCII로 둔다
# (5.1의 Add-Content/Get-Content 기본 인코딩이 ANSI라 한글·이모지가 깨지는 것을 원천 차단).
param([string]$EventName = "", [string]$AgentName = "claude-code")

$ErrorActionPreference = "SilentlyContinue"
# PS 5.1은 환경에 따라 TLS 1.2가 꺼져 있어 https 터널 호스트 전송이 실패할 수 있다
try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch {}
$Utf8NoBom = New-Object System.Text.UTF8Encoding $false
$MadDir = Join-Path $env:USERPROFILE ".claude\madison"
$EnvFile = Join-Path $MadDir "env"
$Spool = Join-Path $MadDir "spool.jsonl"
$ThrottleDir = Join-Path $MadDir "throttle"
$CacheDir = Join-Path $MadDir "cache"
$WorkerPy = Join-Path $MadDir "worker.py"
$SpoolMaxLines = 5000   # report.sh의 SPOOL_MAX_LINES와 같다

function Bye { exit 0 }
if (-not $EventName) { Bye }
if ($AgentName -notin @("claude-code", "codex-cli")) { Bye }
# 허브 요약 워커 등 내부 실행은 보고하지 않는다 (재귀 차단) — report.sh와 같은 위치·같은 조건
if ($env:MADISON_SUPPRESS -eq "1") { Bye }
if (-not (Test-Path $EnvFile)) { Bye }

# env 파싱 (KEY=VALUE)
# BOM 없는 UTF-8로 읽는다 — Get-Content 기본(ANSI/CP949)으로 읽으면 한글이 든 Python 경로(MADISON_PYTHON)가 깨져 worker가 조용히 꺼진다
$cfg = @{}
[System.IO.File]::ReadAllLines($EnvFile, $Utf8NoBom) | ForEach-Object {
    if ($_ -match '^\s*([A-Z_]+)\s*=\s*(.*)$') { $cfg[$Matches[1]] = $Matches[2].Trim('"') }
}
if (-not $cfg.MADISON_URL -or -not $cfg.MADISON_TOKEN) { Bye }
$Headers = @{ Authorization = "Bearer $($cfg.MADISON_TOKEN)" }
# 토큰 집계·종료 큐·사용량 대조는 맥과 같은 worker.py(Python 3)가 맡는다. 설치기가 찾은 진짜 Python 경로가 env의 MADISON_PYTHON에 있다.
# 없거나 가리키는 파일이 없으면 $PythonExe는 비고, 그 기능만 꺼진다(이벤트 보고는 그대로 — 스풀 경로).
$PythonExe = ""
if ($cfg.MADISON_PYTHON -and (Test-Path -LiteralPath $cfg.MADISON_PYTHON) -and (Test-Path -LiteralPath $WorkerPy)) { $PythonExe = $cfg.MADISON_PYTHON }
New-Item -ItemType Directory -Force -Path $ThrottleDir | Out-Null

$mutex = New-Object System.Threading.Mutex($false, "MADISON_SPOOL")

function Enter-SpoolLock([int]$ms) {
    # 스풀 잠금. 잠금을 쥔 채 강제 종료된 프로세스의 뮤텍스는 다음 대기자에게 AbandonedMutexException으로 넘어오는데, 이때 이미
    # 소유권은 넘어온 것이다 — 예외로 보고 건너뛰면 그 뒤 모든 훅이 잠금도 못 잡고 이벤트도 못 남기는 연쇄가 된다.
    try { return $mutex.WaitOne($ms) }
    catch [System.Threading.AbandonedMutexException] { return $true }
    catch { return $false }
}

function Exit-SpoolLock { try { $mutex.ReleaseMutex() } catch {} }

function Post-Body([string]$json, [int]$timeout) {
    try {
        Invoke-RestMethod -Uri "$($cfg.MADISON_URL)/api/events" -Method Post -Headers $Headers `
            -ContentType "application/json; charset=utf-8" `
            -Body ([System.Text.Encoding]::UTF8.GetBytes($json)) -TimeoutSec $timeout | Out-Null
        return $true
    } catch { return $false }
}

function Save-SpoolRemainder($rest) {
    # 남은 줄을 임시 파일에 쓴 뒤 원자적으로 교체한다 — Set-Content는 먼저 파일을 비우므로 그 사이에 프로세스가 끊기면
    # 아직 못 보낸 이벤트(특히 session_end)가 사라진다. 교체가 막히면(백신 등) 예전 방식으로 폴백.
    $tmp = "$Spool.tmp"
    try {
        [System.IO.File]::WriteAllLines($tmp, [string[]]@($rest), $Utf8NoBom)
        [System.IO.File]::Replace($tmp, $Spool, $null)
    } catch {
        Remove-Item -LiteralPath $tmp -Force
        @($rest) | Set-Content $Spool
    }
}

function Flush-Spool([int]$timeout = 5, [int]$budgetSec = 0) {
    # $budgetSec > 0이면 그 시간이 지난 뒤에는 다음 묶음을 보내지 않는다 (종료 훅의 짧은 즉시 전송용)
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    while ((Test-Path $Spool) -and (Get-Item $Spool).Length -gt 0) {
        if ($budgetSec -gt 0 -and $clock.Elapsed.TotalSeconds -ge $budgetSec) { return }
        $lines = Get-Content $Spool -TotalCount 100
        $arr = "[" + (($lines | Where-Object { $_ }) -join ",") + "]"
        if (-not (Post-Body $arr $timeout)) { return }
        $all = Get-Content $Spool
        if ($all.Count -le $lines.Count) { Clear-Content $Spool }
        else { Save-SpoolRemainder ($all | Select-Object -Skip $lines.Count) }
    }
}

function Append-SpoolLine([string]$line) {
    # 한 번의 쓰기로 덧붙이고, 다른 프로세스가 잠깐 잡고 있으면 짧게 재시도한다 (Add-Content는 실패해도 조용히 유실)
    $bytes = $Utf8NoBom.GetBytes($line + "`r`n")
    for ($i = 0; $i -lt 5; $i++) {
        try {
            $fs = New-Object System.IO.FileStream($Spool, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write, [System.IO.FileShare]"ReadWrite,Delete")
            try { $fs.Write($bytes, 0, $bytes.Length); $fs.Flush() } finally { $fs.Dispose() }
            return $true
        } catch { Start-Sleep -Milliseconds 40 }
    }
    return $false
}

function Get-HubJson([string]$url, [int]$timeout) {
    # Invoke-RestMethod는 5.1에서 charset 없는 application/json 응답을 ISO-8859-1로 풀어 한글이 깨진다 — 바이트를 UTF-8로 직접 해석한다.
    $r = Invoke-WebRequest -Uri $url -Headers $Headers -TimeoutSec $timeout -UseBasicParsing
    $text = $Utf8NoBom.GetString($r.RawContentStream.ToArray())
    if (-not $text.Trim()) { return $null }
    return ($text | ConvertFrom-Json)
}

function Notify-Handoffs {
    # 새 pending 핸드오프 → Windows 토스트 알림 (WinRT — 추가 모듈 불필요). 실패 무해.
    try {
        $stamp = Join-Path $MadDir "notified-handoffs"
        $rows = Get-HubJson "$($cfg.MADISON_URL)/api/handoffs?mine=1" 3
        if (-not $rows) { return }
        $seen = if (Test-Path $stamp) { @(Get-Content $stamp) } else { @() }
        foreach ($h in @($rows)) {
            if ("$($h.id)" -in $seen) { continue }
            try {
                [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
                $xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(
                    [Windows.UI.Notifications.ToastTemplateType]::ToastText02)
                $texts = $xml.GetElementsByTagName("text")
                $texts.Item(0).AppendChild($xml.CreateTextNode("MADISON 핸드오프 도착 — $($h.from_name) → $($h.repo)")) | Out-Null
                $texts.Item(1).AppendChild($xml.CreateTextNode("$($h.hf) $($h.summary) — /pickup으로 수령")) | Out-Null
                # 등록되지 않은 AppUserModelID("MADISON")로는 윈도우 10/11에서 토스트가 조용히 안 뜬다.
                # Windows PowerShell 자체의 AppID는 등록 없이 항상 유효하다. 실패해도 세션에는 영향 없음(바깥 catch).
                $toastAppId = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
                [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($toastAppId).Show(
                    [Windows.UI.Notifications.ToastNotification]::new($xml))
            } catch {}
            Add-Content $stamp "$($h.id)"
        }
    } catch {}
}

function Start-WorkerProcess([string[]]$workerArgs, [string]$inputText, $extraEnv) {
    # worker.py를 창 없이 띄우고 표준출력·오류를 비동기로 받는다. 호출자가 WaitForExit(제한시간)으로 기다린다.
    # 입력은 UTF-8 바이트로 직접 쓴다(콘솔 코드페이지·BOM 문제 없음). -X utf8로 Python 기본 인코딩을 cp949가 아니라 UTF-8로 고정.
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $PythonExe
    $quoted = foreach ($a in (@("-X", "utf8", $WorkerPy) + $workerArgs)) { '"' + ("$a".Replace('"', '\"')) + '"' }
    $psi.Arguments = $quoted -join " "
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = $Utf8NoBom   # python은 UTF-8로 쓴다(-X utf8) — 기본 디코딩(cp949)이면 flush.log의 한글이 깨진다
    $psi.StandardErrorEncoding = $Utf8NoBom
    $psi.EnvironmentVariables["PYTHONUTF8"] = "1"
    if ($extraEnv) { foreach ($k in $extraEnv.Keys) { $psi.EnvironmentVariables["$k"] = [string]$extraEnv[$k] } }
    $proc = [System.Diagnostics.Process]::Start($psi)
    $outTask = $proc.StandardOutput.ReadToEndAsync()
    $errTask = $proc.StandardError.ReadToEndAsync()
    try {
        if ($inputText) {
            $bytes = $Utf8NoBom.GetBytes($inputText)
            $proc.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
        }
    } finally { $proc.StandardInput.Close() }
    return @{ Proc = $proc; Out = $outTask; Err = $errTask }
}

function Add-FlushLog([string]$text) {
    # macOS launchd 플러셔의 flush.log에 해당 — 워커가 "작업 보류"를 낸 이유를 남긴다 (100KB 넘으면 비우고 새로 시작)
    try {
        $log = Join-Path $MadDir "flush.log"
        if ((Test-Path -LiteralPath $log) -and (Get-Item -LiteralPath $log).Length -gt 102400) { Remove-Item -LiteralPath $log -Force }
        [System.IO.File]::AppendAllText($log, "[$((Get-Date).ToString('s'))] $text`n", $Utf8NoBom)
    } catch {}
}

function Invoke-WorkerRun {
    # flush.sh와 같은 순서: 워커(종료 큐·설치 보고·사용량 대조)를 먼저 돌리고, 이어서 스풀 플러시. 워커 자신이 단일 실행 잠금을 쥔다.
    if (-not $PythonExe) { return }
    try {
        $w = Start-WorkerProcess @("run", "--mad-dir", $MadDir) "" $null
        if ($w.Proc.WaitForExit(480000)) {
            $msg = ("$($w.Out.Result)$($w.Err.Result)").Trim()
            if ($msg) { Add-FlushLog $msg }
        } else {
            try { $w.Proc.Kill() } catch {}
            Add-FlushLog "worker run이 8분을 넘겨 중단 — 다음 주기에 이어서 처리"
        }
    } catch { Add-FlushLog "worker run 실행 실패: $($_.Exception.Message)" }
}

function Remove-StaleSessionFiles {
    # 세션별 캐시(프런트엔드·계정·토큰 오프셋)와 스로틀 표시는 세션이 끝나도 남는다 — 14일 지난 것을 치운다
    try {
        $limit = (Get-Date).AddDays(-14)
        foreach ($pattern in @("frontend-*.txt", "account-*.txt", "tokens-*.json")) {
            Get-ChildItem -LiteralPath $CacheDir -Filter $pattern -File | Where-Object { $_.LastWriteTime -lt $limit } | Remove-Item -Force
        }
        Get-ChildItem -LiteralPath $ThrottleDir -File | Where-Object { $_.LastWriteTime -lt $limit } | Remove-Item -Force
    } catch {}
}

function Limit-Spool {
    # report.sh spool_cap — 상한(5,000줄)을 넘으면 오래된 것부터 버린다. 줄 수를 매번 세지 않도록 파일이 512KB를 넘을 때만 센다
    # (이벤트 한 줄은 최소 수백 바이트라 5,000줄이면 이 크기를 넘는다). 락을 쥔 상태에서 부른다.
    try {
        if ((Get-Item -LiteralPath $Spool).Length -lt 524288) { return }
        $all = [System.IO.File]::ReadAllLines($Spool)
        if ($all.Length -gt $SpoolMaxLines) { Save-SpoolRemainder ($all | Select-Object -Last $SpoolMaxLines) }
    } catch {}
}

function Write-Utf8Stdout([string]$text) {
    # SessionStart의 stdout은 Claude Code가 UTF-8로 읽는다. Write-Output은 콘솔 코드페이지(CP949 등)로 인코딩돼 한글이 깨진다.
    try {
        $bytes = $Utf8NoBom.GetBytes($text + "`n")
        $stdout = [Console]::OpenStandardOutput()
        $stdout.Write($bytes, 0, $bytes.Length)
        $stdout.Flush()
    } catch {}
}

function ConvertTo-AsciiJson([string]$json) {
    # 비ASCII를 \uXXXX로 바꿔 순수 ASCII JSON으로 만든다 (서로게이트 쌍은 두 개의 \uXXXX — JSON 규격 그대로)
    return [regex]::Replace($json, '[^\u0000-\u007F]', { param($m) '\u' + ([int][char]$m.Value).ToString("x4") })
}

if ($EventName -eq "__flush") {
    Invoke-WorkerRun
    Remove-StaleSessionFiles
    Notify-Handoffs
    if (Enter-SpoolLock 2000) { try { Flush-Spool } finally { Exit-SpoolLock } }
    Bye
}

# ── 계정 식별 — collector/account.py(허브·macOS 수집기와 공용 규칙)의 PowerShell 이식 ──
# 계정은 에이전트 env(CLAUDE_CONFIG_DIR·ANTHROPIC_*·CODEX_HOME)에서만 알 수 있어 훅 프로세스 안에서 구한다.
# 어떤 실패도 "" (계정 미상)이 되고, 미상이면 detail.account 키를 싣지 않는다. 인증 값(키·토큰)은 해시만 쓰고 보관하지 않는다.
$AccountMaxLen = 200
$CacheDir = Join-Path $MadDir "cache"

function Get-Sha256Hex([string]$text) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $bytes = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($text))
        return (($bytes | ForEach-Object { $_.ToString("x2") }) -join "")
    } finally { $sha.Dispose() }
}

function Get-Sha8([string]$text) { return (Get-Sha256Hex $text).Substring(0, 8) }

function Normalize-Account($value) {
    # 'api:<라벨>' 또는 소문자 이메일, 그 외는 ''
    if ($value -isnot [string]) { return "" }
    if ($value.StartsWith("api:")) {
        $rest = ($value.Substring(4).Trim() -replace '\s+', ' ')
        if (-not $rest) { return "" }
        $out = "api:" + $rest
    } else {
        $out = ($value -replace '\s+', '').ToLowerInvariant()
        if (-not $out.Contains("@")) { return "" }
    }
    return $out.Substring(0, [Math]::Min($AccountMaxLen, $out.Length))
}

function Get-Field($obj, [string]$name) {
    # JavaScriptSerializer(Dictionary<string,object>)와 ConvertFrom-Json -AsHashtable(Hashtable) 모두 IDictionary이고
    # 공개 메서드 ContainsKey를 가진다 (Dictionary의 IDictionary.Contains는 명시적 구현이라 PowerShell에 안 보인다)
    if ($obj -is [System.Collections.IDictionary] -and $obj.ContainsKey($name)) { return $obj[$name] }
    return $null
}

function Get-Text($obj, [string]$name) {
    $v = Get-Field $obj $name
    if ($v -is [string]) { return $v }
    return ""
}

function Import-WebExtensions {
    # Add-Type은 호출마다 어셈블리를 다시 찾아 PS 5.1 훅 지연이 커진다. 타입이 이미 있으면 건너뛴다.
    if (-not ("System.Web.Script.Serialization.JavaScriptSerializer" -as [type])) {
        Add-Type -AssemblyName System.Web.Extensions
    }
}

function Read-JsonFile([string]$path) {
    # .claude.json은 프로젝트 이력으로 수 MB가 될 수 있다. PS 5.1의 ConvertFrom-Json은 큰 입력에 느리고 한도가 있어
    # JavaScriptSerializer(MaxJsonLength=int.MaxValue)를 쓴다. 7+는 ConvertFrom-Json -AsHashtable.
    $text = [System.IO.File]::ReadAllText($path, [System.Text.Encoding]::UTF8)
    if ($PSVersionTable.PSVersion.Major -ge 7) {
        return ($text | ConvertFrom-Json -AsHashtable)
    }
    Import-WebExtensions
    $serializer = New-Object System.Web.Script.Serialization.JavaScriptSerializer
    $serializer.MaxJsonLength = [int]::MaxValue
    $serializer.RecursionLimit = 256
    return $serializer.DeserializeObject($text)
}

function Get-ClaudeLogin([string]$path) {
    # 로그인 파일에서 필요한 부분만 뽑는다. 파일이 크므로 (수정 시각, 크기)가 같으면 캐시를 쓴다.
    # 캐시에는 거절된 키 꼬리의 해시만 들어간다.
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $null }
    $item = Get-Item -LiteralPath $path
    $stamp = "$($item.LastWriteTimeUtc.Ticks):$($item.Length)"
    $cacheFile = Join-Path $CacheDir ("claude-login-ps-" + (Get-Sha256Hex ([System.IO.Path]::GetFullPath($path))).Substring(0, 12) + ".json")
    try {
        if (Test-Path -LiteralPath $cacheFile) {
            $cached = Get-Content -LiteralPath $cacheFile -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($cached.version -eq 2 -and "$($cached.stamp)" -eq $stamp) {
                return @{ email = "$($cached.email)"; organizationType = "$($cached.organizationType)"
                          organizationName = "$($cached.organizationName)"; billingType = "$($cached.billingType)"; rejected = @($cached.rejected | ForEach-Object { "$_" }) }
            }
        }
    } catch {}
    $obj = Read-JsonFile $path
    if ($obj -isnot [System.Collections.IDictionary]) { return $null }
    $oauth = Get-Field $obj "oauthAccount"
    $rejected = @()
    $responses = Get-Field $obj "customApiKeyResponses"
    $list = Get-Field $responses "rejected"
    if ($list -is [System.Collections.IEnumerable] -and $list -isnot [string]) {
        $rejected = @($list | Where-Object { $_ -is [string] } | ForEach-Object { Get-Sha256Hex $_ } | Sort-Object -Unique)
    }
    $data = @{ email = (Get-Text $oauth "emailAddress"); organizationType = (Get-Text $oauth "organizationType")
               organizationName = (Get-Text $oauth "organizationName"); billingType = (Get-Text $oauth "billingType"); rejected = $rejected }
    try {
        New-Item -ItemType Directory -Force -Path $CacheDir | Out-Null
        $tmp = "$cacheFile.$PID.tmp"
        (@{ version = 2; stamp = $stamp; email = $data.email; organizationType = $data.organizationType
            organizationName = $data.organizationName; billingType = $data.billingType; rejected = $rejected } | ConvertTo-Json -Compress) |
            Set-Content -LiteralPath $tmp -Encoding UTF8
        Move-Item -LiteralPath $tmp -Destination $cacheFile -Force
    } catch {}
    return $data
}

function Resolve-ClaudeAccount([bool]$headless) {
    foreach ($flag in @(@("CLAUDE_CODE_USE_BEDROCK", "api:bedrock"), @("CLAUDE_CODE_USE_VERTEX", "api:vertex"), @("CLAUDE_CODE_USE_FOUNDRY", "api:foundry"))) {
        $v = [Environment]::GetEnvironmentVariable($flag[0])
        if ($v -and @("1", "true", "yes", "on") -contains $v.Trim().ToLowerInvariant()) { return $flag[1] }
    }
    $token = [Environment]::GetEnvironmentVariable("ANTHROPIC_AUTH_TOKEN")
    if ($token -and $token.Trim()) { return "api:" + (Get-Sha8 $token) }   # AUTH_TOKEN이 API_KEY보다 우선

    $configDir = [Environment]::GetEnvironmentVariable("CLAUDE_CONFIG_DIR")
    $base = if ($configDir) { $configDir } else { $env:USERPROFILE }
    $loginPath = Join-Path $base ".claude.json"
    $key = [Environment]::GetEnvironmentVariable("ANTHROPIC_API_KEY")
    if ($key -and $key.Trim()) {
        # 대화형 프롬프트에서 거절한 키는 쓰이지 않는다. headless는 프롬프트가 없어 키를 그대로 쓴다.
        if ($headless) { return "api:" + (Get-Sha8 $key) }
        $login = Get-ClaudeLogin $loginPath
        $tail = $key.Substring([Math]::Max(0, $key.Length - 20))
        if ($null -eq $login -or ($login.rejected -notcontains (Get-Sha256Hex $tail))) { return "api:" + (Get-Sha8 $key) }
    }
    $login = Get-ClaudeLogin $loginPath
    if ($null -eq $login) { return "" }
    $orgName = $login.organizationName.Trim()
    $apiAccount = if ($orgName) { "api:" + $orgName } else { "" }
    # 1. claude_* -> 구독  2. api*(api_team, api_individual …) -> API
    # 3. 비었거나 처음 보는 조직 유형 -> billingType으로 판정(새 구독 유형을 API로 오판하지 않는다).
    #    둘 다 비어 있으면 예전 Claude Code가 쓰지 않던 경우라 구독으로 본다.
    $orgType = $login.organizationType.Trim().ToLowerInvariant()
    if ($orgType.StartsWith("claude_")) { return $login.email }
    if ($orgType.StartsWith("api")) { return $apiAccount }
    $billing = $login.billingType.Trim().ToLowerInvariant()
    if ((-not $billing) -or $billing.Contains("subscription")) { return $login.email }
    return $apiAccount
}

function Get-JwtClaims($token) {
    if ($token -isnot [string]) { return $null }
    $parts = $token.Split(".")
    if ($parts.Length -lt 2) { return $null }
    $segment = $parts[1].Replace("-", "+").Replace("_", "/")   # base64url → base64
    $segment += "=" * ((4 - $segment.Length % 4) % 4)
    $json = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($segment))
    if ($PSVersionTable.PSVersion.Major -ge 7) { return ($json | ConvertFrom-Json -AsHashtable) }
    Import-WebExtensions
    return (New-Object System.Web.Script.Serialization.JavaScriptSerializer).DeserializeObject($json)
}

function Resolve-CodexAccount {
    $codexHome = [Environment]::GetEnvironmentVariable("CODEX_HOME")
    $base = if ($codexHome) { $codexHome } else { Join-Path $env:USERPROFILE ".codex" }
    $authPath = Join-Path $base "auth.json"
    if (-not (Test-Path -LiteralPath $authPath -PathType Leaf)) { return "" }
    $auth = Read-JsonFile $authPath
    if ($auth -isnot [System.Collections.IDictionary]) { return "" }
    $apiKey = Get-Field $auth "OPENAI_API_KEY"
    if ($apiKey -isnot [string] -or -not $apiKey.Trim()) { $apiKey = "" }
    $tokens = Get-Field $auth "tokens"
    $hasTokens = ($tokens -is [System.Collections.IDictionary]) -and ($tokens.Count -gt 0)
    if ((Get-Field $auth "auth_mode") -eq "apikey" -or ($apiKey -and -not $hasTokens)) {
        if ($apiKey) { return "api:" + (Get-Sha8 $apiKey) }
        return ""
    }
    if ($tokens -isnot [System.Collections.IDictionary]) { return "" }
    $claims = Get-JwtClaims (Get-Field $tokens "id_token")
    if ($claims -isnot [System.Collections.IDictionary]) { return "" }
    $email = Get-Field $claims "email"
    if ($email -isnot [string] -or -not $email.Trim()) {
        $email = Get-Field (Get-Field $claims "https://api.openai.com/profile") "email"
    }
    if ($email -is [string]) { return $email }
    return ""
}

function Resolve-Account([string]$agent, [bool]$headless) {
    try {
        if ($agent -eq "claude-code") { return (Normalize-Account (Resolve-ClaudeAccount $headless)) }
        if ($agent -eq "codex-cli") { return (Normalize-Account (Resolve-CodexAccount)) }
    } catch {}
    return ""
}

# stdin은 UTF-8 바이트로 직접 읽는다 — [Console]::In은 콘솔 입력 코드페이지(한국어 윈도우는 CP949)로 해석해 한글 프롬프트가 깨진다.
try {
    $stdinReader = [System.IO.StreamReader]::new([Console]::OpenStandardInput(), $Utf8NoBom)
    $stdin = $stdinReader.ReadToEnd()
} catch { $stdin = "" }
try { $hook = $stdin | ConvertFrom-Json } catch { Bye }
if ($cfg.MADISON_DEBUG -eq "1") {
    New-Item -ItemType Directory -Force -Path (Join-Path $MadDir "samples") | Out-Null
    [System.IO.File]::WriteAllText((Join-Path $MadDir "samples\$EventName.json"), $stdin, $Utf8NoBom)
}

$sid = if ($hook.session_id) { $hook.session_id } else { "unknown" }
$cwd = if ($hook.cwd) { $hook.cwd } else { "" }
$transcriptPath = if ($hook.transcript_path) { "$($hook.transcript_path)" } else { "" }
$timeoutSec = if ($EventName -eq "session_start") { 1 } else { 2 }

# ── session_end 빠른 경로 ──
# 종료 훅은 시간 제한이 짧고(Codex 3초, 저사양 기기는 powershell 기동만 ~1초) 종료 시점엔 더 느리다. 본문 구성(git·전사본·
# 프로세스 조상 조회·계정)과 네트워크를 건너뛴다.
#  1) worker.py가 있으면 macOS와 같이 `worker.py enqueue`로 로컬 큐에만 넣고 끝낸다 — 종료 이벤트 전송·토큰 대조는 5분 주기
#     플러셔의 `worker.py run`이 맡는다. 1.5초 안에 못 끝내면(콜드 스타트·백신 검사 등) 프로세스를 끊고 2)로 간다.
#  2) 워커가 없거나 실패하면 최소 이벤트를 **먼저 스풀에 쓴 뒤** 짧게(1초) 즉시 전송만 시도한다. 중간에 끊겨도 스풀에 남아
#     플러셔(__flush)가 보낸다.
# 2)의 project·branch·origin은 비워 보낸다 — 허브는 빈 값으로 기존 세션 값을 덮지 않는다(state.ingest의 `if project:`).
# 프런트엔드·계정은 앞선 이벤트가 세션별 캐시에 남긴 값만 쓴다(없으면 생략, 허브는 기존 값 유지).
if ($EventName -eq "session_end") {
    $endFrontend = ""; $endAccount = ""
    if ($sid -match '^[A-Za-z0-9_-]{1,100}$') {
        try { $endFrontend = ([System.IO.File]::ReadAllText((Join-Path $CacheDir "frontend-$AgentName-$sid.txt"))).Trim() } catch {}
        try { $endAccount = ([System.IO.File]::ReadAllText((Join-Path $CacheDir "account-$AgentName-$sid.txt"))).Trim() } catch {}
    }
    if ($PythonExe) {
        try {
            $enqueueArgs = @("enqueue", $AgentName, "--mad-dir", $MadDir)
            if ($endFrontend -in @("cli", "app", "ide", "auto")) { $enqueueArgs += @("--frontend", $endFrontend) }
            # 원문 입력을 비ASCII 이스케이프한 JSON으로 넘긴다(\uXXXX는 JSON 문자열 안에서만 나오므로 의미가 같다)
            $w = Start-WorkerProcess $enqueueArgs (ConvertTo-AsciiJson $stdin) @{ MADISON_ACCOUNT_HINT = $endAccount }
            if ($w.Proc.WaitForExit(1500)) {
                if ($w.Proc.ExitCode -eq 0) { Bye }
            } else { try { $w.Proc.Kill() } catch {} }
        } catch {}
    }
    $endDetail = @{ reason = "$($hook.reason)"; collection_mode = "hooks" }
    if ($hook.model) { $endDetail.model = "$($hook.model)" }
    if ($endFrontend -in @("cli", "app", "ide", "auto", "unknown")) { $endDetail.frontend = $endFrontend }
    $endJson = @{
        agent = $AgentName; session_id = $sid; event = "session_end"
        ts = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ss.fffZ")
        event_id = [guid]::NewGuid().ToString()   # 스풀 재전송이 겹쳐도 허브가 event_id UNIQUE로 중복을 흡수한다
        project = ""; branch = ""; origin = ""; subdir = ""; detail = $endDetail
    } | ConvertTo-Json -Compress -Depth 4
    $endJson = ConvertTo-AsciiJson $endJson
    # 종료 훅은 시간이 빠듯하다(워커 1.5초 + powershell 기동 ~0.85초가 Codex 3초 안에 들어야 함) — 잠금 대기는 0.3초만.
    # 못 잡아도 스풀에는 쓴다(그 줄이 플러셔의 재작성과 겹쳐 사라질 확률은 낮고, 즉시 전송은 건너뛴다).
    $locked = Enter-SpoolLock 300
    try {
        [void](Append-SpoolLine $endJson)
        if ($locked) { Limit-Spool; Flush-Spool 1 1 }
    } finally {
        if ($locked) { Exit-SpoolLock }
    }
    Bye
}

# 백그라운드 작업 감지: Task/Agent(서브에이전트)·run_in_background Bash 시작 (report.sh와 같은 규칙).
# 서버가 세션별 종류별 카운터를 유지해 "입력 대기 · 서브에이전트 N개 · 백그라운드 N개"를 표시한다.
$bgStart = ""; $bgKind = ""
if ($EventName -eq "tool_start") {
    $toolName = "$($hook.tool_name)"
    if ($toolName -cin @("Task", "Agent")) { $bgKind = "agent" }
    elseif ($toolName -ceq "Bash" -and $hook.tool_input.run_in_background -eq $true) { $bgKind = "shell" }
    if ($bgKind) { $bgStart = "start" }
}

# 스로틀 (세션당 60초) — bg 시작은 카운터 정확성을 위해 스로틀을 우회한다
if ($EventName -in @("heartbeat", "tool_start") -and -not $bgStart) {
    $stamp = Join-Path $ThrottleDir $sid
    if ((Test-Path $stamp) -and ((Get-Date) - (Get-Item $stamp).LastWriteTime).TotalSeconds -lt 60) { Bye }
    New-Item -ItemType File -Force -Path $stamp | Out-Null
}
if ($EventName -eq "permission_request") { Remove-Item (Join-Path $ThrottleDir $sid) -Force }

# 실행 경로: Codex rollout originator 우선, Windows 프로세스 조상 폴백.
# 프로세스 조상 조회(Get-CimInstance)는 저사양 기기에서 훅마다 수백 ms~수 초라, 세션당 한 번만 판별하고 캐시 파일에 둔다.
$frontend = ""
$frontendCache = ""
if ($sid -match '^[A-Za-z0-9_-]{1,100}$') {
    $frontendCache = Join-Path $CacheDir "frontend-$AgentName-$sid.txt"
    try { if (Test-Path -LiteralPath $frontendCache) { $frontend = ([System.IO.File]::ReadAllText($frontendCache)).Trim() } } catch {}
    if ($frontend -notin @("cli", "app", "ide", "auto", "unknown")) { $frontend = "" }
}
$frontendFromCache = [bool]$frontend
$sessionSource = ""
if (-not $frontendFromCache -and $AgentName -eq "codex-cli" -and $transcriptPath -and (Test-Path -LiteralPath $transcriptPath)) {
    try {
        $meta = Get-Content -LiteralPath $transcriptPath -TotalCount 1 -Encoding UTF8 | ConvertFrom-Json
        $originator = "$($meta.payload.originator)"
        $sessionSource = "$($meta.payload.source)"
        if ($originator -in @("codex_exec", "exec")) { $frontend = "auto" }
        elseif ($originator -in @("codex-tui", "cli")) { $frontend = "cli" }
        elseif ($originator -in @("Codex Desktop", "codex-desktop", "codex_desktop")) { $frontend = "app" }
        elseif ($originator -match '(?i)(vscode|visual studio code)') { $frontend = "ide" }
    } catch {}
}
if (-not $frontend) {
    try {
        $cursor = $PID
        for ($i = 0; $i -lt 8 -and $cursor -gt 0; $i++) {
            $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$cursor"
            $cmd = "$($proc.CommandLine)"
            $exe = "$($proc.ExecutablePath)"
            if ($exe -match '(?i)(Claude|Codex)\.exe$' -and $cmd -match '(?i)(desktop|app)') { $frontend = "app"; break }
            if ($AgentName -eq "codex-cli" -and ($exe -match '(?i)(Code|code-insiders)\.exe$' -or $cmd -match '(?i)\.vscode[\\/]extensions')) { $frontend = "ide"; break }
            if ($cmd -match '(?i)claude(.+)(--print|-p\s)' -or $cmd -match '(?i)codex\s+exec') { $frontend = "auto"; break }
            $cursor = [int]$proc.ParentProcessId
        }
    } catch {}
}
if (-not $frontend -and $AgentName -eq "codex-cli") {
    if ($sessionSource -eq "cli") { $frontend = "cli" }
    elseif ($sessionSource -eq "exec") { $frontend = "auto" }
    elseif ($sessionSource -eq "vscode") { $frontend = "ide" }
}
if (-not $frontend) { $frontend = if ($AgentName -eq "claude-code") { "cli" } else { "unknown" } }
if ($frontendCache -and -not $frontendFromCache) {
    try { New-Item -ItemType Directory -Force -Path $CacheDir | Out-Null; [System.IO.File]::WriteAllText($frontendCache, $frontend) } catch {}
}

$model = if ($hook.model) { "$($hook.model)" } else { "" }
$effort = ""
if ($hook.effort -is [string]) { $effort = "$($hook.effort)" }
elseif ($hook.effort.level) { $effort = "$($hook.effort.level)" }

function Trunc([string]$value, [int]$max) {
    if (-not $value) { return "" }
    $n = [Math]::Min($max, $value.Length)
    # 서로게이트 쌍(이모지 등)을 반으로 자르면 깨진 JSON이 된다
    if ($n -lt $value.Length -and $n -gt 0 -and [char]::IsHighSurrogate($value[$n - 1])) { $n-- }
    return $value.Substring(0, $n)
}

function Format-Summary([string]$value) {
    # 응답 발췌 2,000자 (2026-08-28 결정, report.sh와 동일) — 넘으면 머리 1,500 + 꼬리 500 (결론은 앞에, 남은 일은 끝에)
    if (-not $value) { return "" }
    if ($value.Length -le 2000) { return $value }
    $tailStart = $value.Length - 500
    if ([char]::IsLowSurrogate($value[$tailStart])) { $tailStart++ }
    return (Trunc $value 1500) + " …(중략)… " + $value.Substring($tailStart)
}

# 세션 이름 — Claude: 전사본 꼬리의 custom-title(/rename·앱 제목), 없으면 ai-title(자동 제목).
# Codex: ~/.codex/session_index.jsonl의 thread_name. 없으면 안 싣는다(허브가 빈 값은 무시). report.sh와 동일 규칙.
$sessionName = ""
try {
    if ($AgentName -eq "claude-code" -and $transcriptPath -and (Test-Path $transcriptPath)) {
        $customTitle = ""; $aiTitle = ""
        foreach ($line in (Get-Content -LiteralPath $transcriptPath -Tail 4000 -Encoding UTF8)) {
            if ($line -match '"type":\s*"custom-title"') {
                $t = "$(($line | ConvertFrom-Json).customTitle)"; if ($t) { $customTitle = $t }
            } elseif ($line -match '"type":\s*"ai-title"') {
                $t = "$(($line | ConvertFrom-Json).aiTitle)"; if ($t) { $aiTitle = $t }
            }
        }
        $sessionName = if ($customTitle) { $customTitle } else { $aiTitle }
    } elseif ($AgentName -eq "codex-cli") {
        $codexBase = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE ".codex" }
        $index = Join-Path $codexBase "session_index.jsonl"
        if (Test-Path $index) {
            $needle = '"id":\s*"' + [regex]::Escape($sid) + '"'
            foreach ($line in (Get-Content -LiteralPath $index -Encoding UTF8)) {
                if ($line -match $needle) { $t = "$(($line | ConvertFrom-Json).thread_name)"; if ($t) { $sessionName = $t } }
            }
        }
    }
} catch {}
$sessionName = Trunc ($sessionName -replace '[\r\n\t]+', ' ') 120

# 프로젝트/브랜치
$project = ""; $branch = ""; $origin = ""; $subdir = ""
if ($cwd -and (Test-Path $cwd)) {
    $top = git -C $cwd rev-parse --show-toplevel 2>$null
    if ($top) {
        $project = Split-Path $top -Leaf
        $branch = git -C $cwd branch --show-current 2>$null
        $origin = git -C $cwd remote get-url origin 2>$null
        # 저장소 안 상대 경로(모노리포 하위 서비스 식별) — 경로 이름뿐, 내용은 싣지 않는다
        $subdir = "$(git -C $cwd rev-parse --show-prefix 2>$null)".TrimEnd("/")
    } else { $project = Split-Path $cwd -Leaf }
}

$detail = @{}
switch ($EventName) {
    "session_start" { $detail = @{ source = "$($hook.source)" } }
    "prompt" { $detail = @{ prompt = Trunc "$($hook.prompt)" 600 } }
    "tool_start" {
        $detail = @{ tool = "$($hook.tool_name)" }
        if ($bgStart) { $detail.bg = $bgStart; $detail.bg_kind = $bgKind }
    }
    "permission_request" {
        $message = if ($hook.message) { "$($hook.message)" } elseif ($hook.title) { "$($hook.title)" } `
            elseif ($hook.tool_input.description) { "$($hook.tool_input.description)" } else { "$($hook.tool_name)" }
        $detail = @{ message = Trunc $message 200 }
    }
    "idle" { $detail = @{ message = Trunc "$($hook.message)" 200 } }
    "turn_done" { $detail = @{ summary = Format-Summary "$($hook.last_assistant_message)" } }
    # SubagentStop — 상태 전이 없음. 아래 background_tasks 스냅샷으로 bg 카운터만 절대값 동기화 (report.sh와 동일)
    "subagent_stop" { $detail = @{} }
    "session_end" { $detail = @{ reason = "$($hook.reason)" } }
}
# background_tasks 스냅샷이 실린 훅(SubagentStop·Stop 등)이면 실행 중 개수를 종류별 절대값으로 싣는다 —
# 서버가 bg_set류를 우선 반영하므로 가감산 드리프트가 자가 교정된다 (report.sh와 같은 규칙)
$bgTasks = $hook.background_tasks
if ($bgTasks -is [System.Array]) {
    # SubagentStop 페이로드에는 멈추는 에이전트 자신이 아직 running으로 남아 있어 제외 (실측)
    $selfId = if ($hook.agent_id) { "$($hook.agent_id)" } else { "__none__" }
    $running = @($bgTasks | Where-Object { $_.status -eq "running" -and "$($_.id)" -ne $selfId })
    $runningAgents = @($running | Where-Object { $_.type -eq "subagent" }).Count
    $detail.bg_set = $running.Count
    $detail.bg_agents = $runningAgents
    $detail.bg_shells = $running.Count - $runningAgents
}
# 세션 누적 토큰(report.sh extract_tokens와 같은 결과) — 턴 경계(turn_done)에서만 Python을 부른다. 저사양 기기라 다른 훅에는 추가하지 않는다.
# 제한 시간(Codex 훅 상한 5초·Claude는 넉넉)을 넘기면 이번 턴은 토큰 없이 보낸다 — 허브가 누적값의 차이만 더하므로 다음 턴이 따라잡는다.
# 넘기면 프로세스를 끊는다 — 살려 두면 리다이렉트로 만든 파이프(상속 핸들)를 python이 쥐고 있어 Claude/Codex가 훅 종료를 python 종료까지
# 기다릴 수 있다. 대신 worker.py가 4MB 청크마다 오프셋 캐시를 체크포인트해서, 끊겨도 다음 턴이 거기서부터 이어 읽는다.
if ($EventName -eq "turn_done" -and $PythonExe -and $transcriptPath -and (Test-Path -LiteralPath $transcriptPath)) {
    try {
        $tokenArgs = @("tokens", $AgentName, $transcriptPath, "--detail", "--cache-dir", $CacheDir)
        if ($model) { $tokenArgs += @("--model", $model) }
        $w = Start-WorkerProcess $tokenArgs "" $null
        $budgetMs = if ($AgentName -eq "codex-cli") { 2000 } else { 4000 }
        if ($w.Proc.WaitForExit($budgetMs) -and $w.Proc.ExitCode -eq 0) {
            $tk = "$($w.Out.Result)" | ConvertFrom-Json
            if ($tk.cum) { $detail.tokens = @{ v = 1; cum = $tk.cum } }
            # 모델·effort 폴백(훅에 없을 때) — Claude는 전사본의 마지막 assistant, Codex는 마지막 turn_context (report.sh와 같은 규칙)
            if (-not $model -and $tk.model) { $model = "$($tk.model)" }
            if (-not $effort -and $tk.effort) { $effort = "$($tk.effort)" }
        } elseif (-not $w.Proc.HasExited) { try { $w.Proc.Kill() } catch {} }
    } catch {}
}
$detail.frontend = $frontend
$detail.model = $model
$detail.effort = $effort
$detail.collection_mode = "hooks"
if ($sessionName) { $detail.session_name = $sessionName }
# 계정은 session_start·prompt·turn_done에만, 정해졌을 때만 싣는다 (report.sh와 같은 규칙; 허브는 빈 값을 무시)
if ($EventName -in @("session_start", "prompt", "turn_done")) {
    $account = Resolve-Account $AgentName ($frontend -eq "auto")
    if ($account) { $detail.account = $account }
    # session_end의 워커가 계정 규칙으로 못 찾을 때 쓰도록 세션별로 남긴다
    if ($account -and $sid -match '^[A-Za-z0-9_-]{1,100}$') {
        try { New-Item -ItemType Directory -Force -Path $CacheDir | Out-Null; [System.IO.File]::WriteAllText((Join-Path $CacheDir "account-$AgentName-$sid.txt"), $account) } catch {}
    }
}

$eventId = [guid]::NewGuid().ToString()
if ($AgentName -eq "codex-cli" -and $hook.turn_id -and $EventName -in @("prompt", "turn_done")) {
    $eventId = "codex-$sid-$($hook.turn_id)-$EventName"
} elseif ($AgentName -eq "codex-cli" -and $hook.turn_id -and $hook.tool_use_id -and $EventName -in @("tool_start", "heartbeat")) {
    $eventId = "codex-$sid-$($hook.turn_id)-$EventName-$($hook.tool_use_id)"
}

$ev = @{
    agent = $AgentName; session_id = $sid; event = $EventName
    ts = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ss.fffZ")
    event_id = $eventId
    project = $project; branch = "$branch"; origin = "$origin"; subdir = "$subdir"; detail = $detail
} | ConvertTo-Json -Compress -Depth 8
$ev = ConvertTo-AsciiJson $ev

# 전송 (순서 보존: 스풀이 있으면 뒤에 붙여 함께 플러시)
# 훅 경로의 즉시 플러시는 2초로 상한을 둔다(Codex 훅 제한 5초 — 허브가 막 복구된 직후 밀린 묶음을 다 보내다 잠금을 쥔 채
# 강제 종료되는 일을 막는다). 나머지는 5분 주기 플러셔(__flush)가 이어서 보낸다.
if ((Test-Path $Spool) -and (Get-Item $Spool).Length -gt 0) {
    if (Enter-SpoolLock 1000) {
        try { [void](Append-SpoolLine $ev); Limit-Spool; Flush-Spool 2 2 } finally { Exit-SpoolLock }
    } else { [void](Append-SpoolLine $ev) }
} elseif (-not (Post-Body $ev $timeoutSec)) {
    if (Enter-SpoolLock 1000) { try { [void](Append-SpoolLine $ev); Limit-Spool } finally { Exit-SpoolLock } }
    else { [void](Append-SpoolLine $ev) }
}

# SessionStart: 핸드오프 주입 (source startup|resume, 리포 매칭)
if ($EventName -eq "session_start" -and "$($hook.source)" -in @("startup", "resume")) {
    try {
        # 리포·origin 둘 다 모르면(비-git cwd 등) 조회 생략 — 무필터 전량 수령 방지 (report.sh와 동일)
        if (-not $project -and -not $origin) { Bye }
        $q = "mine=1&repo=$([uri]::EscapeDataString($project))&origin=$([uri]::EscapeDataString("$origin"))"
        $hs = @(Get-HubJson "$($cfg.MADISON_URL)/api/handoffs?$q" 1)
        foreach ($h in $hs) {
            # 자동 안내는 상태 불변. 문서를 확인한 pickup이 delivered로 기록한다.
            Write-Utf8Stdout "[MADISON] $($h.from_name)발 핸드오프 $($h.hf) 대기 중: $($h.summary). pickup 스킬(/pickup)로 내용을 확인하고 수신 처리하세요. 후속 작업 착수는 사용자 지시에 따릅니다."
        }
    } catch {}
}

Bye

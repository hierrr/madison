"""pwsh가 없는 환경에서 Windows 수집기(report.ps1·install.ps1)의 구조를 정적으로 검증한다.
실행 검증은 실제 Windows(PowerShell 5.1)에서 한다 — 여기서는 설계 결정이 코드에 남아 있는지와 5.1 비호환 문법이 없는지만 본다."""
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "collector/report.ps1"
INSTALL = ROOT / "collector/install.ps1"


def block(text, start, end="\n}\n"):
    chunk = text[text.index(start):]
    return chunk[:chunk.index(end)]


class WindowsCollectorStaticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = REPORT.read_text(encoding="utf-8")
        cls.install = INSTALL.read_text(encoding="utf-8")

    def test_scripts_are_utf8_with_bom_and_lf(self):
        for path in (REPORT, INSTALL):
            raw = path.read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), f"{path.name}: 5.1은 BOM 없는 UTF-8을 ANSI로 읽는다")
            self.assertNotIn(b"\r", raw, path.name)

    def test_no_powershell_6_plus_only_syntax(self):
        for name, text in (("report.ps1", self.report), ("install.ps1", self.install)):
            code = "\n".join(line.split("#")[0] if not re.search(r"""['"].*#.*['"]""", line) else line for line in text.splitlines())
            self.assertNotRegex(code, r"\?\?", name)                       # null 병합
            self.assertNotRegex(code, r"\$\w+\?\.", name)                  # null 조건 접근
            self.assertNotRegex(code, r"\)\s*\?\s*[^:\n]+\s:\s", name)     # 삼항
            self.assertNotIn("utf8NoBOM", text, name)
            self.assertNotIn("ForEach-Object -Parallel", text, name)
        # -AsHashtable은 PS 7 분기에서만
        for name, text in (("report.ps1", self.report), ("install.ps1", self.install)):
            for match in re.finditer(r"^[^#\n]*-AsHashtable", text, re.M):   # 주석 줄 제외
                before = text[max(0, match.start() - 220):match.end()]
                self.assertIn("-ge 7", before, name)

    def test_python_is_launched_only_for_worker_paths(self):
        # 저사양 기기라 훅마다 Python을 띄우지 않는다 — 호출처는 세 곳(turn_done 토큰, session_end 큐, __flush 워커)뿐
        calls = re.findall(r"Start-WorkerProcess\s+\S", self.report)
        self.assertEqual(len(calls), 3, calls)
        tokens = block(self.report, 'if ($EventName -eq "turn_done" -and $PythonExe', "\n}\n")
        self.assertIn('"tokens", $AgentName', tokens)
        self.assertIn('"--detail"', tokens)
        self.assertIn("--cache-dir", tokens)
        self.assertEqual(self.report.count('@("tokens"'), 1)
        end = block(self.report, 'if ($EventName -eq "session_end") {')
        self.assertLess(end.index('"enqueue"'), end.index("Append-SpoolLine"))    # 워커 큐가 먼저, 스풀은 폴백
        self.assertLess(end.index("Append-SpoolLine"), end.index("Flush-Spool 1 1"))   # 스풀 기록이 네트워크보다 먼저
        flush = block(self.report, 'if ($EventName -eq "__flush") {')
        self.assertLess(flush.index("Invoke-WorkerRun"), flush.index("Notify-Handoffs"))   # flush.sh와 같은 순서
        self.assertIn('@("run", "--mad-dir", $MadDir)', self.report)

    def test_worker_requires_configured_real_python_and_worker_file(self):
        self.assertIn("$cfg.MADISON_PYTHON", self.report)
        self.assertIn('$PythonExe = $cfg.MADISON_PYTHON', self.report)
        self.assertIn("Test-Path -LiteralPath $WorkerPy", self.report)
        self.assertIn('$psi.EnvironmentVariables["PYTHONUTF8"] = "1"', self.report)
        self.assertIn('"-X", "utf8"', self.report)

    def test_end_enqueue_passes_cached_frontend_and_account_without_putting_secrets_on_argv(self):
        end = block(self.report, 'if ($EventName -eq "session_end") {')
        self.assertIn('"--frontend"', end)
        self.assertIn("MADISON_ACCOUNT_HINT", end)            # 계정은 환경변수로 — 인자에 싣지 않는다
        self.assertNotIn('"--account"', end)
        self.assertIn("ConvertTo-AsciiJson $stdin", end)       # 훅 입력은 ASCII 이스케이프 JSON으로
        self.assertIn("WaitForExit(1500)", end)
        self.assertIn("Kill()", end)
        self.assertIn('account-$AgentName-$sid.txt', self.report)
        self.assertIn('frontend-$AgentName-$sid.txt', self.report)

    def test_background_start_matches_report_sh(self):
        sh = (ROOT / "collector/report.sh").read_text(encoding="utf-8")
        self.assertIn('IN("Task", "Agent")', sh)
        self.assertIn("run_in_background", sh)
        self.assertIn('@("Task", "Agent")', self.report)
        self.assertIn('run_in_background -eq $true', self.report)
        self.assertIn('-and -not $bgStart', self.report)        # bg 시작은 스로틀 우회
        self.assertIn("$detail.bg = $bgStart", self.report)
        self.assertIn("$detail.bg_kind = $bgKind", self.report)

    def test_spool_cap_matches_report_sh(self):
        sh = (ROOT / "collector/report.sh").read_text(encoding="utf-8")
        self.assertIn("SPOOL_MAX_LINES=5000", sh)
        self.assertIn("$SpoolMaxLines = 5000", self.report)
        self.assertEqual(len(re.findall(r"Limit-Spool\b(?!\s*\{)", self.report)), 3)   # 스풀에 덧붙이는 세 경로 모두(정의 제외)

    def test_spool_rewrite_is_atomic(self):
        self.assertIn("[System.IO.File]::Replace($tmp, $Spool, $null)", self.report)

    def test_windows_cache_file_does_not_collide_with_account_py_cache(self):
        self.assertIn('"claude-login-ps-"', self.report)

    def test_installer_finds_real_python_and_records_it(self):
        self.assertIn("function Find-RealPython", self.install)
        self.assertIn(r"\\Microsoft\\WindowsApps\\python[0-9.]*\.exe$", self.install)   # 스토어 가짜 실행 파일 제외
        self.assertIn("py.exe", self.install)
        self.assertIn("[int]$ver -ge 308", self.install)
        for name in ("account.py", "worker.py", "version.json"):
            self.assertIn(f'"{name}"', self.install)
        files = block(self.install, 'foreach ($f in @("account.py"', "}\n")
        self.assertLess(files.index("account.py"), files.index("worker.py"))             # install.sh처럼 account.py가 먼저
        self.assertIn('Set-EnvValue "MADISON_PYTHON"', self.install)
        self.assertIn('.Replace("\\", "/")', self.install)                              # Git Bash source 안전
        self.assertIn("토큰 집계·사용량 대조가 비활성", self.install)                      # Python 없을 때 경고

    def test_installer_reports_version_via_worker_only_when_python_exists(self):
        self.assertIn("installed --mad-dir $MadDir", self.install)
        self.assertIn("if (-not $pythonExe) { try {", self.install)   # "<버전> Windows" 보고는 Python이 없을 때만
        self.assertIn("Start-ScheduledTask", self.install)

    def test_installer_keeps_codex_session_start_timeout(self):
        self.assertIn('if ($hookName -in @("SessionStart", "Stop", "UserPromptSubmit")) { 10 }', self.install)

    def test_flusher_starts_hidden_without_console_flash(self):
        # powershell -WindowStyle Hidden은 콘솔이 잠깐 떴다 숨는다(5분마다 깜빡임 — 실기 실측) → wscript 숨김 시작
        self.assertIn('New-ScheduledTaskAction -Execute "wscript.exe"', self.install)
        self.assertIn('$tr = "wscript.exe //B //Nologo', self.install)
        self.assertIn("New-Object System.Text.ASCIIEncoding", self.install)   # VBS는 ANSI로 읽힘 — ASCII만
        self.assertIn('ExpandEnvironmentStrings(""%USERPROFILE%"")', self.install)   # 한글 경로는 실행 시점에 푼다
        self.assertNotIn('-Execute "powershell.exe" -Argument $flushArgs', self.install)

    def test_utf8_files_are_never_read_with_the_ansi_default(self):
        # BOM 없는 UTF-8 파일(env·전사본·인덱스·캐시)을 Get-Content 기본(CP949)으로 읽으면 한글이 깨진다.
        # 허용 목록: 스풀(비ASCII를 \\u로 이스케이프한 순수 ASCII)과 핸드오프 알림 id 파일(숫자)뿐.
        allowed = ("Get-Content $Spool", "Get-Content $stamp")
        for name, text in (("report.ps1", self.report), ("install.ps1", self.install)):
            for line in text.splitlines():
                code = line.split("#")[0]
                if "Get-Content" in code and "-Encoding UTF8" not in code:
                    self.assertTrue(any(a in code for a in allowed), (name, line))
        self.assertIn("[System.IO.File]::ReadAllLines($EnvFile, $Utf8NoBom)", self.report)
        self.assertIn("function Read-EnvLines", self.install)
        self.assertNotIn("Add-Content $Spool", self.report)

    def test_every_spool_lock_wait_goes_through_the_abandoned_mutex_safe_helper(self):
        helper = block(self.report, "function Enter-SpoolLock")
        self.assertIn("catch [System.Threading.AbandonedMutexException] { return $true }", helper)
        outside = self.report.replace(helper, "")
        self.assertNotIn(".WaitOne(", outside.replace("$w.Proc.WaitForExit(", ""))
        self.assertNotIn("$mutex.ReleaseMutex()", outside.replace("function Exit-SpoolLock { try { $mutex.ReleaseMutex() } catch {} }", ""))

    def test_hook_path_flush_is_time_capped_and_end_hook_waits_briefly(self):
        self.assertIn("Flush-Spool 2 2", self.report)
        end = block(self.report, 'if ($EventName -eq "session_end") {')
        self.assertIn("Enter-SpoolLock 300", end)
        self.assertIn("Flush-Spool 1 1", end)

    def test_over_budget_token_process_is_killed_not_left_holding_hook_pipes(self):
        tokens = block(self.report, 'if ($EventName -eq "turn_done" -and $PythonExe', "\n}\n")
        self.assertIn("Kill()", tokens)
        self.assertIn("HasExited", tokens)

    def test_worker_output_is_decoded_as_utf8(self):
        self.assertIn("$psi.StandardOutputEncoding = $Utf8NoBom", self.report)
        self.assertIn("$psi.StandardErrorEncoding = $Utf8NoBom", self.report)

    def test_collector_version_was_bumped_with_this_change(self):
        version = json.loads((ROOT / "collector/version.json").read_text())
        self.assertEqual(version["version"], "2026.12.16.1")
        self.assertEqual(version["audit_revision"], 1)

    def test_codex_sandbox_section_is_limited_to_network_blocking_mode(self):
        for name in ("handoff", "pickup"):
            text = (ROOT / "collector/skills" / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("샌드박스가 네트워크를 막는 모드일 때", text, name)
            self.assertIn("전체 권한 모드이면 승인을 요청하지 말고", text, name)
            self.assertIn("madison\\env\" -Encoding UTF8", text, name)


if __name__ == "__main__":
    unittest.main()

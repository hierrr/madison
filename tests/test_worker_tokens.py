"""worker.py tokens — report.sh extract_tokens(jq)와 같은 결과를 내는지, 증분 캐시가 전체 읽기와 같은지,
그리고 Windows용 분기(잠금·디렉터리 fsync·프런트엔드·계정 힌트)를 검증한다."""
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("collector_worker_tokens", ROOT / "collector/worker.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)

REPORT_SH = (ROOT / "collector/report.sh").read_text(encoding="utf-8")
JQ = shutil.which("jq")


def jq_programs():
    """report.sh의 extract_tokens 안 jq 프로그램 두 개(Claude·Codex)를 그대로 꺼낸다 — sh가 바뀌면 이 테스트가 따라간다."""
    body = REPORT_SH[REPORT_SH.index("extract_tokens() {"):]
    body = body[:body.index("\n}\n")]
    found = re.findall(r"jq -Rcn( --arg m \"\$\{MODEL:-unknown\}\")? '(.*?)'\s+\"\$TP\"", body, re.S)
    assert len(found) == 2, found
    return found[0][1], found[1][1]


def claude_line(model, inp=0, out=0, cr=0, cw=0, th=None, **extra):
    usage = {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw}
    if th is not None:
        usage["output_tokens_details"] = {"thinking_tokens": th}
    usage.update(extra)
    return json.dumps({"type": "assistant", "message": {"model": model, "usage": usage}}, ensure_ascii=False)


def codex_line(inp, cached, out, reasoning=0, cw=0):
    return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
        "input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out,
        "reasoning_output_tokens": reasoning, "cache_write_input_tokens": cw}}}})


CLAUDE_LINES = [
    json.dumps({"type": "user", "message": {"content": "안녕 — 한글 프롬프트"}}, ensure_ascii=False),
    claude_line("claude-a", 10, 5, 100, 20, th=3),
    "not json at all",
    "",
    claude_line("<synthetic>", 999, 999),
    claude_line("claude-b", 1, 2),
    json.dumps({"type": "assistant", "isSidechain": True, "message": {"model": "claude-a", "usage": {"input_tokens": 7, "output_tokens": 1}}}),
    json.dumps({"type": "assistant", "message": {"model": "claude-a"}}),                       # usage 없음
    json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 4, "output_tokens": 4}}}),   # 모델 없음 → unknown
    json.dumps({"type": "assistant", "message": {"model": "claude-a", "usage": {"input_tokens": None, "output_tokens": 2,
                "iterations": [{"input_tokens": 50}]}}}),                                     # 반복 기재는 더하지 않는다
    json.dumps([1, 2, 3]),
    json.dumps({"type": "summary"}),
    claude_line("claude-a", 3, 3, 0, 0, th=2),
]

CODEX_LINES = [
    json.dumps({"type": "session_meta", "payload": {"originator": "codex-tui"}}),
    json.dumps({"type": "turn_context", "payload": {"model": "gpt-x", "effort": "high"}}),
    codex_line(100, 40, 10, 3),
    "broken {",
    json.dumps({"type": "event_msg", "payload": {"type": "agent_message"}}),
    codex_line(300, 100, 30, 9, cw=5),
    json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": None}}),
]


def run_jq(program, path, model=None):
    cmd = [JQ, "-Rcn"]
    if model is not None:
        cmd += ["--arg", "m", model]
    out = subprocess.run(cmd + [program, str(path)], capture_output=True, text=True, check=False).stdout.strip()
    return json.loads(out) if out else None


@unittest.skipUnless(JQ, "jq 필요")
class TokenEquivalenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.claude_jq, self.codex_jq = jq_programs()

    def tearDown(self):
        self.temp.cleanup()

    def write(self, name, lines, trailing_newline=True):
        path = self.root / name
        text = "\n".join(lines) + ("\n" if trailing_newline else "")
        path.write_text(text, encoding="utf-8")
        return path

    def test_claude_matches_jq(self):
        path = self.write("c.jsonl", CLAUDE_LINES)
        expected = run_jq(self.claude_jq, path)
        self.assertEqual(worker.scan_tokens("claude-code", path), expected)
        self.assertEqual(expected["claude-a"], {"in": 20, "out": 11, "cr": 100, "cw": 20, "th": 5})   # 사이드체인(+7) 포함
        self.assertNotIn("<synthetic>", expected)
        self.assertEqual(expected["unknown"]["in"], 4)

    def test_codex_matches_jq_with_model_key(self):
        path = self.write("x.jsonl", CODEX_LINES)
        expected = run_jq(self.codex_jq, path, model="gpt-x")
        got = worker.tokens_detail("codex-cli", path, "gpt-x")["cum"]
        self.assertEqual(got, expected)
        self.assertEqual(expected["gpt-x"], {"in": 200, "out": 30, "cr": 100, "cw": 5, "th": 9})   # cached는 input에서 분리

    def test_codex_model_unknown_and_turn_context_fallback(self):
        path = self.write("x.jsonl", CODEX_LINES)
        self.assertEqual(worker.tokens_detail("codex-cli", path, "")["model"], "gpt-x")
        self.assertEqual(worker.tokens_detail("codex-cli", path, "")["effort"], "high")
        self.assertEqual(list(worker.tokens_detail("codex-cli", path, "")["cum"]), ["gpt-x"])
        bare = self.write("y.jsonl", [codex_line(5, 7, 1)])   # cached > input → 0으로 자른다
        self.assertEqual(run_jq(self.codex_jq, bare, model="unknown"), worker.tokens_detail("codex-cli", bare, "")["cum"])
        self.assertEqual(worker.tokens_detail("codex-cli", bare, "")["cum"]["unknown"]["in"], 0)

    def test_empty_results_match_jq(self):
        path = self.write("e.jsonl", ["{}", "x"])
        self.assertIsNone(run_jq(self.claude_jq, path))
        self.assertIsNone(worker.scan_tokens("claude-code", path))
        self.assertIsNone(run_jq(self.codex_jq, path, model="unknown"))
        self.assertIsNone(worker.tokens_detail("codex-cli", path, "")["cum"])

    def test_last_line_without_newline_is_counted_like_jq(self):
        path = self.write("n.jsonl", CLAUDE_LINES[:2] + [claude_line("claude-a", 1, 1)], trailing_newline=False)
        self.assertEqual(worker.scan_tokens("claude-code", path), run_jq(self.claude_jq, path))

    def test_incremental_cache_equals_full_scan_at_every_step(self):
        cache = self.root / "cache"
        for agent, lines, program, model in (("claude-code", CLAUDE_LINES, self.claude_jq, None),
                                             ("codex-cli", CODEX_LINES, self.codex_jq, "gpt-x")):
            path = self.root / (agent + ".jsonl")
            path.write_text("", encoding="utf-8")
            for index, line in enumerate(lines):
                with path.open("a", encoding="utf-8") as stream:
                    # 줄을 둘로 쪼개 써서 "쓰다 만 줄"도 거친다
                    half = len(line) // 2
                    stream.write(line[:half])
                for _ in range(2):   # 쓰다 만 상태에서 두 번 — 캐시에 들어가면 안 된다
                    got = worker.tokens_detail(agent, path, model or "", cache)["cum"]
                    self.assertEqual(got, worker.tokens_detail(agent, path, model or "", None)["cum"], (agent, index, "half"))
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(line[half:] + "\n")
                got = worker.tokens_detail(agent, path, model or "", cache)["cum"]
                expected = run_jq(program, path, model=model)
                self.assertEqual(got, expected, (agent, index))
        self.assertTrue(list(cache.glob("tokens-*.json")))

    def test_small_chunks_split_lines_and_multibyte_text_but_match_jq(self):
        path = self.write("c.jsonl", CLAUDE_LINES + [claude_line("한글모델", 3, 4)])
        expected = run_jq(self.claude_jq, path)
        for size in (1, 3, 7, 64, 1000):
            self.assertEqual(worker.scan_tokens("claude-code", path, chunk_size=size), expected, size)
            cache = self.root / ("cache%d" % size)
            self.assertEqual(worker.scan_tokens("claude-code", path, cache, chunk_size=size), expected, size)
            self.assertEqual(worker.scan_tokens("claude-code", path, cache, chunk_size=size), expected, size)   # 캐시에서 이어 읽기
        codex = self.write("x.jsonl", CODEX_LINES)
        want = run_jq(self.codex_jq, codex, model="m")["m"]
        for size in (1, 5, 50):
            self.assertEqual(worker.scan_tokens("codex-cli", codex, self.root / ("cx%d" % size), chunk_size=size), want, size)

    def test_killed_scan_resumes_from_last_checkpoint(self):
        """제한 시간에 걸려 프로세스가 중간에 끊겨도(체크포인트가 청크마다 원자적으로 남는다) 다음 호출이 이어 읽고 결과가 같다."""
        for agent, lines, program, model, fold in (("claude-code", CLAUDE_LINES * 3, self.claude_jq, None, "_fold_claude"),
                                                   ("codex-cli", CODEX_LINES * 3, self.codex_jq, "m", "_fold_codex")):
            path = self.write(agent + ".jsonl", lines)
            cache = self.root / ("kill-" + agent)
            expected = run_jq(program, path, model=model)
            expected = expected if model is None else expected[model]
            calls = {"n": 0}
            real = getattr(worker, fold)

            def dying(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 3:
                    raise KeyboardInterrupt("kill")   # Kill()된 프로세스처럼 이후는 아무것도 못 한다
                return real(*args, **kwargs)

            with patch.object(worker, fold, dying), self.assertRaises(KeyboardInterrupt):
                worker.scan_tokens(agent, path, cache, chunk_size=200)
            state = json.loads(next(cache.glob("tokens-*.json")).read_text(encoding="utf-8"))
            self.assertTrue(0 < state["offset"] < path.stat().st_size, state["offset"])   # 앞부분까지는 남아 있다
            seen = []
            real2 = getattr(worker, fold)

            def watching(acc_or_last, events):
                seen.append(True)
                return real2(acc_or_last, events)

            with patch.object(worker, fold, watching):
                self.assertEqual(worker.scan_tokens(agent, path, cache, chunk_size=200), expected, agent)
            self.assertTrue(seen)

    def test_scan_never_holds_more_than_one_chunk_of_new_data(self):
        path = self.write("big.jsonl", [claude_line("m", 1, 1)] * 400)
        sizes = []
        real = worker._json_lines

        def spy(chunks):
            chunks = list(chunks)
            sizes.append(sum(len(c) for c in chunks))
            return real(chunks)

        with patch.object(worker, "_json_lines", spy):
            worker.scan_tokens("claude-code", path, chunk_size=1024)
        self.assertGreater(len(sizes), 10)
        self.assertLess(max(sizes), 1024 + 200)   # 청크 하나 + 잘린 줄 조각

    def test_cache_is_ignored_when_file_changed_underneath(self):
        cache = self.root / "cache"
        path = self.write("c.jsonl", [claude_line("m", 1, 1), claude_line("m", 2, 2)])
        worker.scan_tokens("claude-code", path, cache)
        # 같은 길이의 다른 내용으로 갈아끼움 → 서명이 달라 처음부터 다시 읽는다
        path.write_text(claude_line("m", 5, 5) + "\n" + claude_line("m", 6, 6) + "\n", encoding="utf-8")
        self.assertEqual(worker.scan_tokens("claude-code", path, cache), {"m": {"in": 11, "out": 11, "cr": 0, "cw": 0, "th": 0}})
        # 파일이 줄어도 마찬가지
        path.write_text(claude_line("m", 1, 1) + "\n", encoding="utf-8")
        self.assertEqual(worker.scan_tokens("claude-code", path, cache), {"m": {"in": 1, "out": 1, "cr": 0, "cw": 0, "th": 0}})

    def test_corrupt_cache_file_falls_back_to_full_scan(self):
        cache = self.root / "cache"
        path = self.write("c.jsonl", [claude_line("m", 1, 1)])
        worker.scan_tokens("claude-code", path, cache)
        for f in cache.glob("tokens-*.json"):
            f.write_text("{not json")
        self.assertEqual(worker.scan_tokens("claude-code", path, cache)["m"]["in"], 1)

    def test_claude_model_fallback_uses_last_non_synthetic_assistant(self):
        path = self.write("c.jsonl", [claude_line("old", 1, 1), claude_line("claude-new", 1, 1), claude_line("<synthetic>", 1, 1)])
        self.assertEqual(worker.tokens_detail("claude-code", path, "")["model"], "claude-new")
        self.assertEqual(worker.tokens_detail("claude-code", path, "from-hook")["model"], "from-hook")

    def test_tail_lines_matches_tail(self):
        path = self.write("t.jsonl", ["l%d" % i for i in range(500)])
        for count in (1, 60, 200, 500, 800):
            expected = subprocess.run(["tail", "-n", str(count), str(path)], capture_output=True, check=True).stdout.split(b"\n")[:-1]
            self.assertEqual(worker._tail_lines(path, count, block=64), expected, count)

    def test_cli_prints_ascii_json_for_pipe(self):
        path = self.write("c.jsonl", [claude_line("한글모델", 1, 2)])
        out = subprocess.run([sys.executable, str(ROOT / "collector/worker.py"), "tokens", "claude-code", str(path), "--detail"],
                             capture_output=True, text=True, check=True).stdout
        out.encode("ascii")   # 순수 ASCII
        self.assertEqual(json.loads(out)["cum"], {"한글모델": {"in": 1, "out": 2, "cr": 0, "cw": 0, "th": 0}})
        plain = subprocess.run([sys.executable, str(ROOT / "collector/worker.py"), "tokens", "claude-code", str(path)],
                               capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(plain), json.loads(out)["cum"])
        missing = subprocess.run([sys.executable, str(ROOT / "collector/worker.py"), "tokens", "claude-code", str(self.root / "no")],
                                 capture_output=True, text=True)
        self.assertEqual((missing.returncode, missing.stdout), (0, ""))


class WindowsBranchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_lock_uses_msvcrt_on_windows_and_reports_busy(self):
        fake = MagicMock()
        fake.LK_NBLCK = 2
        stream = (self.root / "lock").open("a")
        self.addCleanup(stream.close)
        with patch.dict(sys.modules, {"msvcrt": fake}), patch.object(sys, "platform", "win32"):
            self.assertTrue(worker._try_lock(stream))
            fake.locking.assert_called_once_with(stream.fileno(), 2, 1)
            fake.locking.side_effect = OSError(36, "locked")
            self.assertFalse(worker._try_lock(stream))

    def test_posix_lock_is_nonblocking_flock(self):
        if sys.platform == "win32":
            self.skipTest("POSIX 전용")
        first = (self.root / "lock").open("a")
        second = (self.root / "lock").open("a")
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        self.assertTrue(worker._try_lock(first))
        self.assertFalse(worker._try_lock(second))

    def test_atomic_json_skips_directory_fsync_on_windows(self):
        real_open = os.open
        opened = []

        def spy(path, flags, *a, **k):
            opened.append(str(path))
            return real_open(path, flags, *a, **k)

        target = self.root / "q" / "job.json"
        with patch.object(sys, "platform", "win32"), patch.object(os, "open", spy):
            worker.atomic_json(target, {"한글": 1})
        self.assertNotIn(str(target.parent), opened)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"한글": 1})
        worker.atomic_json(target, {"a": 1})   # 기본(POSIX) 경로는 그대로 디렉터리 fsync
        self.assertEqual(worker.read_json(target), {"a": 1})

    def test_atomic_json_does_not_restrict_directory_acl_on_windows(self):
        # Windows Python 3.13+의 mode=0o700은 "만든 주체만" ACL — 관리자 권한으로 만들면 일반 권한 훅·플러셔가
        # 큐를 못 읽는다(실기 실측). Windows는 상속(0o777), POSIX는 0o700 그대로.
        target = self.root / "pending" / "job.json"
        calls = []
        real_mkdir = Path.mkdir

        def spy(self_path, *a, **k):
            calls.append(k.get("mode"))
            return real_mkdir(self_path, *a, **k)

        with patch.object(sys, "platform", "win32"), patch.object(Path, "mkdir", spy):
            worker.atomic_json(target, {"a": 1})
        self.assertEqual(calls, [0o777])
        calls.clear()
        with patch.object(sys, "platform", "darwin"), patch.object(Path, "mkdir", spy):
            worker.atomic_json(self.root / "q2" / "job.json", {"a": 1})
        self.assertEqual(calls, [0o700])

    def test_frontend_does_not_call_ps_on_windows(self):
        with patch.object(sys, "platform", "win32"), patch.object(worker.subprocess, "run", side_effect=AssertionError("ps 호출")):
            self.assertEqual(worker.frontend(), "cli")


class EnqueueHintTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        directory = self.root / "madison"
        directory.mkdir()
        (directory / "env").write_text("MADISON_URL=http://127.0.0.1:9\nMADISON_TOKEN=t\n", encoding="utf-8")
        (directory / "version.json").write_text((ROOT / "collector/version.json").read_text())
        self.worker = worker.Worker(directory, user_root=self.root)

    def tearDown(self):
        self.temp.cleanup()

    def job(self):
        return json.loads(next(self.worker.queue.glob("*.json")).read_text(encoding="utf-8"))

    def clean_env(self):
        keep = {k: v for k, v in os.environ.items()
                if not k.startswith(("ANTHROPIC_", "CLAUDE_", "OPENAI_", "CODEX_"))}
        return patch.dict(os.environ, keep, clear=True)

    def test_caller_supplied_frontend_skips_detection(self):
        with patch.object(worker, "frontend", side_effect=AssertionError("판별 호출")), self.clean_env():
            self.worker.enqueue("claude-code", {"session_id": "s", "cwd": "C:\\u"}, client="app")
        self.assertEqual(self.job()["frontend"], "app")

    def test_account_hint_only_fills_in_when_rule_finds_nothing(self):
        with patch.object(worker, "frontend", return_value="cli"), self.clean_env():
            self.worker.enqueue("claude-code", {"session_id": "s"}, account_hint="Hint@Example.com")
        self.assertEqual(self.job().get("account"), "Hint@Example.com")
        for p in self.worker.queue.glob("*.json"):
            p.unlink()
        with patch.object(worker, "frontend", return_value="cli"), self.clean_env(), \
                patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "tok"}):
            self.worker.enqueue("claude-code", {"session_id": "s"}, account_hint="Hint@Example.com")
        self.assertTrue(self.job()["account"].startswith("api:"))   # 규칙이 찾은 값이 우선

    def test_cli_enqueue_reads_hint_from_environment(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "CLAUDE_"))}
        env["MADISON_ACCOUNT_HINT"] = "hint@example.com"
        env["HOME"] = env["USERPROFILE"] = str(self.root)   # 이 컴퓨터의 실제 로그인 정보가 계정 규칙에 잡히지 않게
        subprocess.run([sys.executable, str(ROOT / "collector/worker.py"), "enqueue", "claude-code", "--frontend", "auto",
                        "--mad-dir", str(self.root / "madison")],
                       input=json.dumps({"session_id": "s9", "cwd": "C:\\Users\\홍길동 테스트"}), text=True, env=env, check=True)
        job = self.job()
        self.assertEqual((job["frontend"], job["hook"]["session_id"]), ("auto", "s9"))
        self.assertEqual(job["hook"]["cwd"], "C:\\Users\\홍길동 테스트")
        # auto는 headless 규칙이라 힌트와 별개로 규칙이 계정을 못 찾으면 힌트를 쓴다
        self.assertEqual(job.get("account"), "hint@example.com")


if __name__ == "__main__":
    unittest.main()

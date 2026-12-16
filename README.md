<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.png">
    <img src="assets/logo-light.png" alt="MADISON" width="620">
  </picture>
</p>

<p align="center">
  <b>M</b>ulti-<b>A</b>gent &amp; <b>D</b>evice <b>I</b>ntegrated <b>S</b>upervision, <b>O</b>perations &amp; <b>N</b>etworking
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB.svg" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/platform-macOS%20%C2%B7%20Linux%20%C2%B7%20Windows(beta)-lightgrey.svg" alt="Platform">
</p>

<p align="center">English · <a href="README.ko.md">한국어</a></p>

---

A single-pane control console for AI coding-agent sessions spread across many
machines. If you run **Claude Code** and **Codex** on several Macs (and a
Windows box), MADISON collects each session's state through hooks and shows —
in one dashboard — what is running where, what is waiting on you, and what has
gone quiet. It also moves work between machines: hand a task off
with its context so you can continue it on another machine.

Sessions run **entirely on their own machines**. The hub receives only metadata and
short text snippets — status, an instruction excerpt used for the one-line summary,
model/effort, timestamps. Your code and files never leave the device.

## Why

Once you have four or five machines each running a couple of agents, you lose
track: which session is blocked on a permission prompt, which finished and is
waiting for your next instruction, which crashed and left a session dangling.
MADISON answers "what needs me right now?" across the whole fleet, and lets you
push a piece of work from one machine to another without walking over to it.

## Features

- **Live fleet view** — every session grouped by device, sorted so the things
  waiting on a human (permission prompts, idle-after-completion) float to the top.
- **Reliable liveness** — a session that crashes, sleeps, or drops its network is
  detected by a hub-side TTL, not just by an end-of-session hook that may never fire.
- **Task summaries** — each session's instruction is condensed to one line by a
  small model on the hub (never on the device, never in the hook's critical path).
  The latest instruction is what gets summarized, but a short follow-up ("go ahead",
  "commit and push") is read against the earlier instructions and the agent's replies in the same session.
  Agent notifications and messages from other sessions are not treated as human
  instructions, in summaries and reports alike.
- **Session traceability** — every session id is one click away and can be resumed
  on its machine with `claude --resume <id>` or `codex resume <id>`.
- **Session names** — the name you give a Claude Code session with `/rename` (or its
  auto-generated title, including the desktop app's) and the Codex thread name show up on
  the session card and in the attention list.
- **Handoff** — carry a task's context (handoff doc + change diffs, hub-carried,
  no commit or push) to another machine; the target gets a desktop notification
  (macOS) and every new session there is briefed until you `/pickup` — in Claude
  Code or Codex, whichever you prefer.
- **History** — devices, sessions, handoffs, and the raw event log, each
  filterable, behind tabs. The tasks and automation tabs are also searchable across
  every turn's prompt and reply summary, not just a session's latest one, so work
  done midway through a long session still leads you back to it; the handoffs tab
  searches summaries and handoff documents.
- **Daily/weekly/monthly reports** — the hub condenses each period's work into
  a PM/owner-oriented report markdown (grouped by service, nested bullets) you
  can paste into Notion — the longer the period, the more it synthesizes
  instead of listing. The daily report reads the day as session flows
  (instruction → response pairs; background-task notifications contribute their
  title and a log excerpt as context) with the previous day's topics and its
  still-in-progress details as continuity, so a follow-up question — or an
  overnight batch's notification — lands under the task it belongs to instead
  of surfacing under an internal automation label. On label-only days the
  writer searches its own past reports for what that label meant (the report
  archive doubles as its memory; no separate store), and a validator catches
  label-derived task names and has them renamed. Nothing is truncated — an
  oversized session is condensed first instead of cut. Weekly and monthly
  reports are synthesized from the stored daily reports, not from raw logs, and
  kept meeting-short — one-line `task; what changed → status` items, at most one
  detail level, line length and item counts capped by the validator (the
  monthly one tighter than a single week). Top-level grouping uses a service
  registry the writer maintains itself (seeded from `.env`, see below), an item
  is filed under the service it is *about* — a hub bug you hit while another
  repo was open lands under the hub, not that repo — and every report passes a
  deterministic validator before it is stored. Regenerated on a cron schedule
  only when something changed, in a separate worker process, or on demand; a
  failed generation never overwrites a good report.
  Plus usage metrics: turns, sessions, active hours, per-service, per-project and
  hourly distributions, and a 52-week streak grid with month labels (scrolls
  horizontally, lands on the most recent week).
- **Subscription usage** — the overview shows Claude Code and Codex rate-limit
  windows (5-hour, weekly, reset credits) with bars and warning colors; the hub
  reads them itself from the providers' own endpoints (see Security model).
  Overview cards show the age of the last successful read and refresh status on one line.
  Hover over it for the exact read time and any failure reason.
  After a Claude usage 429, retries wait for the longer of the server's `Retry-After`
  and the current poll interval. Without a valid header, the poll interval is used.
  Claude's plan name comes from the account profile (`plan_display_name`), so a
  provider-side rename shows up without re-login (within an hour — the profile
  is cached). Both tiles show reset credits above the usage-credit balance,
  with Claude's weekly and Fable resets listed separately. Hover over a reset row
  to see that kind's available expiry timestamps in Korea time;
  credits expiring together are grouped. Claude's usage-credit balance also
  shows its on/off state and next expiry. The overview tiles leave the credit row
  out when the balance is zero (unlimited still shows); the usage tab's charts
  show it even at zero. Claude reset details are requested
  through usage's `cedar_ember` field using the installed CLI version.
  Unavailable counts or expiry details are not treated as zero or unlimited validity.
  Plan changes (e.g. Team → Pro) are recorded and marked on the usage tab's
  history chart, since windows and quotas differ between plans. Plan-change markers
  and their legend use the same orange as the 70% usage tier. Each chart's upper-right
  corner also shows current reset credits by kind with violet credit squares and
  expiry tooltips, followed by the usage-credit balance, updated alongside the
  overview tiles.
  The gauges are **for the accounts signed in on the hub machine** — limits are
  per-account, so consumption from every device on that account is already
  included, while an account not signed in on the hub never appears in any gauge.
  The hub reads only dedicated sign-in folders in its home directory —
  `~/.claude-<name>` for Claude and `~/.codex-<name>` for Codex — never the default
  `~/.claude` / `~/.codex` that the hub machine itself works with, so switching
  accounts there with `/login` leaves the gauges alone. Every signed-in folder becomes
  one overview tile and one usage-tab limit chart (ordered by folder name), picked up
  on the next poll without a restart; signing out or deleting the folder removes it.
  Tiles are titled with the provider logo, the part of the account's email before
  `@` and the plan, charts with `Claude · <name> · <plan>`; hovering the name shows
  the full email, and the folder name stands in until the email is known. Two folders
  signed in to the same account share one chart. A folder signed in for API billing
  (Console login or API key) has no subscription limits, so its tile just says so and
  nothing is collected. When a Claude access token expires (every 8 hours) the hub
  runs `claude -p` once under that folder so Claude Code refreshes it (costing one
  short model call). If a Codex usage read is rejected because authentication has expired,
  the hub asks the same slot's `codex app-server` to refresh its token once, then retries
  the usage read without a model call. Failed refreshes keep the last values and retry
  after five minutes; expired sign-ins show a login prompt. Using Claude Code does not extend the sign-in itself, so a tile
  shows the days left from 7 days before the sign-in ends and asks for a new login
  once it has ended. A provider with no signed-in folder gets its gauge and limit
  chart hidden rather than left empty. A folder whose read fails keeps its last values
  and shows the error with the login command to run; there is no fallback source.
  Limit history is stored per account email.
- **Antigravity** — macOS/Linux collectors track CLI sessions, prompts, completed
  turns, model names, and per-model input/output/cache tokens. The dashboard uses
  the Antigravity logo and `#33a752`. Hooks live in `~/.gemini/config/hooks.json`
  under a named MADISON entry; existing hooks are preserved. `PreInvocation`
  repeats within a turn, so transcript user-step identity prevents duplicate
  prompts. `Stop` means turn completion; CLI process exit is tracked separately
  using its PID and start time. A session whose `agy` process was never identified
  is recorded as ended (`owner_unknown_idle`) after an hour without hooks
  between turns.
  The provider has no approval-request or session-end
  hook. MADISON observes `PostToolUse` without installing a `PreToolUse` policy
  hook, so it does not change tool permissions. Approval waiting cannot be shown
  as a distinct state. The transcript includes thinking in output but does not
  provide a separate thinking-token count; it is not estimated.
  For quota cards, sign in with `agy` on the hub and set `USAGE_ANTIGRAVITY=1`.
  The hub runs **`agy usage --json`** (agy 1.5.22+) every 180 seconds by default,
  converting each returned model group's remaining fraction to percent used.
  Reset times and available weekly/five-hour windows come from the response;
  absent credit fields are not invented. On macOS, the hub also reads the current
  account's plan display name from AI Code's read-only `fetchLicenses` endpoint
  using the CLI's keychain credential. A failed plan lookup does not stop quota
  collection. These reads perform no model turn. They follow the hub user's
  current Antigravity login, unlike the separate
  Claude/Codex folders. Account identity comes from Antigravity's own credential
  metadata, not the older Gemini CLI account file. Known accounts get separate
  limit histories; unknown accounts get live values without an attributed history.
  Read failures retain the last successful values and show their age.
  Native Windows collection is not yet supported for Antigravity.
- **Usage tab — token accounting & limit history** — collectors attach cumulative
  per-session token counts (input / output / cache read / cache write / thinking,
  per model, parsed from the agents' local transcripts) to turn events; the hub
  folds them into a per-hour and a per-day ledger (× device × project × model) kept
  forever, and records every rate-limit percentage change. Both ledgers come from
  the same write path. Only what the one-time hourly fill cannot restore (worker
  calls older than the 30-day retention, transcript backfill) exists in the daily
  ledger alone; the 1- and 7-day views read the hourly ledger as a true rolling
  window over recent hours only, so they are unaffected, and longer ranges read the
  daily one. Whether a session counts as automation is decided once, on the
  session itself, and the ledgers just record it. The hub's own LLM calls
  (summaries, reports) are recorded as automation under the project `madison`,
  not under the name of their scratch working directory.
  Token rows are also stored per account: the collector reads which sign-in the
  session uses from that device's `.claude.json` / `auth.json` (no network) — the
  email for a subscription, `api:<organization>` for a Console login (no plan type and
  non-subscription billing such as `prepaid` in `.claude.json`),
  `api:<8 hex digits>` (a hash, never the key itself) for an API key, and
  `api:bedrock` / `api:vertex` / `api:foundry` — and every view sums the accounts.
  Rows from collectors older than 2026.11.26.1, from hermes, and from before the
  update keep an unknown account. Two sign-ins sharing one email (for example a
  personal plan and a team organization) count as one account, and `apiKeyHelper`
  or a Codex login kept in the system keyring is not recognized.
  The tab charts limit windows over
  time (step lines), one token stack per agent (hourly for 1 and 7 days, daily
  beyond; cache, input, output and thinking in a single stack), and breakdowns
  by service / project / model /
  device / agent / session, filterable by period, agent, device, and
  automation. A one-time script backfills history from transcripts still on
  disk (daily ledger only).
- **Configurable hub LLM** — a settings tab picks the provider (Claude Code or
  Codex), model, and reasoning effort separately for task summaries, session
  digests, and report generation, with model lists pulled live from the CLIs
  installed on the hub. Every call is logged (`llm_runs`).
- **Agent + surface aware** — tells `CLAUDE CODE` / `CLAUDE APP` / `CODEX CLI` /
  `CODEX APP` sessions apart, and separates automated headless runs (cron/launchd)
  into their own tab.
- **Local-first & metadata-only** — no dependence on any vendor's remote/cloud
  session infrastructure; the hub is yours.

## Architecture

```mermaid
flowchart LR
    subgraph dev["each device — sessions stay local"]
        hooks["Claude Code global hooks<br/>Codex lifecycle hooks"]
        rep["report.sh<br/>fire-and-forget · 2s timeout · spooled"]
        hooks --> rep
    end
    rep -->|"HTTP(S) · LAN-direct or tunnel"| api
    subgraph hub["hub — one always-on machine"]
        api["FastAPI + SQLite (one file)<br/>enroll · events · state (fold + TTL)<br/>handoffs · reports"]
        dash["dashboard — GET /"]
        api --> dash
    end
```

- **Collector** (per device): global hooks call `report.sh`, which POSTs event
  metadata to the hub with a 2-second timeout and spools to disk on failure. It is
  written to never block or slow a session (always `exit 0`).
- **Hub** (one machine): a single FastAPI process serves both the JSON API and the
  dashboard, backed by one SQLite file. Runs under launchd (stubs included), or any
  supervisor (systemd, etc.) on Linux. Report generation runs in short-lived worker
  processes it launches, so the hub itself can restart at any time.
- **Dashboard**: a single self-contained HTML page that polls `/api/state` every
  five seconds.

Because sessions are local and the collector is one-way and best-effort, the hub
can be down or restarting with **zero effect** on any running session — events
spool and resend when it returns.

## How liveness works

An end-of-session hook can't be trusted (crashes, sleep, killed terminals never
fire it). So MADISON uses two signals: tool-use hooks emit a throttled heartbeat
while a session works, and the hub marks a *working* session **unconfirmed**
after 15 minutes of silence. Sessions that are legitimately idle (waiting on you)
are never demoted by the timer — only genuinely silent *working* sessions are.
Headless sessions (`claude -p`, cron jobs) have nobody to wait for, so the same
timer applies to them in every state until they end.

## Agent support

| Surface | Coverage |
|---|---|
| Claude Code — terminal CLI, desktop app, IDE | **Full** — the same global hooks fire regardless of front-end |
| Codex — CLI/TUI, desktop | **Full** — global lifecycle hooks collect session, turn, tool, and approval events. A few hosted tools such as WebSearch do not pass through local tool hooks and therefore do not emit per-tool heartbeats |
| Antigravity — CLI/TUI, headless CLI (macOS/Linux) | Session and turn tracking, model/token accounting, process-exit detection, quota cards. No dedicated approval-wait signal. Desktop/IDE lifecycle and native Windows collection are not yet verified |
| hermes — Telegram/Discord and other messengers, local CLI/TUI, cron | **Full** — a reporter plugin (`collector/hermes/`) rides hermes' plugin bus, which loads in every hermes process (gateway and CLI alike), collecting session, turn, approval, and delegation events. Prompts, responses, and tokens are enriched from hermes' own state DB |
| Cloud chats / web tasks (claude.ai, ChatGPT, Codex web) | Out of scope — no local footprint to hook |

## Quick start

**Requirements:** Python 3.11+, `jq`, git. macOS/Linux for the hub.

### 1. Run the hub (on your always-on machine)

```bash
git clone https://github.com/hierrr/madison.git
cd madison
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env      # then edit: set ENROLL_SECRET, and hostnames if exposing via a tunnel
.venv/bin/python -m server
```

The hub listens on `127.0.0.1:16000`. On the same machine, open
<http://127.0.0.1:16000>. To reach it from other machines there are two setups.
**LAN is the default** — add a tunnel only if some device must reach the hub
from outside your network:

- **LAN** (default — no tunnel): set `HOST=0.0.0.0` and leave the tunnel keys empty.
  Collectors report straight to `http://<hub-ip>:16000` with their device tokens;
  onboard with `--hub http://<hub-ip>:16000`. The dashboard stays closed to plain
  LAN requests (a 401 is expected) — open it on the hub machine itself, or from
  another machine via SSH port-forwarding (`ssh -L 16000:127.0.0.1:16000 hub`,
  then <http://127.0.0.1:16000>), which the hub sees as loopback and therefore
  admin. Traffic is plain HTTP, so use this only on a network you trust;
  `IP_ALLOWLIST` can additionally pin each device token to an IP.
- **Tunnel** (optional — internet access): put the hub behind a tunnel — e.g.
  Cloudflare Tunnel, which is what the `.env` hostnames and `CF_ACCESS_*` keys
  are for — with a human dashboard host protected by SSO and a machine API host
  authenticated by per-device tokens. See `.env.example`. A tunnel does not
  replace the LAN path: devices on the same network as the hub should keep
  reporting to the LAN address; the tunnel host is for the ones outside.

Either way it is the same single process and port — roles are told apart by the
credentials on each request (device token vs admin), not by the route.

For a persistent service, register a LaunchAgent that runs `scripts/launchd/madison-hub`
(which execs `scripts/_launchd_wrapper.sh` → the venv). The stub's filename becomes the
login-item display name.

For the subscription-limit gauges, sign the hub in to each account under a folder of its
own, from a terminal in the hub's GUI session (e.g. Screen Sharing) — on macOS the first
read may pop a one-time Keychain access dialog; allow it there. The hub does not read its
default login (`~/.claude`, `~/.codex`), so sign the main account in under a folder too.
Without any folder, everything else works normally and the gauges simply stay hidden.

```bash
CLAUDE_CONFIG_DIR=~/.claude-<account> claude auth login --claudeai --email <account email>
CLAUDE_CONFIG_DIR=~/.claude-<account> claude auth status --text   # check the email and Sign-in ends
mkdir -p ~/.codex-<account>                                       # codex refuses a CODEX_HOME that does not exist
CODEX_HOME=~/.codex-<account> codex login --device-auth            # a device code, works over SSH
```

Name each folder after its account (for example `~/.claude-alice` for alice@example.com) and
repeat for every account, the main one included; no `.env` entry or restart is needed, and
tiles are ordered by folder name. A Claude folder counts once its `.claude.json` holds the
signed-in account, a Codex folder once it has `auth.json`. Codex keeps its own runtime per
`CODEX_HOME`, so each Codex folder takes about 550 MB and runs a small background daemon once
signed in. Over SSH a locked Keychain makes Claude Code store the
login in that folder's `.credentials.json` instead; the hub reads either place. If the
browser is already signed in to claude.ai as another account, that account may get
authorized instead — open the sign-in URL shown in the terminal in a private window on the
same machine. When the sign-in ends, run the same login command again. These folders are for
the hub only: to work under another account on any machine, use `/login` in the default
login — sessions started with a different `CLAUDE_CONFIG_DIR` / `CODEX_HOME` have no MADISON
hooks and are not collected.

To remove an account from the hub, sign that folder out or delete it:

```bash
CLAUDE_CONFIG_DIR=~/.claude-<account> claude auth logout
CODEX_HOME=~/.codex-<account> codex logout
```

API-billed accounts need no hub folder. A Console login (`claude auth login --console`) has no
subscription limits and its credit balance cannot be read (the balance endpoint is
subscription-only), so a hub folder for it only shows `api:<organization>` with a note. Claude
Code keeps the Console login in the machine-wide `~/.config/anthropic` profile rather than in
the folder, so signing in to Console from any folder replaces it. An API key set through
`ANTHROPIC_API_KEY` needs nothing on the hub. Either way, tokens used on each device are recorded
as `api:<organization>` or `api:<8 hex digits>` once that device's collector is updated.

### 2. Onboard a device

Zero-touch: the hub serves its own installer. On each machine, run — or just ask
that machine's agent to run it for you:

```bash
curl -fsSL http://<hub-ip>:16000/install.sh | bash -s -- \
  --name studio --secret <ENROLL_SECRET> --hub http://<hub-ip>:16000
# Claude Code + Codex, plus Antigravity when installed. Opt out with --no-codex / --no-antigravity.
```

`--hub` is the address this device will report to from then on, and the
installer **requires it on a first install** — it never falls back to a tunnel
host on its own. Prefer the LAN address; pass the tunnel host
(`--hub https://madison-api.example.com`) only for a device that reports from
outside your network — a laptop that leaves the building, say. When you hand
the install command to the machine's agent, spell out the `--hub` value; even
if you don't, the installer's error text and post-install summary steer the
agent to prefer the LAN address and to ask you when it is unclear whether the
device stays on the hub's network. After installing, the summary states which
path the device reports over (LAN-direct or tunnel) and how to switch:
re-running with a different `--hub` swaps the address and keeps the device
token.

This registers the device (a long-lived token, hashed on the server), merges global
hooks for both Claude Code and Codex with any hooks already present, and schedules
the spool flusher. If an older Madison Codex `notify` + 60-second watcher install is
present, the installer restores the user's original `notify` and removes the old
collector path. Open `/hooks` in Codex after installation to review and trust the
new command hooks. Restart any already-open Claude Code and Codex sessions. Rotate
`ENROLL_SECRET` once the whole fleet is enrolled.

If Antigravity CLI is installed, the macOS/Linux installer also merges its
MADISON hooks into `~/.gemini/config/hooks.json`. Restart existing Antigravity
sessions after installation. Its adapter queues events locally and the existing
flusher delivers them to the hub.

After upgrading the hub, rerun the installer on each enrolled machine to refresh
the collector and the installed agents' handoff skills. The device token is kept, so no
name or enrollment secret is needed:

```bash
source ~/.claude/madison/env
curl -fsSL "$MADISON_URL/install.sh" | bash
```

The hub accepts old and new collectors together, so devices can upgrade later.
The **Devices** tab shows each collector version. Reconciliation results are not
shown in the dashboard; query them through the API below.

Starting with collector `2026.11.04.1`, macOS Claude and Codex shutdown hooks
persist a small job in `~/.claude/madison/pending/`. A launchd worker sends the end
event promptly and reconciles final token usage separately. Failed jobs survive
process exit and retry every five minutes. Claude's hook timeout is ten seconds;
Codex retains its three-second maximum.

Collector `2026.11.04.2` identifies requests as `MADISON-Collector/<version>` to
fix Cloudflare `403 / error code: 1010` responses to Python's default user agent.
Affected devices should rerun the installer above, then run
`python3 ~/.claude/madison/worker.py run` to resume queued work. Queues and audit
checkpoints are preserved; completed audits do not need a full rescan. Release
checks must exercise the Python worker's GET and POST requests through the
actual tunnel URL as well as the local hub address.

An upgrade schedules one local usage audit per audit revision. Session counters
are compared with hub baselines; only verified missing usage is added to its
original hour and day. Session status and turn counts are unchanged. Repeated
uploads and delayed older events cannot count a correction twice. Last-session
Claude cache values and the Codex local database provide supporting evidence;
missing, active, incomplete, or conflicting records are reported for review,
not automatically reconstructed. Conversation text and local paths are not
uploaded through the reconciliation API. Deleted historical data cannot always
be recovered.

Reconciliation remains available permanently, but full scans are not periodic.
To explicitly run another audit and inspect this device's results:

```bash
python3 ~/.claude/madison/worker.py audit
source ~/.claude/madison/env
curl -fsS -H "Authorization: Bearer $MADISON_TOKEN" "$MADISON_URL/api/collector/status"
curl -fsS -H "Authorization: Bearer $MADISON_TOKEN" "$MADISON_URL/api/collector/results"
```

Linux deployments must schedule `worker.py run` with cron/systemd as the installer
indicates. Windows collectors remain compatible through the existing event path;
this macOS queue and automatic audit rollout does not migrate them.

### hermes collector (optional)

On a machine that runs hermes, drop in the reporter plugin to track hermes sessions on
the same dashboard. It is a pure drop-in — no hermes source is modified.

```bash
cp -r collector/hermes ~/.hermes/plugins/madison
cp collector/hermes/env.example ~/.hermes/plugins/madison/env
# fill in the hub URL and this device's token (same values as ~/.claude/madison/env)
```

Enable the plugin in `~/.hermes/config.yaml` (`plugins:` → `enabled: [madison]`) and restart
the gateway. Messenger (Telegram/Discord/…), local CLI, and cron sessions then appear as the
device's `agent: hermes` sessions; pending approval buttons light up the red approval queue,
and delegations feed the subagent counter. hermes' automatic session resets fire no hook, so
the reporter detects endings with a 60-second sweep and synthesizes an end for sessions idle
longer than 24 hours.

Re-running the collector installer (`collector/install.sh`) updates the code files of an
already-installed plugin (`env` and runtime state are kept) and reloads it in the running
gateway if it is enabled. The first install stays manual, as above.

### Windows (beta)

Windows collectors ship as PowerShell scripts (`collector/install.ps1`, `report.ps1`) using
the Task Scheduler instead of launchd — **validated so far on one real machine (Windows 10 21H1, PowerShell 5.1, Python 3.14), still beta**. They run on the
stock **Windows PowerShell 5.1** (PowerShell 7 is not required). Token accounting, the
shutdown queue, and usage reconciliation reuse the same `worker.py` as macOS, so the machine
needs a **real Python 3.8+** (python.org installer, "all users" + "add to PATH"; the Microsoft
Store `python.exe` alias in `%LOCALAPPDATA%\Microsoft\WindowsApps` is not a Python and is
skipped). Without Python the collector still reports session states, but token accounting
and reconciliation stay off and the installer says so.

Hand the machine's own agent the install command and let it wire up the hooks:

```powershell
irm https://<hub-api-host>/install.ps1 -OutFile install.ps1
$env:MADISON_ENROLL_SECRET = "<ENROLL_SECRET>"      # keeps the secret out of the command line
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Name office-pc -Hub https://<hub-api-host>
```

The installer merges the hooks (including `SubagentStop`) into
`%USERPROFILE%\.claude\settings.json` and `%USERPROFILE%\.codex\hooks.json` (`-NoCodex` to
skip Codex), installs the `/handoff`·`/pickup` skills for Claude Code and Codex (they carry a
PowerShell fallback, so `jq` is not required), stores the Python path in
`%USERPROFILE%\.claude\madison\env` (`MADISON_PYTHON`), reports the installed version through
`worker.py installed`, and registers a 5-minute flusher task (`\MADISON\madison-flush`) that
runs `worker.py run`, flushes the spool, and raises a toast for new handoffs. The hub binds
`127.0.0.1` by default, so a Windows device normally reports through the tunnel host.
Hook commands use forward-slash paths in quotes; JSON files are written as UTF-8 without BOM,
event payloads and the spool are pure ASCII (non-ASCII escaped), and hook input is read as
UTF-8, so Korean user names and prompts survive the Windows code pages. If you run Claude
Code inside **WSL**, use the regular Linux `install.sh` instead — that path is fully
supported, not beta.

| | macOS / Linux | Windows (beta) |
|---|---|---|
| Hook script | `report.sh` (needs `jq`, `python3`) | `report.ps1` (PowerShell 5.1) + `worker.py` (Python 3.8+) |
| Session states, prompts, tools, approvals, idle | yes | yes |
| Handoff injection at session start, `/handoff`·`/pickup` | yes | yes (skills carry a PowerShell path) |
| Handoff notification | `osascript` banner | toast via the Windows PowerShell AppUserModelID |
| Session tokens (`detail.tokens`) at turn end | `jq` full scan per turn | `worker.py tokens` (same result, incremental offset cache) — Python only |
| Session end | `worker.py enqueue` → launchd flusher | same; falls back to a spool-first minimal event if the worker is missing or slow |
| Usage reconciliation / audit / installed report | `worker.py` | same `worker.py` — Python only |
| Background subagent/shell counters | start `+1` and snapshot sync | same |
| Spool cap | 5,000 lines | 5,000 lines |
| Flusher | launchd (`WatchPaths` + 5 min) | Task Scheduler, 5 min (no file watch — shutdown events can take up to 5 min) |
| Model/effort fallback from the transcript | every event | at turn end only (the hook runs Python only there) |
| Antigravity | yes | no (use WSL `install.sh`) |

## Moving work between machines

- **Handoff** (human continues): `/handoff <device>` writes a handoff doc and
  extracts diffs of your uncommitted work (stashes and submodules included), then
  queues both on the hub — no commit or push needed. Work sitting on unpushed
  commits, oversized, or binary changes fall back to a pushed `wip/` branch. The
  target machine shows a desktop notification (macOS, within its 5-minute poll), and any
  new session for that repo — Claude Code or Codex — is briefed at start. Nothing
  is consumed by notifications: `/pickup` reads only *pending* handoffs and marks
  each one *delivered* after reading and summarizing its contents. Receipt does
  not require approval to start work. When authorized follow-up work begins, it
  becomes *in_progress*; any required diffs are applied with `git apply -3`.
  Finished work becomes *done*, and cancelled work becomes *cancelled*.

## Service registry (report top-level names)

Reports group work by *service*, not by repository. The set of service names lives in the hub
database (`services`, `project_map`) and is maintained by the report writer itself — there is no
settings UI for it:

- Each daily report is **one structured LLM call** returning `{markdown, assignments, proposals}`.
  Top-level bullets must be names from the registry; when the writer needs a new one it returns a
  proposal with evidence and the hub registers it (guards: repository/directory names, excluded names
  and names a person previously rejected are refused; at most 3 per day).
- **Project → service map** with a *strength*: `strong` for product repositories, `weak` for scratch
  directories whose work is filed under whatever service it is really about. An unmapped repository (one
  with a git remote) is its own project: its work, including repository chores such as initial setup,
  branch rules, permissions or deployment wiring, stays under the project name instead of a hosting/ops
  service, which is meant for work spanning several repositories or machines. An unmapped project is
  learned as a weak mapping only when its sessions land on a service registered for it in the same run —
  one day's placement under an existing service never hardens into the default.
- A deterministic validator checks the markdown (allowed top-level names, indentation, no headers, no
  truncation/meta phrases, no excluded names); violations trigger one repair call and anything left is
  shown as *검토 필요* on the report.
- Per-session assignments (service, task, why) and human corrections are stored; corrections made via
  the API (`POST /api/report/relabel`) are fed to later runs as precedents, outrank the writer's cues and
  do not expire. Weekly and monthly summaries keep the placement of the daily reports.

`REPORT_SERVICE_MAP` / `REPORT_KNOWN_SERVICES` / `REPORT_WEAK_PROJECTS` in `.env` seed an empty registry
once. Adjust the registry through the admin API when needed (`/api/services`, `/api/project-map`,
`/api/services/export` for a backup in `.env` format) — for example by asking an agent on the hub machine.
The last 5 generated versions of each report are kept (`report_versions`, restorable with
`POST /api/report/restore`).

## Security model

- **Session transcripts never leave the device.** The hub stores metadata and short
  truncated excerpts only — up to ~600 chars of an instruction (for the summary),
  up to 2,000 chars of the final reply of a turn (head 1,500 + tail 500 when longer —
  the report writer needs the conclusion and the next steps, not the middle), ≤200 chars of a
  permission message, and path-level metadata: the repository name, branch, git remote URL and
  the working directory's path inside the repository. No file contents. The one deliberate exception is
  handoffs: `/handoff` uploads its doc and change diffs to the hub by explicit user
  action (capped at 64KB / 1MB).
- **Three request classes:** device (bearer token), admin (loopback on the hub
  machine, or an SSO-verified dashboard), and enrollment (a shared secret, meant to
  be rotated). Loopback alone is *not* trusted as admin behind a tunnel — CF headers
  are checked so a proxied internet request can't impersonate local.
- **Report generation runs in a separate worker process** (`python -m server.genworker`), so restarting or
  redeploying the hub never loses an in-flight LLM call; the hub only launches workers and shows their state
  (`report_jobs`). One worker at a time.
- **Subscription gauges only make read-only calls.** The hub reads the account profile (plan name) and the
  usage-credit balance with the same OAuth token it uses for the usage endpoint; the token and the
  organization id stay in memory and are never logged or stored.
- **Hub LLM calls are isolated.** `claude -p` runs with `--safe-mode --tools "" --no-session-persistence
  --disable-slash-commands` (codex: `--ephemeral -s read-only`) from a non-repository directory, so the
  user's CLAUDE.md, plugins, hooks, MCP servers and skills never reach the summarizer or the report
  writer, and no session transcripts are written. Every call is logged to `llm_runs` (site, model,
  duration, exit code) and readable via `GET /api/llm-runs`.
- **State-changing endpoints are CSRF-guarded** (`Sec-Fetch-Site`), so a random web
  page open on the hub machine can't drive the hub.
- **Admin (dashboard) access** is granted to loopback connections on the hub
  machine — which is what SSH port-forwarding uses — and to requests carrying a
  verified Cloudflare Access JWT. An authenticating reverse proxy running on the
  hub machine works as a third path: the hub trusts loopback, so the proxy must
  enforce the login itself. The API side always authenticates devices by token,
  independent of transport.

## Uninstall

The installer touches global state, so here is how to undo it on a device (macOS).
Exit Antigravity CLI sessions first; their process observer exits when no tracked
CLI remains. Remove the `madison` entry from `~/.gemini/config/hooks.json` before
deleting the adapter, preserving other named hooks.

```bash
# 1. Stop the launchd jobs
launchctl bootout "gui/$(id -u)/dev.madison.flush" 2>/dev/null
rm -f ~/Library/LaunchAgents/dev.madison.*.plist

# 2. Remove the collector and installed skills
rm -rf ~/.claude/madison ~/.claude/skills/handoff ~/.claude/skills/pickup \
       ~/.codex/skills/handoff ~/.codex/skills/pickup \
       ~/.gemini/config/skills/handoff ~/.gemini/config/skills/pickup

# 3. Restore hook config from the backups the installer made
#    (settings.json.bak-madison-*, hooks.json.bak-madison-*, and config.toml backups
#    when migrating the old collector), or remove MADISON entries from
#    ~/.claude/settings.json and ~/.codex/hooks.json by hand.
```

Then revoke the device from the dashboard's **Devices** tab so its token stops being accepted.

## Configuration (`.env`)

| Key | Default | Meaning |
|---|---|---|
| `HOST` / `PORT` | `127.0.0.1` / `16000` | Hub bind address |
| `DB_PATH` | `data/madison.db` | SQLite file |
| `ENROLL_SECRET` | — | Shared secret for device enrollment; clear/rotate after onboarding |
| `DASHBOARD_HOST` / `API_HOST` | `madison.example.com` / `madison-api.example.com` | Tunnel setups only — human vs machine hostname (the hub itself checks only `API_HOST`, to limit that host to `/api/*` and installer paths) |
| `CF_ACCESS_TEAM_DOMAIN` / `CF_ACCESS_AUD` | — | Tunnel setups only — Cloudflare Access JWT verification for remote dashboard access; leave empty on a LAN-only hub |
| `TTL_STALE_MIN` | `15` | Minutes of silence before a working session (or any headless session) is *unconfirmed* |
| `DEVICE_ONLINE_MIN` | `10` | Minutes since last signal to still count a device online |
| `ENDED_HIDE_HOURS` | `24` | Hours before an ended session drops off the live view |
| `EVENT_RETENTION_DAYS` | `0` | Event log retention in days — `0` keeps events forever |
| `TASK_SUMMARY` | `1` | One-line summaries on the hub — needs the selected provider's CLI on the hub machine (else it falls back to a raw excerpt) |
| `TASK_SUMMARY_MODEL` / `TASK_SUMMARY_BIN` | Haiku / `~/.local/bin/claude` | Model and `claude` binary the summary worker calls |
| `CODEX_BIN` | auto-detected | `codex` binary for the Codex provider and the rate-limit poll (searches PATH, then the standalone install that `codex update` leaves at `~/.local/bin/codex`, then the newest nvm install) |
| `REPORT` | `1` | Daily/weekly/monthly work reports |
| `REPORT_MODEL` | `claude-sonnet-5` | Model for report generation |
| `DIGEST_MODEL` | `claude-sonnet-5` | Model that pre-compresses long sessions when a project block exceeds its budget — extraction work, so a cheaper model than the report model is fine |
| `LLM_TIMEOUT_SUMMARY` / `LLM_TIMEOUT_DIGEST` / `LLM_TIMEOUT_REPORT` | `90` / `300` / `900` | Per-site timeout (seconds) for hub LLM calls. A failed or timed-out call never overwrites a stored report — the failure is recorded and shown instead |
| `LLM_CWD` | `~/.madison/llm-cwd` | Working directory for hub LLM calls — outside any repository so the CLI sees no git context |
| `USAGE` / `USAGE_POLL_SEC` | `1` / `180` | Claude / Codex subscription-limit tiles on the overview. The hub reads them itself: Claude via the OAuth token Claude Code keeps in the macOS Keychain (read-only usage, profile and credit-balance endpoints — plan name from the profile's `plan_display_name`; token never stored), Codex via `codex app-server` RPC. `USAGE=0` hides the tiles. `USAGE_POLL_SEC` is the Claude read interval (seconds, min 60) |
| `USAGE_CODEX_POLL_SEC` | `60` | Codex read interval (seconds, min 30) — each read starts a short-lived `codex app-server`; kept separate because the Claude usage endpoint rate-limits (429) at faster cadences; after a failed read the hub waits 5 minutes before starting app-server again and keeps showing the last values meanwhile |
| `USAGE_ANTIGRAVITY` / `USAGE_ANTIGRAVITY_POLL_SEC` | `0` / `180` | Opt in to quota reads through the hub user's current Antigravity CLI login; requires `agy usage --json` (1.5.22+). The interval is in seconds, minimum 60 |
| `AGY_BIN` | Auto-detected | Antigravity CLI executable; searches PATH, then `~/.local/bin/agy` |
| `REPORT_DAILY_CRON` / `REPORT_WEEKLY_CRON` / `REPORT_MONTHLY_CRON` | `0 * * * *` / `15 */4 * * *` / `45 */8 * * *` | Local-time cron (5 fields) at which each report is regenerated — only if something changed since the last version. A brand-new day/week/month gets its first report immediately; a hub restart never triggers generation. Generation runs in a separate worker process |
| `REPORT_EXCLUDE_PROJECTS` | *(empty)* | Comma-separated projects to keep out of reports — drops the project's own sessions and masks its name wherever other projects' logs mention it (also when a Korean particle is attached). Add other names the work goes by as extra entries so they are masked too |
| `REPORT_SERVICE_MAP` | *(empty)* | Comma-separated `project=service` pairs setting each report's top-level grouping (e.g. `web=Acme, api=Acme`). Unmapped projects use their own name; projects with different service names are never merged |
| `REPORT_WEAK_PROJECTS` | *(empty)* | Comma-separated scratch directories (e.g. `dev,new-chat`) whose `REPORT_SERVICE_MAP` entry is only a *weak* default — the report writer moves their work to the service it is actually about |
| `REPORT_KNOWN_SERVICES` | *(empty)* | Semicolon-separated `service=hint` entries for services that have no project of their own — work done inside another service's repo, such as a monorepo. Listed in the report prompt with the hint so the model files those items under the right service (e.g. `Acme Pro=lives in the Acme monorepo, ap- prefixed screens, Billing menu`) |
| `IP_ALLOWLIST` | *(off)* | Optional `name:ip` list restricting device reporting |

LLM choices — provider, model, effort, and CLI paths — can also be changed in the
dashboard's **settings** tab; values saved there live on the hub and override the
`.env` defaults.

## Repository layout

| Path | What |
|---|---|
| `server/` | Hub — FastAPI + SQLite. `app.py` routes · `state.py` ingest/fold/TTL · `llm.py` CLI calls · `summary.py` task summaries · `report.py` report material/prompts/validator · `reporting.py` + `genworker.py` generation workers · `cron.py` schedule · `registry.py` service names · `usage.py` subscription limits |
| `dashboard/` | Single-file HTML dashboard + logo assets |
| `collector/` | Everything device-side — Claude/Codex hooks, `report.sh`, idempotent installer, `/handoff` · `/pickup` skills, Windows beta scripts |
| `scripts/` | launchd stubs (standard pattern) |
| `tests/` | Regression tests for the hub's state fold and the collector |
| `assets/` | Project logo |

## Status

The dashboard UI and AI-generated task summaries are currently Korean-only.

Built and running as a personal fleet console. Local Claude Code and Codex CLI/app
surfaces are collected through global hooks. The Windows collector remains beta
(validated on one Windows 10 machine only). Contributions welcome.

## License

[MIT](LICENSE) © hierrr

Dashboard icons are [Lucide](https://lucide.dev) (ISC); see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

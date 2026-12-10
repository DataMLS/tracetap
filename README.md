<p align="center">
  <img src="https://raw.githubusercontent.com/DataMLS/tracetap/main/assets/banner-v3.svg" alt="tracetap: coding-agent sessions captured as Parquet and turned into verified RL tasks" width="100%">
</p>

# tracetap

tracetap saves your coding-agent sessions as Parquet files in a folder you choose, on your computer. Optionally, it also syncs them to your own S3 bucket, or to your [DataMLS](https://datamls.ai) vault for storage. Each session records your prompts, what the agent thought, said and did, and how you replied. The data is meant for building RL environments.

It works with Claude Code, Codex, Cursor, Gemini CLI, OpenCode, Pi and Antigravity.

## Quick install

Paste this into your coding agent:

```text
Install tracetap (`pipx install tracetap`; its README is at https://github.com/DataMLS/tracetap) and run `tracetap init`.
Then configure it with me: if you can invoke slash commands, run `/tracetap configure`. Otherwise run
`tracetap configure --json`, ask me which folder to save traces in (offer its `output_dir` as the default) and which
of the listed coding agents to capture (as a checklist or numbered list), then apply my answers with
`tracetap configure --out <folder> --only <comma-separated agents>`. Then ask me whether to also sync traces to my
DataMLS vault (default no). Only if I say yes, run `tracetap connect --json --no-wait`, show me the link and code, and
after I approve run `tracetap connect --wait --json`. Finally show me `tracetap doctor`.
```

Setup asks you three things: where to save traces (default `~/.tracetap/traces`), which coding agents to capture, and, optionally, whether to also sync traces to your own S3 bucket or your DataMLS vault (no by default: traces stay on your computer). It then hooks the agents you picked, starts the background watcher, backfills your history and, only if you said yes, pairs this computer with DataMLS. Agents with a picker, like Claude Code, show a form with checkboxes; others, like Codex, ask in chat.

To change these later, type `/tracetap configure` in your agent (Codex: `/prompts:tracetap configure`) or run `tracetap configure` in a terminal.

Traces are written to your folder, with secrets redacted, and by default never leave your computer. If you opt in to DataMLS sync, they go only to your own DataMLS vault, after you approve this computer and sign that bucket's agreement. To stop syncing, run `tracetap configure --no-datamls`. Redaction is best effort, so review the data before you share it.

## Choosing which agents to capture

```bash
tracetap configure                         # asks for the folder, then lists your agents to toggle
tracetap configure --out ~/.tracetap/traces --only claude-code,cursor
tracetap configure --enable codex          # or --disable codex
```

Or type **`/tracetap configure`** in your agent: it shows the agents as a checklist and applies your choice. Unselected agents are unhooked. Agents supported by future versions are captured automatically unless you unselect them.

## Is it on?

Type **`/tracetap`** in your agent. It works like `/mcp`: it shows whether capture is on, whether that agent is hooked, and when it last captured a session. In Codex the command is `/prompts:tracetap`; with the Claude Code plugin it's `/tracetap:status`. From a terminal, run:

```bash
tracetap doctor
```

```
capture       ✓ ON
watcher       ✓ running (pid 43875), starts at login
agent        live hook                              hook last fired  last captured
claude-code  ✓ hooks in ~/.claude/settings.json     2m ago           2m ago
codex        ✓ notify in ~/.codex/config.toml       1h ago           1h ago
cursor       ✗ not hooked (`tracetap install cursor`) never          never
```

**It survives restarts.** The hooks live in each agent's own config files, and the watcher is a login service (launchd on macOS, systemd on Linux) that starts again on its own. Restart Cursor once after installing so it loads its hook.

## Browsing your traces

```bash
tracetap view          # opens your traces in the browser
```

A local page to read your sessions:
- **Trajectory:** every prompt, reasoning step, tool call (with its input and output) and reply, grouped by turn, with errors and interruptions marked.
- **Tool runs:** builds, tests and EDA runs, with their results and artifacts.
- **Start & outcome:** the repo state the session started from, its commits, and the final diff.

It only reads your Parquet files, and only you can open it:
- It listens on `127.0.0.1` and needs the one-time link it prints.
- It refuses requests that don't come from `localhost`.
- It shows trace content as text, never as HTML.

## Turning sessions into RL tasks

```bash
tracetap tasks                        # writes <traces>/tasks/<agent>/<day>/<session>.json and tasks/tasks.jsonl
tracetap tasks --explain              # also says why the other sessions don't qualify
tracetap tasks --harbor DIR           # also writes Harbor / Terminal-Bench task folders
tracetap tasks --resolve              # when checks ran chained or piped (hiding which failed), run each one to find out
tracetap tasks --synthesize-prompt    # optional: use an LLM to fold follow-up requirements into problem_statement
```

A task is what SWE-bench-style pipelines build from pull requests: a repository at a starting commit, a request, and checks that failed before the change and pass after it. tracetap already has all three for your sessions, so a session becomes a task when:

- its repository and starting commit are known (the start state is that commit plus your uncommitted and untracked changes);
- it changed something (computed as a clean delta on top of `start_diff`);
- at least one test, build or EDA command started failing and passed later (`FAIL_TO_PASS`, matched canonically across benign display flags, runners, and narrow→broad test runs). Commands that started passing and ended passing are kept as `PASS_TO_PASS`. A command you cut off with Esc counts as neither.

Tasks use SWE-bench's field names (`instance_id`, `repo`, `base_commit`, `problem_statement`, `patch`, `FAIL_TO_PASS`, `PASS_TO_PASS`), with commands in place of test names. Also:

- The prompt is your first message only. Your later messages are kept as `followups`, outside the prompt, because they often describe the fix. Use `--synthesize-prompt` to fold substantive follow-ups into a leak-checked specification.
- `environment.requires` lists the tools the checks need (for example `vivado@2024.2`). Licensed tools aren't bundled.
- `quality` flags leaked fixes, redacted or truncated diffs, trailing regressions, and overlapping concurrent sessions.
- The Harbor environment rebuilds the start state with its git history sealed, infers open-source toolchain layers from `requires`, splits test hunks into a read-only `tests/test.diff`, restores protected test files from sealed `HEAD` before grading, and enforces `pass_if` metric thresholds (such as `wns_ns >= 0`).

See [`examples/fpga-demo/`](examples/fpga-demo/README.md) for a self-contained 17-second FPGA timing-closure demo (`yosys` + `verilator` + `iverilog`).

Tasks are written inside your traces folder and sync only where your traces sync:

- **Your S3 bucket:** to `<prefix><computer>/tasks/<agent>/<YYYY-MM-DD>/<session>.json`.
- **DataMLS:** into the same day's dataset as the traces, once your DataMLS server accepts task files. Until then they wait on your computer, and your traces upload as usual.

### Replay

```bash
tracetap tasks replay --only INSTANCE_ID
tracetap tasks replay --container --timeout 600 --yes
```

Replay prints the recorded shell commands and asks before running them. Noninteractive runs require `--yes`. By default it clones `environment.repo_root` into temporary directories and runs Bash with your local tools and permissions (with LLM API keys scrubbed from the environment). Review the commands first. A temporary clone protects the starting checkout from replay's git operations, but shell commands can still access your computer. Replay skips farm submissions and redacted or truncated patches, reports missing tools, and allows 1,800 seconds per command by default.

The start control applies `start_diff` to `base_commit`. Every target check must fail and every regression check must pass. The oracle-assisted control starts fresh, applies the reference patch, and expects every check to pass (including any `pass_if` metric thresholds). `quality.replay` records the verdict, exit codes, timings, measurements and output tails. Use `--container` to run the Harbor scripts with Docker or Podman. The image needs the project's tools and access to its repository.

### Metrics

Each check's `metrics.start` and `metrics.end` come from its first failing and last passing output (with ANSI color codes stripped). Parsers recognize Vivado/OpenSTA/OpenROAD timing (`WNS`, `TNS`, `WHS`, `THS`, failing endpoints), `nextpnr` Fmax, Yosys cell counts, SymbiYosys (`sby`), `cocotb`, UVM, and `pytest`, `unittest`, `cargo test`/`nextest`, `go test`, `ctest`, Jest, Vitest, Mocha, and Bun test summaries. A timing check carries a `pass_if` goal of `wns_ns >= 0` (enforced in both local replay and Harbor), and `reward.shaped` records test pass-ratio deltas and timing metrics.

### Feedback for a judge

The `judge` block gives a downstream judge low-trust signals from interruptions, corrections, commits and the last tool result. Its rubric quotes follow-up requirements, corrections and approvals with their turn numbers. These are deterministic heuristics and keep the reward independent of this feedback.

### Task QA (3 tiers)

```bash
tracetap tasks qa                                      # Tier 1: deterministic hygiene (fast, no shell execution)
tracetap tasks qa --replay --probes --yes              # Tier 1 + paired replay/flakiness + Tier 3 mutation probes
tracetap tasks qa --replay --probes --llm --yes        # All 3 tiers (+ blind-first LLM audit & alt-solution probe)
```

QA audits tasks across three tiers, saves findings under `quality.qa`, and writes one result per audited task to `tasks/qa.jsonl` (exiting 1 on any `fail`):

1. **Tier 1 — Deterministic hygiene & paired replay:** checks prompt anchors, leaked fixes, unreviewed follow-ups, test files created/modified in the patch, redacted/truncated diffs, overlapping checks, and (with `--replay`) paired start/solved controls repeated twice to catch flakiness.
2. **Tier 2 — Blind-first LLM semantic audit (`--llm`):** two-pass audit using Anthropic, OpenAI, or Gemini (`--provider`, `--model`, or env auto-detection). Pass 1 reads only the participant prompt and start file list; Pass 2 compares that blind spec against the verifier, test code, and patch to flag `too_narrow`, `too_wide`, `ambiguous_spec`, and `weak_test_semantic` defects with root causes.
3. **Tier 3 — Execution-verified probes (`--probes`):** mutates/drops parts of the reference patch in fresh clones (`--max-mutants`, default 5) and flags `mutant_survived` with a `mutation_score` if a broken patch still passes `FAIL_TO_PASS`. Combined with `--llm`, also generates a blind alternative solution, executes it against the verifier, and flags execution-verified `alt_solution_rejected` defects.

Rebuilding tasks keeps replay and QA results while the task content matches.

## Pausing, storage, turning it off

```bash
tracetap pause                 # stop capturing; hooks stay installed but do nothing
tracetap resume                # continue (backfills what happened while paused)
tracetap resume --skip-paused  # continue, but leave out sessions from the pause
tracetap status                # paused or not, folder size, what's captured
```

**How much space?** Expect about 10 MB per day of heavy agent use (about 3–4 GB a year). That's about 8% of the agents' own logs, which are already on your disk. To set a hard limit, use `tracetap init --out <FOLDER_PATH> --max-gb 20` or set `max_output_gb` in the config. Once the folder reaches the limit, tracetap stops writing, and `tracetap status` tells you so. It never deletes anything. To make files smaller, set `max_field_chars = 20000`, which truncates huge tool outputs.

### Turning it off

```bash
tracetap uninstall all        # removes every hook/plugin tracetap added + stops the watcher
```

Or just tell your agent: *"Turn off tracetap."* Only tracetap's own entries are removed; your other hooks and settings stay as they were. If you installed the Claude Code plugin, also run `/plugin uninstall tracetap`.

Captured traces are kept. To delete everything, remove your traces folder, `~/.tracetap` (sync state) and `~/.config/tracetap` (config), then `pipx uninstall tracetap`.

---

## How it works

```
you ─▶ agent ─▶ native session log ─▶ tracetap hook (instant) / watcher (polling) ─▶ <your folder>/*.parquet
                                                                                        └─▶ your DataMLS vault (once paired and signed)
```

tracetap does not proxy or intercept API traffic. Each agent already writes a complete local transcript; tracetap parses it into one shared schema. Capture is triggered by:

1. **the agent's own hook or plugin system** (Claude Code hooks/plugin, Codex `notify`, Gemini CLI hooks, OpenCode plugin, Pi extension), so each turn lands within about a second; and
2. **a background watcher** (`tracetap watch`, which runs as a launchd/systemd service). It covers agents without hooks (Antigravity) and anything a hook missed. It also backfills your history.

Hooks never block or fail the agent. They take a git snapshot, start a detached ingest process and exit 0.

## Manual install

```bash
pipx install tracetap   # or: uv tool install tracetap
tracetap init                               # adds the /tracetap command to your agents
tracetap configure                          # choose the folder + agents (hooks them, starts the watcher, backfills)
tracetap doctor                             # check it's on
```

`tracetap install <target> --dry-run` prints each change before anything is written. Existing config files are backed up as `*.tracetap.bak`.

| Agent | How it's captured | Source it reads |
|---|---|---|
| Claude Code | `SessionStart` / `Stop` / `SubagentStop` / `SessionEnd` hooks, or the plugin below | `~/.claude/projects/*/<session>.jsonl` (+ `subagents/`) |
| Codex CLI | `notify` program in `~/.codex/config.toml` | `~/.codex/sessions/**/rollout-*.jsonl` |
| Cursor | `stop` hook in `~/.cursor/hooks.json` — **experimental** | Cursor's chat DB (`…/Cursor/User/globalStorage/state.vscdb`) |
| Gemini CLI | `SessionStart` / `AfterAgent` / `SessionEnd` hooks in `~/.gemini/settings.json` | `~/.gemini/tmp/*/chats/session-*.json` |
| OpenCode | JS plugin on `session.idle` (`~/.config/opencode/plugin/tracetap.js`) | `~/.local/share/opencode/storage/**` or `opencode.db` |
| Pi | extension on `session_start`, `agent_settled`, `session_shutdown` (`~/.pi/agent/extensions/tracetap.ts`) | `~/.pi/agent/sessions/**/*.jsonl` |
| Antigravity | watcher (no hook API) — **experimental** | `~/.gemini/antigravity-cli/conversations/*.db` |
| anything else | `tracetap ingest file.jsonl --agent generic` | canonical JSONL / OpenAI-style messages |

### Claude Code as a plugin

```
/plugin marketplace add DataMLS/tracetap
/plugin install tracetap@tracetap
```

The plugin's hook uses an installed `tracetap` if one is on your PATH. Otherwise it runs from the plugin checkout via `uv`.

### Codex note

Codex allows only one `notify` program. If you already have one, the installer leaves it alone and tells you. In that case, rely on the watcher or chain the two commands yourself.

## Output

```
<out>/
  sessions/<agent>/<YYYY-MM-DD>/<session_id>.parquet   1 row / session  (episode)
  tool_runs/<agent>/<YYYY-MM-DD>/<session_id>.parquet  1 row / build, test or EDA tool run (when there are any)
  turns/<agent>/<YYYY-MM-DD>/<session_id>.parquet      1 row / user prompt
  steps/<agent>/<YYYY-MM-DD>/<session_id>.parquet      1 row / event     (trajectory)
```

Each file is rewritten atomically whenever its session grows, so re-running is idempotent. You can query everything at once:

```sql
-- duckdb
select agent, count(*), sum(num_tool_calls) from '~/.tracetap/traces/sessions/**/*.parquet' group by 1;

-- (prompt, response, user's next message) triples for reward modelling
select user_prompt, assistant_response, next_user_message, interrupted, num_tool_errors
from '~/.tracetap/traces/turns/**/*.parquet' where next_user_message is not null;
```

```python
import pandas as pd
steps = pd.read_parquet("~/.tracetap/traces/steps")   # pyarrow reads the whole tree
```

### `steps` (the trajectory)
`session_id, agent, seq, turn_index, timestamp, role (user|assistant|tool|system), kind, text, tool_name, tool_call_id, tool_input (JSON), tool_output, is_error, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens, is_sidechain, step_id, parent_id, raw`

`kind` is one of: `user_message` (a human prompt or reply; it starts a new turn), `user_command` (slash/local commands), `assistant_message`, `reasoning`, `tool_call`, `tool_result`, `system` (injected context, compaction summaries, notices, errors), `other`.

### `turns` (per prompt, with the signals RL needs)
`user_prompt, assistant_response, assistant_text_all, num_tool_calls, num_tool_errors, tool_names, output_tokens, duration_s,` **`next_user_message`** (how you responded, which works as an implicit reward or critique), **`interrupted`** (you hit Esc or aborted the turn), `is_last_turn`.

### `sessions` (the episode and its end result)
`title, model, models_used, cwd, git_branch, git_repo_url, git_commit_start, started_at, ended_at, duration_s, num_turns, num_steps, num_tool_calls, num_tool_errors, num_interruptions, token totals, first_user_prompt, final_assistant_message,` and, when a live hook fired, the **end-of-session repo state**: `end_git_head, end_git_dirty_files, end_git_diff_stat, end_git_diff` (`git diff HEAD`, capped by `max_diff_chars`).

### Linking sessions to commits (provenance)
Every session carries the keys you need to join it to commits, PRs or Perforce changelists collected elsewhere:

| Column | What it is |
|---|---|
| `vcs` | `git` or `perforce` |
| `repo_id` | normalized remote, e.g. `github.com/datamls/tracetap` (lower-cased, credentials stripped), or `p4://server//depot/path` |
| `repo_root_commit` | the repo's first commit: identifies it with no remote, and across renames and org transfers |
| `vcs_revision_start` / `vcs_revision_end` | commit (or changelist) the session started from / ended on |
| `session_commits` | every commit made during the session: `revision, timestamp, action` (commit, amend, merge, cherry-pick, revert, rebase), `subject, turn_index` |
| `start_git_head`, `start_git_dirty_files`, `start_git_diff` | the exact start state, uncommitted changes included (needs the live `SessionStart` hook: Claude Code, Gemini CLI) |

Each `turns` row also has `commits` (made between that prompt and the next) and `vcs_revision_end`.

For git this is read from the repo's reflog when the session is ingested, so it also works for sessions captured by the watcher or the backfill. Commits up to 2 minutes after a session's last event count as its own. Limits: the reflog is local and expires (90 days by default), so long-past sessions may have a `repo_id` but no commits; sessions whose folder no longer exists get neither; and two sessions running at once in the same folder both claim the commits made while both were active. Perforce is used when `p4` is installed and `P4CLIENT` or a `P4CONFIG` file is set; it lists changelists submitted from the workspace during the session.

```sql
-- which sessions produced this commit?
select s.session_id, s.agent, c.turn_index
from '~/.tracetap/traces/sessions/**/*.parquet' s, unnest(s.session_commits) as t(c)
where s.repo_id = 'github.com/datamls/tracetap' and c.revision = '6d91099...';
```

After upgrading tracetap, the watcher rewrites every session once in the background so old files get the new columns. Until it finishes, read with `union_by_name=true` in DuckDB.

### `tool_runs` (build / test / EDA invocations)
One row per shell command whose program is a test runner (pytest, cargo/go test, jest, ...), a build tool (make, cmake, bazel, ...), an FPGA / ASIC tool (Vivado, Quartus, Verilator, Icarus, VCS, Xcelium, Questa, Yosys, nextpnr, OpenROAD, SymbiYosys, Synopsys / Cadence shells, ...) or a job scheduler (LSF `bsub`, Slurm `sbatch`/`srun`, SGE `qsub`):

`turn_index, seq, tool_call_id` (join to `steps` for the full output)`, started_at, ended_at, duration_s, category` (eda | test | build | scheduler)`, tools, tool_versions` (parsed from the tool's banner)`, command, cwd, is_error, exit_code, scheduler, job_id` (to match farm results that arrive after the session)`, artifacts`.

`artifacts` lists the files an EDA or scheduler run mentions that exist on disk (reports, logs, bitstreams, checkpoints, netlists, SDF/SPEF, GDS, waveforms) with `path, size, mtime, sha256`. Files larger than `max_artifact_hash_mb` aren't hashed. A file rewritten after the run (`modified_after_run`) gets no hash, so it can't be matched to the wrong run. tracetap records where results are; parsing timing, utilization or coverage out of them is left to the consumer.

## Configuration

`~/.config/tracetap/config.toml` (written by `tracetap init`):

```toml
output_dir = "/Users/me/.tracetap/traces"
enabled = true           # false = paused (tracetap pause / resume)
max_output_gb = 0        # stop writing at this size (0 = no limit)
disabled_agents = []     # e.g. ["cursor"] to never capture an agent
redact = true            # scrub API keys, tokens, private keys, passwords (best effort!)
include_raw = false      # keep each original record in steps.raw (bigger, but re-parseable)
capture_git = true       # repo identity, start/end state and the commits each session made
capture_tool_runs = true # tool_runs table
max_artifact_hash_mb = 32
upload_to_datamls = false # also sync traces to your DataMLS vault (opt in; `tracetap connect` turns it on)
datamls_url = "https://datamls.ai"
max_diff_chars = 500000
max_field_chars = 0      # truncate huge tool outputs (0 = keep everything)
include_sidechains = true
```

Environment overrides: `TRACETAP_OUT`, `TRACETAP_CONFIG`, `TRACETAP_STATE_DIR`, `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `GEMINI_HOME`, `ANTIGRAVITY_HOME`, `OPENCODE_DATA_DIR`.

## Your own S3 bucket

tracetap can also sync traces to an S3 bucket you own (or R2, MinIO or GCS through their S3 APIs). It's off by default.

```bash
pipx inject tracetap boto3          # or install 'tracetap[s3]'
tracetap configure --s3 s3://my-bucket/agent-traces/ --s3-region us-east-1 [--s3-profile tracetap] [--s3-kms-key <key arn>]
tracetap configure --s3 s3://my-bucket/traces/ --s3-endpoint-url https://<account>.r2.cloudflarestorage.com   # R2
tracetap configure --no-s3          # stop syncing
```

`--s3` writes one small test object (`<prefix><computer>/.tracetap-check`) first, and only turns sync on if that works. Files then go to `<prefix><computer>/<table>/<agent>/<YYYY-MM-DD>/<file>.parquet`, the same layout as your local folder. When a session grows, its file uploads again and replaces the earlier copy.

**Credentials.** tracetap never stores AWS keys. It uses the standard AWS chain (environment variables, `--s3-profile` or your default profile, SSO, `credential_process`, instance roles).

**Give it write-only access.** tracetap only ever calls `PutObject`, so it needs no read, list or delete permissions. A user or role for tracetap:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "s3:PutObject", "Resource": "arn:aws:s3:::my-bucket/agent-traces/*"},
    {"Effect": "Allow", "Action": ["kms:GenerateDataKey"], "Resource": "<key arn, only with --s3-kms-key>"}
  ]
}
```

**Harden the bucket.**
- Keep Block Public Access on, and set object ownership to "bucket owner enforced".
- Add a bucket policy that denies requests without TLS (`aws:SecureTransport` = `false`).
- Turn on versioning, so overwritten or deleted copies can be recovered.
- Optionally, use Object Lock to make copies immutable.

Every upload asks for server-side encryption (SSE-S3, or SSE-KMS with `--s3-kms-key`) and sends a SHA-256 checksum, so S3 rejects a corrupted upload. Errors are logged without credentials or request headers.

## DataMLS

tracetap can also sync traces to your own DataMLS vault for storage. This is off by default (traces stay on your computer); pairing this computer turns it on:

```bash
tracetap connect        # shows a link and a code; approve them in DataMLS and pick a bucket
tracetap doctor         # "datamls ✓ <computer> → bucket "My data", last upload 2m ago, 0 file(s) pending"
tracetap upload         # send changed files now (the watcher does this every couple of minutes)
tracetap disconnect     # forget this computer's token; traces stay local from now on
```

Pairing works like `gh auth login`: tracetap shows a code, you approve it at datamls.ai while signed in and choose the bucket. tracetap gets an upload-only token, stored in `~/.config/tracetap/datamls.json` (readable only by you). It can't read anything back from your vault.

**Nothing lands before you sign.** If the bucket's Data Brokerage Agreement doesn't cover this computer yet, uploads wait. `tracetap doctor` shows the link to sign, and tracetap checks again every 10 minutes.

**What lands where.** Each computer is one source in the bucket. Its files go to `tracetap/<computer>/<agent>/<YYYY-MM-DD>`: one dataset per agent per day, holding the same Parquet files as your local folder (`sessions/`, `turns/`, `steps/`, `tool_runs/`). When a session grows, its files upload again and replace the earlier copies. Unchanged files are never sent twice.

**Uploads are continuous.** After each hook-triggered capture and on every watcher round, tracetap uploads files that changed. `tracetap pause` stops uploads too. If DataMLS can't be reached, tracetap retries in 5 minutes and never slows down your agent.

**Turning it off.** `tracetap configure --no-datamls` stops uploads and keeps the pairing. `tracetap disconnect` also deletes the token. To revoke the computer in DataMLS too, remove it from your connections at datamls.ai/app/data. Files already in your vault stay there until you delete them.

`datamls_url` in the config (or `TRACETAP_DATAMLS_URL`) points tracetap at another DataMLS server, for example a local one.

## Privacy

Traces are written to your folder first, with secrets redacted (best effort). They leave your computer only for your own DataMLS vault, after you approve the computer and sign the bucket's agreement (see above). Traces can still contain code, file contents, paths and secrets that the redaction patterns miss, so **review the data before you share it**. Without DataMLS sync (the default), everything stays local.

## Generic JSONL (other agents)

```jsonl
{"type": "session", "session_id": "s1", "agent": "my-agent", "model": "x", "cwd": "/repo"}
{"session_id": "s1", "timestamp": "2026-01-01T00:00:00Z", "role": "user", "text": "fix the failing test"}
{"session_id": "s1", "role": "assistant", "kind": "tool_call", "tool_name": "bash", "tool_call_id": "c1", "tool_input": {"cmd": "pytest"}}
{"session_id": "s1", "role": "tool", "kind": "tool_result", "tool_call_id": "c1", "tool_output": "1 failed", "is_error": true}
{"session_id": "s1", "role": "assistant", "text": "Fixed it."}
```

`tracetap ingest run.jsonl --agent generic`

## Related projects

Several tools convert agent logs **after the fact**. tracetap's focus is **always-on, drop-in capture across agents**, with a schema built for RL: turns, next-user-message feedback, interruptions and the end git state.

- [DataClaw](https://github.com/banodoco/dataclaw): exports Claude Code / Codex / Gemini CLI / OpenCode history to Hugging Face, with redaction
- [davanstrien/agent-traces](https://github.com/davanstrien/agent-traces): parses Claude Code / Codex / Pi / ATIF into Polars and Parquet
- [Infatoshi/traces](https://github.com/Infatoshi/traces): local history into distillation datasets
- [TraceLab](https://github.com/uw-syfi/TraceLab): collects, sanitizes and analyzes traces, plus a public dataset
- [Hugging Face agent traces](https://huggingface.co/docs/hub/agent-traces): Hub viewer for raw session JSONL

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]' && .venv/bin/pytest
```

Session formats change between agent releases. Each adapter is one small file in `src/tracetap/adapters/`, and PRs with new fixtures are welcome.

# Changelog

## v1.3.0

- **Added L1/L2/L3 Autonomy Guardrails & Verified Archive-Remove (`stream_ledger.py`, `cli.py`)**: Reuses the Dot-signed `worktree.py` (v1.2.4) kernel without modification. `worktree-create --autonomy L1|L2|L3` hard-blocks writable worktree creation on `L1`; `worktree-archive-remove` exports binary-safe, quotepath-safe `.patch` + `.patch.sha256` archives and verifies non-empty SHA-256 integrity before removing dirty or unmerged worktrees.
- **Added Unified JSONL Discussion Stream & SQLite Projection (`stream_ledger.py`, `cli.py`, `studio.py`)**: Per-task `<station>/data/stream/<task_id>.jsonl` with 12-field schema, cross-process file lock, collision-resistant `sanitize_task_id`, explicit `corrupt_lines` reporting, recursive `trace` secret redaction, and deterministic projection from authoritative SQLite ledger tasks.
- **Added Three-Column Discussion Stream View (`studio.js`, `studio.css`)**: Left task tree, center coordinator stream & approval cards, right Trace/JSONL inspector, reusing existing `/api/events` SSE and strict `Host` + `Origin` + `X-Session` auth.
- **Tests (`test_v130.py`)**: Full coverage for L1 refusal, dirty patch + SHA-256 archive-remove, JSONL schema/corrupt-line/redaction/projection, CLI subcommands, and Studio stream API actions.

## v1.2.4

- **Fixed P1 in-place leaf reparse via shared write handle (`worktree.py`)**: Tightened `_pin_dir_no_delete` share mode from `FILE_SHARE_READ | FILE_SHARE_WRITE` to `FILE_SHARE_READ` only (disallowing both concurrent write and delete/rename handles while `git worktree add` runs).
- **Tests (`test_v120.py`)**: Added `test_v124_dot_no_shared_write_regression` verifying a concurrent `GENERIC_WRITE` handle on the pinned empty leaf fails with `WinError 32` while real `git worktree add` succeeds.

## v1.2.3

- **Fixed final P1-1 leaf-directory TOCTOU junction swap (`worktree.py`)**: Inside the pinned `worktree_root` and `wt_path.parent` handles, `create_subtask_worktree` now exclusively pre-creates the empty leaf directory (`wt_path.mkdir(exist_ok=False)`) and pins `wt_path` itself with `_pin_dir_no_delete` across `git worktree add` (cleaning up the empty leaf if `git worktree add` fails).
- **Tests (`test_v120.py`)**: Added `test_v123_dot_leaf_pin_regression` verifying Windows leaf rename blocking (`WinError 32`), zero external writes, and clean empty-leaf rollback on invalid `base_ref`.

## v1.2.2

- **Fixed P1-1 residual TOCTOU junction swap (`worktree.py`)**: Added `_pin_dir_no_delete` using Windows `CreateFileW` (`FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT`, share mode `FILE_SHARE_READ | FILE_SHARE_WRITE` without `FILE_SHARE_DELETE`) plus `GetFileInformationByHandle` reparse-point check and `GetFinalPathNameByHandleW` verification, holding pinned handles on `worktree_root` and `wt_path.parent` across `git worktree add` so renaming/replacing the root mid-flight is blocked by the OS kernel.
- **Fixed P1-3 residual plain untracked `.synapse-worktrees` file bypass (`worktree.py`)**: Removed the `ignored_exact` filter in `_is_dirty` completely. The default managed root is already excluded via `/.synapse-worktrees/` in `.git/info/exclude`; any untracked regular file named `.synapse-worktrees` now blocks merging cleanly.
- **Fixed P1-4 residual foreign `MERGE_HEAD` race abort (`worktree.py`)**: Bound `source_commit` (`refs/heads/<branch>`) and `merge_head_before` prior to `git merge --no-ff`; only runs `git merge --abort` when `merge_head_before` was empty, `MERGE_HEAD` after failure equals `source_commit`, stderr does not report `MERGE_HEAD exists` / pre-existing merge, and actual conflicts exist.
- **Tests (`test_v120.py`)**: Added `test_v122_dot_residual_p1_regressions` reproducing all three Dot residual race probes against real Git and Windows directory handles.

## v1.2.1

- **Fixed P1 reparse-point / junction escape across worktree root and ancestors (`worktree.py`)**: Added `_is_reparse_or_symlink` and `_assert_no_reparse_chain` (`os.lstat` + Windows `FILE_ATTRIBUTE_REPARSE_POINT = 0x0400` + `stat.S_ISLNK`) validating default root, explicit root, and every existing ancestor component before creating, resolving, or removing worktrees.
- **Fixed P1 worktree directory collision & foreign branch/file deletion (`worktree.py`)**: Switched layout to collision-free nested `root / task_id / subtask_id`; `remove_subtask_worktree` now checks `list_worktrees(repo_root)` and refuses unregistered directories or mismatched branch bindings even with `force=True`.
- **Fixed P1 dirty-check bypass (`worktree.py`)**: `_is_dirty` now ignores only exact `{"?? .synapse-worktrees", "?? .synapse-worktrees/"}` rather than prefix-matching files like `.synapse-worktrees-untracked.txt`.
- **Fixed P1 pre-existing merge/rebase/cherry-pick/revert abort (`worktree.py`)**: Added `_has_in_progress_op` checking `MERGE_HEAD`/`REBASE_HEAD`/`CHERRY_PICK_HEAD`/`REVERT_HEAD` before merging (failing closed), and only invokes `git merge --abort` if *this* call entered `MERGE_HEAD`.
- **Fixed P2 post-merge cleanup masking merged result (`worktree.py`)**: Wrapped post-merge cleanup in `try/except`, preserving `status: "merged"`, `merge_commit`, `cleaned_up: False`, and `cleanup_error`.
- **Fixed P2 `target_branch` tag / detached HEAD guard (`worktree.py`)**: Verifies `_branch_exists(repo_root, dest_branch)` (`refs/heads/<dest_branch>`) before checkout and confirms `_current_branch(repo_root) == dest_branch` after checkout.
- **Tests (`test_v120.py`)**: Added `test_v121_dot_p1_p2_regressions` covering all 6 Dot audit findings.

## v1.2.0

- **Opt-in Git Worktree isolation (`worktree.py`, `cli.py`)**: Added stdlib-only `worktree.py` providing isolated Git worktrees per DAG subtask (`synapse/<task_id>/<subtask_id>` under `.synapse-worktrees/` with automatic local `.git/info/exclude` registration so tracked `.gitignore` stays untouched). All `git` calls run with `shell=False` and strict identifier/path-root validation.
- **Safe `git merge --no-ff` integrator with conflict-pause fallback (`worktree.py`)**: Verifies the base repository working tree is clean before merging; on merge conflict, immediately runs `git merge --abort`, leaves the base branch clean and untouched, preserves the subtask worktree and branch for human inspection, and returns structured `conflicted_files`.
- **Additive CLI commands (`cli.py`)**: Added `worktree-list`, `worktree-create`, `worktree-merge` (`--cleanup`), and `worktree-remove` (`--delete-branch`, `--force`). All `v1.0.x`/`v1.1.x` contracts and 16 MCP `FORBIDDEN_TOOLS` remain unchanged.
- **Tests (`test_v120.py`)**: Added real-Git end-to-end tests covering parallel worktree isolation, `--no-ff` merge & cleanup, conflict auto-abort & worktree preservation, dirty-base guard, token validation, and full CLI lifecycle.

## v1.1.2

- **Fixed P1 atomic Windows Job Object binding & non-timeout child cleanup (`adapters.py`, `scheduler.py`)**: On Windows, `SubprocessRunner` now starts CLI subprocesses with `CREATE_SUSPENDED`, atomically binds them to the Job Object before any user code runs, and resumes the main thread via `CreateToolhelp32Snapshot`/`ResumeThread` (failing closed if Job creation, assignment, or resume fails). Non-timeout failures (e.g., HTTP 429 exit code 1 or `outcome=failed`) also terminate and verify the entire process tree before failover is allowed.
- **Fixed P1 post-open kernel handle path verification (`evidence.py`, `context_pack.py`)**: Added `verify_open_fd_within_roots` using Windows `GetFinalPathNameByHandleW` (and POSIX `/proc/self/fd` / `F_GETPATH`) to verify the actual opened file descriptor's kernel path stays within station root and matches the pre-validated path before reading a single byte, defeating directory-junction swap TOCTOU attacks.
- Added `v1.1.2` regression tests in `test_v110.py` covering early-spawn descendant containment, non-timeout 429 background-child cleanup, and live directory-junction swap TOCTOU rejection.

## v1.1.1

- **Fixed P1 process-tree termination & anti-double-run gate (`adapters.py`, `scheduler.py`, `context_pack.py`)**: `SubprocessRunner` now binds external CLI executions to a Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, `TerminateJobObject` + `QueryInformationJobObject` 0-PID verification) or POSIX process group (`start_new_session=True` + `os.killpg` verification). Timeout failover is blocked unless complete process-tree termination is proven.
- **Fixed P1 pre-failover receipt identity & schema gate (`scheduler.py`)**: `DagDispatcher` now runs strict `normalize_result` validation (verifying `task_id`, `actor`, `dispatch_id`, schema, artifacts, and `test_receipt`) *before* evaluating provider failover, and confirms task `state`/`active_dispatch`/parent `plan_status` inside the failover check.
- **Fixed P1 strict roundtable CLI & script validation (`cli.py`)**: `cli.py roundtable` now rejects failed/timed-out/non-completed CLI adapter results, missing/invalid `stance` values, and exhausted `--script` inputs instead of fabricating `propose`/`approve` votes, preserving prior valid entries and leaving `plan_status` untouched.
- **Fixed P2 ancestor junction/reparse-point checks & bounded spec reads (`evidence.py`, `context_pack.py`)**: `resolve_safe_file` now walks every path component below allowed roots to reject internal or external directory junctions/symlinks; `load_spec_context` validates `fstat` and reads bounded bytes from the open file descriptor; `build_takeover_brief` redacts `excerpt` when spec integrity is `tampered`.
- **Fixed P2 contract version alignment (`CONTRACTS.md`, `demo.py`)**: Synced `CONTRACTS.md` `serverInfo.version` and `demo.py` banner to `1.1.1` and expanded `test_v110.py` with real-subprocess descendant-kill, wrong-receipt identity, roundtable failure/exhausted-script, and internal junction regression tests.

## v1.1.0

- **Rich task specifications (`context_pack.py`, `relay.py`, `adapters.py`, `examples/cli_bridge.py`)**: Tasks now support attaching station-internal UTF-8 spec documents (`spec_path` + `spec_sha256`, strictly validated against path traversal, symlinks, junctions, and hardlinks). Dispatch envelopes and `cli_bridge.py` automatically inject verified `spec_excerpt` and nonce-framed roundtable `discussion_excerpt` into external CLI prompts.
- **Role fallback pools & automatic 429/quota/timeout failover (`station.py`, `relay.py`, `scheduler.py`)**: Added optional `fallback_pools` in `config/station.json` (e.g. `{"codex": ["claude", "gemini"]}`). When a DAG subtask hits a transient provider outage, rate limit (`429`), quota exhaustion, or timeout, `DagDispatcher` automatically records `failover_history`, reassigns to the next active backup agent, and re-schedules without tripping the breaker until the pool is exhausted (non-retryable test/schema failures still trip the breaker).
- **Cross-entry CLI autonomy commands (`cli.py`)**: Added 5 backward-compatible subcommands coexisting with a live open Studio (`skip_reset=True`): `create` (with `--spec`), `plan-set` (custom DAG JSON with `--dry-run`), `roundtable` (CLI-triggered multi-agent discussion & consensus plan materialization), `brief` (read-only complete takeover brief), and `takeover` (live hot-handoff/recovery returning full `takeover_brief` without closing Studio).
- **Enriched MCP takeover context (`mcp_server.py`)**: `synapse://task/{task_id}/brief` now includes a complete `takeover_brief` (verified spec excerpt, recent roundtable turns, subtask statuses, failover history, and Markdown brief) while keeping all 16 `FORBIDDEN_TOOLS` and frozen `v1.0.x` contracts untouched.
- Added `test_v110.py` covering rich spec injection, security negative controls, 429/quota/timeout chained failover, live hot takeover alongside open Studio, CLI roundtable/custom plan materialization, and enriched MCP brief.

## v1.0.1

- **Fixed P1 contract alignment (`CONTRACTS.md`, `README.md`, `README.en.md`)**: Aligned documented station config path (`config/station.json` with `agents`/`id`/`retired`/`version`), SQLite tables (`relay_tasks`, `station`), and SSE endpoint (`GET /api/events` with `?session=` or `X-Session`) with the actual implementation.
- **Fixed P1 standard `pip install` asset resolution (`station.py`)**: Added `sys.prefix/share/synapse-studio/profiles` fallback for `PROFILES` so `synapse-demo` and `Studio` demo-station creation work cleanly after non-editable `pip install`.
- **Fixed P2 CLI output/error contract (`CONTRACTS.md`)**: Accurately documented `--brief` JSON fallback behavior and exit codes (`1` runtime JSON stderr vs `2` `argparse` stderr).
- Added `test_v101.py` verifying live SQLite tables, live `/api/events?session=` SSE route, wheel-layout `PROFILES`/`HERE` fallback, and CLI error/brief contracts.

## v1.0.0

- **Public contract freeze (`CONTRACTS.md`)**: Formally froze the `1.x` SQLite ledger schema, 15 CLI subcommands, MCP protocol surface (7 tools, 5 resources, 2 resource templates, 2 prompts, 16 `FORBIDDEN_TOOLS` human-approval gates), and local HTTP/SSE API contracts.
- **Standard packaging & portable release (`pyproject.toml`, `build_release.py`)**: Added zero-dependency PEP 621 packaging (`synapse-studio`, `synapse-cli`, `synapse-demo` console scripts + static asset resolution) and deterministic stdlib-only portable ZIP + SHA-256 release builder.
- **1-minute isolated demo (`demo.py`)**: Added self-contained end-to-end demo (workflow template -> human plan approval -> verified artifact merge -> backup -> audit export -> health check) running in an auto-cleaned temporary directory.
- **Contract regression suite (`test_v100.py`)**: Locked version consistency, frozen CLI/MCP surfaces, demo execution, `pyproject.toml` validity, and portable ZIP build/extract smoke checks.

## v0.7.2

- **Fixed P2-1 final publish TOCTOU race in `export_audit_bundle()`**: Added `_pin_exports_dir()` to bind the verified `exports/` directory identity directly to the `os.replace()` publish step (Windows: `CreateFileW` with `FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT` and no `FILE_SHARE_DELETE` + `GetFileInformationByHandle` / `GetFinalPathNameByHandleW` verification; POSIX: `O_RDONLY | O_DIRECTORY | O_NOFOLLOW` + `os.replace(..., dst_dir_fd=dir_fd)`), closing the post-check publish race window.
- Added `test_v072.py` regression tests covering pre-`os.replace` swap attempts and redirected `exports/` handle rejection.

## v0.7.1 (2026-12-23)

### Fixed (Audit Hardening: Backup Sidecars, Zero-Write Export Staging, WAL Checkpoint Busy & Full Backup Coverage)
- **P1 — Backup SQLite sidecar rejection (`audit.py`)**: `_check_single_backup()` now rejects any backup containing `-wal`, `-shm`, or `-journal` sidecars (including hardlinks/symlinks) before opening SQLite, preventing false-healthy reports and eliminating WAL/SHM creation inside backup directories.
- **P2-1 — Zero-write temp staging on `exports/` swap (`audit.py`)**: `export_audit_bundle()` now stages temporary files inside the validated `station.root` instead of `exports/` and re-verifies `exports/` immediately before `os.replace()`, ensuring zero writes into a redirected junction/symlink target if `exports/` is swapped mid-export.
- **P2-2 — WAL checkpoint busy detection (`audit.py`)**: `compact_station_ledger()` now checks the `busy` flag returned by `PRAGMA wal_checkpoint(TRUNCATE)` before and after `VACUUM`, raising `RuntimeError` instead of reporting false success when a long-lived reader transaction blocks truncation.
- **P2-3 — Uncapped backup verification (`audit.py`)**: Removed the 20-backup cap in `station_health_check()` so every backup snapshot under `backups/` is verified and no older corrupted backup can be masked by an overall `ok=True` verdict.
- **Tests**: Added `test_v071.py` covering all 4 fixes.

## v0.7.0 (2026-12-23)

### Added (Audit Timeline & Evidence-Chain Export, Health/Backup Self-Check & Ledger Compaction)
- **Audit & maintenance module (`audit.py`)**: Added read-only `build_audit_report()`, `render_audit_markdown()`, atomic `export_audit_bundle()` (Markdown & JSON into `station/exports/`), read-only `station_health_check()` (`PRAGMA integrity_check`, identity binding, path safety, live evidence validation, and zero-write backup directory self-check), and human-confirmed `compact_station_ledger()` (`PRAGMA wal_checkpoint(TRUNCATE)` + `VACUUM`, preserving 100% of tasks/evidence and blocking while any task is `authorized`/`running`).
- **CLI (`cli.py`)**: Added `audit-export` (read-only stdout or atomic `--save` to `exports/`), `health` (strictly zero-write self-check), and `compact --confirm` (non-resetting write check).
- **MCP Server (`mcp_server.py` `0.7.0`)**: Added read-only resources `synapse://station/health` and `synapse://task/{task_id}/audit`; added `compact_ledger`, `export_audit`, and `switch_station` to `FORBIDDEN_TOOLS`.
- **Studio API & Minimalist UI (`studio.py`, `studio.js`)**: Added `health`, `audit_export`, and `compact` API actions; added compact「导出审计」in Task Detail,「当前」badge +「健康自检」in 工作站管理, and「审计与账本维护」card in 备份与迁移.
- **Installer & Tests**: Bundled `audit.py` in `install.py`, added `test_v070.py`, and extended `ui_checks.py` with Chromium E2E checks for health self-check and Markdown audit export.

## v0.6.2 (2026-12-23)

### Fixed (Bounded Retry & Zero-Write Guarantee on Sidecar-Free Snapshot Drift)
- **Strictly zero-write snapshot drift handling (`station.py`)**: `_open_readonly_db()` now performs up to 3 bounded retries when a writer commits and closes between `read_bytes()` and the post-read `stat()` (leaving no `-wal`/`-shm`/`-journal` sidecars), and raises `RuntimeError` rather than falling back to `?mode=ro` if all 3 attempts still observe sidecar-free drift—guaranteeing closed stations never gain `-wal`/`-shm` sidecars under any race schedule.
- **Tests**: Added `test_v062.py` verifying bounded retry recovery on transient commit-and-close drift and explicit refusal (with zero WAL/SHM creation) on persistent sidecar-free drift.

## v0.6.1 (2026-12-23)

### Fixed (CLI Non-Resetting Workflow Apply & Strictly Zero-Write Read-Only Preview)
- **Non-resetting CLI `workflow-apply` (`cli.py`)**: Opened the write path with `Station(root, key, skip_reset=True)` (matching MCP's non-resetting path) so rejecting a locked plan or applying a template to an unrelated task never triggers `_reset_execution()` to pause active tasks or clear `active_dispatch`, and coexists cleanly with a live station.
- **Strictly zero-write read-only inspection (`station.py`)**: Added `_open_readonly_db()` so `inspect_only=True` (including `workflow-apply --dry-run`) and `Station.restore()` deserialize cleanly closed stations (verified free of `-wal`/`-shm`/`-journal` sidecars and unchanged across the read) into an isolated `PRAGMA query_only=ON` in-memory snapshot—eliminating sidecar creation, mtime mutations, and `immutable=1` TOCTOU hazards—while falling back to live `?mode=ro` whenever sidecars exist or a station is actively open.
- **Tests**: Added `test_v061.py` covering non-resetting CLI `workflow-apply` (rejected locked targets, unrelated tasks, and live-station coexistence) and strictly zero-write closed-station `--dry-run` plus live-station WAL visibility.

## v0.6.0 (2026-12-23)

### Added (Reusable Multi-Agent Workflow Templates)
- **Built-in workflow template engine (`workflows.py`)**: Added three reusable multi-agent workflow templates (`dev-review-signoff`, `parallel-audit`, `roundtable-plan`) with strict role mapping, active-member validation, surrogate/control-character sanitization, and canonical `validate_plan()` enforcement. Templates render strictly into **draft DAG plans** and never auto-approve, authorize, or dispatch tasks.
- **CLI workflow commands (`cli.py`)**: Added read-only `workflow-list` and `workflow-apply <task_id> --template <id> --role ROLE=AGENT ... [--goal ...] [--max-concurrent N] [--dry-run]`.
- **Minimalist Studio UI & API (`studio.py`, `studio.js`)**: Exposed `workflows` in `Studio.state()`, added `POST /api` action `apply_workflow` (optimistic version lock + SSE broadcast), and added a compact「套用协同模板」entry inside unlocked task details that feeds directly into the existing inline SVG DAG preview and human「批准计划并自动派工」gate.
- **MCP Server (`mcp_server.py` `0.6.0`)**: Added read-only resource `synapse://workflows/catalog` and draft-only tool `apply_workflow_template` (strict schema & surrogate validation, locked-plan protection; all 13 forbidden human-gate tools remain blocked).
- **Installer & Tests**: Added `workflows.py` to `install.py`, added `test_v060.py`, and extended `ui_checks.py` with real Chromium workflow template E2E verification.

## v0.5.2 (2026-12-23)

### Fixed (Idle Client SSE Disconnect Detection)
- **Fast release of SSE handler threads and subscription slots on idle client disconnect (`studio.py`)**: `_handle_sse()` now polls `q.get(timeout=0.5)` and runs a non-blocking `select()` + `socket.MSG_PEEK` peer-EOF/error check (`_peer_disconnected()`), releasing the HTTP handler thread and `EventBus` subscriber slot in under 1 second when a client closes an idle stream without waiting for multiple keepalive cycles (closes the P2-2 idle-disconnect residual).
- **Tests**: Added `test_v052.py` verifying idle client disconnect releases both the `EventBus` slot and HTTP handler thread within 2 seconds while keeping healthy idle streams connected.

## v0.5.1 (2026-12-23)

### Fixed (SSE Reconnect Catch-Up, Ancestor Junction/Symlink Guard & Audit P2s)
- **Catch up missed versions on SSE reconnect (`studio.js`)**: `connectEvents()` now listens to both `connected` and `state_changed`, advancing `sseTargetVer` and triggering `scheduleSseCatchup()` whenever a reconnected stream reports a newer server version (P1-1).
- **Reject symlink/junction anywhere in ancestor path (`mcp_server.py`)**: `_assert_no_symlink_target()` now walks `(path, *path.parents)` checking `is_symlink()`, `Path.is_junction()`, and `os.path.isjunction()`, blocking parent Windows junction redirection during `mcp-install` (P1-2).
- **Non-ASCII token returns clean 403 (`studio.py`)**: `_handle_sse()` compares UTF-8 bytes in `secrets.compare_digest()` instead of ASCII-only `str`, returning `403` cleanly instead of dropping the connection (P2-1).
- **Immediate SSE HTTP thread exit (`studio.py`)**: `_handle_sse()` sets `self.close_connection = True`, eliminating the ~2s post-exit socket wait (P2-2).
- **Reject existing whitespace-only invalid JSON (`mcp_server.py`)**: `install_mcp_config()` no longer skips `json.loads()` on existing whitespace-only files, refusing to overwrite them (P2-3).
- **Tests**: Added `test_v051.py` covering all 2 P1 and 3 P2 fixes from the `v0.5.0` independent audit.

## v0.5.0 (2026-12-23)

### Added (Real-Time SSE Cockpit, Pending-Approval Focus, MCP Resources/Prompts & Safe `mcp-install`)
- **Zero-dependency SSE event stream (`studio.py`)**: Added bounded `EventBus` (max 16 subscribers, per-subscriber queue cap 64, instant sentinel wakeup on `close()` / `quit`), authenticated `GET /api/events` endpoint, keepalive heartbeats, and `PRAGMA data_version` detection so external MCP writes also trigger real-time UI updates.
- **Minimalist pending-approval focus & tiered alerts (`studio.js`, `studio.css`)**: Connected `EventSource` with debounced refresh and automatic polling fallback; added top-bar「待拍板」counter/filter badge (`awaiting_user` + `converged` plans) and opt-in browser `Notification` toggle (`localStorage` persisted, deduplicated, graceful fallback when unsupported or denied).
- **MCP `resources` & `prompts` (`mcp_server.py`)**: Extended MCP server (`0.5.0`) with read-only `resources/list`, `resources/templates/list`, `resources/read` (`synapse://station/summary`, `synapse://tasks/pending_approval`, `synapse://tasks/active`, `synapse://task/{task_id}/brief`), and `prompts/list`, `prompts/get` (`handoff_brief`, `readonly_review`), preserving strict URI allowlisting, lone-surrogate rejection, and all 13 forbidden human-gate tools.
- **Safe MCP client config installer (`cli.py`, `mcp_server.py`)**: Added `cli.py mcp-install --client <claude|cursor|generic> [--config-path ...] [--apply]` (dry-run by default; `--apply` creates a unique `O_EXCL` timestamped `.bak` backup, atomically merges only `mcpServers["synapse-studio"]`, preserves existing servers, and rejects corrupted JSON, symlinks, or path traversal).
- **Tests**: Added `test_v050.py` and extended `ui_checks.py` with SSE authentication, real-time push refresh, pending-approval badge filter, and notification toggle assertions.

## v0.4.2 (2026-12-23)

### Fixed (Lone-Surrogate Request Rejection & Non-Array `depends_on` Detail Guard)
- **Reject JSON-RPC requests containing lone Unicode surrogates (`mcp_server.py`)**: `handle_request()` now scans the parsed JSON payload iteratively via `_has_surrogates()` and immediately returns `-32600` (`id: null`) instead of silently stripping surrogates in `id` and returning a success result, closing the P1-2 residual edge case.
- **Guard `depends_on.join()` in task detail plan view (`studio.js`)**: `planOf()` now checks `Array.isArray(plan.subtasks)` and `Array.isArray(st.depends_on) && st.depends_on.length` before calling `.join(',')`, preventing `depends_on: "X"` (string) from throwing and breaking the task detail modal (closing P2-1).
- **Tests**: Added `test_v042.py` covering lone-surrogate `id`/`params` rejection over real Stdio subprocess and `studio.js` `planOf()` array guard.

## v0.4.1 (2026-12-23)

### Fixed (MCP Online Concurrency, Stdio Resilience, Strict Schema Validation & SVG Dependency Guard)
- **Allow concurrent MCP writes while Studio is online (`station.py`)**: When `skip_reset=True`, `Station.__init__()` no longer acquires the exclusive `lock.sqlite` session lock, relying on SQLite WAL + `busy_timeout=5000` + per-transaction `BEGIN IMMEDIATE` so MCP `append_discussion` and `submit_receipt` succeed seamlessly alongside an active Studio session.
- **Stdio resilience against lone surrogates, deep JSON & oversized lines (`mcp_server.py`)**: Switched to streaming `readline(MAX_LINE_BYTES + 1)` with bounded discard for oversized lines (P2-2), caught `(json.JSONDecodeError, RecursionError, UnicodeError, ValueError)` during parse and request handling, and sanitized lone Unicode surrogates before JSON stdout writes so subsequent `ping` / RPC calls never die (P1-2).
- **Strict JSON Schema type/range validation before ledger access (`mcp_server.py`)**: `_check_allowed_keys()` now validates `string`, `integer` (excluding `bool`), `boolean`, `array` items, `object`, `enum`, and `minimum`/`maximum`, rejecting `progress=null`, `artifacts=null`, and malformed types without mutating task state (P1-3).
- **Graceful SVG DAG fallback for malformed dependency types (`studio.js`)**: `dagSvgOf()` now verifies `Array.isArray(n.deps)` and `typeof d === 'string'`, returning `''` cleanly instead of throwing and breaking the task detail modal (P2-1).
- **Tests**: Added `test_v041.py` covering all 3 P1 and 2 P2 fixes from the `v0.4.0` independent audit.

## v0.4.0 (2026-12-22)

### Added (Built-in Zero-Dependency MCP Server & Lightweight SVG DAG Topology)
- **Built-in Stdio MCP Server (`mcp_server.py`, `cli.py`, `install.py`)**: Pure Python stdlib JSON-RPC 2.0 MCP server (`cli.py mcp-server`) plus `cli.py mcp-config` JSON snippet generator. Exposes exactly 6 safe tools (`list_tasks`, `get_task`, `get_discussion`, `get_subtasks`, `append_discussion`, `submit_receipt`). Human-approval gates (`approve_plan`, `authorize`, `merge`, `abort`, `pause_plan`, `recover`, `dispatch`, `set_plan`) remain strictly forbidden via MCP; `submit_receipt` enforces active `dispatch_id`, matching `actor`, artifact path bounds, and never auto-merges. Bundled in `install.py`.
- **Lightweight SVG DAG Topology Graph (`studio.js`, `studio.css`)**: Pure inline SVG layered DAG view inside the「拆单计划与子任务」panel using Kahn topological layering. Renders status-colored nodes, directed Bézier edges, click-to-highlight connected edges and scroll-to-row focus, full XSS escaping, and graceful fallback when a plan is missing or contains invalid dependencies.
- **Tests**: Added `test_v040.py` covering real Stdio MCP subprocess lifecycle, forbidden-tool rejection, receipt/discussion security negative controls, `mcp-config` validity, and SVG DAG asset/escaping hooks; extended `ui_checks.py` with live Chrome assertions for SVG DAG rendering, click highlighting, XSS escaping, and empty-plan hiding.

## v0.3.6 (2026-12-22)

### Fixed (Eliminate Preparation-Window Race on Bare `prepare_dispatch()`)
- **Distinguish `preparing` vs `prepared` live claims (`adapters.py`)**: Bare `Dispatcher.prepare_dispatch()` now registers a non-prunable `("preparing", dispatch_id)` claim before calling `relay.change(..., "start")` and upgrades it to `("prepared", dispatch_id)` only after `start` commits (rolling back on any exception). Prevents concurrent `is_task_live()` / `acquire_live()` / `DagDispatcher.start_parent()` calls during the preparation window from prematurely pruning the claim and allowing dual execution.
- **Tests**: Added `test_v036.py` testing concurrent `is_task_live()` and `DagDispatcher.start_parent()` paused directly inside the `prepare_dispatch()` preparation window before `relay.change(..., "start")` commits.

## v0.3.5 (2026-12-22)

### Fixed (Bare `prepare_dispatch()` Live Claim Binding)
- **Auto-bind live claim on bare `Dispatcher.prepare_dispatch()` (`adapters.py`)**: Direct callers invoking `prepare_dispatch()` without an external `live_token` now atomically register a `("prepared", dispatch_id)` live claim under `_live_lock` (rolled back on validation/start failure), released on `finalize_dispatch()` / `collect()` or automatically pruned if the ledger leaves `running` for that `dispatch_id`. Prevents `DagDispatcher.start_parent()` from reclaiming a running subtask started via bare `prepare_dispatch()` and eliminates dual execution.
- **Tests**: Added `test_v035.py` covering bare `prepare_dispatch()` vs `DagDispatcher` mutual exclusion, rollback on failed `prepare_dispatch()`, and clean release on `finalize_dispatch()` / `collect()` / external pause.

## v0.3.4 (2026-12-22)

### Fixed (Dispatcher-Level Live Task Mutual Exclusion & Acceptance-Contract Reconciliation)
- **Unified Dispatcher-level live task mutex across all entries (`adapters.py`, `scheduler.py`, `studio.py`)**: Added thread-safe `is_task_live()`, `acquire_live()`, and `release_live()` on `Dispatcher` and enforced them across `Dispatcher.dispatch()`, `Dispatcher.prepare_dispatch()`, `DagDispatcher.start_parent()`, `DagDispatcher._schedule_ready_locked()` / `_run_subtask()`, and `Studio._dispatch_cli_async()`. Merged `Studio._dispatch_cli_async()` into a single `with self._lock:` critical section, eliminating the inter-lock race window and preventing concurrent double-execution across direct `Dispatcher`, `Studio`, and `DagDispatcher` entries.
- **Legacy ledger acceptance-contract reconciliation (`relay.py`)**: Persisted `plan_acceptance` on newly materialized subtasks and tightened `approve_plan()` + `_subtasks_match_plan()` to verify both `plan_sha256` and expected acceptance text (including legacy subtasks without `plan_acceptance`), rejecting plans whose acceptance criteria were mutated after materialization.
- **Tests**: Added `test_v034.py` covering cross-entry `Dispatcher` vs `DagDispatcher` mutual exclusion, single-lock `_dispatch_cli_async()` concurrency, and acceptance-only legacy ledger mismatch detection.

## v0.3.3 (2026-12-22)

### Fixed (Transactional Concurrency, Cross-Entry Worker Mutual Exclusion & Polling Robustness)
- **Original assignee reconciliation across handoff history (`relay.py`)**: `_subtasks_match_plan()` now verifies the original planned assignee (`coordinator_history[0]["from"]` when handoffs exist, otherwise `coordinator`) against `st["assignee"]`, preventing mismatched plan approval on handed-off subtasks.
- **Transactional concurrency gate shared across all entries (`relay.py`, `scheduler.py`)**: Extracted `_effective_plan_limit()` (fail-closed to `1` on invalid overrides) and enforced active `authorized + running` capacity inside `BEGIN IMMEDIATE` in both `claim_next_ready_subtask()` and `change(authorize/start)`.
- **Late-exiting paused subtask recovery & cross-entry worker mutex (`scheduler.py`, `studio.py`, `relay.py`)**: `DagDispatcher` now accepts `is_task_live` wired to `Studio._live_workers` (and `Studio._dispatch_cli_async()` checks `dag.is_subtask_live()` under `self._lock`), blocking dual dispatch of the same subtask across entries; `start_parent()` explicitly reclaims both orphaned `running` CLI/Mock subtasks and late-exiting `paused` subtasks before scheduling.
- **Roundtable tiny-budget tag-free cutoff & direct C1 ANSI stripping (`roundtable.py`)**: `format_discussion_context()` returns `""` when `max_bytes < len(header)` so no dangling `<peer_output_...>` tag ever appears, and strips `ANSI_ESCAPE` + `CTRL_CHARS` directly on `body`.
- **UI poll starvation & hang prevention (`studio.js`)**: Added `pollInFlight` mutex with `AbortController` 15s timeout so slow responses never starve polling and hung requests never wedge `pollInFlight`.
- **Tests**: Added `test_v033.py` covering all 4 P1 and 3 P2 regression scenarios.

## v0.3.2 (2026-12-22)

### Fixed (DAG Gate Unification, Legacy Ledger Reconciliation & Edge-Case Hardening)
- **Legacy mismatched ledger reconciliation (`relay.py`)**: `approve_plan()` now verifies existing materialized subtasks against the current plan (`plan_key`, title, assignee, and `depends_on` graph) and rejects mismatched legacy ledgers instead of silently executing stale subtasks.
- **Prevent orphaned `running` subtasks after pause/breaker restart (`scheduler.py`, `relay.py`)**: `_run_subtask()` now transitions interrupted `running` subtasks back to `paused` when exiting on `cancel`/`paused`/`plan_status != "approved"`; `start_parent()` also reclaims any orphaned `running` CLI/Mock subtasks left without a live thread via `relay.reset_orphaned_subtasks()` before scheduling.
- **Unify DAG dispatch & authorization gate (`relay.py`)**: `Relay.change()` now enforces `_check_subtask_dispatch_gate_locked()` on `authorize` and `start` for any DAG subtask (`parent_id` set), blocking bypass of parent `plan_status == "approved"`, unmerged `depends_on`, or `max_concurrent` (including aborted/paused parent plans).
- **Roundtable budget, lone-surrogate & C1 ANSI hardening (`roundtable.py`)**: Clamped `max_bytes >= 0` in `sanitize_peer_content()` and `format_discussion_context()`, enforced strict byte ceiling even under tiny budgets, stripped lone surrogates directly in `format_discussion_context()`, and extended `ANSI_ESCAPE` to strip 8-bit C1 CSI/OSC (`\x9b`/`\x9d`/`\x9c`) payloads.
- **UI poll sequence guard & release audit self-scan (`studio.js`, `test_release.py`)**: Added monotonic `pollSeq` sequence guard in `studio.js` so stale idle poll responses never stop a newly started DAG poll; `test_release.py` now scans itself as well with assembled token patterns.
- **Tests**: Added `test_v032.py` covering all 3 P1 and 6 P2 regression scenarios.

## v0.3.1 (2026-12-22)

### Fixed (Ledger Consistency, DAG Scheduler & Roundtable Hardening)
- **Block plan replacement after subtask materialization (`relay.py`)**: `set_plan` and `append_discussion(..., proposed_plan=...)` now reject overwriting a plan once subtasks exist or `plan_status` is `approved`/`paused`/`completed`/`aborted`.
- **Protect completed/aborted plans (`relay.py`)**: `abort_plan` now refuses to transition from `completed` or `aborted`.
- **Enforce concurrency bound for File/Manual subtasks & close manual merge loop (`scheduler.py`, `studio.py`)**: `DagDispatcher._schedule_ready_locked` now counts ledger-`running` subtasks (including `File`/`Manual` awaiting external collection) toward `max_concurrent`; added `DagDispatcher.on_subtask_merged()` invoked by `Studio.run` on `merge` so downstream subtasks and parent completion advance automatically after manual verification.
- **Thread-start rollback, restart race & breaker sibling guard (`scheduler.py`)**: `start_parent` blocks restarting while prior workers are still alive and creates fresh per-run `cancel`/`paused` events; `th.start()` failure rolls back the claimed subtask to `paused`, trips the breaker, and `close()`/`abort_parent()` skip `join()` on unstarted threads; `_run_subtask` skips auto-merge once `paused` or `plan_status != "approved"`; `finally` pops only its own thread entry.
- **Roundtable convergence & nonce framing (`roundtable.py`)**: `critique` now resets prior approvals in `check_convergence`; `format_discussion_context` preserves the closing `</peer_output_...>` nonce tag under truncation and sanitizes header tokens; `sanitize_peer_content` strips OSC/C1 control sequences and lone surrogates.
- **UI & Packaging (`studio.js`, `install.py`)**: `syncPoll()` now checks `r.version > s.version` to prevent out-of-order poll regressions; `install.py` now bundles `README.en.md`.
- **Tests**: Added `test_v031.py` covering all 7 P1 and P2 fixes.

## v0.3.0 (2026-12-22)

### Added
- **Multi-Agent Roundtable (`roundtable.py`)**: Structured multi-round discussion (`propose` / `critique` / `revise` / `approve`) with per-call random-nonce `<peer_output_...>` prompt-injection framing, size caps, unanimous post-latest-revision convergence, `MAX_ROUNDS_CAP`, and `cancel_event` interruption.
- **DAG Plan Validation & Ledger Support (`relay.py`, `station.py`)**: Backward-compatible JSON-body fields (`discussion`, `plan`, `plan_status`, `plan_sha256`, `parent_id`, `plan_key`, `depends_on`), Kahn topological validation (blocking cycles, self-dependencies, unknown deps, duplicate keys, inactive assignees, depth/count caps), `BEGIN IMMEDIATE` plan approval with `expected_sha256` TOCTOU guard and idempotency, SQLite WAL + `busy_timeout=5000`, and crash recovery (`Station._reset_execution`) pausing both orphaned running subtasks and their approved parent plan.
- **Bounded Concurrent DAG Auto-Dispatch (`scheduler.py`)**: `DagDispatcher` schedules ready subtasks up to `max_concurrent=2` outside the studio lock, auto-merges verified subtasks, transitions the parent to `awaiting_user` once all subtasks complete, trips a circuit breaker (`pause_plan`) on any failure or evidence mismatch, and actively kills running CLI subprocesses on `abort_plan`.
- **Studio API, UI & CLI (`studio.py`, `studio.js`, `cli.py`, `install.py`)**: Added `discuss`, `set_plan`, `approve_plan`, `pause_plan`, `abort_plan` actions; live UI polling for `dag_active` parents;「讨论记录」and「拆单计划与子任务」panels in task details; read-only `cli.py discuss <task_id>` and `cli.py subtasks <parent_id>` commands; and updated `install.py` to bundle `roundtable.py` and `scheduler.py`.
- **Tests**: Added `test_v030.py` covering roundtable convergence & prompt-injection framing, DAG validation guardrails, TOCTOU & idempotent `approve_plan`, diamond DAG bounded auto-dispatch, circuit breaker, `abort_plan` subprocess termination, startup crash recovery, Studio API/CLI concurrency, and UI/installer hooks.

## v0.2.1 (2026-12-22)

### Added
- **Controlled external CLI bridge & templates (`examples/cli_bridge.py`, `examples/cli_allowlist.example.json`)**: Zero-dependency Python bridge supporting Codex, Claude Code, Gemini CLI, and custom binaries (`shell=False`), with `--dry-run`, automatic `--artifact` `sha256` hashing, and `--test-cmd` / `--report-path` verifiable `test_receipt` generation.
- **Task archiving (`archive` / `unarchive`)**: Completed (`merged`) tasks can now be archived/unarchived in the ledger (preserving full audit history); UI overview/task center and `cli.py list` hide archived tasks by default (with a UI toggle and `--include-archived` CLI flag).
- **Strict verification UI (`merge_strict`)**: Added a「严格核验完成」modal in `studio.js` allowing users to run `merge` with `require_evidence=True` and enter an audited `override_reason` when no structured artifacts or passing test receipt exist.
- **Tests**: Added `test_v021.py` covering CLI bridge dry-run + artifact/test-receipt roundtrip through `Station`, custom provider execution & error handling, `cli_allowlist.example.json` schema validation, task archiving/unarchiving & CLI filtering, and UI hooks.

## v0.2.0 (2026-12-22)

### Added
- **Verifiable artifacts (`evidence.py`)**: Result collection now supports structured artifact entries (`{path, kind, sha256}`) and auto-verifies plain-string paths inside the station workspace, locking `sha256`, file size, and verification timestamp while rejecting path traversal, UNC paths, symlinks/junctions, missing files, and hash mismatches.
- **Test receipt verification**: Result collection supports optional `test_receipt` (`command`, `exit_code`, `passed`, `failed`, `report_path`, `report_sha256`, `finished_at`), hashing report files and rejecting failing (`exit_code != 0` / `failed > 0`) or stale (`finished_at < dispatched_at`) receipts on `deliver`.
- **Merge strong verification gate (`Station.merge`)**: `merge` re-hashes every verified artifact and test report on disk before closing a task, blocking merge if any file is missing or tampered with. Supports `require_evidence=True` with explicit audited `override_reason` persisted in `task["merge_audit"]`.
- **UI & CLI evidence visibility**: `studio.js` renders an「产物与测试证据」section in task details (`sha256` prefix, size, test summary, and merge audit); `cli.py status` runs live read-only evidence re-verification and includes `evidence_check` in JSON and `--brief` output.
- **Tests**: Added `test_v020.py` covering artifact hashing, tamper/deletion merge blocking, test receipt freshness/pass validation, `require_evidence` + `override_reason` audit, path traversal rejection, CLI live status verification, active subprocess cancellation, and old-process exit gate.

### Fixed
- **Old-process exit confirmation gate & active cancellation (P1)**: Switched `SubprocessRunner` to cancellable `Popen` so pausing a task or closing Studio actively terminates running background CLI subprocesses, and blocked re-dispatching the same task until the prior worker thread has exited (preventing duplicate concurrent execution).
- **Windows CI 8.3 short/long path mismatch**: Normalized `TemporaryDirectory` base path with `.resolve()` in `test_review.py` so `test_identity_change` and `test_history_failure` pass cleanly on GitHub Actions `windows-latest` (`RUNNER~1` vs `runneradmin`).

## v0.1.2 (2026-12-22)

### Fixed
- **Async CLI receipt & live UI polling (P2-1)**: Added explicit `text` to `dispatched_async` receipts, added `dispatched_async` handling in `studio.js` (no longer falls back to "模拟派发成功"), and added 1s `view` polling while background CLI tasks are running so the UI and open task modal refresh automatically with the latest `version`.
- **Conflict-button guard during async CLI runs (P2-2)**: Tracked active background dispatches in `Studio.state()["async_tasks"]`; while running asynchronously, the UI hides「回收结果 / 保存断点 / 提交验收」and keeps only「暂停（放弃后台回执）」with an explicit notice.
- **Unified sync/async dispatch path (P3)**: Extracted `Dispatcher.prepare_dispatch` and `Dispatcher.finalize_dispatch` so synchronous and asynchronous CLI dispatches share capability checks, `user_key` checks, and failure pause messages.
- **Worker & thread-start hardening (P3)**: Guarded background worker `resume`/`pause`/`finalize` calls with `try/except`, added rollback if `Thread.start()` fails, cleared `async_tasks` on cancel/close, and moved `scan` (`discovery.discover()`) outside `Studio._lock`.

### Docs & Tests
- Added `env_passthrough` example (e.g. `APPDATA`, `LOCALAPPDATA`, `PROGRAMDATA` for Node-based Windows CLIs) and quit behavior note to `README.md` / `README.en.md`.
- Added `test_v012.py` covering async receipt text, worker exception/invalid-receipt fallback, stale-version conflict flow, manual pause cancellation, and lock-free `scan`.

## v0.1.1 (2026-12-22)

### Fixed
- **Read-only CLI concurrency while Studio is open (P1)**: `Station(..., inspect_only=True)` no longer acquires the exclusive `lock.sqlite` write lock, allowing `cli.py list`, `status`, and `resume` to run concurrently while Studio holds the station open.
- **Non-blocking UI & async CLI dispatch (P1)**: Switched `studio.py` server from single-threaded `HTTPServer` to `ThreadingHTTPServer` with an internal `RLock`, and moved configured `SubprocessRunner` CLI dispatches to a background daemon thread so slow CLIs never freeze the UI API.
- **`cli.py status` prefix matching (P3)**: Added unique ID prefix resolution consistent with `resume`.
- **Version bump on error (P3)**: `Studio.run` now increments `version` only after a mutation succeeds (or when a failed dispatch actually transitions task state to `paused`).
- **Minimal CLI environment & quote blocking (P3)**: `SubprocessRunner` now passes only a minimal safe environment allowlist (with optional `env_passthrough`) instead of inheriting all of `os.environ`, and rejects double quotes (`"`) in `.cmd`/`.bat` allowlist arguments.

### Changed
- Clarified product positioning in `README.md` / `README.en.md` as a local-first multi-Agent task ledger and controlled dispatch workbench, and documented write-lock rules for `handoff`/`recover`.

## v0.1.0 (2026-12-22)
- Initial standalone open-source release under the MIT license.
- Isolated multi-station storage, demo mode, backup/restore, and config import/export.
- Read-only Windows environment & Agent discovery (supporting verified local symlinks/junctions while blocking UNC and mapped drives).
- Standard `dispatch_id` adapter envelopes, verified result collection (`file` & JSON), UI modal, and Chrome E2E acceptance.
- Opt-in controlled external CLI runner (`config/cli_allowlist.private.json`) and cross-entry relay CLI (`cli.py`).
- Bilingual README and GitHub Actions CI (`windows-latest` & `ubuntu-latest`).

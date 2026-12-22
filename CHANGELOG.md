# Changelog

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

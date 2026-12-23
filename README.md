# Synapse Studio · 协同工坊（v1.3.0）

**中文说明** | [English](README.en.md) | [公开契约 CONTRACTS.md](CONTRACTS.md)

轻量、离线优先、零第三方运行时依赖的多 Agent 任务账本、内置 MCP Server 与受控派发工作台。用纯 Python 3.10+ 标准库与 SQLite 提供任务状态机、断点交接、受控派发、结果回收、工作流模板与审计证据链能力（不直接调用 LLM，不自动执行 Git 合并）。

## 快速开始

- **环境要求**：Python 3.10+（内置 SQLite）与现代浏览器，无需管理员权限、API 密钥或常驻后台服务。
- **1 分钟本地演示**（纯隔离临时目录，零污染）：
  ```bash
  python -B -E -S -X utf8 demo.py
  ```
- **直接启动**：双击 `Start.cmd` 或运行 `python -B -E -S -X utf8 studio.py`。程序仅监听 `127.0.0.1` 随机端口并启用随机访问令牌，请勿对外转发启动链接。
- **标准包安装（`pyproject.toml`，零运行时依赖）**：
  ```bash
  pip install .
  synapse-studio        # 启动本地驾驶舱
  synapse-cli --help    # 命令行与 MCP 入口
  synapse-demo          # 运行 1 分钟演示
  ```
- **独立目录安装 / 便携 ZIP**：双击 `Install.cmd` 或运行 `python -B -E -S -X utf8 install.py "目标新目录"`；亦可用 `python -B -E -S -X utf8 build_release.py --out-dir dist` 生成带 SHA-256 校验和的确定性便携 ZIP。

## 核心能力

1. **体验模式与多工作站隔离**
   - 首次打开可进入「体验模式」（临时目录 + 示例成员与任务，退出即清空），或新建/打开独立的本地工作站目录。
   - 支持双人（`minimal`）、个人（`personal`）、办公（`office`）模板及成员配置导入导出；支持 SQLite 一致性快照备份与新目录恢复。
2. **只读环境与 Agent 发现（`discovery.py`）**
   - 界面「环境检测」与命令行 `python -B -E -S -X utf8 discovery.py` 共用同一只读探测内核。
   - 仅检查本地 `SYNAPSE_AGENT_DIRS`、`PATH` 与常见本地目录（含已校验的本机软链/目录联接，如 nvm、Scoop、WinGet），拒绝 UNC 网络共享与映射盘，不执行任何候选程序、不联网、不读取凭据。仅在用户手动确认后登记为 `manual` 成员。
3. **标准适配器与结果回收（`adapters.py`）**
   - 支持 `mock`、`manual`、`file`、`cli` 四种适配器，统一生成唯一 `dispatch_id` 信封并在账本记录活跃派发。
   - `file` 适配器在工作站 `data/deliveries/` 下写入 `<dispatch_id>.task.json`，前端「回收结果」或 API `action="collect"` 自动读取对应 `<dispatch_id>.result.json`（或粘贴标准结果 JSON），严格校验 `task_id`、`dispatch_id`、路径边界与状态机，拒绝旧回执与路径逃逸。
   - **可验证产物与 Merge 门禁（`evidence.py`）**：结果 JSON 支持结构化 `artifacts`（`{path, kind, sha256}`，同时兼容旧字符串）与 `test_receipt`（`command`、`exit_code`、`passed`、`failed`、`report_path`、`report_sha256`、`finished_at`）。回收时自动计算工作站内文件 `sha256` 与字节大小，拒绝测试未通过或早于派发时间的旧报告；执行 `merge` 时现场二次核验所有已登记产物与测试报告的完整性，文件缺失或被篡改将直接阻止合并，并支持 `require_evidence=True` + `override_reason` 审计落盘。
4. **受控外部 CLI 接入（默认关闭）**
   - `cli` 适配器默认关闭；仅当宿主显式传入或工作站存在本机私有文件 `config/cli_allowlist.private.json` 时启用 `SubprocessRunner`。
   - 按成员名显式白名单配置本地绝对路径 `argv` 列表，全程 `shell=False`、任务 JSON 通过 `stdin` 传入、支持超时强杀；异常退出或非法回执一律安全转回 `paused` 且绝不自动重试或自动合并。私有白名单文件受 `*.private.json` 规则保护，不会随配置导出或进入 Git。
   - 默认仅透传最小安全环境变量；若外部 CLI（例如 Windows 下的 Node 系工具）需要额外变量，可在对应条目中显式添加 `"env_passthrough": ["APPDATA", "LOCALAPPDATA", "PROGRAMDATA"]`。暂停任务或退出 Studio 时会主动终止仍在运行的后台 CLI 子进程，且旧进程完全退出前禁止对同一任务重复派发。
   - **开箱可用的 CLI 桥接模板**：仓库内提供 `examples/cli_bridge.py` 与 `examples/cli_allowlist.example.json`，可直接复制到工作站 `config/cli_allowlist.private.json` 并替换为本机路径，快速接入 **Codex**、**Claude Code**、**Gemini CLI** 或自定义脚本（支持 `--dry-run` 冒烟、`--artifact` 自动计算 `sha256`、`--test-cmd` + `--report-path` 自动生成可验证 `test_receipt`）。
5. **跨入口接力 CLI（`cli.py`）**
   - 任意外部 Agent 或脚本可通过同一命令行无缝查单、续接与交接（支持 `--station <目录>` 或环境变量 `SYNAPSE_STATION_DIR`，加 `--brief` 输出单行摘要）：
     ```bash
     python -B -E -S -X utf8 cli.py --station "工作站目录" list
     python -B -E -S -X utf8 cli.py --station "工作站目录" --brief resume "继续 关键词或任务ID"
     python -B -E -S -X utf8 cli.py --station "工作站目录" status <task_id>
     python -B -E -S -X utf8 cli.py --station "工作站目录" discuss <task_id>
     python -B -E -S -X utf8 cli.py --station "工作站目录" subtasks <parent_id>
     python -B -E -S -X utf8 cli.py --station "工作站目录" handoff <task_id> --from A --to B --reason "交接原因"
     python -B -E -S -X utf8 cli.py --station "工作站目录" recover <task_id> --to B --reason "离线恢复" --confirm
     ```
   - `list`、`status`（支持唯一前缀）、`resume`、`discuss`、`subtasks` 严格以只读模式打开账本（跳过 `lock.sqlite` 写锁，并启用 SQLite WAL 与 `busy_timeout=5000`），**即使 Studio 正开着工作站或执行子任务 DAG 也能并发查询**，绝不修改任务状态或自动建单。
   - 写命令（`handoff`、`recover`）需要独占写锁，请先退出 Studio 后执行。
6. **圆桌讨论与受控 DAG 自动派工（`roundtable.py`、`scheduler.py`）**
   - 支持多 Agent 围绕父任务进行结构化多轮圆桌讨论（`propose` / `critique` / `revise` / `approve`），采用每轮随机 nonce 不可信数据隔离防提示词注入，支持全员收敛判定、最大轮次上限与中途取消。
   - 支持 DAG 拆单计划校验（无环拓扑、无自依赖、深度/子任务数量上限、成员激活状态校验）与 `plan_sha256` 防篡改（TOCTOU）人工一次批准；批准后由 `DagDispatcher` 按依赖关系以受控并发上限（默认 `max_concurrent=2`）自动派发与自动验收子任务，遇异常自动熔断暂停计划，支持随时暂停/中止并强杀运行中的 CLI 子进程，父任务在全部子任务验收后自动进入 `awaiting_user` 等待最终人工确认。
7. **内置 Stdio MCP Server、实时 SSE 驾驶舱与工作流模板（`mcp_server.py`、`workflows.py`）**
   - 通过 `cli.py --station <目录> mcp-server` 暴露标准 MCP（7 个只读/草稿工具、5 个静态资源、2 个资源模板、2 个提示词），并将全部 16 项人审与高危操作锁死在 `FORBIDDEN_TOOLS` 内；支持 `cli.py mcp-install` 安全 dry-run/备份式注入客户端配置。
   - 驾驶舱提供 `/api/events` 实时 SSE 推送、待人审聚焦视图、分级提醒、内联 SVG DAG 与 3 套内置工作流模板（`dev-review-signoff`、`parallel-audit`、`roundtable-plan`，均只生成 `draft` 计划，绝不自动派发）。
8. **审计时间线、证据链导出、健康自检与人工确认压实（`audit.py`）**
   - 支持 `audit-export`（Markdown/JSON，内核级目录句柄/FD 钉住发布防 TOCTOU）、只读 `health`（SQLite 完整性、证据二次核验与全量备份无旁文件自检）与人工显式 `--confirm` 的 `compact`（含 WAL checkpoint busy 门禁）。

## 公开契约与稳定性

- `v1.0.0` 起冻结 SQLite Schema、CLI 子命令、MCP 协议面与本地 HTTP/SSE 契约，详见 [CONTRACTS.md](CONTRACTS.md)。

## 开发与验收

- **全量单元测试**：
  ```bash
  python -B -E -S -X utf8 -m unittest discover -v
  ```
- **可选 Chrome 浏览器端到端验收**（需 Python Playwright 与 Chrome/Chromium，可用 `SYNAPSE_CHROME_EXE` 指定浏览器路径）：
  ```bash
  python -B -X utf8 ui_checks.py
  ```

## 安全边界说明

- 本地数据以明文 JSON / SQLite 存储，面向可信单用户本地环境，不提供多租户权限隔离。
- 人工确认完成（`merge`）仅更新本地任务账本，不会自动执行 `git merge` 或 `git push`。

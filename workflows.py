"""Reusable built-in multi-agent workflow templates.

Templates render strictly into draft DAG plans validated by roundtable.validate_plan().
Applying a template NEVER auto-approves, authorizes, or dispatches any task.
"""
from copy import deepcopy

from roundtable import ANSI_ESCAPE, CTRL_CHARS, validate_plan

MAX_GOAL_LEN = 140

_TEMPLATES = (
    {
        "id": "dev-review-signoff",
        "title": "开发 → 预审 → 独立签发",
        "summary": "标准三段式研发流水线：主开发实现、只读预审把关、独立签发验收。",
        "default_max_concurrent": 1,
        "roles": [
            {"key": "developer", "label": "开发实现", "description": "负责代码实现与本地测试"},
            {"key": "reviewer", "label": "只读预审", "description": "负责 diff 审查与边界核验"},
            {"key": "auditor", "label": "独立签发", "description": "负责最终验收与签发结论"},
        ],
        "steps": [
            {
                "key": "implement",
                "role": "developer",
                "title_prefix": "实现与自测",
                "depends_on": [],
                "checks": ["核心代码实现完成", "单元测试全部通过"],
            },
            {
                "key": "pre_review",
                "role": "reviewer",
                "title_prefix": "只读代码预审",
                "depends_on": ["implement"],
                "checks": ["无阻塞缺陷或安全回退", "边界与测试覆盖确认"],
            },
            {
                "key": "signoff",
                "role": "auditor",
                "title_prefix": "独立终验签发",
                "depends_on": ["pre_review"],
                "checks": ["独立复跑验收通过", "人工最终确认"],
            },
        ],
    },
    {
        "id": "parallel-audit",
        "title": "并行审计 → 汇总裁决",
        "summary": "安全/边界与测试/回归双路并行审计，完成后汇入主审收敛结论。",
        "default_max_concurrent": 2,
        "roles": [
            {"key": "security", "label": "安全与边界审计", "description": "检查权限、注入、路径与门禁边界"},
            {"key": "quality", "label": "测试与回归审计", "description": "检查测试覆盖、并发与端到端回归"},
            {"key": "lead", "label": "汇总裁决", "description": "合并双方发现并给出放行或整改建议"},
        ],
        "steps": [
            {
                "key": "audit_security",
                "role": "security",
                "title_prefix": "安全与边界审计",
                "depends_on": [],
                "checks": ["安全与门禁负控核验完成"],
            },
            {
                "key": "audit_quality",
                "role": "quality",
                "title_prefix": "测试与回归审计",
                "depends_on": [],
                "checks": ["全量测试与回归核验完成"],
            },
            {
                "key": "synthesize",
                "role": "lead",
                "title_prefix": "汇总审计结论",
                "depends_on": ["audit_security", "audit_quality"],
                "checks": ["汇总 P0/P1/P2 清单", "给出人工拍板建议"],
            },
        ],
    },
    {
        "id": "roundtable-plan",
        "title": "多方圆桌提案 → 共识定稿",
        "summary": "主方案设计、反方风险质疑与方案收敛三步协作，适合复杂重构或架构决策。",
        "default_max_concurrent": 1,
        "roles": [
            {"key": "architect", "label": "主方案设计", "description": "提出架构、接口与拆分方案"},
            {"key": "challenger", "label": "反方质疑", "description": "挑出风险、边界遗漏与简化机会"},
            {"key": "coordinator", "label": "方案收敛", "description": "吸收反馈并输出可执行定稿"},
        ],
        "steps": [
            {
                "key": "propose",
                "role": "architect",
                "title_prefix": "主方案提案",
                "depends_on": [],
                "checks": ["明确目标、边界与关键接口"],
            },
            {
                "key": "critique",
                "role": "challenger",
                "title_prefix": "风险与边界质疑",
                "depends_on": ["propose"],
                "checks": ["列出潜在阻塞点与替代权衡"],
            },
            {
                "key": "converge",
                "role": "coordinator",
                "title_prefix": "收敛定稿方案",
                "depends_on": ["critique"],
                "checks": ["形成可执行清单待人工拍板"],
            },
        ],
    },
)

_BY_ID = {t["id"]: t for t in _TEMPLATES}


def _has_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def _clean_goal(goal: str) -> str:
    if not isinstance(goal, str):
        raise ValueError("workflow goal must be a non-empty string")
    if len(goal) > 2048:
        raise ValueError(f"workflow goal exceeds {MAX_GOAL_LEN} characters")
    if "\x00" in goal or _has_surrogate(goal):
        raise ValueError("workflow goal contains forbidden control or surrogate characters")
    cleaned = ANSI_ESCAPE.sub("", goal)
    cleaned = CTRL_CHARS.sub("", cleaned).replace("\r", " ").replace("\n", " ").strip()
    if not cleaned:
        raise ValueError("workflow goal must be a non-empty string")
    if len(cleaned) > MAX_GOAL_LEN:
        raise ValueError(f"workflow goal exceeds {MAX_GOAL_LEN} characters")
    return cleaned


def list_workflows() -> list[dict]:
    """Return a deep copy of all built-in workflow templates."""
    return deepcopy(list(_TEMPLATES))


def get_workflow(template_id: str) -> dict:
    """Return a single built-in workflow template by ID."""
    if not isinstance(template_id, str) or template_id not in _BY_ID:
        raise ValueError(f"unknown workflow template: {template_id!r}")
    return deepcopy(_BY_ID[template_id])


def assert_workflow_target_eligible(task: dict) -> None:
    """Reject applying workflow templates to subtasks, merged/archived tasks, or locked plans."""
    if not isinstance(task, dict):
        raise ValueError("invalid task snapshot")
    if task.get("parent_id"):
        raise ValueError("cannot apply workflow template to a child subtask")
    if task.get("state") == "merged" or task.get("archived"):
        raise ValueError("cannot apply workflow template to a merged or archived task")
    ps = task.get("plan_status") or "none"
    if ps not in ("none", "draft", "converged"):
        raise ValueError(f"cannot replace workflow plan in state {ps!r}")
    if task.get("subtasks"):
        raise ValueError("cannot replace workflow plan after subtasks have been materialized")


def render_workflow_plan(
    template_id: str,
    *,
    goal: str,
    role_map: dict,
    active_members=None,
    max_concurrent=None,
) -> dict:
    """Render and validate a draft DAG plan from a built-in template and role map."""
    tpl = get_workflow(template_id)
    clean_goal = _clean_goal(goal)
    if not isinstance(role_map, dict):
        raise ValueError("role_map must be an object mapping role keys to active agent names")
    if any(not isinstance(k, str) for k in role_map.keys()):
        raise ValueError("role_map keys must be strings")

    required_roles = [r["key"] for r in tpl["roles"]]
    required_set = set(required_roles)
    extra_roles = sorted(k for k in role_map.keys() if k not in required_set)
    if extra_roles:
        raise ValueError(f"unknown role key(s) for template {template_id!r}")
    missing_roles = [r for r in required_roles if r not in role_map]
    if missing_roles:
        raise ValueError(f"missing required role mapping(s): {', '.join(missing_roles)}")

    resolved_roles = {}
    for role_key in required_roles:
        raw_agent = role_map[role_key]
        if (
            not isinstance(raw_agent, str)
            or "\x00" in raw_agent
            or "\r" in raw_agent
            or "\n" in raw_agent
            or _has_surrogate(raw_agent)
            or ANSI_ESCAPE.search(raw_agent)
            or CTRL_CHARS.search(raw_agent)
        ):
            raise ValueError(f"invalid agent name for role {role_key!r}")
        agent_name = raw_agent.strip()
        if not 0 < len(agent_name) <= 64:
            raise ValueError(f"invalid agent name length for role {role_key!r}")
        resolved_roles[role_key] = agent_name

    if max_concurrent is None:
        conc = tpl["default_max_concurrent"]
    else:
        if type(max_concurrent) is not int or not 1 <= max_concurrent <= 4:
            raise ValueError("max_concurrent must be an integer between 1 and 4")
        conc = max_concurrent

    subtasks = []
    for step in tpl["steps"]:
        subtasks.append({
            "key": step["key"],
            "title": f"{step['title_prefix']}：{clean_goal}",
            "assignee": resolved_roles[step["role"]],
            "depends_on": list(step["depends_on"]),
            "acceptance": {"checks": list(step["checks"])},
        })

    draft_plan = {
        "summary": f"[模板:{tpl['id']}] {tpl['title']} — {clean_goal}",
        "max_concurrent": conc,
        "subtasks": subtasks,
    }
    return validate_plan(draft_plan, active_members=active_members)

"""自然语言操作层：把「把某个稿件的评论里像广告的删了」翻译成一串确定的动作。

设计原则（和安全设计同一条底线）：
1. 模型只能挑工具、填参数，不能自己发明动作；
2. 计划先落地成 JSON，校验不过就整份丢弃，退回关键词解析；
3. 涉及删除的一律默认演练，除非用户明确说了「真删/执行删除/apply」且界面上勾了允许；
4. 每一步都写日志，删了哪条能对上审计。
"""

from __future__ import annotations

from .i18n import tr, trf

import json
import re
from typing import Any, Callable

TOOLS: dict[str, dict[str, Any]] = {
    "find_videos": {
        "desc": "在「我的稿件」里按标题/BV 号筛选并勾选，供后续扫描。",
        "args": {"keyword": "str", "sort": "str(reply|play|pubdate)", "limit": "int"},
    },
    "scan": {
        "desc": "扫描已勾选的稿件（一条都没勾就扫全部），把评论拉进结果表。",
        "args": {"pages": "int(0=不限)", "full": "bool"},
    },
    "filter_rows": {
        "desc": "从已扫描结果里挑候选评论，供下一步删除/导出。",
        "args": {"keyword": "str", "only_hits": "bool", "has_media": "bool", "min_likes": "int"},
    },
    "delete": {
        "desc": "删除候选评论。默认只演练；dry_run=false 才会真删。",
        "args": {"dry_run": "bool", "limit": "int"},
    },
    "export": {
        "desc": "把当前结果表导出成 CSV。",
        "args": {"path": "str"},
    },
    "report": {
        "desc": "只汇报当前状态，不改任何东西。",
        "args": {},
    },
}

SYSTEM_PROMPT = """你是「评论区管家」的操作助手。用户用自然语言说要做什么，你把它翻译成固定工具的调用序列。

可用工具（只能用这些，不能发明）：
- find_videos(keyword, sort, limit)：按标题/BV 筛并勾选自己的稿件
- scan(pages, full)：扫描已勾选稿件，拉评论进结果表
- filter_rows(keyword, only_hits, has_media, min_likes)：从结果里挑候选
- delete(dry_run, limit)：删除候选；dry_run=true 只是演练
- export(path)：导出 CSV
- report()：只汇报

规则：
1. 用户没明确说「真删/直接删/执行删除」时，delete 必须 dry_run=true。
2. 只处理 UP 主自己的稿件，别想别的。
3. 步骤要少而准，最多 4 步；不确定就只 report。
4. 关键词从用户原话里取，别自己编。

输出严格 JSON，不要多余文字：
{"say":"一句话说你要干什么","steps":[{"tool":"find_videos","args":{"keyword":"稿件关键词"},"why":"先定位稿件"}]}
"""


class AgentError(Exception):
    """计划不合法（工具不存在、参数不对、模型乱答）。"""


def state_summary(state: dict[str, Any]) -> str:
    """把当前界面状态压成几行给模型看。"""
    videos = state.get("videos") or []
    selected = state.get("selected") or []
    lines = [
        f"登录：{'是' if state.get('logged_in') else '否'}",
        f"稿件总数：{len(videos)}，已勾选：{len(selected)}",
        f"结果表：{state.get('rows_total', 0)} 条，其中命中规则 {state.get('rows_hits', 0)} 条",
        f"默认演练：{'是' if state.get('dry_run', True) else '否'}，"
        f"每分钟删除 {state.get('rate', 10)} 条，每日上限 {state.get('daily_limit', 100)} 条",
    ]
    if videos:
        sample = "；".join(f"{v.get('bvid')} {str(v.get('title', ''))[:18]}" for v in videos[:8])
        lines.append(f"稿件示例：{sample}")
    return "\n".join(lines)


def build_messages(instruction: str, state: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"当前状态：\n{state_summary(state)}\n\n用户说：{instruction}"},
    ]


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "是", "真", "on")
    return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip() or default))
    except (TypeError, ValueError):
        return default


def _as_str(value: Any, default: str = "") -> str:
    return str(value).strip() if value is not None else default


def normalize_step(raw: Any) -> dict[str, Any]:
    """校验单个步骤，只保留该工具认识的参数。"""
    if not isinstance(raw, dict):
        raise AgentError("步骤不是对象")
    tool = _as_str(raw.get("tool"))
    if tool not in TOOLS:
        raise AgentError(trf("没有这个工具：{t}", t=tool or tr("空")))
    args = raw.get("args") or {}
    if not isinstance(args, dict):
        raise AgentError(trf("{t} 的参数不是对象", t=tool))

    clean: dict[str, Any] = {}
    spec = TOOLS[tool]["args"]
    for key, kind in spec.items():
        if key not in args:
            continue
        value = args[key]
        if kind.startswith("bool"):
            clean[key] = _as_bool(value)
        elif kind.startswith("int"):
            clean[key] = _as_int(value)
        else:
            clean[key] = _as_str(value)
    why = _as_str(raw.get("why"))
    if why:
        clean["_why"] = why[:60]
    return {"tool": tool, "args": clean}


def parse_plan(text: str) -> dict[str, Any]:
    """模型返回的文本 → 合法计划。解析失败一律抛 AgentError，绝不猜。"""
    text = (text or "").strip()
    if text.startswith("```"):
        parts = text.split("```")
        if len(parts) > 1:
            text = parts[1]
            if text.lstrip().startswith("json"):
                text = text.lstrip()[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise AgentError("模型没给出 JSON")
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise AgentError(trf("JSON 不合法：{e}", e=exc)) from exc
    if not isinstance(data, dict):
        raise AgentError("计划不是对象")
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise AgentError("计划里没有 steps")
    if len(raw_steps) > 6:
        raise AgentError("步骤太多，超过 6 步")
    steps = [normalize_step(s) for s in raw_steps]
    return {"say": _as_str(data.get("say"))[:120], "steps": steps}


# ----------------------------------------------------------------------
# 没有模型时的兜底：按关键词拼一个保守计划
# ----------------------------------------------------------------------
QUOTED = re.compile(r"[「“\"']([^」”\"']{1,30})[」”\"']")


def extract_keyword(instruction: str) -> str:
    match = QUOTED.search(instruction or "")
    if match:
        return match.group(1).strip()
    bv = re.search(r"BV[0-9A-Za-z]{10}", instruction or "")
    if bv:
        return bv.group(0)
    return ""


def fallback_plan(instruction: str) -> dict[str, Any]:
    """没有可用模型时，用最保守的关键词规则拼计划（纯函数，便于单测）。"""
    text = instruction or ""
    steps: list[dict[str, Any]] = []
    keyword = extract_keyword(text)

    if keyword:
        steps.append({"tool": "find_videos", "args": {"keyword": keyword},
                      "why": f"按「{keyword}」定位稿件"})
    if any(k in text for k in ("扫", "查一下", "看看", "拉一下")):
        steps.append({"tool": "scan", "args": {"pages": 1}, "why": "先扫一页看看"})
    if any(k in text for k in ("广告", "引流", "违规", "命中")):
        steps.append({"tool": "filter_rows", "args": {"only_hits": True},
                      "why": "只看规则命中的"})
    if any(k in text for k in ("删", "清掉", "清理", "清除")):
        real = any(k in text for k in ("真删", "直接删", "执行删除", "apply", "别演练"))
        steps.append({"tool": "delete", "args": {"dry_run": not real},
                      "why": "真删" if real else "默认先演练"})
    if any(k in text for k in ("导出", "csv", "报表")):
        steps.append({"tool": "export", "args": {}, "why": "导出当前结果"})
    if not steps:
        steps.append({"tool": "report", "args": {}, "why": "没听出具体动作"})
    say = "（未接入模型，按关键词理解）" + "、".join(s["tool"] for s in steps)
    return {"say": say, "steps": steps, "source": "fallback"}


def make_plan(instruction: str, state: dict[str, Any],
              client: Callable[[list[dict[str, str]]], str] | None = None) -> dict[str, Any]:
    """有模型就用模型，模型失败就退回关键词解析——始终给出一份能跑的计划。"""
    if client is not None and instruction.strip():
        try:
            raw = client(build_messages(instruction, state))
            plan = parse_plan(raw)
            plan["source"] = "ai"
            return plan
        except Exception as exc:                       # noqa: BLE001 故意的：任何失败都降级
            plan = fallback_plan(instruction)
            plan["source"] = "fallback"
            plan["note"] = f"AI 不可用，已降级为关键词：{exc}"
            return plan
    plan = fallback_plan(instruction)
    plan["source"] = "fallback"
    return plan


# ----------------------------------------------------------------------
# 安全阀
# ----------------------------------------------------------------------
REAL_HINTS = ("真删", "直接删", "执行删除", "别演练", "apply")


def apply_safety(plan: dict[str, Any], instruction: str,
                 allow_real_delete: bool, remaining_quota: int = 100) -> tuple[dict[str, Any], list[str]]:
    """删除一律降级为演练，除非界面勾了允许且用户话里也说了真删。"""
    warnings: list[str] = []
    says_real = any(hint in (instruction or "") for hint in REAL_HINTS)
    steps = []
    for step in plan.get("steps", []):
        if step["tool"] != "delete":
            steps.append(step)
            continue
        args = dict(step.get("args") or {})
        want_real = args.get("dry_run") is False
        if not (want_real and says_real and allow_real_delete):
            if want_real:
                warnings.append("没说清/没勾选「允许真删」，本次按演练执行")
            args["dry_run"] = True
        limit = _as_int(args.get("limit"), 0)
        cap = max(0, min(remaining_quota, 200))
        if limit <= 0:
            args["limit"] = cap
        else:
            args["limit"] = min(limit, cap)
        steps.append({"tool": "delete", "args": args})
    out = dict(plan)
    out["steps"] = steps
    out["warnings"] = warnings
    return out, warnings


def plan_text(plan: dict[str, Any]) -> str:
    """给用户看的计划文本。"""
    lines = [f"理解：{plan.get('say') or '（无说明）'}"]
    source = {"ai": "AI 解析", "fallback": "关键词解析"}.get(str(plan.get("source")), "解析")
    lines.append(f"来源：{source}")
    for idx, step in enumerate(plan.get("steps", []), 1):
        args = {k: v for k, v in (step.get("args") or {}).items() if not k.startswith("_")}
        arg_text = "、".join(f"{k}={v}" for k, v in args.items()) or "无参数"
        why = (step.get("args") or {}).get("_why")
        lines.append(f"{idx}. {step['tool']}（{arg_text}）" + (f"  —— {why}" if why else ""))
    for warning in plan.get("warnings") or []:
        lines.append(f"⚠ {warning}")
    if plan.get("note"):
        lines.append(f"注：{plan['note']}")
    return "\n".join(lines)


def pick_rows(rows: list[Any], args: dict[str, Any]) -> list[Any]:
    """按 filter_rows 的参数挑评论（纯函数，便于单测）。"""
    keyword = _as_str(args.get("keyword")).lower()
    only_hits = _as_bool(args.get("only_hits"))
    has_media = _as_bool(args.get("has_media"))
    min_likes = _as_int(args.get("min_likes"))
    out = []
    for row in rows:
        if row.rpid <= 0:
            continue
        if keyword and keyword not in (row.content or "").lower() \
                and keyword not in (row.uname or "").lower():
            continue
        if only_hits and not (row.matched and not row.skip_reason):
            continue
        if has_media and not (row.pictures or row.emots):
            continue
        if min_likes and int(getattr(row, "likes", 0) or 0) < min_likes:
            continue
        out.append(row)
    return out

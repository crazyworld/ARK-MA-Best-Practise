"""topic5 长任务运行器:飞书触发 → 方舟 MA Session(薄 Coordinator)→ 事件桥接。

⚠️ host-only:本模块 import ``arkagent.ark`` / ``arkagent.feishu``,只能在装了 arkagent
框架的 Gateway 宿主进程里 import/运行,**无法在 MA 云沙箱内独立 import 测试**。
纯 stdlib 的 pipeline_store / topic5_progress_card / config 才可沙箱测试。

职责(对齐 plan 波次6 line127-134 的 HC 边界):

  - ``start_job``:接飞书触发词(复盘报告/营销复盘),创建 MA Session(挂 topic5-coordinator),
    落 ``pipeline_jobs``,启动异步 SSE 消费任务。薄 Coordinator 在沙箱里跑
    ``python run_pipeline.py start --dag ... --task ... --run ...`` 驱动确定性引擎。
  - ``resume_job``:HITL 卡片回调后,把 HC 决策以 ``user.message``(``HCx pass/reject/remark: note``)
    注入原 MA Session,薄 Coordinator 据此跑 ``run_pipeline.py resume --hc {kind} --decision ...``,
    把 pipeline 从 wait_hc 拉回 running。
  - SSE 消费:``agent.tool_use`` / ``agent.message.delta`` 汇成进度文本发飞书;
    ``session.status_idle`` 时检查末尾消息是否带 HC 结构化 JSON(引擎 HumanPause → hc_pending.json
    → 薄 Agent 输出),是则把主卡切到 HITL,否则视为流程终态(成功出飞书报告/失败)。

同一 Session 同时只允许一个 SSE 消费任务,resume 前先 cancel 前一个,避免重复订阅。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import shlex
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

from arkagent.ark import ArkClient, event_error, event_progress, event_requires_action, event_text
from arkagent.feishu import FeishuSender, ResourceRef
from arkagent.session_state import is_session_resumable, session_status_from_payload
try:
    from .pipeline_store import (
        INTAKE_PHASE_CLARIFY,
        INTAKE_PHASE_TEMPLATE,
        STATUS_WAIT_INTAKE,
        FAILURE_SCOPE_SESSION,
        FAILURE_SCOPE_TASK,
        HC_KINDS,
        RETRY_STRATEGY_NODE,
        STATUS_DONE,
        STATUS_FAILED,
        STATUS_PAUSED,
        STATUS_RUNNING,
        STATUS_STOPPING,
        STATUS_STOPPED,
        STATUS_WAIT_HC,
        STATUS_WAIT_INPUT,
        PipelineJob,
        PipelineStore,
    )
    from .topic5_intake import (
        IntakeValidationError,
        clarification_text,
        has_requirement_description,
        intake_summary_text,
        intake_template_text,
        requirement_from_skill_result,
        validate_xlsx_container,
    )
    from .artifact_sync import ReplayBundleError, build_replay_bundle
    from .topic5_progress_card import (
        MAX_TOOL_LINES,
        build_progress_card,
        format_review_lines,
    )
except ImportError:  # pragma: no cover - standalone compatibility
    from pipeline_store import (
        INTAKE_PHASE_CLARIFY,
        INTAKE_PHASE_TEMPLATE,
        STATUS_WAIT_INTAKE,
        FAILURE_SCOPE_SESSION,
        FAILURE_SCOPE_TASK,
        HC_KINDS,
        RETRY_STRATEGY_NODE,
        STATUS_DONE,
        STATUS_FAILED,
        STATUS_PAUSED,
        STATUS_RUNNING,
        STATUS_STOPPING,
        STATUS_STOPPED,
        STATUS_WAIT_HC,
        STATUS_WAIT_INPUT,
        PipelineJob,
        PipelineStore,
    )
    from topic5_intake import (
        IntakeValidationError,
        clarification_text,
        has_requirement_description,
        intake_summary_text,
        intake_template_text,
        requirement_from_skill_result,
        validate_xlsx_container,
    )
    from artifact_sync import ReplayBundleError, build_replay_bundle
    from topic5_progress_card import (
        MAX_TOOL_LINES,
        build_progress_card,
        format_review_lines,
    )

log = logging.getLogger("arkagent.topic5.runner")

# 触发词:精确匹配 topic5 场景角色;命中即启动复盘报告 pipeline。
TRIGGER_KEYWORDS = ("复盘报告", "营销复盘", "活动复盘")

# 模式关键词(用户消息里带就用,不带默认 full)。demo 在 pipeline 清洗后最多取 500 条。
MODE_DEMO_KEYWORDS = ("demo", "演示", "小样本", "试跑")
MODE_FULL_KEYWORDS = ("full", "完整", "正式", "全量")

# 进度卡片 patch 节流:同一卡片至少间隔多少秒才发一次 patch,避免飞书频控。
PROGRESS_MIN_INTERVAL_SEC = 4.0
# SSE 网络断线后的有限重连:1/2/4/8/16 秒,加抖动避免大量 Gateway 同时重连。
SSE_RECONNECT_MAX_ATTEMPTS = 5
SSE_RECONNECT_BASE_DELAY_SEC = 1.0
SSE_RECONNECT_MAX_DELAY_SEC = 16.0
MAX_ACTIVITY_XLSX_BYTES = 50 * 1024 * 1024
RECOVERY_JOB_TIMEOUT_SEC = 30.0
_G3_REQUIRED_INPUT_KEYS = {
    "report_md",
    "requirement_confirmed",
    "stats_bundle",
    "chart_urls",
    "validator_rules",
}


# 允许上传（修正版）活动明细的失败节点 → 失败详情标记（与编排器 engine.SOURCE_REPLACEABLE 一致）。
SOURCE_REPLACEABLE = {"n04_run_init": "excel_source:", "n03b_activity_pull": "activity_pull:"}


def is_source_repairable_failure(job: PipelineJob) -> bool:
    """n04 Excel 校验失败，或 n03b 自动采集失败（FIX-04：改为上传活动明细）时可接收新源。"""
    marker = SOURCE_REPLACEABLE.get(job.current_phase)
    return (
        job.status == STATUS_FAILED
        and bool(marker)
        and job.failure_scope in ("", "recoverable")
        and job.retry_strategy == RETRY_STRATEGY_NODE
        and marker in (job.last_error or "")
    )


def is_collect_gate(job: PipelineJob) -> bool:
    """FIX-04：等待采集授权时，用户可不授权、改为上传活动明细。"""
    return job.status == STATUS_WAIT_HC and job.current_phase == "HC_COLLECT"


def activity_attachment_hint(job: PipelineJob) -> str:
    """Return the next allowed action; an attachment never confirms an HC gate."""
    if job.status == STATUS_WAIT_INPUT or is_source_repairable_failure(job) or is_collect_gate(job):
        return ""
    status_hints = {
        STATUS_WAIT_INTAKE: "当前正在梳理复盘需求。请先在本话题用文字描述或补充需求；活动明细会在方案确认后接收。",
        STATUS_PAUSED: "任务已暂停。请先点击“继续任务”恢复流程；发送附件不会自动继续任务。",
        STATUS_STOPPING: "任务正在暂停，请等待暂停完成后再操作；当前不接收活动明细。",
        STATUS_STOPPED: "任务已停止，不再接收活动明细；如需重新分析，请新建任务。",
        STATUS_DONE: "报告已完成，不再接收活动明细；如需分析另一份数据，请新建任务。",
        STATUS_FAILED: "任务执行失败，当前节点不支持更换活动明细。请通过任务卡片重试或新建任务。"
                       "（自动采集失败或 Excel 校验失败时可直接上传活动明细 .xlsx）",
    }
    if job.status in status_hints:
        return status_hints[job.status]
    if job.status == STATUS_WAIT_HC:
        gate = {
            "n01_hc_requirement": "G1",
            "n03_hc_plan": "G2",
            "n10_hc_opinion": "N10",
            "n17_validate": "G3",
            "n21_hc_user": "G4",
            "n_hc7_escalate": "HC7",
            "n_user_escalate": "USER_ESCALATE",
            "n03b_activity_pull": "HC_COLLECT",
        }.get(job.current_phase, job.current_phase)
        return {
            "G1": "当前等待 G1 需求确认。请先在需求卡片中提交，再完成 G2 方案确认后上传活动明细。",
            "G2": "当前等待 G2 方案确认。请先在方案卡片中点击“通过”，再上传活动明细 `.xlsx`。",
            "N10": (
                "当前等待 N10 观点与 UGC 标签确认。请在审核卡片中核对定义、边界和原帖后点击“通过”；"
                "确认后继续第二轮标注，无需重新完成 G1/G2 或上传活动明细。本次附件未替换原数据。"
            ),
            "G3": "报告正在等待质检结果，请等待质检完成；当前不接收新的活动明细。",
            "G4": "当前等待 G4 报告终验。请查看交付报告并在终验卡片中确认，无需再次上传活动明细。",
            "HC7": "当前等待异常升级处理。请在异常审核卡片中处理问题；当前不接收新的活动明细。",
            "USER_ESCALATE": "当前等待终验升级处理。请在当前审核卡片中处理问题；当前不接收新的活动明细。",
        }.get(gate, "当前等待人工审核。请先完成当前审核卡片中的确认；发送附件不会推进审核流程。")
    return "任务正在处理中，当前不接收新的活动明细。请等待下一步通知，无需重复上传原数据。"


def _event_contract_text(event: dict) -> str:
    """Return exact durable-pipeline envelopes from tool stdout."""
    if event.get("type") != "agent.tool_result":
        return ""
    body = event_text(event)
    if (
        "HC_PENDING " in body
        or "FINAL_RESULT " in body
        or "INTAKE_RESULT " in body
        or re.search(r"\bstatus\s*[:=]\s*failed\b", body, re.IGNORECASE)
    ):
        return body
    return ""


def _latest_turn_events(events: list[dict]) -> list[dict]:
    """Keep only events after the most recent user message."""
    last_user_index = max(
        (
            index
            for index, event in enumerate(events)
            if event.get("type") == "user.message"
        ),
        default=-1,
    )
    return events[last_user_index + 1:]


def normalize_user_text(text: str, mentioned_bot: bool = False) -> str:
    """群聊入站先去掉开头的 @机器人,避免机器人名称参与命令/触发词判断。"""
    normalized = text.strip()
    if mentioned_bot:
        normalized = re.sub(r"^(?:@\S+\s*)+", "", normalized).strip()
    return normalized


def parse_trigger(text: str) -> Optional[str]:
    """返回 mode(demo|full),不是触发消息返回 None。"""
    if not text:
        return None
    lower = text.strip().lower()
    if not any(kw in text for kw in TRIGGER_KEYWORDS):
        return None
    if any(kw in lower for kw in MODE_DEMO_KEYWORDS):
        return "demo"
    if any(kw in lower for kw in MODE_FULL_KEYWORDS):
        return "full"
    return "full"


# ---- 事件解析 --------------------------------------------------------------


# 兜底"文本意图检测":Agent 违约(说要输出 HC JSON 但没真输出)时,文本出现 HC 关键词
# + 明确"等确认"意图,就伪造占位 payload,免得 pipeline 被吞。
_HC_INTENT_KEYWORDS = (
    "等用户",
    "等你审",
    "请审核",
    "请点击卡片",
    "等待用户",
    "等待确认",
    "点击卡片确认",
    "确认后继续",
    "人工关卡",
    "输出 HC",
)


def extract_hc_payload(text: str) -> Optional[dict]:
    """从 agent.message 正文里抠出 HC 结构化 JSON;抠不到返回 None。

    薄 Coordinator 在引擎 HumanPause 后读 ``hc_pending.json``,在 end_turn 前落一个:

        {"hc": "G3", "node": "n17_validate", "prompt": "...", "expect": [...]}

    正文允许穿插其它文本,JSON 块本身必须完整可解析。``hc`` 必须命中 HC_KINDS。
    """
    if not text:
        return None
    decoder = json.JSONDecoder()
    payload: Optional[dict] = None
    for start in (match.start() for match in re.finditer(r"\{", text)):
        try:
            value, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            value = _repair_truncated_json_object(text[start:])
        if isinstance(value, dict):
            hc_kind = value.get("hc") or value.get("hc_kind")
            if hc_kind not in HC_KINDS:
                continue
            payload = dict(value)
            payload["hc"] = hc_kind
            break
    return payload


def _hc_payload_score(payload: dict) -> tuple[int, int]:
    """Prefer complete gate payloads when one turn emits multiple snapshots."""
    context = payload.get("review_context")
    score = 0 if payload.get("__fallback__") else 10
    if isinstance(context, dict):
        score += 10
        hc_kind = payload.get("hc")
        if hc_kind == "G2":
            score += sum(
                10
                for key in ("analysis_plan", "execution_plan", "selected_modules")
                if isinstance(context.get(key), dict)
            )
        elif hc_kind == "N10":
            score += sum(
                10
                for key in ("opinion_candidates", "ugc_category_list")
                if isinstance(context.get(key), dict)
            )
        elif hc_kind == "G3" and isinstance(context.get("qc_report"), dict):
            score += 50
        elif hc_kind == "G4":
            draft = context.get("delivery_draft")
            if isinstance(draft, dict) and draft.get("revision_id"):
                score += 50
    return score, len(json.dumps(payload, ensure_ascii=False))


def _best_hc_payload(collected: list[str]) -> Optional[dict]:
    candidates = [
        payload
        for text in collected
        for payload in [extract_hc_payload(text)]
        if payload is not None
    ]
    if not candidates:
        return None
    # A single Agent turn may internally pass G3 and continue to G4 before it
    # becomes idle. Never let a richer historical G3 payload outrank the later
    # gate; only compare snapshots belonging to the last emitted HC kind.
    latest_hc = candidates[-1]["hc"]
    return max(
        (payload for payload in candidates if payload["hc"] == latest_hc),
        key=_hc_payload_score,
    )


def _repair_truncated_json_object(candidate: str) -> Optional[dict]:
    """Repair only an otherwise complete JSON object missing trailing closers."""
    value = candidate.strip()
    stack: list[str] = []
    in_string = False
    escaped = False
    pairs = {"}": "{", "]": "["}
    for char in value:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            stack.append(char)
        elif char in "}]":
            if not stack or stack.pop() != pairs[char]:
                return None
    if in_string or not stack or len(stack) > 3:
        return None
    suffix = "".join("}" if opener == "{" else "]" for opener in reversed(stack))
    try:
        repaired = json.loads(value + suffix)
    except json.JSONDecodeError:
        return None
    return repaired if isinstance(repaired, dict) else None


INTAKE_RESULT_MARKER = "INTAKE_RESULT "
INTAKE_STATUSES = ("ready", "need_clarification", "blocked", "need_input")
# 需求口径预检失败回注 Skill 修正的上限；超限判失败，避免无限循环。
INTAKE_REPAIR_MAX = 3


def extract_intake_result(texts: list[str]) -> dict:
    """取本轮最后一个 ``INTAKE_RESULT {json}``（intake_result.py emit 的唯一交接行）。"""
    decoder = json.JSONDecoder()
    for text in reversed(texts or []):
        index = (text or "").rfind(INTAKE_RESULT_MARKER)
        while index >= 0:
            try:
                value, _ = decoder.raw_decode(text[index + len(INTAKE_RESULT_MARKER):].lstrip())
            except json.JSONDecodeError:
                value = None
            if isinstance(value, dict) and value.get("status") in INTAKE_STATUSES:
                return value
            index = text.rfind(INTAKE_RESULT_MARKER, 0, index)
    return {}


def build_start_prompt(mode: str, user_message: str, *, intake: str) -> str:
    """开场消息：intake=skill 先按 Skill 受理需求；intake=skip（demo）直接启动编排器。"""
    return (
        f"[topic5] 触发词=复盘报告 mode={mode} intake={intake}\n"
        f"请按 topic5-coordinator system prompt 驱动 run_pipeline.py 执行复盘报告 pipeline。\n"
        f"用户原始消息:{user_message}"
    )


def extract_project_dir(text: str) -> Optional[str]:
    """解析 Coordinator 的 ``[run_dir]`` / ``[project_dir]`` 状态标记(沙箱 run 目录)。"""
    if not text:
        return None
    match = re.search(r"(?m)^\[(?:run_dir|project_dir)\]\s+([^\r\n]+?)\s*$", text)
    if not match:
        return None
    raw = match.group(1).strip().strip("`")
    return raw or None


def detect_hc_intent(text: str) -> Optional[str]:
    """兜底:Agent 违约时,从文本里嗅出它**想**触发的 HC 门。

    文本同时包含某个 HC 门名(G1/G2/N10/G3/G4/HC7/USER_ESCALATE)**和**至少一个意图
    关键词时,认为 Agent 在表达要触发 HC 但未落 JSON,返回该门名;调用方用空 payload 兜住。
    """
    if not text:
        return None
    hc_kind: Optional[str] = None
    for kind in HC_KINDS:
        if kind in text:
            hc_kind = kind
            break
    if hc_kind is None:
        return None
    if not any(kw in text for kw in _HC_INTENT_KEYWORDS):
        return None
    return hc_kind


def build_hc_fallback_payload(job: PipelineJob, hc_kind: str, collected_messages: list[str]) -> dict:
    """Agent 违约时的占位 HC payload:只带门名 + 兜底标记,不猜测业务字段。"""
    return {
        "hc": hc_kind,
        "mode": job.mode,
        "project_dir": job.project_dir,
        "__fallback__": True,
        "agent_message_tail": (collected_messages[-1] if collected_messages else "")[-400:],
    }


def _g3_auto_decision(payload: dict) -> tuple[str, str]:
    """Validate an independent Validator result and choose the internal G3 decision."""
    context = payload.get("review_context")
    qc = context.get("qc_report") if isinstance(context, dict) else None
    if not isinstance(qc, dict):
        stale = isinstance(context, dict) and context.get("qc_report_stale")
        raise ValueError("G3 缺少独立 Validator 结果"
                         + ("（validation/qc_report.json 仍是上一版报告的结果）" if stale else ""))
    metadata = qc.get("qc_metadata") or {}
    execution_ref = qc.get("execution_ref") or {}
    subject = qc.get("subject") or {}
    report_ref = context.get("report_ref") or {}
    input_keys = {
        item.get("key")
        for item in (metadata.get("input_artifacts") or [])
        if isinstance(item, dict) and item.get("sha256")
    }
    # 逐项列出缺口，失败信息写清具体缺哪个字段（不再只给一句笼统结论）。
    checks = {
        "validator": qc.get("validator") == "topic5-validator",
        "subject.artifact_id": bool(subject.get("artifact_id")),
        "subject.sha256": bool(subject.get("sha256")),
        "subject=当前报告版本": not report_ref or (
            subject.get("artifact_id") == report_ref.get("artifact_id")
            and subject.get("sha256") == report_ref.get("sha256")),
        "execution_source": bool(qc.get("execution_source")),
        "rules_version": bool(qc.get("rules_version")),
        "validator_version": bool(qc.get("validator_version")),
        "qc_metadata.mode": metadata.get("mode") == "independent-agent",
        "qc_metadata.validator_id": metadata.get("validator_id") == "topic5-validator",
        "execution_ref": all(execution_ref.get(key)
                             for key in ("task_id", "run_id", "attempt_id")),
        "input_artifacts": _G3_REQUIRED_INPUT_KEYS.issubset(input_keys),
    }
    missing = [name for name, ok in checks.items() if not ok]
    if missing:
        raise ValueError("G3 Validator 结果缺少独立身份、版本或完整输入绑定："
                         + "、".join(missing))

    p0_count = int(qc.get("p0_count") or 0)
    has_p0 = bool(qc.get("has_p0"))
    if has_p0 != (p0_count > 0):
        raise ValueError("G3 Validator 的 has_p0 与 p0_count 不一致")
    if not has_p0:
        return "pass", "Validator P0=0，内部自动放行"

    issues = [
        item for item in (qc.get("issues") or [])
        if isinstance(item, dict) and item.get("severity") == "P0"
    ]
    if len(issues) < p0_count:
        raise ValueError("G3 Validator 的 P0 明细少于 p0_count")
    summaries = [
        str(item.get("evidence") or item.get("title") or item.get("id") or "未命名 P0")
        for item in issues[:5]
    ]
    suffix = f"；另有 {p0_count - len(summaries)} 项" if p0_count > len(summaries) else ""
    return (
        "reject",
        f"Validator P0={p0_count}，内部自动返修：{'；'.join(summaries)}{suffix}",
    )


# ---- Runner ----------------------------------------------------------------


@dataclass
class Topic5Config:
    """topic5 运行器所需的方舟资源常量(来自 ma-resources/skill_ids.json 汇总)。"""

    coordinator_agent_id: str
    environment_id: str
    memory_store_id: str = ""  # 会被平台自动挂到沙箱 /mnt/memory/;为空则不挂
    vault_ids: tuple[str, ...] = ()
    session_timeout_sec: int = 6 * 3600
    # 过程文件同步根目录（空=不同步）；回放来源 job（空=真实取数）。
    artifact_sync_dir: str = ""
    replay_job_id: str = ""


@dataclass
class _ProgressState:
    """一次 pipeline 的进度卡片本地状态(runner 内部使用)。"""

    started_at_wall: float = field(default_factory=time.time)
    tool_lines: deque = field(default_factory=lambda: deque(maxlen=MAX_TOOL_LINES))
    overflow: int = 0
    last_patch_at: float = 0.0
    last_signature: str = ""

    def push_tool_line(self, line: str) -> None:
        if len(self.tool_lines) == self.tool_lines.maxlen:
            self.overflow += 1
        self.tool_lines.append(line)


class Topic5Runner:
    """飞书 ↔ 方舟 MA topic5 pipeline 的桥接器。"""

    def __init__(
        self,
        ark: ArkClient,
        feishu: FeishuSender,
        store: PipelineStore,
        config: Topic5Config,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        card_sender: Optional["Topic5CardSenderProtocol"] = None,
        artifact_sync=None,
        extra_headers: Optional[dict] = None,
    ):
        self._ark = ark
        # BYOK：Agent 走 bmc-llm-relay 时按请求附加的鉴权 Header；只经 _send_message 使用，
        # 不记日志、不落库、不拼进消息正文（Header 值即 relay Key）。
        self._extra_headers = extra_headers
        self._feishu = feishu
        self._store = store
        self._config = config
        self._loop = loop
        self._card_sender = card_sender  # 由 topic5_hitl 注入
        self._artifact_sync = artifact_sync
        self._start_lock = asyncio.Lock()
        self._active_streams: dict[str, asyncio.Task] = {}
        self._progress: dict[str, "_ProgressState"] = {}
        self._card_locks: dict[str, asyncio.Lock] = {}
        self._intake_repairs: dict[str, int] = {}

    async def _send_message(self, session_id: str, text: str) -> None:
        """向 MA Session 注入 user.message 的唯一入口（启动、HC 续跑、重试、/continue 均经此）。

        BYOK 鉴权 Header 按请求生效、不持久化：漏带则该次模型请求被 relay 拒绝（topic6 已踩坑）。
        """
        await self._ark.send_message(session_id, text, extra_headers=self._extra_headers)

    def bind_card_sender(self, sender: "Topic5CardSenderProtocol") -> None:
        self._card_sender = sender

    def get_job(self, job_id: str) -> Optional[PipelineJob]:
        return self._store.get_job(job_id)

    def claim_paused_resume(self, job_id: str) -> bool:
        return self._store.claim_paused_resume(job_id)

    def restore_paused(self, job_id: str, reason: str) -> None:
        self._store.mark_paused(job_id, reason)

    # ---- 入口 --------------------------------------------------------------

    async def start_job(
        self,
        *,
        chat_id: str,
        thread_id: str,
        user_open_id: str,
        mode: str,
        user_message: str,
        user_vault_id: str = "",
        root_message_id: str = "",
        user_id: str = "",
        chat_type: str = "",
    ) -> PipelineJob:
        """串行化创建动作，但运行期按话题隔离，允许多个 Job 并发。"""
        async with self._start_lock:
            return await self._start_job_locked(
                chat_id=chat_id,
                thread_id=thread_id,
                user_open_id=user_open_id,
                mode=mode,
                user_message=user_message,
                user_vault_id=user_vault_id,
                root_message_id=root_message_id,
                user_id=user_id,
                chat_type=chat_type,
            )

    async def start_routed_job(
        self,
        *,
        task_id: str,
        chat_id: str,
        thread_id: str,
        user_open_id: str,
        mode: str,
        user_message: str,
        root_message_id: str,
        user_vault_id: str = "",
        existing_session_id: str = "",
        on_session_created: Optional[Callable[[str], None]] = None,
        on_job_created: Optional[Callable[[PipelineJob], None]] = None,
        user_id: str = "",
        chat_type: str = "",
    ) -> PipelineJob:
        if mode not in ("demo", "full"):
            raise Topic5RunnerError(f"不支持的 Topic5 mode: {mode}")
        async with self._start_lock:
            return await self._start_job_locked(
                chat_id=chat_id,
                thread_id=thread_id,
                user_open_id=user_open_id,
                mode=mode,
                user_message=user_message,
                user_vault_id=user_vault_id,
                root_message_id=root_message_id,
                task_id=task_id,
                existing_session_id=existing_session_id,
                skip_topic_guard=True,
                on_session_created=on_session_created,
                on_job_created=on_job_created,
                user_id=user_id,
                chat_type=chat_type,
            )

    async def _start_job_locked(
        self,
        *,
        chat_id: str,
        thread_id: str,
        user_open_id: str,
        mode: str,
        user_message: str,
        user_vault_id: str = "",
        root_message_id: str = "",
        task_id: str = "",
        existing_session_id: str = "",
        skip_topic_guard: bool = False,
        on_session_created: Optional[Callable[[str], None]] = None,
        on_job_created: Optional[Callable[[PipelineJob], None]] = None,
        user_id: str = "",
        chat_type: str = "",
    ) -> PipelineJob:
        # 主时间线每条触发消息都会创建独立话题，因此 thread_id 为空时不做全局门禁。
        # 若用户在已有话题内再次发触发词，只阻止该话题重复启动；其他话题不受影响。
        existing = self._store.get_active_job_by_topic(chat_id, thread_id)
        if task_id:
            task_job = self._store.get_job_by_task(task_id)
            if task_job:
                return task_job
        if existing and not skip_topic_guard:
            state = "等待审核" if existing.status == STATUS_WAIT_HC else "运行中"
            raise Topic5RunnerError(
                f"当前话题已有复盘报告任务{state}"
                f"(mode={existing.mode},phase={existing.current_phase})。"
                "请等待当前话题任务结束，或在主会话发起新任务。"
            )

        resources = []
        if self._config.memory_store_id:
            resources.append(
                {
                    "type": "memory_store",
                    "memory_store_id": self._config.memory_store_id,
                    "access": "read_only",
                }
            )
        env_overrides = {"FEISHU_USER_OPEN_ID": user_open_id}
        if task_id:
            env_overrides["TOPICX_TASK_ID"] = task_id
        if self._config.memory_store_id:
            env_overrides["TOPIC5_MEMORY_STORE_ID"] = self._config.memory_store_id
        if self._config.replay_job_id and not existing_session_id:
            replay_resource, replay_path = await self._upload_replay_bundle()
            resources.append(replay_resource)
            env_overrides["TOPIC5_REPLAY_BUNDLE"] = replay_path
        vault_ids = list(
            dict.fromkeys(
                vault_id
                for vault_id in (*self._config.vault_ids, user_vault_id)
                if vault_id
            )
        )
        create_kwargs = {
            "vault_ids": vault_ids,
            "env_overrides": env_overrides,
            "resources": resources,
        }
        if task_id:
            create_kwargs["title"] = f"topicx/{task_id}/topic5"
        session_id = existing_session_id or await self._ark.create_session(
            self._config.coordinator_agent_id,
            self._config.environment_id,
            **create_kwargs,
        )
        if on_session_created is not None:
            on_session_created(session_id)
        job = self._store.create_job(
            chat_id=chat_id,
            thread_id=thread_id,
            user_open_id=user_open_id,
            ma_session_id=session_id,
            mode=mode,
            project_dir="",
            root_message_id=root_message_id,
            task_id=task_id,
            user_id=user_id,
            chat_type=chat_type,
        )
        if on_job_created is not None:
            on_job_created(job)
        self._store.append_receipt(
            receipt_type="message.ack",
            sender="project_agent",
            recipient="topic5_coordinator",
            job_id=job.job_id,
            correlation_id=task_id or job.job_id,
            payload={"mode": mode, "session_id": session_id},
            message_id=f"{job.job_id}:message_ack",
        )
        log.info(
            "topic5 start_job job=%s session=%s mode=%s chat=%s user=%s",
            job.job_id, session_id, mode, chat_id, user_open_id,
        )

        # 原版 Phase1 v1.12 Step0：demo 沿用固定样例 G1 表单；full 走自然语言入口——
        # 已附带需求描述立即交 Skill，只唤起未描述则原样发送 Intake 模板并等待描述。
        send_template = mode != "demo" and not has_requirement_description(user_message)
        prompt = build_start_prompt(
            mode, user_message, intake="skip" if mode == "demo" else "skill")
        state = _ProgressState()
        self._progress[job.job_id] = state
        self._card_locks[job.job_id] = asyncio.Lock()
        card = build_progress_card(
            job=job, status=STATUS_RUNNING, elapsed_sec=0, tool_lines=[], overflow=0,
        )
        try:
            if root_message_id:
                # 话题模式:首发进度卡回复触发消息并开启话题,拿回新卡 message_id + thread_id。
                message_id, topic_thread_id = await self._loop_run(
                    lambda: self._feishu.send_interactive_card_in_thread(root_message_id, card)
                )
                if topic_thread_id:
                    self._store.set_topic_thread_id(job.job_id, topic_thread_id)
                    job.topic_thread_id = topic_thread_id
            else:
                message_id = await self._loop_run(
                    lambda: self._feishu.send_interactive_card(chat_id, card)
                )
        except Exception as error:  # noqa: BLE001
            log.warning("topic5 progress card init failed job=%s: %s", job.job_id, error)
            message_id = None
        if message_id:
            self._store.set_progress_card_message_id(job.job_id, message_id)
            job.progress_card_message_id = message_id
            state.last_signature = self._signature(card)

        if send_template:
            self._store.mark_wait_intake(job.job_id, INTAKE_PHASE_TEMPLATE)
            await self._render_and_patch(job.job_id, status=STATUS_WAIT_INTAKE, force=True)
            await self.reply_for_job(job, intake_template_text())
            return self._store.get_job(job.job_id) or job
        task = self._spawn_stream(job, first_user_message=prompt)
        self._active_streams[session_id] = task
        return job

    async def handle_intake_reply(
        self, *, chat_id: str, thread_id: str, user_open_id: str, text: str,
    ) -> bool:
        """话题内需求描述/补充（无需 @）：只在 wait_intake 时接收，原子认领后回注 Session。"""
        note = (text or "").strip()
        if not note:
            return False
        job = self._store.get_wait_intake_job(chat_id, thread_id, user_open_id)
        if job is None:
            return False
        phase = self._store.claim_intake_reply(job.job_id)
        if phase is None:
            await self.reply_for_job(job, "上一条补充正在处理，请稍候。")
            return True
        if phase == INTAKE_PHASE_TEMPLATE:
            message = build_start_prompt(job.mode, note, intake="skill")
        else:
            message = f"[topic5-intake] 用户补充: {note}"
        await self.reply_for_job(job, "已收到补充，正在更新需求理解。")
        refreshed = self._store.get_job(job.job_id) or job
        await self.resume_job(refreshed, message)
        return True

    async def _handle_intake_result(self, job: PipelineJob, intake: dict) -> None:
        """消费 INTAKE_RESULT：转达问题 / 判失败 / 冻结需求并展示 HC-T5-0 后启动编排器。"""
        status = intake.get("status")
        if status == "need_input":
            self._store.mark_wait_intake(job.job_id, INTAKE_PHASE_CLARIFY)
            await self._render_and_patch(job.job_id, status=STATUS_WAIT_INTAKE, force=True)
            await self.reply_for_job(job, intake_template_text())
            return
        if status == "need_clarification":
            self._store.mark_wait_intake(job.job_id, INTAKE_PHASE_CLARIFY)
            await self._render_and_patch(job.job_id, status=STATUS_WAIT_INTAKE, force=True)
            await self.reply_for_job(job, clarification_text(intake))
            return
        if status == "blocked":
            reason = ("intake_blocked: " + str(intake.get("reason") or "关键词口径无法形成"))[:400]
            self._store.mark_failed(job.job_id, reason)
            await self._render_and_patch(job.job_id, status=STATUS_FAILED, error=reason, force=True)
            return
        try:
            requirement = requirement_from_skill_result(intake)
        except IntakeValidationError as error:
            count = self._intake_repairs.get(job.job_id, 0) + 1
            self._intake_repairs[job.job_id] = count
            if count > INTAKE_REPAIR_MAX:
                reason = f"intake_invalid: 口径预检连续 {INTAKE_REPAIR_MAX} 次未通过：{error}"[:400]
                self._store.mark_failed(job.job_id, reason)
                await self._render_and_patch(
                    job.job_id, status=STATUS_FAILED, error=reason, force=True)
                return
            log.warning("topic5 intake requirement invalid job=%s: %s", job.job_id, error)
            await self.resume_job(job, f"[topic5-intake] 口径校验失败: {error}")
            return
        self._intake_repairs.pop(job.job_id, None)
        # 审计：以已处理的 G1 记录冻结快照（进度卡持续展示），操作人标明为能力自动采用。
        audit = json.dumps(requirement, ensure_ascii=False, separators=(",", ":"))
        event_id = self._store.append_hc_event(
            job.job_id, "G1", {"node": "n01_hc_requirement", "source": "skill_auto_adopted"})
        self._store.resolve_hc_event(
            event_id, "pass", audit, operator_label="关键词生成能力自动采用")
        await self.reply_for_job(job, intake_summary_text(requirement))
        note = await self.attach_requirement_payload(job, requirement, event_id)
        # 离开受理阶段：后续空闲按编排器契约判定，不再按「受理未交接」处理。
        self._store.update_phase(job.job_id, "n01_hc_requirement")
        refreshed = self._store.get_job(job.job_id) or job
        await self.resume_job(refreshed, f"[topic5-intake] ready requirement: {note}")

    async def resume_job(self, job: PipelineJob, decision_message: str) -> None:
        """HITL 卡片回调路径:注入 user.message(``HCx pass/reject/remark: note``)后重订 SSE。"""
        prev = self._active_streams.get(job.ma_session_id)
        if (
            prev is not None
            and prev is not asyncio.current_task()
            and not prev.done()
        ):
            prev.cancel()
        self._store.resume_running(job.job_id, next_phase=job.current_phase)
        if job.job_id not in self._progress:
            self._progress[job.job_id] = _ProgressState()
        await self._render_and_patch(job.job_id, status=STATUS_RUNNING, force=True)
        task = self._spawn_stream(job, first_user_message=decision_message)
        self._active_streams[job.ma_session_id] = task

    async def wait_for_activity_file(self, job: PipelineJob) -> None:
        """G2 已确认后暂停在宿主侧，等待活动 Excel 到位。"""
        self._store.mark_wait_input(job.job_id)
        await self._render_and_patch(
            job.job_id, status=STATUS_WAIT_INPUT, force=True
        )
        await self.reply_for_job(
            job,
            "G2 方案已确认。请在当前话题上传活动明细 `.xlsx` 文件；"
            "文件校验成功后将自动进入生产 Run。",
        )

    async def resume_after_activity_file(self, job: PipelineJob) -> None:
        """文件挂载完成后，把引用注入 G2 ConfirmedPlan 并自动续跑。"""
        if not job.source_file_id or not job.source_file_mount_path:
            raise Topic5RunnerError("活动明细文件尚未完成挂载")
        marker = SOURCE_REPLACEABLE.get(job.current_phase)
        source_replacement = (
            job.status == STATUS_RUNNING
            and bool(marker)
            and job.retry_strategy == RETRY_STRATEGY_NODE
            and marker in (job.last_error or "")
        )
        if source_replacement:
            await self.reply_for_job(
                job,
                f"修正版数据文件已挂载：`{job.source_file_name}`。"
                "正在更新源文件引用并重试校验节点。",
            )
            try:
                resumed = await self.continue_job(
                    chat_id=job.chat_id,
                    thread_id=job.topic_thread_id or job.thread_id,
                    user_open_id=job.user_open_id,
                )
                if resumed is None:
                    raise Topic5RunnerError("未找到待重试的源文件校验任务")
            except Exception:
                self._store.mark_failed(
                    job.job_id,
                    job.last_error or "excel_source: 修正版启动重试失败",
                    retry_strategy=RETRY_STRATEGY_NODE,
                )
                await self._render_and_patch(
                    job.job_id,
                    status=STATUS_FAILED,
                    error=job.last_error,
                    force=True,
                )
                raise
            return
        source_note = json.dumps(
            {"source_file": self.activity_source_payload(job)},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if is_collect_gate(job):
            # 用户放弃自动采集、改为上传：以 HC_COLLECT upload 续跑，n03b 直接沿用该文件。
            await self.reply_for_job(job, f"已收到活动明细 `{job.source_file_name}`，不再自动采集，继续生产 Run。")
            await self.resume_job(job, f"HC_COLLECT upload: {source_note}")
            return
        await self.reply_for_job(
            job,
            f"数据文件已校验：`{job.source_file_name}`。正在自动启动生产 Run。",
        )
        await self.resume_job(job, f"G2 pass: {source_note}")

    async def attach_activity_file(
        self,
        *,
        chat_id: str,
        thread_id: str,
        user_open_id: str,
        resource: ResourceRef,
    ) -> PipelineJob:
        """校验飞书活动明细，默认让流水线直接从原附件下载到沙箱。

        允许 G2 确认后的 input 阶段上传；也允许 n04 源 Excel 校验失败后上传
        修正版。其他失败节点不能换源。同一阶段最后一次成功认领的唯一 mount_path
        会写入 pipeline_jobs，并注入 ConfirmedPlan。
        """
        job = self._store.get_active_job_by_session_key(
            chat_id, thread_id, user_open_id
        )
        if job is None:
            job = self._store.get_resumable_job_by_session_key(
                chat_id, thread_id, user_open_id
            )
        if job is None:
            raise Topic5AttachmentStateError("当前话题没有可接收活动明细的任务，请进入目标任务话题后操作。")
        hint = activity_attachment_hint(job)
        if hint:
            raise Topic5AttachmentStateError(hint)
        source_replacement = is_source_repairable_failure(job)
        if resource.type != "file":
            raise Topic5RunnerError("活动明细仅支持 .xlsx 文件，请上传 Excel 文件附件。")
        file_name = (resource.file_name or "").strip()
        if not file_name.lower().endswith(".xlsx"):
            raise Topic5RunnerError("活动明细仅支持 .xlsx 文件")
        message_id = resource.message_id
        if not message_id:
            raise Topic5RunnerError("文件消息缺少 message_id，无法下载附件")

        try:
            data = await self._loop_run(
                lambda: self._feishu.download_resource(
                    message_id, resource.file_key, resource.type
                )
            )
        except Exception as error:  # noqa: BLE001
            log.exception(
                "topic5 activity file download failed job=%s name=%s",
                job.job_id,
                file_name,
            )
            raise Topic5RunnerError("Excel 下载失败，请稍后重试") from error
        if not data:
            raise Topic5RunnerError("上传的 Excel 文件为空")
        if len(data) > MAX_ACTIVITY_XLSX_BYTES:
            raise Topic5RunnerError("Excel 文件超过 50 MiB 上限")
        try:
            validate_xlsx_container(data)
        except IntakeValidationError as error:
            raise Topic5RunnerError(str(error)) from error

        mount_path = (
            f"topic5_activity_detail_{job.job_id}_{uuid.uuid4().hex[:8]}.xlsx"
        )
        if await self.input_transport_for_job(job) == "feishu_resource":
            # Persist only non-secret immutable source metadata. Reuse the
            # existing source pointer column so recovery retains the reference.
            source_id = "feishu:" + json.dumps({
                "transport": "feishu_resource",
                "message_id": message_id,
                "file_key": resource.file_key,
                "sha256": hashlib.sha256(data).hexdigest(),
            }, separators=(",", ":"))
        else:
            try:
                source_id = await self._ark.upload_file(
                    file_name,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    data,
                )
                await self._ark.add_session_file(job.ma_session_id, source_id, mount_path)
            except Exception as error:  # noqa: BLE001
                log.exception("topic5 activity file ark mount failed job=%s", job.job_id)
                raise Topic5RunnerError("Excel 挂载到任务环境失败，请稍后重试") from error
        if source_replacement:
            claimed = self._store.claim_source_replacement(
                job.job_id, source_id, file_name, mount_path
            )
            if not claimed:
                raise Topic5RunnerError("任务状态已变化，修正版未触发重试")
        elif is_collect_gate(job):
            claimed = self._store.claim_collect_source(job.job_id, source_id, file_name, mount_path)
            if not claimed:
                raise Topic5AttachmentStateError("任务状态已变化，本次附件未替换原数据；请查看当前任务卡片。")
        else:
            claimed = self._store.claim_activity_source(
                job.job_id, source_id, file_name, mount_path
            )
            if not claimed:
                current = self._store.get_job(job.job_id)
                raise Topic5AttachmentStateError(
                    (activity_attachment_hint(current) if current else "")
                    or "任务状态已变化，本次附件未替换原数据；请查看当前任务卡片。"
                )
        refreshed = self._store.get_job(job.job_id)
        if refreshed is None:
            raise Topic5RunnerError("文件已挂载，但任务状态读取失败")
        log.info(
            "topic5 activity file attached job=%s name=%s mount=%s bytes=%s",
            job.job_id,
            file_name,
            mount_path,
            len(data),
        )
        return refreshed

    @staticmethod
    def input_transport() -> str:
        transport = os.environ.get("TOPIC5_INPUT_TRANSPORT", "feishu_resource").strip()
        if transport not in ("feishu_resource", "ark_files"):
            raise Topic5RunnerError("TOPIC5_INPUT_TRANSPORT 仅支持 feishu_resource 或 ark_files")
        return transport

    async def input_transport_for_job(self, job: PipelineJob) -> str:
        """Old Sessions keep their snapshot's input contract until completion."""
        if self.input_transport() == "ark_files":
            return "ark_files"
        session = await self._ark.get_session(job.ma_session_id)
        agent = session.get("agent") or {}
        # Coordinator v6 is the first snapshot whose bridge retains Feishu
        # source metadata. Older mounted Skills cannot use the new descriptor.
        if int(agent.get("version") or 0) < 6:
            return "ark_files"
        return "feishu_resource"

    @staticmethod
    def activity_source_payload(job: PipelineJob) -> dict:
        source = {"name": job.source_file_name, "mount_path": job.source_file_mount_path}
        if job.source_file_id.startswith("feishu:"):
            try:
                metadata = json.loads(job.source_file_id[len("feishu:"):])
            except ValueError as error:
                raise Topic5RunnerError("飞书活动明细引用不完整，请重新上传附件") from error
            if not isinstance(metadata, dict) or metadata.get("transport") != "feishu_resource":
                raise Topic5RunnerError("飞书活动明细引用无效")
            source.update(metadata)
        return source

    async def attach_requirement_payload(
        self, job: PipelineJob, requirement: dict, event_id: int
    ) -> str:
        """Transport exact G1 JSON inline by default; retain opt-in Files mounts."""
        payload = json.dumps(requirement, ensure_ascii=False, separators=(",", ":"))
        if await self.input_transport_for_job(job) == "feishu_resource":
            return payload
        mount_path = f"topic5_requirement_{job.job_id}_{event_id}.json"
        data = payload.encode("utf-8")
        try:
            ark_file_id = await self._ark.upload_file(
                mount_path, "application/json", data
            )
            await self._ark.add_session_file(
                job.ma_session_id, ark_file_id, mount_path
            )
        except Exception as error:  # noqa: BLE001
            log.exception(
                "topic5 requirement payload mount failed job=%s event=%s",
                job.job_id,
                event_id,
            )
            raise Topic5RunnerError(
                "需求问卷挂载到任务环境失败，请稍后重试"
            ) from error
        return f"@/mnt/session/uploads/{mount_path}"

    async def reply_for_job(self, job: PipelineJob, text: str) -> None:
        """向任务所属话题发送文本回执；老任务无 root 时回退主会话。"""
        await self._reply_async(
            job.chat_id, text, root_message_id=job.root_message_id
        )

    async def reply_to_message(self, message_id: str, text: str) -> None:
        """回复一条入站消息并保持在其话题内。"""
        await self._loop_run(
            lambda: self._feishu.reply_in_thread(message_id, text)
        )

    async def continue_job(
        self, chat_id: str, thread_id: str, user_open_id: str, message: str = "继续"
    ) -> Optional[PipelineJob]:
        """/continue 续跑:把一条 user.message 注入最近一个可续跑的 Session,重订 SSE。"""
        job = self._store.get_resumable_job_by_session_key(chat_id, thread_id, user_open_id)
        if job is None:
            return None
        if job.failure_scope not in ("", "recoverable"):
            raise Topic5RunnerError("当前任务已终止，不能继续")
        session = await self._ark.get_session(job.ma_session_id)
        session_status = session_status_from_payload(session)
        if not is_session_resumable(session_status):
            self._store.mark_failed(
                job.job_id,
                f"session_not_resumable:{session_status or 'unknown'}",
                failure_scope=FAILURE_SCOPE_SESSION,
                retry_strategy="",
            )
            raise Topic5RunnerError(
                f"业务 Session 状态为 {session_status or 'unknown'}，不能继续当前任务"
            )
        if job.retry_strategy == RETRY_STRATEGY_NODE:
            bundle = RECOVERY_BUNDLE_PATH
            if not bundle.is_file():
                raise Topic5RunnerError(
                    "缺少已验证的 pipeline-orchestrator 恢复包，请先部署 Topic5 Skill"
                )
            data = bundle.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            mount_name = (
                f"topic5_retry_{digest[:12]}_{int(time.time())}.zip"
            )
            file_id = await self._ark.upload_file(
                mount_name, "application/zip", data
            )
            await self._ark.add_session_file(
                job.ma_session_id, file_id, mount_name
            )
            match = re.search(
                r"(?:^|/)tasks/([^/]+)/runs/([^/]+)(?:/|$)",
                job.project_dir,
            )
            if not match:
                raise Topic5RunnerError("任务缺少可恢复的 durable run 路径")
            task_id, run_id = match.groups()
            replace_source = ""
            if (
                SOURCE_REPLACEABLE.get(job.current_phase)
                and SOURCE_REPLACEABLE[job.current_phase] in (job.last_error or "")
                and job.source_file_mount_path
            ):
                replace_source = (
                    "python3 run_pipeline.py replace-source "
                    "--workspace /workspace/ma-workspaces/projects/topic5 "
                    f"--task {shlex.quote(task_id)} --run {shlex.quote(run_id)} "
                    f"--source-name {shlex.quote(job.source_file_name)} "
                    f"--source-mount {shlex.quote(job.source_file_mount_path)} && "
                )
                source_json = json.dumps(self.activity_source_payload(job), ensure_ascii=False)
                replace_source = replace_source.removesuffix(" && ") + (
                    f" --source-json {shlex.quote(source_json)} && "
                )
            message = (
                f"[topic5-control] retry_failed node={job.current_phase}\n"
                "使用下面已验证的恢复包，只重试 durable run 当前失败节点；"
                "保留既有产物、审核记录和 run_id。\n"
                f"BUNDLE=/mnt/session/uploads/{mount_name}\n"
                f"BUNDLE_SHA256={digest}\n"
                "TARGET=/tmp/topic5-pipeline-retry-${BUNDLE_SHA256}\n"
                "echo \"$BUNDLE_SHA256  $BUNDLE\" | sha256sum -c - && "
                "rm -rf \"$TARGET\" && mkdir -p \"$TARGET\" && "
                "unzip -q \"$BUNDLE\" -d \"$TARGET\"\n"
                # 编排器按同级目录定位其他 Skill（数说/DataHub/图表/封面…）。恢复包随带的
                # 兄弟 Skill 脚本（bundled_skills/）覆盖挂载版本的同名脚本，其余资源（字体、
                # 依赖）仍链接挂载版：否则兄弟 Skill 的修复到不了进行中的 Session。
                "for skill in /mnt/skills/*; do name=$(basename \"$skill\"); "
                "[ \"$name\" = pipeline-orchestrator ] && continue; "
                "B=\"$TARGET/pipeline-orchestrator/bundled_skills/$name\"; "
                "if [ -d \"$B\" ]; then "
                "(cd \"$skill\" && find . -type d) | while read -r d; do mkdir -p \"$TARGET/$name/$d\"; done; "
                "(cd \"$skill\" && find . ! -type d) | while read -r f; do ln -sfn \"$skill/$f\" \"$TARGET/$name/$f\"; done; "
                "(cd \"$B\" && find . -type d) | while read -r d; do mkdir -p \"$TARGET/$name/$d\"; done; "
                "(cd \"$B\" && find . ! -type d) | while read -r f; do rm -f \"$TARGET/$name/$f\"; cp \"$B/$f\" \"$TARGET/$name/$f\"; done; "
                "else ln -sfn \"$skill\" \"$TARGET/$name\"; fi; done\n"
                "cd \"$TARGET/pipeline-orchestrator\" && "
                f"{replace_source}"
                "nohup python3 run_pipeline.py retry "
                "--dag contracts/pipeline.v0.2.yaml "
                "--workspace /workspace/ma-workspaces/projects/topic5 "
                f"--task {shlex.quote(task_id)} --run {shlex.quote(run_id)} "
                f"> /workspace/ma-workspaces/projects/topic5/tasks/{task_id}/"
                f"runs/{run_id}/retry.log 2>&1 &\n"
                "校验失败不得执行。"
            )
        log.info(
            "topic5 /continue resume job=%s session=%s session_status=%s "
            "prev_status=%s phase=%s",
            job.job_id, job.ma_session_id, session_status,
            job.status, job.current_phase,
        )
        await self.resume_job(job, message)
        return job

    async def post_handoff_fix(self, chat_id: str, thread_id: str, request: str) -> Optional[PipelineJob]:
        """FIX-38：已交接报告的修正。沿用原 Run 与原飞书文档（原位修正，链接不变），
        n19 返修 → G3 质检 → n20 原位修正 → G4 终验 → 提交 → handoff 追加 amendments。"""
        text = (request or "").strip()
        if not text:
            raise Topic5RunnerError("请在 /fix 后写明需要修改的内容")
        job = self._store.get_done_job_by_topic(chat_id, thread_id)
        if job is None:
            return None
        match = re.search(r"(?:^|/)tasks/([^/]+)/runs/([^/]+)(?:/|$)", job.project_dir)
        if not match:
            raise Topic5RunnerError("任务缺少可恢复的 durable run 路径")
        task_id, run_id = match.groups()
        message = (
            "[topic5-control] post_handoff_fix\n"
            "用户对已交接报告提出修正。只执行下面这条命令（后台），之后按 start/resume 规则轮询；"
            "不得新建 Run 或新文档。\n"
            "cd /mnt/skills/pipeline-orchestrator && nohup python3 run_pipeline.py post-handoff-fix "
            "--dag contracts/pipeline.v0.2.yaml --workspace /workspace/ma-workspaces/projects/topic5 "
            f"--task {shlex.quote(task_id)} --run {shlex.quote(run_id)} --note {shlex.quote(text)} "
            f"> /workspace/ma-workspaces/projects/topic5/tasks/{task_id}/runs/{run_id}/postfix.log 2>&1 &"
        )
        log.info("topic5 post-handoff fix job=%s", job.job_id)
        await self.resume_job(job, message)
        return job

    async def cancel_active_job(
        self, chat_id: str, thread_id: str, user_open_id: str
    ) -> Optional[PipelineJob]:
        """取消该会话键上的活跃 job(SSE task + status → failed),让 /new 可以马上开新任务。"""
        job = self._store.get_active_job_by_session_key(chat_id, thread_id, user_open_id)
        if job is None:
            return None
        task = self._active_streams.pop(job.ma_session_id, None)
        if task is not None and not task.done():
            task.cancel()
        reason = "cancelled_by_user"
        self._store.mark_failed(
            job.job_id, reason, failure_scope=FAILURE_SCOPE_TASK
        )
        await self._render_and_patch(job.job_id, status=STATUS_FAILED, error=reason, force=True)
        return job

    async def recover_active_jobs(self) -> dict[str, str]:
        """恢复运行态任务的 SSE；paused 不在 list_active_jobs 中，不自动恢复。"""
        results: dict[str, str] = {}
        for job in self._store.list_paused_jobs():
            await self._render_and_patch(
                job.job_id, status=STATUS_PAUSED, force=True
            )
            results[job.job_id] = STATUS_PAUSED
        for job in self._store.list_active_jobs():
            try:
                results[job.job_id] = await asyncio.wait_for(
                    self.recover_job(job),
                    timeout=RECOVERY_JOB_TIMEOUT_SEC,
                )
            except asyncio.TimeoutError:
                log.error(
                    "topic5 startup recovery timed out job=%s session=%s timeout=%ss",
                    job.job_id,
                    job.ma_session_id,
                    RECOVERY_JOB_TIMEOUT_SEC,
                )
                results[job.job_id] = "recovery_timeout"
            except Exception as error:  # noqa: BLE001
                log.exception(
                    "topic5 startup recovery failed job=%s session=%s: %s",
                    job.job_id, job.ma_session_id, error,
                )
                results[job.job_id] = "recovery_error"
        return results

    async def recover_job(self, job: PipelineJob) -> str:
        """根据历史事件恢复一个本地活跃任务,返回已采取的恢复动作。"""
        if job.status == STATUS_WAIT_INPUT:
            await self._render_and_patch(
                job.job_id, status=STATUS_WAIT_INPUT, force=True
            )
            return STATUS_WAIT_INPUT
        if job.status == STATUS_WAIT_INTAKE:
            await self._render_and_patch(job.job_id, status=STATUS_WAIT_INTAKE, force=True)
            return STATUS_WAIT_INTAKE
        events = await self._ark.list_session_events(job.ma_session_id)
        if job.status == STATUS_STOPPING:
            return "stopping"
        turn_events = _latest_turn_events(events)
        agent_messages = [
            body
            for event in turn_events
            if event.get("type") == "agent.message"
            for body in [event_text(event)]
            if body
        ]
        messages = [
            body
            for event in turn_events
            for body in [
                event_text(event)
                if event.get("type") == "agent.message"
                else _event_contract_text(event)
            ]
            if body
        ]
        for body in agent_messages:
            self._maybe_update_project_dir(job.job_id, body)
            self._maybe_update_phase(job.job_id, body)

        terminal_types = {
            "user.interrupt",
            "session.error",
            "session.status_failed",
            "session.status_terminated",
            "session.status_idle",
        }
        last_terminal_index = max(
            (index for index, event in enumerate(events) if event.get("type") in terminal_types),
            default=-1,
        )
        if last_terminal_index == -1 or last_terminal_index < len(events) - 1:
            self._restore_stream(job)
            return "subscribed"

        terminal = events[last_terminal_index]
        terminal_type = terminal.get("type") or ""
        if terminal_type == "user.interrupt":
            reason = "用户在方舟后台手动停止了 Session"
            self._store.mark_stopped(job.job_id, reason)
            await self._render_and_patch(job.job_id, status=STATUS_STOPPED, error=reason, force=True)
            return "stopped"
        if terminal_type in {"session.error", "session.status_failed", "session.status_terminated"}:
            error = event_error(terminal) or (
                "session_terminated" if terminal_type == "session.status_terminated" else "session_failed"
            )
            self._store.mark_failed(
                job.job_id,
                error[:400],
                failure_scope=FAILURE_SCOPE_SESSION,
            )
            await self._render_and_patch(job.job_id, status=STATUS_FAILED, error=error[:400], force=True)
            return "failed"

        await self._handle_idle(job.job_id, messages, recovering=True)
        current = self._store.get_job(job.job_id)
        return current.status if current is not None else "missing"

    def _restore_stream(self, job: PipelineJob) -> None:
        existing = self._active_streams.get(job.ma_session_id)
        if existing is not None and not existing.done():
            return
        self._progress.setdefault(
            job.job_id, _ProgressState(started_at_wall=float(job.started_at))
        )
        self._card_locks.setdefault(job.job_id, asyncio.Lock())
        task = self._spawn_stream(job, first_user_message=None)
        self._active_streams[job.ma_session_id] = task
        log.info("topic5 restored SSE subscription job=%s session=%s", job.job_id, job.ma_session_id)

    # ---- SSE 消费 ----------------------------------------------------------

    def _spawn_stream(self, job: PipelineJob, first_user_message: Optional[str]) -> asyncio.Task:
        loop = self._loop or asyncio.get_event_loop()
        if self._artifact_sync is not None:
            self._artifact_sync.start(job.job_id, job.ma_session_id, loop)
        return loop.create_task(self._drive_session(job, first_user_message))

    async def _upload_replay_bundle(self) -> tuple[dict, str]:
        """把回放来源 job 的本地过程文件打包，作为 Session 文件资源挂载。"""
        if self._artifact_sync is None:
            raise Topic5RunnerError("已配置 TOPIC5_REPLAY_JOB_ID，但过程文件同步未启用")
        source_job = self._config.replay_job_id
        runs = self._artifact_sync.local_run_dirs(source_job)
        if not runs:
            raise Topic5RunnerError(
                f"回放来源 {source_job} 在本地没有已同步的过程文件"
                f"（{self._artifact_sync.job_root(source_job)}）"
            )
        run_dir = runs[0]
        try:
            data = await asyncio.to_thread(
                build_replay_bundle, run_dir,
                {"job_id": source_job, "task_id": run_dir.parent.name, "run_id": run_dir.name},
            )
        except ReplayBundleError as error:
            raise Topic5RunnerError(f"回放包构建失败：{error}") from error
        digest = hashlib.sha256(data).hexdigest()
        mount_name = f"topic5_replay_{digest[:12]}.zip"
        file_id = await self._ark.upload_file(mount_name, "application/zip", data)
        log.info("topic5 replay bundle job=%s run=%s size=%s sha256=%s",
                 source_job, run_dir, len(data), digest)
        return (
            {"type": "file", "file_id": file_id, "mount_path": mount_name},
            f"/mnt/session/uploads/{mount_name}",
        )

    async def _drive_session(self, job: PipelineJob, first_user_message: Optional[str]) -> None:
        """消费 MA 事件流;瞬时网络断线时重连但不重复发送 user.message。"""
        session_id = job.ma_session_id
        job_id = job.job_id
        sent_initial_message = first_user_message is None
        seen_event_ids: set[str] = set()
        try:
            history = await self._ark.list_session_events(session_id)
            seen_event_ids.update(
                str(event["id"])
                for event in history
                if isinstance(event.get("id"), str) and event.get("id")
            )
            for attempt in range(SSE_RECONNECT_MAX_ATTEMPTS + 1):
                try:
                    async with self._ark._open_event_stream(session_id) as stream:
                        if not sent_initial_message:
                            await self._send_message(session_id, first_user_message)
                            sent_initial_message = True
                        terminal = await self._consume_events(
                            job_id, stream, seen_event_ids=seen_event_ids
                        )
                        if terminal:
                            return
                        raise RuntimeError("方舟事件流意外结束,未观察到 Session 终态")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    if attempt >= SSE_RECONNECT_MAX_ATTEMPTS:
                        raise
                    delay = min(
                        SSE_RECONNECT_BASE_DELAY_SEC * (2**attempt),
                        SSE_RECONNECT_MAX_DELAY_SEC,
                    )
                    delay *= random.uniform(0.8, 1.2)
                    log.warning(
                        "topic5 SSE disconnected; reconnecting job=%s session=%s attempt=%s/%s delay=%.1fs",
                        job_id, session_id, attempt + 1, SSE_RECONNECT_MAX_ATTEMPTS, delay,
                    )
                    await asyncio.sleep(delay)
        except asyncio.CancelledError:
            log.info("topic5 stream cancelled job=%s session=%s", job_id, session_id)
            raise
        except Exception as error:  # noqa: BLE001
            log.exception("topic5 stream failed job=%s: %s", job_id, error)
            reason = f"sse_stream_error: {error!s}"[:400]
            self._store.mark_failed(job_id, reason)
            await self._render_and_patch(job_id, status=STATUS_FAILED, error=reason, force=True)
        finally:
            if self._active_streams.get(session_id) is asyncio.current_task():
                self._active_streams.pop(session_id, None)

    async def _consume_events(
        self, job_id: str, stream, *, seen_event_ids: Optional[set[str]] = None,
    ) -> bool:
        """SSE 事件循环:tool 事件 → 环形缓冲 + 节流 patch;terminal 走终态渲染。"""
        collected_messages: list[str] = []
        async for event in stream:
            event_id = event.get("id")
            if isinstance(event_id, str) and event_id:
                if seen_event_ids is not None:
                    if event_id in seen_event_ids:
                        continue
                    seen_event_ids.add(event_id)
            etype = event.get("type") or ""

            phase_changed = False
            if etype == "user.message":
                collected_messages.clear()
            elif etype == "agent.message":
                body = event_text(event)
                if body:
                    collected_messages.append(body)
                    self._maybe_update_project_dir(job_id, body)
                    phase_changed = self._maybe_update_phase(job_id, body)
            else:
                contract_body = _event_contract_text(event)
                if contract_body:
                    collected_messages.append(contract_body)

            progress = event_progress(event)
            if progress:
                self._append_progress_line(job_id, progress)

            if progress or phase_changed:
                await self._render_and_patch(job_id, status=STATUS_RUNNING, force=phase_changed)

            if etype == "user.interrupt":
                current = self._store.get_job(job_id)
                if current and current.status == STATUS_STOPPING:
                    continue
                reason = "用户在方舟后台手动停止了 Session"
                self._store.mark_stopped(job_id, reason)
                await self._render_and_patch(job_id, status=STATUS_STOPPED, error=reason, force=True)
                return True

            if etype in ("session.error", "session.status_failed", "session.status_terminated"):
                error = event_error(event) or (
                    "session_terminated" if etype == "session.status_terminated" else "session_failed"
                )
                log.error("topic5 session terminal job=%s etype=%s error=%s", job_id, etype, error[:400])
                self._store.mark_failed(
                    job_id,
                    error[:400],
                    failure_scope=FAILURE_SCOPE_SESSION,
                )
                await self._render_and_patch(job_id, status=STATUS_FAILED, error=error[:400], force=True)
                return True

            if etype == "session.status_idle" and not event_requires_action(event):
                current = self._store.get_job(job_id)
                if current and current.status == STATUS_STOPPING:
                    return True
                await self._handle_idle(
                    job_id, collected_messages
                )
                return True
        return False

    async def _handle_idle(self, job_id: str, collected: list[str], *, recovering: bool = False) -> None:
        """Session 空闲了:看最后一条 agent.message 是否落了 HC JSON。"""
        job = self._store.get_job(job_id)
        if not job:
            log.warning("topic5 handle_idle 找不到 job=%s", job_id)
            return
        if job.status in (STATUS_STOPPING, STATUS_PAUSED):
            log.info(
                "topic5 ignores stale idle while pausing job=%s status=%s",
                job_id,
                job.status,
            )
            return
        last = collected[-1] if collected else ""
        envelope = next(
            (value for text in reversed(collected)
             if (value := extract_final_envelope(text))),
            {},
        )
        if not envelope:
            envelope = extract_nonstructured_failure(collected)
        if envelope.get("status") == "terminated":
            # FIX-35：HC7 用户选择终止项目——停止任务，不判失败；已建飞书文档保留。
            reason = "用户在 HC7 选择终止项目"
            self._store.mark_stopped(job_id, reason)
            await self._render_and_patch(job_id, status=STATUS_STOPPED, error=reason, force=True)
            return
        if envelope.get("status") == "failed":
            reason = str(
                envelope.get("reason") or envelope.get("error")
                or "Durable pipeline failed"
            )[:400]
            node = str(envelope.get("node") or "")
            if node:
                self._store.update_phase(job_id, node)
            self._store.mark_failed(
                job_id,
                reason,
                retry_strategy=RETRY_STRATEGY_NODE,
            )
            await self._render_and_patch(
                job_id, status=STATUS_FAILED, error=reason, force=True
            )
            return
        intake = {} if envelope else extract_intake_result(collected)
        if intake:
            await self._handle_intake_result(job, intake)
            return
        if not envelope and job.current_phase in (INTAKE_PHASE_CLARIFY, INTAKE_PHASE_TEMPLATE):
            payload = _best_hc_payload(collected)
            if payload is None:
                reason = "intake: 需求受理未输出 INTAKE_RESULT，可发送 /continue 重试"
                self._store.mark_failed(job_id, reason)
                await self._render_and_patch(
                    job_id, status=STATUS_FAILED, error=reason, force=True)
                return
        # A terminal result supersedes HC envelopes read from historical logs.
        payload = None if envelope else _best_hc_payload(collected)
        if payload is None and not envelope:
            intent_hc = detect_hc_intent(last)
            if intent_hc is not None:
                log.warning(
                    "topic5 HC fallback triggered job=%s hc=%s (agent did not emit JSON)",
                    job_id, intent_hc,
                )
                payload = build_hc_fallback_payload(job, intent_hc, collected)
        if payload:
            hc_kind = str(payload["hc"])
            if hc_kind == "G1":
                self._store.append_receipt(
                    receipt_type="task.accepted",
                    sender="topic5_coordinator",
                    recipient="project_agent",
                    job_id=job_id,
                    correlation_id=job_id,
                    causation_id=f"{job_id}:message_ack",
                    payload={
                        "session_id": job.ma_session_id,
                        "mode": job.mode,
                        "run_id": payload.get("run_id"),
                    },
                    message_id=f"{job_id}:task_accepted",
                )
            elif hc_kind == "G3":
                self._store.append_receipt(
                    receipt_type="artifact.ready",
                    sender="topic5_coordinator",
                    recipient="project_agent",
                    job_id=job_id,
                    correlation_id=job_id,
                    payload=(payload.get("review_context") or {}),
                    message_id=f"{job_id}:artifact_ready:{payload.get('run_id', '')}:"
                    f"{((payload.get('review_context') or {}).get('report_ref') or {}).get('artifact_id', '')}",
                )
                try:
                    decision, note = _g3_auto_decision(payload)
                except (TypeError, ValueError) as error:
                    reason = f"G3 内部 Validator 契约校验失败：{error!s}"
                    log.error("topic5 internal G3 rejected job=%s error=%s", job_id, reason)
                    self._store.mark_failed(job_id, reason)
                    await self._render_and_patch(
                        job_id, status=STATUS_FAILED, error=reason, force=True
                    )
                    return
                self._append_progress_line(job_id, note)
                log.info(
                    "topic5 internal G3 auto-resume job=%s decision=%s note=%s",
                    job_id, decision, note[:300],
                )
                await self.resume_job(job, f"G3 {decision}: {note}")
                return
            elif hc_kind in ("R1_REVIEW", "R2_REVIEW"):
                # 标注审核是内部 Validator 门：协调器必须在本 turn 委派并续跑，不得落到用户。
                reason = (f"{hc_kind} 标注审核未在协调器内完成（须委派独立 Validator 后续跑），"
                          "已停止以免把内部审核交给用户")
                log.error("topic5 internal annotation review leaked job=%s hc=%s", job_id, hc_kind)
                self._store.mark_failed(job_id, reason, retry_strategy=RETRY_STRATEGY_NODE)
                await self._render_and_patch(job_id, status=STATUS_FAILED, error=reason, force=True)
                return
            elif hc_kind == "G4":
                self._store.append_receipt(
                    receipt_type="delivery.ready",
                    sender="topic5_coordinator",
                    recipient="project_agent",
                    job_id=job_id,
                    correlation_id=job_id,
                    payload=(payload.get("review_context") or {}),
                    message_id=f"{job_id}:delivery_ready:{payload.get('run_id', '')}:"
                    f"{((payload.get('review_context') or {}).get('delivery_ref') or {}).get('artifact_id', '')}",
                )
            existing_hc = self._store.latest_hc_for_job(job_id, hc_kind)
            if recovering and existing_hc and existing_hc.resolved_at is None:
                if _hc_payload_score(payload) > _hc_payload_score(existing_hc.payload):
                    self._store._conn.execute(  # noqa: SLF001 - runner 与 store 同包
                        "UPDATE pipeline_hc_events SET payload = ? WHERE id = ?",
                        (
                            json.dumps(payload, ensure_ascii=False),
                            existing_hc.id,
                        ),
                    )
                    existing_hc = (
                        self._store.latest_hc_for_job(job_id, hc_kind)
                        or existing_hc
                    )
                self._store.mark_wait_hc(job_id, hc_kind)
                job = self._store.get_job(job_id) or job
                if self._card_sender is not None:
                    message_id = await self._card_sender.send_hc_card(
                        job, hc_kind, existing_hc.id, existing_hc.payload
                    )
                    if message_id and message_id != existing_hc.card_message_id:
                        self._store._conn.execute(  # noqa: SLF001 - runner 与 store 同包
                            "UPDATE pipeline_hc_events SET card_message_id = ? WHERE id = ?",
                            (message_id, existing_hc.id),
                        )
                else:
                    await self._render_and_patch(job_id, status=STATUS_WAIT_HC, force=True)
                log.info(
                    "topic5 restored pending hc card job=%s hc=%s event=%s",
                    job_id, hc_kind, existing_hc.id,
                )
                return
            event_id = self._store.append_hc_event(job_id, hc_kind, payload)
            self._store.mark_wait_hc(job_id, hc_kind)
            job = self._store.get_job(job_id) or job
            if self._card_sender is None:
                await self._render_and_patch(job_id, status=STATUS_WAIT_HC, force=True)
                await self._reply_async_by_job(
                    job_id,
                    f"⏸️ 等你审 {hc_kind}(卡片发送器未注入,发送 /continue 注入「继续」推进该阶段)",
                )
                return
            try:
                message_id = await self._card_sender.send_hc_card(job, hc_kind, event_id, payload)
                if message_id:
                    self._store._conn.execute(  # noqa: SLF001 - runner 与 store 同包
                        "UPDATE pipeline_hc_events SET card_message_id = ? WHERE id = ?",
                        (message_id, event_id),
                    )
            except Exception as error:  # noqa: BLE001
                log.exception("topic5 send hc card failed job=%s hc=%s: %s", job_id, hc_kind, error)
                await self._render_and_patch(job_id, status=STATUS_WAIT_HC, force=True)
                await self._reply_async_by_job(
                    job_id, f"⚠️ {hc_kind} 卡片发送失败({error!s});可回复 pass/reject 手工继续"
                )
            return

        # 终态:成功则末尾消息带飞书报告 URL,否则停止。
        online_url = _validated_envelope_url(envelope)
        if (
            not online_url
            or not envelope.get("handoff_validated")
            or not envelope.get("terminal_accepted")
            or envelope.get("degraded") is not False
            or envelope.get("revision_id") is None
            or envelope.get("live_revision_id") != envelope.get("revision_id")
            or not all(
                envelope.get(key)
                for key in (
                    "report_ref",
                    "delivery_ref",
                    "validation_ref",
                    "user_acceptance_ref",
                    "run_id",
                    "task_id",
                )
            )
        ):
            reason = (
                "Session 已结束，但 FINAL_RESULT 未同时满足真实飞书 URL、"
                "可信 handoff、实时 revision、版本引用和非降级要求"
            )
            self._store.mark_stopped(job_id, reason)
            await self._render_and_patch(job_id, status=STATUS_STOPPED, error=reason, force=True)
            return
        self._store.append_receipt(
            receipt_type="deliverable.accepted",
            sender="project_agent",
            recipient="topic5_coordinator",
            job_id=job_id,
            correlation_id=job_id,
            payload=envelope,
            message_id=f"{job_id}:deliverable_accepted:"
            f"{envelope.get('report_version', '')}:"
            f"{envelope.get('revision_id', '')}",
        )
        self._store.mark_done(job_id, online_url=online_url)
        await self._render_and_patch(job_id, status=STATUS_DONE, online_url=online_url, force=True)
        self._progress.pop(job_id, None)

    # ---- helper --------------------------------------------------------------

    def _maybe_update_phase(self, job_id: str, body: str) -> bool:
        """扫 body 里的 `[phase] X` 前缀更新 current_phase;有变化返回 True。"""
        match = re.search(r"\[phase\]\s+([A-Za-z0-9_]+)", body)
        if not match:
            return False
        new_phase = match.group(1)
        job = self._store.get_job(job_id)
        if job and job.current_phase == new_phase:
            return False
        self._store.update_phase(job_id, new_phase)
        return True

    def _maybe_update_project_dir(self, job_id: str, body: str) -> bool:
        project_dir = extract_project_dir(body)
        if not project_dir:
            return False
        job = self._store.get_job(job_id)
        if not job or job.project_dir == project_dir:
            return False
        if job.project_dir:
            log.warning(
                "topic5 project_dir changed job=%s old=%s new=%s",
                job_id, job.project_dir, project_dir,
            )
        self._store.update_project_dir(job_id, project_dir)
        log.info("topic5 project_dir resolved job=%s path=%s", job_id, project_dir)
        return True

    def _append_progress_line(self, job_id: str, progress: str) -> None:
        state = self._progress.get(job_id)
        if state is None:
            return
        ts = time.strftime("%H:%M:%S", time.localtime())
        state.push_tool_line(f"{ts} · {progress}")

    def _review_lines(self, job_id: str) -> list[str]:
        return format_review_lines(
            self._store.list_resolved_hc_for_job(job_id)
        )

    async def _render_and_patch(
        self, job_id: str, *, status: str, error: str = "", online_url: str = "", force: bool = False,
    ) -> None:
        state = self._progress.get(job_id)
        job = self._store.get_job(job_id)
        if state is None or job is None or not job.progress_card_message_id:
            return
        if job.status in (STATUS_STOPPING, STATUS_STOPPED):
            status = job.status
            error = job.last_error or error
        now = time.monotonic()
        if not force and now - state.last_patch_at < PROGRESS_MIN_INTERVAL_SEC:
            return
        elapsed_sec = int(time.time() - state.started_at_wall)
        card = build_progress_card(
            job=job,
            status=status,
            elapsed_sec=elapsed_sec,
            tool_lines=list(state.tool_lines),
            review_lines=self._review_lines(job_id),
            overflow=state.overflow,
            error=error,
            online_url=online_url,
        )
        signature = self._signature(card)
        if signature == state.last_signature and not force:
            return
        try:
            await self.patch_job_card(job_id, card)
        except Exception as error_patch:  # noqa: BLE001
            log.warning("topic5 progress card patch failed job=%s: %s", job_id, error_patch)
            return
        state.last_patch_at = now
        state.last_signature = signature

    async def patch_job_card(self, job_id: str, card: dict) -> Optional[str]:
        job = self._store.get_job(job_id)
        if job is None or not job.progress_card_message_id:
            return None
        lock = self._card_locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            await self._loop_run(
                lambda: self._feishu.patch_interactive_card(job.progress_card_message_id, card)
            )
        state = self._progress.get(job_id)
        if state is not None:
            state.last_signature = self._signature(card)
            state.last_patch_at = time.monotonic()
        return job.progress_card_message_id

    @staticmethod
    def _signature(card: dict) -> str:
        return json.dumps(card, ensure_ascii=False, sort_keys=True)

    async def _loop_run(self, fn):
        loop = self._loop or asyncio.get_event_loop()
        return await loop.run_in_executor(None, fn)

    async def _reply_async_by_job(self, job_id: str, text: str) -> None:
        job = self._store.get_job(job_id)
        if job:
            await self._reply_async(job.chat_id, text, root_message_id=job.root_message_id)

    async def _reply_async(
        self, chat_id: str, text: str, root_message_id: str = ""
    ) -> None:
        loop = self._loop or asyncio.get_event_loop()
        try:
            if root_message_id:
                # 话题模式:文本回执回复触发消息,落进同一话题(reply_in_thread 已建的话题)。
                await loop.run_in_executor(
                    None, lambda: self._feishu.reply_in_thread(root_message_id, text)
                )
            else:
                await loop.run_in_executor(
                    None, lambda: self._feishu.send_to_chat(chat_id, text)
                )
        except Exception as error:  # noqa: BLE001
            log.warning("topic5 reply failed chat=%s: %s", chat_id, error)


# 节点级重试挂载的编排器恢复包：由 update_ma.sh 第 2 步 pack_skills.sh 产出，与线上 Skill 同版本。
RECOVERY_BUNDLE_PATH = Path(__file__).resolve().parent / "tools" / "out" / "pipeline-orchestrator.zip"


class Topic5RunnerError(RuntimeError):
    """topic5 触发/续跑相关的业务错误。"""


class Topic5AttachmentStateError(Topic5RunnerError):
    """Expected guidance for an attachment received outside the input stage."""


class Topic5CardSenderProtocol:
    """topic5_hitl 会实现的审核态切换接口(避免 runner ↔ hitl 循环 import)。"""

    async def send_hc_card(
        self, _job: PipelineJob, _hc_kind: str, _event_id: int, _payload: dict,
    ) -> Optional[str]:
        raise NotImplementedError


def _validated_envelope_url(envelope: dict) -> str:
    candidate = str(envelope.get("online_url") or "").strip()
    parsed = urlsplit(candidate)
    hostname = (parsed.hostname or "").lower()
    is_feishu = any(
        hostname == domain or hostname.endswith("." + domain)
        for domain in ("feishu.cn", "feishu.net", "larksuite.com", "larkoffice.com")
    )
    is_user_facing = hostname not in {"open.feishu.cn", "open.larksuite.com"}
    if (
        parsed.scheme == "https"
        and is_feishu
        and is_user_facing
        and "/docx/" in parsed.path
    ):
        return candidate
    return ""


def extract_final_online_url(text: str) -> str:
    """Compatibility wrapper: URL must come from the same FINAL_RESULT object."""
    return _validated_envelope_url(extract_final_envelope(text))


def extract_final_envelope(text: str) -> dict:
    """Return the single durable-workflow FINAL_RESULT object."""
    if not text:
        return {}
    for line in text.splitlines():
        if not line.startswith("FINAL_RESULT "):
            continue
        try:
            value = json.loads(line[len("FINAL_RESULT "):])
        except json.JSONDecodeError:
            continue
        if (
            isinstance(value, dict)
            and (
                value.get("status") in ("failed", "terminated")
                or (value.get("status") == "completed" and "online_url" in value)
            )
        ):
            return value
    return {}


def extract_nonstructured_failure(texts: list[str]) -> dict:
    """Recover a failed durable-run result when the Coordinator omitted FINAL_RESULT.

    This fallback is intentionally strict: the current turn must contain an explicit
    ``status=failed``/``status: failed`` marker and a safe node identifier.
    """
    node_patterns = (
        r"\bstatus\s*=\s*failed\s+node\s*=\s*([A-Za-z0-9_-]+)",
        r"\bstatus\s*:\s*failed\b[\s\S]{0,160}?\bcurrent_node\s*:\s*([A-Za-z0-9_-]+)",
    )
    for text in reversed(texts):
        if not re.search(r"\bstatus\s*[:=]\s*failed\b", text, re.IGNORECASE):
            continue
        node = ""
        for pattern in node_patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                node = match.group(1)
                break
        if not node:
            continue
        reason_match = re.search(
            r"\*\*Failure Reason\*\*\s*:\s*(.+?)(?:\n\s*\n|\Z)",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        reason = (
            reason_match.group(1).strip()
            if reason_match else _source_failure_reason(node, texts)
            or f"Durable pipeline failed at {node}"
        )
        reason = re.sub(r"\s+", " ", reason)[:400]
        return {"status": "failed", "node": node, "reason": reason}
    return {}


def _source_failure_reason(node: str, texts: list[str]) -> str:
    """协调器漏写 FINAL_RESULT 时，从本轮文本找回可换源节点的引擎原文错误。

    只限 SOURCE_REPLACEABLE 节点：其标记决定“是否允许上传活动明细续跑”，
    丢失会把可恢复失败误判为只能新建任务。其它节点保持通用原因，不猜测。
    """
    marker = SOURCE_REPLACEABLE.get(node)
    if not marker:
        return ""
    pattern = re.compile(re.escape(marker) + r"[^\n`\"]+")
    for text in reversed(texts):
        matches = pattern.findall(text)
        if matches:
            return re.sub(r"\s*->\s*(pause|fail)\s*$", "", matches[-1]).strip()[:400]
    return ""

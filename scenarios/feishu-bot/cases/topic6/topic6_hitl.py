"""topic6 HITL 卡片与回调:HC1 / HC2 / HC3 三种审核卡片的构造与按钮回调处理。

配合 :mod:`topic6_runner` 用:

  - Runner 在 Session 进入 idle 且末尾消息带 ``{"hc":"HCx", ...}`` 时,调
    ``Topic6Hitl.send_hc_card`` 把任务主卡 patch 成审核卡,并把复用的飞书
    ``message_id`` 记到 ``pipeline_hc_events.card_message_id``。
  - 用户点卡片按钮后,飞书 SDK 通过 ``Events.CARD_ACTION`` 触发 gateway 侧回调;
    orchestrator 会把 payload 转交给 :meth:`Topic6Hitl.handle_card_action`。这里
    解出 ``action.value`` 里携带的 job_id / event_id / decision,反查 pipeline_hc_events,
    patch 卡片到"已处理"终态(按钮消失,显示决策 + 操作人),再调 runner.resume_job
    让 MA Session 继续跑。

卡片模板:统一用飞书 schema=2.0 交互卡片。三个 HC 的头部颜色区分:HC1 蓝、HC2 绿、
HC3 紫。审核人可以直接通过，或填写“打回原因”后让 Agent 回退处理；表单提交的
``form_value`` 里带 ``reject_reason``。已处理的卡片头部改灰色(wathet),按钮换成静态标语。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

try:
    from .active_policy import may_review
    from .feishu_doc_publisher import artifact_errors, artifact_urls
    from .job_notifier import JobNotifier
    from .pipeline_store import HcEvent, PipelineJob, PipelineStore
    from .topic6_runner import Topic6CardSenderProtocol, Topic6Runner
except ImportError:  # pragma: no cover - standalone compatibility
    from active_policy import may_review
    from feishu_doc_publisher import artifact_errors, artifact_urls
    from job_notifier import JobNotifier
    from pipeline_store import HcEvent, PipelineJob, PipelineStore
    from topic6_runner import Topic6CardSenderProtocol, Topic6Runner

log = logging.getLogger("arkagent.topic6.hitl")

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
# 用户在线修改的宽表回读后挂载到 /mnt/session/uploads/{SHEET_EDIT_MOUNT_DIR}/{hc}/{name}
SHEET_EDIT_MOUNT_DIR = "hc_edits"
SHEET_REREAD_FAILED_NOTE = "\n注意：飞书表格回读失败，使用沙箱版本继续。"

# 决策枚举:与卡片按钮 value.decision 完全一致。
DECISION_PASS = "pass"
DECISION_REJECT = "reject"
DECISION_REMARK = "remark"
PENDING_REMARK_NOTE = "等待补充说明"
# 配置为自动通过的 HC 在审核记录与卡片上显示的操作人
AUTO_PASS_OPERATOR = "系统自动通过"
# 自动通过前等待当前 SSE 消费任务收尾的上限(秒)
AUTO_PASS_STREAM_WAIT_SEC = 30

# 每个 HC 的头部信息(颜色 + 图标 + 标题)。
_HC_META = {
    "HC1": {
        "template": "blue",
        "icon": "checkbox-checked_outlined",
        "title": "HC1 · 小样本人工审核",
        "subtitle": "full 模式 500 条 / demo 模式 50 条,需要人工确认标注结果",
    },
    "HC2": {
        "template": "green",
        "icon": "check-square_outlined",
        "title": "HC2 · 全量分布审核",
        "subtitle": "全量数据已完成,需要人工核对分布/异常",
    },
    "HC3": {
        "template": "purple",
        "icon": "review_outlined",
        "title": "HC3 · 报告终审",
        "subtitle": "报告已生成,请在飞书文档里做微调后点通过",
    },
}


# ---- 卡片构造 --------------------------------------------------------------


def _fmt_payload_line(label: str, value: Any) -> Optional[dict]:
    """把一个 payload 字段渲染成 markdown 一行,值为空则忽略,避免卡片显得稀。"""
    if value in (None, "", [], {}):
        return None
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
        if len(text) > 300:
            text = text[:300] + "…"
        return {"tag": "markdown", "content": f"**{label}**\n```\n{text}\n```"}
    return {"tag": "markdown", "content": f"**{label}**:{value}"}


_DISTRIBUTION_LABELS = (
    ("rows", "总行数"),
    ("c0_valid_rate", "C0 有效率"),
    ("r1_r5_valid_rates", "R1~R5 有效率"),
    ("c3_valid_rate", "C3 有效率"),
    ("c0_null_rate", "C0 空值率"),
    ("marketing_hit_rate", "C0 营销可用占比"),
    ("r_subset_rows", "R1~R5 子集行数"),
    ("c2_coverage", "C2 聚类覆盖率"),
    ("c3_coverage", "C3 节点覆盖率"),
    ("max_cluster_rows", "最大单 cluster 规模"),
)
_RATE_KEYS = {
    "c0_valid_rate", "c3_valid_rate", "c0_null_rate", "marketing_hit_rate",
    "c2_coverage", "c3_coverage",
}


def _fmt_rate(value: Any) -> str:
    return f"{value:.1%}" if isinstance(value, (int, float)) and not isinstance(value, bool) else "-"


def _distribution_element(summary: Any) -> Optional[dict]:
    """HC1/HC2 质量表:对齐原版 prompt/04、05 的人工展示指标,避免 JSON 被截断。"""
    if not isinstance(summary, dict) or not summary:
        return _fmt_payload_line("分布摘要", summary)
    lines = ["**分布摘要**", "| 指标 | 值 |", "|---|---|"]
    for key, label in _DISTRIBUTION_LABELS:
        if key not in summary or summary[key] in (None, ""):
            continue
        value = summary[key]
        if key == "r1_r5_valid_rates" and isinstance(value, list):
            shown = " / ".join(_fmt_rate(v) for v in value)
        elif key in _RATE_KEYS:
            shown = _fmt_rate(value)
        elif key == "max_cluster_rows" and summary.get("max_cluster_name"):
            shown = f"{value} 条（{summary['max_cluster_name']}）"
        else:
            shown = str(value)
        lines.append(f"| {label} | {shown} |")
    platforms = summary.get("platform_distribution")
    if isinstance(platforms, dict) and platforms:
        parts = []
        for name, item in platforms.items():
            if isinstance(item, dict):
                parts.append(f"{name} {item.get('rows', '-')}（{_fmt_rate(item.get('share'))}）")
        if parts:
            lines.append(f"| 平台分布 | {'；'.join(parts)} |")
    reasons = summary.get("unusable_reasons")
    if isinstance(reasons, dict) and reasons:
        lines.append(
            "| 不可用原因 TOP | " + "；".join(f"{k} {v}" for k, v in list(reasons.items())[:5]) + " |"
        )
    if len(lines) == 3:
        return _fmt_payload_line("分布摘要", summary)
    return {"tag": "markdown", "content": "\n".join(lines)}


def _payload_summary_elements(payload: dict, published_urls: dict | None = None,
                              publish_errors: dict | None = None) -> list[dict]:
    """把 HC payload 的主要字段拍成一段可读摘要。字段挑选与三档 HC 通用。

    注意: validator_verdict 不在此处渲染,由 _validator_verdict_elements 专责。
    published_urls: {artifact_name: feishu_url} 映射,有值时渲染"打开编辑"按钮。
    """
    fields = [
        ("模式", payload.get("mode")),
        ("项目目录", payload.get("project_dir")),
        ("宽表", payload.get("wide_table_path")),
        ("分布摘要", payload.get("distribution_summary")),
        ("发现问题", payload.get("issues_detected")),
        ("飞书文档", payload.get("feishu_doc_url")),
        ("妙搭页面", payload.get("miaoda_page_url")),
    ]
    elements: list[dict] = []
    for label, value in fields:
        node = (
            _distribution_element(value) if label == "分布摘要"
            else _fmt_payload_line(label, value)
        )
        if node:
            elements.append(node)
    # 已发布产物的编辑链接（仅在有链接时渲染）
    if published_urls:
        for name, url in published_urls.items():
            elements.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": f"📝 打开编辑 {name}"},
                "type": "default",
                "width": "fill",
                "behaviors": [{"type": "open_url", "default_url": url}],
            })
    # 飞书侧发布失败(本地文件已就绪)：明确告知，而不是静默没有链接
    for name, err in (publish_errors or {}).items():
        label = "宽表" if name == "wide_table" else name
        elements.append({
            "tag": "markdown",
            "content": (
                f"⚠️ **{label}推送飞书失败**，请在任务 outputs 中下载本地文件审核。\n"
                f"原因：{err[:150]}"
            ),
        })
    return elements


def _validator_verdict_elements(payload: dict) -> list[dict]:
    """渲染 Validator 审计结论区块。payload 无 verdict 时返回空列表,零侵入。"""
    verdict = payload.get("validator_verdict")
    if not verdict or not isinstance(verdict, dict):
        return []
    conclusion = str(verdict.get("conclusion", "")).upper()
    if not conclusion or conclusion == "SKIP":
        # SKIP = Validator 未就绪/超时,不展示审计区块,避免干扰审核人。
        skip_reason = verdict.get("audit_summary", "")
        if skip_reason:
            return [
                {
                    "tag": "markdown",
                    "content": f"🔍 **Validator**: ⏭️ 未执行 — {skip_reason[:200]}",
                }
            ]
        return []

    emoji_map = {"PASS": "✅", "WARN": "⚠️", "BLOCK": "🚫"}
    emoji = emoji_map.get(conclusion, "•")

    elements: list[dict] = [
        {
            "tag": "markdown",
            "content": f"🔍 **Validator 审计结论**: {emoji} **{conclusion}**",
        }
    ]

    issues = verdict.get("issues")
    if isinstance(issues, list) and issues:
        lines: list[str] = []
        for issue in issues[:5]:  # 卡片空间有限,最多展示 5 条
            sev = issue.get("severity", "?") if isinstance(issue, dict) else "?"
            desc = issue.get("description", "") if isinstance(issue, dict) else str(issue)
            lines.append(f"- [{sev}] {desc[:120]}")
        if len(issues) > 5:
            lines.append(f"- _…及另外 {len(issues) - 5} 条问题_")
        elements.append({"tag": "markdown", "content": "\n".join(lines)})

    suggestion = verdict.get("suggestion")
    if suggestion and isinstance(suggestion, str):
        elements.append(
            {"tag": "markdown", "content": f"**处理建议**: {suggestion[:200]}"}
        )

    coverage = verdict.get("coverage_note")
    if coverage and isinstance(coverage, str):
        elements.append({"tag": "markdown", "content": f"_{coverage[:300]}_"})

    summary = verdict.get("audit_summary")
    if summary and isinstance(summary, str):
        elements.append({"tag": "markdown", "content": f"> {summary[:300]}"})

    return elements


def _action_value(job_id: str, hc_kind: str, event_id: int, decision: str) -> dict:
    """卡片按钮 value 结构;回调时会原样送回来。"""
    return {
        "job_id": job_id,
        "hc": hc_kind,
        "event_id": event_id,
        "decision": decision,
    }


def build_hc_card(job: PipelineJob, hc_kind: str, event_id: int, payload: dict,
                  published_urls: dict | None = None,
                  publish_errors: dict | None = None) -> dict:
    """构造一张 HC 交互卡片(schema=2.0)。三档 HC 共用一套骨架,靠 _HC_META 区分。"""
    meta = _HC_META.get(hc_kind, _HC_META["HC1"])
    verdict = payload.get("validator_verdict") or {}
    verdict_conclusion = str(verdict.get("conclusion", "")).upper()

    # BLOCK 时头部改红色,给审核人最直观的视觉警示。
    if verdict_conclusion == "BLOCK":
        meta = {**meta, "template": "red"}

    elements: list[dict] = [
        {
            "tag": "markdown",
            "content": (
                f"任务 ID:`{job.job_id}`  ·  Session:`{job.ma_session_id}`  ·  运行模式:**{job.mode}**  ·  "
                f"当前阶段:**{hc_kind}**"
            ),
        },
    ]
    elements.extend(_payload_summary_elements(payload, published_urls, publish_errors))
    elements.extend(_validator_verdict_elements(payload))
    elements.append({"tag": "hr"})
    # BLOCK 时通过按钮加警示文案,保留操作权但视觉提醒。
    pass_button_text = (
        "⚠️ 忽略阻断并通过" if verdict_conclusion == "BLOCK" else "通过"
    )
    elements.append(
        {
            "tag": "button",
            "text": {"tag": "plain_text", "content": pass_button_text},
            "type": "primary_filled",
            "width": "fill",
            "behaviors": [
                {
                    "type": "callback",
                    "value": _action_value(
                        job.job_id, hc_kind, event_id, DECISION_PASS
                    ),
                }
            ],
        }
    )
    elements.append(
        {
            "tag": "form",
            "name": f"reject_form_{event_id}",
            "elements": [
                {
                    "tag": "input",
                    "name": "reject_reason",
                    "required": True,
                    "input_type": "multiline_text",
                    "rows": 2,
                    "auto_resize": True,
                    "max_rows": 4,
                    "max_length": 500,
                    "width": "fill",
                    "label": {"tag": "plain_text", "content": "打回原因"},
                    "placeholder": {
                        "tag": "plain_text",
                        "content": "说明需要回退或调整的内容，提交后由 Agent 继续处理",
                    },
                },
                {
                    "tag": "button",
                    "name": "reject_submit",
                    "text": {
                        "tag": "plain_text",
                        "content": "打回并继续",
                    },
                    "type": "danger",
                    "width": "fill",
                    "form_action_type": "submit",
                    "behaviors": [
                        {
                            "type": "callback",
                            "value": _action_value(
                                job.job_id, hc_kind, event_id, DECISION_REJECT
                            ),
                        }
                    ],
                },
            ],
        }
    )
    # P1-1: 补充说明表单（复用已有的 DECISION_REMARK 后端能力）
    elements.append(
        {
            "tag": "form",
            "name": f"remark_form_{event_id}",
            "elements": [
                {
                    "tag": "input",
                    "name": "remark_note",
                    "required": True,
                    "input_type": "multiline_text",
                    "rows": 2,
                    "auto_resize": True,
                    "max_rows": 4,
                    "max_length": 500,
                    "width": "fill",
                    "label": {"tag": "plain_text", "content": "提问 / 补充说明"},
                    "placeholder": {
                        "tag": "plain_text",
                        "content": "向 Agent 提问或要求补充信息，Agent 回复后会再次发审核卡",
                    },
                },
                {
                    "tag": "button",
                    "name": "remark_submit",
                    "text": {
                        "tag": "plain_text",
                        "content": "📝 发送补充说明",
                    },
                    "type": "default",
                    "width": "fill",
                    "form_action_type": "submit",
                    "behaviors": [
                        {
                            "type": "callback",
                            "value": _action_value(
                                job.job_id, hc_kind, event_id, DECISION_REMARK
                            ),
                        }
                    ],
                },
            ],
        }
    )
    elements.append(
        {
            "tag": "markdown",
            "content": (
                "> 通过：进入下一阶段  "
                "  ·  打回并继续：Agent 根据原因回退或调整后重试"
                "  ·  补充说明：Agent 回复后再次发审核卡"
            ),
        }
    )
    if job.task_id:
        elements.extend(
            [
                {"tag": "hr"},
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "停止任务"},
                    "type": "danger",
                    "width": "fill",
                    "confirm": {
                        "title": {"tag": "plain_text", "content": "确认停止任务"},
                        "text": {
                            "tag": "plain_text",
                            "content": "停止后当前审核按钮会失效。",
                        },
                    },
                    "behaviors": [
                        {
                            "type": "callback",
                            "value": {
                                "action": "stop_task",
                                "scenario": "topic6",
                                "job_id": job.job_id,
                                "card_version": 1,
                            },
                        }
                    ],
                },
            ]
        )

    return {
        "schema": "2.0",
        "config": {"width_mode": "default"},
        "header": {
            "title": {"tag": "plain_text", "content": meta["title"]},
            "subtitle": {"tag": "plain_text", "content": meta["subtitle"]},
            "template": meta["template"],
            "icon": {"tag": "standard_icon", "token": meta["icon"]},
        },
        "body": {"elements": elements},
    }


def build_hc_resolved_card(
    job: PipelineJob,
    hc_kind: str,
    payload: dict,
    decision: str,
    note: str,
    operator_label: str,
) -> dict:
    """构造"已处理"终态卡片:头部改灰(wathet),按钮换成决策标语,不再有可点行为。

    patch 用,替换原来那张带按钮的卡片。为了让用户能一眼看到"谁点的、点了啥",标题
    追加 emoji + 决策文本,正文追加一条 markdown 元数据行。原本的 payload 摘要保留,
    方便追溯当时看到的数据。
    """
    meta = _HC_META.get(hc_kind, _HC_META["HC1"])
    decision_emoji = {
        DECISION_PASS: "✅",
        DECISION_REJECT: "❌",
        DECISION_REMARK: "📝",
    }.get(decision, "•")
    decision_label = {
        DECISION_PASS: "通过",
        DECISION_REJECT: "打回",
        DECISION_REMARK: "备注",
    }.get(decision, decision)
    resolved_at = time.strftime("%Y-%m-%d %H:%M:%S")
    elements: list[dict] = [
        {
            "tag": "markdown",
            "content": (
                f"任务 ID:`{job.job_id}`  ·  Session:`{job.ma_session_id}`  ·  运行模式:**{job.mode}**  ·  "
                f"当前阶段:**{hc_kind}**"
            ),
        },
    ]
    elements.extend(_payload_summary_elements(payload))
    elements.extend(_validator_verdict_elements(payload))
    elements.append({"tag": "hr"})
    resolved_line = f"{decision_emoji} **{decision_label}** · {operator_label} · {resolved_at}"
    if note:
        resolved_line += f"\n\n> {note}"
    elements.append({"tag": "markdown", "content": resolved_line})

    return {
        "schema": "2.0",
        "config": {"width_mode": "default"},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"{meta['title']} · {decision_emoji} 已{decision_label}",
            },
            "subtitle": {"tag": "plain_text", "content": meta["subtitle"]},
            # 已处理卡片统一改灰蓝(wathet),头颜色的变化是最直观的"点过了"信号。
            "template": "wathet",
            "icon": {"tag": "standard_icon", "token": meta["icon"]},
        },
        "body": {"elements": elements},
    }


def build_hc1_card(job: PipelineJob, event_id: int, payload: dict,
                   published_urls: dict | None = None) -> dict:
    return build_hc_card(job, "HC1", event_id, payload, published_urls)


def build_hc2_card(job: PipelineJob, event_id: int, payload: dict,
                   published_urls: dict | None = None) -> dict:
    return build_hc_card(job, "HC2", event_id, payload, published_urls)


def build_hc3_card(job: PipelineJob, event_id: int, payload: dict,
                   published_urls: dict | None = None) -> dict:
    return build_hc_card(job, "HC3", event_id, payload, published_urls)


# ---- HITL 主类 -------------------------------------------------------------


@dataclass
class Topic6HitlDeps:
    store: PipelineStore
    runner: "Topic6Runner"
    publisher: Optional["FeishuDocPublisher"] = None
    artifact_sync: Optional["Topic6ArtifactSync"] = None
    sync_root: Optional[Path] = None
    notifier: Optional["JobNotifier"] = None
    process_files: Optional["ProcessFileDelivery"] = None
    # 不等人工、直接按 pass 续跑的 HC(TOPIC6_AUTO_PASS_HC,缺省 HC1)
    auto_pass_hc: tuple[str, ...] = ()
    # 除发起人外可代审的管理员(TOPIC6_ADMIN_OPEN_IDS)；留空 = 只有发起人能点
    admin_open_ids: tuple[str, ...] = ()


class Topic6Hitl(Topic6CardSenderProtocol):
    """topic6 的 HITL 门面:发卡片 + 收回调。

    - ``send_hc_card`` 由 runner 主动调用(见 :meth:`Topic6Runner._handle_idle`),
      优先把任务主卡 patch 成审核态；仅在主卡初始化失败时降级新发一张。
    - ``handle_card_action`` 由 orchestrator 在 SDK 的 ``cardAction`` 回调里调用,
      异步在事件循环内完成:反查 → resolve_hc_event → resume_job。
    """

    def __init__(self, deps: Topic6HitlDeps):
        self._store = deps.store
        self._runner = deps.runner
        self._publisher = deps.publisher
        self._artifact_sync = deps.artifact_sync
        self._sync_root = deps.sync_root
        self._notifier = deps.notifier
        self._process_files = deps.process_files
        self._auto_pass_hc = frozenset(deps.auto_pass_hc)
        self._admin_open_ids = frozenset(deps.admin_open_ids)

    async def _deliver_process_files(self, job: PipelineJob) -> None:
        try:
            await asyncio.get_event_loop().run_in_executor(None, self._process_files.deliver, job)
        except Exception as err:  # noqa: BLE001 - 归档失败不影响审核
            log.warning("topic6 process files delivery failed job=%s: %s", job.job_id, err)

    # ---- SendHcCard(runner → hitl)----------------------------------------

    async def send_hc_card(
        self,
        _job: PipelineJob,
        _hc_kind: str,
        _event_id: int,
        _payload: dict,
    ) -> Optional[str]:
        # [P0-2] HC 发卡前：强制触发 artifact_sync + 发布产物到飞书
        # published_urls: {name: {"url","token","type",...}}；卡片只用 url
        published_urls: dict | None = None
        if self._publisher is not None and self._publisher.enabled:
            # 首个 HC 发卡前创建 job 子文件夹（此时 project_dir 已由 payload 回写）；
            # 后续 HC 复用已落库的 docs_folder_token
            if not _job.docs_folder_token:
                try:
                    folder_token = await asyncio.get_event_loop().run_in_executor(
                        None, self._publisher.create_job_folder, _job,
                    )
                    if folder_token:
                        self._store.update_docs_folder_token(_job.job_id, folder_token)
                        _job.docs_folder_token = folder_token
                        log.info("topic6 hc card: late-created docs folder job=%s token=%s",
                                 _job.job_id, folder_token)
                except Exception as err:  # noqa: BLE001
                    log.warning("topic6 hc card: late folder creation failed: %s", err)

            if _job.docs_folder_token:
                # 强制同步产物到本地（默认 60 秒轮询可能还没跑到）
                # Agent 可能刚 publish wide_table，Files API 有传播延迟，最多重试 2 次（间隔 5 秒）。
                # 只有「本地文件未同步」返回空 dict 才重试；飞书写入失败返回带 error 的条目，
                # 非空即跳出，不会再建一张同名表。
                _max_sync_attempts = 3
                for _attempt in range(1, _max_sync_attempts + 1):
                    if self._artifact_sync is not None:
                        try:
                            await self._artifact_sync.sync_once(_job.job_id, _job.ma_session_id)
                        except Exception as err:  # noqa: BLE001
                            log.warning("topic6 pre-hc artifact sync failed (attempt %d): %s", _attempt, err)
                    # 尝试发布
                    try:
                        published_urls = await self._publisher.publish_hc_artifacts(
                            _job, _hc_kind, _payload,
                            sync_root=self._sync_root,
                            job_folder_token=_job.docs_folder_token,
                        )
                    except Exception as err:  # noqa: BLE001
                        log.warning("topic6 publish_hc_artifacts failed: %s", err)
                        published_urls = None
                    if published_urls:
                        log.info(
                            "topic6 publish_hc_artifacts result job=%s hc=%s urls=%s (attempt %d)",
                            _job.job_id, _hc_kind, published_urls, _attempt,
                        )
                        break
                    if _attempt < _max_sync_attempts:
                        log.info(
                            "topic6 artifact not found yet, retrying in 5s (attempt %d/%d) job=%s",
                            _attempt, _max_sync_attempts, _job.job_id,
                        )
                        await asyncio.sleep(5)
                if not published_urls:
                    log.warning(
                        "topic6 publish_hc_artifacts empty after %d attempts job=%s hc=%s",
                        _max_sync_attempts, _job.job_id, _hc_kind,
                    )
                # 过程关键文件归档（刚同步过，直接用本地文件）：后台执行，不推迟发卡；失败只记日志
                if self._process_files is not None and self._process_files.enabled:
                    asyncio.get_event_loop().create_task(self._deliver_process_files(_job))

        if published_urls:
            # 落库 token/type/url，审核通过后据此回读用户在线修改
            try:
                self._store.set_hc_artifacts(_event_id, {
                    name: {k: item.get(k, "") for k in ("token", "type", "url")}
                    for name, item in published_urls.items()
                    if isinstance(item, dict) and not item.get("error")
                })
            except Exception as err:  # noqa: BLE001 - 不影响发卡
                log.warning("topic6 set_hc_artifacts failed event=%s: %s", _event_id, err)

        card = build_hc_card(_job, _hc_kind, _event_id, _payload, artifact_urls(published_urls),
                             artifact_errors(published_urls))

        # 正常路径复用任务启动时创建的主卡，整个 job 在会话里始终只有一张卡片。
        try:
            message_id = await self._runner.patch_job_card(_job.job_id, card)
            if message_id is None:
                loop = asyncio.get_event_loop()
                if _job.root_message_id:
                    message_id, topic_thread_id = await loop.run_in_executor(
                        None,
                        lambda: self._runner._feishu.send_interactive_card_in_thread(  # noqa: SLF001
                            _job.root_message_id, card
                        ),
                    )
                    if topic_thread_id:
                        self._store.set_topic_thread_id(
                            _job.job_id, topic_thread_id
                        )
                else:
                    message_id = await loop.run_in_executor(
                        None,
                        lambda: self._runner._feishu.send_interactive_card(  # noqa: SLF001 - 网关内包
                            _job.chat_id, card
                        ),
                    )
                if message_id:
                    self._store.set_progress_card_message_id(_job.job_id, message_id)
                    _job.progress_card_message_id = message_id
        except Exception as error:  # noqa: BLE001 - 卡片失败让 runner 兜底
            log.exception(
                "topic6 send_hc_card failed job=%s hc=%s: %s",
                _job.job_id, _hc_kind, error,
            )
            if _hc_kind in self._auto_pass_hc:
                # 自动通过不依赖卡片：卡片失败也照常放行，否则任务会卡在 wait_hc 无人处理
                asyncio.get_event_loop().create_task(self._auto_pass(_job.job_id, _event_id))
                return None
            raise
        log.info(
            "topic6 hc card shown job=%s hc=%s message_id=%s",
            _job.job_id, _hc_kind, message_id,
        )

        if _hc_kind in self._auto_pass_hc:
            # 产物发布/过程文件归档照常做完再放行；当前处于 SSE 消费任务内，resume_job 会
            # cancel 该任务，所以必须另起任务执行，不能在这里直接 await。
            asyncio.get_event_loop().create_task(self._auto_pass(_job.job_id, _event_id))
            return message_id

        # HC 卡片已发出，主动 @ 通知审核人（任务可能运行了几小时，需要即时感知）
        if self._notifier is not None:
            try:
                self._notifier.notify_hc_ready(_job, _hc_kind)
            except Exception as err:  # noqa: BLE001
                log.warning("topic6 hc reviewer notification failed: %s", err)

        return message_id

    # ---- HandleCardAction(orchestrator → hitl)----------------------------

    async def handle_card_action(self, action: Any) -> None:
        """SDK 的 ``cardAction`` 回调入口。

        ``action`` 是 lark_oapi 归一化后的 ``Card`` 对象,主要用到:
          - ``action.action.value``:我们塞进去的 dict(job_id/hc/event_id/decision)
          - ``action.open_message_id``:卡片 message_id(反查 + patch 用)
          - ``action.open_id``:点按钮的人;做归属校验 / 展示用

        点按钮后必须做三件事,缺一不可:
          1. store.resolve_hc_event 落库(审计)
          2. patch 卡片到"已处理"终态(视觉反馈,否则用户以为点了没生效)
          3. runner.resume_job 把通过或打回决策塞回 MA Session 继续跑
        """
        payload = _extract_action_value(action)
        if not payload:
            log.warning("topic6 handle_card_action: 无 value,忽略。raw=%r", action)
            return

        decision = str(payload.get("decision") or "").strip().lower()
        if decision not in {DECISION_PASS, DECISION_REJECT, DECISION_REMARK}:
            log.warning(
                "topic6 handle_card_action: 非法 decision=%s，忽略",
                decision,
            )
            return
        event_id = payload.get("event_id")
        job_id = payload.get("job_id") or ""
        hc_kind = payload.get("hc") or ""

        # 反查 HC 记录:优先 event_id;拿不到再 fallback 卡片 message_id。
        # lark_oapi Card 对象把卡片消息 id 字段名叫 open_message_id,不是 message_id。
        card_message_id = (
            getattr(action, "open_message_id", "")
            or getattr(action, "message_id", "")
            or ""
        )
        hc_event: Optional[HcEvent] = None
        if isinstance(event_id, int) or (isinstance(event_id, str) and event_id.isdigit()):
            hc_event = self._store.get_hc_event(int(event_id))
        if hc_event is None and card_message_id:
            hc_event = self._store.get_pending_hc_by_card(card_message_id)
        if hc_event is None:
            log.warning(
                "topic6 handle_card_action: 未找到 HC 记录 job=%s event=%s decision=%s",
                job_id, event_id, decision,
            )
            return
        hc_kind = hc_event.hc_kind
        if hc_event.resolved_at is not None:
            log.info(
                "topic6 handle_card_action: HC event=%s 已处理过(decision=%s),忽略重复回调",
                hc_event.id, hc_event.user_decision,
            )
            # 已处理但按钮还在?兜底再 patch 一次到终态,避免用户反复点。
            if card_message_id or hc_event.card_message_id:
                await self._patch_resolved_card(
                    card_message_id or hc_event.card_message_id,
                    hc_event,
                    action,
                )
            return

        job = self._store.get_job(hc_event.job_id)
        if job is None:
            log.warning("topic6 handle_card_action: 找不到 job=%s", hc_event.job_id)
            return
        if job.status in ("stopping", "stopped"):
            self._reply_sync(job.chat_id, "任务正在停止或已停止，审核按钮已失效。")
            return
        # 归属校验：只有发起人本人或配置里的管理员能裁决他人任务（与 /continue 同口径）。
        operator_open_id, _ = _extract_operator_open_id(action)
        if not may_review(job, operator_open_id, tuple(self._admin_open_ids)):
            log.info(
                "topic6 handle_card_action: 越权审核被拒 job=%s operator=%s",
                job.job_id,
                operator_open_id,
            )
            self._reply_sync(
                job.chat_id,
                f"任务 {job.job_id} 不是你发起的，只有发起人或管理员可以审核。",
            )
            return

        note = _extract_action_note(action) or ""
        # 备注按钮:仅记录一条 remark 事件,不 resume——等用户 @bot 补一句正文再唤醒。
        if decision == DECISION_REMARK and not note:
            self._store.append_remark(hc_event.id, PENDING_REMARK_NOTE)
            self._reply_sync(
                job.chat_id, f"📝 已记 {hc_kind} 备注意向,请再 @bot 一条说明。"
            )
            return
        operator_label = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: _resolve_operator_label(
                action, self._runner._feishu  # noqa: SLF001
            ),
        )
        self._store.resolve_hc_event(
            hc_event.id,
            decision,
            note,
            operator_label=operator_label,
        )
        log.info(
            "topic6 hc resolved job=%s hc=%s event=%s decision=%s note=%s",
            job.job_id, hc_kind, hc_event.id, decision, note[:80],
        )

        # 视觉反馈:把原卡片 patch 成"已处理"终态。写库之后再 patch,顺序不能反,
        # 否则中途异常会留下"库里已 resolve 但卡片还挂着按钮"的诡异态。patch 失败
        # 不阻塞主流程——决策已经落库,resume 该跑还是跑。
        target_message_id = card_message_id or hc_event.card_message_id
        if target_message_id:
            hc_event_updated = HcEvent(
                id=hc_event.id,
                job_id=hc_event.job_id,
                hc_kind=hc_event.hc_kind,
                payload=hc_event.payload,
                card_message_id=hc_event.card_message_id,
                user_decision=decision,
                user_note=note,
                operator_label=operator_label,
                created_at=hc_event.created_at,
                resolved_at=int(time.time()),
            )
            await self._patch_resolved_card(
                target_message_id,
                hc_event_updated,
                action,
                operator_label=operator_label,
            )

        # pass / reject 都注入 MA Session；reject 由 Coordinator 选择回退或调整。
        decision_message = _build_decision_message(hc_kind, decision, note)
        # HC1/HC2 通过时：Gateway 回读飞书在线表格；用户改过才挂载新版本并提示 Agent 覆盖
        if decision == DECISION_PASS and hc_kind in ("HC1", "HC2"):
            decision_message += await self._reread_edited_sheet(job, hc_event)
        try:
            await self._runner.resume_job(job, decision_message)
            # P1-2: resume 成功后 @ 通知任务发起人（必须在 try 内）
            _decision_labels = {
                DECISION_PASS: "通过",
                DECISION_REJECT: "打回",
                DECISION_REMARK: "补充说明",
            }
            label = _decision_labels.get(decision, decision)
            try:
                self._reply_sync(
                    job.chat_id,
                    f"{hc_kind} 审核结果：{label}，Pipeline 继续运行中。"
                    f"（操作人：{operator_label}）",
                )
            except Exception as notify_err:  # noqa: BLE001
                log.warning("topic6 at-user notification failed: %s", notify_err)
        except Exception as error:  # noqa: BLE001 - resume 失败也要通知飞书
            log.exception("topic6 resume_job failed job=%s: %s", job.job_id, error)
            self._reply_sync(job.chat_id, f"⚠️ {hc_kind} 续跑失败:{error!s}"[:200])

    async def _auto_pass(self, job_id: str, event_id: int) -> None:
        """配置为自动通过的 HC：落库 pass → 卡片改已通过 → 注入「{HC} pass」续跑。

        不回读在线表格（没有人工修改窗口）。与按钮回调共用 resolved_at 去重：
        已被人工处理或任务已停止时什么都不做。
        """
        hc_event = self._store.get_hc_event(event_id)
        job = self._store.get_job(job_id)
        if hc_event is None or job is None or hc_event.resolved_at is not None:
            return
        # send_hc_card 运行在该 Session 的 SSE 消费任务里，返回后它还要退出 stream 上下文。
        # 先等它自然结束再 resume，避免 resume_job 把一个尚未收尾的消费任务 cancel 掉。
        prev = self._runner._active_streams.get(job.ma_session_id)  # noqa: SLF001
        if prev is not None and prev is not asyncio.current_task() and not prev.done():
            await asyncio.wait({prev}, timeout=AUTO_PASS_STREAM_WAIT_SEC)
        job = self._store.get_job(job_id)
        hc_event = self._store.get_hc_event(event_id)
        if job is None or hc_event is None or hc_event.resolved_at is not None:
            return
        if job.status in ("stopping", "stopped"):
            return
        hc_kind = hc_event.hc_kind
        self._store.resolve_hc_event(
            event_id, DECISION_PASS, "", operator_label=AUTO_PASS_OPERATOR,
        )
        log.info("topic6 hc auto passed job=%s hc=%s event=%s", job_id, hc_kind, event_id)
        try:
            await self._runner.patch_job_card(job_id, build_hc_resolved_card(
                job=job, hc_kind=hc_kind, payload=hc_event.payload or {},
                decision=DECISION_PASS, note="", operator_label=AUTO_PASS_OPERATOR,
            ))
        except Exception as error:  # noqa: BLE001 - 卡片失败不阻塞续跑
            log.warning("topic6 auto pass card patch failed job=%s hc=%s: %s", job_id, hc_kind, error)
        try:
            await self._runner.resume_job(
                job, _build_decision_message(hc_kind, DECISION_PASS, ""),
            )
        except Exception as error:  # noqa: BLE001
            log.exception("topic6 auto pass resume failed job=%s hc=%s: %s", job_id, hc_kind, error)
            self._reply_sync(job.chat_id, f"⚠️ {hc_kind} 自动通过后续跑失败:{error!s}"[:200])
            return
        self._reply_sync(job.chat_id, f"{hc_kind} 已按配置自动通过，Pipeline 继续运行中。")

    # ---- helper --------------------------------------------------------------

    async def _reread_edited_sheet(self, job: PipelineJob, hc_event: HcEvent) -> str:
        """回读 HC 宽表在线修改，返回追加到决策消息的提示（未修改返回空串）。

        改过：导出 xlsx → 上传方舟 Files → 挂到 Session uploads，提示 Agent 覆盖沙箱宽表。
        任何异常只降级为一句"使用沙箱版本继续"，绝不阻塞 resume。
        """
        sheet = (hc_event.artifacts or {}).get("wide_table") or {}
        token = sheet.get("token") if isinstance(sheet, dict) else ""
        if not token or self._publisher is None:
            return ""
        hc_kind = hc_event.hc_kind
        wide_table_path = str(hc_event.payload.get("wide_table_path") or "")
        name = Path(wide_table_path).name if wide_table_path else "wide_table.xlsx"
        try:
            loop = asyncio.get_event_loop()
            data = await loop.run_in_executor(
                None, self._publisher.fetch_user_edited_sheet, token, hc_event.created_at,
            )
            if not data:
                return ""
            ark = self._runner._ark  # noqa: SLF001 - 网关内包
            file_id = await ark.upload_file(name, XLSX_MIME, data)
            mount_path = f"{SHEET_EDIT_MOUNT_DIR}/{hc_kind}/{name}"
            await ark.add_session_file(job.ma_session_id, file_id, mount_path)
        except Exception as err:  # noqa: BLE001 - 回读失败不阻塞续跑
            log.exception(
                "topic6 reread edited sheet failed job=%s hc=%s token=%s: %s",
                job.job_id, hc_kind, token, err,
            )
            return SHEET_REREAD_FAILED_NOTE
        log.info(
            "topic6 edited sheet mounted job=%s hc=%s token=%s mount=%s size=%d",
            job.job_id, hc_kind, token, mount_path, len(data),
        )
        target = wide_table_path or "沙箱内的宽表文件"
        return (
            f"\n注意：用户在飞书在线表格中修改了 {hc_kind} 宽表，最新版本已挂载到 "
            f"/mnt/session/uploads/{mount_path}。继续后续阶段前，请先用它覆盖 {target}"
            f"（若该路径在 /mnt/session/outputs 下，同时覆盖项目 05_合并/ 下的同名源文件），"
            f"并核对行数与列名是否与原宽表一致（列不应缺失；行数变化需在后续说明中注明）。"
        )

    async def _patch_resolved_card(
        self,
        card_message_id: str,
        hc_event: HcEvent,
        action: Any,
        *,
        operator_label: str = "",
    ) -> None:
        """把 HC 卡片 patch 到"已处理"终态。失败降级为一条文本兜底,不抛。"""
        job = self._store.get_job(hc_event.job_id)
        if job is None:
            return
        if not operator_label:
            operator_label = hc_event.operator_label
        if not operator_label:
            loop = asyncio.get_event_loop()
            operator_label = await loop.run_in_executor(
                None,
                lambda: _resolve_operator_label(
                    action, self._runner._feishu  # noqa: SLF001
                ),
            )
        resolved_card = build_hc_resolved_card(
            job=job,
            hc_kind=hc_event.hc_kind,
            payload=hc_event.payload or {},
            decision=hc_event.user_decision,
            note=hc_event.user_note or "",
            operator_label=operator_label,
        )
        try:
            await self._runner.patch_job_card(hc_event.job_id, resolved_card)
        except Exception as error:  # noqa: BLE001 - patch 失败退化成一条文本
            log.warning(
                "topic6 patch resolved card failed job=%s hc=%s message=%s: %s",
                hc_event.job_id, hc_event.hc_kind, card_message_id, error,
            )

    def _reply_sync(self, chat_id: str, text: str) -> None:
        try:
            self._runner._feishu.send_to_chat(chat_id, text)  # noqa: SLF001
        except Exception as error:  # noqa: BLE001
            log.warning("topic6 hitl reply failed chat=%s: %s", chat_id, error)



# ---- 纯函数:回调 payload 解析 ---------------------------------------------

    async def handle_remark_message(
        self,
        *,
        chat_id: str,
        thread_id: str,
        user_open_id: str,
        text: str,
    ) -> bool:
        """把“备注按钮后补发的文本”接回待审核 Job；未命中返回 False。"""
        job = self._store.get_active_job_by_session_key(
            chat_id, thread_id, user_open_id
        )
        if job is None:
            return False
        hc_event = self._store.latest_hc_for_job(job.job_id, job.current_phase)
        if (
            hc_event is None
            or hc_event.resolved_at is not None
            or hc_event.user_note != PENDING_REMARK_NOTE
        ):
            return False

        note = text.strip()
        if not note:
            return False
        action = {
            "chat_id": chat_id,
            "operator": {"open_id": user_open_id},
        }
        operator_label = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: _resolve_operator_label(
                action, self._runner._feishu  # noqa: SLF001
            ),
        )
        self._store.resolve_hc_event(
            hc_event.id,
            DECISION_REMARK,
            note,
            operator_label=operator_label,
        )
        if hc_event.card_message_id:
            resolved = HcEvent(
                id=hc_event.id,
                job_id=hc_event.job_id,
                hc_kind=hc_event.hc_kind,
                payload=hc_event.payload,
                card_message_id=hc_event.card_message_id,
                user_decision=DECISION_REMARK,
                user_note=note,
                operator_label=operator_label,
                created_at=hc_event.created_at,
                resolved_at=int(time.time()),
            )
            await self._patch_resolved_card(
                hc_event.card_message_id,
                resolved,
                action,
                operator_label=operator_label,
            )
        await self._runner.resume_job(
            job,
            _build_decision_message(hc_event.hc_kind, DECISION_REMARK, note),
        )
        return True

    # ---- helper --------------------------------------------------------------


def _extract_action_value(action: Any) -> Optional[dict]:
    """从 lark_channel CardActionEvent / dict 里挖出按钮 value 结构。"""
    inner = getattr(action, "action", None)
    if inner is None and isinstance(action, dict):
        inner = action.get("action")
    inner = inner or {}
    value = getattr(inner, "value", None)
    if value is None and isinstance(inner, dict):
        value = inner.get("value")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            value = None
    if isinstance(value, dict):
        return value
    name = getattr(inner, "name", None)
    if name is None and isinstance(inner, dict):
        name = inner.get("name")
    if name == "reject_submit":
        return {"decision": DECISION_REJECT}
    if name == "remark_submit":
        return {"decision": DECISION_REMARK}
    return None


def _extract_action_note(action: Any) -> Optional[str]:
    """审核表单可能配合 input 组件;从 form_value / input_value 抽出说明文本。"""
    inner = getattr(action, "action", None)
    if inner is None and isinstance(action, dict):
        inner = action.get("action")
    if inner is None:
        return None
    form_value = getattr(inner, "form_value", None)
    if form_value is None and isinstance(inner, dict):
        form_value = inner.get("form_value")
    if isinstance(form_value, str):
        try:
            form_value = json.loads(form_value)
        except (TypeError, ValueError):
            form_value = {}
    form_value = form_value or {}
    if isinstance(form_value, dict):
        note = (
            form_value.get("reject_reason")
            or form_value.get("remark_note")  # 兼容已发出的旧卡片
            or form_value.get("note")
        )
        if isinstance(note, str) and note.strip():
            return note.strip()
    input_value = getattr(inner, "input_value", None)
    if input_value is None and isinstance(inner, dict):
        input_value = inner.get("input_value")
    if isinstance(input_value, str) and input_value.strip():
        return input_value.strip()
    return None


def _extract_operator_open_id(action: Any) -> tuple[str, str]:
    """从 lark_channel CardActionEvent / dict 里抠出 (open_id, chat_id)。

    lark_channel 归一后的 CardActionEvent 结构:顶层 chat_id / message_id,operator 子对象
    携带 open_id(见 lark_oapi.channel.types.EventOperator)。同时兼容纯 dict 形态,便于测试。
    open_id 为空时返回 ("", chat_id) 由上层兜底。
    """
    operator = getattr(action, "operator", None)
    if operator is None and isinstance(action, dict):
        operator = action.get("operator") or {}
    open_id = getattr(operator, "open_id", "") if operator is not None else ""
    if isinstance(operator, dict):
        open_id = open_id or str(operator.get("open_id") or "")
    chat_id = getattr(action, "chat_id", "") or ""
    if isinstance(action, dict):
        chat_id = chat_id or str(action.get("chat_id") or "")
    return str(open_id or ""), str(chat_id or "")


def _resolve_operator_label(action: Any, feishu: Any) -> str:
    """把卡片回调转成"已处理"卡片上的操作人标签,优先展示真名。

    飞书卡片按钮事件 payload 里只带 open_id(见 P2CardActionTrigger.operator),SDK 也没
    做姓名解析。走 feishu.resolve_operator_name 反查:群里命中 chat_roster 缓存零额外 API,
    单聊/名册 miss 单发 contact.v3.user.get。反查拿到真名就直接用;拿不到(权限没开 /
    contact API 失败)退回 open_id 后 6 位短标识;完全没 open_id 才落到"未知操作人"。
    """
    open_id, chat_id = _extract_operator_open_id(action)
    if not open_id:
        return "未知操作人"
    name = ""
    if feishu is not None:
        try:
            name = feishu.resolve_operator_name(open_id, chat_id=chat_id or None)
        except Exception:  # noqa: BLE001 - 反查失败退回 open_id 短标识
            name = ""
    if name:
        return name
    return f"操作人 ...{open_id[-6:]}"


def _build_decision_message(hc_kind: str, decision: str, note: str) -> str:
    """把决策拼成一句注入 MA Session 的 user.message。

    coordinator.system.md 的对应节点会解析这句 user.message:``HC1 pass`` 直接放行;
    ``HC1 reject: <原因>`` 触发回退;``HC1 remark: <补充>`` 视为带备注通过。
    """
    if decision == DECISION_PASS:
        return f"{hc_kind} pass"
    if decision == DECISION_REJECT:
        return f"{hc_kind} reject: {note or '无说明'}"
    if decision == DECISION_REMARK:
        return f"{hc_kind} remark: {note or '无补充'}"
    return f"{hc_kind} {decision}"

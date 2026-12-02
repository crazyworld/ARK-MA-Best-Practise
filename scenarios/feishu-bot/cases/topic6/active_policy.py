"""topic6 的启动与审核策略：每发起人单活跃 + 全局并发上限 + 审核归属。

纯策略，不依赖 arkagent / 飞书 SDK，便于单测，并被 runner、gateway、hitl 共用同一口径。

设计口径（与上游"全局单活跃"的差异）：
- 锁维度 = ``user_open_id``。同一个人跨群、跨话题都不能同时跑两份；人与人之间互不影响。
- 全局只留一条容量闸门 ``max_concurrent_jobs``（默认 3，0 = 不限），防的是 212 单机与
  LLM 配额被打满，不是业务互斥；满额时直接回绝并给明确文案，不排队。
- HC 审核归属：只有发起人或 ``admin_open_ids`` 里的人能点。
"""
from __future__ import annotations

from typing import Any, Optional, Protocol

try:
    from .pipeline_store import STATUS_WAIT_HC
except ImportError:  # pragma: no cover - standalone compatibility
    from pipeline_store import STATUS_WAIT_HC

DEFAULT_MAX_CONCURRENT_JOBS = 3


class ActiveJobConflict(Exception):
    """不允许发起新任务；message 直接回给用户。"""


class ActiveJobStore(Protocol):
    def get_active_job_by_user(self, user_open_id: str) -> Any: ...
    def count_active_jobs(self) -> int: ...


def start_conflict_reason(
    store: ActiveJobStore,
    user_open_id: str,
    *,
    limit: int = DEFAULT_MAX_CONCURRENT_JOBS,
) -> str:
    """返回不许发起的原因；空串表示放行。

    先判本人的任务再判全局容量：对用户来说"你自己有一个在跑"比"并发已满"有用得多。
    """
    own = store.get_active_job_by_user(user_open_id)
    if own is not None:
        state = "等待审核" if own.status == STATUS_WAIT_HC else "运行中"
        return (
            f"你已有一个热点周报任务{state}"
            f"（mode={own.mode}，phase={own.current_phase}，job={own.job_id}）。"
            "请等它结束后再发起；要立刻重开请先发送 /new 取消它。"
        )
    if limit and limit > 0:
        active = store.count_active_jobs()
        if active >= limit:
            return f"当前并发已满（{active}/{limit}），请稍后再发起。"
    return ""


def check_can_start(
    store: ActiveJobStore,
    user_open_id: str,
    *,
    limit: int = DEFAULT_MAX_CONCURRENT_JOBS,
) -> None:
    reason = start_conflict_reason(store, user_open_id, limit=limit)
    if reason:
        raise ActiveJobConflict(reason)


def may_review(job: Any, operator_open_id: str, admin_open_ids: tuple[str, ...] = ()) -> bool:
    """HC 卡片/备注的归属校验：发起人本人，或配置里的管理员。空操作人一律不放行。"""
    operator = (operator_open_id or "").strip()
    if not operator:
        return False
    return operator == getattr(job, "user_open_id", "") or operator in set(admin_open_ids or ())


def normalize_limit(raw: Optional[str]) -> int:
    """TOPIC6_MAX_CONCURRENT_JOBS 解析：空 = 默认 3，0/负数 = 不限，非法值按默认。"""
    text = (raw or "").strip()
    if not text:
        return DEFAULT_MAX_CONCURRENT_JOBS
    try:
        value = int(text)
    except ValueError:
        return DEFAULT_MAX_CONCURRENT_JOBS
    return max(value, 0) if value > 0 else 0

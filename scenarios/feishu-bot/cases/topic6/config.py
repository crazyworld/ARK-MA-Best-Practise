"""topic6 case 的配置:飞书凭据 + topic6 专属的 coordinator/environment/memory。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

try:
    from .active_policy import DEFAULT_MAX_CONCURRENT_JOBS, normalize_limit
except ImportError:  # pragma: no cover - standalone compatibility
    from active_policy import DEFAULT_MAX_CONCURRENT_JOBS, normalize_limit


# 每个任务的过程/结果文件（job 文件夹、Phase F 报告文档）都授 full_access 的邮箱。
# TOPIC6_SHARE_EMAILS 显式配置时整体覆盖（逗号分隔；配成空串=不共享）。
DEFAULT_SHARE_EMAILS = (
    "xiuyuan.zhao@bluefocus.com",
    "jiesong.yuan@bluefocus.com",
    "xueqi.wang1@bluefocus.com",
)

# 不等人工、直接按 pass 续跑的 HC。TOPIC6_AUTO_PASS_HC 显式配置时整体覆盖(空串=全部人工)。
DEFAULT_AUTO_PASS_HC = ("HC1",)
_HC_KINDS = ("HC1", "HC2", "HC3")

REQUIRED_KEYS = [
    "ARK_API_KEY",
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
    "TOPIC6_COORDINATOR_AGENT_ID",
    "TOPIC6_ENVIRONMENT_ID",
]


@dataclass(frozen=True)
class Topic6Config:
    ark_api_key: str
    ark_base_url: str
    feishu_app_id: str
    feishu_app_secret: str
    coordinator_agent_id: str
    environment_id: str
    memory_store_id: str
    pipeline_db_path: str
    artifact_sync_dir: str
    artifact_poll_interval_sec: float
    vault_id: str
    authorized_open_ids: tuple[str, ...]
    skip_miaoda_oauth: bool
    # BYOK Direct 模式：企业自有模型的鉴权凭证，按请求以
    # X-User-Model-Header-{model_auth_header_name} 动态附加，不写入方舟侧持久配置。
    # coordinator.json 走 bmc-llm-relay 时两者必填（gateway._byok_model_headers 启动校验）。
    model_auth_header_name: str = ""
    model_auth_header_value: str = ""
    # 飞书共享根文件夹 token：HC 产物自动发布到此文件夹下的 job 子文件夹中
    docs_folder_token: str = ""
    # lark-cli Bot 身份 Vault（只含 LARKSUITE_CLI_TENANT_ACCESS_TOKEN）。为空时 Gateway
    # 启动后按名字自动置备（ensure_lark_cli_vault, name_hint=topic6-bot）。
    lark_bot_vault_id: str = ""
    # 可替他人续跑任务的管理员(回复他人任务的进度卡片发 /continue);留空=仅发起人。
    admin_open_ids: tuple[str, ...] = ()
    share_emails: tuple[str, ...] = DEFAULT_SHARE_EMAILS
    auto_pass_hc: tuple[str, ...] = DEFAULT_AUTO_PASS_HC
    # 全局同时运行的热点周报任务上限（跨用户）。0 = 不限；到顶直接回绝，不排队。
    max_concurrent_jobs: int = DEFAULT_MAX_CONCURRENT_JOBS
    # Gateway 侧妙搭兜底发布（Phase H 遇不可抗力时的 backup）。cli 为空 = 不启用兜底，行为与原来一致。
    miaoda_cli_bin: str = ""
    miaoda_node_bin_dir: str = ""
    # 调度方 open_id → 固定真人 open_id（TOPIC6_PROXY_OPEN_IDS="ou_bot:ou_human,..."）。
    # 调度 Bot 代发的消息按该真人处理（白名单/妙搭 OAuth/HC 通知/操作人）。临时能力。
    proxy_open_ids: tuple[tuple[str, str], ...] = ()


def _proxy_open_ids(environ: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    pairs = []
    for item in (environ.get("TOPIC6_PROXY_OPEN_IDS") or "").replace(",", " ").split():
        src, sep, dst = item.partition(":")
        if not sep or not src.strip() or not dst.strip():
            raise RuntimeError(f"TOPIC6_PROXY_OPEN_IDS 格式应为 源open_id:目标open_id，非法项:{item}")
        pairs.append((src.strip(), dst.strip()))
    return tuple(pairs)

def _auto_pass_hc(environ: Mapping[str, str]) -> tuple[str, ...]:
    raw = environ.get("TOPIC6_AUTO_PASS_HC")
    if raw is None:
        return DEFAULT_AUTO_PASS_HC
    kinds = tuple(dict.fromkeys(k.strip().upper() for k in raw.replace(",", " ").split() if k.strip()))
    invalid = [k for k in kinds if k not in _HC_KINDS]
    if invalid:
        raise RuntimeError(f"TOPIC6_AUTO_PASS_HC 只能取 {'/'.join(_HC_KINDS)}，非法值:{', '.join(invalid)}")
    return kinds


def load_case_config(env: Optional[Mapping[str, str]] = None) -> Topic6Config:
    environ = os.environ if env is None else env
    missing = [k for k in REQUIRED_KEYS if not (environ.get(k) or "").strip()]
    if missing:
        raise RuntimeError(f"缺少环境变量:{', '.join(missing)}")
    open_ids = tuple(
        i.strip()
        for i in (environ.get("AUTHORIZED_OPEN_IDS") or "").replace(",", " ").split()
        if i.strip()
    )
    poll_interval = float(environ.get("TOPIC6_ARTIFACT_POLL_INTERVAL_SEC") or "60")
    if poll_interval <= 0:
        raise RuntimeError("TOPIC6_ARTIFACT_POLL_INTERVAL_SEC 必须大于 0")
    default_artifact_dir = Path(__file__).resolve().parent / "data" / "artifacts"
    return Topic6Config(
        ark_api_key=environ["ARK_API_KEY"],
        ark_base_url=(environ.get("ARK_BASE_URL") or "https://ark.cn-beijing.volces.com/api/v3").rstrip("/"),
        feishu_app_id=environ["FEISHU_APP_ID"],
        feishu_app_secret=environ["FEISHU_APP_SECRET"],
        coordinator_agent_id=environ["TOPIC6_COORDINATOR_AGENT_ID"].strip(),
        environment_id=environ["TOPIC6_ENVIRONMENT_ID"].strip(),
        memory_store_id=(environ.get("TOPIC6_MEMORY_STORE_ID") or "").strip(),
        pipeline_db_path=(environ.get("TOPIC6_PIPELINE_DB_PATH") or "").strip(),
        artifact_sync_dir=(
            environ.get("TOPIC6_ARTIFACT_SYNC_DIR") or str(default_artifact_dir)
        ).strip(),
        artifact_poll_interval_sec=poll_interval,
        vault_id=(environ.get("ARK_VAULT_ID") or "").strip(),
        authorized_open_ids=open_ids,
        skip_miaoda_oauth=(
            environ.get("TOPIC6_SKIP_MIAODA_OAUTH") or ""
        ).strip().lower() in ("1", "true", "yes"),
        model_auth_header_name=(environ.get("BYOK_MODEL_AUTH_HEADER_NAME") or "").strip(),
        model_auth_header_value=(environ.get("BYOK_MODEL_AUTH_HEADER_VALUE") or "").strip(),
        docs_folder_token=(environ.get("TOPIC6_DOCS_FOLDER_TOKEN") or "").strip(),
        lark_bot_vault_id=(environ.get("TOPIC6_LARK_BOT_VAULT_ID") or "").strip(),
        admin_open_ids=tuple(
            i.strip()
            for i in (environ.get("TOPIC6_ADMIN_OPEN_IDS") or "").replace(",", " ").split()
            if i.strip()
        ),
        share_emails=(
            DEFAULT_SHARE_EMAILS
            if environ.get("TOPIC6_SHARE_EMAILS") is None
            else tuple(
                e.strip()
                for e in environ["TOPIC6_SHARE_EMAILS"].replace(",", " ").split()
                if e.strip()
            )
        ),
        max_concurrent_jobs=normalize_limit(environ.get("TOPIC6_MAX_CONCURRENT_JOBS")),
        auto_pass_hc=_auto_pass_hc(environ),
        miaoda_cli_bin=(environ.get("TOPIC6_MIAODA_CLI_BIN") or "").strip(),
        miaoda_node_bin_dir=(environ.get("TOPIC6_MIAODA_NODE_BIN_DIR") or "").strip(),
        proxy_open_ids=_proxy_open_ids(environ),
    )

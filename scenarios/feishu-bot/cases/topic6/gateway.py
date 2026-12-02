"""topic6 case 的 Gateway:飞书 `/start` 命令 → 长任务 Runner + HITL 卡片回调。

只处理 topic6 场景的入站消息与卡片回调;不涉及数字员工的 /new /role /remember 指令。
非命令消息(以及未鉴权用户)给出用法提示。
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

from arkagent.feishu import IncomingMessage
from arkagent.lark_vault import (
    ensure_lark_cli_vault,
    fetch_feishu_tenant_access_token,
    update_lark_cli_vault_token,
)
from arkagent.store import GatewayStore

try:
    from .artifact_sync import Topic6ArtifactSync
    from .miaoda_publisher import MiaodaPublisher, locate_web_artifact
    from .feishu_doc_publisher import FeishuDocPublisher
    from .process_files import ProcessFileDelivery
    from .job_notifier import JobNotifier
    from .pipeline_store import (
        STATUS_DONE,
        STATUS_FAILED,
        STATUS_RUNNING,
        STATUS_WAIT_HC,
        PipelineJob,
        PipelineStore,
    )
    from .topic6_hitl import Topic6Hitl, Topic6HitlDeps
    from .topic6_runner import (
        Topic6Config as RunnerConfig,
        Topic6Runner,
        NEED_DECISION_REASON_MARK,
        Topic6RunnerError,
        is_start_command,
        normalize_user_text,
        parse_trigger,
    )
    from .topic6_user_oauth import (
        FeishuOAuth,
        OAuthTransientError,
        Topic6UserAuthorization,
        UserAuthorizationRequired,
    )
    from .config import Topic6Config
except ImportError:  # pragma: no cover - standalone compatibility
    from artifact_sync import Topic6ArtifactSync
    from miaoda_publisher import MiaodaPublisher, locate_web_artifact
    from feishu_doc_publisher import FeishuDocPublisher
    from process_files import ProcessFileDelivery
    from job_notifier import JobNotifier
    from pipeline_store import (
        STATUS_DONE,
        STATUS_FAILED,
        STATUS_RUNNING,
        STATUS_WAIT_HC,
        PipelineJob,
        PipelineStore,
    )
    from topic6_hitl import Topic6Hitl, Topic6HitlDeps
    from topic6_runner import (
        Topic6Config as RunnerConfig,
        Topic6Runner,
        NEED_DECISION_REASON_MARK,
        Topic6RunnerError,
        is_start_command,
        normalize_user_text,
        parse_trigger,
    )
    from topic6_user_oauth import (
        FeishuOAuth,
        OAuthTransientError,
        Topic6UserAuthorization,
        UserAuthorizationRequired,
    )
    from config import Topic6Config

log = logging.getLogger("arkagent.case.topic6")

# 话题内文字确认 HC（与卡片按钮等价）。只认明确关键词，其余文字照旧走后续分支。
_TEXT_HC_PASS_RE = re.compile(r"^(?:通过|确认|同意|pass|ok)[。.!！]?$", re.IGNORECASE)
_TEXT_HC_REJECT_RE = re.compile(r"^(?:打回|驳回|reject)(?:[\s:：,，]+(.*))?$", re.IGNORECASE | re.DOTALL)
_TEXT_HC_REMARK_RE = re.compile(r"^(?:补充|备注|remark)[\s:：,，]+(.+)$", re.IGNORECASE | re.DOTALL)


def parse_text_hc_decision(text: str) -> tuple[str, str] | None:
    """「通过」→pass；「打回 原因」→reject；「补充 内容」→remark；其他返回 None。"""
    text = text.strip()
    if _TEXT_HC_PASS_RE.fullmatch(text):
        return "pass", ""
    match = _TEXT_HC_REJECT_RE.fullmatch(text)
    if match:
        return "reject", (match.group(1) or "").strip()
    match = _TEXT_HC_REMARK_RE.fullmatch(text)
    if match:
        return "remark", match.group(1).strip()
    return None

TOKEN_REFRESH_INTERVAL_S = 60.0
# 飞书 tenant token 剩余 >30min 时重复申请返回同一个；进入最后 30min 才签发新 token 且旧的
# 仍有效到期，因此在剩余 <30min 时换新，Vault 下一次解析即生效、无空窗。
BOT_TOKEN_REFRESH_MARGIN_S = 1800.0
BOT_VAULT_NAME_HINT = "topic6-bot"
BOT_VAULT_READY_TIMEOUT_S = 30.0
# in-chat 授权等待扫码的最大秒数；超过后取消 poll，用户需重新发送命令。
IN_CHAT_AUTH_TIMEOUT_S = 300.0
START_USAGE = (
    "当前 Bot 仅启用 topic6 场景。发送 `/start [模式]` 启动热点周报:"
    "`/start` 或 `/start full`(先 500 条校准再跑全量)、`/start demo`(50 条出报告)、"
    "`/start smoke`(30 条全流程冒烟测试,含 HC1+HC2+HC3)、`/start skip_sampling`(跳过 500 条采样,直接跑全量);"
    "模式后可带周期,如 `/start full W45`;"
    "发送 /continue 续跑最近一次任务;发送 /republish 在飞书文档修改正文或补图后重新发布网页;"
    "发送 /new 可取消当前任务;发送 /log 查看当前任务日志，或 /log <session_id> 查看指定 Session 日志。"
)
CONTINUE_COMMAND_RE = re.compile(r"^/(?:continue|resume)(?:\s+(.*))?$", re.IGNORECASE)
LOG_COMMAND_RE = re.compile(r"^/log(?:\s+(\S+))?$", re.IGNORECASE)
# /republish [job_id|session_id]:HC3 后在飞书文档改正文/补换配图,只重跑 Phase G+H(网页+妙搭)
REPUBLISH_COMMAND_RE = re.compile(r"^/republish(?:\s+(\S+))?$", re.IGNORECASE)
TEST_FEISHU_COMMAND_RE = re.compile(r"^/test_feishu$", re.IGNORECASE)
TEST_PHASE_F_COMMAND_RE = re.compile(r"^/test_phase_f$", re.IGNORECASE)


class Topic6Gateway:
    """飞书 gateway-like 对象:实现 accept + on_card_action。"""

    def __init__(
        self,
        config: Topic6Config,
        store: GatewayStore,
        runner: Topic6Runner,
        hitl: Topic6Hitl,
        user_authorization: Topic6UserAuthorization,
        reply,
        loop: asyncio.AbstractEventLoop,
        pipeline_store: PipelineStore | None = None,
        artifact_sync: Topic6ArtifactSync | None = None,
        publisher: FeishuDocPublisher | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._runner = runner
        self._hitl = hitl
        self._user_authorization = user_authorization
        self._reply = reply
        self._loop = loop
        self._pipeline_store = pipeline_store
        self._artifact_sync = artifact_sync
        self._publisher = publisher
        self._authorized = set(config.authorized_open_ids)
        self._ark = getattr(runner, "_ark", None)
        self._token_refresher: asyncio.Task | None = None
        self._bot_vault_id = getattr(config, "lark_bot_vault_id", "") or ""
        self._bot_token_expires_at = 0.0
        self._bot_vault_ready = asyncio.Event()
        # 每个 open_id 同时只允许一个 in-chat 授权流程
        self._pending_authorizations: dict[str, asyncio.Task] = {}

    def accept(self, message: IncomingMessage) -> bool:
        if not _should_handle_message(message):
            return False
        if not self._store.claim_event(message.event_id):
            return False
        self._loop.call_soon_threadsafe(
            lambda: asyncio.ensure_future(self._process(message))
        )
        return True

    def on_card_action(self, action: object) -> bool:
        self._loop.call_soon_threadsafe(
            lambda: asyncio.ensure_future(self._hitl.handle_card_action(action))
        )
        return True

    async def recover_active_jobs(self) -> None:
        """Gateway 启动后把本地活跃任务与 MA 历史事件对齐。

        恢复不会发送 ``/continue`` 或任意 user.message：MA 尚在运行时只重建 SSE
        订阅；已到 HC 时重建同一张待审卡；已终态时更新本地 SQLite 与进度卡。
        """
        # [P0-2] 启动时初始化飞书共享文件夹权限（幂等）
        if self._publisher is not None and self._publisher.enabled:
            try:
                await self._loop.run_in_executor(
                    None,
                    self._publisher.init_folder_permissions,
                    self._config.authorized_open_ids,
                )
            except Exception as err:  # noqa: BLE001
                log.warning("topic6 init docs folder permissions failed: %s", err)

        # 常驻 token 刷新协程：bot tenant token + 全部已授权用户，独立于任务生命周期。
        self.start_token_refresher()

        if self._pipeline_store is None:
            return
        active_jobs = self._pipeline_store.list_active_jobs()
        if not active_jobs:
            return

        log.info("topic6 startup recovery begins active_jobs=%s", len(active_jobs))
        results = await self._runner.recover_active_jobs()
        for job in active_jobs:
            current = self._pipeline_store.get_job(job.job_id)
            if current is None or current.status not in (STATUS_RUNNING, STATUS_WAIT_HC):
                continue
            if self._artifact_sync is not None:
                self._artifact_sync.start(current, self._loop)
        log.info("topic6 startup recovery completed results=%s", results)

    async def _process(self, message: IncomingMessage) -> None:
        try:
            # 调度 Bot 代发：按配置换成固定真人，后续白名单/OAuth/通知/操作人都按该人处理。
            proxy_to = dict(getattr(self._config, "proxy_open_ids", ()) or ()).get(message.user_open_id)
            if proxy_to:
                log.info("topic6 proxy sender %s -> %s", message.user_open_id, proxy_to)
                message = dataclasses.replace(message, user_open_id=proxy_to, user_id="")
            if self._authorized and message.user_open_id not in self._authorized:
                await self._reply(message.chat_id, "当前用户未授权。请联系管理员把你的 open_id 加入白名单。")
                self._store.complete_event(message.event_id, "completed")
                return

            text = normalize_user_text(message.text, message.mentioned_bot)
            if message.content_type == "post" and text.startswith("# "):
                # 富文本标题被 SDK 渲染成首行「# 标题」，去掉后再解析命令
                text = normalize_user_text(text.partition("\n")[2], message.mentioned_bot)

            if text == "/new":
                # 按发起人取消：跨群、跨话题都算，维度与 /start 的闸门一致。
                cancelled = await self._runner.cancel_active_jobs(
                    user_open_id=message.user_open_id,
                )
                if not cancelled:
                    await self._reply(
                        message.chat_id,
                        "[/new] 收到。你名下没有活跃任务,可发送 `/start [demo|full|smoke|skip_sampling]` 开新一轮。",
                    )
                else:
                    if self._artifact_sync is not None:
                        for job in cancelled:
                            self._artifact_sync.stop(job.job_id)
                            try:
                                await self._artifact_sync.sync_once(
                                    job.job_id, job.ma_session_id
                                )
                            except Exception as error:  # noqa: BLE001
                                log.warning(
                                    "topic6 final artifact sync failed job=%s: %s",
                                    job.job_id,
                                    error,
                                )
                    job_ids = "、".join(job.job_id for job in cancelled)
                    await self._reply(
                        message.chat_id,
                        f"[/new] 已取消你名下的 {len(cancelled)} 个任务 job_id={job_ids}"
                        "(状态置为 failed:cancelled_by_user)。可再发 `/start` 开新一轮。",
                    )
                self._store.complete_event(message.event_id, "completed")
                return

            continue_match = CONTINUE_COMMAND_RE.fullmatch(text)
            if continue_match:
                continuation_message = (continue_match.group(1) or "").strip() or "继续"
                user_vault_id = ""
                if not getattr(self._config, "skip_miaoda_oauth", False):
                    user_vault_id = await self._ensure_user_authorized(
                        message.chat_id, message.user_open_id
                    )
                try:
                    resumed = await self._runner.continue_job(
                        chat_id=message.chat_id,
                        thread_id=message.thread_id,
                        user_open_id=message.user_open_id,
                        message=continuation_message,
                        card_message_id=getattr(message, "reply_to_message_id", "") or "",
                        admin_open_ids=tuple(getattr(self._config, "admin_open_ids", ()) or ()),
                    )
                except Topic6RunnerError as error:
                    await self._reply(message.chat_id, f"[/continue] {error}")
                    self._store.complete_event(message.event_id, "completed")
                    return
                if resumed is None:
                    await self._reply(
                        message.chat_id,
                        "[/continue] 当前会话没有可续跑的任务。若要开新一轮，请发送 `/start [demo|full|smoke|skip_sampling]`。",
                    )
                else:
                    if getattr(resumed, "status", "") == STATUS_DONE:
                        await self._reply(
                            message.chat_id,
                            f"[/continue] 该 Session 已完成妙搭发布，任务已收口为完成 job_id={resumed.job_id}。\n"
                            f"发布链接：{getattr(resumed, 'online_url', '')}",
                        )
                        self._store.complete_event(message.event_id, "completed")
                        return
                    # 用户 token 由常驻 start_token_refresher 统一刷新，不再按任务保活。
                    if self._artifact_sync is not None:
                        self._artifact_sync.start(resumed, self._loop)
                    message_hint = (
                        "补充消息已注入。"
                        if continue_match.group(1) and continue_match.group(1).strip()
                        else "已注入「继续」。"
                    )
                    await self._reply(
                        message.chat_id,
                        f"[/continue] {message_hint}已重新订阅进度 job_id={resumed.job_id}。若该 Session 已在方舟侧终止，稍后进度卡片会回落为失败。",
                    )
                self._store.complete_event(message.event_id, "completed")
                return

            republish_match = REPUBLISH_COMMAND_RE.fullmatch(text)
            if republish_match:
                await self._handle_republish(
                    message.chat_id, (republish_match.group(1) or "").strip()
                )
                self._store.complete_event(message.event_id, "completed")
                return

            log_match = LOG_COMMAND_RE.fullmatch(text)
            if log_match:
                await self._handle_log_command(
                    message.chat_id, message.user_open_id, log_match.group(1),
                )
                self._store.complete_event(message.event_id, "completed")
                return

            if TEST_FEISHU_COMMAND_RE.fullmatch(text):
                await self._handle_test_feishu(message.chat_id)
                self._store.complete_event(message.event_id, "completed")
                return

            if TEST_PHASE_F_COMMAND_RE.fullmatch(text):
                await self._handle_test_phase_f(message.chat_id, message.user_open_id)
                self._store.complete_event(message.event_id, "completed")
                return

            if await self._hitl.handle_remark_message(
                chat_id=message.chat_id,
                thread_id=message.thread_id,
                user_open_id=message.user_open_id,
                text=text,
            ):
                self._store.complete_event(message.event_id, "completed")
                return

            if await self._resolve_hc_by_text(message, text):
                self._store.complete_event(message.event_id, "completed")
                return

            # 待裁决任务时只回复了选项字母(如「A」)：提示正确命令，不自动执行裁决。
            if re.fullmatch(r"[A-Za-z]", text):
                pending = self._pending_decision_job(message)
                if pending is not None:
                    await self._reply(
                        message.chat_id,
                        f"检测到待裁决任务 job={pending.job_id}（Phase {pending.current_phase}）。"
                        f"如选择 {text.upper()}，请发送 `/continue {text.upper()}` 确认。",
                    )
                    self._store.complete_event(message.event_id, "completed")
                    return

            mode = parse_trigger(text)
            if mode is None:
                usage = START_USAGE
                if is_start_command(text):
                    usage = "[/start] 无法识别的模式。" + START_USAGE
                await self._reply(message.chat_id, usage)
                self._store.complete_event(message.event_id, "completed")
                return

            try:
                user_vault_id = ""
                if not getattr(self._config, "skip_miaoda_oauth", False):
                    user_vault_id = await self._ensure_user_authorized(
                        message.chat_id, message.user_open_id
                    )
                await self._wait_bot_vault_ready()
                job = await self._runner.start_job(
                    chat_id=message.chat_id,
                    thread_id=message.thread_id,
                    user_open_id=message.user_open_id,
                    mode=mode,
                    user_message=text,
                    user_vault_id=user_vault_id,
                )
                # job 飞书子文件夹在首个 HC 发卡前创建（Topic6Hitl.send_hc_card），
                # 此时 project_dir 已解析，文件夹名才不会是 unknown_job_xxx。
                if self._artifact_sync is not None:
                    self._artifact_sync.start(job, self._loop)
            except (Topic6RunnerError, UserAuthorizationRequired) as error:
                await self._reply(message.chat_id, str(error))
            self._store.complete_event(message.event_id, "completed")
        except Exception as error:  # noqa: BLE001
            self._store.complete_event(message.event_id, "failed")
            # P0-1: 结构化错误信息，替代原来的纯文本截断。
            reason = str(error)[:300]
            phase_hint = ""
            session_hint = ""
            if hasattr(self, "_pipeline_store") and self._pipeline_store:
                active = self._pipeline_store.get_active_job_by_user(
                    message.user_open_id
                )
                if active:
                    phase_hint = f"（job={active.job_id}, phase={active.current_phase}）"
                    session_hint = f"\nsession_id: {active.ma_session_id}（可用 /log {active.ma_session_id} 查看日志）"
            await self._reply(
                message.chat_id,
                f"❌ 执行异常{phase_hint}：{reason}{session_hint}\n"
                f"建议：发送 /continue 尝试恢复，或 /new 取消当前任务重新开始。",
            )

    async def _resolve_hc_by_text(self, message: IncomingMessage, text: str) -> bool:
        """待审 HC 时 @bot 发「通过 / 打回 原因 / 补充 内容」，等价于点卡片按钮。

        定位：话题根是 HC 卡片 → 按卡片反查；否则取发言人自己在本群的待审任务的未处理 HC。
        多人并行时不能再取"全局最新活跃任务"——那会把 A 的「通过」打到 B 的任务上。
        归属校验（发起人/管理员）由 handle_card_action 统一做。
        构造与卡片回调同形的 dict 交给 handle_card_action，落库/patch 卡片/resume/通知全复用。
        """
        parsed = parse_text_hc_decision(text)
        store = self._pipeline_store
        if parsed is None or store is None:
            return False
        hc_event = store.get_pending_hc_by_card(message.root_id) if message.root_id else None
        if hc_event is None:
            job = store.get_active_job_by_user(message.user_open_id)
            if job is None or job.chat_id != message.chat_id or job.status != STATUS_WAIT_HC:
                return False
            hc_event = store.latest_hc_for_job(job.job_id, job.current_phase)
            if hc_event is None or hc_event.resolved_at is not None:
                return False
        decision, note = parsed
        log.info("topic6 text hc decision job=%s hc=%s event=%s decision=%s",
                 hc_event.job_id, hc_event.hc_kind, hc_event.id, decision)
        await self._hitl.handle_card_action({
            "chat_id": message.chat_id,
            "operator": {"open_id": message.user_open_id},
            "action": {
                "value": {"decision": decision, "event_id": hc_event.id,
                          "job_id": hc_event.job_id, "hc": hc_event.hc_kind},
                "form_value": {"note": note} if note else {},
            },
        })
        return True

    def _pending_decision_job(self, message: IncomingMessage):
        """本会话中由 [need_decision] 停下、等待 /continue <选项> 的任务；没有返回 None。"""
        store = self._pipeline_store
        if store is None:
            return None
        card_id = getattr(message, "reply_to_message_id", "") or ""
        job = store.get_resumable_job_by_progress_card(message.chat_id, card_id) if card_id else None
        if job is None:
            job = store.get_resumable_job_by_session_key(
                message.chat_id, message.thread_id, message.user_open_id
            )
        if job is None or job.status != STATUS_FAILED:
            return None
        if NEED_DECISION_REASON_MARK not in (job.last_error or ""):
            return None
        return job

    async def _handle_test_phase_f(self, chat_id: str, user_open_id: str) -> None:
        """模拟沙箱环境测试 Phase F 飞书发布脚本。

        在 Gateway 进程中用 subprocess 执行 publish_report_to_feishu.py，
        设置和方舟沙箱一致的环境变量。测试 lark-cli fallback → feishu_api_fallback 链路。
        """
        import subprocess
        import tempfile
        await self._reply(chat_id, "[/test_phase_f] 正在构造 mock 数据并执行 publish_report_to_feishu.py...")

        results: list[str] = []
        tmp_dir = None
        try:
            # 构造 mock 报告
            tmp_dir = tempfile.mkdtemp(prefix="test_phase_f_")
            report_dir = os.path.join(tmp_dir, "07_报告")
            os.makedirs(report_dir)
            report_path = os.path.join(report_dir, "test_report.md")
            with open(report_path, "w") as f:
                f.write("# 社媒热点周刊 · Phase F 测试\n\n"
                        "> 这是 Phase F 飞书发布功能的冒烟测试\n\n"
                        "## 测试内容\n"
                        "- 文件夹创建\n"
                        "- 报告上传\n"
                        "- 权限设置\n")

            # 模拟沙箱环境变量：与 environment.json + bot Vault 注入保持一致
            env = os.environ.copy()
            for key in [k for k in env if k.startswith("LARKSUITE_CLI_")]:
                env.pop(key)
            env["LARK_APP_ID"] = self._runner._feishu._app_id  # noqa: SLF001
            env["LARK_APP_SECRET"] = self._runner._feishu._app_secret  # noqa: SLF001
            env["FEISHU_USER_OPEN_ID"] = user_open_id
            env["LARKSUITE_CLI_APP_ID"] = env["LARK_APP_ID"]
            env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
            token = await fetch_feishu_tenant_access_token(
                env["LARK_APP_ID"], env["LARK_APP_SECRET"]
            )
            env["LARKSUITE_CLI_TENANT_ACCESS_TOKEN"] = token.value

            # 脚本路径
            script_dir = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "ma-resources", "skills", "topic6-insight", "scripts",
            )
            script_path = os.path.join(script_dir, "publish_report_to_feishu.py")

            # 执行
            proc = subprocess.run(
                [
                    sys.executable, script_path,
                    "--project-dir", tmp_dir,
                    "--report-file", "07_报告/test_report.md",
                    "--folder-name", "test_phase_f_probe",
                    "--doc-name", "test_report_probe",
                ],
                capture_output=True, text=True, timeout=120,
                env=env,
                cwd=script_dir,
            )

            results.append(f"exit_code: {proc.returncode}")
            if proc.stdout.strip():
                results.append(f"stdout:\n{proc.stdout.strip()[:1500]}")
            if proc.stderr.strip():
                results.append(f"stderr:\n{proc.stderr.strip()[:500]}")

            if proc.returncode == 0:
                results.insert(0, "✅ Phase F 发布脚本执行成功")
            else:
                results.insert(0, "❌ Phase F 发布脚本执行失败")

        except Exception as err:
            results.append(f"❌ 异常: {err}")
        finally:
            if tmp_dir:
                import shutil
                shutil.rmtree(tmp_dir, ignore_errors=True)

        await self._reply(chat_id, f"[/test_phase_f] 结果\n\n" + "\n".join(results))

    async def _handle_test_feishu(self, chat_id: str) -> None:
        """飞书 Drive API 全链路冒烟测试。

        在飞书群中发 /test_feishu 触发，不需要跑 pipeline。
        测试：凭证 → 创建文件夹 → 创建在线表格 → 写入 → 上传报告 → 清理。
        """
        import tempfile
        import openpyxl
        import requests as _requests

        results: list[str] = []
        folder_token = ""
        sheet_token = ""
        file_token = ""

        try:
            # 1. tenant_access_token
            token = self._runner._feishu._get_tenant_access_token()  # noqa: SLF001
            results.append(f"✅ 1/6 tenant_access_token OK (len={len(token)})")

            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            }
            root_folder = self._config.docs_folder_token
            if not root_folder:
                results.append("❌ 2/6 TOPIC6_DOCS_FOLDER_TOKEN 未配置")
                await self._reply(chat_id, "\n".join(results))
                return

            # 2. 创建文件夹
            resp = _requests.post(
                "https://open.feishu.cn/open-apis/drive/v1/files/create_folder",
                headers=headers,
                json={"name": "_test_feishu_probe", "folder_token": root_folder},
                timeout=30,
            )
            data = resp.json()
            folder_token = (data.get("data") or {}).get("token") or (data.get("data") or {}).get("folder_token", "")
            if data.get("code") == 0 and folder_token:
                results.append(f"✅ 2/6 create_folder OK token={folder_token}")
            else:
                results.append(f"❌ 2/6 create_folder 失败: code={data.get('code')} msg={data.get('msg','')[:100]}")
                await self._reply(chat_id, "\n".join(results))
                return

            # 3. 创建在线表格
            resp = _requests.post(
                "https://open.feishu.cn/open-apis/sheets/v3/spreadsheets",
                headers=headers,
                json={"title": "test_wide_table", "folder_token": folder_token},
                timeout=30,
            )
            data = resp.json()
            sheet_token = (data.get("data") or {}).get("spreadsheet", {}).get("spreadsheet_token", "")
            if data.get("code") == 0 and sheet_token:
                results.append(f"✅ 3/6 在线表格 OK → https://bluefocus.feishu.cn/sheets/{sheet_token}")
            else:
                results.append(f"❌ 3/6 创建在线表格失败: code={data.get('code')} msg={data.get('msg','')[:100]}")
                await self._reply(chat_id, "\n".join(results))
                return

            # 4. 写入数据
            resp = _requests.get(
                f"https://open.feishu.cn/open-apis/sheets/v3/spreadsheets/{sheet_token}/sheets/query",
                headers=headers, timeout=10,
            )
            sheet_id = (resp.json().get("data") or {}).get("sheets", [{}])[0].get("sheet_id", "Sheet1")
            test_data = [["row_id", "platform", "title", "score"], [1, "微博", "测试热搜", 95], [2, "抖音", "测试话题", 88]]
            resp = _requests.put(
                f"https://open.feishu.cn/open-apis/sheets/v2/spreadsheets/{sheet_token}/values",
                headers=headers,
                json={"valueRange": {"range": f"{sheet_id}!A1:D3", "values": test_data}},
                timeout=30,
            )
            if resp.json().get("code") == 0:
                results.append("✅ 4/6 写入数据 OK (3行4列)")
            else:
                results.append(f"⚠️ 4/6 写入数据失败: {resp.json().get('msg','')[:100]}")

            # 5. 上传报告文件
            report_content = b"# Test Report\n> This is a test report for Phase F probe.\n"
            resp = _requests.post(
                "https://open.feishu.cn/open-apis/drive/v1/files/upload_all",
                headers={"Authorization": f"Bearer {token}"},
                data={
                    "file_name": "test_report.md",
                    "parent_type": "explorer",
                    "parent_node": folder_token,
                    "size": str(len(report_content)),
                },
                files={"file": ("test_report.md", report_content, "text/markdown")},
                timeout=60,
            )
            data = resp.json()
            file_token = (data.get("data") or {}).get("file_token", "")
            if data.get("code") == 0 and file_token:
                results.append(f"✅ 5/6 上传报告 OK → https://bluefocus.feishu.cn/file/{file_token}")
            else:
                results.append(f"❌ 5/6 上传报告失败: code={data.get('code')} msg={data.get('msg','')[:100]}")

            # 6. 清理
            auth_headers = {"Authorization": f"Bearer {token}"}
            if sheet_token:
                _requests.delete(f"https://open.feishu.cn/open-apis/drive/v1/files/{sheet_token}?type=sheet", headers=auth_headers, timeout=10)
            if file_token:
                _requests.delete(f"https://open.feishu.cn/open-apis/drive/v1/files/{file_token}?type=file", headers=auth_headers, timeout=10)
            if folder_token:
                _requests.delete(f"https://open.feishu.cn/open-apis/drive/v1/files/{folder_token}?type=folder", headers=auth_headers, timeout=10)
            results.append("✅ 6/6 清理完成")

        except Exception as err:
            results.append(f"❌ 异常: {err}")

        await self._reply(chat_id, f"[/test_feishu] 飞书 Drive API 测试\n\n" + "\n".join(results))

    async def _handle_republish(self, chat_id: str, ref: str) -> None:
        """/republish [job_id|session_id]:在原 Session 里只重跑 Phase G+H。

        用于 HC3 通过后才在飞书文档里补/换营销观察配图：重新读取文档配图、生成网页并更新
        同一个妙搭应用。默认取本会话最近一个已过 HC3 的任务；已完成(done)的旧任务也支持。
        """
        try:
            job = self._runner.find_republishable_job(chat_id, ref)
            job = await self._runner.republish_job(job)
        except Topic6RunnerError as error:
            await self._reply(chat_id, f"[/republish] {error}")
            return
        if self._artifact_sync is not None:
            self._artifact_sync.start(job, self._loop)
        await self._reply(
            chat_id,
            f"[/republish] 已开始重新发布网页 job_id={job.job_id}:从飞书文档重新读取正文与配图 → "
            "生成网页 → 更新同一个妙搭应用。进度见新的进度卡片。",
        )

    async def _handle_log_command(
        self, chat_id: str, user_open_id: str, session_id_arg: str | None,
    ) -> None:
        """/log [session_id]: 获取 MA Session 执行日志。

        不带参数时使用当前活跃任务或最近一个任务的 session_id。
        """
        if not self._pipeline_store:
            await self._reply(chat_id, "[/log] Pipeline store 未初始化。")
            return

        # 解析 session_id
        session_id = (session_id_arg or "").strip()
        source_job = None
        if not session_id:
            # 无参数：从当前活跃任务或最近任务取
            source_job = self._pipeline_store.get_active_job_by_user(user_open_id)
            if source_job is None:
                recent = [
                    job
                    for job in self._pipeline_store.list_jobs_for_chat(chat_id, limit=20)
                    if job.user_open_id == user_open_id
                ]
                source_job = recent[0] if recent else None
            if source_job is None:
                await self._reply(chat_id, "[/log] 没有找到任何任务记录。请指定 session_id：`/log <session_id>`")
                return
            session_id = source_job.ma_session_id
        else:
            # 有参数：先检查是否是 job_id
            source_job = self._pipeline_store.get_job(session_id)
            if source_job:
                session_id = source_job.ma_session_id
            else:
                source_job = self._pipeline_store.get_job_by_ma_session(session_id)

        job_hint = f"job={source_job.job_id} " if source_job else ""
        await self._reply(chat_id, f"[/log] 正在获取 {job_hint}session={session_id} 的执行日志…")

        try:
            from arkagent.ark import ArkClient
            ark: ArkClient = self._runner._ark  # noqa: SLF001
            events = await ark.list_session_events(session_id)
        except Exception as err:
            await self._reply(chat_id, f"[/log] 获取日志失败：{err!s}"[:500])
            return

        if not events:
            await self._reply(chat_id, f"[/log] session={session_id} 无事件记录。")
            return

        # 格式化事件为可读文本
        # 方舟事件结构：event["type"] + event["content"] (list of {type, text}) + event["name"] (tool_use)
        from arkagent.ark import event_text as _event_text

        lines: list[str] = [f"📋 Session 日志 ({len(events)} 条事件)"]
        lines.append(f"session_id: {session_id}")
        if source_job:
            lines.append(f"job_id: {source_job.job_id} · mode: {source_job.mode} · phase: {source_job.current_phase}")
        lines.append("---")
        shown = 0
        MAX_LOG_ITEMS = 80  # 飞书消息字数有限，控制条目数
        for event in events:
            if shown >= MAX_LOG_ITEMS:
                lines.append(f"\n…（已展示 {shown} 条，共 {len(events)} 条事件，后续省略）")
                break
            etype = event.get("type", "")
            # agent.message → 用 event_text 提取（与 SSE 消费一致）
            if etype == "agent.message":
                text = _event_text(event)
                if not text:
                    continue  # 跳过空消息
                preview = (text[:150] + "…") if len(text) > 150 else text
                lines.append(f"🤖 {preview}")
                shown += 1
            elif etype == "agent.tool_use":
                # event["name"] 是工具名，event["input"]["description"] 是简述
                name = event.get("name") or "unknown_tool"
                tool_input = event.get("input") if isinstance(event.get("input"), dict) else {}
                desc = str(tool_input.get("description") or "").strip()
                if desc:
                    lines.append(f"🔧 {name}: {desc[:100]}")
                else:
                    lines.append(f"🔧 {name}")
                shown += 1
            elif etype == "agent.tool_result":
                # 只展示出错的 tool_result
                if event.get("is_error") is True:
                    text = _event_text(event)
                    preview = (text[:100] + "…") if len(text) > 100 else (text or "(无详情)")
                    lines.append(f"❌ 工具出错: {preview}")
                    shown += 1
            elif etype == "user.message":
                text = _event_text(event)
                if not text:
                    continue
                preview = (text[:100] + "…") if len(text) > 100 else text
                lines.append(f"👤 {preview}")
                shown += 1
            elif etype in ("session.status_idle", "session.status_failed",
                           "session.status_terminated", "session.error",
                           "user.interrupt"):
                error_info = event.get("error")
                if isinstance(error_info, dict):
                    error_msg = error_info.get("message") or error_info.get("type") or ""
                elif isinstance(error_info, str):
                    error_msg = error_info
                else:
                    error_msg = ""
                if error_msg:
                    lines.append(f"⚠️ {etype}: {str(error_msg)[:150]}")
                else:
                    lines.append(f"📌 {etype}")
                shown += 1

        # 飞书消息有字数限制，超过则截断
        full_text = "\n".join(lines)
        if len(full_text) > 4000:
            full_text = full_text[:3900] + f"\n\n…（共 {len(events)} 条事件，已截断）"
        await self._reply(chat_id, full_text)

    async def _ensure_user_authorized(
        self, chat_id: str, user_open_id: str
    ) -> str:
        """获取用户 vault_id；若未授权则在聊天中发授权链接并等待扫码。

        防护措施：
        - 并发去重：同一 open_id 同时只有一个 Device Flow，后续请求复用
        - 超时控制：IN_CHAT_AUTH_TIMEOUT_S 后自动取消，不阻塞 _process
        - 授权完成后直接从 authorize 返回值构建 vault_id，避免冗余远程调用
        """
        # 每次触发都真实刷新一次（对齐原项目）：refresh_token 失效当场发起扫码，
        # 不让失效授权拖到 Phase H 才暴露。
        try:
            return await self._user_authorization.vault_id(
                user_open_id, force_refresh=True
            )
        except UserAuthorizationRequired:
            pass
        except OAuthTransientError as error:
            # 网络/SSL/5xx：授权链本身没失效，扫码也完成不了，不发起 Device Flow
            log.warning("topic6 user token refresh transient failure user=%s: %s", user_open_id, error)
            raise UserAuthorizationRequired(
                "飞书网络暂时异常，未能刷新妙搭授权（授权本身仍有效，无需重新扫码），请稍后重发刚才的命令。"
            ) from error

        # ---- 并发去重：复用已有的授权任务 ----
        existing = self._pending_authorizations.get(user_open_id)
        if existing is not None and not existing.done():
            await self._reply(
                chat_id,
                "正在等待你完成飞书授权，请点击之前发送的链接完成扫码。",
            )
            try:
                return await asyncio.shield(existing)
            except (asyncio.CancelledError, Exception) as error:
                raise UserAuthorizationRequired(
                    f"飞书授权失败：{error!s}。请重新发送刚才的命令再试。"
                ) from error

        # ---- 发起新的 in-chat Device Flow ----
        task = asyncio.ensure_future(
            self._do_in_chat_authorize(chat_id, user_open_id)
        )
        self._pending_authorizations[user_open_id] = task
        try:
            return await asyncio.wait_for(task, timeout=IN_CHAT_AUTH_TIMEOUT_S)
        except asyncio.TimeoutError:
            task.cancel()
            raise UserAuthorizationRequired(
                "授权链接已超时（5 分钟），请重新发送刚才的命令获取新的授权链接。"
            )
        except Exception as error:
            raise UserAuthorizationRequired(
                f"飞书授权失败：{error!s}。请重新发送刚才的命令再试。"
            ) from error
        finally:
            if self._pending_authorizations.get(user_open_id) is task:
                del self._pending_authorizations[user_open_id]

    async def _do_in_chat_authorize(
        self, chat_id: str, user_open_id: str
    ) -> str:
        """实际执行 Device Flow：发链接 → poll → 返回 vault_id。"""
        await self._reply(
            chat_id,
            "首次使用需要完成飞书账号授权，正在生成授权链接…",
        )
        open_id = await self._user_authorization.authorize(
            expected_open_id=user_open_id,
            on_device_ready=lambda device: self._reply(
                chat_id,
                f"请点击以下链接完成飞书授权（5 分钟内有效）：\n{device.verification_url}",
            ),
        )
        log.info("topic6 in-chat authorization completed user=%s", open_id)
        await self._reply(chat_id, "✅ 授权成功，正在继续执行任务…")
        # authorize 成功后 store 已写入，直接取 vault_id
        return await self._user_authorization.vault_id(open_id)

    # ---- 常驻 token 刷新 ----------------------------------------------------

    def start_token_refresher(self) -> None:
        """启动唯一的常驻刷新协程（幂等）。"""
        if self._token_refresher is not None and not self._token_refresher.done():
            return
        loop = self._loop or asyncio.get_running_loop()
        self._token_refresher = loop.create_task(self._token_refresher_loop())

    async def _token_refresher_loop(self) -> None:
        """每分钟检查一次：bot tenant token + 全部已授权用户 token。

        用户 refresh_token 一次性且约 7 天有效，周报每周才跑一次，必须常驻刷新才能续链；
        单项失败只记日志，协程本身不退出。
        """
        while True:
            try:
                await self.refresh_tokens_once()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - 兜底，协程不能死
                log.exception("topic6 token refresher tick failed: %s", error)
            await asyncio.sleep(TOKEN_REFRESH_INTERVAL_S)

    async def refresh_tokens_once(self) -> None:
        try:
            await self.ensure_bot_token_fresh()
        except Exception as error:  # noqa: BLE001
            log.error("topic6 bot tenant token refresh failed: %s", error)
        if self._pipeline_store is None or getattr(self._config, "skip_miaoda_oauth", False):
            return
        list_users = getattr(self._pipeline_store, "list_user_oauth", None)
        for user in (list_users() if callable(list_users) else []):
            if not user.get("refresh_token", "x"):
                # 已标记需重新授权：不再重试，等用户下次触发时聊天内扫码
                continue
            try:
                await self._user_authorization.refresh_in_background(user["open_id"])
            except Exception as error:  # noqa: BLE001 - 单个用户失败不影响其他人
                log.warning(
                    "topic6 user token refresh failed user=%s: %s", user["open_id"], error
                )

    async def ensure_bot_token_fresh(self, force: bool = False) -> None:
        """Bot tenant token 写入专用 Vault；首次调用按名字幂等置备并挂到 Runner。"""
        if self._ark is None:
            return
        now = time.time()
        if (
            not force
            and self._bot_vault_ready.is_set()
            and self._bot_token_expires_at - now > BOT_TOKEN_REFRESH_MARGIN_S
        ):
            return
        token = await fetch_feishu_tenant_access_token(
            self._config.feishu_app_id, self._config.feishu_app_secret
        )
        if self._bot_vault_ready.is_set():
            await update_lark_cli_vault_token(self._ark, self._bot_vault_id, token.value)
        else:
            if self._bot_vault_id:
                # 显式配置了 TOPIC6_LARK_BOT_VAULT_ID：原地更新（ID 已在 build_gateway 挂到 Runner）
                await update_lark_cli_vault_token(self._ark, self._bot_vault_id, token.value)
            else:
                self._bot_vault_id = await ensure_lark_cli_vault(
                    self._ark, self._config.feishu_app_id, token.value,
                    name_hint=BOT_VAULT_NAME_HINT,
                )
            self._runner.add_vault_id(self._bot_vault_id)
            self._bot_vault_ready.set()
            log.info("topic6 bot lark-cli vault ready vault=%s", self._bot_vault_id)
        self._bot_token_expires_at = now + token.expires_in
        log.info("topic6 bot tenant token refreshed expires_in=%ss", token.expires_in)

    async def _wait_bot_vault_ready(self) -> None:
        """新 Session 必须挂上 bot Vault（Session 创建后不能追加 Vault）。"""
        if self._ark is None or self._bot_vault_ready.is_set():
            return
        self.start_token_refresher()
        try:
            await asyncio.wait_for(
                self._bot_vault_ready.wait(), timeout=BOT_VAULT_READY_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            log.warning(
                "topic6 bot vault not ready after %ss; Session 将不含 bot token，"
                "Phase F 会走 feishu_api_fallback",
                BOT_VAULT_READY_TIMEOUT_S,
            )


def _should_handle_message(message: IncomingMessage) -> bool:
    if not message.text.strip():
        return False
    return message.chat_type == "p2p" or message.mentioned_bot


_COORDINATOR_AGENT_JSON = Path(__file__).resolve().parent / "ma-resources" / "agents" / "coordinator.json"


def _byok_model_headers(config: Topic6Config, agent_json: Path = _COORDINATOR_AGENT_JSON):
    """BYOK 模型鉴权 Header 只在 coordinator 走 BYOK（model.provider 非空）时附加。

    当前 3 个 Agent 统一走 bmc-llm-relay（blueai 模型网关），必须附加 Header，
    缺 BYOK_MODEL_AUTH_HEADER_* 时启动即失败（否则每次模型请求都会被 relay 401）。
    方舟原生模型收到 X-User-Model-Header-* 会直接 400 InvalidModelHeader，所以切回原生
    只改 agents/*.json 即可，config.env 里的 BYOK_* 可以保留不动。
    """
    try:
        model = json.loads(agent_json.read_text(encoding="utf-8")).get("model") or {}
    except (OSError, ValueError) as error:
        log.warning("topic6 cannot read %s (%s); keep BYOK header", agent_json, error)
        model = {"provider": "unknown"}
    if not model.get("provider"):
        log.info("topic6 coordinator uses Ark native model %s; BYOK header disabled", model.get("id"))
        return None
    if not (config.model_auth_header_name and config.model_auth_header_value):
        raise RuntimeError(
            f"coordinator 模型走 {model.get('provider')}，但未配置 BYOK_MODEL_AUTH_HEADER_NAME / "
            "BYOK_MODEL_AUTH_HEADER_VALUE（bmc-llm-relay 的鉴权 Header），Agent 请求会被拒绝"
        )
    return {f"X-User-Model-Header-{config.model_auth_header_name}": config.model_auth_header_value}


def _build_miaoda_fallback(config, pipeline_store, user_authorization, artifact_sync, loop):
    """Phase H 不可抗力兜底：用 artifact_sync 已同步的本轮网页 + 发起人身份，在 Gateway 侧发布。

    未配置 TOPIC6_MIAODA_CLI_BIN 时返回 None（不启用，行为与原来一致）。
    """
    cli_bin = getattr(config, "miaoda_cli_bin", "")
    if not cli_bin:
        return None
    publisher = MiaodaPublisher(
        cli_bin=cli_bin,
        app_id=config.feishu_app_id,
        node_bin_dir=getattr(config, "miaoda_node_bin_dir", ""),
    )
    sync_root = Path(config.artifact_sync_dir)

    async def fallback(job: PipelineJob, min_published_at: str, round_sha256s=frozenset()):
        if job.ma_session_id:
            try:  # 补一次同步，拿到 Phase G 刚发布的网页
                await artifact_sync.sync_once(job.job_id, job.ma_session_id)
            except Exception as error:  # noqa: BLE001 - 同步失败时用已落盘的产物，由 sha256 把关
                log.warning("topic6 miaoda fallback pre-sync failed job=%s: %s", job.job_id, error)
        artifact = locate_web_artifact(sync_root / job.job_id, min_published_at, round_sha256s)
        access_token = await user_authorization.refresh_and_get_access_token(job.user_open_id)
        known = [j.online_url for j in pipeline_store.list_jobs(limit=200)
                 if j.online_url and j.user_open_id == job.user_open_id
                 and j.project_dir == job.project_dir]
        if job.online_url:
            known.insert(0, job.online_url)
        return await loop.run_in_executor(
            None, lambda: publisher.publish(artifact, access_token, known_online_urls=known)
        )

    return fallback


def build_gateway(config: Topic6Config, ark, sender, loop: asyncio.AbstractEventLoop):
    """Case 入口:装配 PipelineStore + Runner + HITL,返回 Topic6Gateway。"""
    from arkagent.paths import get_case_paths

    case_paths = get_case_paths("topic6")
    store = GatewayStore(case_paths.database_path)

    pipeline_db = config.pipeline_db_path or None
    pipeline_store = PipelineStore(pipeline_db)
    user_authorization = Topic6UserAuthorization(
        pipeline_store,
        ark,
        FeishuOAuth(config.feishu_app_id, config.feishu_app_secret),
    )
    # 统一通知器（@ 发起人通知 HC 审核/完成/失败/中断）——只依赖 sender，可以在 runner 前创建
    notifier = JobNotifier(sender)
    runner = Topic6Runner(
        ark,
        sender,
        pipeline_store,
        RunnerConfig(
            coordinator_agent_id=config.coordinator_agent_id,
            environment_id=config.environment_id,
            memory_store_id=config.memory_store_id,
            vault_ids=tuple(
                v for v in (config.lark_bot_vault_id, config.vault_id) if v
            ),
            share_emails=config.share_emails,
            max_concurrent_jobs=config.max_concurrent_jobs,
        ),
        loop=loop,
        extra_headers=_byok_model_headers(config),
        notifier=notifier,
    )
    # [P0-2] 飞书文档发布器
    publisher = FeishuDocPublisher(sender, config.docs_folder_token, config.share_emails)
    artifact_sync = Topic6ArtifactSync(
        ark,
        Path(config.artifact_sync_dir),
        pipeline_store.get_job,
        poll_interval_sec=config.artifact_poll_interval_sec,
    )
    # 过程关键文件 → 飞书 job 文件夹/过程数据（HC 发卡前 + 任务终态）
    process_files = ProcessFileDelivery(sender, publisher, pipeline_store, Path(config.artifact_sync_dir))
    # 注入 notifier 到 hitl（runner 已通过构造函数注入）
    hitl = Topic6Hitl(Topic6HitlDeps(
        store=pipeline_store,
        runner=runner,
        publisher=publisher,
        artifact_sync=artifact_sync,
        sync_root=Path(config.artifact_sync_dir),
        notifier=notifier,
        process_files=process_files,
        auto_pass_hc=config.auto_pass_hc,
        admin_open_ids=config.admin_open_ids,
    ))
    runner.bind_card_sender(hitl)
    runner.bind_process_files(process_files, artifact_sync)
    runner.bind_miaoda_fallback(_build_miaoda_fallback(
        config, pipeline_store, user_authorization, artifact_sync, loop,
    ))

    async def reply(chat_id: str, text: str) -> None:
        await loop.run_in_executor(None, sender.send_to_chat, chat_id, text)

    return Topic6Gateway(
        config,
        store,
        runner,
        hitl,
        user_authorization,
        reply,
        loop,
        pipeline_store=pipeline_store,
        artifact_sync=artifact_sync,
        publisher=publisher,
    )

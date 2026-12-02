"""topic6 /new 指令行为回归。

覆盖 Topic6Runner.cancel_active_jobs(按发起人维度)三种情况:
1. 无活跃 job → 返回空列表,不误改任何行;
2. 有活跃 job(running + 已挂 SSE task)→ task.cancel 被调、job 落到 failed、返回 [job];
3. cancel 后该用户名下无活跃任务,允许下一次 start_job。

单活跃口径 = 每个发起人最多一个活跃任务 + 全局并发上限(默认 3);人与人之间互不阻塞。

不测 Feishu 发卡/发消息(_render_and_patch 被 stub 空掉),不启真实 event loop 之外的任务。
"""
from __future__ import annotations

import asyncio
import json
import importlib.util
import sys
from pathlib import Path

import pytest

CASE_DIR = Path(__file__).resolve().parents[1] / "cases" / "topic6"


def _load(module_name: str, file_name: str):
    """把 case 目录塞进 sys.path 后 spec_from_file_location 加载 case 模块。

    与 arkagent.case_registry.load_case 的加载方式一致,复现同一进程内导入语义。
    dataclass 需要模块在 sys.modules 中(会用 __module__ 反查),故 exec 前先注册。
    """
    if str(CASE_DIR) not in sys.path:
        sys.path.insert(0, str(CASE_DIR))
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, CASE_DIR / file_name)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


pipeline_store = _load("pipeline_store", "pipeline_store.py")
topic6_runner = _load("topic6_runner", "topic6_runner.py")

PipelineStore = pipeline_store.PipelineStore
STATUS_FAILED = pipeline_store.STATUS_FAILED
STATUS_STOPPED = pipeline_store.STATUS_STOPPED
Topic6Runner = topic6_runner.Topic6Runner
Topic6RunnerError = topic6_runner.Topic6RunnerError
RunnerConfig = topic6_runner.Topic6Config
extract_final_online_url = topic6_runner.extract_final_online_url


class _StubArk:
    session_status = "idle"

    async def get_session(self, session_id):
        return {"id": session_id, "status": self.session_status}


class _StubSender:
    pass


def _make_runner(tmp_path: Path, loop: asyncio.AbstractEventLoop) -> tuple[Topic6Runner, PipelineStore]:
    store = PipelineStore(str(tmp_path / "topic6.db"))
    cfg = RunnerConfig(
        coordinator_agent_id="agent-x",
        environment_id="env-x",
        memory_store_id="mem-x",
        vault_ids=(),
    )
    runner = Topic6Runner(_StubArk(), _StubSender(), store, cfg, loop=loop)

    async def _noop(*_args, **_kwargs):
        return None

    runner._render_and_patch = _noop  # type: ignore[assignment]
    return runner, store


@pytest.fixture()
def loop():
    loop = asyncio.new_event_loop()
    try:
        yield loop
    finally:
        loop.close()


def test_cancel_when_no_active_job(loop, tmp_path):
    runner, _store = _make_runner(tmp_path, loop)
    result = loop.run_until_complete(runner.cancel_active_jobs(user_open_id="u1"))
    assert result == []


def test_cancel_active_job_cancels_task_and_marks_failed(loop, tmp_path):
    runner, store = _make_runner(tmp_path, loop)
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )

    async def _forever():
        await asyncio.sleep(3600)

    async def _run():
        task = loop.create_task(_forever())
        runner._active_streams[job.ma_session_id] = task
        cancelled = await runner.cancel_active_jobs(user_open_id="u1")
        # 让被 cancel 的 task 真正走完 CancelledError,避免 pytest 报 pending。
        try:
            await task
        except asyncio.CancelledError:
            pass
        return cancelled, task

    cancelled, task = loop.run_until_complete(_run())
    assert [j.job_id for j in cancelled] == [job.job_id]
    assert task.cancelled()
    # 落库状态 = failed,原因 = cancelled_by_user
    reloaded = store.get_job(job.job_id)
    assert reloaded.status == STATUS_FAILED
    assert reloaded.last_error == "cancelled_by_user"
    # active_streams 已清引用
    assert job.ma_session_id not in runner._active_streams


def test_cancel_frees_session_key_for_next_start(loop, tmp_path):
    runner, store = _make_runner(tmp_path, loop)
    store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )
    loop.run_until_complete(runner.cancel_active_jobs(user_open_id="u1"))
    assert store.get_active_job_by_session_key("c1", "", "u1") is None
    assert store.get_active_job_by_user("u1") is None


def test_new_cancels_same_user_jobs_across_threads_but_not_others(loop, tmp_path):
    """回归:任务卡片在自动话题里、用户在主聊天发 /new,旧实现按会话键查不到导致死锁。"""
    runner, store = _make_runner(tmp_path, loop)
    mine = store.create_job(
        chat_id="c1", thread_id="omt-topic", user_open_id="u1",
        ma_session_id="session-1", mode="full", project_dir="/workspace/x",
    )
    store.mark_wait_hc(mine.job_id, "HC2")
    other = store.create_job(
        chat_id="c1", thread_id="", user_open_id="u2",
        ma_session_id="session-2", mode="full", project_dir="/workspace/y",
    )
    cancelled = loop.run_until_complete(runner.cancel_active_jobs(user_open_id="u1"))
    assert [j.job_id for j in cancelled] == [mine.job_id]
    assert store.get_job(mine.job_id).status == STATUS_FAILED
    assert store.get_job(other.job_id).status == pipeline_store.STATUS_RUNNING


def _start(loop, runner, *, user, chat="another-chat", thread="thread-2"):
    return loop.run_until_complete(
        runner.start_job(
            chat_id=chat,
            thread_id=thread,
            user_open_id=user,
            mode="full",
            user_message="热点周报 full",
        )
    )


def test_same_user_second_task_is_refused_across_chats(loop, tmp_path):
    runner, store = _make_runner(tmp_path, loop)
    existing = store.create_job(
        chat_id="c1",
        thread_id="thread-1",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="demo",
        project_dir="/workspace/x",
    )
    store.update_phase(existing.job_id, "C2")

    with pytest.raises(
        Topic6RunnerError,
        match=(
            r"你已有一个热点周报任务运行中"
            rf"（mode=demo，phase=C2，job={existing.job_id}）。"
            r".*/new"
        ),
    ):
        _start(loop, runner, user="u1")


def test_other_user_is_not_blocked_by_someone_elses_task(loop, tmp_path):
    captured = {}

    class _Ark(_StubArk):
        async def create_session(self, _agent, _env, **kwargs):
            captured.update(kwargs)
            raise RuntimeError("reached-create-session")

    store = PipelineStore(str(tmp_path / "topic6.db"))
    runner = Topic6Runner(
        _Ark(), _StubSender(), store,
        RunnerConfig(coordinator_agent_id="a", environment_id="e"), loop=loop,
    )
    existing = store.create_job(
        chat_id="c1", thread_id="", user_open_id="u1",
        ma_session_id="session-1", mode="full", project_dir="/workspace/x",
    )
    store.mark_wait_hc(existing.job_id, "HC2")

    with pytest.raises(RuntimeError, match="reached-create-session"):
        _start(loop, runner, user="u2")
    assert captured["env_overrides"]["FEISHU_USER_OPEN_ID"] == "u2"


@pytest.mark.parametrize("limit, blocked", [(3, True), (4, False), (0, False)])
def test_global_concurrency_cap(loop, tmp_path, limit, blocked):
    class _Ark(_StubArk):
        async def create_session(self, *_a, **_k):
            raise RuntimeError("reached-create-session")

    store = PipelineStore(str(tmp_path / "topic6.db"))
    runner = Topic6Runner(
        _Ark(), _StubSender(), store,
        RunnerConfig(coordinator_agent_id="a", environment_id="e", max_concurrent_jobs=limit),
        loop=loop,
    )
    for index in range(3):
        store.create_job(
            chat_id=f"c{index}", thread_id="", user_open_id=f"u{index}",
            ma_session_id=f"session-{index}", mode="full", project_dir="/workspace/x",
        )
    if blocked:
        with pytest.raises(Topic6RunnerError, match=rf"当前并发已满（3/{limit}）"):
            _start(loop, runner, user="u9")
    else:
        with pytest.raises(RuntimeError, match="reached-create-session"):
            _start(loop, runner, user="u9")


def test_default_concurrency_cap_is_three():
    assert RunnerConfig(coordinator_agent_id="a", environment_id="e").max_concurrent_jobs == 3


def test_user_active_job_is_released_after_terminal_status(tmp_path):
    store = PipelineStore(str(tmp_path / "topic6.db"))
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )

    assert store.get_active_job_by_user("u1").job_id == job.job_id
    assert store.count_active_jobs() == 1
    store.mark_done(job.job_id)
    assert store.get_active_job_by_user("u1") is None
    assert store.count_active_jobs() == 0


def test_runner_persists_coordinator_reported_project_dir(loop, tmp_path):
    runner, store = _make_runner(tmp_path, loop)
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="",
    )
    project_dir = "/workspace/Projects/W40热点周报_20260928-20261004"

    assert runner._maybe_update_project_dir(  # noqa: SLF001
        job.job_id, f"[project_dir] {project_dir}"
    )
    assert store.get_job(job.job_id).project_dir == project_dir
    assert not runner._maybe_update_project_dir(  # noqa: SLF001
        job.job_id, "[project_dir] /workspace/Projects/nested/invalid"
    )
    assert store.get_job(job.job_id).project_dir == project_dir


def test_resuming_and_completing_job_clear_stale_terminal_error(tmp_path):
    store = PipelineStore(str(tmp_path / "topic6.db"))
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )
    store.mark_stopped(job.job_id, "invalid online_url")

    store.resume_running(job.job_id, "H")
    resumed = store.get_job(job.job_id)
    assert resumed.status == pipeline_store.STATUS_RUNNING
    assert resumed.finished_at is None
    assert resumed.last_error == ""

    store.mark_done(job.job_id, "https://example.feishuapp.cn/app/app_123/")
    completed = store.get_job(job.job_id)
    assert completed.status == pipeline_store.STATUS_DONE
    assert completed.last_error == ""


def test_start_job_serializes_simultaneous_triggers(loop, tmp_path):
    runner, _store = _make_runner(tmp_path, loop)
    active_calls = 0
    max_active_calls = 0

    async def fake_start_job_locked(**kwargs):
        nonlocal active_calls, max_active_calls
        active_calls += 1
        max_active_calls = max(max_active_calls, active_calls)
        await asyncio.sleep(0.01)
        active_calls -= 1
        return kwargs

    runner._start_job_locked = fake_start_job_locked  # type: ignore[method-assign]

    async def run_both():
        return await asyncio.gather(
            runner.start_job(
                chat_id="c1",
                thread_id="",
                user_open_id="u1",
                mode="demo",
                user_message="热点周报 demo",
            ),
            runner.start_job(
                chat_id="c1",
                thread_id="",
                user_open_id="u2",
                mode="demo",
                user_message="热点周报 demo",
            ),
        )

    loop.run_until_complete(run_both())
    assert max_active_calls == 1


def test_backend_user_interrupt_marks_job_recoverable(loop, tmp_path):
    """方舟控制台 interrupt 只是暂停本轮(Session 回到 idle)，任务应可 /continue，不是不可逆 stopped。"""
    runner, store = _make_runner(tmp_path, loop)
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )

    async def _events():
        yield {"type": "user.interrupt"}
        yield {
            "type": "session.status_idle",
            "stop_reason": {"type": "end_turn"},
        }

    loop.run_until_complete(runner._consume_events(job.job_id, _events()))

    reloaded = store.get_job(job.job_id)
    assert reloaded.status == STATUS_FAILED
    assert reloaded.failure_scope == "recoverable"
    assert "/continue" in reloaded.last_error


def test_idle_without_hc_or_final_url_is_not_marked_done(loop, tmp_path):
    runner, store = _make_runner(tmp_path, loop)
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="demo",
        project_dir="/workspace/x",
    )

    loop.run_until_complete(runner._handle_idle(job.job_id, []))

    reloaded = store.get_job(job.job_id)
    assert reloaded.status == STATUS_FAILED
    assert reloaded.failure_scope == "recoverable"
    assert "Phase A" in reloaded.last_error
    assert "中断" in reloaded.last_error


def test_idle_does_not_treat_feishu_doc_url_as_phase_h_result(loop, tmp_path):
    runner, store = _make_runner(tmp_path, loop)
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="demo",
        project_dir="/workspace/x",
    )
    message = """```json
{"phase_g_complete": true,
 "feishu_doc_url": "https://bytedance.larkoffice.com/docx/V0VBtoken",
 "phase_h_miaoda": "blocked"}
```"""

    loop.run_until_complete(runner._handle_idle(job.job_id, [message]))

    reloaded = store.get_job(job.job_id)
    assert reloaded.status == STATUS_FAILED
    assert reloaded.failure_scope == "recoverable"
    assert reloaded.online_url == ""


def test_idle_marks_done_only_for_structured_miaoda_online_url(loop, tmp_path):
    runner, store = _make_runner(tmp_path, loop)
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="demo",
        project_dir="/workspace/x",
    )
    message = """```json
{"phase": "H", "release_status": "finished",
 "online_url": "https://topic6-demo.aiforce.cloud/report"}
```"""

    loop.run_until_complete(runner._handle_idle(job.job_id, [message]))

    reloaded = store.get_job(job.job_id)
    assert reloaded.status == pipeline_store.STATUS_DONE
    assert reloaded.online_url == "https://topic6-demo.aiforce.cloud/report"


def test_idle_accepts_current_feishuapp_runtime_url(loop, tmp_path):
    runner, store = _make_runner(tmp_path, loop)
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )
    message = """{"phase":"H","release_status":"finished",
"online_url":"https://bytedance.feishuapp.cn/app/app_17f4v8qapgx/"}"""

    loop.run_until_complete(runner._handle_idle(job.job_id, [message]))

    reloaded = store.get_job(job.job_id)
    assert reloaded.status == pipeline_store.STATUS_DONE
    assert reloaded.online_url == (
        "https://bytedance.feishuapp.cn/app/app_17f4v8qapgx/"
    )


def test_final_online_url_rejects_malformed_doc_url():
    text = (
        '{"feishu_doc_url": '
        '"https://bytedance.larkoffice.com/docx/V0VBtoken\\",", '
        '"phase_h_miaoda": "blocked"}'
    )
    assert extract_final_online_url(text) == ""


def test_final_online_url_accepts_any_miaoda_url_format():
    """不做域名白名单：妙搭各应用类型返回的链接都应放行。"""
    for url in (
        "https://bluefocus.feishu.cn/page/AsbomkwecdDshSaehW5cNisVn7c",
        "https://bytedance.larkoffice.com/page/token",
        "https://bytedance.feishuapp.cn/app/app_17f4v8qapgx/",
        "https://topic6-demo.aiforce.cloud/report",
        "https://new-runtime.example.com/app/x?share=1#top",
        "http://intranet.example.com/report",
    ):
        text = json.dumps({"phase": "H", "release_status": "finished", "online_url": url})
        assert extract_final_online_url(text) == url, url


def test_final_online_url_rejects_feishu_doc_and_invalid_values():
    for url in (
        "https://bluefocus.feishu.cn/docx/YNqlduqyJoSfovxEwKccW9PmnCp",
        "https://bytedance.larkoffice.com/wiki/abc",
        "https://bluefocus.feishu.cn/sheets/abc",
        "https://bluefocus.feishu.cn/file/abc",
        "/workspace/Projects/W43/08_UI发布/index.html",
        "file:///workspace/index.html",
        "ftp://example.com/x",
    ):
        assert extract_final_online_url(json.dumps({"online_url": url})) == "", url


def test_final_online_url_rejects_unfinished_release():
    url = "https://bluefocus.feishu.cn/page/AsbomkwecdDshSaehW5cNisVn7c"
    for status in ("publishing", "failed"):
        text = json.dumps({"release_status": status, "online_url": url})
        assert extract_final_online_url(text) == "", status
    # 未带 release_status 时不苛求，按 online_url 放行
    assert extract_final_online_url(json.dumps({"online_url": url})) == url


def test_idle_marks_done_for_miaoda_page_url(loop, tmp_path):
    """回归 sesn-20261026175807-2r20q：html 应用返回 {租户}.feishu.cn/page/... 应判 done。"""
    runner, store = _make_runner(tmp_path, loop)
    job = store.create_job(
        chat_id="c1", thread_id="", user_open_id="u1",
        ma_session_id="session-1", mode="smoke", project_dir="/workspace/x",
    )
    message = (
        "[phase] H done\n\n全流程已跑完。\n\n"
        '{"phase":"H","release_status":"finished",'
        '"online_url":"https://bluefocus.feishu.cn/page/AsbomkwecdDshSaehW5cNisVn7c"}'
    )
    loop.run_until_complete(runner._handle_idle(job.job_id, [message]))
    reloaded = store.get_job(job.job_id)
    assert reloaded.status == pipeline_store.STATUS_DONE
    assert reloaded.online_url == "https://bluefocus.feishu.cn/page/AsbomkwecdDshSaehW5cNisVn7c"


def test_get_resumable_job_includes_failed_but_excludes_stopped(tmp_path):
    """get_resumable_job_by_session_key 只捞可恢复失败，不恢复用户停止的任务。

    get_active_job_by_session_key 只认 running/wait_hc,拿不到本地收口成 failed 的 job;
    /continue 的主场景正是“卡片已失败但 Session 可能还 idle”,故需要更宽的查询。
    """
    store = PipelineStore(str(tmp_path / "topic6.db"))
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )
    store.mark_failed(job.job_id, "sse_stream_error: boom")

    # 窄查询拿不到(已非 running/wait_hc)
    assert store.get_active_job_by_session_key("c1", "", "u1") is None
    # 宽查询能拿到同一个 job
    resumable = store.get_resumable_job_by_session_key("c1", "", "u1")
    assert resumable is not None
    assert resumable.job_id == job.job_id
    assert resumable.status == STATUS_FAILED

    store.mark_stopped(job.job_id, "stopped_by:user")
    assert store.get_resumable_job_by_session_key("c1", "", "u1") is None

    # done 不算可续跑
    store.mark_done(job.job_id, "https://topic6-demo.aiforce.cloud/report")
    assert store.get_resumable_job_by_session_key("c1", "", "u1") is None
    store.close()


def test_continue_job_resumes_failed_session(loop, tmp_path):
    """/continue:对本地已 failed 的 job 注入「继续」并重订 SSE,把它拉回 running。"""
    runner, store = _make_runner(tmp_path, loop)
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )
    store.update_phase(job.job_id, "D")
    store.mark_failed(job.job_id, "sse_stream_error: boom")

    injected: dict = {}
    spawned = object()

    def _fake_spawn(job_arg, first_user_message):
        injected["session"] = job_arg.ma_session_id
        injected["message"] = first_user_message
        return spawned

    runner._spawn_stream = _fake_spawn  # type: ignore[method-assign]

    resumed = loop.run_until_complete(
        runner.continue_job(chat_id="c1", thread_id="", user_open_id="u1")
    )

    assert resumed is not None
    assert resumed.job_id == job.job_id
    # 注入了「继续」到同一个 Session,并重订 SSE
    assert injected == {"session": "session-1", "message": "继续"}
    assert runner._active_streams["session-1"] is spawned
    # 落库被 resume_running 拉回 running、清掉 last_error、沿用原 phase
    reloaded = store.get_job(job.job_id)
    assert reloaded.status == pipeline_store.STATUS_RUNNING
    assert reloaded.last_error == ""
    assert reloaded.failure_scope == ""
    assert reloaded.current_phase == "D"


@pytest.mark.parametrize("session_status", ["failed", "terminated", "error"])
def test_continue_job_rejects_terminal_session(loop, tmp_path, session_status):
    runner, store = _make_runner(tmp_path, loop)
    runner._ark.session_status = session_status
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )
    store.mark_failed(job.job_id, "local retryable failure")

    with pytest.raises(Topic6RunnerError, match=f"状态为 {session_status}"):
        loop.run_until_complete(
            runner.continue_job(chat_id="c1", thread_id="", user_open_id="u1")
        )

    reloaded = store.get_job(job.job_id)
    assert reloaded.status == STATUS_FAILED
    assert reloaded.failure_scope == "session"


def test_continue_job_passes_user_supplied_message(loop, tmp_path):
    runner, store = _make_runner(tmp_path, loop)
    store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )
    injected = {}

    def _fake_spawn(job_arg, first_user_message):
        injected["session"] = job_arg.ma_session_id
        injected["message"] = first_user_message
        return object()

    runner._spawn_stream = _fake_spawn  # type: ignore[method-assign]

    loop.run_until_complete(
        runner.continue_job(
            chat_id="c1",
            thread_id="",
            user_open_id="u1",
            message="请优先检查异常热点",
        )
    )

    assert injected == {
        "session": "session-1",
        "message": "请优先检查异常热点",
    }


def test_sse_reconnect_does_not_resend_initial_message(loop, tmp_path, monkeypatch):
    class _Stream:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return None

    class _Ark:
        def __init__(self):
            self.connects = 0
            self.sent_messages = []

        def _open_event_stream(self, _session_id):
            self.connects += 1
            return _Stream()

        async def send_message(self, _session_id, message, extra_headers=None):
            self.sent_messages.append(message)

    store = PipelineStore(str(tmp_path / "topic6.db"))
    ark = _Ark()
    runner = Topic6Runner(
        ark,
        _StubSender(),
        store,
        RunnerConfig(coordinator_agent_id="agent-x", environment_id="env-x"),
        loop=loop,
    )
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="demo",
        project_dir="/workspace/x",
    )
    consume_calls = 0

    async def _consume(*_args, **_kwargs):
        nonlocal consume_calls
        consume_calls += 1
        if consume_calls == 1:
            raise OSError("temporary network failure")
        return True

    async def _no_sleep(_delay):
        return None

    runner._consume_events = _consume  # type: ignore[method-assign]
    monkeypatch.setattr(topic6_runner.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(topic6_runner.random, "uniform", lambda _a, _b: 1.0)

    loop.run_until_complete(runner._drive_session(job, "initial request"))

    assert ark.connects == 2
    assert ark.sent_messages == ["initial request"]


def test_continue_job_without_candidate_returns_none(loop, tmp_path):
    """没有可续跑 job(只有 done)时 /continue 返回 None,不误动任何行。"""
    runner, store = _make_runner(tmp_path, loop)
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )
    store.mark_done(job.job_id, "https://topic6-demo.aiforce.cloud/report")

    result = loop.run_until_complete(
        runner.continue_job(chat_id="c1", thread_id="", user_open_id="u1")
    )
    assert result is None
    # done 态不被改动
    assert store.get_job(job.job_id).status == pipeline_store.STATUS_DONE


def test_resume_immediately_restores_single_card_to_running(loop, tmp_path):
    class _Sender:
        def __init__(self):
            self.patches = []

        def patch_interactive_card(self, message_id, card):
            self.patches.append((message_id, card))

    store = PipelineStore(str(tmp_path / "topic6.db"))
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="demo",
        project_dir="/workspace/x",
    )
    store.set_progress_card_message_id(job.job_id, "message-progress")
    event_id = store.append_hc_event(job.job_id, "HC1", {"hc": "HC1"})
    store.resolve_hc_event(
        event_id,
        "pass",
        operator_label="俞麟",
    )
    store.mark_wait_hc(job.job_id, "HC1")
    job = store.get_job(job.job_id)
    sender = _Sender()
    cfg = RunnerConfig(coordinator_agent_id="agent-x", environment_id="env-x")
    runner = Topic6Runner(_StubArk(), sender, store, cfg, loop=loop)
    state = topic6_runner._ProgressState()
    state.push_tool_line("19:20:00 · 正在执行：Phase D merge")
    runner._progress[job.job_id] = state
    spawned = object()
    runner._spawn_stream = lambda *_args, **_kwargs: spawned  # type: ignore[method-assign]

    loop.run_until_complete(runner.resume_job(job, "HC1 pass"))

    assert sender.patches[0][0] == "message-progress"
    card = sender.patches[0][1]
    assert card["schema"] == "2.0"
    assert card["header"]["title"]["content"] == "🚀 Topic6 Pipeline · 运行中"
    contents = [
        element.get("content", "") for element in card["body"]["elements"]
    ]
    assert any("HC1 · ✅ 通过 · 俞麟" in content for content in contents)
    assert any("Phase D merge" in content for content in contents)
    assert runner._active_streams[job.ma_session_id] is spawned
    store.close()


def test_startup_recovery_resubscribes_running_session_without_user_message(
    loop, tmp_path
):
    class _Ark:
        async def list_session_events(self, _session_id):
            return [{"type": "agent.message", "content": [{"type": "text", "text": "[phase] C2"}]}]

    store = PipelineStore(str(tmp_path / "topic6.db"))
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )
    runner = Topic6Runner(
        _Ark(),
        _StubSender(),
        store,
        RunnerConfig(coordinator_agent_id="agent-x", environment_id="env-x"),
        loop=loop,
    )
    spawned = object()
    injected = {}

    def _fake_spawn(job_arg, first_user_message):
        injected["session"] = job_arg.ma_session_id
        injected["message"] = first_user_message
        return spawned

    runner._spawn_stream = _fake_spawn  # type: ignore[method-assign]

    result = loop.run_until_complete(runner.recover_job(job))

    assert result == "subscribed"
    assert injected == {"session": "session-1", "message": None}
    assert runner._active_streams["session-1"] is spawned
    assert store.get_job(job.job_id).current_phase == "C2"
    store.close()


def test_startup_recovery_reuses_existing_pending_hc_card(loop, tmp_path):
    class _Ark:
        async def list_session_events(self, _session_id):
            return [
                {
                    "type": "agent.message",
                    "content": [
                        {
                            "type": "text",
                            "text": '{"hc":"HC1","mode":"full","project_dir":"/workspace/x"}',
                        }
                    ],
                },
                {"type": "session.status_idle", "stop_reason": {"type": "end_turn"}},
            ]

    class _CardSender:
        def __init__(self):
            self.calls = []

        async def send_hc_card(self, job, hc_kind, event_id, payload):
            self.calls.append((job.job_id, hc_kind, event_id, payload))
            return "message-recovered"

    store = PipelineStore(str(tmp_path / "topic6.db"))
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )
    event_id = store.append_hc_event(
        job.job_id,
        "HC1",
        {"hc": "HC1", "mode": "full", "project_dir": "/workspace/x"},
        card_message_id="message-old",
    )
    store.mark_wait_hc(job.job_id, "HC1")
    runner = Topic6Runner(
        _Ark(),
        _StubSender(),
        store,
        RunnerConfig(coordinator_agent_id="agent-x", environment_id="env-x"),
        loop=loop,
    )
    cards = _CardSender()
    runner.bind_card_sender(cards)

    result = loop.run_until_complete(runner.recover_job(store.get_job(job.job_id)))

    assert result == pipeline_store.STATUS_WAIT_HC
    assert cards.calls == [
        (
            job.job_id,
            "HC1",
            event_id,
            {"hc": "HC1", "mode": "full", "project_dir": "/workspace/x"},
        )
    ]
    hc_event = store.latest_hc_for_job(job.job_id, "HC1")
    assert hc_event is not None
    assert hc_event.id == event_id
    assert hc_event.card_message_id == "message-recovered"
    store.close()


def test_startup_recovery_marks_ma_failed_session_failed(loop, tmp_path):
    class _Ark:
        async def list_session_events(self, _session_id):
            return [
                {
                    "type": "session.status_failed",
                    "error": {"message": "model_rate_limited_error"},
                }
            ]

    runner, store = _make_runner(tmp_path, loop)
    job = store.create_job(
        chat_id="c1",
        thread_id="",
        user_open_id="u1",
        ma_session_id="session-1",
        mode="full",
        project_dir="/workspace/x",
    )
    runner._ark = _Ark()

    result = loop.run_until_complete(runner.recover_job(job))

    assert result == "failed"
    recovered = store.get_job(job.job_id)
    assert recovered.status == STATUS_FAILED
    assert "model_rate_limited_error" in recovered.last_error
    store.close()


_PUBLISHED_URL = "https://bluefocus.feishu.cn/page/AsbomkwecdDshSaehW5cNisVn7c"


def _replay_ark(published: bool):
    """回放 sesn-20261026175807-2r20q 尾部：先交付发布 JSON，/continue 后 Agent 回复裁决文本。"""
    events = [{"type": "agent.message", "content": [{"type": "text", "text": "[phase] H"}]}]
    if published:
        events.append({"type": "agent.message", "content": [{"type": "text", "text": (
            "[phase] H done\n\n全流程已跑完。\n\n"
            '{"phase":"H","release_status":"finished","online_url":"' + _PUBLISHED_URL + '"}'
        )}]})
    events.append({"type": "agent.message", "content": [{"type": "text", "text": (
        "[need_decision]\n\n本轮 smoke 全链路已在 current_phase=done 收口……请选择下一步(A/B/C)"
    )}]})

    class _Ark:
        async def list_session_events(self, _session_id):
            return events

        async def get_session(self, session_id):
            return {"id": session_id, "status": "idle"}

    return _Ark()


def _phase_h_failed_job(store):
    job = store.create_job(
        chat_id="c1", thread_id="", user_open_id="u1",
        ma_session_id="session-1", mode="smoke", project_dir="/workspace/x",
    )
    store.update_phase(job.job_id, "H")
    store.mark_failed(job.job_id, "Phase H 妙搭发布失败：Agent idle 但未输出有效 online_url。")
    return job


def test_continue_marks_done_from_published_history_without_injecting(loop, tmp_path):
    runner, store = _make_runner(tmp_path, loop)
    runner._ark = _replay_ark(published=True)
    job = _phase_h_failed_job(store)

    def _no_spawn(*_a, **_k):
        raise AssertionError("已发布时不应再注入「继续」")

    runner._spawn_stream = _no_spawn  # type: ignore[method-assign]
    resumed = loop.run_until_complete(
        runner.continue_job(chat_id="c1", thread_id="", user_open_id="u1")
    )
    assert resumed is not None and resumed.status == pipeline_store.STATUS_DONE
    reloaded = store.get_job(job.job_id)
    assert reloaded.status == pipeline_store.STATUS_DONE
    assert reloaded.online_url == _PUBLISHED_URL
    assert reloaded.last_error == ""


def test_continue_without_published_history_still_resumes(loop, tmp_path):
    runner, store = _make_runner(tmp_path, loop)
    runner._ark = _replay_ark(published=False)
    job = _phase_h_failed_job(store)
    injected = {}

    def _fake_spawn(job_arg, first_user_message):
        injected["message"] = first_user_message
        return object()

    runner._spawn_stream = _fake_spawn  # type: ignore[method-assign]
    loop.run_until_complete(runner.continue_job(chat_id="c1", thread_id="", user_open_id="u1"))
    assert injected == {"message": "继续"}
    assert store.get_job(job.job_id).status == pipeline_store.STATUS_RUNNING


def test_phase_h_idle_uses_earlier_published_url(loop, tmp_path):
    """最后一条是裁决/收尾文本，但 Session 早先已交付发布 JSON → 判 done，不判失败。"""
    runner, store = _make_runner(tmp_path, loop)
    runner._ark = _replay_ark(published=True)
    job = store.create_job(
        chat_id="c1", thread_id="", user_open_id="u1",
        ma_session_id="session-1", mode="smoke", project_dir="/workspace/x",
    )
    store.update_phase(job.job_id, "H")
    loop.run_until_complete(runner._handle_idle(job.job_id, ["[need_decision]\n请选择 A/B/C"]))
    reloaded = store.get_job(job.job_id)
    assert reloaded.status == pipeline_store.STATUS_DONE
    assert reloaded.online_url == _PUBLISHED_URL


# ---------------------------------------------------------------------------
# /republish:HC3 后补配图,只重跑 Phase G+H;旧 Session(切模型前、已 done)也支持
# ---------------------------------------------------------------------------

_OLD_URL = "https://bluefocus.feishu.cn/page/OldPage123"


class _RepublishArk:
    def __init__(self, *, provider="bmc-llm-relay", status="idle", events=None):
        self.provider = provider
        self.status = status
        self.events = list(events or [])
        self.sent: list[tuple[str, str, object]] = []

    async def get_session(self, _sid):
        model = {"id": "m"}
        if self.provider:
            model["provider"] = self.provider
        return {"status": self.status, "agent": {"model": model}}

    async def list_session_events(self, _sid):
        return list(self.events)

    async def send_message(self, sid, text, extra_headers=None):
        self.sent.append((sid, text, extra_headers))


class _CardSender:
    def __init__(self):
        self.cards = []

    def send_interactive_card(self, chat_id, card):
        self.cards.append(chat_id)
        return "om-new-card"


def _published_events(url=_OLD_URL):
    return [{"type": "agent.message", "content": [{"type": "text", "text": (
        '{"phase":"H","release_status":"finished","online_url":"' + url + '"}'
    )}]}]


def _done_job(store, *, session="sesn-old", chat="c1"):
    job = store.create_job(
        chat_id=chat, thread_id="", user_open_id="u1",
        ma_session_id=session, mode="full", project_dir="/workspace/W44",
    )
    store.update_phase(job.job_id, "H")
    store.mark_done(job.job_id, online_url=_OLD_URL)
    return store.get_job(job.job_id)


def _republish_runner(tmp_path, loop, ark, headers=None):
    store = PipelineStore(str(tmp_path / "topic6.db"))
    cfg = RunnerConfig(coordinator_agent_id="a", environment_id="e", memory_store_id="m", vault_ids=())
    runner = Topic6Runner(ark, _CardSender(), store, cfg, loop=loop, extra_headers=headers)

    async def _noop(*_a, **_k):
        return None

    runner._render_and_patch = _noop  # type: ignore[assignment]
    spawned = {}

    def _fake_spawn(job_arg, first_user_message):
        spawned["session"] = job_arg.ma_session_id
        spawned["message"] = first_user_message
        return object()

    runner._spawn_stream = _fake_spawn  # type: ignore[method-assign]
    return runner, store, spawned


def test_republish_done_job_reruns_g_h_in_same_session(loop, tmp_path):
    ark = _RepublishArk(events=_published_events())
    runner, store, spawned = _republish_runner(tmp_path, loop, ark)
    job = _done_job(store)
    target = runner.find_republishable_job("c1")
    assert target.job_id == job.job_id
    loop.run_until_complete(runner.republish_job(target))
    assert spawned["session"] == "sesn-old"
    assert spawned["message"] == topic6_runner.REPUBLISH_MESSAGE
    assert "[phase] G" in spawned["message"] and "status.h.app_id" in spawned["message"]
    reloaded = store.get_job(job.job_id)
    assert reloaded.status == pipeline_store.STATUS_RUNNING and reloaded.current_phase == "G"
    assert reloaded.progress_card_message_id == "om-new-card"
    # 本轮之前的旧链接不能算作本轮完成
    assert runner._progress[job.job_id].history_floor == 1


def test_republish_old_link_not_mistaken_for_new_result(loop, tmp_path):
    """Phase H 失败时历史里的旧 online_url 不得让本轮误判为 done。"""
    ark = _RepublishArk(events=_published_events())
    runner, store, _ = _republish_runner(tmp_path, loop, ark)
    job = _done_job(store)
    loop.run_until_complete(runner.republish_job(job))
    store.update_phase(job.job_id, "H")
    loop.run_until_complete(runner._handle_idle(job.job_id, ["妙搭发布失败：OAuth 过期"]))
    assert store.get_job(job.job_id).status == pipeline_store.STATUS_FAILED
    # 本轮真正发布成功后按新链接收口
    new_url = "https://bluefocus.feishu.cn/page/NewPage456"
    ark.events += _published_events(new_url)
    store.resume_running(job.job_id, next_phase="H")
    loop.run_until_complete(runner._handle_idle(job.job_id, [
        '{"phase":"H","release_status":"finished","online_url":"' + new_url + '"}'
    ]))
    reloaded = store.get_job(job.job_id)
    assert reloaded.status == pipeline_store.STATUS_DONE and reloaded.online_url == new_url


def test_republish_rejects_before_hc3_busy_session_and_other_chat(loop, tmp_path):
    ark = _RepublishArk()
    runner, store, _ = _republish_runner(tmp_path, loop, ark)
    pending = store.create_job(
        chat_id="c1", thread_id="", user_open_id="u1",
        ma_session_id="sesn-e", mode="full", project_dir="/workspace/W45",
    )
    store.mark_failed(pending.job_id, "Phase E 失败")
    with pytest.raises(Topic6RunnerError, match="HC3"):
        runner.find_republishable_job("c1", pending.job_id)
    with pytest.raises(Topic6RunnerError, match="没有已通过 HC3"):
        runner.find_republishable_job("c1")
    done = _done_job(store, session="sesn-x", chat="c2")
    with pytest.raises(Topic6RunnerError, match="不属于当前会话"):
        runner.find_republishable_job("c1", done.job_id)
    # 指定 session_id 也能定位
    assert runner.find_republishable_job("c2", "sesn-x").job_id == done.job_id
    # Session 非 idle 时拒绝,不改本地状态
    ark.status = "running"
    with pytest.raises(Topic6RunnerError, match="空闲"):
        loop.run_until_complete(runner.republish_job(done))
    assert store.get_job(done.job_id).status == pipeline_store.STATUS_DONE


def test_republish_blocked_while_same_user_has_another_active_job(loop, tmp_path):
    ark = _RepublishArk()
    runner, store, _ = _republish_runner(tmp_path, loop, ark)
    done = _done_job(store)
    store.create_job(
        chat_id="c9", thread_id="", user_open_id="u1",
        ma_session_id="sesn-run", mode="full", project_dir="/workspace/W46",
    )
    with pytest.raises(Topic6RunnerError, match="你已有一个任务在运行"):
        loop.run_until_complete(runner.republish_job(done))
    assert store.get_job(done.job_id).status == pipeline_store.STATUS_DONE


def test_republish_not_blocked_by_other_users_active_job(loop, tmp_path):
    ark = _RepublishArk(events=_published_events())
    runner, store, spawned = _republish_runner(tmp_path, loop, ark)
    done = _done_job(store)
    store.create_job(
        chat_id="c9", thread_id="", user_open_id="u9",
        ma_session_id="sesn-run", mode="full", project_dir="/workspace/W46",
    )
    loop.run_until_complete(runner.republish_job(done))
    assert spawned["session"] == "sesn-old"


def test_republish_failed_after_hc3_is_supported(loop, tmp_path):
    ark = _RepublishArk()
    runner, store, spawned = _republish_runner(tmp_path, loop, ark)
    job = store.create_job(
        chat_id="c1", thread_id="", user_open_id="u1",
        ma_session_id="sesn-h", mode="full", project_dir="/workspace/W44",
    )
    event_id = store.append_hc_event(job.job_id, "HC3", {"feishu_doc_url": "https://x.feishu.cn/docx/a"})
    store.resolve_hc_event(event_id, "pass")
    store.update_phase(job.job_id, "H")
    store.mark_failed(job.job_id, "Phase H 妙搭发布失败")
    assert runner.find_republishable_job("c1").job_id == job.job_id
    loop.run_until_complete(runner.republish_job(job))
    assert spawned["session"] == "sesn-h"


@pytest.mark.parametrize("provider, expect_header", [("bmc-llm-relay", True), (None, False)])
def test_byok_header_follows_session_model(loop, tmp_path, provider, expect_header):
    """旧 Session 用方舟原生模型:带 BYOK Header 会 400 InvalidModelHeader,必须不带。"""
    headers = {"X-User-Model-Header-Authorization": "Bearer k"}
    ark = _RepublishArk(provider=provider)
    runner, _store, _ = _republish_runner(tmp_path, loop, ark, headers=headers)
    loop.run_until_complete(runner._send_message("sesn-1", "hi"))
    loop.run_until_complete(runner._send_message("sesn-1", "hi again"))
    assert [h for _, _, h in ark.sent] == [headers if expect_header else None] * 2




def test_start_job_injects_share_emails_env(loop, tmp_path):
    """Gateway 配置的共享邮箱以 TOPIC6_SHARE_EMAILS 注入 Session,供 Phase F 脚本授权报告文档。"""
    captured = {}

    class _Ark(_StubArk):
        async def create_session(self, _agent, _env, **kwargs):
            captured.update(kwargs)
            return "sesn-share"

    store = PipelineStore(str(tmp_path / "topic6.db"))
    cfg = RunnerConfig(coordinator_agent_id="a", environment_id="e",
                       share_emails=("x@bluefocus.com", "xueqi.wang1@bluefocus.com"))
    runner = Topic6Runner(_Ark(), _StubSender(), store, cfg, loop=loop)

    async def _noop(*_a, **_k):
        return None

    runner._loop_run = _noop  # type: ignore[assignment]
    runner._spawn_stream = lambda *_a, **_k: loop.create_task(_noop())  # type: ignore[assignment]
    loop.run_until_complete(runner.start_job(
        chat_id="c", thread_id="", user_open_id="ou_u", mode="full", user_message="/start"))
    assert captured["env_overrides"]["TOPIC6_SHARE_EMAILS"] == "x@bluefocus.com,xueqi.wang1@bluefocus.com"
    assert captured["env_overrides"]["FEISHU_USER_OPEN_ID"] == "ou_u"



def test_start_job_share_emails_none_vs_empty(loop, tmp_path):
    """None=不注入(脚本走默认名单);空元组=注入空串(明确不共享)。"""
    for share, expected in ((None, None), ((), "")):
        captured = {}

        class _Ark(_StubArk):
            async def create_session(self, _agent, _env, **kwargs):
                captured.update(kwargs)
                return "sesn-share"

        store = PipelineStore(str(tmp_path / f"topic6_{expected}.db"))
        cfg = RunnerConfig(coordinator_agent_id="a", environment_id="e", share_emails=share)
        runner = Topic6Runner(_Ark(), _StubSender(), store, cfg, loop=loop)

        async def _noop(*_a, **_k):
            return None

        runner._loop_run = _noop  # type: ignore[assignment]
        runner._spawn_stream = lambda *_a, **_k: loop.create_task(_noop())  # type: ignore[assignment]
        loop.run_until_complete(runner.start_job(
            chat_id="c", thread_id="", user_open_id="ou_u", mode="full", user_message="/start"))
        assert captured["env_overrides"].get("TOPIC6_SHARE_EMAILS") == expected

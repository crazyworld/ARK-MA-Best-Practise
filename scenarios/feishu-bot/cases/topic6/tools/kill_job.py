#!/usr/bin/env python3
"""按 job_id 或 session_id 强杀一个 topic6 任务（异常情况的运维兜底）。

依次做三件事：
  1. 方舟侧打断当前 run 并删除 Session（``user.interrupt`` → ``DELETE /sessions/{id}``），
     避免 Session 继续空转烧 token；
  2. 本地 ``pipeline_jobs`` 置 ``failed`` / ``failure_scope=task``，释放全局串行锁；
  3. 打印前后状态。

用法（feishu-bot 目录下，topic6 conda 环境的 python）:
  python cases/topic6/tools/kill_job.py job_2aa2e24b3fd6
  python cases/topic6/tools/kill_job.py sesn-20261130032951-n79o8runps
  python cases/topic6/tools/kill_job.py --list                  # 只列活跃任务
  python cases/topic6/tools/kill_job.py job_xxx --dry-run       # 只看会做什么
  python cases/topic6/tools/kill_job.py job_xxx --keep-session  # 不碰方舟 Session，只打本地状态
  python cases/topic6/tools/kill_job.py --all                   # 杀全部活跃任务

凭据读取 ``~/.arkagent/cases/topic6/config.env``（``ARK_API_KEY`` / ``ARK_BASE_URL``，
可用 ``TOPIC6_CONFIG_FILE`` 覆盖），不打印任何密钥。
库路径：``--db`` > ``TOPIC6_PIPELINE_DB_PATH`` > ``<仓库>/scenarios/data/topic6_pipeline.db``。

注意：脚本只动 SQLite 和方舟 Session。如果 Gateway 常驻在同一台机器，它内存里还留着该
job 的 SSE 订阅与进度卡片状态，需要重启 Gateway 才会彻底丢弃（重启时不会恢复已 failed 的任务）。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCENARIOS_DIR = Path(__file__).resolve().parents[4]
DEFAULT_DB = SCENARIOS_DIR / "data" / "topic6_pipeline.db"
DEFAULT_CONFIG = Path(
    os.environ.get("TOPIC6_CONFIG_FILE")
    or Path(os.environ.get("ARKAGENT_HOME", Path.home() / ".arkagent"))
    / "cases/topic6/config.env"
)
ACTIVE_STATUSES = ("running", "wait_hc", "stopping")
UNUSABLE_STATUSES = ("idle", "terminated", "deleted", "failed", "error")
KILL_REASON = "cancelled_by_manual"


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def http(method: str, url: str, key: str, body: dict | None = None) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Accept": "application/json", "Authorization": f"Bearer {key}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as error:
        # 网络不可达/DNS 失败等：返回 0 让调用方降级为「只改本地库」，不中断杀任务。
        return 0, f"network error: {error}"


def session_status(base: str, key: str, session_id: str) -> str:
    code, text = http("GET", f"{base}/sessions/{session_id}", key)
    if code >= 400:
        return ""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return ""
    node = payload.get("session") if isinstance(payload, dict) else None
    for candidate in (payload if isinstance(payload, dict) else {}, node or {}):
        if isinstance(candidate, dict) and candidate.get("status"):
            return str(candidate["status"]).lower()
    return ""


def kill_session(base: str, key: str, session_id: str, wait_sec: int, log) -> str:
    """打断并删除 MA Session；返回最终动作描述。"""
    if not key:
        log("  未配置 ARK_API_KEY，跳过 Session 清理，只改本地库")
        return "skipped:no_api_key"
    code, text = http(
        "POST",
        f"{base}/sessions/{session_id}/events",
        key,
        {"events": [{"type": "user.interrupt"}]},
    )
    if code == 0:
        log(f"  interrupt -> 连不上方舟（{text[:160]}），跳过 Session 清理，只改本地库")
        return "session_unreachable"
    log(f"  interrupt -> HTTP {code}{'' if code < 400 else ': ' + text[:200]}")
    if wait_sec > 0:
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            status = session_status(base, key, session_id)
            if status in UNUSABLE_STATUSES:
                log(f"  session status -> {status}")
                break
            time.sleep(2)
        else:
            log(f"  session 仍未 idle（等待 {wait_sec}s），继续尝试删除")
    code, text = http("DELETE", f"{base}/sessions/{session_id}", key)
    if 200 <= code < 300:
        log("  delete session -> OK")
        return "session_deleted"
    if code == 0:
        log(f"  delete session -> 连不上方舟（{text[:160]}）")
        return "session_delete_failed"
    log(f"  delete session -> HTTP {code}: {text[:200]}（Session 仍在，稍后可重跑本脚本）")
    return "session_delete_failed"


def ensure_columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(pipeline_jobs)").fetchall()}


def select_jobs(conn: sqlite3.Connection, target: str = "", active_only: bool = False):
    try:
        rows = conn.execute(
            "SELECT job_id, ma_session_id, mode, current_phase, status, last_error "
            "FROM pipeline_jobs ORDER BY started_at DESC"
        ).fetchall()
    except sqlite3.OperationalError as error:
        sys.exit(f"读库失败（{error}）——确认 --db 指向 topic6_pipeline.db")
    if active_only:
        return [row for row in rows if row[4] in ACTIVE_STATUSES]
    hits = [row for row in rows if target in (row[0], row[1])]
    if not hits:
        hits = [row for row in rows if row[0].startswith(target) or row[1].startswith(target)]
    return hits


def mark_failed(conn: sqlite3.Connection, job_id: str) -> None:
    columns = ensure_columns(conn)
    now = int(time.time())
    sets = ["status = ?", "finished_at = ?", "updated_at = ?", "last_error = ?"]
    values: list[object] = ["failed", now, now, KILL_REASON]
    if "failure_scope" in columns:
        sets.append("failure_scope = ?")
        values.append("task")
    if "retry_strategy" in columns:
        sets.append("retry_strategy = ?")
        values.append("")
    values.append(job_id)
    conn.execute(f"UPDATE pipeline_jobs SET {', '.join(sets)} WHERE job_id = ?", values)
    conn.commit()


def fmt(rows) -> str:
    if not rows:
        return "  （无）"
    return "\n".join(
        f"  job={row[0]} session={row[1]} mode={row[2]} phase={row[3]} status={row[4]}"
        + (f" error={row[5][:60]}" if row[5] else "")
        for row in rows
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("target", nargs="?", help="job_id 或 ma_session_id（支持前缀）")
    parser.add_argument("--db", default="", help="topic6_pipeline.db 路径")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="config.env 路径")
    parser.add_argument("--list", action="store_true", help="只列活跃任务")
    parser.add_argument("--all", action="store_true", help="杀掉所有活跃任务")
    parser.add_argument("--keep-session", action="store_true", help="不动方舟 Session，只打本地状态")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要执行的动作")
    parser.add_argument("--wait", type=int, default=20, help="等待 Session 转 idle 的秒数（默认 20）")
    args = parser.parse_args()

    def log(message: str) -> None:
        print(message, flush=True)

    load_env(Path(args.config))
    db_path = args.db or os.environ.get("TOPIC6_PIPELINE_DB_PATH") or str(DEFAULT_DB)
    base = (os.environ.get("ARK_BASE_URL") or "https://ark.cn-beijing.volces.com/api/v3").rstrip("/")
    key = os.environ.get("ARK_API_KEY", "")

    log(f"db = {db_path}")
    conn = sqlite3.connect(db_path, timeout=10)

    if args.list or (not args.target and not args.all):
        log("活跃任务：")
        log(fmt(select_jobs(conn, active_only=True)))
        if not args.target and not args.all:
            log("传入 job_id / session_id 才会执行强杀；--all 杀全部。")
        return 0

    targets = select_jobs(conn, active_only=True) if args.all else select_jobs(conn, args.target)
    if not targets:
        log(f"没有匹配 {args.target!r} 的任务。活跃任务：")
        log(fmt(select_jobs(conn, active_only=True)))
        return 1

    log("命中：")
    log(fmt(targets))

    if args.dry_run:
        for job_id, session_id, *_ in targets:
            log(f"[dry-run] 将打断并删除 session {session_id}，并把 {job_id} 置 failed:{KILL_REASON}")
        return 0

    for job_id, session_id, _mode, _phase, status, _error in targets:
        log(f"处理 job={job_id} status={status}")
        if not args.keep_session and session_id:
            kill_session(base, key, session_id, args.wait, log)
        elif args.keep_session:
            log("  --keep-session：跳过方舟侧")
        mark_failed(conn, job_id)
        log(f"  本地状态 -> failed（{KILL_REASON}）")

    log("剩余活跃任务：")
    log(fmt(select_jobs(conn, active_only=True)))
    log("提示：同机常驻的 Gateway 需要重启才能丢弃内存态（重启不会恢复已 failed 的任务）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

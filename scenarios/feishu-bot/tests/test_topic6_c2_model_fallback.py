"""C2 relay 模型兜底数组（C2_FALLBACK_MODEL_IDS）回归测试（本地假 relay，零付费调用）。

线上 job_2f7dd01bc99c：DeepSeek-V4.1-Flash 对微博 CL0009 整批返回固定拒答话术（非 JSON），
同请求重问恒同答案，00_clean_titles 该批永远 JSONDecodeError。
"""
from __future__ import annotations

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPTS = (Path(__file__).resolve().parents[1] / "cases" / "topic6" / "ma-resources" / "skills"
           / "topic6-event-registry" / "scripts")
REFUSAL = "作为一个人工智能语言模型，我还没学习如何回答这个问题，您可以向我问一些其它的问题，我会尽力帮您解决的。"
GOOD = json.dumps({"records": [{"record_id": "T1", "clean_title": "x", "ops": ["NONE"]}]}, ensure_ascii=False)


def _load_relay():
    import sys
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("relay_under_test", SCRIPTS / "relay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def fake_relay():
    """按 model 名回答：answers[model] = 文本；记录每次请求的 model。"""
    state = {"answers": {}, "models": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model = body["model"]
            state["models"].append(model)
            text = state["answers"].get(model, GOOD)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunk = {"choices": [{"index": 0, "delta": {"content": text}}]}
            tail = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50}}
            self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
            self.wfile.write(f"data: {json.dumps(tail)}\n\ndata: [DONE]\n\n".encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["base"] = f"http://127.0.0.1:{server.server_address[1]}/v1"
    yield state
    server.shutdown()


def _env(monkeypatch, fake, fallbacks):
    monkeypatch.setenv("LLM_RELAY_BASE_URL", fake["base"])
    monkeypatch.setenv("LLM_RELAY_API_KEY", "test")
    if fallbacks is None:
        monkeypatch.delenv("C2_FALLBACK_MODEL_IDS", raising=False)
    else:
        monkeypatch.setenv("C2_FALLBACK_MODEL_IDS", fallbacks)


def test_unconfigured_keeps_original_behavior(monkeypatch, fake_relay):
    _env(monkeypatch, fake_relay, None)
    fake_relay["answers"]["DeepSeek-V4.1-Flash"] = REFUSAL
    relay = _load_relay()
    r = relay.Relay("DeepSeek-V4.1-Flash", 16000, "sys")
    assert r.call("u") == REFUSAL
    assert fake_relay["models"] == ["DeepSeek-V4.1-Flash"]
    assert r.fallback_used == []


def test_parseable_primary_never_touches_fallback(monkeypatch, fake_relay):
    _env(monkeypatch, fake_relay, "claude-sonnet-5-5")
    relay = _load_relay()
    r = relay.Relay("DeepSeek-V4.1-Flash", 16000, "sys")
    assert r.call("u") == GOOD
    assert fake_relay["models"] == ["DeepSeek-V4.1-Flash"]
    assert r.calls == 1 and r.fallback_used == []


def test_refusal_falls_back_in_array_order_and_records(monkeypatch, fake_relay, tmp_path):
    _env(monkeypatch, fake_relay, "m-bad, claude-sonnet-5-5 ,m-never")
    fake_relay["answers"]["DeepSeek-V4.1-Flash"] = REFUSAL
    fake_relay["answers"]["m-bad"] = "not json"
    relay = _load_relay()
    r = relay.Relay("DeepSeek-V4.1-Flash", 16000, "sys")
    assert r.call("u") == GOOD
    assert fake_relay["models"] == ["DeepSeek-V4.1-Flash", "m-bad", "claude-sonnet-5-5"]
    assert [f["to"] for f in r.fallback_used] == ["m-bad", "claude-sonnet-5-5"]
    assert [f["parseable"] for f in r.fallback_used] == [False, True]
    assert r.calls == 3 and r.usage["input_tokens"] == 300
    # 成本：主模型 100/50 按 V4.1 价，sonnet-5-5 100/50 按 (3,15)，m-bad 未知价 = 0
    expect = (100 * 0.5 + 50 * 2.0) / 1e6 + (100 * 3.0 + 50 * 15.0) / 1e6
    assert abs(r.cost() - expect) < 1e-12
    manifest = tmp_path / "run_manifest.json"
    relay.report(r, "00_clean_titles", manifest)
    entry = json.loads(manifest.read_text())["cost_ledger"][-1]
    assert entry["model"] == "DeepSeek-V4.1-Flash"
    assert [f["to"] for f in entry["model_fallbacks"]] == ["m-bad", "claude-sonnet-5-5"]


def test_all_fallbacks_fail_returns_primary_text(monkeypatch, fake_relay):
    _env(monkeypatch, fake_relay, "claude-sonnet-5-5")
    fake_relay["answers"]["DeepSeek-V4.1-Flash"] = REFUSAL
    fake_relay["answers"]["claude-sonnet-5-5"] = "still not json"
    relay = _load_relay()
    r = relay.Relay("DeepSeek-V4.1-Flash", 16000, "sys")
    assert r.call("u") == REFUSAL          # 调用方原有失败路径不变（JSONDecodeError → 失败批）
    with pytest.raises(Exception):
        relay.parse_json(REFUSAL)


def test_no_fallback_manifest_entry_unchanged(monkeypatch, fake_relay, tmp_path):
    _env(monkeypatch, fake_relay, "claude-sonnet-5-5")
    relay = _load_relay()
    r = relay.Relay("DeepSeek-V4.1-Flash", 16000, "sys")
    r.call("u")
    relay.report(r, "s", tmp_path / "m.json")
    entry = json.loads((tmp_path / "m.json").read_text())["cost_ledger"][-1]
    assert "model_fallbacks" not in entry


def test_concurrent_fallbacks_count_usage_exactly(monkeypatch, fake_relay):
    """run_batches 并发 8 路共用同一个 Relay：兜底用量不得重复或漏计。"""
    from concurrent.futures import ThreadPoolExecutor
    _env(monkeypatch, fake_relay, "claude-sonnet-5-5")
    fake_relay["answers"]["DeepSeek-V4.1-Flash"] = REFUSAL
    relay = _load_relay()
    r = relay.Relay("DeepSeek-V4.1-Flash", 16000, "sys")
    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(lambda _: r.call("u"), range(16))) == [GOOD] * 16
    assert r.calls == 32 and r.usage["input_tokens"] == 3200 and r.usage["output_tokens"] == 1600
    assert len(r.fallback_used) == 16
    expect = 16 * ((100 * 0.5 + 50 * 2.0) + (100 * 3.0 + 50 * 15.0)) / 1e6
    assert abs(r.cost() - expect) < 1e-9


def test_environment_declares_fallback_array():
    env = json.loads((SCRIPTS.parents[2] / "environment.json").read_text(encoding="utf-8"))["config"]["env"]
    assert env["C2_FALLBACK_MODEL_IDS"] == "claude-sonnet-5-5"
    assert env["C2_CHAT_MODEL_ID"] == "DeepSeek-V4.1-Flash"

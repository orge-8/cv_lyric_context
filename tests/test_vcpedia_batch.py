"""批量探测 / 批量取正文 / 错误分型的回归测试。

这一层修的是两个**正在造成事故**的问题：

1. ``get_json`` 以前不看响应里的 ``error`` 字段——限流错误会被上层读成
   「分类为空」，于是一次失败伪装成「同步完成、新增 0 首」；
2. ``AnubisError`` 不在重试捕获元组里，解 PoW 失败会直接穿出、不重试。

批量化的关键约束：限流与挑战**不允许拆批重试**（拆批只会把一次 429
放大成四次），其余错误才二分降级。
"""

from __future__ import annotations

import json
import logging

import pytest

import vcpedia_client as client_mod
from vcpedia_client import (
    BOT_USER_AGENT,
    BROWSER_USER_AGENT,
    AnubisError,
    PageContent,
    VCPediaAPIError,
    VCPediaClient,
    VCPediaError,
    VCPediaPermanentError,
    VCPediaRateLimited,
    parse_retry_after,
)

CHALLENGE_BODY = '<html><script id="anubis_challenge">{}</script></html>'


def _client(**kwargs) -> VCPediaClient:
    return VCPediaClient(
        interval=0.0, logger=logging.getLogger("test"), max_retries=3, **kwargs
    )


def _no_sleep(monkeypatch) -> list:
    """截获 sleep，返回记录列表（避免测试真的等）。"""
    slept: list = []
    monkeypatch.setattr(client_mod.time, "sleep", lambda seconds: slept.append(seconds))
    return slept


# ── 探测请求的构造与解析 ────────────────────────────────────────────

def test_probe_joins_50_titles_per_post():
    client = _client()
    seen: list = []

    def fake_get_json(params, *, post=False, timeout=None):
        seen.append((params, post))
        return {"query": {"pages": []}}

    client.get_json = fake_get_json  # type: ignore[assignment]
    titles = [f"条目{i}" for i in range(120)]
    client.fetch_page_meta(titles)
    assert [len(p["titles"].split("|")) for p, _ in seen] == [50, 50, 20]
    assert all(post is True for _, post in seen), "批量请求必须走 POST（URL 会超长）"
    assert seen[0][0]["formatversion"] == "2"
    assert seen[0][0]["prop"] == "info|revisions"


def test_probe_drops_titles_containing_pipe():
    client = _client()
    seen: list = []
    client.get_json = lambda params, **kw: (
        seen.append(params) or {"query": {"pages": []}}
    )
    client.fetch_page_meta(["正常条目", "非法|条目"])
    assert "|" not in seen[0]["titles"]


def test_probe_parses_formatversion2_and_normalized():
    """标题被规范化（下划线→空格）后仍要能按**入参**取到结果。"""
    client = _client()

    def fake_get_json(params, *, post=False, timeout=None):
        return {
            "query": {
                "normalized": [{"from": "甲_歌", "to": "甲 歌"}],
                "pages": [
                    {
                        "title": "甲 歌",
                        "pageid": 11,
                        "revisions": [
                            {"revid": 123, "timestamp": "2026-11-01T00:00:00Z",
                             "size": 900, "sha1": "abc"}
                        ],
                    }
                ],
            }
        }

    client.get_json = fake_get_json  # type: ignore[assignment]
    metas = client.fetch_page_meta(["甲_歌"])
    assert metas["甲_歌"].revid == 123
    assert metas["甲_歌"].pageid == 11
    assert metas["甲_歌"].sha1 == "abc"


def test_probe_marks_missing_without_loss():
    client = _client()
    client.get_json = lambda params, **kw: {
        "query": {"pages": [{"title": "没了", "missing": True, "missingreason": "notfound"}]}
    }
    metas = client.fetch_page_meta(["没了", "另一个"])
    assert metas["没了"].missing is True
    # 每个入参都必须有条目，调用方靠「键是否存在」判断探测过没有
    assert metas["另一个"].missing is True


# ── API 层错误分型 ──────────────────────────────────────────────────

def test_api_ratelimited_raises_rate_limited():
    client = _client()
    client.request = lambda *a, **kw: json.dumps(
        {"error": {"code": "ratelimited", "info": "slow down"}}
    )
    with pytest.raises(VCPediaRateLimited) as exc:
        client.get_json({"action": "query"})
    assert exc.value.retry_after > 0


def test_api_unknown_error_raises_api_error():
    client = _client()
    client.request = lambda *a, **kw: json.dumps(
        {"error": {"code": "badtoken", "info": "bad"}}
    )
    with pytest.raises(VCPediaAPIError):
        client.get_json({"action": "query"})


def test_api_warnings_do_not_raise():
    client = _client()
    client.request = lambda *a, **kw: json.dumps(
        {"batchcomplete": True, "warnings": {"main": {"warnings": "x"}}}
    )
    assert client.get_json({"action": "query"})["batchcomplete"] is True


# ── Retry-After 解析 ────────────────────────────────────────────────

def test_retry_after_seconds_and_missing():
    assert parse_retry_after({"Retry-After": "12"}) == 12.0
    assert parse_retry_after({}, 3) == 3.0
    assert parse_retry_after({"retry-after": "abc"}, 4) == 4.0


def test_retry_after_http_date(monkeypatch):
    import time as real_time

    future = real_time.time() + 30
    stamp = real_time.strftime("%a, %d %b %Y %H:%M:%S GMT", real_time.gmtime(future))
    value = parse_retry_after({"Retry-After": stamp})
    assert 25 <= value <= 35


# ── 请求重试与降级 ──────────────────────────────────────────────────

def _patch_auth(monkeypatch, client):
    monkeypatch.setattr(client, "_ensure_auth", lambda force=False: None)
    monkeypatch.setattr(client, "solve_challenge", lambda: True)


def test_request_retries_anubis_error(monkeypatch):
    """AnubisError 以前会直接穿出重试循环，现在按瞬时故障重试。"""
    client = _client()
    _patch_auth(monkeypatch, client)
    _no_sleep(monkeypatch)
    calls = {"n": 0}

    def fake_raw(url, headers=None, data=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise AnubisError("解题失败")
        return 200, "OK", url, {}

    monkeypatch.setattr(client, "_raw_get", fake_raw)
    assert client.get("https://x/api.php") == "OK"
    assert calls["n"] == 2


def test_request_honors_retry_after(monkeypatch):
    client = _client()
    _patch_auth(monkeypatch, client)
    slept = _no_sleep(monkeypatch)
    calls = {"n": 0}

    def fake_raw(url, headers=None, data=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return 429, "", url, {"Retry-After": "7"}
        return 200, "OK", url, {}

    monkeypatch.setattr(client, "_raw_get", fake_raw)
    assert client.get("https://x/api.php") == "OK"
    assert slept and slept[0] == 7.0


def test_request_gives_up_when_retry_after_too_long(monkeypatch):
    """等待超过 90s 时立刻上交，让调度器整体退避而不是原地空转。"""
    client = _client()
    _patch_auth(monkeypatch, client)
    _no_sleep(monkeypatch)
    calls = {"n": 0}

    def fake_raw(url, headers=None, data=None, timeout=None):
        calls["n"] += 1
        return 429, "", url, {"Retry-After": "600"}

    monkeypatch.setattr(client, "_raw_get", fake_raw)
    with pytest.raises(VCPediaRateLimited):
        client.get("https://x/api.php")
    assert calls["n"] == 1


def test_request_404_is_permanent_and_not_retried(monkeypatch):
    client = _client()
    _patch_auth(monkeypatch, client)
    _no_sleep(monkeypatch)
    calls = {"n": 0}

    def fake_raw(url, headers=None, data=None, timeout=None):
        calls["n"] += 1
        return 404, "", url, {}

    monkeypatch.setattr(client, "_raw_get", fake_raw)
    with pytest.raises(VCPediaPermanentError):
        client.get("https://x/api.php")
    assert calls["n"] == 1


def test_request_downgrades_ua_once_on_plain_403(monkeypatch):
    """auto 模式下自报 UA 被拦，自动降级浏览器 UA 再试一次。"""
    client = _client()
    _patch_auth(monkeypatch, client)
    _no_sleep(monkeypatch)
    calls = {"n": 0}

    def fake_raw(url, headers=None, data=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return 403, "<html>forbidden</html>", url, {}
        return 200, "OK", url, {}

    monkeypatch.setattr(client, "_raw_get", fake_raw)
    assert client.get("https://x/api.php") == "OK"
    assert client.user_agent == BROWSER_USER_AGENT


def test_418_reverts_downgraded_ua_back_to_bot(monkeypatch):
    """2026-12-05 真机事故：撞 418 时应切回自报身份，而不是拿浏览器 UA 空转。

    站点策略是「自报身份的 bot UA 放行、伪装浏览器的拦到人机验证页」，
    所以 403 触发的降级在 418 面前是反向的——越降越进不去。
    """
    client = _client()
    _patch_auth(monkeypatch, client)
    _no_sleep(monkeypatch)
    # 模拟本轮已被 403 降级过
    client.user_agent = BROWSER_USER_AGENT
    client._ua_downgraded = True
    seen: list = []

    def fake_raw(url, headers=None, data=None, timeout=None):
        seen.append(client.user_agent)
        if len(seen) == 1:
            return 418, '<html><title>正在验证…</title></html>', url, {}
        return 200, "OK", url, {}

    monkeypatch.setattr(client, "_raw_get", fake_raw)
    assert client.get("https://x/api.php") == "OK"
    assert seen == [BROWSER_USER_AGENT, BOT_USER_AGENT]
    assert client.user_agent == BOT_USER_AGENT


def test_418_in_explicit_browser_mode_raises_with_hint(monkeypatch):
    """显式配 browser 时不静默改写用户选择，直接报错并指出该改哪个配置。"""
    client = _client(user_agent_mode="browser")
    _patch_auth(monkeypatch, client)
    _no_sleep(monkeypatch)
    calls = {"n": 0}

    def fake_raw(url, headers=None, data=None, timeout=None):
        calls["n"] += 1
        return 418, '<html><title>正在验证…</title></html>', url, {}

    monkeypatch.setattr(client, "_raw_get", fake_raw)
    with pytest.raises(VCPediaPermanentError) as excinfo:
        client.get("https://x/api.php")
    assert "user_agent_mode" in str(excinfo.value)
    assert calls["n"] == 1, "确定性的身份拒绝不该拿同一 UA 重试"


def test_ua_does_not_oscillate_between_403_and_418(monkeypatch):
    """403 降级 → 418 回滚之后，再遇 403 不能又降级（否则死循环）。"""
    client = _client()
    _patch_auth(monkeypatch, client)
    _no_sleep(monkeypatch)
    seq = [403, 418, 403]
    seen: list = []

    def fake_raw(url, headers=None, data=None, timeout=None):
        i = len(seen)
        seen.append(client.user_agent)
        status = seq[i] if i < len(seq) else 200
        return status, "<html>forbidden</html>", url, {}

    monkeypatch.setattr(client, "_raw_get", fake_raw)
    with pytest.raises(VCPediaError):
        client.get("https://x/api.php")
    assert seen == [BOT_USER_AGENT, BROWSER_USER_AGENT, BOT_USER_AGENT]


# ── 二分降级 ────────────────────────────────────────────────────────

def test_split_downgrades_on_generic_error():
    client = _client()
    tried: list = []

    def flaky(titles):
        tried.append(len(titles))
        if len(titles) > 3:
            raise client_mod.VCPediaError("整批失败")
        return {t: f"ok-{t}" for t in titles}

    merged = client._with_split([f"t{i}" for i in range(16)], flaky)
    assert len(merged) == 16
    assert tried[0] == 16 and max(tried) == 16


def test_split_never_splits_on_rate_limit():
    client = _client()
    tried: list = []

    def limited(titles):
        tried.append(len(titles))
        raise VCPediaRateLimited("429", retry_after=10)

    with pytest.raises(VCPediaRateLimited):
        client._with_split([f"t{i}" for i in range(16)], limited)
    assert tried == [16], "限流时拆批会把一次 429 放大成多次，必须整体退出"


# ── 正文批次 ────────────────────────────────────────────────────────

def test_fetch_pages_flags_oversize():
    client = _client()
    big = "x" * (client_mod._MAX_CONTENT_BYTES + 10)
    client.get_json = lambda params, **kw: {
        "query": {
            "pages": [
                {"title": "巨页", "pageid": 1,
                 "revisions": [{"revid": 2, "sha1": "s", "slots": {"main": {"content": big}}}]}
            ]
        }
    }
    pages = client.fetch_pages(["巨页"])
    assert isinstance(pages["巨页"], PageContent)
    assert pages["巨页"].oversize is True
    assert pages["巨页"].wikitext == ""

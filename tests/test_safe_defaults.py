# -*- coding: utf-8 -*-
"""v2.24.4 安全默认值回归：自动探测更保守 + 默认不再自动解 Anubis 挑战。

- `crawler.probe_enabled` 默认保持 False（唯一会在无人操作时自动联网的功能）
- `crawler.probe_interval_hours` 默认 24 → 72（v2.24.4）→ 168（v2.24.5，7 天一轮 ±40 分钟抖动；上限 168 不变）
- `crawler.anubis_mode` 默认 auto → passive（2026-12-13 站点公告后默认不解题）
- 顺带修：`_ensure_auth` 以前只在 auto 下提前返回，passive 首请求就会掉进
  `solve_challenge()` 抛错，正常 200 的站点都访问不了
"""

import asyncio
import importlib
import logging
import pathlib
import sys

import pytest

_PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(_PLUGIN_DIR), str(_PLUGIN_DIR.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_MOD = importlib.import_module(_PLUGIN_DIR.name)
if not hasattr(_MOD, "create_plugin"):
    _MOD = importlib.import_module(f"{_PLUGIN_DIR.name}.plugin")

import vcpedia_client as client_mod  # noqa: E402
from vcpedia_client import AnubisError, VCPediaClient, VCPediaError  # noqa: E402
from vcpedia_probe import ProbeScheduler  # noqa: E402

CHALLENGE_BODY = '<html><script id="anubis_challenge">{}</script></html>'


def _client(**kwargs) -> VCPediaClient:
    return VCPediaClient(
        interval=0.0, logger=logging.getLogger("test-safe-defaults"), max_retries=2, **kwargs
    )


def test_plugin_crawler_defaults_are_conservative():
    plug = _MOD.create_plugin()
    plug.set_plugin_config({})
    crawler = plug.config.crawler
    assert crawler.probe_enabled is False, "自动联网功能不能默认开启"
    assert crawler.probe_interval_hours == 168.0
    assert crawler.probe_daily_request_budget == 600
    assert crawler.anubis_mode == "passive", "公告后默认不再自动解题"


def test_probe_scheduler_default_interval_is_168h():
    sched = ProbeScheduler(lambda: None, logging.getLogger("test-safe-defaults"))
    assert sched.interval_hours == 168.0
    delay = sched._next_delay(0.0)
    assert 168 * 3600 - 40 * 60 <= delay <= 168 * 3600 + 40 * 60


def test_client_default_is_passive_and_normal_request_does_not_solve(monkeypatch):
    client = _client()
    assert client.anubis_mode == "passive"
    solved: list = []
    monkeypatch.setattr(client, "solve_challenge", lambda: solved.append(1) or True)
    monkeypatch.setattr(
        client, "_raw_get", lambda url, headers=None, data=None, timeout=None: (200, "OK", url, {})
    )
    assert client.get("https://x/api.php") == "OK"
    assert solved == [], "passive 模式正常 200 请求不应触碰解题"


def test_passive_on_challenge_errors_without_solving(monkeypatch):
    client = _client()
    monkeypatch.setattr(client_mod.time, "sleep", lambda seconds: None)
    calls = {"n": 0}

    def fake_raw(url, headers=None, data=None, timeout=None):
        calls["n"] += 1
        return 403, CHALLENGE_BODY, url, {}

    monkeypatch.setattr(client, "_raw_get", fake_raw)
    with pytest.raises(VCPediaError) as exc:
        client.get("https://x/api.php")
    assert "禁止自动解题" in str(exc.value)
    assert calls["n"] == client.max_retries, "只按普通重试次数发业务请求，不能去解题首页"


def test_auto_mode_still_does_not_pre_solve():
    """auto 仍是「不预解」：只是显式配置后遇挑战才解。"""
    client = _client(anubis_mode="auto")
    assert client.anubis_mode == "auto"
    client._ensure_auth()  # 不应抛错、不应发请求


def test_passive_ensure_auth_force_rejects():
    client = _client()
    client._ensure_auth()  # 非强制：直接放行发请求
    with pytest.raises(AnubisError):
        client._ensure_auth(force=True)

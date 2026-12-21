# -*- coding: utf-8 -*-
"""v2.24.2 回归：同步后自动标注的两处修复。

1. **WebUI 触发同步不标注**：`_sync_stream=""`（页面没有群会话）时，
   `_annotate_after_sync_report` 以前被关在 `if stream:` 里整个跳过，
   页面点「开始增量同步」永远不自动标注。现在必须照常标注，
   且回执写进任务摘要（`stats.emotion_note`）、不往空 stream 发消息。
2. **看板待标注被截断**：`lyrics.stats.emotion_pending` 以前是
   `len(pending_emotions(limit=_ROWS_MAX))`，待标注超过 200 永远显示 200。
   现在必须是真实计数。
"""

import asyncio
import importlib
import logging
import pathlib
import sys
import time

_PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(_PLUGIN_DIR), str(_PLUGIN_DIR.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_MOD = importlib.import_module(_PLUGIN_DIR.name)
if not hasattr(_MOD, "create_plugin"):
    _MOD = importlib.import_module(f"{_PLUGIN_DIR.name}.plugin")

from vcpedia_store import SongStore  # noqa: E402
from vcpedia_sync import SyncStats  # noqa: E402


class _FakeLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def generate(self, prompt, **kwargs):
        self.calls += 1
        return {"success": True, "response": '{"emotion_tags":["温柔"]}'}


class _FakeSend:
    def __init__(self, sink: list) -> None:
        self.sink = sink

    async def text(self, message, stream_id="", **kwargs):
        self.sink.append((message, stream_id))


class _Ctx:
    def __init__(self) -> None:
        self.logger = logging.getLogger("test-emotion-annotation")
        self.llm = _FakeLLM()
        self.sent: list = []
        self.send = _FakeSend(self.sent)


class _FakeSyncer:
    def __init__(self) -> None:
        self.calls: list = []

    def run(self, categories, depth, limit, refresh, mode="sync"):
        self.calls.append((categories, depth, limit, refresh, mode))
        return SyncStats(
            total=1, added=1, processed=1, probed=1, changed=1, finished_at=time.time()
        )


def _plugin(tmp_path, songs=()):
    plug = _MOD.create_plugin()
    plug.set_plugin_config({})
    plug._ctx = _Ctx()
    plug._store = SongStore(tmp_path / "vcpedia_songs.db")
    plug._store.count()  # 触发建表
    for name, lyrics in songs:
        plug._store.upsert({"name": name, "lyrics": lyrics})
    plug.config.plugin.enabled = True
    plug.config.crawler.allow_sync_command = True
    plug.config.emotion.annotate_on_sync = True
    plug.config.emotion.annotate_on_sync_limit = 30
    plug._sync_task = None
    plug._sync_stats = None
    plug._webui_task_kind = ""
    plug._refetch_stop = False
    return plug


def _wire_fake_sync(plug, monkeypatch):
    syncer = _FakeSyncer()
    monkeypatch.setattr(plug, "_get_syncer", lambda: syncer)

    async def _noop_after(stats):
        return ""

    monkeypatch.setattr(plug, "_vcpedia_after_sync", _noop_after)
    return syncer


def test_webui_sync_without_stream_still_annotates(tmp_path, monkeypatch):
    """页面触发同步（stream 为空）也要跑自动标注，回执进摘要、不发群消息。"""
    plug = _plugin(tmp_path, [("甲", "第一首的歌词"), ("乙", "第二首的歌词")])
    syncer = _wire_fake_sync(plug, monkeypatch)
    plug._sync_stream = ""  # WebUI 触发：没有群会话

    asyncio.run(plug._run_sync(5))

    assert len(syncer.calls) == 1, "同步本身要正常跑完"
    assert plug._ctx.llm.calls == 2, "stream 为空也必须逐首调用标注"
    assert plug._store.emotion_stats()["annotated"] == 2
    assert plug._ctx.sent == [], "没有群会话时不能往空 stream 发消息"
    summary = plug._webui_task_state()["summary"]
    assert "顺带完成 2/2 首情绪标注" in summary, "页面摘要里要看得到标注回执"


def test_qq_sync_keeps_group_receipt(tmp_path, monkeypatch):
    """QQ 命令触发（stream 非空）仍按原样发两条：同步结果 + 标注回执。"""
    plug = _plugin(tmp_path, [("甲", "第一首的歌词")])
    _wire_fake_sync(plug, monkeypatch)
    plug._sync_stream = "group:123"

    asyncio.run(plug._run_sync(5))

    texts = [message for message, _ in plug._ctx.sent]
    assert any("同步完成" in t for t in texts)
    assert any("顺带完成 1/1 首情绪标注" in t for t in texts)
    assert plug._store.emotion_stats()["annotated"] == 1


def test_stats_pending_emotions_is_real_count(tmp_path):
    """待标注超过 200 时，看板必须显示真实数而不是被 _ROWS_MAX 截断成 200。"""
    plug = _plugin(tmp_path)
    for i in range(205):
        plug._store.upsert({"name": f"测试曲{i:03d}", "lyrics": "一句歌词"})

    stats = asyncio.run(plug.api_stats())
    assert stats["emotion_annotated"] == 0
    assert stats["emotion_pending"] == 205, "不能被 200 截断"

    first = plug._store.pending_emotions(limit=1, newest_first=True)[0]
    plug._store.mark_emotion(first["safe_name"], ["温柔"])
    assert asyncio.run(plug.api_stats())["emotion_pending"] == 204


def test_probe_once_rebuilds_index_and_annotates(tmp_path, monkeypatch):
    """v2.24.3：后台自动探测跑完也要重建识别词库 + 自动标注，且不发群消息。"""
    plug = _plugin(tmp_path, [("甲", "第一首的歌词"), ("乙", "第二首的歌词")])
    syncer = _wire_fake_sync(plug, monkeypatch)
    rebuilt: list = []

    async def _after(stats):
        rebuilt.append(stats.added)
        return "已重建识别词库，新增 1 首可被直接识别"

    monkeypatch.setattr(plug, "_vcpedia_after_sync", _after)

    async def _scenario():
        # 生产里由 ProbeScheduler 用 asyncio.to_thread 丢进工作线程；
        # _probe_once 依赖主循环来跑收尾协程，所以这里同样从线程里调。
        plug._probe_loop = asyncio.get_running_loop()
        await asyncio.to_thread(plug._probe_once)

    asyncio.run(_scenario())

    assert len(syncer.calls) == 1 and syncer.calls[0][4] == "probe"
    assert rebuilt == [1], "探测入库后必须重建识别词库"
    assert plug._ctx.llm.calls == 2, "探测入库后必须自动标注"
    assert plug._store.emotion_stats()["annotated"] == 2
    assert plug._ctx.sent == [], "自动探测没有群会话，不能发任何消息"
    assert "顺带完成 2/2 首情绪标注" in plug._sync_stats.summary()


def test_probe_after_sync_skips_without_loop(tmp_path, monkeypatch):
    """没有事件循环时收尾只记日志跳过，不抛异常拖垮探测结果。"""
    plug = _plugin(tmp_path, [("甲", "一句歌词")])
    plug._probe_loop = None
    plug._probe_after_sync(SyncStats(added=1, finished_at=time.time()))
    assert plug._ctx.llm.calls == 0

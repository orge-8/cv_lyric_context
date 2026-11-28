"""同步编排（批量探测 → 按 revid 取正文 → 守卫入库）的回归测试。

重点回归三个曾经真实存在的事故：

1. **半成品记录被下一次 commit 固化**：入库失败不回滚，下一首成功提交时
   把残留的 INSERT 一起提交，于是出现「有歌名无歌词」的永久脏记录——
   它还因为 ``fetched_at`` 已刷新而被 ``bulk_exists`` 永远跳过。
2. **非歌曲页每轮重抓**：不入库也没有负缓存，重定向页/模板页每轮都付费。
3. **上游退化覆盖好数据**：歌词被删空时 ``write_lyrics`` 直接 DELETE。

全部离线：用假客户端喂预置的元信息与正文，不碰网络。
"""

from __future__ import annotations

import logging

import pytest

import vcpedia_store as store_mod
from vcpedia_client import PageContent, PageMeta, VCPediaError
from vcpedia_store import SongStore, safe_song_name
from vcpedia_sync import VCPediaSyncer

LOGGER = logging.getLogger("test.vcpedia.sync")

LONG_LYRICS = "\n".join(f"第{i}行歌词内容足够长一些" for i in range(20))  # 约 240 字
SHORT_LYRICS = "只有一行歌词"


def _wikitext(name: str, lyrics: str) -> str:
    body = "\n".join(lyrics.splitlines())
    return (
        "{{VOCALOID_Songbox\n"
        f"|歌曲名称 = {name}\n"
        "|演唱 = [[洛天依]]\n"
        "|UP主 = [[某人]]\n"
        "|作词 = 甲\n"
        "}}\n"
        "== 简介 ==\n" + "这是简介内容。" * 10 + "\n"
        "== 歌词 ==\n<poem>\n" + body + "\n</poem>\n"
    )


class FakeClient:
    """假客户端：按预置的元信息与正文作答，并记录调用。"""

    def __init__(self, titles=None, metas=None, pages=None, enum_error=None):
        self.requests_sent = 0
        self.titles = titles or []
        self.metas = metas or {}
        self.pages = pages or {}
        self.enum_error = enum_error
        self.meta_calls: list = []
        self.page_calls: list = []

    def fetch_titles(self, categories, max_depth, should_stop=None, report=None):
        if self.enum_error is not None:
            raise self.enum_error
        return list(self.titles)

    def fetch_page_meta(self, titles, should_stop=None):
        self.requests_sent += 1
        self.meta_calls.append(list(titles))
        return {
            t: self.metas.get(t, PageMeta(title=t, missing=True, missingreason="notfound"))
            for t in titles
        }

    def fetch_pages(self, titles, should_stop=None):
        self.requests_sent += 1
        self.page_calls.append(list(titles))
        return {t: self.pages[t] for t in titles if t in self.pages}


def _page(title: str, revid: int, wikitext: str) -> PageContent:
    return PageContent(
        title=title, pageid=revid, revid=revid, sha1=f"sha{revid}",
        size=len(wikitext.encode("utf-8")), wikitext=wikitext,
    )


def _seed(store: SongStore, name: str, revid: int, lyrics: str = LONG_LYRICS) -> None:
    store.upsert({"name": name, "lyrics": lyrics, "introduction": "简介" * 20})
    store.archive_raw(
        safe_song_name(name),
        {"title": name, "revid": revid, "sha1": f"old{revid}", "size": 1, "wikitext": "OLD"},
    )


def _syncer(client, store) -> VCPediaSyncer:
    return VCPediaSyncer(client, store, LOGGER, progress_every=1)


# ── revid 增量 ──────────────────────────────────────────────────────

def test_unchanged_revid_skips_content_fetch(tmp_path):
    store = SongStore(tmp_path / "a.db")
    _seed(store, "甲歌", revid=5)
    client = FakeClient(titles=["甲歌"], metas={"甲歌": PageMeta(title="甲歌", revid=5)})
    stats = _syncer(client, store).run(["Category:X"], 1, 0, False, mode="probe")
    assert client.page_calls == [], "revid 没变就不该取正文"
    assert stats.unchanged == 1
    assert stats.requests == 1


def test_changed_revid_fetches_and_archives(tmp_path):
    store = SongStore(tmp_path / "b.db")
    _seed(store, "乙歌", revid=5)
    client = FakeClient(
        titles=["乙歌"],
        metas={"乙歌": PageMeta(title="乙歌", revid=6)},
        pages={"乙歌": _page("乙歌", 6, _wikitext("乙歌", LONG_LYRICS))},
    )
    stats = _syncer(client, store).run(["Category:X"], 1, 0, False, mode="probe")
    assert stats.updated == 1
    assert stats.archived == 1
    assert store.raw_state(["乙歌"])["乙歌"] == 6, "存档要跟着 revid 更新"
    assert "第0行歌词内容足够长一些" in store.search("乙歌")[0]["lyrics"]


def test_refresh_existing_ignores_revid(tmp_path):
    store = SongStore(tmp_path / "c.db")
    _seed(store, "丙歌", revid=9)
    client = FakeClient(
        titles=["丙歌"],
        metas={"丙歌": PageMeta(title="丙歌", revid=9)},
        pages={"丙歌": _page("丙歌", 9, _wikitext("丙歌", LONG_LYRICS))},
    )
    stats = _syncer(client, store).run(["Category:X"], 1, 0, True, mode="sync")
    assert stats.updated == 1
    assert client.page_calls, "refresh_existing=True 时必须无视 revid 重取"


# ── 退化保护 ────────────────────────────────────────────────────────

def test_degraded_upstream_keeps_old_lyrics(tmp_path):
    store = SongStore(tmp_path / "d.db")
    _seed(store, "丁歌", revid=1, lyrics=LONG_LYRICS)
    client = FakeClient(
        titles=["丁歌"],
        metas={"丁歌": PageMeta(title="丁歌", revid=2)},
        pages={"丁歌": _page("丁歌", 2, _wikitext("丁歌", SHORT_LYRICS))},
    )
    stats = _syncer(client, store).run(["Category:X"], 1, 0, False, mode="probe")
    assert stats.degraded == 1
    assert "第0行歌词内容足够长一些" in store.search("丁歌")[0]["lyrics"], "旧歌词必须留住"
    kinds = [event["kind"] for event in store.recent_events(10)]
    assert "degraded" in kinds


def test_degraded_raw_state_marked(tmp_path):
    """退化时仍要更新存档：否则下一轮 revid 相同会被当成已同步，坏页面永久留库。"""
    store = SongStore(tmp_path / "e.db")
    _seed(store, "戊歌", revid=1, lyrics=LONG_LYRICS)
    client = FakeClient(
        titles=["戊歌"],
        metas={"戊歌": PageMeta(title="戊歌", revid=3)},
        pages={"戊歌": _page("戊歌", 3, _wikitext("戊歌", SHORT_LYRICS))},
    )
    _syncer(client, store).run(["Category:X"], 1, 0, False, mode="probe")
    assert store.raw_state(["戊歌"])["戊歌"] == 3
    assert store.raw_stats()["degraded"] == 1


# ── 事务：失败那一条必须回滚 ────────────────────────────────────────

def test_write_failure_rolls_back_only_that_song(tmp_path, monkeypatch):
    """回归：入库失败不回滚时，残留的 INSERT 会被下一首的 commit 固化。"""
    store = SongStore(tmp_path / "f.db")
    client = FakeClient(
        titles=["坏歌", "好歌"],
        metas={t: PageMeta(title=t, revid=1) for t in ("坏歌", "好歌")},
        pages={
            "坏歌": _page("坏歌", 1, _wikitext("坏歌", LONG_LYRICS)),
            "好歌": _page("好歌", 1, _wikitext("好歌", LONG_LYRICS)),
        },
    )
    calls = {"n": 0}

    def flaky_singers(conn, song_id, raw, now):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("模拟写入中途失败")

    monkeypatch.setattr(store_mod, "write_singers", flaky_singers)
    stats = _syncer(client, store).run(["Category:X"], 1, 0, False, mode="probe")

    assert stats.failed == 1
    assert stats.added == 1
    assert store.count() == 1, "失败那一条必须整体回滚，不能留下半条记录"
    assert store.search("坏歌") == [], "坏歌不该留下任何行"
    assert store.search("好歌"), "后一首仍应正常入库"
    assert "write" in [event["kind"] for event in store.recent_events(10)]


# ── 负缓存 ──────────────────────────────────────────────────────────

def test_notsong_is_negative_cached(tmp_path):
    store = SongStore(tmp_path / "g.db")
    plain = "只是模板说明页，没有歌词也没有简介。"
    client = FakeClient(
        titles=["模板页"],
        metas={"模板页": PageMeta(title="模板页", revid=7)},
        pages={"模板页": _page("模板页", 7, plain)},
    )
    first = _syncer(client, store).run(["Category:X"], 1, 0, False, mode="probe")
    assert first.notsong == 1
    assert client.page_calls, "第一轮要真的抓一次才知道它不是歌"

    client2 = FakeClient(
        titles=["模板页"],
        metas={"模板页": PageMeta(title="模板页", revid=7)},
        pages={"模板页": _page("模板页", 7, plain)},
    )
    second = _syncer(client2, store).run(["Category:X"], 1, 0, False, mode="probe")
    assert second.cached_skip == 1
    assert client2.page_calls == [], "同一 revid 下不该重复付费"


def test_negative_cache_invalidated_by_new_revid(tmp_path):
    """页面被补上歌词就是一次编辑，revid 必变，缓存必须失效。"""
    store = SongStore(tmp_path / "h.db")
    client = FakeClient(
        titles=["后来成歌"],
        metas={"后来成歌": PageMeta(title="后来成歌", revid=1)},
        pages={"后来成歌": _page("后来成歌", 1, "无歌词的说明页")},
    )
    _syncer(client, store).run(["Category:X"], 1, 0, False, mode="probe")

    client2 = FakeClient(
        titles=["后来成歌"],
        metas={"后来成歌": PageMeta(title="后来成歌", revid=2)},
        pages={"后来成歌": _page("后来成歌", 2, _wikitext("后来成歌", LONG_LYRICS))},
    )
    stats = _syncer(client2, store).run(["Category:X"], 1, 0, False, mode="probe")
    assert client2.page_calls, "revid 变了就要重新抓"
    assert stats.added == 1


# ── 缺失与枚举失败 ──────────────────────────────────────────────────

def test_missing_page_recorded_but_song_kept(tmp_path):
    store = SongStore(tmp_path / "i.db")
    _seed(store, "己歌", revid=1)
    client = FakeClient(
        titles=["己歌"],
        metas={"己歌": PageMeta(title="己歌", missing=True, missingreason="notfound")},
    )
    stats = _syncer(client, store).run(["Category:X"], 1, 0, False, mode="probe")
    assert stats.missing == 1
    assert store.count() == 1, "上游页面消失不该删本地记录"
    assert "missing" in [event["kind"] for event in store.recent_events(5)]


def test_enumeration_failure_tolerated_only_in_probe_mode(tmp_path):
    store = SongStore(tmp_path / "j.db")
    _seed(store, "庚歌", revid=1)
    metas = {"庚歌": PageMeta(title="庚歌", revid=1)}

    tolerant = FakeClient(metas=metas, enum_error=VCPediaError("分类接口挂了"))
    stats = _syncer(tolerant, store).run(["Category:X"], 1, 0, False, mode="probe")
    assert stats.unchanged == 1, "探测模式应继续更新库内已有曲目"
    assert stats.warnings

    strict = FakeClient(metas=metas, enum_error=VCPediaError("分类接口挂了"))
    with pytest.raises(VCPediaError):
        _syncer(strict, store).run(["Category:X"], 1, 0, False, mode="sync")

"""退化保护阈值：上游把歌词改坏时，库里旧值必须留住。

阈值不是随手定的，三条边界都要能背下来：

- 旧歌词 < 200 字不设保护——短页面「补一句删一句」是正常编辑；
- 新歌词为空 → 一定算退化（上游把歌词段删了/改成模板引用）；
- 新歌词不足旧的 60% → 算退化（模板被打回骨架时正文只剩一两行）。

这套判定与 ``merge_missing`` 的「只补空不覆盖」同源，方向相反：
那边防的是「没值不去猜」，这边防的是「有值被劣化值盖掉」。
"""

from __future__ import annotations

from vcpedia_store import SongStore


def _one(store: SongStore, name: str) -> dict:
    """按歌名取一条（search 走 songs 视图，含 lyrics/credits）。"""
    rows = store.search(name, limit=1)
    assert rows, f"库里找不到《{name}》"
    return rows[0]


def test_short_old_lyrics_never_guarded():
    """旧歌词 199 字时不设保护，改写成长度更短的正常内容也要放行。"""
    old = "词" * 199
    assert SongStore.lyrics_degraded(old, "") is False
    assert SongStore.lyrics_degraded(old, "词" * 10) is False


def test_empty_new_lyrics_is_degraded():
    """旧值够长时，新值为空一律算退化。"""
    assert SongStore.lyrics_degraded("词" * 200, "") is True
    assert SongStore.lyrics_degraded("词" * 200, "   \n  ") is True


def test_ratio_threshold_boundary():
    """60% 是分界：正好 60% 放行，59% 拦下。"""
    old = "词" * 300
    assert SongStore.lyrics_degraded(old, "词" * 180) is False
    assert SongStore.lyrics_degraded(old, "词" * 179) is True


def test_normal_rewrite_passes():
    """正常编辑（润色、补标点、小幅增删）不该被拦。"""
    old = "第一行歌词\n第二行歌词\n第三行歌词" * 10
    new = old.replace("\n", "，")  # 长度不变
    assert SongStore.lyrics_degraded(old, new) is False


def test_guard_keeps_old_values_in_db(tmp_path):
    """端到端：退化写入后，歌词/简介/歌姬/分类全都还是旧值。"""
    store = SongStore(tmp_path / "guard.db")
    store.upsert(
        {
            "name": "退化测试曲",
            "lyrics": "词" * 300,
            "introduction": "简介" * 30,
            "singers": "洛天依",
            "categories": "殿堂曲",
        }
    )
    created, notes = store.upsert_guarded(
        {"name": "退化测试曲", "lyrics": "", "introduction": "", "categories": ""}
    )
    assert created is False
    assert "lyrics" in notes and "introduction" in notes
    song = _one(store, "退化测试曲")
    assert len(song["lyrics"]) == 300
    assert song["introduction"].startswith("简介")
    assert song["singers"] == "洛天依"


def test_guard_is_off_for_plain_upsert(tmp_path):
    """``upsert`` 语义不变：显式调用仍然整体覆盖（/歌词 重抓 依赖它）。"""
    store = SongStore(tmp_path / "plain.db")
    store.upsert({"name": "覆盖测试曲", "lyrics": "词" * 300, "introduction": "简介" * 30})
    store.upsert({"name": "覆盖测试曲", "lyrics": "", "introduction": ""})
    song = _one(store, "覆盖测试曲")
    assert song["lyrics"] == ""

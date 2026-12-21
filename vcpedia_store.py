"""歌曲库持久化：SQLite 存储与检索。

结构见 vcpedia_schema.py：底层是规范化实体（song / artist / singer / lyrics /
tag / ...），对上暴露一个名为 ``songs`` 的**兼容视图**（列名与顺序复刻旧版 21
列单表），因此调用方无感。

每次操作开新连接，避免后台同步线程与主线程共享连接（sqlite3 默认
check_same_thread=True，跨线程复用会抛 ProgrammingError）。

写入一律走本模块的显式方法，不经过视图：视图只读 —— 若让 ``UPDATE songs``
反写关系表，重建 song_singer 会把单独存放的 engine 抹掉。
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

from vcpedia_merge import (
    candidate_names,
    is_empty,
    is_version_name,
    merge_fields,
)
from vcpedia_schema import (
    CONTENT_ROLE_CODES,
    EMOTION_SEPARATOR,
    ROLE_DEFS,
    TAG_KIND_CATEGORY,
    TAG_KIND_EMOTION,
    ensure_schema,
    record_revision,
    safe_song_name,
    split_multi,
    write_annotation,
    write_credits,
    write_lyrics,
    write_singers,
    write_tags,
)

__all__ = ["SongStore", "EMOTION_TAGS", "EMOTION_SEPARATOR", "safe_song_name"]

# 情绪标签白名单（固定 7 个，见 annotate_emotions.py 的标注 prompt）
EMOTION_TAGS = ("甜美", "温柔", "积极", "帅气", "搞怪", "伤感", "愤怒")

#: 视图里主歌词的筛选条件（language='zh' 且非翻译），多处复用。
_MAIN_LYRICS_JOIN = (
    "JOIN lyrics l ON l.song_id = s.id AND l.language = 'zh' AND l.is_translated = 0"
)
_HAS_LYRICS = "TRIM(l.plain_text) != ''"
_NO_EMOTION = (
    "NOT EXISTS (SELECT 1 FROM song_tag st JOIN tag t ON t.id = st.tag_id "
    "WHERE st.song_id = s.id AND t.kind = 'emotion')"
)
_EMOTION_JOIN = (
    "JOIN song_tag st ON st.song_id = s.id "
    "JOIN tag t ON t.id = st.tag_id AND t.kind = 'emotion'"
)
_SINGERS_SUBQUERY = (
    "COALESCE((SELECT group_concat(si.name, '、' ORDER BY ss.position, ss.id) "
    "FROM song_singer ss JOIN singer si ON si.id = ss.singer_id "
    "WHERE ss.song_id = s.id AND si.deleted_at IS NULL), '')"
)
_EMOTION_SUBQUERY = (
    # song_tag 是无 id 列的联结表（主键 song_id+tag_id），排序只能用 t.id 兜底
    "COALESCE((SELECT group_concat(t.name, '|' ORDER BY st.position, t.id) "
    "FROM song_tag st JOIN tag t ON t.id = st.tag_id "
    "WHERE st.song_id = s.id AND t.kind = 'emotion'), '')"
)


def _escape_like(text: str) -> str:
    """转义 LIKE 通配符，配合 SQL 里的 ESCAPE '\\' 使用。

    搜索关键词直接来自聊天消息：不转义时 `%` 匹配任意串、`_` 匹配任意单字，
    「/歌词 搜索 %」会一次捞出整个曲库。
    """
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def _coerce_year(value: Any) -> Optional[int]:
    """年份归一：接受 int 与纯数字字符串，其余为 None（与旧版行为一致）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _coerce_aid(value: Any) -> Optional[int]:
    """B站 aid 归一化为正整数；无法识别返回 None。

    不抛异常：单首脏数据不该中断整批同步（与 `_coerce_year` 同一原则）。
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


# ── 歌名匹配（供跨插件按歌名查 B站标识）─────────────────────────────
#
# 真实曲库里歌名形态很杂（3412 首样本统计）：
#   - 大小写混杂：`a fairy of dreams` / `ADVENTURE` / `Aloud`；
#   - 带括号补充：`Binary Life(二元生命)` / `九尾妖狐(PoKeR)` / `10（From bottom to the top）`
#     —— 占 1%（20/3412）；
#   - 点歌侧传来的常是「歌名 歌手」整串（`普通DISCO 洛天依`）。
#
# 而 `safe_song_name` **不转小写**，只做精确匹配的话「普通disco」命中不了
# 「普通DISCO」。这里按「精确 → 忽略大小写 → 去括号 → 剥尾部 token」逐级放宽，
# **每一级都要求唯一命中**：多候选不猜，返回空让调用方回退平台搜索。
# 宁可回退，也不能放错版本——这是与 search_rank.py 同一条纪律。

logger = logging.getLogger(__name__)

#: 只剥「末尾完整括号段」：`9(:D` 这种没有配对的括号不动
_RE_BRACKET_TAIL = re.compile(r"[\(（][^\(（\)）]*[\)）]\s*$")

#: 精确 / 忽略大小写匹配（`COLLATE NOCASE` 只对 ASCII 有效，中文无大小写，无害）。
#: 注意：**不要把这些条件并成一个 OR**——真机库里 `Say No` 与 `SAY NO!` 的
#: 归一化键相同，并起来查 `SAY NO!` 会命中两条而被判成歧义。逐层查，
#: 精确命中优先（见 `_lookup_song_rows`）。
_SELECT_SONG = "SELECT id, name, bilibili_aid, bilibili_bvid FROM song WHERE deleted_at IS NULL AND ("
_BASE_SQL = (
    _SELECT_SONG + " name LIKE ? ESCAPE '\\'"
    ") ORDER BY id"
)


def _strip_trailing_brackets(text: str) -> str:
    """剥掉歌名末尾的括号补充：`Binary Life(二元生命)` → `Binary Life`。"""
    return _RE_BRACKET_TAIL.sub("", str(text or "")).strip()


def _lookup_song_rows(conn: sqlite3.Connection, query: str) -> tuple[List[sqlite3.Row], str]:
    """按歌名逐层匹配，返回 (候选行, 命中层级)。

    **必须分层**，不能把所有条件并成一个 OR：真机库（7753 首）里同时存在
    `Say No` 与 `SAY NO!`，两者的归一化键都是 `SAY NO`(NOCASE)。并成一个 OR
    时查 `SAY NO!` 会命中两条 → 被判成歧义而拒绝，可用户输入的**完全等于**
    其中一条。分层后精确命中优先，只有同一层内出现多候选才算歧义。

    层级（由严到宽，命中即返回）：
        1. `name` 完全相等；
        2. `safe_name` 完全相等（忽略标点）；
        3. `name` / `safe_name` 忽略大小写；
        4. 去末尾括号补充（双向）。
    """
    text = str(query or "").strip()
    if not text:
        return [], ""
    safe = safe_song_name(text)

    rows = conn.execute(_SELECT_SONG + " name = ?) ORDER BY id", (text,)).fetchall()
    if rows:
        return list(rows), "exact"

    if safe:
        rows = conn.execute(
            _SELECT_SONG + " safe_name = ?) ORDER BY id", (safe,)
        ).fetchall()
        if rows:
            return list(rows), "exact"

    rows = conn.execute(
        _SELECT_SONG + " name = ? COLLATE NOCASE OR safe_name = ? COLLATE NOCASE) ORDER BY id",
        (text, safe),
    ).fetchall()
    if rows:
        return list(rows), "exact"

    # 基名：查询自带括号补充时剥掉它，否则**查询本身就是基名**——
    # 后者不能跳过，否则「库里叫 `Binary Life(二元生命)`、用户点 `Binary Life`」
    # 这种最常见的形态永远命不中。
    base = _strip_trailing_brackets(text) or text
    if base != text:
        # 反向：查询带括号补充、库里存的是基名
        base_safe = safe_song_name(base)
        rows = conn.execute(
            _SELECT_SONG
            + " name = ? OR name = ? COLLATE NOCASE OR safe_name = ? COLLATE NOCASE) ORDER BY id",
            (base, base, base_safe),
        ).fetchall()
        if rows:
            return list(rows), "base"
    # 正向：库里是「基名 + 括号」。LIKE 前缀只做粗筛，再用「剥括号后必须等于基名」
    # 精筛——否则 `Binary Life` 会把 `Binary Life 2` 这类无关项也捞进来。
    rows = conn.execute(_BASE_SQL, (_escape_like(base) + "%",)).fetchall()
    matched = [row for row in rows if _strip_trailing_brackets(row["name"]) == base]
    return matched, "base" if matched else ""


class SongStore:
    """歌曲库读写。

    首次打开旧库（``songs`` 还是实体表）时会自动迁移到规范化结构，旧表改名为
    ``songs_legacy_v1`` 保留；迁移统计放在 :attr:`migration_stats`。
    """

    EMOTION_SEPARATOR = EMOTION_SEPARATOR

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.migration_stats: Optional[dict] = None
        with self._session() as conn:
            self.migration_stats = ensure_schema(conn)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """一次操作一个连接，退出时**必定关闭**。

        不能直接用 `with sqlite3.connect(...)`：Python 的 `Connection.__exit__`
        只提交/回滚事务，**不关闭连接**。生产表现是句柄缓慢累积；Windows 上更
        直接——未关闭的连接持有文件锁，库文件无法被替换或删除，全量重抓上万词条
        时尤其明显（`tests/test_vcpedia_bilibili.py` 的临时目录清理即因此失败）。

        提交/回滚语义与原写法一致：正常退出 commit，异常 rollback 后重抛。
        """
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _resolve_song_id(self, conn: sqlite3.Connection, name: str) -> Optional[int]:
        """按歌名或归一化歌名定位歌曲 id（与 get() 的匹配顺序一致）。"""
        row = conn.execute(
            "SELECT id FROM song WHERE (name = ? OR safe_name = ?) AND deleted_at IS NULL "
            "ORDER BY id LIMIT 1",
            (name, safe_song_name(name)),
        ).fetchone()
        return int(row["id"]) if row else None

    # ── 写入 ────────────────────────────────────────────────────

    def upsert(self, record: Dict[str, Any], conn: Optional[sqlite3.Connection] = None) -> bool:
        """写入/更新一首歌，返回 True 表示新增（False 表示已存在并更新）。

        传入 conn 时复用调用方的连接（批量同步用，见 open_writer），仍逐首提交，
        与逐次开连接的语义一致；不传则自开连接（默认）。

        与旧版语义一致：9 个创作者字段与歌姬每次整体覆盖（record 里缺失即视为
        清空），分类整体覆盖；情绪标签与 lyrics_checked_at 不受影响。
        """
        name = str(record.get("name") or "").strip()
        if not name:
            return False
        safe = safe_song_name(name)
        if not safe:
            return False
        if conn is not None:
            result, _ = self._write_song(conn, record, name, safe)
            conn.commit()
            return result
        with self._session() as own:
            result, _ = self._write_song(own, record, name, safe)
            return result

    def upsert_guarded(
        self,
        record: Dict[str, Any],
        conn: Optional[sqlite3.Connection] = None,
        raw: Optional[Dict[str, Any]] = None,
        safe_name: Optional[str] = None,
    ) -> tuple[bool, List[str]]:
        """自动同步专用：字段级退化保护 + 原文存档（与写入同一事务）。

        与 :meth:`upsert` 的唯一区别是**不允许把已有值改成更差的值**：上游把
        歌词删空、把模板打回骨架、把署名清掉时，保留旧值并返回退化字段名，
        由调用方记 ``fetch_log(kind='degraded')``。数据只会变好。

        ``safe_name`` 用于「探测标题已被清洗过」的场景：传已有记录的键，
        避免用标题重算键导致重复插入。
        """
        name = str(record.get("name") or "").strip()
        if not name:
            return False, []
        safe = safe_name or safe_song_name(name)
        if not safe:
            return False, []
        if conn is not None:
            created, notes = self._write_song(conn, record, name, safe, guard=True)
            if raw is not None:
                self._archive_raw(conn, safe, {**raw, "state": "degraded" if notes else "ok"})
            conn.commit()
            return created, notes
        with self._session() as own:
            created, notes = self._write_song(own, record, name, safe, guard=True)
            if raw is not None:
                self._archive_raw(own, safe, {**raw, "state": "degraded" if notes else "ok"})
            return created, notes

    #: 退化判定阈值。写死不进配置：这些值只该由代码逻辑决定，
    #: 让用户调它们只会把「数据被改坏」变成一个配置问题。
    GUARD_LYRICS_MIN_OLD = 200
    GUARD_LYRICS_RATIO = 0.6
    GUARD_INTRO_MIN_OLD = 40
    GUARD_CREDITS_MIN_OLD = 3

    @classmethod
    def lyrics_degraded(cls, old_text: str, new_text: str) -> bool:
        """新歌词是否明显比旧的差（空、或不足旧的 60%）。

        旧值短于 200 字时不设保护——短页面的正常改写（补一句、删一句）
        不该被拦；而「模板被打回骨架」时正文只剩一两行，一定命中。
        """
        old_len = len((old_text or "").strip())
        if old_len < cls.GUARD_LYRICS_MIN_OLD:
            return False
        new_len = len((new_text or "").strip())
        return new_len == 0 or new_len < old_len * cls.GUARD_LYRICS_RATIO

    @classmethod
    def _write_song(
        cls,
        conn: sqlite3.Connection,
        record: Dict[str, Any],
        name: str,
        safe: str,
        guard: bool = False,
    ) -> tuple[bool, List[str]]:
        """把一条记录落到规范化表，返回 (是否新增, 退化字段名列表)。"""
        now = time.time()
        year = _coerce_year(record.get("year"))
        introduction = str(record.get("introduction") or "")
        lyrics = str(record.get("lyrics") or "")
        categories = split_multi(record.get("categories"))
        credits = {code: record.get(code) for code in CONTENT_ROLE_CODES}
        bili_aid = _coerce_aid(record.get("bilibili_aid"))
        bili_bvid = str(record.get("bilibili_bvid") or "").strip()

        row = conn.execute(
            "SELECT id, name, introduction, year, bilibili_aid, bilibili_bvid, fetched_at "
            "FROM song WHERE safe_name = ?",
            (safe,),
        ).fetchone()
        notes: List[str] = []
        skip_lyrics = skip_credits = skip_singers = skip_tags = False
        fetched_at = now
        if row is None:
            cur = conn.execute(
                "INSERT INTO song (name, safe_name, year, introduction, bilibili_aid, "
                "bilibili_bvid, fetched_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, safe, year, introduction, bili_aid, bili_bvid, now, now, now),
            )
            song_id = int(cur.lastrowid)
            created = True
        else:
            song_id = int(row["id"])
            created = False
            old_intro = str(row["introduction"] or "")
            if guard:
                old_lyrics_row = conn.execute(
                    "SELECT plain_text FROM lyrics WHERE song_id = ? "
                    "AND language = 'zh' AND is_translated = 0",
                    (song_id,),
                ).fetchone()
                old_lyrics = str(old_lyrics_row["plain_text"] or "") if old_lyrics_row else ""
                if cls.lyrics_degraded(old_lyrics, lyrics):
                    notes.append("lyrics")
                    lyrics = ""
                    skip_lyrics = True
                if (
                    len(old_intro.strip()) >= cls.GUARD_INTRO_MIN_OLD
                    and not introduction.strip()
                ):
                    notes.append("introduction")
                    introduction = old_intro
                old_credits = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM song_credit WHERE song_id = ?", (song_id,)
                    ).fetchone()[0]
                )
                if old_credits >= cls.GUARD_CREDITS_MIN_OLD and not any(
                    str(v or "").strip() for v in credits.values()
                ):
                    notes.append("credits")
                    skip_credits = True
                old_singers = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM song_singer WHERE song_id = ?", (song_id,)
                    ).fetchone()[0]
                )
                if old_singers and not str(record.get("singers") or "").strip():
                    notes.append("singers")
                    skip_singers = True
                old_tags = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM song_tag st JOIN tag t ON t.id = st.tag_id "
                        "WHERE st.song_id = ? AND t.kind = ?",
                        (song_id, TAG_KIND_CATEGORY),
                    ).fetchone()[0]
                )
                if old_tags and not categories:
                    notes.append("categories")
                    skip_tags = True
                if notes:
                    # 有退化发生时不动 fetched_at：它的语义是「最后一次成功抓取」，
                    # 否则下一轮会因 revid 相同而被当成已同步，退化页面永久留库。
                    fetched_at = float(row["fetched_at"] or 0)
            record_revision(conn, song_id, "name", row["name"], name, now)
            record_revision(conn, song_id, "year", row["year"], year, now)
            record_revision(conn, song_id, "introduction", row["introduction"], introduction, now)
            # B站标识是**单调累积**字段，与上面三个「整体覆盖」字段不同：
            # 页面模板改动、词条被改成消歧义页、解析器升级前的旧数据，都会让
            # 本次解析结果为空——但 BV 号本身不会变，不能因此把已采集的抹掉。
            keep_aid = bili_aid if bili_aid is not None else row["bilibili_aid"]
            keep_bvid = bili_bvid or str(row["bilibili_bvid"] or "")
            conn.execute(
                "UPDATE song SET name = ?, year = ?, introduction = ?, "
                "bilibili_aid = ?, bilibili_bvid = ?, fetched_at = ?, "
                "updated_at = ? WHERE id = ?",
                (name, year, introduction, keep_aid, keep_bvid, fetched_at, now, song_id),
            )

        if not skip_credits:
            write_credits(conn, song_id, credits, now)
        if not skip_singers:
            write_singers(conn, song_id, record.get("singers"), now)
        # 歌词改动的可追溯性由 lyrics.updated_at 承载，不进 song_revision：
        # 正文字段体积大，逐版存快照会让库迅速膨胀。
        if not skip_lyrics:
            write_lyrics(conn, song_id, lyrics, now, source="vcpedia")
        if not skip_tags:
            write_tags(conn, song_id, TAG_KIND_CATEGORY, categories, now)
        return created, notes

    #: 字段级补全可直接判空的标量列（v2.18.0）。
    _SCALAR_FILL_FIELDS = ("year", "introduction", "bilibili_aid", "bilibili_bvid")

    def merge_missing(
        self, record: Dict[str, Any], conn: Optional[sqlite3.Connection] = None
    ) -> Dict[str, Any]:
        """字段级补全入口（v2.18.0）：只补空、不覆盖、不猜歧义、不新增歌曲。

        与 :meth:`upsert` 的区别：``upsert`` 是单来源全量覆盖（record 里缺失即
        视为清空），供 VCPedia 全量同步使用；本方法是**多来源补全**入口，走
        ``_lookup_song_rows`` 的分层候选定位，唯一命中才写入，且每个字段只在
        库内为空时落值。归一化结果只用于生成候选，绝不当写入键——这是
        mohobot ``normalize.py`` / ``merge.py`` 的两条核心原则（MIT，见
        vcpedia_merge.py 与 CHANGELOG）。

        返回 ``status`` ∈ ``filled`` / ``unchanged`` / ``not_found`` /
        ``ambiguous`` / ``version_name`` / ``invalid``；``ambiguous`` 与
        ``version_name`` 一律不写库，交调用方决定。
        """
        name = str(record.get("name") or "").strip()
        if not name:
            return {
                "status": "invalid", "level": "", "filled": [], "conflicts": [],
                "candidates": [], "version_name": False,
            }
        if conn is not None:
            result = self._merge_missing_impl(conn, record, name)
            conn.commit()
            return result
        with self._session() as own:
            return self._merge_missing_impl(own, record, name)

    def _merge_missing_impl(
        self, conn: sqlite3.Connection, record: Dict[str, Any], name: str
    ) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "status": "unchanged", "level": "", "filled": [], "conflicts": [],
            "candidates": [], "version_name": is_version_name(name),
        }
        # 分层候选（精确 → safe_name → 忽略大小写 → 去括号），不是拿归一化键直接 UPDATE。
        rows, level = _lookup_song_rows(conn, name)
        result["level"] = level
        if not rows:
            result["status"] = "not_found"
            return result
        if len(rows) > 1:
            # 与 bilibili_ref 同一安全边界：同名不同歌，猜错就是补错歌，不猜。
            result["status"] = "ambiguous"
            result["candidates"] = [str(row["name"]) for row in rows[:5]]
            return result
        if result["version_name"] and level != "exact":
            # 「X(中文版)」通过去括号层命中「X」= 把两个版本合并，拒绝。
            result["status"] = "version_name"
            result["candidates"] = candidate_names(name)
            return result

        song_id = int(rows[0]["id"])
        row = conn.execute(
            "SELECT year, introduction, bilibili_aid, bilibili_bvid FROM song WHERE id = ?",
            (song_id,),
        ).fetchone()
        existing = {
            "year": row["year"],
            "introduction": row["introduction"],
            "bilibili_aid": row["bilibili_aid"],
            "bilibili_bvid": row["bilibili_bvid"],
        }
        incoming = {
            "year": _coerce_year(record.get("year")),
            "introduction": str(record.get("introduction") or ""),
            "bilibili_aid": _coerce_aid(record.get("bilibili_aid")),
            "bilibili_bvid": str(record.get("bilibili_bvid") or "").strip(),
        }
        outcome = merge_fields(existing, incoming, self._SCALAR_FILL_FIELDS)
        now = time.time()
        if outcome.filled:
            columns = ", ".join(f"{key} = ?" for key in outcome.filled)
            conn.execute(
                f"UPDATE song SET {columns}, fetched_at = ?, updated_at = ? WHERE id = ?",
                tuple(outcome.values[key] for key in outcome.filled) + (now, now, song_id),
            )
            for key in outcome.filled:
                record_revision(conn, song_id, key, existing[key], outcome.values[key], now)
        filled = list(outcome.filled)

        # 关系/正文类字段按「整块为空」补：write_* 是整体替换语义，库里已有值
        # 就完全不碰，避免抹掉 engine / voicebank / position 等细节。
        credits = {
            code: record.get(code) for code in CONTENT_ROLE_CODES
            if not is_empty(record.get(code))
        }
        has_credits = conn.execute(
            "SELECT 1 FROM song_credit WHERE song_id = ? LIMIT 1", (song_id,)
        ).fetchone()
        if not has_credits and credits:
            write_credits(conn, song_id, credits, now)
            filled.append("credits")
        if not conn.execute(
            "SELECT 1 FROM song_singer WHERE song_id = ? LIMIT 1", (song_id,)
        ).fetchone() and not is_empty(record.get("singers")):
            write_singers(conn, song_id, record.get("singers"), now)
            filled.append("singers")
        if not conn.execute(
            "SELECT 1 FROM lyrics WHERE song_id = ? AND is_translated = 0 "
            "AND TRIM(plain_text) != '' LIMIT 1", (song_id,),
        ).fetchone() and not is_empty(record.get("lyrics")):
            write_lyrics(conn, song_id, record.get("lyrics"), now, source="merge")
            filled.append("lyrics")
        categories = split_multi(record.get("categories"))
        has_category = conn.execute(
            "SELECT 1 FROM song_tag st JOIN tag t ON t.id = st.tag_id "
            "WHERE st.song_id = ? AND t.kind = ? LIMIT 1",
            (song_id, TAG_KIND_CATEGORY),
        ).fetchone()
        if not has_category and categories:
            write_tags(conn, song_id, TAG_KIND_CATEGORY, categories, now)
            filled.append("categories")

        result["status"] = "filled" if filled else "unchanged"
        result["filled"] = filled
        result["conflicts"] = list(outcome.conflicts)
        return result

    def open_writer(self) -> sqlite3.Connection:
        """给批量同步复用的写入连接（调用方负责 close）。

        同步几千首时避免逐首 connect/close；提交仍在 upsert 内逐首进行，
        /歌词 状态 里 count() 依旧能实时看到增长。
        """
        return self._connect()

    def bulk_exists(self, safe_names: Iterable[str]) -> set[str]:
        """批量判断哪些归一化歌名已在库中。"""
        keys = [k for k in safe_names if k]
        if not keys:
            return set()
        found: set[str] = set()
        with self._session() as conn:
            for i in range(0, len(keys), 500):
                chunk = keys[i:i + 500]
                placeholders = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"SELECT safe_name FROM songs WHERE safe_name IN ({placeholders})", chunk
                ).fetchall()
                found.update(str(r["safe_name"]) for r in rows)
        return found

    def mark_lyrics_checked(self, names: Iterable[str], checked_at: Optional[float] = None) -> int:
        """给「已确认无歌词」的条目打时间戳，返回更新行数。

        只用于抓取成功、但确认没有歌词的情况；网络失败的不打，下次仍会重试。
        """
        stamp = time.time() if checked_at is None else checked_at
        keys = [(stamp, safe_song_name(str(n))) for n in names if str(n or "").strip()]
        keys = [(stamp, safe) for stamp, safe in keys if safe]
        if not keys:
            return 0
        with self._session() as conn:
            cur = conn.executemany(
                "UPDATE song SET lyrics_checked_at = ? WHERE safe_name = ?", keys
            )
            return int(cur.rowcount)

    # ── 抓取链路：原文存档 / 事件流水 / 负缓存（v2.24.0） ─────────

    @staticmethod
    def _archive_raw(
        conn: sqlite3.Connection, safe: str, raw: Dict[str, Any]
    ) -> None:
        """写最新一版原文（zlib 压缩）。``wikitext`` 为空时保留上一版正文。"""
        now = time.time()
        text = str(raw.get("wikitext") or "")
        blob = zlib.compress(text.encode("utf-8"), 6) if text else None
        conn.execute(
            "INSERT INTO song_raw (safe_name, title, pageid, revid, api_sha1, size, "
            "wikitext, state, fetched_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(safe_name) DO UPDATE SET "
            "title = excluded.title, pageid = excluded.pageid, revid = excluded.revid, "
            "api_sha1 = excluded.api_sha1, size = excluded.size, "
            "wikitext = COALESCE(excluded.wikitext, song_raw.wikitext), "
            "state = excluded.state, fetched_at = excluded.fetched_at, "
            "updated_at = excluded.updated_at",
            (
                safe,
                str(raw.get("title") or ""),
                raw.get("pageid") or None,
                int(raw.get("revid") or 0),
                str(raw.get("sha1") or ""),
                int(raw.get("size") or 0),
                blob,
                str(raw.get("state") or "ok"),
                now,
                now,
            ),
        )

    def archive_raw(self, safe: str, raw: Dict[str, Any]) -> None:
        """单条原文存档（自开连接，供 /歌词 重抓 之类单点调用）。"""
        if not safe:
            return
        with self._session() as conn:
            self._archive_raw(conn, safe, raw)

    def raw_state(self, safe_names: Iterable[str]) -> Dict[str, int]:
        """批量取已存档记录的 revid（未存档的不出现在结果里）。"""
        keys = [k for k in safe_names if k]
        result: Dict[str, int] = {}
        if not keys:
            return result
        with self._session() as conn:
            for i in range(0, len(keys), 500):
                chunk = keys[i:i + 500]
                placeholders = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"SELECT safe_name, revid FROM song_raw WHERE safe_name IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    result[str(row["safe_name"])] = int(row["revid"] or 0)
        return result

    def probe_targets(self) -> List[tuple[str, str, int]]:
        """探测目标：(词条标题, 库内归一化键, 已知 revid)。

        标题优先取 ``song_raw.title``（上游原名），没有存档时退回 ``song.name``。
        返回库内键是为了让写回**用已有键**，避免「标题被清洗过 → 重算键 →
        插出第二条记录」。
        """
        with self._session() as conn:
            rows = conn.execute(
                "SELECT s.safe_name AS safe_name, "
                "COALESCE(NULLIF(r.title, ''), s.name) AS title, "
                "COALESCE(r.revid, 0) AS revid "
                "FROM song s LEFT JOIN song_raw r ON r.safe_name = s.safe_name "
                "WHERE s.deleted_at IS NULL ORDER BY s.id"
            ).fetchall()
        return [
            (str(r["title"] or ""), str(r["safe_name"] or ""), int(r["revid"] or 0))
            for r in rows
            if str(r["title"] or "").strip()
        ]

    def raw_stats(self) -> Dict[str, int]:
        """存档覆盖情况：总数 / 已存档 / 上游退化。"""
        with self._session() as conn:
            total = int(
                conn.execute("SELECT COUNT(*) FROM song WHERE deleted_at IS NULL").fetchone()[0]
            )
            archived = int(
                conn.execute(
                    "SELECT COUNT(*) FROM song_raw WHERE wikitext IS NOT NULL"
                ).fetchone()[0]
            )
            degraded = int(
                conn.execute(
                    "SELECT COUNT(*) FROM song_raw WHERE state = 'degraded'"
                ).fetchone()[0]
            )
        return {"total": total, "archived": archived, "degraded": degraded}

    # ── 事件流水 ────────────────────────────────────────────────

    def log_event(
        self,
        kind: str,
        title: str = "",
        detail: str = "",
        safe_name: str = "",
        attempt: int = 0,
    ) -> None:
        """记一条抓取事件。失败与上游退化都落库，供 /歌词 失败 读回。"""
        with self._session() as conn:
            conn.execute(
                "INSERT INTO fetch_log (kind, title, safe_name, detail, attempt, ts) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(kind or "other"),
                    str(title or ""),
                    str(safe_name or ""),
                    str(detail or "")[:500],
                    int(attempt or 0),
                    time.time(),
                ),
            )

    def recent_events(self, limit: int = 10) -> List[Dict[str, Any]]:
        """最近的事件（新的在前）。"""
        count = max(1, min(int(limit or 10), 100))
        with self._session() as conn:
            rows = conn.execute(
                "SELECT kind, title, safe_name, detail, attempt, ts FROM fetch_log "
                "ORDER BY id DESC LIMIT ?",
                (count,),
            ).fetchall()
        return [dict(row) for row in rows]

    def event_counts(self, since: float = 0.0) -> Dict[str, int]:
        """按 kind 统计事件数。"""
        with self._session() as conn:
            rows = conn.execute(
                "SELECT kind, COUNT(*) AS n FROM fetch_log WHERE ts >= ? GROUP BY kind",
                (float(since or 0.0),),
            ).fetchall()
        return {str(r["kind"]): int(r["n"]) for r in rows}

    def prune_logs(self, days: int = 90) -> int:
        """清理过期事件与失效负缓存，返回删除的事件行数。"""
        cutoff = time.time() - max(1, int(days)) * 86400
        with self._session() as conn:
            cur = conn.execute("DELETE FROM fetch_log WHERE ts < ?", (cutoff,))
            conn.execute("DELETE FROM page_skip WHERE until_ts > 0 AND until_ts < ?", (time.time(),))
            return int(cur.rowcount or 0)

    # ── 负缓存（非歌曲页 / 重定向 / 页面消失） ──────────────────

    def skip_put(
        self,
        safe_name: str,
        title: str,
        reason: str,
        revid: int = 0,
        ttl_days: int = 30,
    ) -> None:
        """登记「这个 revid 不用再抓」。revid 一变即自动失效。"""
        if not safe_name:
            return
        now = time.time()
        with self._session() as conn:
            conn.execute(
                "INSERT INTO page_skip (safe_name, title, reason, revid, hits, updated_at, until_ts) "
                "VALUES (?, ?, ?, ?, 1, ?, ?) "
                "ON CONFLICT(safe_name) DO UPDATE SET title = excluded.title, "
                "reason = excluded.reason, revid = excluded.revid, "
                "hits = 1, updated_at = excluded.updated_at, "
                "until_ts = excluded.until_ts",
                (
                    str(safe_name),
                    str(title or ""),
                    str(reason or "notsong"),
                    int(revid or 0),
                    now,
                    now + max(1, int(ttl_days)) * 86400,
                ),
            )

    def skip_get(self, safe_name: str, revid: int) -> bool:
        """判断该键在该 revid 上是否可跳过（命中时 hits 自增）。"""
        if not safe_name:
            return False
        now = time.time()
        with self._session() as conn:
            row = conn.execute(
                "SELECT revid, until_ts FROM page_skip WHERE safe_name = ?", (str(safe_name),)
            ).fetchone()
            if row is None:
                return False
            if int(row["revid"] or 0) != int(revid or 0):
                return False
            until = float(row["until_ts"] or 0)
            if until and until < now:
                return False
            conn.execute(
                "UPDATE page_skip SET hits = hits + 1, updated_at = ? WHERE safe_name = ?",
                (now, str(safe_name)),
            )
        return True

    # ── 查询 ────────────────────────────────────────────────────

    def count(self) -> int:
        with self._session() as conn:
            return int(
                conn.execute("SELECT COUNT(*) FROM song WHERE deleted_at IS NULL").fetchone()[0]
            )

    def count_empty_lyrics(self, skip_checked_within: float = 0) -> int:
        """歌词为空的条目数（解析失败，或词条本来就没有歌词章节）。

        解析器修好后，用它可以估出「历史解析失败」的存量有多少。
        传 skip_checked_within 则只数「近期还没确认过」的待补条目。
        """
        where, params = self._empty_lyrics_where(skip_checked_within)
        with self._session() as conn:
            return int(
                conn.execute(f"SELECT COUNT(*) FROM song s WHERE {where}", params).fetchone()[0]
            )

    def empty_lyric_names(self, limit: int = 50, skip_checked_within: float = 0) -> List[str]:
        """取出待补的歌词为空条目名（按 id 升序），供批量重抓回填。

        limit<=0 视为不限制（慎用，可能上千首）。
        skip_checked_within>0 时跳过「多少秒内已确认无歌词」的条目：批量补歌词
        会给它们打上 lyrics_checked_at，否则它们永远排在队首、每批都被重抓。
        """
        where, params = self._empty_lyrics_where(skip_checked_within)
        sql = f"SELECT s.name FROM song s WHERE {where} ORDER BY s.id"
        if limit and limit > 0:
            sql += " LIMIT ?"
            params = [*params, limit]
        with self._session() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [str(r["name"]) for r in rows]

    @staticmethod
    def _empty_lyrics_where(skip_checked_within: float) -> tuple[str, list]:
        """「没有主歌词」的 WHERE 片段（别名固定为 s = song）。"""
        sql = (
            "NOT EXISTS (SELECT 1 FROM lyrics l WHERE l.song_id = s.id "
            "AND l.language = 'zh' AND l.is_translated = 0 AND TRIM(l.plain_text) != '')"
        )
        sql = f"({sql}) AND s.deleted_at IS NULL"
        if skip_checked_within > 0:
            return f"{sql} AND s.lyrics_checked_at < ?", [time.time() - skip_checked_within]
        return sql, []

    def _empty_lyrics_clause(self, skip_checked_within: float) -> tuple[str, list]:
        """兼容旧签名：返回可直接用于 songs 视图的 WHERE 片段。"""
        sql = "lyrics IS NULL OR TRIM(lyrics) = ''"
        if skip_checked_within > 0:
            return f"({sql}) AND lyrics_checked_at < ?", [time.time() - skip_checked_within]
        return f"({sql})", []

    def get(self, name: str) -> Optional[Dict[str, Any]]:
        """按歌名精确查（先精确匹配，再归一化匹配）。"""
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM songs WHERE name = ? OR safe_name = ? ORDER BY id LIMIT 1",
                (name, safe_song_name(name)),
            ).fetchone()
        return dict(row) if row else None

    def get_by_clean_key(self, clean_key: str) -> Optional[Dict[str, Any]]:
        """按 _clean 口径的归一化键查歌（v2.20.0，大小写/标点无关）。

        背景：识别索引的歌名键是 _clean(name)（NFKC + 小写 + 只留字母数字
        汉字），而 get() 的精确/safe_name 匹配区分大小写——英文与混合歌名
        （如 TiMES → times）用清洗键查 get() 永远落空。旧版靠全量常驻歌词
        掩盖了这个缺口；v2.20.0 歌词改按需查库后必须补上同口径回查。

        实现：流式扫 songs 视图，用插件注入的 clean_fn（与索引侧完全同一
        把尺子，NFKC/Unicode 折叠语义不漂移）逐首比对，取 id 最小命中
        （与 get() 的 ORDER BY id LIMIT 1 同序）。只在 _lyrics_of 的
        LRU 未命中时走，结果进 LRU，冷启动后同一首歌不再扫。
        """
        clean_fn = self._clean_fn
        if not clean_key or clean_fn is None:
            return None
        with self._session() as conn:
            for row in conn.execute("SELECT * FROM songs ORDER BY id"):
                if clean_fn(str(row["name"] or "")) == clean_key:
                    return dict(row)
        return None

    #: _clean 同口径函数，由插件注入（避免 store 反向依赖 plugin）。
    _clean_fn = None

    def bilibili_ref(self, name: str) -> Optional[Dict[str, Any]]:
        """按歌名取原曲 B站标识（多级匹配，**唯一命中**才采纳）。

        逐级放宽：精确（含忽略大小写）→ 去括号补充 → 剥掉尾部 token
        （点歌侧常传「歌名 歌手」整串，如 `普通DISCO 洛天依`）。

        **每一级都要求唯一命中**：命中 0 条或多条都返回 None。多条时不猜——
        `九尾妖狐(PoKeR)` 与 `九尾妖狐(肯德龟)` 这类同名不同版本，猜错就是
        播错歌；让调用方回退到平台搜索才是安全边界。

        返回 `None` 表示**没有可用的唯一匹配**（库里没这首，或存在歧义）；
        返回 dict 但 `bvid` / `aid` 都为空，表示**歌在库里但没有 B站标识**
        （v2.14.0 起才采集，旧数据可能为空）。调用方需要区分这两种情况。

        Returns:
            `{"name": str, "aid": int|None, "bvid": str, "match": str}`
            （`match` ∈ `exact` / `base` / `prefix`），或 `None`。
        """
        raw = str(name or "").strip()
        if not raw:
            return None
        rows: List[sqlite3.Row] = []
        level = ""
        with self._session() as conn:
            rows, level = _lookup_song_rows(conn, raw)
            if not rows:
                tokens = raw.split()
                # 从长到短试前缀：`普通DISCO 洛天依` → `普通DISCO`
                for cut in range(len(tokens) - 1, 0, -1):
                    rows, level = _lookup_song_rows(conn, " ".join(tokens[:cut]))
                    if rows:
                        level = "prefix"
                        break
        if not rows:
            return None
        if len(rows) > 1:
            logger.info(
                "bilibili_ref: 「%s」匹配到 %d 条记录（%s），存在歧义，不猜测",
                raw, len(rows), "; ".join(str(row["name"]) for row in rows[:3]),
            )
            return None
        row = rows[0]
        return {
            "name": row["name"],
            "aid": row["bilibili_aid"],
            "bvid": str(row["bilibili_bvid"] or ""),
            "match": level,
        }

    def songs_missing_bilibili(self, limit: int) -> List[str]:
        """取缺 B站标识的歌曲名（供回填任务分批取用）。

        已填过的条目不再满足条件，所以第二次跑只会处理「确实没有 bb_id」的
        那一小部分——不需要额外的冷却时间戳。

        Args:
            limit: 本批上限（<=0 返回空列表）。

        Returns:
            歌名列表（按 id 升序，稳定可续跑）。
        """
        if limit <= 0:
            return []
        with self._session() as conn:
            rows = conn.execute(
                "SELECT name FROM song WHERE deleted_at IS NULL "
                "AND bilibili_aid IS NULL AND (bilibili_bvid IS NULL OR bilibili_bvid = '') "
                "ORDER BY id LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [str(row["name"]) for row in rows]

    def count_missing_bilibili(self) -> int:
        """缺 B站标识的条目总数（用于回报「还剩多少」）。"""
        with self._session() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM song WHERE deleted_at IS NULL "
                "AND bilibili_aid IS NULL AND (bilibili_bvid IS NULL OR bilibili_bvid = '')"
            ).fetchone()
        return int(row[0]) if row else 0

    def update_bilibili(self, name: str, aid: Any, bvid: str) -> bool:
        """只写 B站标识两列，**不碰歌词 / 创作者 / 分类**。

        与 `upsert` 的关键区别：回填 B站标识时不该把已经同步好的歌词和 9 个
        创作者字段整体覆盖一遍（那是 `upsert` 的语义，且会顺带刷新
        `fetched_at`，让「多久没抓过」的判断失真）。这里保持最小写入面。

        单调累积：新值为空时保留旧值——BV 号不会变，页面模板改动却会让
        新解析结果为空。

        Returns:
            True 表示确实写入了至少一个标识；False 表示定位不到歌，
            或新旧值相同（无变化）。
        """
        text = str(name or "").strip()
        if not text:
            return False
        new_aid = _coerce_aid(aid)
        new_bvid = str(bvid or "").strip()
        with self._session() as conn:
            row = conn.execute(
                "SELECT id, bilibili_aid, bilibili_bvid FROM song "
                "WHERE (name = ? OR safe_name = ?) AND deleted_at IS NULL "
                "ORDER BY id LIMIT 1",
                (text, safe_song_name(text)),
            ).fetchone()
            if row is None:
                return False
            old_aid = row["bilibili_aid"]
            old_bvid = str(row["bilibili_bvid"] or "")
            keep_aid = new_aid if new_aid is not None else old_aid
            keep_bvid = new_bvid or old_bvid
            if keep_aid == old_aid and keep_bvid == old_bvid:
                return False
            conn.execute(
                "UPDATE song SET bilibili_aid = ?, bilibili_bvid = ?, updated_at = ? "
                "WHERE id = ?",
                (keep_aid, keep_bvid, time.time(), row["id"]),
            )
        return True

    def search(self, keyword: str, limit: int = 10) -> List[Dict[str, Any]]:
        """按歌名/歌手/UP主模糊搜索。"""
        kw = (keyword or "").strip()
        if not kw:
            return []
        # 关键词来自用户输入，% 和 _ 在 LIKE 里是通配符：不转义时
        # 「/歌词 搜索 %」会匹配到全库任何一条记录。
        like = f"%{_escape_like(kw)}%"
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM songs WHERE name LIKE ? ESCAPE '\\' "
                "OR singers LIKE ? ESCAPE '\\' OR uploader LIKE ? ESCAPE '\\' "
                "ORDER BY (name = ?) DESC, LENGTH(name) ASC, id LIMIT ?",
                (like, like, like, kw, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def search_lyrics(self, snippet: str, limit: int = 5) -> List[Dict[str, Any]]:
        """按歌词片段反查歌曲。"""
        kw = (snippet or "").strip()
        if not kw:
            return []
        with self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM songs WHERE lyrics LIKE ? ESCAPE '\\' "
                "ORDER BY LENGTH(name) LIMIT ?",
                (f"%{_escape_like(kw)}%", limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ── 关系型查询（规范化之后才成立的能力）────────────────────

    def credits_of(self, name: str) -> Dict[str, List[str]]:
        """取某首歌的创作者分工，返回 {角色 code: [人名]}（只含非空角色）。"""
        with self._session() as conn:
            song_id = self._resolve_song_id(conn, name)
            if song_id is None:
                return {}
            rows = conn.execute(
                "SELECT r.code AS code, a.name AS name FROM song_credit sc "
                "JOIN artist a ON a.id = sc.artist_id "
                "JOIN credit_role r ON r.id = sc.role_id "
                "WHERE sc.song_id = ? AND a.deleted_at IS NULL "
                "ORDER BY r.sort_order, sc.position, sc.id",
                (song_id,),
            ).fetchall()
        result: Dict[str, List[str]] = {}
        for row in rows:
            result.setdefault(str(row["code"]), []).append(str(row["name"]))
        return result

    def singers_of(self, name: str) -> List[Dict[str, Optional[str]]]:
        """取某首歌的演唱者，含各自引擎/声库（未知则为 None）。"""
        with self._session() as conn:
            song_id = self._resolve_song_id(conn, name)
            if song_id is None:
                return []
            rows = conn.execute(
                "SELECT si.name AS name, ss.engine AS engine, ss.voicebank AS voicebank "
                "FROM song_singer ss JOIN singer si ON si.id = ss.singer_id "
                "WHERE ss.song_id = ? AND si.deleted_at IS NULL "
                "ORDER BY ss.position, ss.id",
                (song_id,),
            ).fetchall()
        return [
            {"name": str(r["name"]), "engine": r["engine"], "voicebank": r["voicebank"]}
            for r in rows
        ]

    def tags_of(self, name: str, kind: str = TAG_KIND_CATEGORY) -> List[str]:
        """取某首歌的某类标签（默认分类），保序。"""
        with self._session() as conn:
            song_id = self._resolve_song_id(conn, name)
            if song_id is None:
                return []
            rows = conn.execute(
                "SELECT t.name FROM song_tag st JOIN tag t ON t.id = st.tag_id "
                "WHERE st.song_id = ? AND t.kind = ? ORDER BY st.position, t.id",
                (song_id, kind),
            ).fetchall()
        return [str(r["name"]) for r in rows]

    def songs_by_artist(
        self, artist: str, role_code: Optional[str] = None, limit: int = 50
    ) -> List[Dict[str, Any]]:
        """反查某位创作者参与的歌曲；role_code 可限定角色（如 'composer'）。"""
        target = (artist or "").strip()
        if not target:
            return []
        sql = (
            "SELECT s.* FROM songs s WHERE s.id IN ("
            "SELECT sc.song_id FROM song_credit sc JOIN artist a ON a.id = sc.artist_id "
            "JOIN credit_role r ON r.id = sc.role_id "
            "WHERE (a.name = ? OR a.name LIKE ?)"
        )
        params: List[Any] = [target, f"%{_escape_like(target)}%"]
        if role_code:
            sql += " AND r.code = ?"
            params.append(role_code)
        sql += ") ORDER BY s.id LIMIT ?"
        params.append(max(1, int(limit)))
        with self._session() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def songs_by_singer(self, singer: str, limit: int = 50) -> List[Dict[str, Any]]:
        """反查某位歌姬演唱的歌曲。"""
        target = (singer or "").strip()
        if not target:
            return []
        with self._session() as conn:
            rows = conn.execute(
                "SELECT s.* FROM songs s WHERE s.id IN ("
                "SELECT ss.song_id FROM song_singer ss JOIN singer si ON si.id = ss.singer_id "
                "WHERE si.name = ? OR si.name LIKE ?) ORDER BY s.id LIMIT ?",
                (target, f"%{_escape_like(target)}%", max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def role_breakdown(self) -> Dict[str, int]:
        """各角色有分工记录的歌曲数，用于体检数据完整度。"""
        with self._session() as conn:
            rows = conn.execute(
                "SELECT r.code AS code, COUNT(DISTINCT sc.song_id) AS n FROM song_credit sc "
                "JOIN credit_role r ON r.id = sc.role_id GROUP BY r.code"
            ).fetchall()
            total = int(
                conn.execute("SELECT COUNT(*) FROM song WHERE deleted_at IS NULL").fetchone()[0]
            )
        result = {code: 0 for code, _, _ in ROLE_DEFS}
        for row in rows:
            result[str(row["code"])] = int(row["n"])
        result["_songs"] = total
        return result

    def stats(self) -> Dict[str, int]:
        """各实体表规模，供迁移前后对照与体检。"""
        tables = (
            "song", "artist", "singer", "song_credit", "song_singer",
            "lyrics", "tag", "song_tag", "song_external_link", "song_revision",
        )
        with self._session() as conn:
            return {t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in tables}

    # ── 情绪标签（v2.5.0 氛围选歌）──────────────────────────────

    @staticmethod
    def parse_emotion(raw: str) -> List[str]:
        """把 emotion 列的管道分隔字符串拆成标签列表。"""
        return [t.strip() for t in str(raw or "").split(EMOTION_SEPARATOR) if t.strip()]

    @staticmethod
    def join_emotion(tags: Iterable[str]) -> str:
        """把标签列表合并为管道分隔字符串（去重、保序）。"""
        seen: List[str] = []
        for t in tags:
            t = str(t or "").strip()
            if t and t not in seen:
                seen.append(t)
        return EMOTION_SEPARATOR.join(seen)

    def search_by_emotion(self, tags: Iterable[str], limit: int = 200) -> List[Dict[str, Any]]:
        """按情绪标签查歌：任一标签命中即算匹配，命中标签数多者在前。

        并列时按 id 升序（与「稳定排序 + rowid 顺序」一致）。
        只取推荐要用的 4 列，不把整段歌词等大字段一起拉进内存。
        limit<=0 视为不限制。
        """
        wanted = [t for t in (str(x or "").strip() for x in tags) if t]
        if not wanted:
            return []
        placeholders = ",".join("?" * len(wanted))
        sql = (
            "SELECT s.name AS name, s.introduction AS introduction, "
            f"{_SINGERS_SUBQUERY} AS singers, {_EMOTION_SUBQUERY} AS emotion, "
            "COUNT(*) AS hits FROM song s "
            f"{_EMOTION_JOIN} {_MAIN_LYRICS_JOIN} "
            f"WHERE t.name IN ({placeholders}) AND {_HAS_LYRICS} "
            "GROUP BY s.id ORDER BY hits DESC, s.id"
        )
        params: List[Any] = list(wanted)
        cap = int(limit) if limit and int(limit) > 0 else 0
        if cap:
            sql += " LIMIT ?"
            params.append(cap)
        with self._session() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "name": str(r["name"]),
                "singers": str(r["singers"] or ""),
                "emotion": str(r["emotion"] or ""),
                "introduction": str(r["introduction"] or ""),
            }
            for r in rows
        ]

    def all_annotated_songs(self, limit: int = 200) -> List[Dict[str, Any]]:
        """已标注歌曲全量（无标签过滤，供无匹配回退时随机选歌）。"""
        with self._session() as conn:
            rows = conn.execute(
                "SELECT s.name AS name, s.introduction AS introduction, "
                f"{_SINGERS_SUBQUERY} AS singers, {_EMOTION_SUBQUERY} AS emotion "
                f"FROM song s {_MAIN_LYRICS_JOIN} WHERE {_HAS_LYRICS} "
                "ORDER BY s.id LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [
            {
                "name": str(r["name"]),
                "singers": str(r["singers"] or ""),
                "emotion": str(r["emotion"] or ""),
                "introduction": str(r["introduction"] or ""),
            }
            for r in rows
        ]

    def mark_emotion(self, safe_name: str, tags: Iterable[str]) -> bool:
        """写入一首歌的情绪标签与标注时间戳。tags 为空视为清空（重标）。"""
        safe = safe_song_name(safe_name)
        if not safe:
            return False
        values = self.parse_emotion(self.join_emotion(tags))
        now = time.time()
        with self._session() as conn:
            row = conn.execute(
                "SELECT id FROM song WHERE safe_name = ? AND deleted_at IS NULL", (safe,)
            ).fetchone()
            if row is None:
                return False
            song_id = int(row["id"])
            write_tags(conn, song_id, TAG_KIND_EMOTION, values, now)
            write_annotation(conn, song_id, now if values else 0.0)
            return True

    def set_emotion(self, name: str, tags: Iterable[str]) -> bool:
        """按歌名（或归一化歌名）设置情绪标签，供命令行维护用。"""
        values = self.parse_emotion(self.join_emotion(tags))
        now = time.time()
        with self._session() as conn:
            song_id = self._resolve_song_id(conn, name)
            if song_id is None:
                return False
            write_tags(conn, song_id, TAG_KIND_EMOTION, values, now)
            write_annotation(conn, song_id, now if values else 0.0)
        return True

    def clear_emotion(self, name: str) -> bool:
        """清空某首歌的情绪标签（等价旧版 UPDATE songs SET emotion=''）。"""
        return self.set_emotion(name, [])

    def pending_emotions(
        self, limit: int = 50, newest_first: bool = False
    ) -> List[Dict[str, Any]]:
        """待标注队列：没有情绪标签且歌词非空（没歌词没法定整体情绪）。

        失败的歌不写标签，下轮仍会进队列，天然断点续跑。
        newest_first=True 时按 id 倒序（新歌优先）——同步后自动标注用它，
        保证刚爬到的歌先被标上；离线脚本保持默认的 id 正序，慢慢排空存量。
        """
        order = "s.id DESC" if newest_first else "s.id ASC"
        with self._session() as conn:
            rows = conn.execute(
                "SELECT s.name AS name, s.safe_name AS safe_name, "
                f"l.plain_text AS lyrics, {_SINGERS_SUBQUERY} AS singers "
                f"FROM song s {_MAIN_LYRICS_JOIN} "
                f"WHERE {_HAS_LYRICS} AND {_NO_EMOTION} "
                f"ORDER BY {order} LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_pending_emotions(self) -> int:
        """待标注队列的条数（与 ``pending_emotions`` 同口径，只计数不读歌词正文）。

        看板统计专用：不能拿 ``len(pending_emotions(limit=200))`` 当总数——
        队列超过上限时会被静默截断成 200，真实积压永远看不见（v2.24.2 修）。
        """
        with self._session() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) FROM song s {_MAIN_LYRICS_JOIN} "
                f"WHERE {_HAS_LYRICS} AND {_NO_EMOTION}"
            ).fetchone()
        return int(row[0]) if row else 0

    def emotion_stats(self) -> Dict[str, int]:
        """情绪标签覆盖统计：总数 / 已标注 / 各标签命中数。"""
        with self._session() as conn:
            stats: Dict[str, int] = {
                "total": int(
                    conn.execute("SELECT COUNT(*) FROM song WHERE deleted_at IS NULL").fetchone()[0]
                ),
                "annotated": int(
                    conn.execute(
                        "SELECT COUNT(DISTINCT st.song_id) FROM song_tag st "
                        "JOIN tag t ON t.id = st.tag_id WHERE t.kind = 'emotion'"
                    ).fetchone()[0]
                ),
            }
            for row in conn.execute(
                "SELECT t.name AS name, COUNT(*) AS n FROM song_tag st "
                "JOIN tag t ON t.id = st.tag_id WHERE t.kind = 'emotion' GROUP BY t.name"
            ):
                stats[str(row["name"])] = int(row["n"])
        return stats

    # ── 同步元信息 ──────────────────────────────────────────────

    def meta_get(self, key: str, default: str = "") -> str:
        with self._session() as conn:
            row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def meta_set(self, key: str, value: str) -> None:
        with self._session() as conn:
            conn.execute(
                "INSERT INTO sync_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def all_titles(self) -> List[str]:
        with self._session() as conn:
            return [
                str(r["name"])
                for r in conn.execute("SELECT name FROM song WHERE deleted_at IS NULL")
            ]

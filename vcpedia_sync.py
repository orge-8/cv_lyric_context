"""同步编排：枚举分类 → 批量探测 revid → 批量取正文 → 解析 → 守卫入库。

相对 v2.23 的变化（v2.24.0）：

- **批量代替逐首**：探测用 ``titles=50`` 一批、正文用 ``titles=20`` 一批，
  7753 首从 7753 次请求压到约 171 次；
- **按 revid 判增量**，不再只看「在不在库」，上游改词/补词能跟进；
- **上游退化不覆盖**：新数据更差时保留旧值，记 ``fetch_log('degraded')``；
- **负缓存**：确认不是歌曲页的条目在 revid 不变时不再重复抓；
- **失败落库**，并回滚失败那一条的未提交写入。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence

from vcpedia_client import VCPediaClient, VCPediaError
from vcpedia_store import SongStore, safe_song_name
from vcpedia_text_clean import clean_credit, clean_display_name, clean_introduction, clean_lyrics
from vcpedia_wikitext_parser import parse_wikitext

CREDIT_KEYS = (
    "uploader", "singers", "lyricist", "composer", "arranger",
    "mixer", "tuner", "mastering", "pv", "illustrator",
)

#: 单批正文抓取数。与客户端的 ``_CONTENT_CHUNK`` 保持一致：
#: 20 页 × 数十 KB 在慢出口上已接近一次请求的合理上限。
_FETCH_GROUP = 20

#: 不算故障的结果。命中这些时连败计数要清零——否则分类里连续出现
#: 一批模板页/重定向页，就会把整轮同步误判成「连续失败」而提前中止。
_BENIGN = frozenset({"unchanged", "notsong", "cached", "redirect", "missing", "ok"})


class SyncCancelled(Exception):
    """同步被外部中止（插件卸载或用户取消）。"""


class NotSongPage(Exception):
    """词条抓到了但不是歌曲页（无简介也无歌词）。

    属内容判定，不是网络/反爬故障，**不能计入连续失败**——
    否则分类里连续出现一批重定向页/模板页就会把整轮同步提前打断。

    v2.24.0 起批量化后不再抛出：内容判定改为返回结果分类（``notsong``），
    由连败计数按「良性/故障」分开处理。保留本类只为兼容可能的外部 import。
    """


@dataclass
class SyncStats:
    """一次同步的结果统计。"""

    total: int = 0
    added: int = 0
    updated: int = 0
    skipped: int = 0
    notsong: int = 0
    failed: int = 0
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    failures: List[str] = field(default_factory=list)
    # ── v2.24.0 ──
    mode: str = "sync"
    #: 实际处理过的条数（用于进度百分比，别再靠 added+updated 相减）
    processed: int = 0
    #: 探测到的页面数（库内已有 + 本次新枚举）
    probed: int = 0
    #: revid 未变、跳过
    unchanged: int = 0
    #: revid 变化或新增、需要取正文
    changed: int = 0
    #: 上游退化、保留旧值的条数
    degraded: int = 0
    #: 页面不存在（可能被改名/删除）
    missing: int = 0
    #: 重定向页
    redirects: int = 0
    #: 命中负缓存跳过
    cached_skip: int = 0
    #: 写入原文存档的条数
    archived: int = 0
    #: 本轮实际 HTTP 请求数
    requests: int = 0
    #: 非致命告警（分类截断、枚举失败等）
    warnings: List[str] = field(default_factory=list)
    #: v2.24.2：同步后自动标注的回执（WebUI 触发的任务没有群会话，写进摘要让页面看得到）
    emotion_note: str = ""

    @property
    def elapsed(self) -> float:
        end = self.finished_at or time.time()
        return end - self.started_at

    def summary(self) -> str:
        if self.failed and self.added == 0 and self.updated == 0 and self.total:
            # 全败通常是反爬拦截，给出可操作提示
            return (
                f"同步失败：{self.total} 首全部抓取失败"
                f"（耗时 {self.elapsed:.1f}s）。多为 Anubis 反爬拦截，"
                "请稍后重试或调大请求间隔。"
            )
        parts = [
            f"新增 {self.added}",
            f"更新 {self.updated}",
        ]
        # skipped 建候选列表时就被排除的「库中已有」条目，和上面两项不是同一批，
        # 写在一起会被读成 新增+跳过=本次抓取量。单独表述避免误会。
        if self.skipped:
            parts.append(f"库中已有 {self.skipped} 首未重复抓取")
        if self.notsong:
            parts.append(f"非歌曲页 {self.notsong} 首")
        parts.append(f"失败 {self.failed}")
        text = f"同步完成：{'，'.join(parts)}，耗时 {self.elapsed:.1f}s"
        if self.probed:
            extra = [f"探测 {self.probed}", f"未变 {self.unchanged}"]
            if self.changed:
                extra.append(f"变动 {self.changed}")
            if self.degraded:
                extra.append(f"上游退化 {self.degraded}")
            if self.cached_skip:
                extra.append(f"负缓存跳过 {self.cached_skip}")
            if self.requests:
                extra.append(f"请求 {self.requests}")
            text += f"（{'，'.join(extra)}）"
        if self.emotion_note:
            text += self.emotion_note
        return text


def build_record(name: str, parsed: dict, category: str = "") -> dict:
    """把解析结果整理成入库记录（全部文本字段做 wiki 标记清洗）。"""
    credits = parsed.get("credits") or {}
    year_raw = str(credits.get("year") or "")
    return {
        "name": clean_display_name(name),
        "safe_name": safe_song_name(name),
        **{key: clean_credit(str(credits.get(key) or "")) for key in CREDIT_KEYS},
        "year": year_raw,
        "introduction": clean_introduction(parsed.get("introduction") or ""),
        "lyrics": clean_lyrics(parsed.get("lyrics") or ""),
        "categories": category,
        # B站原曲标识（解析不出时为 None / 空串，由 store 层决定是否保留旧值）
        "bilibili_aid": parsed.get("bilibili_aid"),
        "bilibili_bvid": str(parsed.get("bilibili_bvid") or ""),
    }


class VCPediaSyncer:
    """执行增量同步 / 后台探测。"""

    def __init__(
        self,
        client: VCPediaClient,
        store: SongStore,
        logger: logging.Logger,
        max_fail: int = 30,
        progress_every: int = 50,
        progress_cb: Optional[Callable[[SyncStats], None]] = None,
        archive_raw: bool = True,
    ) -> None:
        self.client = client
        self.store = store
        self.logger = logger
        self.max_fail = max(1, max_fail)
        self.progress_every = max(1, progress_every)
        self.progress_cb = progress_cb
        #: 关掉后只记 revid/sha1，不存正文——增量比对仍可用，只是没法离线重解析
        self.archive_raw = bool(archive_raw)
        self._stop = False

    def stop(self) -> None:
        """请求中止同步（下一个批次边界生效）。"""
        self._stop = True

    @property
    def stopping(self) -> bool:
        return self._stop

    def list_titles(
        self,
        categories: Sequence[str],
        max_depth: int,
        report: Optional[Dict[str, object]] = None,
    ) -> List[str]:
        return self.client.fetch_titles(
            categories,
            max_depth=max_depth,
            should_stop=lambda: self._stop,
            report=report,
        )

    # ── 主流程 ──────────────────────────────────────────────────

    def run(
        self,
        categories: Sequence[str],
        max_depth: int = 2,
        limit: int = 0,
        refresh_existing: bool = False,
        mode: str = "sync",
    ) -> SyncStats:
        """增量同步。

        ``refresh_existing=True`` 时忽略 revid，强制重取全部（对应
        ``/歌词 同步 刷新``）；``limit > 0`` 只限制**正文抓取数**，探测照常
        全量进行（探测很便宜，正是它告诉你哪几首需要更新）。

        ``mode="probe"`` 供后台定时任务使用：分类枚举失败时降级为「只探测
        库内已有曲目」，不整体失败。
        """
        stats = SyncStats(mode=mode)
        self._stop = False
        enum_report: Dict[str, object] = {}
        self.client.requests_sent = 0

        try:
            titles = self.list_titles(categories, max_depth, enum_report)
        except VCPediaError as exc:
            if mode != "probe":
                self.logger.warning("VCPedia: 获取歌曲列表失败: %s", exc)
                raise
            stats.warnings.append("分类枚举失败，本轮只更新库内已有曲目")
            self.logger.warning("VCPedia: 分类枚举失败（继续探测库内曲目）: %s", exc)
            titles = []
        truncated = enum_report.get("truncated") or []
        if truncated:
            stats.warnings.append(f"分类截断: {', '.join(map(str, truncated))}")

        targets = self.store.probe_targets()
        existing = {safe for _, safe, _ in targets}
        new_titles: List[str] = []
        seen_new: set[str] = set()
        for title in titles:
            safe = safe_song_name(title)
            if not safe or safe in existing or safe in seen_new:
                continue
            seen_new.add(safe)
            new_titles.append(title)

        if not targets and not new_titles:
            self.logger.warning("VCPedia: 分类下未枚举到任何词条")
            stats.warnings.append("分类下未枚举到任何词条")
            stats.requests = self.client.requests_sent
            stats.finished_at = time.time()
            return stats

        # ── 批量探测（只取 revid/size/sha1，不取正文） ──
        probe_titles = [t for t, _, _ in targets] + new_titles
        stats.probed = len(probe_titles)
        self.logger.info(
            "VCPedia: 探测 %d 个页面（库内 %d，新枚举 %d）",
            stats.probed, len(targets), len(new_titles),
        )
        if self.progress_cb:
            self.progress_cb(stats)
        metas = self.client.fetch_page_meta(probe_titles, should_stop=lambda: self._stop)

        plan: List[tuple[str, Optional[str], int]] = []
        for title, safe, known_revid in targets:
            meta = metas.get(title)
            if meta is None or meta.missing:
                stats.missing += 1
                self.store.log_event("missing", title, "探测时页面不存在", safe)
                continue
            if meta.redirect:
                stats.redirects += 1
                self.store.skip_put(safe, title, "redirect", meta.revid)
                continue
            if not refresh_existing and known_revid and meta.revid == known_revid:
                stats.unchanged += 1
                continue
            if not refresh_existing and self.store.skip_get(safe, meta.revid):
                stats.cached_skip += 1
                continue
            plan.append((title, safe, meta.revid))

        for title in new_titles:
            meta = metas.get(title)
            if meta is None or meta.missing:
                stats.missing += 1
                self.store.log_event("missing", title, "新枚举页面不存在")
                continue
            if meta.redirect:
                stats.redirects += 1
                self.store.skip_put(safe_song_name(title), title, "redirect", meta.revid)
                continue
            # 新枚举的页面同样要查负缓存：非歌曲页不会进 song 表，
            # 不做这一步它每轮都会重新排队、重新付费。
            if not refresh_existing and self.store.skip_get(
                safe_song_name(title), meta.revid
            ):
                stats.cached_skip += 1
                continue
            plan.append((title, None, meta.revid))

        if limit > 0:
            plan = plan[:limit]
        stats.total = len(plan)
        stats.changed = len(plan)
        self.logger.info(
            "VCPedia: 待抓正文 %d 首（探测 %d，未变 %d，缺失 %d，重定向 %d，负缓存 %d）",
            stats.total, stats.probed, stats.unchanged,
            stats.missing, stats.redirects, stats.cached_skip,
        )
        if self.progress_cb:
            self.progress_cb(stats)

        if plan:
            self._fetch_and_store(plan, categories, stats)
        else:
            self._finish(stats)
        return stats

    def _fetch_and_store(
        self,
        plan: List[tuple[str, Optional[str], int]],
        categories: Sequence[str],
        stats: SyncStats,
    ) -> None:
        """分批取正文并逐首入库（每首一个事务）。"""
        category_text = ",".join(categories[:3])
        consecutive_failures = 0
        write_conn = self.store.open_writer()
        try:
            for start in range(0, len(plan), _FETCH_GROUP):
                if self._stop:
                    self.logger.info(
                        "VCPedia: 同步被中止（已处理 %d/%d）", stats.processed, stats.total
                    )
                    break
                group = plan[start:start + _FETCH_GROUP]
                try:
                    pages = self.client.fetch_pages(
                        [title for title, _, _ in group],
                        should_stop=lambda: self._stop,
                    )
                except VCPediaError as exc:
                    # 整批抓不到：记为一次故障，交给连败阈值判断
                    consecutive_failures += 1
                    stats.failed += len(group)
                    self.store.log_event("network", "", f"批量取正文失败: {exc}")
                    self.logger.warning("VCPedia: 批量取正文失败: %s", exc)
                    if consecutive_failures >= self.max_fail:
                        self.logger.warning("VCPedia: 连续失败 %d 次，提前停止", consecutive_failures)
                        break
                    continue

                for title, safe, probe_revid in group:
                    if self._stop:
                        break
                    outcome, notes = self._handle_one(
                        title, safe, probe_revid, pages.get(title),
                        category_text, write_conn, stats,
                    )
                    stats.processed += 1
                    if outcome in _BENIGN:
                        consecutive_failures = 0
                    else:
                        consecutive_failures += 1
                        if len(stats.failures) < 10:
                            stats.failures.append(title)
                    if self.progress_cb:
                        self.progress_cb(stats)
                    if consecutive_failures >= self.max_fail:
                        self.logger.warning(
                            "VCPedia: 连续失败 %d 次，提前停止", consecutive_failures
                        )
                        break
                if consecutive_failures >= self.max_fail:
                    break
        finally:
            write_conn.close()
        self._finish(stats)

    def _handle_one(
        self,
        title: str,
        safe: Optional[str],
        probe_revid: int,
        page,
        category_text: str,
        write_conn,
        stats: SyncStats,
    ) -> tuple[str, List[str]]:
        """处理单个页面，返回 (结果分类, 退化字段)。"""
        key = safe or safe_song_name(title)
        if page is None:
            # page 为 None 表示这一批没拿到这个标题（网络/超时/二分后仍失败），
            # 与「API 明确说页面不存在」（page.missing）必须分开记：
            # 前者是故障、值得下轮重试；后者是事实。
            stats.failed += 1
            self.store.log_event("network", title, "本批次未取回该页面", key)
            return "network", []
        if page.missing:
            stats.missing += 1
            self.store.log_event("missing", title, "取正文时页面消失", key)
            return "missing", []
        if page.redirect:
            stats.redirects += 1
            self.store.skip_put(key, title, "redirect", page.revid)
            return "redirect", []
        if page.oversize:
            stats.failed += 1
            self.store.log_event("oversize", title, f"{page.size} 字节超过单页上限", key)
            self.logger.warning("VCPedia: 词条过大已跳过 %s（%d 字节）", title, page.size)
            return "oversize", []

        source = page.wikitext
        if not source:
            stats.failed += 1
            self.store.log_event("network", title, "未取到 wikitext", key)
            self.logger.warning("VCPedia: 抓取失败 %s: 未取到 wikitext", title)
            return "network", []

        try:
            parsed = parse_wikitext(title, source)
        except Exception as exc:  # noqa: BLE001 - 单首解析失败不影响整体
            stats.failed += 1
            self.store.log_event("parse", title, str(exc), key)
            self.logger.warning("VCPedia: 解析失败 %s: %s", title, exc)
            return "parse", []

        if not (parsed.get("introduction") or parsed.get("lyrics")):
            stats.notsong += 1
            # 负缓存：这个 revid 下确认不是歌曲页，revid 一变自动失效
            self.store.skip_put(key, title, "notsong", page.revid)
            self.store.log_event("notsong", title, "无简介也无歌词", key)
            self.logger.info("VCPedia: 跳过非歌曲页 %s", title)
            return "notsong", []

        raw = {
            "title": page.title or title,
            "pageid": page.pageid,
            "revid": page.revid or probe_revid,
            "sha1": page.sha1,
            "size": page.size,
            # 关掉存档时留空：store 侧用 COALESCE 保留上一版正文
            "wikitext": source if self.archive_raw else "",
        }
        try:
            created, notes = self.store.upsert_guarded(
                build_record(title, parsed, category_text),
                conn=write_conn,
                raw=raw,
                safe_name=safe,
            )
        except Exception as exc:  # noqa: BLE001
            # 关键修复：不回滚的话，这一条未提交的 INSERT/UPDATE 会被下一首的
            # commit 一并固化，产生「有歌名无歌词」且以后再也不会被重抓的脏记录。
            try:
                write_conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            stats.failed += 1
            self.store.log_event("write", title, str(exc), key)
            self.logger.warning("VCPedia: 入库失败 %s: %s", title, exc)
            return "write", []

        stats.archived += 1
        if created:
            stats.added += 1
        else:
            stats.updated += 1
        if notes:
            stats.degraded += 1
            detail = "、".join(notes)
            self.store.log_event("degraded", title, f"上游退化，保留旧值: {detail}", key)
            self.logger.warning("VCPedia: 上游退化 %s（%s），已保留旧值", title, detail)
        return "ok", notes

    def _finish(self, stats: SyncStats) -> None:
        """收尾：写元信息、发日志。"""
        stats.requests = self.client.requests_sent
        stats.finished_at = time.time()
        self.store.meta_set("last_sync_at", str(stats.finished_at))
        self.store.meta_set("last_sync_added", str(stats.added))
        if stats.mode == "probe":
            self.store.meta_set("last_probe_at", str(stats.finished_at))
            self.store.meta_set("last_probe_summary", stats.summary())
        try:
            self.store.prune_logs(90)
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响同步结果
            self.logger.info("VCPedia: 清理过期事件失败: %s", exc)
        self.logger.info("VCPedia: %s", stats.summary())

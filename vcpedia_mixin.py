"""VCPedia 歌曲库能力（Mixin）

从 VCPedia（https://vcpedia.cn）爬取中V歌曲词条，落到本地 SQLite，
供 /歌词 系列命令、LLM 工具查询，并扩充 cv_lyric_context 的歌词识别库。

站点前段挂有 Anubis。2026-12-05 实测：自报身份的 bot UA 可直接访问 api.php，
伪装浏览器的 UA 会被拦到人机验证页（418）。v2.24.0 起 ``anubis_mode`` 默认
``"auto"``（不预解，只有真收到挑战页才解一次）；v2.24.4 起因 2026-12-13 站点
发布「数据获取声明」、不支持未经授权的自动化访问，默认改为 ``"passive"``
（永不解题，只报错；PoW 代码保留，需显式配置才会启用）。

本模块被 cv_lyric_context 的 plugin.py 以多继承方式混入
（class CVLyricContextPlugin(VCPediaMixin, MaiBotPlugin)）；
实测 MaiBot SDK 能正确注册继承来的 @Command / @Tool。
"""

import asyncio
import random
import threading
import time
from pathlib import Path
from typing import Any, List, Optional

from maibot_sdk import Command, Tool
from maibot_sdk.types import ToolParameterInfo, ToolParamType

from emotion_annotate import build_prompt, extract_llm_text, parse_tags
from singer_check import check_singer
from vcpedia_client import VCPediaClient, VCPediaError
from vcpedia_probe import ProbeScheduler
from vcpedia_store import EMOTION_TAGS, SongStore
from vcpedia_sync import SyncStats, VCPediaSyncer, build_record
from vcpedia_wikitext_parser import parse_bilibili_id, parse_wikitext

DB_FILE = "vcpedia_songs.db"
COOKIE_FILE = "anubis_cookies.txt"

# 同步/补歌词是重任务（成百上千次外部请求），而命令在群里任何人都能发。
# 显式指定的条数一律夹到这个上限，避免一句「/歌词 同步 999999」跑上一整天。
_MAX_SYNC_LIMIT = 500

# 入站命令里承载「发送者 QQ」的字段名在不同 MaiBot 版本里不一致，
# 逐个试探；一个都取不到时按放行处理（保持旧行为，不误伤正常使用）。
_SENDER_ID_FIELDS = (
    "user_id", "sender_id", "sender_user_id", "from_id",
    "user_id_str", "sender_id_str", "qq", "qq_id",
)

# 解析器自检样例：(wikitext 源码, 解出歌词里必须包含的文本)
# 1) 《山遥路远》形态：<poem> 未闭合 + 首个 {{color|#色值| 跨行未闭合
# 2) 常规形态：成对 <poem>，多段歌词
_PARSER_SELFCHECK_CASES = (
    (
        "== 歌词 ==\n<poem>\n{{color|#572f58|我借你梦想的时间　让你走得足够遥远\n"
        "我让你心中的山川　跋涉去不用归还\n",
        "我借你梦想的时间",
    ),
    (
        "== 歌词 ==\n<poem>\n{{color|black|第一行歌词内容}}\n{{color|black|第二行歌词内容}}\n</poem>\n",
        "第一行歌词内容",
    ),
)


def parser_selfcheck() -> tuple[bool, str]:
    """用固定样例检测**当前进程内**已加载的解析器能否解出歌词。

    走行为检测而非读源码文本：只有样例真的被解出，才说明进程里装的是新解析器。
    WebUI 里禁用/启用插件会重执行 plugin.py，但依赖模块（vcpedia_*）可能仍
    命中 sys.modules 缓存——那时新命令能跑、旧解析器照旧返回空歌词。
    """
    from vcpedia_wikitext_parser import parse_lyrics

    for index, (source, expect) in enumerate(_PARSER_SELFCHECK_CASES, start=1):
        try:
            text = parse_lyrics(source) or ""
        except Exception as exc:  # noqa: BLE001 - 自检本身不能把插件拖挂
            return False, f"自检样例 {index} 抛异常: {exc}"
        if expect not in text:
            if index == 1:
                return False, "旧版：未闭合 <poem> 解不出歌词"
            return False, f"自检样例 {index} 未解出，解析器异常"
    # 文案不写版本号：版本号会随迭代漂移，写死反而误导
    return True, "新版：未闭合 <poem> 可正常解析"


class VCPediaMixin:
    """VCPedia 歌曲库能力（Mixin）。宿主需提供 ctx / config.crawler / config.plugin。"""

    # 以下属性由宿主的 __init__ 初始化（见 plugin.py）
    _store: Optional[SongStore]
    _client: Optional[VCPediaClient]
    _syncer: Optional[VCPediaSyncer]
    _sync_task: Optional[asyncio.Task]
    _sync_stats: Optional[SyncStats]
    _sync_stream: str
    _refetch_stop: bool
    _probe: Optional[ProbeScheduler]
    _probe_start_task: Optional[asyncio.Task]
    #: 抓取类任务互斥锁。用 threading.Lock 而非 asyncio.Lock：探测跑在线程里，
    #: 拿不到 asyncio 原语；命令侧一律 non-blocking 抢锁，抢不到就回「占用中」，
    #: 绝不让事件循环等在锁上。
    _fetch_lock: threading.Lock
    _probe_restart: bool

    # ---------- 生命周期（由宿主调用） ----------

    def _vcpedia_init(self) -> None:
        """初始化歌曲库。宿主的 on_load 在自身数据加载完后调用。"""
        try:
            self._store = SongStore(Path(self.ctx.paths.data_dir) / DB_FILE)
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.error("VCPedia: 歌曲库初始化失败: %s", exc)
            return
        # v2.20.0：_clean_fn 由宿主（plugin.py）注入，供 get_by_clean_key
        # 做大小写/标点无关回查；mixin 不反向依赖 plugin 模块（包式加载安全）。
        count = self._store.count()
        last = self._store.meta_get("last_sync_at")
        last_text = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(last))) if last else "从未同步"
        self.ctx.logger.info(
            "歌词库已加载: 本地 %d 首歌曲，上次同步 %s", count, last_text
        )
        if count == 0:
            self.ctx.logger.info(
                "歌词库为空，发送「/歌词 同步 100」开始首次同步"
                "（全量耗时较长，可先在配置「同步与权限」页签把"
                "「单次同步最多抓取多少首」调小批量试跑）"
            )
        ok, note = parser_selfcheck()
        if ok:
            self.ctx.logger.info("歌词库: 解析器自检通过（%s）", note)
        else:
            self.ctx.logger.warning(
                "歌词库: 解析器自检失败——%s。磁盘上的文件可能是新的，但进程里"
                "装的还是旧模块；请完整重启 MaiBot（WebUI 禁用/启用不够）。", note
            )
        self._refetch_stop = False
        self._probe = None
        self._probe_loop = None
        self._probe_restart = False
        if not getattr(self, "_fetch_lock", None):
            self._fetch_lock = threading.Lock()
        # 后台自动探测：默认关闭，需在配置里显式打开（重任务不默认联网）
        try:
            self._start_probe()
        except Exception as exc:  # noqa: BLE001 - 探测起不来不能把插件拖挂
            self.ctx.logger.warning("VCPedia: 自动探测启动失败: %s", exc)

    # ---------- 后台自动探测 ----------

    def _probe_enabled(self) -> bool:
        """是否启用后台探测（缺配置字段时按关闭处理）。"""
        return bool(getattr(self.config.crawler, "probe_enabled", False))

    def _start_probe(self) -> None:
        """按配置创建并启动调度器。"""
        if not self._probe_enabled():
            return
        if self._probe is not None and self._probe.running:
            return
        self._probe = ProbeScheduler(
            self._probe_once,
            self.ctx.logger,
            enabled=True,
            interval_hours=float(
                getattr(self.config.crawler, "probe_interval_hours", 168.0) or 168.0
            ),
            on_next=self._record_next_probe,
        )
        # start 是协程；在同步的 _vcpedia_init 里没法 await。任务必须留住引用，
        # 否则可能在使用前被 GC 回收（CPython 只对持有引用的任务保证存活）。
        # 同时记下主事件循环：_probe_once 在调度器线程里跑完抓取后，
        # 靠它把「重建索引 + 自动标注」的协程投回主循环执行（v2.24.3）。
        try:
            loop = asyncio.get_running_loop()
            self._probe_loop = loop
            self._probe_start_task = loop.create_task(self._probe.start())
        except RuntimeError:
            self.ctx.logger.debug("VCPedia: 无事件循环，自动探测未启动")

    def _record_next_probe(self, next_at: float) -> None:
        """记录下次探测时间，供 /歌词 状态 展示。"""
        try:
            self.store.meta_set("next_probe_at", str(next_at))
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.debug("VCPedia: 记录下次探测时间失败: %s", exc)

    def _probe_once(self) -> None:
        """跑一轮探测（同步，被调度器丢进线程）。"""
        lock = getattr(self, "_fetch_lock", None)
        if lock is None:
            self._fetch_lock = lock = threading.Lock()
        if not lock.acquire(blocking=False):
            self.ctx.logger.info("VCPedia: 自动探测跳过本轮——有其他同步在跑")
            return
        stats = None
        try:
            budget = int(getattr(self.config.crawler, "probe_daily_request_budget", 600) or 0)
            used = self._probe_budget_used()
            if budget > 0 and used >= budget:
                self.ctx.logger.info(
                    "VCPedia: 自动探测跳过——今日请求预算已用尽（%d/%d）", used, budget
                )
                return
            self.ctx.logger.info("VCPedia: 自动探测开始")
            syncer = self._get_syncer()
            stats = syncer.run(
                self._categories(),
                int(self.config.crawler.category_depth),
                0,
                False,
                mode="probe",
            )
            self._sync_stats = stats
            self._probe_budget_add(int(getattr(stats, "requests", 0) or 0))
        except Exception as exc:  # noqa: BLE001 - 由调度器退避重试
            self.ctx.logger.warning("VCPedia: 自动探测失败: %s", exc)
            return
        finally:
            lock.release()
        # v2.24.3：探测入库后补齐与手动同步一致的异步收尾（重建识别词库 + 自动标注）。
        # 抓取锁已在 finally 释放——收尾是线程池/LLM 工作，不占用抓取互斥锁。
        try:
            self._probe_after_sync(stats)
        except Exception as exc:  # noqa: BLE001 - 收尾异常不影响已入库结果
            self.ctx.logger.warning("VCPedia: 自动探测收尾异常（不影响入库）: %s", exc)
        self.ctx.logger.info("VCPedia: 自动探测结束——%s", stats.summary())
        for line in stats.warnings:
            self.ctx.logger.warning("VCPedia: %s", line)

    def _probe_after_sync(self, stats: Any) -> None:
        """自动探测入库后的异步收尾：重建识别词库 → 自动标注情绪标签。

        ``_probe_once`` 跑在调度器的工作线程里、没有事件循环，这里把协程投回
        主事件循环并等它跑完（主循环此时在 ``to_thread`` 外继续运行，不会死锁）。
        收尾异常只记日志，绝不影响已经入库的探测结果。
        """
        loop = getattr(self, "_probe_loop", None)
        if loop is None or loop.is_closed():
            self.ctx.logger.warning("VCPedia: 自动探测收尾跳过——无可用事件循环")
            return
        future = asyncio.run_coroutine_threadsafe(self._probe_after_sync_async(stats), loop)
        future.result()

    async def _probe_after_sync_async(self, stats: Any) -> None:
        """重建识别词库 + 自动标注；探测没有群会话，stream 传空不发群回执。"""
        try:
            note = await self._vcpedia_after_sync(stats)
            if note:
                self.ctx.logger.info("VCPedia: 自动探测收尾——%s", note)
        except Exception as exc:  # noqa: BLE001 - 重建失败不影响已入库的数据
            self.ctx.logger.warning("VCPedia: 自动探测后重建索引失败: %s", exc, exc_info=True)
        done, tried = await self._annotate_after_sync_report("")
        if tried:
            stats.emotion_note = f"（顺带完成 {done}/{tried} 首情绪标注）"

    def _probe_budget_used(self) -> int:
        """今日已用请求数（按本地日期做键，跨天自动复位）。"""
        try:
            if self.store.meta_get("probe_budget_date") != time.strftime("%Y-%m-%d"):
                return 0
            return int(self.store.meta_get("probe_budget_used") or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _probe_budget_add(self, count: int) -> None:
        """累加今日请求数。"""
        if count <= 0:
            return
        try:
            used = self._probe_budget_used()
            self.store.meta_set("probe_budget_date", time.strftime("%Y-%m-%d"))
            self.store.meta_set("probe_budget_used", str(used + int(count)))
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.debug("VCPedia: 记录请求预算失败: %s", exc)

    async def _vcpedia_shutdown(self) -> None:
        """停止后台同步/探测并释放资源。宿主的 on_unload 调用。"""
        self._refetch_stop = True
        if self._probe is not None:
            try:
                await self._probe.stop()
            except Exception as exc:  # noqa: BLE001
                self.ctx.logger.debug("VCPedia: 停止自动探测时忽略异常: %s", exc)
            self._probe = None
        if self._syncer:
            self._syncer.stop()
        if self._sync_task and not self._sync_task.done():
            self._sync_task.cancel()
            try:
                await self._sync_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._sync_task = None
        if self._client:
            self._client.close()
        self._client = None
        self._syncer = None
        self.ctx.logger.info("歌词库已卸载")

    def _vcpedia_on_config_update(self, version: str) -> None:
        """站点/限速变化后重建客户端，并重启自动探测。宿主的 on_config_update 调用。"""
        self.ctx.logger.info("歌词库: 配置已更新: version=%s", version)
        self._client = None
        self._syncer = None
        if self._store is None and self.config.plugin.enabled:
            self._vcpedia_init()
            return
        # 探测开关/周期可能被改：停掉旧任务再按新配置启动。这里是同步函数，
        # 只能起一个协程去做「先停后起」。
        try:
            asyncio.get_running_loop().create_task(self._reload_probe())
        except RuntimeError:
            self.ctx.logger.debug("VCPedia: 无事件循环，跳过自动探测重启")

    async def _reload_probe(self) -> None:
        """按最新配置重启自动探测。"""
        if self._probe is not None:
            try:
                await self._probe.stop()
            except Exception as exc:  # noqa: BLE001
                self.ctx.logger.debug("VCPedia: 停止旧探测任务异常: %s", exc)
            self._probe = None
        if self._store is not None:
            try:
                self._start_probe()
            except Exception as exc:  # noqa: BLE001
                self.ctx.logger.warning("VCPedia: 重启自动探测失败: %s", exc)

    # ---------- 内部工具 ----------

    @staticmethod
    def _matched_text(kwargs: dict, key: str, text: str, index: int) -> str:
        """取命令参数：优先正则命名捕获组，回退到按空格切分的原始文本。

        不同版本 MaiBot 传入的参数结构不一样（有的给 matched_groups，
        有的只给 text），两条路都要能取到。
        """
        groups = kwargs.get("matched_groups") or {}
        value = str(groups.get(key) or "").strip()
        if value:
            return value
        parts = (text or "").split()
        return parts[index].strip() if len(parts) > index else ""

    @staticmethod
    def _matched_int(kwargs: dict, key: str, text: str, index: int,
                     maximum: int = 0) -> int:
        """同上，但取整数（取不到或非数字时返回 0）。

        maximum>0 时把结果夹到 [0, maximum]：命令是群内任何人都能发的，
        不设上限时一句「/歌词 同步 999999」就能让后台任务跑上一整天。
        """
        raw = VCPediaMixin._matched_text(kwargs, key, text, index)
        if not raw.isdigit():
            return 0
        value = int(raw)
        return min(value, maximum) if maximum > 0 else value

    def _clip_lyrics(self, lyrics: str) -> str:
        """给工具返回用的歌词限长。

        工具返回值会整个进 LLM 上下文，不加限制时一个超长（或被恶意写长）
        的词条就能一次灌进几十 KB，白白吃掉大量 token。
        """
        text = (lyrics or "").strip()
        if not text:
            return ""
        limit = int(getattr(self.config.plugin, "lyric_preview_chars", 120) or 0) * 4
        if limit <= 0 or len(text) <= limit:
            return text
        lines = text.splitlines()
        kept: list[str] = []
        used = 0
        for line in lines:
            if used + len(line) + 1 > limit:
                break
            kept.append(line)
            used += len(line) + 1
        head = "\n".join(kept)
        total = len(lines)
        return f"{head}\n…（已截断，共 {total} 行）"

    def _sync_denied(self, kwargs: dict) -> str:
        """重任务命令的管理员校验。返回非空表示拒绝，并直接作为回复文案。

        被判定的命令（`/歌词 同步`、`/歌词 补歌词`、`/歌词 重抓`）会向 VCPedia
        连发成百上千次请求，所以默认「关闭」而不是默认「人人可用」：

        - 本机控制台（宿主传入 ``is_local_operator``）按 ``allow_local_operator`` 放行；
        - 配了 ``crawler.sync_admin_ids`` → 只有名单内的 QQ 号能触发；
        - 没配 → 拒绝，并提示去配置；
        - 名单配了但取不到发送者 QQ 号 → 同样拒绝（fail-closed），
          日志里打出可用字段名，方便真机上确认该填哪个字段。

        之所以把「未配置」当拒绝：留空在多数人那里是「没注意到这个开关」，
        而不是「想让所有人用」，而一次误触就是几千次外部请求。
        """
        if self.config.crawler.allow_local_operator and bool(kwargs.get("is_local_operator")):
            return ""

        raw = str(getattr(self.config.crawler, "sync_admin_ids", "") or "").strip()
        admins = {x.strip() for x in raw.split(",") if x.strip()}
        if not admins:
            return (
                "重任务命令默认关闭。请在插件配置里填入允许触发的 QQ 号后再试："
                "MaiBot dashboard → 插件 → 中V歌词识别 → 配置 → "
                "「同步与权限」页签 → 「管理员 QQ 号」（多个用英文逗号分隔）。"
            )

        sender = ""
        for field in _SENDER_ID_FIELDS:
            value = kwargs.get(field)
            if value not in (None, ""):
                sender = str(value).strip()
                break
        if not sender:
            # 首次触发时把可用字段打出来，方便真机上确认该填哪个字段名
            if not self._probed_command:
                self._probed_command = True
                self.ctx.logger.warning(
                    "[诊断] 同步命令未能识别发送者字段（可用字段=%s）。"
                    "sync_admin_ids 已配置但取不到 QQ 号，本次按安全默认拒绝",
                    sorted(kwargs.keys()),
                )
            return "未能识别发送者 QQ 号，出于安全考虑已拒绝（详见日志）。"
        if sender in admins:
            return ""
        return (
            "这个命令只有管理员能触发：请让管理员把你的 QQ 号加进插件配置的"
            "「同步与权限」页签 →「管理员 QQ 号」。"
        )

    async def _reply(self, stream_id: str, text: str) -> tuple[bool, str, int]:
        """统一回复：确实发出去才返回拦截级别 2，否则返回 0 让 bot 接一句话。

        直接固定返回 2 时，一旦 send 失败（如能力未授权）用户会看到
        「命令石沉大海」——连句报错都没有。
        """
        sent = False
        if stream_id:
            try:
                result = await self.ctx.send.text(text, stream_id)
                sent = result if isinstance(result, bool) else True
            except Exception as exc:  # noqa: BLE001
                self.ctx.logger.error("歌词库: 回复发送失败: %s", exc, exc_info=True)
        return True, text, 2 if sent else 0

    @property
    def store(self) -> SongStore:
        if self._store is None:
            raise RuntimeError("歌曲库未初始化，请检查 data_dir 权限或插件是否启用")
        return self._store

    def _categories(self) -> list[str]:
        raw = self.config.crawler.categories or ""
        cats = [c.strip() for c in raw.replace("，", ",").split(",") if c.strip()]
        return cats or ["Category:洛天依歌曲"]

    def _get_client(self) -> VCPediaClient:
        if self._client is None:
            crawler = self.config.crawler
            self._client = VCPediaClient(
                base_url=crawler.base_url,
                cookie_file=Path(self.ctx.paths.data_dir) / COOKIE_FILE,
                timeout=float(crawler.timeout),
                interval=float(crawler.request_interval),
                logger=self.ctx.logger,
                ca_bundle=str(crawler.ca_bundle or ""),
                user_agent_mode=str(getattr(crawler, "user_agent_mode", "auto") or "auto"),
                anubis_mode=str(getattr(crawler, "anubis_mode", "passive") or "passive"),
            )
        return self._client

    def _get_syncer(self) -> VCPediaSyncer:
        if self._syncer is None:
            self._syncer = VCPediaSyncer(
                client=self._get_client(),
                store=self.store,
                logger=self.ctx.logger,
                max_fail=int(self.config.crawler.max_fail),
                # 每首回调一次，/歌词 状态 才能看到实时进度（回调只是记个引用，很便宜）
                progress_every=1,
                progress_cb=self._on_sync_progress,
                archive_raw=bool(getattr(self.config.crawler, "archive_raw", True)),
            )
        return self._syncer

    def _on_sync_progress(self, stats: SyncStats) -> None:
        """把同步器内部的统计对象交给插件，供 /歌词 状态 实时读取。

        syncer.run 自己会 new 一个 SyncStats，不回调的话 _sync_stats 一直停在
        cmd_sync 里那个空对象上，进度永远显示 0/?。
        """
        self._sync_stats = stats

    @staticmethod
    def _format_credits(song: dict) -> list[str]:
        labels = (
            ("uploader", "UP主"), ("singers", "演唱"), ("lyricist", "作词"),
            ("composer", "作曲"), ("arranger", "编曲"), ("mixer", "混音"),
            ("tuner", "调教"), ("mastering", "母带"), ("pv", "PV"),
            ("illustrator", "曲绘"),
        )
        return [f"{label}：{song[key]}" for key, label in labels if song.get(key)]

    def _format_song(self, song: dict, lyric_lines: int, page_url: bool = True) -> str:
        lines = [f"《{song['name']}》"]
        if song.get("year"):
            lines[0] += f"（{song['year']}）"
        lines.extend(self._format_credits(song))
        intro = (song.get("introduction") or "").strip()
        if intro:
            if len(intro) > 200:
                intro = intro[:200] + "…"
            lines.append(f"简介：{intro}")
        if lyric_lines > 0:
            lyrics = (song.get("lyrics") or "").strip()
            if lyrics:
                lyric_rows = lyrics.splitlines()
                shown = "\n".join(lyric_rows[:lyric_lines])
                total = len(lyric_rows)
                suffix = f"\n…（共 {total} 行）" if total > lyric_lines else ""
                lines.append(f"歌词：\n{shown}{suffix}")
        if page_url:
            lines.append(f"词条：{self._get_client().page_url(song['name'])}")
        return "\n".join(lines)

    # ---------- Command ----------

    @Command(
        "lyrics_help",
        description="显示歌词库的用法",
        pattern=r"^\s*[/／]\s*歌词\s*$",
    )
    async def cmd_help(self, stream_id: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        del kwargs
        text = (
            "歌词库用法：\n"
            "/歌词 状态 — 查看本地歌曲数量与同步进度\n"
            "/歌词 同步 [数量] — 从 VCPedia 增量同步（可限定本次抓取数量）\n"
            "/歌词 重抓 <歌名> — 重新抓取单个词条，刷新歌词/简介\n"
            "/歌词 补歌词 [数量] — 批量补全空歌词的条目（后台执行）\n"
            "/歌词 搜索 <关键词> — 按歌名/歌手/UP主搜索\n"
            "/歌词 歌曲 <歌名> — 查看歌曲详情与歌词\n"
            "/歌词 取消 — 中止正在进行的同步或补歌词\n"
            "/加歌 — 导入收件箱里的歌词文件\n"
            "注意：同步 / 重抓 / 补歌词属重任务，需要管理员先把你的 QQ 号加进"
            "插件配置的「同步与权限」页签；其余命令任何人都能用。\n"
            "也可以在聊天里直接问，我会自动查询歌曲库。"
        )
        return await self._reply(stream_id, text)

    @Command(
        "lyrics_status",
        description="查看歌词库数量与同步状态",
        pattern=r"^\s*[/／]\s*歌词\s+(?:状态|status)\s*$",
    )
    async def cmd_status(self, stream_id: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        del kwargs
        try:
            count = self.store.count()
            last = self.store.meta_get("last_sync_at")
            last_text = (
                time.strftime("%Y-%m-%d %H:%M", time.localtime(float(last))) if last else "从未同步"
            )
        except RuntimeError as exc:
            return False, f"歌曲库不可用：{exc}", 2

        running = self._sync_task is not None and not self._sync_task.done()
        lines = [
            f"本地歌曲：{count} 首",
            f"上次同步：{last_text}",
            f"爬取分类：{'、'.join(self._categories())}",
        ]
        if running and self._sync_stats:
            stats = self._sync_stats
            # processed 是 v2.24.0 新增的「已处理条数」；旧的 added+updated+failed
            # 口径在批量探测下会把「未变/负缓存命中」漏掉，进度永远到不了 100%。
            done = stats.processed or (stats.added + stats.updated + stats.failed + stats.notsong)
            if stats.total:
                lines.append(
                    f"同步进行中：已完成 {done}/{stats.total} "
                    f"（新增 {stats.added}，失败 {stats.failed}）"
                )
            else:
                # 枚举分类要几十秒，这期间 total 还是 0，别显示成 0/?
                lines.append("同步进行中：正在枚举词条…")
        elif running:
            lines.append("同步进行中：正在枚举词条…")
        lines.extend(self._probe_status_lines())
        if count == 0:
            lines.append("歌曲库为空，发送「/歌词 同步 100」先小批量试跑。")
        else:
            # 解析失败或词条本身没歌词章节的存量。解析器修好后，这个数可以
            # 直接看出还有多少首值得重抓。
            empty = self.store.count_empty_lyrics()
            if empty:
                cooldown = self._refill_cooldown()
                pending = self.store.count_empty_lyrics(cooldown) if cooldown > 0 else empty
                if cooldown > 0 and pending < empty:
                    lines.append(
                        f"歌词为空：{empty} 首（待补 {pending}，另 {empty - pending} 首近期已确认无歌词）"
                    )
                else:
                    lines.append(f"歌词为空：{empty} 首（「/歌词 重抓 歌名」单首补，或「/歌词 补歌词 50」批量补）")

        # 解析器自检：WebUI 禁用/启用会重跑 plugin.py，但依赖模块可能仍是
        # sys.modules 里的旧版。把结果摆在这里，用户一条命令就能判断要不要重启。
        ok, note = parser_selfcheck()
        if ok:
            lines.append(f"解析器自检：通过（{note}）")
        else:
            lines.append(f"解析器自检：不通过——{note}。请完整重启 MaiBot。")

        text = "\n".join(lines)
        return await self._reply(stream_id, text)

    @Command(
        "lyrics_sync",
        description="从 VCPedia 增量同步歌曲到歌词库（后台执行）",
        pattern=r"^\s*[/／]\s*歌词\s+(?:同步|sync)(?:\s+(?P<limit>\d+))?\s*$",
    )
    async def cmd_sync(self, stream_id: str = "", text: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        if not self.config.plugin.enabled:
            return False, "插件已禁用", 2
        if not self.config.crawler.allow_sync_command:
            return False, "同步命令已在配置中关闭", 2
        denied = self._sync_denied(kwargs)
        if denied:
            return False, denied, 2
        if self._sync_task and not self._sync_task.done():
            return False, "已有同步任务在跑，发送「/歌词 取消」可中止", 2
        if getattr(self, "_fetch_lock", None) is not None and self._fetch_lock.locked():
            return False, "后台自动探测正在跑（约 3 分钟），请稍后重试", 2

        limit = self._matched_int(kwargs, "limit", text, 2)
        limit = limit or int(self.config.crawler.sync_batch_limit)
        # 命令在群里谁都能发，显式条数夹到上限，避免一次排上跑不完的任务
        if limit > _MAX_SYNC_LIMIT:
            limit = _MAX_SYNC_LIMIT

        self._sync_stream = stream_id or ""
        self._sync_stats = SyncStats()
        self._sync_task = asyncio.create_task(self._run_sync(limit))
        # 回显分类：配置热更新依赖宿主对插件配置文件的监听，个别版本有延迟或
        # 根本没推（WebUI 结构化保存只写文件，推送靠文件监听兜底）。把分类说出来，
        # 用户当场就能发现改完没生效，而不是等一个小时的同步跑完才察觉。
        reply = (
            f"已开始同步（{'全量' if limit == 0 else f'最多 {limit} 首'}），"
            f"分类：{'、'.join(self._categories())}。"
            "完成后会回报结果；发送「/歌词 状态」可查看进度。"
        )
        return await self._reply(stream_id, reply)

    @Command(
        "lyrics_refetch",
        description="重新抓取单个词条并刷新入库（常规同步不更新已入库的歌）",
        pattern=r"^\s*[/／]\s*歌词\s+(?:重抓|重取|refetch)\s+(?P<name>\S.*?)\s*$",
    )
    async def cmd_refetch(
        self, stream_id: str = "", text: str = "", **kwargs: Any
    ) -> tuple[bool, str, int]:
        if not self.config.plugin.enabled:
            return False, "插件已禁用", 2
        if not self.config.crawler.allow_sync_command:
            return False, "同步命令已在配置中关闭", 2
        denied = self._sync_denied(kwargs)
        if denied:
            return False, denied, 2
        if self._sync_task and not self._sync_task.done():
            return False, "同步进行中，等它跑完再重抓单个词条", 2
        name = self._matched_text(kwargs, "name", text, 2)
        if not name:
            return False, "用法：/歌词 重抓 歌名", 2

        try:
            result = await asyncio.to_thread(self._refetch_one, name)
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.error("歌词库: 重抓 %s 失败: %s", name, exc, exc_info=True)
            return await self._reply(stream_id, f"重抓「{name}」失败：{exc}")

        if result is None:
            return await self._reply(stream_id, f"「{name}」不是歌曲页（无简介也无歌词），未入库")
        display, lyric_lines = result
        lines = [f"「{display}」重抓完成，歌词 {lyric_lines} 行"]
        if lyric_lines:
            # 重抓可能补上了此前为空的歌词；重建索引让新歌词立刻可被识别
            stats = SyncStats()
            stats.updated = 1
            note = await self._vcpedia_after_sync(stats)
            if note:
                lines.append(note)
            else:
                lines.append("（若歌词是新补的，已重建识别词库；基础词库已有的不重复索引）")
        else:
            ok, note = parser_selfcheck()
            if ok:
                lines.append(
                    "（解析器自检通过，说明这个页面结构特殊，"
                    "用 check_lyrics_parse.py 抓原始源码排查）"
                )
            else:
                lines.append(
                    f"（解析器自检不通过：{note}。磁盘文件可能已更新，但进程里还是旧模块，"
                    "请完整重启 MaiBot 再重抓一次）"
                )
        return await self._reply(stream_id, "\n".join(lines))

    def _refetch_one(self, name: str) -> Optional[tuple[str, int]]:
        """抓取单个词条并入库（在线程里跑）。返回 (歌名, 歌词行数)；非歌曲页返回 None。"""
        source = self._get_client().fetch_wikitext(name)
        if not source:
            raise VCPediaError(f"拉取词条「{name}」失败")
        parsed = parse_wikitext(name, source)
        if not (parsed.get("introduction") or parsed.get("lyrics")):
            return None
        old = self.store.get(name) or {}
        record = build_record(name, parsed, str(old.get("categories") or ""))
        self.store.upsert(record)
        lyric_lines = len(str(record.get("lyrics") or "").splitlines())
        return str(record.get("name") or name), lyric_lines

    @Command(
        "lyrics_refetch_batch",
        description="批量重抓歌词为空的词条，回填历史解析失败项（非歌曲页自动跳过）",
        pattern=r"^\s*[/／]\s*歌词\s+(?:补歌词|补歌|refetch_batch)(?:\s+(?P<limit>\d+))?\s*$",
    )
    async def cmd_refetch_batch(
        self, stream_id: str = "", text: str = "", **kwargs: Any
    ) -> tuple[bool, str, int]:
        if not self.config.plugin.enabled:
            return False, "插件已禁用", 2
        if not self.config.crawler.allow_sync_command:
            return False, "同步命令已在配置中关闭", 2
        denied = self._sync_denied(kwargs)
        if denied:
            return False, denied, 2
        if self._sync_task and not self._sync_task.done():
            return False, "已有同步/补歌词任务在跑，发送「/歌词 取消」可中止", 2
        limit = self._matched_int(kwargs, "limit", text, 2)
        limit = limit or int(self.config.crawler.sync_batch_limit)
        # 命令在群里谁都能发，显式条数夹到上限，避免一次排上跑不完的任务
        if limit > _MAX_SYNC_LIMIT:
            limit = _MAX_SYNC_LIMIT
        self._refetch_stop = False
        self._sync_stream = stream_id or ""
        self._sync_stats = SyncStats()
        self._sync_task = asyncio.create_task(self._run_refetch_batch(limit))
        return await self._reply(
            stream_id,
            f"已开始批量补歌词（最多 {limit} 首空歌词条目）… 完成后回报结果；"
            "发送「/歌词 取消」可中止。",
        )

    @Command(
        "lyrics_refetch_bilibili",
        description=(
            "批量回填歌曲库缺失的 B站原曲标识（只写 bilibili_aid/bvid 两列，"
            "不动歌词与创作者）；供点歌插件按原曲精确取流"
        ),
        pattern=(
            r"^\s*[/／]\s*歌词\s+"
            r"(?i:补bv|补b站|补bilibili|refetch_bilibili)"
            r"(?:\s+(?P<limit>\d+))?\s*$"
        ),
    )
    async def cmd_refetch_bilibili(
        self, stream_id: str = "", text: str = "", **kwargs: Any
    ) -> tuple[bool, str, int]:
        """回填 B站标识。

        为什么不复用「补歌词」：那条命令只挑**歌词为空**的条目（真机 2026-10-22
        实测 43 首全是确无歌词的，一首都没补回），而 B站标识缺失的是全部历史
        条目——两者要筛的对象完全不同。

        为什么只写两列：`upsert` 的语义是整体覆盖歌词与 9 个创作者字段，
        回填 B站标识时那样做等于把已同步的内容再刷一遍，没有收益还有风险。
        """
        if not self.config.plugin.enabled:
            return False, "插件已禁用", 2
        if not self.config.crawler.allow_sync_command:
            return False, "同步命令已在配置中关闭", 2
        denied = self._sync_denied(kwargs)
        if denied:
            return False, denied, 2
        if self._sync_task and not self._sync_task.done():
            return False, "已有同步/补歌词任务在跑，发送「/歌词 取消」可中止", 2
        limit = self._matched_int(kwargs, "limit", text, 2)
        limit = limit or int(self.config.crawler.sync_batch_limit)
        # 命令在群里谁都能发，显式条数夹到上限
        if limit > _MAX_SYNC_LIMIT:
            limit = _MAX_SYNC_LIMIT
        self._refetch_stop = False
        self._sync_stream = stream_id or ""
        self._sync_task = asyncio.create_task(self._run_refetch_bilibili(limit))
        return await self._reply(
            stream_id,
            f"已开始回填 B站标识（本批最多 {limit} 首，只写 B站两列，不动歌词）… "
            "完成后回报结果；发送「/歌词 取消」可中止。",
        )

    async def _run_refetch_bilibili(self, limit: int) -> None:
        """后台批量回填 B站标识。结果通过 _sync_stream 回报。"""
        try:
            names = self.store.songs_missing_bilibili(limit)
        except RuntimeError as exc:
            if self._sync_stream:
                await self.ctx.send.text(f"歌曲库不可用：{exc}", self._sync_stream)
            self._sync_stream = ""
            return
        if not names:
            if self._sync_stream:
                await self.ctx.send.text(
                    "库里所有歌曲都已有 B站标识，无需回填。", self._sync_stream
                )
            self._sync_stream = ""
            return
        # 网络抓取整体丢到线程，避免阻塞事件循环（与补歌词同一做法）
        try:
            result = await asyncio.to_thread(self._refetch_bilibili_worker, names)
        except Exception as exc:  # noqa: BLE001 - 回填失败要回报，不能静默
            self.ctx.logger.exception("VCPedia: 回填 B站标识异常: %s", exc)
            if self._sync_stream:
                await self.ctx.send.text(f"回填 B站标识异常：{exc}", self._sync_stream)
            self._sync_stream = ""
            self._refetch_stop = False
            return
        self._refetch_stop = False
        try:
            remaining = self.store.count_missing_bilibili()
        except Exception:  # noqa: BLE001 - 统计失败不影响主结果回报
            remaining = -1
        parts = [
            f"B站标识回填完成：检查 {result['tried']} 首，回填 {result['filled']} 首，"
            f"页面确无 bb_id {result['no_id']} 首"
        ]
        if result["errors"]:
            parts[0] += f"，失败 {result['errors']} 首"
        if result["stopped"]:
            parts[0] += "（已手动中止）"
        if remaining > 0:
            parts.append(f"库里仍缺 {remaining} 首，再发一次本命令可继续。")
        elif remaining == 0:
            parts.append("全覆盖：库里已无缺 B站标识的条目。")
        if self._sync_stream:
            await self.ctx.send.text("\n".join(parts), self._sync_stream)
        self._sync_stream = ""

    def _refetch_bilibili_worker(self, names: List[str]) -> dict:
        """线程内逐首抓 wikitext，只取 bb_id 写两列。返回统计。"""
        tried = filled = no_id = errors = 0
        client = self._get_client()
        for name in names:
            if self._refetch_stop:
                break
            tried += 1
            if tried % 10 == 0:
                self.ctx.logger.info("B站标识回填进度: %d/%d", tried, len(names))
            try:
                source = client.fetch_wikitext(name)
            except Exception as exc:  # noqa: BLE001 - 单首失败不影响整批
                self.ctx.logger.warning("回填 B站标识 %s 抓取失败: %s", name, exc)
                errors += 1
                continue
            if not source:
                errors += 1
                continue
            bili = parse_bilibili_id(source)
            if not (bili.get("aid") or bili.get("bvid")):
                no_id += 1
                continue
            try:
                if self.store.update_bilibili(name, bili.get("aid"), bili.get("bvid") or ""):
                    filled += 1
                else:
                    no_id += 1
            except Exception as exc:  # noqa: BLE001
                self.ctx.logger.warning("回填 B站标识 %s 写入失败: %s", name, exc)
                errors += 1
        return {
            "tried": tried,
            "filled": filled,
            "no_id": no_id,
            "errors": errors,
            "stopped": self._refetch_stop,
        }

    def _refill_cooldown(self) -> float:
        """补歌词的跳过窗口（秒）。配置单位是天，这里换算并做类型兜底。"""
        try:
            days = float(self.config.crawler.refill_cooldown_days)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, days) * 86400.0

    async def _run_refetch_batch(self, limit: int) -> None:
        """后台批量重抓空歌词条目。结果通过 _sync_stream 回报。"""
        cooldown = self._refill_cooldown()
        try:
            names = self.store.empty_lyric_names(limit, cooldown)
        except RuntimeError as exc:
            if self._sync_stream:
                await self.ctx.send.text(f"歌曲库不可用：{exc}", self._sync_stream)
            self._sync_stream = ""
            return
        if not names:
            if self._sync_stream:
                total = self.store.count_empty_lyrics()
                if cooldown > 0 and total:
                    await self.ctx.send.text(
                        f"空歌词条目共 {total} 首，但近期都已确认无歌词"
                        f"（{self.config.crawler.refill_cooldown_days:g} 天内跳过），暂无需重抓。"
                        "把 crawler.refill_cooldown_days 调小或设为 0 可强制重抓。",
                        self._sync_stream,
                    )
                else:
                    await self.ctx.send.text("没有需要补的空歌词条目。", self._sync_stream)
            self._sync_stream = ""
            return
        # 网络抓取整体丢到线程，避免阻塞事件循环；索引重建仍在事件循环线程做。
        try:
            result = await asyncio.to_thread(self._refetch_batch_worker, names)
        except Exception as exc:  # noqa: BLE001 - 补歌词失败要回报，不能静默
            self.ctx.logger.exception("VCPedia: 批量补歌词异常: %s", exc)
            if self._sync_stream:
                await self.ctx.send.text(f"批量补歌词异常：{exc}", self._sync_stream)
            self._sync_stream = ""
            self._refetch_stop = False
            return
        self._refetch_stop = False
        stats = SyncStats()
        stats.updated = result["refilled"]
        note = await self._vcpedia_after_sync(stats)
        parts = [
            f"批量补歌词完成：检查 {result['tried']} 首，补回歌词 {result['refilled']} 首，"
            f"确无歌词（非歌曲页/无歌词章节）{result['no_lyrics']} 首",
        ]
        if result["errors"]:
            parts[0] += f"，失败 {result['errors']} 首"
        if result["stopped"]:
            parts[0] += "（已手动中止，未处理完的条目下次仍可重抓）"
        if note:
            parts.append(note)
        if self._sync_stream:
            await self.ctx.send.text("\n".join(parts), self._sync_stream)
        self._sync_stream = ""

    def _refetch_batch_worker(self, names: List[str]) -> dict:
        """线程内逐个重抓（与单首 _refetch_one 同一套逻辑）。返回统计。"""
        tried = refilled = no_lyrics = errors = 0
        for name in names:
            if self._refetch_stop:
                break
            tried += 1
            if tried % 10 == 0:
                self.ctx.logger.info("补歌词进度: %d/%d", tried, len(names))
            try:
                res = self._refetch_one(name)
            except Exception as exc:  # noqa: BLE001
                self.ctx.logger.warning("补歌词 %s 失败: %s", name, exc)
                errors += 1
                continue
            if res is None or res[1] == 0:
                # 非歌曲页，或重抓回来仍无歌词（结构特殊/本来就没歌词）。
                # 打上检查时间戳，否则它永远排在队首、每批都被重抓一遍。
                no_lyrics += 1
                self.store.mark_lyrics_checked([name])
            else:
                refilled += 1
        return {
            "tried": tried,
            "refilled": refilled,
            "no_lyrics": no_lyrics,
            "errors": errors,
            "stopped": self._refetch_stop,
        }

    @Command(
        "lyrics_cancel",
        description="中止正在进行的歌词库同步或批量补歌词",
        pattern=r"^\s*[/／]\s*歌词\s+(?:取消|cancel)\s*$",
    )
    async def cmd_cancel(self, stream_id: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        del kwargs
        cancelled = []
        if self._syncer:
            self._syncer.stop()
        if self._sync_task and not self._sync_task.done():
            self._refetch_stop = True
            self._sync_task.cancel()
            cancelled.append("同步/补歌词")
        # 自动探测不占 _sync_task，要单独停（它的在途请求无法中断，
        # 只能在批次边界退出，所以文案要说清"最多等一个批次"）
        if self._probe is not None and self._fetch_lock.locked():
            cancelled.append("自动探测")
        if not cancelled:
            reply = "当前没有正在进行的同步/补歌词"
        elif "自动探测" in cancelled:
            reply = (
                f"已请求中止{'、'.join(cancelled)}；"
                "最多还要等当前批次（≤20 首，约 45 秒）跑完"
            )
        else:
            reply = f"已请求中止{'、'.join(cancelled)}"
        return await self._reply(stream_id, reply)

    #: 事件类型的展示名（库里存英文 kind，给用户看中文）
    _EVENT_LABELS = {
        "network": "网络", "http": "HTTP", "api": "API", "parse": "解析",
        "notsong": "非歌曲页", "degraded": "上游退化", "missing": "页面缺失",
        "redirect": "重定向", "renamed": "改名", "oversize": "词条过大",
        "write": "入库", "truncated": "分类截断", "cache": "缓存",
    }

    def _probe_status_lines(self) -> List[str]:
        """自动探测 / 近期事件 / 正文存档三行（供 /歌词 状态）。"""
        lines: List[str] = []
        try:
            if self._probe_enabled():
                last = self.store.meta_get("last_probe_at")
                last_text = (
                    time.strftime("%m-%d %H:%M", time.localtime(float(last)))
                    if last else "还没跑过"
                )
                nxt = self.store.meta_get("next_probe_at")
                next_text = (
                    time.strftime("%m-%d %H:%M", time.localtime(float(nxt)))
                    if nxt else "待排期"
                )
                summary = self.store.meta_get("last_probe_summary") or ""
                detail = summary[summary.index("（"):] if "（" in summary else ""
                lines.append(
                    f"自动探测：开启，上次 {last_text}{detail}，下次约 {next_text}"
                )
            else:
                lines.append(
                    "自动探测：关闭（要跟进上游改动，在配置里开启 crawler.probe_enabled，"
                    "约 170 请求/天）"
                )
            counts = self.store.event_counts(time.time() - 7 * 86400)
            if counts:
                parts = [
                    f"{self._EVENT_LABELS.get(k, k)} {v}"
                    for k, v in sorted(counts.items(), key=lambda kv: -kv[1])
                ]
                lines.append(f"近 7 天事件：{'，'.join(parts)}")
            else:
                lines.append("近 7 天事件：无")
            raw = self.store.raw_stats()
            pending = max(0, raw["total"] - raw["archived"])
            line = f"正文存档：已存 {raw['archived']}/{raw['total']} 首"
            if pending:
                line += f"（待补 {pending}）"
            lines.append(line)
        except Exception as exc:  # noqa: BLE001 - 状态页读不到也不能失败
            lines.append(f"抓取状态：读取失败（{exc}）")
        return lines

    @Command(
        "lyrics_failures",
        description="查看最近的抓取失败与上游退化事件",
        pattern=r"^\s*[/／]\s*歌词\s+(?:失败|故障|failures?)(?:\s+(?P<limit>\d+))?\s*$",
    )
    async def cmd_failures(
        self, stream_id: str = "", text: str = "", **kwargs: Any
    ) -> tuple[bool, str, int]:
        limit = self._matched_int(kwargs, "limit", text, 2, maximum=50) or 10
        try:
            events = self.store.recent_events(limit)
        except RuntimeError as exc:
            return False, f"歌曲库不可用：{exc}", 2
        except Exception as exc:  # noqa: BLE001
            return False, f"读取失败记录出错：{exc}", 2
        if not events:
            return await self._reply(stream_id, "最近没有失败或退化记录。")
        lines = [f"最近 {len(events)} 条抓取事件："]
        for event in events:
            stamp = time.strftime("%m-%d %H:%M", time.localtime(float(event.get("ts") or 0)))
            label = self._EVENT_LABELS.get(str(event.get("kind")), str(event.get("kind")))
            title = str(event.get("title") or "").strip() or "（无标题）"
            detail = str(event.get("detail") or "").strip()
            if len(detail) > 80:
                detail = detail[:80] + "…"
            lines.append(f"{stamp} [{label}] {title}：{detail}" if detail
                         else f"{stamp} [{label}] {title}")
        return await self._reply(stream_id, "\n".join(lines))

    @Command(
        "lyrics_search",
        description="在歌词库中搜索歌曲",
        pattern=r"^\s*[/／]\s*歌词\s+(?:搜索|查歌|search)\s+(?P<keyword>\S.*?)\s*$",
    )
    async def cmd_search(self, stream_id: str = "", text: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        keyword = self._matched_text(kwargs, "keyword", text, 2)
        if not keyword:
            return False, "用法：/歌词 搜索 <关键词>", 2
        try:
            songs = self.store.search(keyword, limit=int(self.config.plugin.max_results))
        except RuntimeError as exc:
            return False, f"歌曲库不可用：{exc}", 2
        if not songs:
            reply = f"没有找到与「{keyword}」相关的歌曲"
        else:
            blocks = []
            for song in songs:
                head = f"《{song['name']}》"
                if song.get("year"):
                    head += f"（{song['year']}）"
                extra = [song[k] for k in ("singers", "uploader") if song.get(k)]
                if extra:
                    head += " — " + "、".join(extra)
                blocks.append(head)
            reply = f"找到 {len(songs)} 首：\n" + "\n".join(blocks)
        return await self._reply(stream_id, reply)

    @Command(
        "lyrics_song",
        description="查看歌词库中的歌曲详情与歌词",
        pattern=r"^\s*[/／]\s*歌词\s+(?:歌曲|详情|song)\s+(?P<name>\S.*?)\s*$",
    )
    async def cmd_song(self, stream_id: str = "", text: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        name = self._matched_text(kwargs, "name", text, 2)
        if not name:
            return False, "用法：/歌词 歌曲 <歌名>", 2
        try:
            song = self.store.get(name)
            if song is None:
                hits = self.store.search(name, limit=1)
                song = hits[0] if hits else None
        except RuntimeError as exc:
            return False, f"歌曲库不可用：{exc}", 2
        if song is None:
            reply = (
                f"歌曲库里没有《{name}》。"
                f"可以发送「/歌词 同步」从 VCPedia 补充，或确认歌名是否正确。"
            )
        else:
            reply = self._format_song(song, int(self.config.plugin.detail_lyric_lines))
        return await self._reply(stream_id, reply)

    # ---------- 后台同步 ----------

    async def _run_sync(self, limit: int) -> None:
        # syncer 的构造必须在 try 内：客户端/cookie 文件异常时若逃出任务，
        # 用户只看到「已开始同步」就再无回音，异常也没人 retrieve。
        lock = getattr(self, "_fetch_lock", None)
        if lock is None:
            self._fetch_lock = lock = threading.Lock()
        if not lock.acquire(blocking=False):
            if self._sync_stream:
                await self.ctx.send.text(
                    "后台自动探测正在跑（约 3 分钟），请稍后重试。", self._sync_stream
                )
            self._sync_stream = ""
            return
        try:
            syncer = self._get_syncer()
            categories = self._categories()
            stats = await asyncio.to_thread(
                syncer.run, categories, int(self.config.crawler.category_depth), limit, False
            )
            self._sync_stats = stats
            note = await self._vcpedia_after_sync(stats)
        except asyncio.CancelledError:
            self.ctx.logger.info("VCPedia: 同步任务已取消")
            return
        except VCPediaError as exc:
            self.ctx.logger.warning("VCPedia: 同步失败: %s", exc)
            if self._sync_stream:
                await self.ctx.send.text(f"同步失败：{exc}", self._sync_stream)
            return
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.exception("VCPedia: 同步异常: %s", exc)
            if self._sync_stream:
                await self.ctx.send.text(f"同步异常：{exc}", self._sync_stream)
            return
        finally:
            lock.release()
        stream = self._sync_stream
        self._sync_stream = ""
        if stream:
            text = stats.summary()
            if note:
                text = f"{text}\n{note}"
            await self.ctx.send.text(text, stream)
        # 同步结果先发出去，标注再慢慢跑：就算 LLM 卡住/报错，
        # 用户也已经拿到同步结果（抓取有 PoW 成本，结果可见性优先）。
        # v2.24.2：标注不再关在 if stream: 里 —— WebUI 触发的同步 stream=""，
        # 之前整个调用被跳过，页面点「开始增量同步」永远不会自动标注。
        # 没有群会话时回执进任务摘要（stats.emotion_note），不往群里发。
        done, tried = await self._annotate_after_sync_report(stream)
        if tried:
            stats.emotion_note = f"（顺带完成 {done}/{tried} 首情绪标注）"

    async def _vcpedia_after_sync(self, stats: SyncStats) -> str:
        """同步成功后的收尾钩子，宿主可覆盖。

        返回值会追加到同步结果消息里。默认什么都不做。
        宿主在这里重建内存歌词索引——否则新爬的歌要等重启 MaiBot 才能被识别。
        """
        return ""

    # ---------- 同步后自动标注情绪标签 ----------

    def _annotate_config(self) -> Any:
        """取情绪标注配置；老配置缺 emotion 段时回退到内置默认值。"""
        cfg = getattr(self.config, "emotion", None)
        if cfg is None:  # 配置未热重载到新段时兜底，避免同步直接炸
            from types import SimpleNamespace

            return SimpleNamespace(
                annotate_on_sync=False,
                annotate_on_sync_limit=30,
                llm_task="utils",
                llm_model="",
                annotate_timeout_ms=20000,
                annotate_budget_seconds=180,
            )
        return cfg

    async def _annotate_pending_emotions(self, limit: int) -> tuple[int, int]:
        """给待标注的歌打情绪标签，返回 (成功数, 尝试数)。

        新歌优先（id 倒序），保证刚同步进来的歌先被标上；历史存量交给离线脚本。
        任何失败都只在内部消化：绝不向外抛异常，绝不影响同步结果。
        """
        cfg = self._annotate_config()
        try:
            songs = await asyncio.to_thread(
                self.store.pending_emotions, max(1, int(limit)), True
            )
        except Exception as exc:  # noqa: BLE001 - 取队列失败不应影响同步
            self.ctx.logger.warning("情绪标注: 取待标注队列失败: %s", exc)
            return 0, 0
        if not songs:
            return 0, 0

        done = fails = 0
        deadline = time.monotonic() + max(1, int(cfg.annotate_budget_seconds))
        timeout_s = max(0.5, int(cfg.annotate_timeout_ms) / 1000.0)
        # MaiBot 1.2.5 起「模型任务名」与「具体模型名」是两个参数（详见 runtime-gotchas §47）：
        # 旧写法把任务名塞进 model=，升级后会变成「找不到名为 utils 的模型」而整条标注链路失效。
        llm_kwargs: dict = {}
        _task = str(getattr(cfg, "llm_task", "") or "").strip()
        _model = str(getattr(cfg, "llm_model", "") or "").strip()
        if _task:
            llm_kwargs["task_name"] = _task
        if _model:
            llm_kwargs["model"] = _model

        for song in songs:
            if fails >= 3:  # 熔断：连续失败多半是模型路由/鉴权问题，别空转
                break
            if time.monotonic() > deadline:  # 总预算：超时剩下的下轮继续
                self.ctx.logger.info(
                    "情绪标注: 本轮时间预算用尽，已标 %d 首，剩余下轮继续", done
                )
                break
            name = str(song.get("name") or "")
            try:
                raw = await asyncio.wait_for(
                    self.ctx.llm.generate(
                        build_prompt(name, song.get("lyrics")),
                        temperature=0.2,
                        **llm_kwargs,
                    ),
                    timeout=timeout_s,
                )
                tags = parse_tags(extract_llm_text(raw))
                if not tags:
                    raise ValueError("LLM 未返回有效标签")
                await asyncio.to_thread(self.store.mark_emotion, song["safe_name"], tags)
                done += 1
                fails = 0
            except Exception as exc:  # noqa: BLE001 - 单首失败只记录，继续下一首
                fails += 1
                self.ctx.logger.warning("情绪标注: 《%s》失败: %s", name, exc)

        if fails >= 3:
            self.ctx.logger.error(
                "情绪标注连续失败 3 次，本轮中止（本次 task_name=%r model=%r）。处置三选一："
                "① 在 model_config.toml 给任务 plugin.%s 配一个文本生成模型；"
                "② 插件配置 emotion.llm_task 填任务名（如 planner / replyer），"
                "要直连某个具体模型则填 emotion.llm_model；"
                "③ 不需要就把 emotion.annotate_on_sync 设为 false。",
                _task,
                _model,
                self._plugin_id_for_log(),
            )
        return done, len(songs)

    def _plugin_id_for_log(self) -> str:
        """日志里回显插件 id，方便直接照抄去 model_config.toml 配置。"""
        try:
            return str(getattr(self, "plugin_id", "") or "org.mai-mai.cv-lyric-context")
        except Exception:  # noqa: BLE001
            return "org.mai-mai.cv-lyric-context"

    async def _annotate_after_sync_report(self, stream: str) -> tuple[int, int]:
        """同步结果发出后再补一条标注回执，返回 (成功数, 尝试数)。

        QQ 命令触发时 stream 非空，额外发一条群回执；WebUI 触发时 stream=""，
        不往群里发，结果由调用方写进任务摘要（stats.emotion_note）。
        异常一律吞掉：标注失败绝不影响同步结果。
        """
        cfg = self._annotate_config()
        if not bool(getattr(cfg, "annotate_on_sync", False)):
            return 0, 0
        try:
            done, tried = await self._annotate_pending_emotions(
                int(getattr(cfg, "annotate_on_sync_limit", 30))
            )
        except Exception as exc:  # noqa: BLE001 - 双重保险，绝不影响同步
            self.ctx.logger.warning(
                "同步后情绪标注异常（不影响入库）: %s", exc, exc_info=True
            )
            return 0, 0
        if tried and stream:
            await self.ctx.send.text(f"（顺带完成 {done}/{tried} 首情绪标注）", stream)
        return done, tried

    # ---------- Tool ----------

    @Tool(
        "search_vcpedia_song",
        description=(
            "在本地 VCPedia 歌曲库中按歌名、歌手或 UP 主搜索中文 VOCALOID 歌曲，"
            "返回歌名、演唱、UP主、作词作曲等元信息与歌词片段。"
            "当用户提到某首中V歌曲、问某首歌是谁唱的/谁做的，或想确认歌曲信息时使用。"
            "本地库没有结果时可以提示用户先同步。"
        ),
        parameters=[
            ToolParameterInfo(
                name="keyword",
                param_type=ToolParamType.STRING,
                description="搜索关键词，如歌名「普通DISCO」、歌手「洛天依」或 UP 主名",
                required=True,
            ),
        ],
    )
    async def tool_search_song(self, keyword: str, **kwargs: Any) -> dict[str, str]:
        del kwargs
        if not self.config.plugin.enabled:
            return {"content": "歌词库当前已禁用。"}
        try:
            songs = self.store.search(keyword, limit=int(self.config.plugin.max_results))
        except RuntimeError as exc:
            return {"content": f"歌曲库不可用：{exc}"}
        if not songs:
            return {
                "content": (
                    f"本地 VCPedia 歌曲库中没有找到与「{keyword}」相关的歌曲。"
                    "可以让用户发送「/歌词 同步」从 VCPedia 补充数据。"
                )
            }
        preview = int(self.config.plugin.lyric_preview_chars)
        blocks = []
        for song in songs:
            head = f"《{song['name']}》"
            if song.get("year"):
                head += f"（{song['year']}）"
            lines = [head, *self._format_credits(song)]
            intro = (song.get("introduction") or "").strip()
            if intro:
                lines.append(f"简介：{intro[:preview]}")
            lyrics = (song.get("lyrics") or "").strip()
            if lyrics:
                lines.append("歌词片段：" + "\n".join(lyrics.splitlines()[:5]))
            blocks.append("\n".join(lines))
        return {"content": f"找到 {len(songs)} 首相关歌曲：\n\n" + "\n\n---\n\n".join(blocks)}

    @Tool(
        "get_vcpedia_lyrics",
        description=(
            "按歌名取本地 VCPedia 歌曲库中的完整歌词。"
            "当用户想看某首中V歌曲的歌词、要接歌词、或确认某句歌词的出处时使用。"
            "也可以用歌词片段反查歌名。"
        ),
        parameters=[
            ToolParameterInfo(
                name="song_name",
                param_type=ToolParamType.STRING,
                description="歌名；若填的是一句歌词，会自动按歌词内容反查",
                required=True,
            ),
        ],
    )
    async def tool_get_lyrics(self, song_name: str, **kwargs: Any) -> dict[str, str]:
        del kwargs
        if not self.config.plugin.enabled:
            return {"content": "歌词库当前已禁用。"}
        name = (song_name or "").strip()
        if not name:
            return {"content": "需要提供歌名或歌词片段。"}
        try:
            song = self.store.get(name)
            if song is None:
                hits = self.store.search_lyrics(name, limit=3)
                if not hits:
                    hits = self.store.search(name, limit=3)
                if not hits:
                    return {
                        "content": (
                            f"本地歌曲库里没有《{name}》，也没匹配到包含该内容的歌词。"
                            "可以让用户发送「/歌词 同步」从 VCPedia 补充数据。"
                        )
                    }
                if len(hits) == 1:
                    song = hits[0]
                else:
                    names = "、".join(f"《{h['name']}》" for h in hits)
                    song = hits[0]
                    head = f"找到多首可能的歌曲：{names}\n以下为《{song['name']}》的歌词：\n\n"
                    lyrics = (song.get("lyrics") or "").strip()
                    return {
                        "content": head + (self._clip_lyrics(lyrics)
                                           if lyrics else "（该词条暂无歌词）")
                    }
        except RuntimeError as exc:
            return {"content": f"歌曲库不可用：{exc}"}

        lyrics = (song.get("lyrics") or "").strip()
        header = f"《{song['name']}》"
        credits = self._format_credits(song)
        if credits:
            header += "\n" + "\n".join(credits)
        if not lyrics:
            return {"content": f"{header}\n（该词条暂无歌词）"}
        clipped = self._clip_lyrics(lyrics)
        return {"content": f"{header}\n歌词：\n{clipped}"}

    # ---------- 氛围选歌（v2.5.0）----------

    @Tool(
        "recommend_cv_song",
        description=(
            "从本地中V歌曲库里按情绪氛围推荐歌曲。曲库歌曲都带有情绪标签"
            "（甜美/温柔/积极/帅气/搞怪/伤感/愤怒），工具会按标签匹配、"
            "排除最近刚推荐过的歌，并优先返回目标歌手（默认洛天依）演唱的歌曲。"
            "当用户想听歌、让你点歌/推歌、聊天氛围适合安利一首歌，"
            "或你想用一首歌回应对方情绪时使用。"
            "调用前先根据当前对话氛围从 7 个标签里挑 1~2 个最贴切的传入。"
        ),
        parameters=[
            ToolParameterInfo(
                name="emotion_tags",
                param_type=ToolParamType.STRING,
                description=(
                    "目标情绪标签，从「甜美、温柔、积极、帅气、搞怪、伤感、愤怒」中选，"
                    "多个用「、」分隔。对话低落压抑时优先温柔/积极/甜美，"
                    "避免继续压低气氛。"
                ),
                required=True,
            ),
            ToolParameterInfo(
                name="count",
                param_type=ToolParamType.STRING,
                description="推荐数量，1-10 的数字，默认 3",
                required=False,
            ),
        ],
    )
    async def tool_recommend_song(
        self, emotion_tags: str = "", count: str = "", **kwargs: Any
    ) -> dict[str, str]:
        del kwargs
        rec = self.config.recommend
        if not rec.recommend_enabled:
            return {"content": "歌曲推荐功能当前已关闭。"}
        if not self.config.plugin.enabled:
            return {"content": "歌词库当前已禁用。"}

        # 1) 解析标签：与白名单取交集，顺序按白名单（提示词展示稳定）
        wanted = [t.strip() for t in str(emotion_tags or "").replace("，", "、").split("、")]
        hits = [t for t in EMOTION_TAGS if t in wanted]
        if not hits:
            return {
                "content": (
                    "未识别到有效的情绪标签。请从「甜美、温柔、积极、帅气、搞怪、"
                    "伤感、愤怒」中选择后再调用。"
                )
            }
        try:
            n = max(1, min(10, int(str(count or "").strip() or rec.recommend_count)))
        except ValueError:
            n = int(rec.recommend_count)

        # 2) 候选：按标签匹配；库里没标注或全部未命中时回退到已标注全集
        try:
            candidates = self.store.search_by_emotion(hits, limit=200)
            if not candidates:
                candidates = self.store.all_annotated_songs(limit=200)
        except RuntimeError as exc:
            return {"content": f"歌曲库不可用：{exc}"}
        if not candidates:
            return {
                "content": (
                    "曲库还没有可推荐的数据。可以让用户发送「/歌词 同步」同步歌曲，"
                    "并在开发机运行 annotate_emotions.py 批量标注情绪标签。"
                )
            }

        targets = [t.strip() for t in rec.target_singers.split(",") if t.strip()]
        known = [k.strip() for k in rec.known_virtual_singers.split(",") if k.strip()]
        recent = getattr(self, "_recent_recommends", None)
        maxlen = max(1, int(rec.soft_exclude_size))

        random.shuffle(candidates)
        picks: List[tuple[Any, str]] = []
        picked_names: List[str] = []
        for song in candidates:
            name = str(song.get("name") or "")
            if name in (recent or ()):  # 软排除最近推荐过的
                continue
            ok, note = check_singer(
                str(song.get("singers") or ""), targets, known,
                allow_unknown=bool(rec.allow_unknown_singer),
            )
            if not ok:
                continue
            picks.append((song, note))
            picked_names.append(name)
            if len(picks) >= n:
                break

        if not picks:
            # 回退也全军覆没（比如目标歌手的歌全都推荐过了）→ 不动队列
            return {
                "content": (
                    "曲库里暂时没有符合这个氛围、且歌手合适的歌可以推荐，"
                    "可以换个标签描述，或过一会儿再试。"
                )
            }

        # 3) 只在成功返回候选后更新软排除队列，失败不污染
        if recent is not None:
            recent.extend(picked_names)
            while len(recent) > maxlen:
                recent.popleft()

        lines = [f"按「{'、'.join(hits)}」氛围从曲库挑了 {len(picks)} 首："]
        for song, note in picks:
            intro = (song.get("introduction") or "").strip().replace("\n", " ")
            line = f"《{song['name']}》｜{note or '歌手未知'}"
            song_tags = self.store.parse_emotion(song.get("emotion"))
            if song_tags:
                line += f"｜{'、'.join(song_tags)}"
            if intro:
                line += f"｜{intro[:80]}"
            lines.append(line)
        lines.append("请结合当前对话，用你自己的口吻把歌安利出去，不要罗列以上原始信息。")
        return {"content": "\n".join(lines)}

"""后台自动探测调度：按间隔跑一次 revid 探测，无人值守地跟进上游改动。

设计约束（按重要性）：

1. **不阻塞事件循环**：抓取逻辑是同步阻塞的，全部丢进 ``asyncio.to_thread``；
2. **首跑延迟 10~70 分钟**：避开宿主启动高峰（那时各插件都在建索引）；
3. **周期带抖动**：默认 168h ± 40min（v2.24.5 起；v2.24.4 曾为 72h，更早为 24h；
   可由 ``probe_interval_hours`` 配置覆盖），抖动是随机的，避免多实例在整点形成尖峰；
   同一台机器上还有别的插件在打同一个站点，抖动是唯一可行的错峰手段；
4. **失败只警告不退出**：一次失败按 15min 起、翻倍、封顶 6h 重试，循环永不终止；
5. **停止要快**：``stop()`` 最多等 2 秒——线程里的在途请求无法被 cancel 打断，
   超时就放手，让它自己收尾。

仅依赖标准库，不 import 宿主 SDK，便于离线单测。
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Callable, Optional, Tuple

#: 首跑延迟区间（秒）：10~70 分钟。
DEFAULT_FIRST_DELAY: Tuple[float, float] = (600.0, 4200.0)
#: 周期抖动（分钟）。
DEFAULT_JITTER_MINUTES = 40.0
#: 两次运行之间的最小间隔（秒），防止配置写 0 后把站点打爆。
MIN_INTERVAL_SECONDS = 300.0
#: 失败重试的起点与上限（秒）。
FAIL_BACKOFF_START = 900.0
FAIL_BACKOFF_MAX = 6 * 3600.0


class ProbeScheduler:
    """周期执行一次探测的调度器（asyncio 任务）。"""

    def __init__(
        self,
        run_fn: Callable[[], None],
        logger: logging.Logger,
        *,
        enabled: bool = False,
        interval_hours: float = 168.0,
        jitter_minutes: float = DEFAULT_JITTER_MINUTES,
        first_delay: Tuple[float, float] = DEFAULT_FIRST_DELAY,
        on_next: Optional[Callable[[float], None]] = None,
    ) -> None:
        """``run_fn`` 是无参同步函数（内部自行完成一次探测）；``on_next``
        在每次排定期后收到下一次运行的绝对时间戳，供写 ``sync_meta`` 展示。"""
        self.run_fn = run_fn
        self.logger = logger
        self.enabled = bool(enabled)
        self.interval_hours = max(0.0, float(interval_hours or 0.0))
        self.jitter_minutes = max(0.0, float(jitter_minutes or 0.0))
        self.first_delay = first_delay
        self.on_next = on_next
        self._task: Optional[asyncio.Task] = None
        self._stopped = False

    @property
    def running(self) -> bool:
        """调度任务是否在跑。"""
        return self._task is not None and not self._task.done()

    async def start(self) -> bool:
        """启动循环。未启用、已在运行、取不到事件循环时返回 False。"""
        if not self.enabled:
            return False
        if self.running:
            return True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 同步上下文（smoke test / CLI 脚本）里没有事件循环，静默跳过
            self.logger.debug("自动探测：当前无事件循环，跳过启动")
            return False
        self._stopped = False
        self._task = loop.create_task(self._loop())
        return True

    async def stop(self) -> None:
        """停止循环，最多等 2 秒；线程里的在途请求无法中断，超时即放手。"""
        self._stopped = True
        task = self._task
        self._task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        except Exception as exc:  # noqa: BLE001 - 收尾阶段不抛
            self.logger.debug("自动探测：停止时忽略异常 %s", exc)

    def _next_delay(self, backoff: float) -> float:
        """算下一次的间隔：失败退避优先，否则周期 + 抖动。"""
        if backoff > 0:
            return max(MIN_INTERVAL_SECONDS, backoff)
        base = self.interval_hours * 3600.0
        jitter = random.uniform(-self.jitter_minutes, self.jitter_minutes) * 60.0
        return max(MIN_INTERVAL_SECONDS, base + jitter)

    async def _loop(self) -> None:
        """调度主循环。异常只警告，循环永不自行终止。"""
        await asyncio.sleep(random.uniform(*self.first_delay))
        backoff = 0.0
        while not self._stopped:
            try:
                await asyncio.to_thread(self.run_fn)
                backoff = 0.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("VCPedia 自动探测失败: %s", exc)
                backoff = min(FAIL_BACKOFF_MAX, (backoff or FAIL_BACKOFF_START) * 2)
            delay = self._next_delay(backoff)
            if self.on_next is not None:
                try:
                    self.on_next(time.time() + delay)
                except Exception as exc:  # noqa: BLE001
                    self.logger.debug("自动探测：写下次时间失败 %s", exc)
            await asyncio.sleep(delay)

# 更新日志

`cv_lyric_context`（中V歌词识别 · 歌曲库）的版本变更记录。

- 版本号以 `_manifest.json` 的 `version` 字段为准，插件中心与 WebUI 读同一个值。
- 遵循语义化版本：`MAJOR.MINOR.PATCH`——新能力升 MINOR，行为修复升 PATCH，
  影响已部署实例行为的改动一律升 MINOR 并在条目标题里点明。
- 新条目加在文件顶部。日期为提交日期（Asia/Shanghai）。

---

## [2.24.5] - 2026-12-21

### 默认值收紧：`probe_interval_hours` 默认 72h → 168h（7 天，仍为字段上限）

**依据**（2026-12-21 分页抓取 VCPedia recentchanges 4000 条，UTC 11-26 14:04 → 12-21 12:17，
约 25 天）：库内歌曲 26/26 天每天都有改动（日均独立 57.7 首、中位 34、单日最高 235；
≥50 首/天的有 10 天），新歌曲页粗筛 75 个（2.9/天）——没有"安静日"可省，间隔调大只改变
攒批长度。按累计改动估算请求量（固定 ~203/轮 + 正文 ~改动/20 批）：3 天 ≈ 71 请求/天，
4 天 ≈ 54，5 天 ≈ 44，**7 天 ≈ 32 请求/天**（固定探测成本约减半）。

**改动**：

- `crawler.probe_interval_hours` 默认 **72 → 168**（7 天 ±40 分钟抖动）；字段范围仍为
  `ge=1.0, le=168.0`（上限未动，用户明确保留）。5 处同步改齐：`plugin.py` 字段默认与描述、
  `vcpedia_mixin` 缺配置兜底、`vcpedia_probe.ProbeScheduler` 默认、README 示例与配置表、
  模块注释。
- `tests/test_safe_defaults.py` 断言同步改为 168 / 168h ±40min。
- `probe_enabled` 仍默认 `False`；`anubis_mode` 仍默认 `passive`；`probe_daily_request_budget`
  仍默认 `600`。
- 兼容声明：`_manifest.json` 的 `host_application.max_version` 由 `1.4.99` 放宽到
  `1.5.99`（覆盖 MaiBot 1.5.x；`sdk` 区间 `2.1.0~2.23.99` 未变）。

**注意**：已生成 `config.toml` 里显式写着的 `probe_interval_hours = 72.0` 不会被自动改写，
老实例需手动改成 `168`（或删键取默认）。

---

## [2.24.4] - 2026-12-21

### 默认值收紧：自动探测周期 24h → 72h、`anubis_mode` 默认 auto → passive

**背景**：① VCPedia 2026-12-13 公告「数据获取声明」：不支持未经授权的自动化程序访问，
长期自动化访问须申请「例外豁免」；robots `Crawl-delay: 30`。② 盘点站点近 3 天改动
（近 500 条，UTC 12-18 05:04 → 12-21 05:29）：457 次编辑 + 43 个新页，命中库内歌曲
250 次 / 209 首（12-19 单日批量小改 186 次）；库内仍有 169 首 revid 落后待下轮同步。

**改动（产品默认；`probe_enabled` 保持 `False`、`probe_daily_request_budget` 保持 `600`）**：

- `crawler.probe_interval_hours` 默认 **24 → 72**（3 天一轮，±40 分钟抖动；折合约 57 请求/天）。
  5 处同步改齐：`plugin.py` 字段默认、`vcpedia_mixin` 缺配置兜底、`vcpedia_probe.ProbeScheduler`
  构造默认、README 示例与配置表、模块注释。
- `crawler.anubis_mode` 默认 **auto → passive**（永不解题，只报错；PoW 代码保留，需显式配置
  `auto`/`active` 才启用）。同步改齐 `plugin.py` 字段默认与描述、`vcpedia_mixin` 兜底、
  `vcpedia_client.VCPediaClient` 构造默认与非法值回退默认、README 与模块 docstring。
- **顺带修复**：`vcpedia_client._ensure_auth` 此前只在 `anubis_mode == "auto"` 时提前返回，
  `passive` 首次请求会掉进 `solve_challenge()` 抛错（无既有 cookie 时连正常 200 的站点都访问不了）。
  现改为 `auto` / `passive` 均不预解；`passive` 仅在被显式 `force` 触发时拒绝解题并报错。
- README「反爬与礼貌爬取」段更新为 12-05 实测结论（自报身份 200 / 浏览器 UA 418 / 裸库 567）
  与 12-13 公告；删除 11-28 过时判断。
- 回归：新增 `tests/test_safe_defaults.py`（6 条：配置默认值、调度器默认 72h±40min、
  client 默认 passive 且正常请求不触碰解题、passive 遇挑战只报错不发解题请求、auto 不预解、
  passive `_ensure_auth(force=True)` 拒绝）。

**注意**：已生成的 `config.toml` 里显式写着的 `anubis_mode = "auto"` 不会被本版本自动改写，
需要手动改成 `"passive"` 才在既有实例生效。

---

## [2.24.3] - 2026-12-21

### 修复：后台自动探测入库后不重建识别词库、不自动标注

**现象**：`crawler.probe_enabled = true` 时，自动探测抓到的新歌/更新直接入库，
但既不会进内存歌词索引（要等下一次有 added/updated 的手动同步、某首重抓补词或重启 MaiBot
才生效），也不会进自动标注链路——探测写入的新歌带着空标签躺在待标注队列里。
运行库核对：12-12 / 12-13 入库的 id 8284–8291 正是探测写入（`last_probe_summary` 记 12-13
「新增 2，更新 3」），至今全部未标注，是 572 存量的组成部分。

**根因**：收尾两件事（`_vcpedia_after_sync` 重建索引、`_annotate_after_sync_report` 自动标注）
只挂在手动同步 `_run_sync` 上；`_probe_once` 由 `ProbeScheduler` 丢进工作线程执行，
只做了 `syncer.run(mode="probe")` + 日志，没有事件循环也调不了这两个 async 方法。

**改法**：

- `_start_probe` 记下主事件循环 `_probe_loop`（`_vcpedia_init` 里初始化为 `None`）。
- `_probe_once` 在释放 `_fetch_lock` 后调用 `_probe_after_sync(stats)`：用
  `asyncio.run_coroutine_threadsafe` 把协程投回主循环并等待完成，依次执行
  `await _vcpedia_after_sync(stats)`（重建识别词库，结果写 info 日志）和
  `_annotate_after_sync_report("")`（自动标注；探测没有群会话，不发群消息，回执写
  `stats.emotion_note`，随后的「自动探测结束——…」日志摘要可见）。
- 收尾异常一律只记 warning，不影响已入库的探测结果；取不到事件循环（脚本/单测直调）时
  跳过收尾并告警。抓取锁不覆盖收尾阶段（与手动同步一致，收尾是线程池/LLM 工作）。
- 回归：`tests/test_emotion_sync_annotation.py` 增 2 条（探测后重建索引 + 标注 + 不发消息；
  无循环时安全跳过）。

---

## [2.24.2] - 2026-12-21

### 修复：WebUI 页面触发同步永远不跑自动标注

**真机现象**：配置 `emotion.annotate_on_sync = true`，从 WebUI 看板点「开始增量同步」
后 50 首更新完成，但曲库里最近 800 首新歌只有约两成有情感标签，看板「待标注」还一直
显示 200。

**根因**（两处叠加）：

- `_run_sync` 里 `await self._annotate_after_sync_report(stream)` 被写在 `if stream:`
  分支内；而 WebUI 触发同步时 `vcpedia_webui._webui_start_task` 会设
  `self._sync_stream = ""`（页面没有群会话）→ **页面点的同步一次都不会进标注链路**，
  只有 QQ 命令 `/歌词 同步` 才会。运行库核对：最新 40 首待标注恰为 id 8252–8291
  连号全未标注，与「10:39 的页面同步后 0 首被标」完全吻合。
- 即便走 QQ 命令，`annotate_on_sync_limit=30` + `annotate_budget_seconds=180`
  也追不上大批量入库（例如 11-21 单日入库 186 首），存量越积越多。

**改法**：

- 把标注调用移出 `if stream:`：无群会话（`stream=""`）时同样跑标注；
  `_annotate_after_sync_report` 改为返回 `(成功数, 尝试数)`，仅当 `stream` 非空
  才发「（顺带完成 N/M 首情绪标注）」群回执，避免向空会话发消息。
- WebUI 任务摘要：`SyncStats` 新增 `emotion_note`，标注结束后写入
  「（顺带完成 N/M 首情绪标注）」，`summary()` 追加——页面轮询任务状态时能直接
  看到标注结果（无需新增前端字段）。

### 修复：看板「待标注」被硬截断在 200

`lyrics.stats` 的 `emotion_pending` 原来是 `len(store.pending_emotions(limit=_ROWS_MAX))`，
`_ROWS_MAX=200`，真实待标注（当时 572 首 = 有歌词 8244 − 已标注 7672）被静默截成 200。
新增 `SongStore.count_pending_emotions()`（与 `pending_emotions` 同口径的
`SELECT COUNT(*)`，不取歌词正文），`api_stats` 改用真计数。

**备注**：`host_application.max_version`（1.4.99）与 `sdk.max_version`（2.23.99）
本次未改动（官方最新 MaiBot v1.5.0 / SDK 2.24.0，待另做基线实测后放宽）。

---

## [2.24.1] - 2026-12-05

### 修复：被拦到人机验证页（418/567）时不再「越降越死」

真机日志：`/歌词 同步` 一开始就连撞 `HTTP 418`，重试三次后整体失败；
`anubis_mode=active` 下还伴随「挑战入口返回 418，未命中 Anubis 挑战（反爬可能已关闭）」——
把一次明确的 UA 事故误报成了「站点没开反爬」。

**根因（2026-12-05 实测，推翻 11-28 的旧结论）**：VCPedia 现在的拦截方向与
直觉相反——自报身份的 bot UA 一律 **200** 放行（GET / POST / 真实业务查询全通），
伪装成浏览器的 UA 被 **418** 拦到标题为「正在验证…」的人机验证页
（EdgeOne 前置 + Cloudflare Turnstile），`python-requests/*` 裸库 UA 返回 **567**。
而 `_downgrade_user_agent` 是单向的：403 一旦降级就永久停在浏览器 UA，
之后每次请求恒定撞 418；418 又不在任何专门分支里，只会白白重试三次。

**改法**：

- 新增 `_UA_REJECT_STATUS = {418, 567}`。撞上时若处于 auto 模式的浏览器 UA，
  由新增的 `_revert_user_agent()` 切回自报身份并重试一次。
- 显式 `user_agent_mode=browser` 不静默改写用户选择，直接抛
  `VCPediaPermanentError` 并指出该改哪个配置。
- `_ua_reverted` 与 `_ua_downgraded` 互锁，避免「403 降级 ↔ 418 回滚」振荡。
- `solve_challenge()` 遇到 418/567 时改报「当前 UA 被站点拒绝」，不再误导为
  「反爬可能已关闭」。
- 更新模块文档中 2026-11-28 的过期结论（旧记「UA 黑名单式，浏览器 UA 可用」）。

**附带（同日真机反馈）**：`外部歌曲库 xxx: N 首歌没有可用歌词行，未并入` 这句
日志是错的——`_load_song_db_into` 返回的 `rows` 是**库内总行数**，`added == 0`
只代表「本轮没有新的歌词句进索引」（上一轮已全部并入）。真机表现为
「8207 首歌没有可用歌词行」，看起来像全库歌词丢失，实际一首没少。
两处同源文案改为「本轮无新增歌词（库内共 N 首，已在索引中）」。

**验证**：bot UA 真实小批量同步（乐正龙牙分类 348 页探测 + 3 篇正文）
9 请求 / 12.8s / 新增 3 / 失败 0；活体模拟「已降级的浏览器 UA」撞真实 418
后自动切回自报身份并取回 2313 字节；新增 3 条回归用例，全套 315 passed / 7 skipped。

---

## [2.24.0] - 2026-11-28

### 抓取链路重建：批量探测 + revid 增量 + 退化保护 + 后台定时探测

本版只动抓取/存储/状态展示，**识别与注入行为零变化**；歌词库数据只增不减。

#### A. 请求量：7753 首从 7753 次压到约 171 次

- **病灶**：`fetch_wikitext` 一次只查一个标题，全量同步的请求数与歌曲数 1:1，
  按 0.8s 间隔至少 40 分钟（叠加握手实际常 1.5 小时以上）。
- **改法**：新增 `fetch_page_meta`（`titles=50` 一批，只取
  `ids|timestamp|size|sha1`，响应仅几 KB）与 `fetch_pages`（`titles=20` 一批取正文）。
  批量请求走 **POST**（50 个中文标题 URL-encoded 约 5–7KB，逼近反向代理 8190
  字节上限），POST 被挑战拦截时降级为 GET + 20/批。
- **配套**：`formatversion=2`（`pages` 变数组、每页自带 `title`，对应关系不再靠
  字典 key 反查）；处理 `normalized` 映射；补 `Accept-Encoding: gzip`。
- 实测成本：日常一轮 ≈171 请求 / 约 3 分钟；首轮全量重抓 ≈255 请求 / 5–8 分钟。

#### B. 增量：按 revid 跟进上游改动

- **病灶**：唯一判据是「`safe_name` 在不在库」，`fetched_at` 只写不读，
  `refresh_existing` 恒传 `False`（死参数）⇒ 上游改词、补词、修错别字永远进不来。
- **改法**：新增 `song_raw` 表记录 `pageid / revid / api_sha1 / 压缩正文`；
  `revid` 变了才取正文，未变跳过。`refresh_existing=True` 语义升级为
  「忽略 revid 强制重取」。
- `api_sha1` 只当**不透明令牌**做相等比较，永不复算（不同 MediaWiki 版本
  base36/base16 不一致，复算会误判）。

#### C. 数据安全：上游退化时保留旧值

- **病灶**：`write_lyrics` 在正文为空时执行 `DELETE`（`vcpedia_schema.py:466-478`），
  上游把歌词段删掉/改成模板引用时，本地好数据会被清空。
- **改法**：新增 `upsert_guarded` 与 `SongStore.lyrics_degraded`：
  旧歌词 ≥200 字且（新为空 或 新 < 旧 60%）判为退化 → **完全不调用** `write_lyrics`；
  简介（旧的 ≥40 字）、署名（旧非空角色 ≥3）、歌姬、分类同理。
  退化时**不刷新 `fetched_at`**（它是「最后一次成功抓取」的语义），
  但**照常更新 `song_raw`**——否则下一轮 revid 相同会被当成已同步，坏页面永久留库。
- `upsert` 本身行为不变（`/歌词 重抓` 仍整体覆盖），只有自动同步走守卫路径。

#### D. 事务：失败那一条必须回滚

- **病灶**：入库异常分支没有 `rollback()`，`_write_song` 是「先 INSERT song 再写
  credits/singers/lyrics/tags」多步；中途抛错后，**下一首成功的 `conn.commit()`
  会把残留的 INSERT 一起提交**，产生「有歌名无歌词」的永久脏记录，且因为
  `fetched_at` 已刷新，`bulk_exists` 以后会一直跳过它。
- **改法**：`except` 里补 `write_conn.rollback()`。事务边界本就是单首
  （`upsert` 内逐首 commit），回滚整条即可，无需 SAVEPOINT。
- 回归测试 `test_write_failure_rolls_back_only_that_song` 专门构造这个序列
  （两首歌，第一首写入失败、第二首成功），断言库里只剩一首。

#### E. 容错：假成功与无限撞墙

- **病灶 1**：`get_json` 不检查响应里的 `error` 字段 ⇒ API 限流返回
  `{"error":{"code":"ratelimited"}}` 被读成「空分类」，上层报「同步完成、新增 0 首」。
  现在按 `code` 分型：`maxlag/ratelimited/readonly` → `VCPediaRateLimited`；
  `missingtitle/invalidtitle/nosuchpageid` → `VCPediaPermanentError`；其余 → `VCPediaAPIError`。
- **病灶 2**：429/5xx 与普通 403 共用一个分支，不读 `Retry-After`，退避固定 2s/4s 无抖动。
  现在读 `Retry-After`（秒数与 HTTP-date 都支持）、指数退避 + 抖动
  （1.5s/3s/6s，上限 30s）；单次等待超过 90s 直接上交，让调度器整体退避。
- **病灶 3**：`AnubisError` 不在重试捕获元组内，解 PoW 失败会直接穿出、不重试。
  已纳入重试。
- **病灶 4**：`notsong` 分支的 `continue` 绕过了 `consecutive_failures = 0`，
  分类里连续 30 个模板页就会把整轮同步误判成「连续失败」而中止。
  现在结果分成「良性」（未变/非歌曲页/负缓存/重定向/缺失/成功）与
  「故障」（网络/HTTP/解析/入库）两类，只有故障累加。
- **病灶 5**：`max_pages=50` 截断无告警，单分类超 25000 个标题会静默丢成员。
  现在 `cmcontinue` 非空即告警并进 `SyncStats.warnings`。

#### F. 负缓存：非歌曲页不再每轮重抓

- 新增 `page_skip` 表（`safe_name` 主键 + `revid` + `until_ts`）。
  命中条件是 **revid 相同**，所以「页面以后被补上歌词」是一次编辑、revid 必变，
  缓存自动失效——不会永久拉黑。
- `until_ts`（默认 30 天）只给「解析器升级后想重试」留后路，比
  `refill_cooldown_days`（7 天）长，避免两套冷却互相打架。

#### G. 可观测性：失败终于能查了

- 新增 `fetch_log` 表，失败与退化按 `kind`（network/parse/notsong/degraded/
  missing/redirect/oversize/write/truncated）落库，90 天自动清理。
- `/歌词 状态` 追加三行：自动探测状态与上次结果 / 近 7 天事件计数 / 正文存档覆盖率。
- 新增 `/歌词 失败 [N]`（默认 10）：直接列出「时间 / 类型 / 歌名 / 摘要」，
  不用再翻日志文件。
- `SyncStats` 扩字段（`probed/unchanged/changed/degraded/cached_skip/archived/requests/processed`），
  `summary()` 追加括号统计；**「全败」分支文案保持不变**（现有测试与真机日志在读它）。
- WebUI `lyrics.task` 与 `lyrics.stats` 追加对应键；**不新增 queries/actions**，
  以免触发「声明了必须被页面使用」的契约断言。

#### H. 后台自动探测（默认关闭）

- 新增 `vcpedia_probe.py` 的 `ProbeScheduler`：首跑延迟 10–70 分钟随机，
  周期 24h ± 40 分钟随机抖动，失败按 15min 起翻倍封顶 6h 重试，循环永不终止。
  抖动是唯一可行的错峰手段——同机还有别的插件在打同一个站点。
- 单日请求预算 `probe_daily_request_budget`（默认 600）按自然日归零，
  防止分类异常时把站点打爆。
- **默认关闭**，与「重任务默认关闭」的既有纪律一致；且**不沿用
  `sync_admin_ids` 白名单**——白名单语义是「谁能在群里敲命令」，定时器没有发送者，
  编辑配置的人就是管理员。
- 抓取类任务用 `threading.Lock` 互斥（探测跑在线程里，拿不到 `asyncio.Lock`）；
  命令侧一律 non-blocking 抢锁，抢不到就回「后台自动探测正在跑」，绝不让事件循环等在锁上。

#### I. UA 与反爬（实测后调整）

- 2026-11-28 实测：`api.php` 用自报身份 UA 两次请求均 200 + `batchcomplete`，
  **未下发挑战页**；该站当前是「UA 黑名单式」拦截（只拦 `python-requests/*` 这类
  库默认 UA），与 2.22.0 时代「必须伪装浏览器 UA」的判断不同。
- 默认 UA 改为自报身份（含仓库地址）；`auto` 模式被 403 拦下时自动降级为浏览器 UA
  并记一次 warning，只在本次进程内生效。
- `anubis_mode="auto"`（新默认）：**不预解**，正常发请求，真收到挑战页才解一次。
  PoW 代码完整保留，`active` 可回到旧行为，`passive` 用于确认站点无挑战时彻底不碰。

#### 配置新增（`crawler` 节）

| 字段 | 默认 | 说明 |
|---|---|---|
| `probe_enabled` | `False` | 后台自动探测总开关 |
| `probe_interval_hours` | `24` | 探测周期（±40 分钟抖动） |
| `probe_daily_request_budget` | `600` | 单日请求上限（0=不限） |
| `archive_raw` | `True` | 存档词条原文（关掉后仍记 revid） |
| `user_agent_mode` | `auto` | auto / bot / browser |
| `anubis_mode` | `auto` | auto / active / passive |

WebUI 新增「自动探测」分组块；`probe_*` 三个字段落在该块，
`user_agent_mode` / `anubis_mode` / `archive_raw` 落在「请求与失败策略」。

#### 验证

- 门禁：`check_plugin` PASS 38 / WARN 5 / FAIL 0，`contracts`、`smoke_test`、
  `pytest` 全绿（320 passed, 7 skipped）。
- 新增测试：`test_vcpedia_batch.py`（17）、`test_vcpedia_probe.py`（10）、
  `test_vcpedia_guard.py`（6）；`test_webui_display.py` 的分组顺序断言同步更新。
- 未做真机验证：首轮全量重抓的实际请求数与耗时、`probe_enabled` 开启后的
  24h 稳定性，需部署后看日志确认。

#### 未改

- 上游重命名追踪（`song.safe_name` 唯一键的固有问题）：探测会把 `pageid` 存进
  `song_raw`、页面消失时记 `fetch_log(kind='missing')`，但**不做 `pageids=` 反查、
  不自动改名、不删旧行**——改名要连带处理唯一键冲突、`recent_songs.json`、
  LRU 与跨插件按名查询，属独立迁移设计。
- `_refetch_bilibili_worker` / `_refetch_batch_worker` 仍逐首抓取（可直接复用
  新批量方法，本次不动）；`song_external_link` 仍空转；`compact_index.py` 与
  索引构建链路完全未动。

---

## [2.23.1] - 2026-11-28

### 修复：点歌工具「不在线」恒误报（主信号改为 tool_definitions）

- **病灶**：`_probe_play_tool` 用 `ctx.api.list(plugin_id=...)` 判定
  `search_and_play_music` 是否在线。它返回的是**插件组件枚举**，不是本轮发给
  模型的工具表，对 `github.orge-8.music-request` 恒为空 → 每 5 分钟（TTL）
  报一次「不在线」，注入文案被降级成「不指定工具名」。
  2026-11-28 15:51 真机实锤：同一轮 `search_and_play_music` 被成功调用并发出
  音频文件，该告警照报，且此前已连续误报约两小时。
- **改法**：新增 `play_tool_names_from_definitions()` 与 `_resolve_play_tool()`，
  主信号改为 `maisaka.planner.before_request` 载荷里的 `tool_definitions`。
  Host 只把 `visibility=visible` 的工具序列化进该数组
  （`reasoning_engine._build_action_tool_definitions`），故「工具名在不在数组里」
  严格等价于「模型能不能发起调用」：零额外 RPC、无 TTL 滞后。
- `api.list` 探测降为**载荷缺失时的兜底**（老 Host / 非 items 协议），行为与
  v2.19.0 一致；其日志补注「api.list 兜底探测」，避免再次被误读为工具状态。
- 日志改为**仅在结论翻转时打一条**，不再每 5 分钟刷屏。
- 兼容两种序列化形状：OpenAI 嵌套 `{"function": {"name": ...}}` 与扁平
  `{"name": ...}`；列表非空但一个名字都解析不出时返回 `None`（保持现状），
  不误判为「不可用」。

### 未改

- 注入文案措辞、降级分支、字符预算、命中缓存逻辑均未动；`_probe_play_tool`
  的签名与 TTL 语义保持原样，原有探测测试全部继续通过。

---

## [2.23.0] - 2026-11-23

### 歌词页方角主题跟随（新能力，条件生效）+ 删无效焦点环 + 两项无障碍/健壮性修复

只动 `webui/lyrics.html` 与页面契约测试，识别、注入、同步、命令与配置行为零变化。
**没装方角主题时，页面与 2.22.0 逐像素一致**（下面每一条都按这个约束设计）。

#### A. 新增：方角主题跟随层（只在探测命中时生效）

- **背景**：宿主把 custom 页放进 `<iframe sandbox="allow-scripts allow-forms">`
  且**不给** `allow-same-origin`（1.4.8 `components/plugin-custom-page.tsx:474-480`）
  ⇒ opaque origin，父页主题注入的 style / `html.dark` / `--ef-*` 全都穿不进来。
  唯一过桥的是宿主采样的 13 个 `--maibot-*` 令牌（`lib/plugin-page-theme.ts:95-118`）。
  所以配色和 `var(--cvl-round)` 派生圆角**早就自动跟随**了，但**写死**的圆角
  （logo `11px`、徽章与进度条 `999px`）在方角主题下仍是圆的。
- **做法**：加能力探测（圆角令牌归零 **且** 字体族含宽体拉丁 Saira/Bahnschrift，
  两条都中才认），命中则给 `<html>` 挂 `data-ef-page="on"`；新增 8 行 CSS 全部
  挂在这个门控下，把写死圆角压成直角、选中态的 `box-shadow` 外发光换成 1px 细线、
  KPI 数字等宽对齐。判不中 ⇒ 整层不生效。
- **为什么不按主题名判**：宿主不传「装了哪个主题」——装主题时 `dashboardStyle`
  仍是 `modern`，只能判界面长什么样。判据实测：主题 4 强调色 × 3 纸色 × 2 模式
  = **24 组漏判 0**；官方 modern / millennium / future-retro **误判 0**
  （复古风字体含 Bahnschrift，是最易误判的一组，靠「圆角非 0」被正确排除）。
- **为什么不加 `maibot-*` 组件类**：宿主组件类是**无条件**注入的
  （`plugin-page-theme.ts:120-130`，与风格、与是否装主题都无关），且 `:133/:137`
  写死 `padding:8px 16px` / `padding:20px`。加类会连**没装主题时**的内边距和
  字体一起改掉，直接违反「没装主题保持原样」。故本版一个组件类都没加。
- **时序**：主题样式随 context 下发，初始 `srcDoc` 里没有（`lib/plugin-custom-page.ts:179-184`），
  所以探测监听 `maibot:context` 事件（`:141`），并在 `document.fonts.ready` 后补判一次
  （字体是异步 `data:` 注入的，首帧可能还读不到字体族）。

#### B. 删除：永不生效的焦点环声明

- 删 `.cvl-input:focus-visible { outline: 2px solid var(--cvl-accent); outline-offset: 1px; }`。
- 宿主往每个 custom 页注入 `:focus,:focus-visible{outline:none!important;…}`
  （`plugin-page-theme.ts:136`）。CSS 层叠**先比 `!important` 级别，再比特异性**，
  插件这条不带 `!important` ⇒ 必输，**从来没渲染过**。删掉屏幕零变化，
  只是不再让源文件承诺一个交付不了的焦点提示。

#### C. 修复：7 处派生圆角可能算出负值

- `:114 :136 :143 :157 :169 :178 :187` 的 `calc(var(--cvl-round) - 2px|4px)`
  统一改 `max(0px, calc(...))`。
- 令牌为 0 时原式 = `-4px` = **非法值 ⇒ 整条声明被丢弃**。`border-radius` 不继承，
  被丢弃后取初始值 `0`，所以在方角主题下**碰巧仍是方角**（是隐患不是现症）；
  但令牌一旦是个小正值就会静默丢声明。钳住后两种模式下都是合法值。

#### D. 修复：呼吸动画没有尊重系统「减弱动态效果」

- `.cvl-pill.run::before` 的 1.2s 无限呼吸动画包进
  `@media (prefers-reduced-motion: no-preference)`。
- 用户在系统里关掉动画后，点**不再闪但颜色不变** ⇒ 「正在同步」这条信息不靠
  动画传达，不会丢。没关的人看到的和以前完全一样。

#### 验证

- `tests/test_webui_pages.py` 新增 7 个用例（含 8 组判据真值表参数化）：
  无焦点环 / 7 处圆角全钳 / 形状层全门控且真圆点保留 / 零宿主组件类 /
  循环动画在 no-preference 内且状态色不依赖动画 / 探测按能力不按品牌。
- **反向验证 6 项**（加回焦点环、退回负值 calc、去掉一条门控、引入组件类、
  撤掉动效门控、探测改按品牌判）——**全部被对应用例抓住**，每轮恢复后
  `lyrics.html` 逐字节一致，全量复跑 26 passed / 7 skipped。
- **顺带提交**：`_manifest.json` 的 description 精简（插件中心字数限制）此前
  已在工作区改好但未提交，随本版一并入库；文案变更不影响运行时行为。

## [2.22.0] - 2026-11-18

### 提交合规整改 + 版本范围放宽（识别/注入行为零变化）

为提交官方插件中心做合规整改，并放宽声明的兼容范围。识别/注入核心逻辑未动。

- **移除「关闭 TLS 证书校验」开关（安全加固）**：旧 `crawler.verify_ssl=false`
  会走不校验分支，存在被中间人窃听的风险，也是插件中心审核的固定检查项。
  本版**证书链校验恒开启**，删除该开关与不校验分支；中间人代理场景统一走
  `crawler.ca_bundle`——在系统根证书库之上**追加**信任代理根证书（校验仍开启），
  README 本就首推此法。`vcpedia_client.py` / `vcpedia_mixin.py` / 配置字段 /
  WebUI 分组 / README 同步更新；`ca_bundle` 分组与显示测试不变。
- **修 `annotate_emotions.py` 的 ca_bundle 丢系统根缺陷**：旧用
  `ssl.create_default_context(cafile=...)`——CPython 传了 cafile 就不再加载
  系统根证书库，等于只信任该文件。改为先建默认上下文（含系统根）再
  `load_verify_locations` 追加（与 `vcpedia_client` 同口径）。该脚本强制 https
  且拒绝非 https 重定向，TLS 始终开启。
- **版本范围放宽**：`host_application.max_version` 1.4.6 → **1.4.99**、
  `sdk.max_version` 2.23.0 → **2.23.99**（覆盖已实测的 MaiBot v1.4.6 / SDK 2.23.0
  并预留补丁空间；前两段非 99/999，符合插件中心机械判据，第三位放开）。
- **占位符泛化**：`extra_song_dbs` 配置示例去掉盘符绝对路径，改相对数据目录示例。

### 自查与实测（2026-11-18，SDK 2.23.0 隔离环境）

- 插件中心自查器 `check_submission.py`：TLS 硬 FAIL 消除；3 个 WARN 经逐条核实
  均为误报或既有合规设计（`sqlite3` 只读打开插件自己的曲库 `mode=ro`、`iterdir`
  迁移自己的收件箱、`https://` 与配置占位符被绝对路径正则误匹配），README 安全
  章节已明示「不读宿主库/日志、不读兄弟插件、源码目录只读」。
- 受影响测试（WebUI 显示分组 + 冒烟）14 项通过；全量 pytest 与门禁见交付说明。
- 兼容范围实测基线：MaiBot **v1.4.6** PluginLoader 加载 OK（28 组件）+ SDK **2.23.0**
  隔离全量测试（v2.21.0 已验，本版核心逻辑未动）。

---

## [2.21.0] - 2026-11-18

### 构建瞬间峰值优化（500MB → ~414MB，识别/注入行为零变化）

动机：v2.20.0 把稳态压到 ~61MB 存活 / RSS ~4MB，但**构建瞬间峰值 ~500MB**
（略高于 v2.19.0 基线 429MB），用户担心加剧 4GB 真机的换页卡顿。定位发现
峰值在构建末期——子串 dict（150 万键 ~254MB）尚未释放 + 压实临时结构
（~60MB）叠加，而非新旧索引共存（后者 v2.20.0 已用 release_first 治掉）。
决策与原型对比全过程见 `docs/decisions-build-peak.md`。

- **子串索引事件流构建 `subspan_events.py`（纯标准库，零新增依赖）**：
  全量构建期不再物化 150 万键的子串 dict。每条 (歌词句, 歌名) 准入事件按
  全局序号记进三条定长 `array('I')`（gram ID / 事件序号 / 歌名 ID，174 万
  事件 ~20MB）；gram 注册表（gram→首次出现序 ID）是唯一 dict 代价。构建末尾
  **计数排序散射**把事件下标按 gid 分段（段内天然事件序升序，无需排序），
  再按 gram **全局字节序**分块流式分组去重取前 3，直接生成 CompactIndex。
  `_SUBSPAN_MAX_SONGS=3`「先到先得」入选集合与桶内顺序完全保持（事件序 =
  生产 dict 版插入序）。运行时增量合并仍走桶视图路径，不受影响。
- **修复 v2.20.0 增量丢写缺陷**：`_add_subspans_into` 旧用 `get()+append`，
  而 `CompactIndex.get` 返回副本——同步后新歌的已有片段不登记。改走
  `setdefault` 拿可写桶视图（`_BucketView`），与 dict 版逐操作等价。
- **构建峰值 500 → ~414MB（-17%，低于 v2.19.0 基线 429MB）**；稳态 RSS、
  存活数据、查询延迟均与 v2.20.0 持平。构建耗时本机 ~23-34s（波动），
  宿主 30s 是软阈值（超时标记 timed_out 但不杀进程），属既有状态非本次引入。

### 实测（2026-11-18，SDK 2.23.0 隔离环境 + 官方 MaiBot v1.4.6 宿主源码）

| 指标 | v2.20.0 | v2.21.0 |
|---|---:|---:|
| 构建峰值 RSS | ~500 MB | **~414 MB**（分阶段 412.5 / 完整路径 414.2） |
| 构建后稳态 RSS | ~4 MB | ~4.9 MB（持平） |
| 索引存活数据 | 60.9 MB | 60.9 MB（两表 55.3 + 歌词 0.4 + 元数据 5.2） |
| 整句 get / 子串 get | ~20 / ~21 µs | ~25 / ~35 µs（二分，毫秒级预算内） |
| `_subspan_find` 端到端 | ~0.27 ms | ~0.37 ms/条 |

- **行为零变化验收（差分回归，同一真实素材 + 36MB 同步库，对 v2.19.0 基线）**：
  241,235 整句键、**1,508,873 片段键**全量键值比对 **0 差异**；3,908 条语料
  `_subspan_find` **0 差异**；1,200 条消息 `record_hit` + 1,194 条命中证据
  强度（v2.17.0 分级）**0 差异**；7,808 首歌词回查逐行比对 **0 差异**。
- 事件流单测 10 项（含跨分块全局字节序回归）+ 子串增量回归 4 项 + 真实素材
  端到端「可是我并不喜欢吃鱼～～」命中《我的悲伤是水做的》全过。
- 全量 pytest（SDK 2.23.0）：**262 passed / 7 skipped / 0 failed**。
- 门禁（devkit run_gates，SDK 2.23.0）：**PASS 4 / SKIP 0 / FAIL 0**。
- 官方最新宿主实测：MaiBot **v1.4.6** PluginLoader 加载成功（loaded=1 /
  components=28 / caps=4 / instance=yes）；`host_application.max_version`
  据此放宽到 **1.4.6**（v1.4.5 亦验证通过）。SDK 上限 2.23.0（PyPI 最新）。

### 开发期教训（记入决策文档）

- 分块键输出必须沿**全局字节序**切：按 gid 区间分块再块内排序，块内有序拼
  起来整体乱序，CompactIndex 二分直接失效（键在 blob 里却 `get()=None`）。
  gid 是首次出现序，与字节序无关；修复为先对全部 gid 做一次全局字节序排序
  （str 码点序 == UTF-8 字节序）再分块。新增「gram 字节序与 gid 序背离且跨
  多块」回归 + keys blob 全局有序结构不变量检查守住此缺陷。

---

## [2.20.0] - 2026-11-15

### 运行时内存优化（真机 4GB / 可用 213MB 硬压力，识别/注入行为零变化）

动机：真机物理内存 95% 已用、重度换页，插件 v2.19.0 常驻 RSS +374MB
（索引 ~326MB，其中 98% 子串桶只含 1 首歌——大头是 Python dict/list/str
对象开销而非数据）。本版把常驻索引压到 ~55MB（紧凑两表），存活数据合计
~61MB，构建收尾把工作集还给 OS 后稳态 RSS 仅 ~4MB。决策与实测全过程见
`docs/decisions-memory-optimization.md`。

- **紧凑索引 `compact_index.py`（纯标准库，零新增依赖）**：整句索引
  （241,235 键）与 6 字滑窗片段索引（1,508,873 键）从 `dict[str, list[str]]`
  压实为「UTF-8 键 blob + `array('I')` 偏移/歌名 ID 表 + 歌名表」，二分查找；
  两表 ~301MB → **55.3MB**（11.6 + 43.7）。增量写入走 overlay 小 dict +
  桶视图（`setdefault` 返回可 insert/append 的视图），与旧 dict 语义逐操作
  等价；同步/导入的增量合并路径不变。单歌桶快路径（98% 的桶）省去去重集合。
- **常驻歌词按需化**：`lyrics_by_name` 7,808 首（~23MB）裁剪到 222 首
  （0.4MB）——只保留「运行时库查不到」与「用户歌单覆盖」的；其余走既有
  `_lyrics_of → _song_record`（200 条 LRU）→ SQLite 链路。裁剪判定与运行时
  回查**同库同口径**（只认 `data_dir/vcpedia_songs.db`，与 extra_song_dbs
  配置无关）。
- **修复大小写回查缺口（按需化暴露的旧缺陷）**：索引歌名键是 `_clean(name)`
  （NFKC+小写），而 `SongStore.get` 区分大小写——`TiMES→times` 永远落空，
  旧版靠全量常驻歌词掩盖。新增 `SongStore.get_by_clean_key`（插件注入
  `_clean_fn` 同口径流式精筛，取 id 最小命中），`_song_record` 落空兜底。
- **重建峰值治理**：滑窗长度变更重建改 `release_first=True`——先释放旧索引
  再构建（重建窗口期秒级识别暂停，完成后自动恢复），避免 4GB 真机上
  新旧索引共存的瞬间峰值。启动路径不受影响。
- **构建收尾工作集裁剪 `_trim_working_set`**：索引压实后旧 dict 虽已释放，
  CPython/Windows 并不立即把页归还系统（稳态 RSS 仍挂 ~374MB）。收尾在
  worker 线程 `gc.collect()` + `SetProcessWorkingSetSize(-1,-1)` 把已释放页
  裁出工作集；非 Windows / API 失败静默降级。只裁已释放页，不动存活对象。

### 实测（2026-11-15，SDK 2.23.0 隔离环境 + 官方 MaiBot v1.4.5 宿主源码）

| 指标 | v2.19.0 基线 | v2.20.0 |
|---|---:|---:|
| 索引存活数据（deep size） | ~326 MB | **60.9 MB**（两表 55.3 + 歌词 0.4 + 元数据 5.2） |
| 构建后稳态 RSS（进程增量） | +374 MB | **~4 MB**（收尾裁剪后） |
| 热工作集（2 万次真实查询后） | — | ~118 MB，再裁剪回 ~2 MB |
| 构建峰值 RSS | 429 MB | ~500 MB（dict 构建阶段固有，收尾即回落） |
| 整句 get / 子串 get | dict O(1) | ~20 µs / ~21 µs（二分，毫秒级预算内） |
| `_subspan_find` 端到端 | — | ~0.27 ms/条 |

- **行为零变化验收（差分回归，同一真实素材 + 36MB 同步库）**：
  241,235 整句键、1,508,873 片段键全量键值比对 **0 差异**；3,908 条语料
  `_subspan_find` **0 差异**；1,200 条消息 `record_hit` + 1,194 条命中
  证据强度（v2.17.0 分级语义）**0 差异**；7,808 首歌词回查逐行比对 **0 差异**。
- 门禁（devkit run_gates，SDK 2.23.0）：**PASS 4 / SKIP 0 / FAIL 0**
  （check 37 PASS + 5 WARN 存量、contracts 逐字节一致、smoke OK、
  pytest **248 passed / 7 skipped**）；新增 `tests/test_compact_index.py` 9 项。
- 官方最新实测：MaiBot **v1.4.5** PluginLoader 加载探针 **OK**
  （loaded=1 / components=28 / caps=4）；SDK **2.23.0** 隔离全量 pytest 通过。
  manifest 声明区间 host ≤1.4.5 / sdk ≤2.23.0 与实测一致。
- 部署：**只替换插件目录即可生效**（纯标准库，无 pip 步骤）；无配置键变更、
  无 capabilities 变更，但索引结构变化建议完整重启 MaiBot。

### 已知取舍

- 构建耗时增加（压实阶段 ~10s，本机串行实测总构建 ~18s vs 基线 ~8s；
  构建在 worker 线程，不阻塞事件循环）——用启动/重建时间换常驻内存，
  真机低频重建场景可接受。
- 构建瞬间峰值 ~500MB 略高于基线 429MB（dict 构建阶段固有，压实收尾后
  立即回落）；滑窗变更路径已用 release_first 消除新旧共存峰值。
- 查询从 O(1) 哈希变为 O(log N) 二分（~20µs/次），在用户允许的毫秒级
  延迟预算内；LRU 未命中的冷歌词回查多一次 SQLite 查询（毫秒级）。

## [2.19.0] - 2026-11-14

### 新增（点歌联动加固，与 music-request v1.8.0 配套）

- **跨插件契约单一事实源（P0-A，治 G1/G4）**：`get_song_bilibili` /
  `get_recent_songs` 的键集、类型、`schema_version`、match 枚举固化到 devkit
  `tools/maibot-devkit/contracts/cv_music_v1.json`；本仓库
  `tests/contracts/cv_music_v1.json` 为镜像，`tests/contract_cv_music.py`
  提供加载器与 `sample_result` / `validate_result`。门禁新增 contracts 步骤
  校验镜像与事实源**逐字节一致**（漂移即 FAIL，已反向验证）。
- **真实对端端到端测试**：`tests/test_e2e_cv_music.py`（8 项）经 fakehost
  包式加载**真实 music-request 插件模块**，`ctx.api.call` 直连本插件真实
  `api_get_song_bilibili`，覆盖命中直连 / prefix 歌手采纳 / 点名翻唱回退 /
  未收录回退 / 畸形返回回退。对端目录不存在时 skip（单仓库可跑）。
- **注入前可用性探测（P1-D，治 G5）**：`play_tool_enabled` 打开时，注入前经
  `ctx.api.list(plugin_id=github.orge-8.music-request)` 探测
  `search_and_play_music` 是否在线；TTL 5 分钟缓存、3s 超时。确认不在线 →
  注入文案降级为「可点播查询」串、不指定工具名；老 Host 无 `ctx.api` 代理
  或探测异常 → 保持原行为，绝不阻断注入。新增 `tests/test_play_tool_probe.py`
  （17 项：在线/离线/老 Host/超时/TTL 正负缓存/文案降级/hook 集成）。

### 变更

- **两个只读 `@API` 声明 `timeout_ms=3000`（P0-B，治 G2）**：此前未声明，
  宿主按 `component_timeout.py` 默认 **60s** 等待；该 API 是纯本地曲库查询，
  正常毫秒级。消费方（music-request）另有 3s `wait_for` 双保险。
- `_manifest.json` capabilities 增加 `api.list`（探测用）。**改动 capabilities
  需完整重启 MaiBot**。
- 既有跨插件测试的手写假字典全部改为契约构造 + 全量形状校验
  （`test_vcpedia_bilibili.py` 清理 3 处整段重复定义；`test_cross_plugin_api.py`
  同步契约化）。

### 修复

- **文档漂移（P2-E，治 G6）**：manifest description、`IntegrationSection`
  配置描述、README 中的 `github.cateye.music-request` 全部更正为
  `github.orge-8.music-request`（CHANGELOG 历史条目保留原文）。
- README「点歌联动」节补 v2.19.0 加固说明、契约位置互链与探测降级排障行。

### WebUI 显示优化（纯显示层，不改配置键与校验语义）

- **节内字段分组（group 小标题）**：plugin 节 17 个字段按「上下文注入 /
  曲库与导入 / 命令输出」分块，crawler 节按「爬取来源 / 请求与失败策略 /
  SSL 证书」分块（权限三项仍居最前无标题块），emotion 节按「模型配置 /
  时间控制」分块。此前整节平铺一屏，用户找不到功能边界。
- **webui.json 删除 `placement:"workspace"`**：1.4.0 起该值已停用，宿主
  归一化为 sidebar 并发 UserWarning；页面统一收进设置侧栏「插件扩展」。
  `workspace_title` 保留（手机端分组标题）。
- **声明式页面 UX Writing**：「配置的单次批量」→「单次同步批量」（与后台
  任务说明文案对齐）；「演唱 / UP主」→「演唱 / UP 主」（表格列与详情弹窗
  统一）；缺歌词清单 / 最近命中补空态引导文案。
- 回归：`test_webui_display.py` 新增分组块与顺序不变量 2 项；
  `test_webui_pages.py` 的 placement 断言从 1.3.x 语义（必须 workspace）
  更正为 1.4.x 语义（归一化 sidebar + 原始声明不得含 placement）。
  `audit_webui_json.py --host-dir`（v1.4.4 权威校验）**0 error / 0 warning**。
- **修复测试间 sys.path 污染（上轮加固遗留的潜伏 bug）**：
  `test_e2e_cv_music.py` 把对端 music-request 目录插到 sys.path 最前，
  `test_webui_pages.py::test_bound_apis_are_registered` 的裸
  `from plugin import create_plugin` 在全量跑时解析到**对端** plugin.py，
  9 个页面 API 全部误报「未注册」（单独跑绿、全量跑红）。改用文件顶部
  已加载的命名空间包模块 `_MOD`，不再受路径顺序影响。

### WebUI 歌词页 custom 化（视觉参考 Mai_life，代码全部原创）

- **声明式歌词页 → custom HTML 大屏**：新增 `webui/lyrics.html`，
  `webui.json` 改 `mode:"custom"` + `entry:"webui/lyrics.html"` +
  `layout:"document"`，`required_capabilities` 改 `["custom_pages"]`。
  声明式页面没有 CSS 注入通道，视觉上限就是宿主默认渲染；custom 页
  拥有完全视觉自由。**9 个 `lyrics.*` API 原样绑定，后端零改动。**
- **设计语言**（参考 github.com/octmicy/Mai_life，GPL-3.0，**仅借鉴形态、
  代码全部原创**，本插件 MIT）：宿主 `--maibot-*` token 桥接为本地
  `--cvl-*` 变量（带亮/暗两套兜底，暗色跟随宿主 `html.dark` 零 JS）；
  顶栏品牌区 + 状态徽章；4 KPI 瓦片；**原创 SVG 半圆覆盖率仪表**；
  曲库状态 kv 表；任务进度条 + 6 迷你统计 + 失败样本；检索改**分栏阅读**
  （左结果列表右歌词 pane，替代原弹窗，点行即读）；缺歌词 / 最近命中双表。
- **宿主契约对齐**（v1.4.4 源码逐条核实）：CSP 零网络（无外部资源，
  SVG 内联）；自建 **≤2 并发调度队列**（宿主 `pending>=2` 直接 throw）；
  `await maibot.ready` 后才发请求；任务进度 4s 轮询、命中记录 15s；
  条数参数仍传字符串（`_webui_int` 兜底口径不变）；取消按钮保留
  confirmation（宿主弹框）。
- `_manifest.json` capabilities：`declarative_basic` → `custom_pages`
  （与内置 custom 页插件惯例一致；**改 capabilities 需完整重启 MaiBot**）。
- 回归：`test_webui_pages.py` 重写为 custom 契约（19 项：entry/document
  注入、JS 绑定名与声明双向一致、轮询 ≥3s、并发 ≤2、零外部资源、
  manifest 能力）；**新增 `test_webui_render.py`**——Node 最小 DOM stub +
  模拟宿主桥接，用**真实插件 API 返回**驱动页面 JS 完整渲染，20 项断言
  （KPI/仪表/徽章/表格/检索详情/触发链路/并发峰值），无 Node 则 skip。

### 分发包瘦身（assets 压缩，识别质量零改动）

- **内置素材 gzip 压缩随包分发**：`assets/knowledge_db.db`（7.3MB）与
  `assets/song_lyric_keywords.txt`（5.7MB）改为 `.gz`（2.6MB + 1.7MB），
  **合计 13.0MB → 4.3MB，减重 67.2%**。仓库与分发包同步瘦身。
- **加载期解压缓存**：新增纯函数 `_resolve_asset`——未压缩文件优先
  （兼容旧部署/开发环境，零解压开销）；否则解压 `.gz` 到插件数据目录
  `asset_cache/`，按源 `.gz` 的 **mtime+size** 校验缓存失效（插件更新换
  素材自动重解压），`.tmp → replace` 原子替换不留半截缓存。识别逻辑拿到
  的仍是普通文件路径，**匹配语义零改动**。
- **降级语义不变**：损坏/截断的 `.gz`、缺失文件只返回警告，绝不抛异常
  打断索引构建（沿用「素材缺失只降级、不阻断启动」）。
- **方案取舍（实测数据驱动）**：曾评估「直接移除 assets 靠 vcpedia 补偿」——
  真实索引回放 58244 句关键词，裸移除可信报歌名率从 100% 跌到 **42.3%**
  （短句精确命中降为子串命中后被 v2.17.0 证据门控判弱）；加载期短句切分
  补偿可救回到 **85.4%**，但剩余 14.6% 是 vcpedia 歌词版本差异（7919 句 /
  821 首，另一份词源的短句，同步补不回），且索引膨胀 1.87×、构建 +12s。
  故选定**压缩保留**：质量 100% 不变、开箱即用，减重 67%。
- 回归：**新增 `tests/test_asset_resolve.py`**（9 项：未压缩优先 / 解压
  往返一致 / 缓存命中不重解压 / 源变更失效 / 缺失降级 / 损坏降级 / 截断
  降级 / 失败不留半截缓存 / 二进制字节级往返）；`test_subspan_match.py`
  的 `real_index` fixture 兼容 `.gz` 形态、解压缓存写临时目录。
- **等价性实测**：`.gz` 解压路径构建的索引与原始文件基线**逐项完全一致**
  （241235 歌词句 / 7945 元数据 / 1508873 子串片段），关键命中抽查通过。

### 验证

- devkit venv（SDK 2.22.1）全量 pytest：**237 passed**
  （联动加固 +18：探测 17 项 + 契约转绿 1 项；WebUI 分组不变量 +2；
  custom 页契约重写净 +1、渲染冒烟 +1；设 `MAIBOT_HOST_DIR` 后页面测试
  8 项 skip 转绿）；契约相关 92 项、E2E 8 项全绿。
- **新增 `tests/smoke_test.py`**（本仓库此前没有冒烟层）：生命周期 +
  组件注册（含两个 API 的 `timeout_ms=3000` metadata 断言）+ 契约形状 +
  帮助/状态命令 + 注入探测降级全链路，零网络。
- `gate.sh` **PASS 4 / SKIP 0 / FAIL 0**：check_plugin PASS 38 / WARN 5 /
  FAIL 0（WARN 为存量：4 处装饰器命名风格、llm.generate 经 mixin 调用
  静态扫描不到）；contracts PASS；smoke OK；pytest 237 passed。
- **官方最新实测（2026-11-14，交付准入依据）**：
  - 官方渠道核对：MaiBot **v1.4.4**（2026-11-14 发布，较上轮基线 1.4.3 新）、
    SDK **2.23.0**。v1.4.4 源码经 git tag 浅拉取 + archive 导出；
    `plugin_runtime` 与 1.4.3 逐文件对比仅 9 个文件有实质差异，
    **manifest_validator / plugin_loader 零变化**。
  - 官方 v1.4.4 源码 PluginLoader 加载探针（`force_plugin_compatibility=False`）：
    **加载成功，28 组件 / 4 能力**；manifest 收紧后严格区间
    host 1.0.0~1.4.4 / sdk 2.1.0~2.23.0 无警告通过。
  - SDK 2.23.0 隔离 venv（Python 3.13.12 + pytest 9.2.0）：
    pytest **237 passed**、smoke OK、
    `test_vcpedia_schema.py` **103/103**、`test_annotate_llm.py` **7/7**。
  - WebUI 变更后复跑官方 v1.4.4 loader 探针：加载成功，28 组件 / 4 能力；
    `audit_webui_json.py --host-dir` 权威校验 0 error / 0 warning。
  - 据此放宽 `_manifest.json`：host max 1.3.99→**1.4.4**、
    sdk max 2.16.99→**2.23.0**（实测后才 bump，未写占位大数）。
- **custom 页改造后复验（2026-11-14）**：官方 v1.4.4 loader 探针加载成功
  （28 组件 / 4 能力，9 个 `lyrics.*` API 全注册）；`load_webui_extension`
  权威校验通过（entry 读取 + document 注入 + custom_pages 能力）；
  页面 JS 经 `node --check` 语法校验 + Node 渲染冒烟 20 项断言全过
  （真实 API 数据驱动，并发峰值实测 =2）；devkit 与 SDK 2.23.0 两环境
  pytest 均 **237 passed**；gate.sh **PASS 4 / SKIP 0 / FAIL 0**。
- **分发包瘦身后复验（2026-11-15，官方最新实测）**：
  - 官方渠道核对：MaiBot **v1.4.5**（2026-11-14 发布，较上轮 1.4.4 新）、
    SDK **2.23.0**（PyPI 最新）。
  - 官方 **v1.4.5** 源码 PluginLoader 加载探针（`force_plugin_compatibility=False`）：
    **加载成功，28 组件 / 4 能力，instance=yes**，9 个 `lyrics.*` API 全注册。
  - `plugin_runtime` 1.4.4→1.4.5 逐文件对比：`plugin_loader.py` /
    `manifest_validator.py` 去行尾后**零实质差异**（其余差异为行尾/格式），
    加载契约无破坏性变更。
  - 据此放宽 `_manifest.json` host max 1.4.4→**1.4.5**（实测后才 bump）。
  - `.gz` 解压路径构建索引与原始基线**逐项一致**（241235 句 / 7945 元数据 /
    1508873 片段）；devkit（SDK 2.22.1）与 SDK 2.23.0 两环境 pytest 均
    **239 passed / 7 skipped**（新增素材定位 9 项；skip 为无 Node/对端目录
    的环境性跳过）；gate.sh check/contracts/smoke 全 PASS。
- **未真机验证**：探测降级与超时收紧需真机回归（部署指南随交付给出）；
  custom 页需真机 dashboard 打开确认渲染与暗色跟随（本地已用真实 API
  数据 + 模拟宿主桥接做渲染冒烟，但宿主主题探针 / 字体注入未模拟）；
  素材解压缓存需真机首启确认（本地已验证解压往返一致与缓存失效逻辑）。

## [2.18.0] - 2026-11-06

### 新增

- **多来源字段级补全**：新增 `vcpedia_merge.py`（纯函数）与
  `SongStore.merge_missing()`。参考 mohobot
  `mohobot/music_knowledge/normalize.py` / `merge.py`（MIT License,
  Copyright (c) 2026 CarefreeSongs712；许可声明见 `vcpedia_merge.py` 文件头），
  落地两条数据原则：
  1. 归一化名**只用于生成候选**，绝不当写入键——定位复用既有
     `_lookup_song_rows` 的四层候选，命中多行即返回 `ambiguous` 并不写库；
  2. **非空值永不被空值覆盖**，同字段多来源取值冲突时保留现值并记入
     `conflicts`，不静默丢弃差异。
- 版本名保护：`X(中文版)` 这类带版本标记的歌名只允许 `exact` 层命中；通过
  去括号层命中原版 `X` 时返回 `version_name` 并拒绝合并，避免把两个版本并成一首。

### 边界

- `upsert()` 语义**不变**（仍是单来源全量覆盖，供 VCPedia 全量同步）；
  `merge_missing()` 是 additive 入口，不新增歌曲、不改既有同步链路、当前无调用方。
- 关系/正文类字段（创作者、歌姬、主歌词、分类）按**整块为空**才补，
  避免 `write_*` 的整体替换语义抹掉 engine / voicebank / position 等细节。
- `sdk.max_version` 保持 `2.16.99` 不动：官方 SDK 已到 2.21.0，按会话启动规则
  只能实测后再 bump，禁止写 `2.99.99` 之类的占位大数。

### 验证

- `gate.sh` 全绿：check_plugin PASS 38 / WARN 5 / FAIL 0；pytest
  **197 passed / 8 skipped**（含本次新增 8 条）。
- 新增 `tests/test_vcpedia_merge.py`：归一化候选、版本名分类、字段合并语义、
  只补空不覆盖、二次调用幂等、歧义拒绝、跨版本拒绝、not_found / invalid。
- **未真机验证**：本方法目前只作为后续多来源同步的写入入口，尚未接入运行链路。

## [2.17.0] - 2026-11-02

### 修复

- **弱证据命中被当成「用户在引用这首歌」（真机第二起，社交事故级）**。
  群友在群里贴了一段多首歌的歌词，另一位群友评价「空有其表」，bot 回的是
  「《洛天依的自白》确实有点空有其表」——把对作品的评价挂到了一首并非话题中心的歌上。

  当时的注入块里有三条命中：

  | 片段 | 命中 | 类型 | 证据 |
  |---|---|---|---|
  | 「一个又一个不」 | 《木雕鸽子》 | 6 字子串 | 所在歌词行 20 字，只覆盖 30% |
  | 「绝体绝命」 | 《洛天依的自白》 | 4 字整句 | 长度仅 4（该曲歌词里恰好有这一整行） |
  | 「请为我悼念悼念]」 | 《绝体绝命》 | 8 字整句 | 真引用 |

  前两条和真引用享受**完全相同的注入格式**（歌名 + 歌手 + P主 + 歌词窗），模型顺手
  就拿第 2 条定了名。注意根因不是「认错歌」——三条都指对了歌，问题是**没有区分证据
  强度**：撞上一截 6 字片段，和引用一整句歌词，在注入里长得一样。

  修法：`record_hit` 为每条命中计算证据强度（新方法 `_hit_confidence`），两条判据缺一
  不可：
  1. 片段 >= 6 字（4~5 字的整句多半是曲名/成语）；
  2. 子串命中还要求共享段覆盖**所在歌词行** >= 60%（6 字在 9 字行里是引用，在 20 字
     行里是撞车）。

  弱证据在两条注入链路上都不再出现歌名/歌手/P主：回复侧只留
  「「片段」（曲目未确认，仅作歌词参考）」+ 相近歌词，并明确「不要据此点名歌名、
  歌手或作者」；规划器侧同样不给歌名与点播查询串，全部为弱时直接告知
  「不要据此调用任何歌曲工具」。8 字整句引用（「请为我悼念悼念」）照常报歌名。

  真机同轮复现：修复后注入里只剩《绝体绝命》一个歌名，另两条降级为「曲目未确认」。

### 变更

- 会话命中结构 `(时间戳, 片段, 歌名)` → `(时间戳, 片段, 歌名, 是否可信)`；
  日志行尾部加「（可信）」/「（证据不足，注入侧不报歌名）」。
- 判据是硬编码常量 `_CONFIDENT_MIN_CHARS = 6` / `_CONFIDENT_MIN_COVERAGE = 0.6`，
  暂不开成配置项（先看真机表现再决定是否暴露给用户）。

### 已知限制

- 强证据（>= 6 字且覆盖 >= 60%）在 TTL（默认 600 秒）内会继续参与后续轮次的注入。
  本轮若有人在几条消息之后才评论歌词，那个歌名仍可能被带进评论的回复里。
  要根治得做「按消息新鲜度分级」或缩短 TTL，属独立改动，本次未动。

### 测试

- 新增 `tests/test_hit_confidence.py`（12 例）：4 字整句判弱、8 字整句判强、
  6 字子串按覆盖率判弱 / 判强、弱证据不出现歌名、混合注入加「曲目未确认」、
  规划器侧不给点播串、`_hits` 结构契约。
- 全量：189 passed / 8 skipped。

---

## [2.16.0] - 2026-11-02

### 修复

- **跨行引用被判给邻居歌（真机事故）**。群友发「来来我最亲爱的朋友 请为我悼念悼念」，
  日志只打出两条子串命中——《见字如面》与《光明的未来》，真正的《绝体绝命》
  （洛天依 / 阿良良木健）一次都没出现。根因两层，缺任一条都解释不通：

  1. **数据层：同步库的歌词行被「已索引」短路丢弃**。基础词库
     `song_lyric_keywords.txt` 是预生成的残缺快照——《绝体绝命》只收了 5 行，
     同步库里是 95 行；而 `_load_song_db_into` / `_fill_lyrics_from_db_into`
     都用 `if name in index.indexed_names: continue` 跳过整首歌。那 5 行一点亮
     标记，更完整的歌词就永远进不来。真机 36MB 库实测：词库与同步库的 2785 首
     交集里 **2086 首（74.9%）** 在库里有更多行，累计 **39225 行**被永久丢弃。
     `indexed_names` 只能证明「这首歌有句子进过索引」，不能证明「歌词已收全」。
  2. **匹配层：位置先到先得，从不比较共享长度**。`_subspan_find` 按 6 字窗
     从左到右扫，谁先撞上谁定案（`taken` 只是同歌去重）。真正的歌缺位时，
     它把「我最亲爱的朋」（与《见字如面》共享 7 字）和「亲爱的朋友请」
     （与《光明的未来》共享 6 字）坚定地判给了邻居。

  修法：
  - 两个库加载函数取消 `indexed_names` 短路，按 (句, 歌) 幂等合并新增行；
    `indexed_names` 退回纯统计用途（`_index_song_into` 内部已保证不重复插入）。
  - `_subspan_find` 改为按**最长连续共享段**给每首歌打分（n 字窗连中 k 个
    ⇒ n+k-1 字共享，同歌多个不连续段取最长），只保留并列最高分；返回的片段
    是该共享段原文（不再是 6 字窗），`_lyric_window` 的包含匹配因此能直接定位
    真实歌词行。最高分仅达最小窗口（== n）且多首歌并列时判为歧义、不猜。

  真机同句复现：修复前该曲零命中 → 修复后 `[('来来我最亲爱的朋友', ['绝体绝命'])]`；
  《绝体绝命》索引句数 5 → 63。

### 变更

- 索引规模与启动成本（本地实测，含 36MB 同步库）：歌词句 185919 → 241235、
  子串片段 1195350 → 1508873、构建 13.0s → 17.9s、峰值内存 267MB → 360MB
  （`tracemalloc` 口径；构建仍在后台线程，不阻塞事件循环，代价是刚加载的
  头十几秒识别不可用）。
- 日志措辞随语义调整：`外部歌曲库 X: 新增 N 首歌` → `X 首歌贡献了歌词
  （新歌与补全合计）`；`基础词库歌词补漏` → `基础词库歌词补全`。
  **数字含义变了**：补全的歌也计入，不再只数新歌。

### 测试

- 新增 `tests/test_lyrics_merge.py`（6 例）：已索引歌曲仍合并新行、合并幂等、
  blob/空歌词不点亮已索引标记、缺字段报错。
- `tests/test_subspan_match.py` 增 4 例：跨行引用取胜者、长共享并列保留全部、
  最小窗口并列判歧义、最小窗口单归属仍接住；并把「片段 = 整段共享原文」
  写进断言。
- 全量：177 passed / 8 skipped。

---

## [2.15.1] - 2026-10-31

### 修复

- **回复器把歌词注入块当成用户发言（v2.15.0 回归，线上事故级）**。
  真机 replyer 的 thinking 原文：`User says lyric recognition block with lyric
  "这样下去的话" and instruct natural reply.` —— 它去回答歌词块，而不是回答真正
  说话的那个人（同轮的 `@鸣澜 晚安` 被当成「上一句可见的话」跳过了）。

  根因：v2.15.0 为了让注入落在请求尾部（缓存友好），自己往 `items` 末尾追加了一条
  `UserMessageItem`。那条 item 没有任何宿主赋予的框语义，又与宿主自己的三条脚手架
  （`reply_act` / 当前时间与目标消息 / 风格要求）并排，模型无法分辨哪条是真消息。

  修法：回复侧改走**宿主原生通道 `extra_prompt`**（参考 `life-frequency` v1.25.3
  的真机做法）。该字段由宿主折进「回复要求」，位置本就在请求尾部——缓存收益一分不少，
  语义却由宿主框住。**插件不再改写 `items` / `messages`**。
  同时把 hook 从 `maisaka.replyer.before_model_request` 换到
  `maisaka.replyer.before_request`：官方 hook 字段表里 `extra_prompt` 只存在于后者。

### 变更

- 新增 `_MAX_EXTRA_PROMPT_CHARS = 1500` 预算。`extra_prompt` 是与别的插件共享的通道，
  超预算时**截断自己的文本**（丢 STAFF 尾巴）而不是放弃注入（丢整条识别结果），
  更不挤掉别人的内容；已占满则本轮跳过并留日志。
- `_build_system_text` → `_build_reply_text`：它已不代表任何一条具体的消息。
- `plugin.inject_position` 语义收窄为**只影响规划器**（回复侧固定走尾部通道），
  配置说明与 README 同步更新。
- 日志改为 `已向 LLM 上下文注入歌曲信息（extra_prompt，N/M 字）`，N<M 即被截断；
  契约不匹配（载荷里没有 `extra_prompt`）打 WARNING。

### 已知遗留（不在本次范围）

- **规划器侧仍自拼 `UserMessageItem`**（同样的角色可辨识性问题，优先级较低：planner
  只做工具决策，不产出正文）。`life-frequency` 对 planner 用的是带 marker 的
  `SystemMessageItem`，可作为下一版方案，但缓存落点尚未在真机验证。
- 命中行仍按**整行**加「」高亮，用户只发行内片段时模型会误判「下一句」是哪句
  （同一条 thinking 里用了三段纠结这一点）。属文本格式问题，与注入位置解耦。

### 测试

- 新增 `tests/test_replyer_extra_prompt.py`（10 项）：只写 `extra_prompt`、
  不动 `items`/`messages`、保留他人内容、marker 幂等、预算截断与占满跳过、
  缺字段告警、日志含通道名，以及一条**静态契约**——`plugin.py` 里不许再出现
  字符串字面量 `"maisaka.replyer.before_model_request"`。
- `tests/test_tail_injection.py` 收窄为规划器侧（4 项改为 planner 版）。
- `tests/test_single_system_injection.py` 的 4 项回复器用例合并为 1 项
  「回复侧不参与 system 之争」。
- 全量：**167 passed / 8 skipped**；`gate.sh` PASS 2 / FAIL 0（check_plugin 36 PASS / 4 WARN，
  4 条 WARN 均为既有项：装饰器名与 def 名不同源 ×3、`llm.generate` 静态未检出 ×1）。

---

## [2.15.0] - 2026-10-29

### 变更

- **注入位置改为末尾追加**（新增 `plugin.inject_position`，默认 `tail`）。
  注入不再并进 `SystemMessageItem`，改为在请求末尾追加一条 `UserMessageItem`
  （messages 路径则追加一条 `user` 消息）。已有的 system 与全部历史一个都不动。
- `inject_position = "system"` 保留 v2.14.x 行为作为回退开关；
  取值缺失或非法时一律按 `tail` 处理，且只警告一次。
- 注入日志增加「位置=」外显，便于真机核对实际生效值。

### 修复

- 换歌导致 prompt cache 全量失效：供应商按「从第 0 个 token 起的最长公共前缀」
  计缓存，而宿主请求第一条恒为 system。v2.13.1 起歌词被并进那一条，
  歌单一换整段 system 就变，其后所有历史全部按未命中价计费。

  真机实测（2026-10-27 ~ 29，778 个 prompt 快照）：

  | 指标 | replyer | planner |
  |---|---|---|
  | 完全没有可复用前缀的请求 | 17.5% | 11.8% |
  | 逐例归因结果 | 48/48 均为首条 `SystemMessageItem` 变化 | 同 |
  | 差异位置 | 固定落在字符 959 处的【歌词识别】标记 | 同 |

### 测试

- 新增 `tests/test_tail_injection.py`（13 项），核心契约是「注入后前 N 项与注入前
  逐项相等」，另覆盖换歌前缀稳定性、幂等、配置分流与日志外显。
- `tests/test_single_system_injection.py` 改为显式固定 `system` 模式，
  继续验证单 system 纪律（该纪律在 tail 模式下天然成立，但回退路径仍需守住）。

---

## [2.14.6] - 2026-10-22

### 变更

- 提交前整改 + 隐私清理，按插件中心规则逐项核对。
- `sdk.max_version` 由 v2.14.5 放宽的 `2.99.99` 收紧为 `2.16.99`
  —— 「永远兼容」的写法会被插件中心审核硬阻断。

---

## [2.14.5] - 2026-10-22

### 变更

- 放宽 SDK 上限声明到 `2.99.99`（v2.14.6 已收回，见上条）。

## [2.14.4] - 2026-10-22

### 修复

- 歌名匹配改为逐层查：精确命中优先于归一化命中，避免归一化后串到同名曲。

## [2.14.3] - 2026-10-22

### 变更

- 跨插件 API `get_song_bilibili` 增加 `singers` 字段，返回原曲歌手。

## [2.14.2] - 2026-10-22

### 新增

- `/歌词 补BV` 命令：为已有记录回填 B 站标识，不必整库重抓。

## [2.14.1] - 2026-10-21

### 新增

- 歌名多级匹配，按歌名也能命中原曲 B 站标识（此前只认 BV 号路径）。

## [2.14.0] - 2026-10-21

### 新增

- 采集 VCPedia 词条中的原曲 B 站标识（BV 号 + UP 主），随同步写入知识库。

---

## [2.13.1] - 2026-10-19

### 修复

- **一次请求两条 system 导致供应商报错**（用户反馈「识别歌曲插入的消息被设置
  为 system 消息了」）。
- 根因：注入逻辑无条件**追加**一条 `role=system`（items 路径则是新增一个
  `SystemMessageItem`），而宿主请求本身已带一条 system（人设 / 工具说明）。
- 修复：改为**并入**已有 system——messages 路径把文本并进已有那条 system 的
  content（多模态 list content 则追加一个 text part），items 路径并进已有
  `SystemMessageItem` 的 parts；只有在完全没有 system 时才新增一条。
- 纪律固化：`_merge_system_into_messages` / `_merge_system_into_items` 两个
  单一入口承担全部注入改写，planner 与 replyer 两条链路共用。

  > 注：这次修复把动态歌词放到了 prompt 最前面，引入了缓存问题，v2.15.0 已迁移到末尾追加。

## [2.13.0] - 2026-10-17

### 变更

- **配置页可用性轮**（用户反馈「配置项含混、找了很久才找到填管理员的地方」）。
- 「管理员 QQ 号」等三项权限字段提到 `[crawler]` 节最前面，节标题由
  「VCPedia 爬取」改为「同步与命令权限」。
- `[crawler]` 节默认展开（它现在独占页签，且含唯一必须配的开关）。
- 字段文案改成用户语言：`sync_admin_ids` 的 label 由「可触发重任务的 QQ 号」
  改为「管理员 QQ 号（谁能触发同步）」，hint 首句就说清留空即禁用、只读命令不受限。
- 命令被拒时的提示改为给出可视化路径（页签 → 字段名），不再只丢
  `crawler.sync_admin_ids` 这种内部键名。

## [2.12.0] - 2026-10-17

### 新增

- dashboard 自定义「歌词曲库」页面（浏览 / 搜索 / 详情）。
- WebUI 双管线优化轮：可视化模式按 `ui_type` 渲染控件时只输出 label / hint /
  placeholder，从不渲染 description —— 本插件的填法说明原本全写在 description 里，
  用户在配置页一个字都看不到。改为把说明搬进 hint（详见 README「dashboard 自定义页面」）。

### 变更

- 过审整改：收紧 `max_version`，移除离线诊断脚本。

## [2.11.0] - 2026-10-13

### 新增

- 二次元 / 网络梗过滤：寒暄梗（Ciallo、空尼奇瓦、前方高能等）不再被子串兜底
  误识别为歌词。支持配置追加社群专属梗词（`plugin.meme_phrases`）。

## [2.10.0] - 2026-10-06

### 新增

- 子串匹配兜底：整句未命中时按 N 字滑窗在歌词库找连续共享片段，
  接得住「记岔开头 / 只记得半句」的引用（`plugin.subspan_min_chars`，0 = 关闭）。

---

## [2.9.0] - 2026-10-05

### 新增

- 跨插件只读 API `get_recent_songs`：暴露最近命中过的歌曲，供其他插件读取。
- `sdk.min_version` 由 `2.0.0` 提升到 `2.1.0`（`@API` 组件自该版本起可用）。

### 修复

- 最近歌曲记录的降级不再静默：取歌手失败、写盘失败、加载期坏文件被备份重建，
  三处都打 warning（带歌名 / 路径 / 原因），免得「API 里 songs/artist 一直为空」
  在真机上查不出线索（全检第 12 项）。

---

## [2.8.0] - 2026-09-13

### 变更

- VCPedia 知识库结构规范化 + 老库自动迁移：三种历史库形态（7 / 18 / 21 列）
  逐字段零丢失迁移到关系型结构。详见 README「知识库结构」。

## [2.7.0] - 2026-09-11

### 新增

- 点歌联动（`[integration]` 配置节）：识别出歌词时为前几首歌生成「歌名 歌手」
  可点播查询串，并提示规划器在用户表示想听时调用点歌插件
  （`github.cateye.music-request`）的 `search_and_play_music`。

## [2.6.2] - 2026-09-09

### 变更

- 性能与内存优化轮：降低索引构建与同现查询的常驻开销。详见 README「性能与内存」。

## [2.6.0 / 2.5.0] - 2026-09-04

### 新增

- 情绪标签体系（v2.5.0 氛围选歌）：同步后为新歌标注情绪，LLM 可通过
  `recommend_cv_song` 按对话氛围推荐歌曲，自带歌手归属校验与最近推荐去重。
- 同步后自动标注（v2.6.0，默认开启）。

---

## [2.4.x 及更早] - 2026-08-30 ~ 2026-09-02

当时的 git 提交未逐条标注版本号，按时间列出主要能力：

| 日期 | 能力 |
|---|---|
| 2026-09-02 | VCPedia 解析器诊断增强 + 会话级缓存 |
| 2026-09-01 | 补 MIT License |
| 2026-08-31 | 歌词上下文注入（歌名 / 歌手 / P主 / 创作信息）+ 解析器改进 |
| 2026-08-31 | VCPedia 歌词抓取与重抓 |
| 2026-08-30 | VCPedia 歌曲库与同步支持 |
| 2026-08-30 | 歌词收件箱导入 + 自定义歌单 |
| 2026-08-30 | 改用 hook 检测 + items 注入（替代早期的事件监听） |
| 2026-08-30 | 初始版本：歌词识别与上下文注入骨架 |

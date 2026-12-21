"""VCPedia 抓取客户端：MediaWiki API 取 wikitext / 批量页面元信息。

VCPedia（https://vcpedia.cn）是 MediaWiki 站点，前段挂有 Anubis 反爬。

**当前站点状态（2026-12-05 实测，已推翻 11-28 的旧结论）**：拦的是「伪装
浏览器的自动化客户端」，不是「自报身份的爬虫」。实测同一时刻、同一 URL：

- 自报身份的 bot UA（含项目地址）→ **200**，GET / POST / 真实业务查询全通；
- 浏览器 UA（`Mozilla/5.0 ... Chrome/122`）→ **418**，返回标题为
  「正在验证…」的人机验证页（EdgeOne 前置 + Cloudflare Turnstile 资源），
  自动化客户端没有 JS 环境，永远解不开；
- `python-requests/*` 这类裸库 UA → **567**，另一张验证页。

即：**伪装浏览器最危险，自报身份反而被放行**。这与「爬虫要伪装成浏览器」
的直觉相反，也与此前 `_downgrade_user_agent` 的设计前提相反——因此 418/567
不再触发降级，而是切回自报身份（见 :data:`_UA_REJECT_STATUS` 与
:meth:`VCPediaClient._revert_user_agent`）。v2.24.4 起因站点 2026-12-13 公告
（不支持未经授权的自动化访问），默认 ``anubis_mode="passive"``：**永不解题**，
正常请求照发，收到挑战页只报错。需要自动解题时显式配置 ``auto``（收到挑战页
才解一次）或 ``active``（建连预解），才走下面这条流程并复用 cookie（约一周）。

Anubis 挑战流程（仅在被动触发时走）：

1. GET / （跟随重定向）→ 403 返回含 <script id="anubis_challenge"> 的 JSON；
2. 解析 randomData / difficulty，暴力搜索 nonce 使
   sha256(randomData + str(nonce)) 的十六进制前 difficulty 位为 0；
3. GET /.within.website/x/cmd/anubis/api/pass-challenge
   ?id=<challenge id>&response=<hash>&nonce=<n>&redir=<url>&elapsedTime=<ms>
   服务端下发 techaro.lol-anubis-auth-* cookie（JWT，有效期约一周）；
4. 之后所有请求带上该 cookie 即可正常访问 api.php。

注意：pass-challenge 的 response 参数必须传**真实 hash**。Anubis 1.27 会校验，
传固定值（如 1）会返回 "invalid response."。

仅依赖标准库，无第三方依赖。
"""

from __future__ import annotations

import email.utils
import gzip
import hashlib
import http.cookiejar
import json
import logging
import random
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

# 自报身份：含项目地址，便于站点管理员定位流量来源（MediaWiki bot 惯例）。
BOT_USER_AGENT = (
    "cv_lyric_context/2.24 (+https://github.com/orge-8/cv_lyric_context)"
)
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0 Safari/537.36"
)
# 兼容旧引用：默认即自报身份。
USER_AGENT = BOT_USER_AGENT

#: 站点对「伪装浏览器」的拒绝码。418 = EdgeOne/Cloudflare Turnstile 人机验证页
#: （页面标题「正在验证…」），567 = 裸库 UA（python-requests 等）被拒。
#: 两者都是**确定性的身份拒绝**，重试无意义，正确反应是切回自报身份 UA。
_UA_REJECT_STATUS = frozenset({418, 567})

_CHALLENGE_SCRIPT_ID = "anubis_challenge"
_PASS_CHALLENGE_PATH = "/.within.website/x/cmd/anubis/api/pass-challenge"

# PoW 搜索上限：difficulty=4 约 6 万次（毫秒级），difficulty=6 约 1600 万次。
# 超过上限直接放弃，避免把 CPU 打满。
_POW_MAX_TRIES = 20_000_000
# difficulty 取自远端响应：站点一旦返回异常大的值，本地就要做上亿次纯 Python
# sha256。正常站点在 4~5，这里夹到 6（最坏十秒级）后交回 _solve_pow 兜底。
_POW_MAX_DIFFICULTY = 6

_DEFAULT_LOGGER = logging.getLogger("vcpedia_client")


class VCPediaError(Exception):
    """VCPedia 抓取失败（网络异常、反爬未通过等）。"""


class AnubisError(VCPediaError):
    """Anubis 挑战未通过。"""


class VCPediaRateLimited(VCPediaError):
    """站点限流（HTTP 429/503 或 API error=ratelimited/maxlag）。

    带上 ``retry_after`` 供上层整体退避，**不要**在本层继续重试——
    拆批重试只会把一次限流放大成多次。
    """

    def __init__(self, message: str, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.retry_after = max(0.0, float(retry_after or 0.0))


class VCPediaPermanentError(VCPediaError):
    """永久错误（404/410、标题非法、页面不存在），重试无意义。"""


class VCPediaAPIError(VCPediaError):
    """API 返回了 error 字段，且不属于限流/永久错误。"""


# 可重试的 HTTP 状态码；429 单独按限流处理，但同样丢连接重试。
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
# 单次退避上限：超过就上交（让调度器整体退避，而不是在请求层空转）。
_MAX_BACKOFF_WAIT = 90.0
# MediaWiki 非 bot 账号 titles= 的上限。
_PROBE_CHUNK = 50
# 正文批次：单页 10~40KB，20 页约 0.2~0.8MB（gzip 后），兼顾超时与体积。
_CONTENT_CHUNK = 20
# 单页正文硬上限：防「把整个模板页抓回来」把一批响应拖到几十 MB。
_MAX_CONTENT_BYTES = 512 * 1024


def _coerce_choice(value: Any, allowed: Tuple[str, ...], default: str) -> str:
    """把配置值收敛到允许集合内，非法值回退默认。"""
    text = str(value or "").strip().lower()
    return text if text in allowed else default


@dataclass(frozen=True)
class PageMeta:
    """批量探测拿到的一页元信息（不含正文）。"""

    title: str
    pageid: int = 0
    revid: int = 0
    timestamp: str = ""
    size: int = 0
    sha1: str = ""
    redirect: bool = False
    missing: bool = False
    missingreason: str = ""


@dataclass(frozen=True)
class PageContent:
    """批量取正文拿到的一页内容。"""

    title: str
    pageid: int = 0
    revid: int = 0
    sha1: str = ""
    size: int = 0
    wikitext: str = ""
    redirect: bool = False
    missing: bool = False
    oversize: bool = False


def parse_retry_after(headers: Optional[Dict[str, str]], default: float = 5.0) -> float:
    """解析 Retry-After，支持纯秒数与 HTTP-date 两种格式。

    缺失或无法解析时返回 ``default``；结果夹到 ``_MAX_BACKOFF_WAIT``
    以上时由调用方决定是否上交（这里只负责解析）。
    """
    raw = ""
    if headers:
        for key, value in headers.items():
            if key.lower() == "retry-after":
                raw = str(value or "").strip()
                break
    if not raw:
        return float(default)
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return float(default)
    if parsed is None:
        return float(default)
    delta = parsed.timestamp() - time.time()
    return max(0.0, delta)


def _solve_pow(random_data: str, difficulty: int, max_tries: int = _POW_MAX_TRIES) -> tuple[int, str]:
    """找 nonce 使 sha256(randomData + nonce) 的 hex 前 difficulty 位为 0。

    返回 (nonce, hash)。与 Anubis 前端 sha256 worker 的判定一致。
    前缀 hasher 复用：每轮只增量哈希 nonce 本身，不再重复编码并哈希固定前缀
    （difficulty=6 约 1600 万次迭代，省掉每轮一次字符串拼接与前缀哈希）。
    """
    target = "0" * difficulty
    prefix = hashlib.sha256(random_data.encode("utf-8"))
    for nonce in range(1, max_tries + 1):
        hasher = prefix.copy()
        hasher.update(str(nonce).encode("utf-8"))
        digest = hasher.hexdigest()
        if digest.startswith(target):
            return nonce, digest
    raise AnubisError(f"Anubis PoW 未能在 {max_tries} 次内解出（difficulty={difficulty}）")


class VCPediaClient:
    """MediaWiki API 客户端（Anubis 仅在被动收到挑战时才解）。

    线程不安全：同步过程请单线程使用。cookie 落盘复用，失效时自动重解。

    ``user_agent_mode``：

    - ``"auto"``（默认）：先用自报身份的 bot UA；若连续被 403 拦截，自动降级
      到浏览器 UA 并记一次 warning（只在本次进程内生效，不改配置）。
    - ``"bot"`` / ``"browser"``：强制使用其一，不做自适应。

    ``anubis_mode``：

    - ``"passive"``（默认，v2.24.4 起）：不预解也不解题；正常请求照发，遇挑战页只报错。
    - ``"auto"``：不预解，直接发请求；遇挑战页才解一次（2026-12-13 公告后需显式开启）。
    - ``"active"``：请求前先探测首页并预解（旧行为，站点确认收紧时可用）。
    """

    def __init__(
        self,
        base_url: str = "https://vcpedia.cn",
        cookie_file: Optional[Path] = None,
        timeout: float = 20.0,
        interval: float = 0.8,
        max_retries: int = 3,
        logger: Optional[logging.Logger] = None,
        ca_bundle: str = "",
        user_agent_mode: str = "auto",
        anubis_mode: str = "passive",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.interval = interval
        # 有些网络出口（公司代理、部分安全软件）会做 TLS 中间人，用自签证书
        # 替换站点证书，Python 默认校验就会报 CERTIFICATE_VERIFY_FAILED。
        # 解法是把 ca_bundle 指到代理根证书（在系统根证书库之上追加信任）。
        # 证书链校验恒开启，不提供「完全关闭校验」的降级——那会让流量暴露于
        # 中间人窃听，且 ca_bundle 已能安全覆盖中间人场景。
        self.ca_bundle = str(ca_bundle or "").strip()
        # 站点偶发返回 403/连接超时（反爬限流或网络抖动），失败若干次后重试
        self.max_retries = max(1, int(max_retries))
        self.logger = logger or _DEFAULT_LOGGER
        self.user_agent_mode = _coerce_choice(
            user_agent_mode, ("auto", "bot", "browser"), "auto"
        )
        self.anubis_mode = _coerce_choice(
            anubis_mode, ("auto", "active", "passive"), "passive"
        )
        self.user_agent = (
            BROWSER_USER_AGENT if self.user_agent_mode == "browser" else BOT_USER_AGENT
        )
        # 本轮实际发出的 HTTP 请求数，供调度器做单日预算核算。
        self.requests_sent = 0
        self.cookie_file = Path(cookie_file) if cookie_file else None
        self._jar = http.cookiejar.LWPCookieJar()
        self._load_cookies()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar),
            urllib.request.HTTPSHandler(context=self._build_ssl_context()),
        )
        self._last_request_at = 0.0
        self._auth_checked = False
        # auto 模式下 UA 降级只做一次，避免每轮请求都来回切换。
        self._ua_downgraded = False
        # 被 418/567 打回来时切回自报身份也只做一次，防止「403 降级 → 418 回滚」
        # 在两套策略之间无限振荡。
        self._ua_reverted = False

    def _build_ssl_context(self) -> ssl.SSLContext:
        """构造 SSL 上下文：证书链校验恒开启。

        配置了 ca_bundle 时在系统根证书库之上**追加**信任该 CA（中间人代理
        场景）；未配置则用系统根证书库。不提供关闭校验的降级分支。
        """
        if self.ca_bundle:
            path = Path(self.ca_bundle).expanduser()
            if not path.is_file():
                self.logger.warning(
                    "VCPedia: ca_bundle 指向的文件不存在（%s），回退到系统证书", path
                )
            else:
                try:
                    # 注意：不能写成 create_default_context(cafile=...)。
                    # CPython 里只要传了 cafile/capath/cadata，就不会再调用
                    # load_default_certs()，等于把 Windows 系统根证书库整个丢掉，
                    # 只信任这一个文件。这里要先建默认上下文（含系统根），
                    # 再用 load_verify_locations 把自定义证书“追加”进去。
                    ctx = ssl.create_default_context()
                    ctx.load_verify_locations(cafile=str(path))
                    self.logger.info(
                        "VCPedia: 已追加 ca_bundle（系统根证书库仍然生效）: %s", path
                    )
                    return ctx
                except (ssl.SSLError, OSError) as exc:
                    self.logger.warning("VCPedia: ca_bundle 加载失败（%s），回退到系统证书", exc)
        self.logger.info(
            "VCPedia: 使用系统根证书库校验（未配置 crawler.ca_bundle）"
        )
        return ssl.create_default_context()

    # ── cookie 持久化 ───────────────────────────────────────────

    def _load_cookies(self) -> None:
        if not self.cookie_file or not self.cookie_file.exists():
            return
        try:
            self._jar.load(str(self.cookie_file), ignore_discard=True, ignore_expires=True)
            self.logger.info("VCPedia: 已载入 Anubis auth cookie 缓存")
        except Exception as exc:  # noqa: BLE001 - 缓存损坏不影响主流程
            self.logger.warning("VCPedia: cookie 缓存读取失败，将重新解题: %s", exc)

    def _save_cookies(self) -> None:
        if not self.cookie_file:
            return
        try:
            self.cookie_file.parent.mkdir(parents=True, exist_ok=True)
            self._jar.save(str(self.cookie_file), ignore_discard=True, ignore_expires=True)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("VCPedia: cookie 缓存保存失败: %s", exc)

    def _has_auth_cookie(self) -> bool:
        now = time.time()
        return any(
            "anubis-auth" in cookie.name
            and (cookie.expires is None or cookie.expires > now)
            for cookie in self._jar
        )

    # ── HTTP 基础 ───────────────────────────────────────────────

    def _throttle(self) -> None:
        """按 interval 限速，避免打爆站点。

        抖动只向上（1.0~1.4 倍），保证实际间隔永不短于配置值；
        固定间隔会让多实例部署在整点形成请求尖峰。
        """
        elapsed = time.time() - self._last_request_at
        gap = self.interval * random.uniform(1.0, 1.4)
        if elapsed < gap:
            time.sleep(gap - elapsed)
        self._last_request_at = time.time()

    def _raw_get(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Tuple[int, str, str, Dict[str, str]]:
        """发起 GET/POST，返回 (状态码, 响应体, 最终URL, 响应头)。

        ``data`` 非空即 POST（表单编码）。批量查询的 URL 可达 5~7KB，逼近
        反向代理的默认 8190 字节上限，所以批量请求一律走 POST。

        最终 URL 必须是重定向后的地址：站点根路径会 301 到 /首页，
        而 Anubis 的 challenge 是在 /首页 下发的，pass-challenge 的 redir
        参数必须与它一致，否则校验不通过。
        """
        req_headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/json,*/*",
            "Accept-Encoding": "gzip",
        }
        if headers:
            req_headers.update(headers)
        payload = None
        if data is not None:
            payload = urllib.parse.urlencode(
                {k: v for k, v in data.items() if v is not None}, doseq=True
            ).encode("utf-8")
            req_headers["Content-Type"] = "application/x-www-form-urlencoded"
        self._throttle()
        self.requests_sent += 1
        request = urllib.request.Request(url, data=payload, headers=req_headers)
        try:
            with self._opener.open(request, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                if str(resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                    try:
                        raw = gzip.decompress(raw)
                    except (OSError, EOFError):
                        pass
                resp_headers = {k: v for k, v in resp.headers.items()}
                return (
                    resp.status,
                    raw.decode("utf-8", "ignore"),
                    resp.geturl(),
                    resp_headers,
                )
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                raw = exc.read()
                if str(exc.headers.get("Content-Encoding") or "").lower() == "gzip":
                    try:
                        raw = gzip.decompress(raw)
                    except (OSError, EOFError):
                        pass
                body = raw.decode("utf-8", "ignore")
            except Exception:  # noqa: BLE001
                pass
            return exc.code, body, url, {k: v for k, v in (exc.headers or {}).items()}

    @staticmethod
    def _is_challenge_body(body: str) -> bool:
        return bool(body) and f'id="{_CHALLENGE_SCRIPT_ID}"' in body

    # ── Anubis 挑战 ─────────────────────────────────────────────

    def _parse_challenge(self, body: str) -> Dict[str, Any]:
        m = re.search(
            rf'<script id="{_CHALLENGE_SCRIPT_ID}"\s*[^>]*>(.*?)</script>', body, re.S
        )
        if not m:
            raise AnubisError("未找到 Anubis challenge 脚本（站点结构可能已变化）")
        try:
            data = json.loads(m.group(1).strip())
        except json.JSONDecodeError as exc:
            raise AnubisError(f"challenge JSON 解析失败: {exc}") from exc
        challenge = data.get("challenge") or {}
        rules = data.get("rules") or {}
        cid = challenge.get("id")
        random_data = challenge.get("randomData")
        if not cid or not random_data:
            raise AnubisError("challenge 缺少 id / randomData")
        return {
            "id": str(cid),
            "randomData": str(random_data),
            "difficulty": min(
                int(rules.get("difficulty") or challenge.get("difficulty") or 4),
                _POW_MAX_DIFFICULTY,
            ),
        }

    def solve_challenge(self) -> bool:
        """走一遍 Anubis 挑战并取回 auth cookie，成功返回 True。"""
        if self.anubis_mode == "passive":
            raise AnubisError(
                "站点下发了 Anubis 挑战，但 crawler.anubis_mode=passive 禁止自动解题"
            )
        entry_url = f"{self.base_url}/"
        status, body, challenge_url, _ = self._raw_get(entry_url)
        if status in _UA_REJECT_STATUS:
            # 这不是「反爬已关闭」，是身份被拒：当前 UA 撞上了人机验证页。
            # 以前这里统一报「未命中 Anubis 挑战（反爬可能已关闭）」，把一条
            # 明确的 UA 事故说成了「站点没开反爬」，排查时极具误导性。
            self.logger.warning(
                "VCPedia: 挑战入口返回 %s（人机验证页），当前 UA 被站点拒绝；"
                "本站要求自报身份，检查 crawler.user_agent_mode", status
            )
            self._auth_checked = True
            return False
        if status != 403 or not self._is_challenge_body(body):
            self.logger.warning(
                "VCPedia: 挑战入口返回 %s，未命中 Anubis 挑战（反爬可能已关闭）", status
            )
            self._auth_checked = True
            return status == 200

        info = self._parse_challenge(body)
        started = time.time()
        nonce, digest = _solve_pow(info["randomData"], info["difficulty"])
        elapsed_ms = int((time.time() - started) * 1000)
        self.logger.info(
            "VCPedia: Anubis 解题完成（difficulty=%d, nonce=%d, 耗时 %dms）",
            info["difficulty"], nonce, elapsed_ms,
        )

        query = urllib.parse.urlencode({
            "id": info["id"],
            "response": digest,
            "nonce": str(nonce),
            "redir": challenge_url,
            "elapsedTime": str(elapsed_ms),
        })
        pass_url = f"{self.base_url}{_PASS_CHALLENGE_PATH}?{query}"
        status, body, _, _ = self._raw_get(pass_url, headers={"Referer": challenge_url})
        if status != 200:
            detail = ""
            m = re.search(r"(?is)<p[^>]*>(.*?)</p>", body)
            if m:
                detail = re.sub(r"<[^>]+>", "", m.group(1)).strip()[:200]
            raise AnubisError(f"pass-challenge 返回 {status}（{detail or '无详情'}）")

        self._save_cookies()
        if not self._has_auth_cookie():
            raise AnubisError("pass-challenge 成功但未取得 auth cookie")
        self._auth_checked = True
        self.logger.info("VCPedia: Anubis auth cookie 已获取并缓存")
        return True

    def _ensure_auth(self, force: bool = False) -> None:
        """确保认证状态。

        ``auto`` / ``passive`` 模式**不预解**：直接发请求，真的撞上挑战页时
        才走 ``_ensure_auth(force=True)`` —— ``passive`` 会在
        :meth:`solve_challenge` 里被直接拒绝（只报错、不解题）。
        ``active`` 保留旧行为：请求前先探测首页并预解。
        注意此处必须同时放行 passive：只放行 auto 时 passive 首请求就会掉进
        ``solve_challenge()`` 抛错，连正常 200 的站点都访问不了。
        """
        if self.anubis_mode in ("auto", "passive") and not force:
            return
        if not force and self._auth_checked and self._has_auth_cookie():
            return
        if not force and self._has_auth_cookie():
            self._auth_checked = True
            return
        self.solve_challenge()

    def _backoff(self, attempt: int) -> float:
        """指数退避 + 抖动：1.5s / 3s / 6s …（上限 30s）。"""
        base = min(30.0, 1.5 * (2 ** (attempt - 1)))
        return base * random.uniform(0.5, 1.5)

    def _downgrade_user_agent(self) -> bool:
        """auto 模式下把 bot UA 降级为浏览器 UA（只做一次）。"""
        if self.user_agent_mode != "auto" or self._ua_downgraded:
            return False
        self._ua_downgraded = True
        self.user_agent = BROWSER_USER_AGENT
        self.logger.warning(
            "VCPedia: 自报 UA 被拦截，本次进程内降级为浏览器 UA"
            "（若要固定，把 crawler.user_agent_mode 设为 browser）"
        )
        return True

    def _revert_user_agent(self) -> bool:
        """被 418/567 拒时把 UA 切回自报身份（只做一次）。

        站点当前策略是「自报身份的 bot UA 放行、伪装成浏览器的拒绝」（见模块
        文档）。所以 403 触发的降级在 418 面前恰好是反向操作：越降越进不去，
        而且 ``_ua_downgraded`` 一旦置位就不再降回去，UA 会永久停在浏览器上、
        每次同步恒定撞人机验证页。这里负责把它拉回来，并置 ``_ua_reverted``
        防止「403 降级 → 418 回滚」在两种策略之间振荡。

        显式 ``user_agent_mode="browser"`` 不在此列：那是用户的明确选择，只
        提示改配置，不静默改写。
        """
        if self.user_agent_mode != "auto" or self._ua_reverted:
            return False
        if self.user_agent != BROWSER_USER_AGENT:
            return False
        self._ua_reverted = True
        self.user_agent = BOT_USER_AGENT
        self.logger.warning(
            "VCPedia: 站点拒绝浏览器 UA（返回人机验证页），已切回自报身份 UA 重试"
        )
        return True

    # ── 对外请求 ────────────────────────────────────────────────

    def request(
        self,
        url: str,
        data: Optional[Dict[str, Any]] = None,
        retry_on_challenge: bool = True,
        timeout: Optional[float] = None,
    ) -> str:
        """发请求并返回响应体，按状态码分型处理。

        分型规则（这是本模块的核心）：

        - 200 → 直接返回
        - 403 + 挑战页 → 解 PoW 后重试；``passive`` 模式不解题，最终报错
        - 403 非挑战页 → auto 模式先降级 UA 再试一次，仍失败则报错
        - 418/567 → 人机验证页（伪装浏览器的自动化客户端过不去）：auto 模式下
          若已降级为浏览器 UA，切回自报身份重试一次；否则直接
          :class:`VCPediaPermanentError`，附上「该改哪个配置」的提示
        - 429/5xx → 读 ``Retry-After``，按指数退避重试；等待超过 90s 直接
          抛 :class:`VCPediaRateLimited`，让上层整体退避而不是原地空转
        - 404/410 → :class:`VCPediaPermanentError`，不重试
        """
        last_error: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                self._ensure_auth()
                status, body, _, headers = self._raw_get(url, data=data, timeout=timeout)
                if status == 200:
                    return body
                if status == 403 and self._is_challenge_body(body) and retry_on_challenge:
                    self.logger.info(
                        "VCPedia: 请求被挑战拦截（第 %d/%d 次），重新解题",
                        attempt, self.max_retries,
                    )
                    self._ensure_auth(force=True)
                    last_error = VCPediaError("HTTP 403 挑战未通过")
                elif status == 403:
                    if self._downgrade_user_agent():
                        continue
                    last_error = VCPediaError(
                        "HTTP 403 拒绝访问（UA 未被接受，检查 crawler.user_agent_mode）"
                    )
                elif status in _UA_REJECT_STATUS:
                    # 人机验证页 / 裸库 UA 被拒：这是身份问题，拿同一个 UA 重试
                    # 多少次都是同一张验证页。auto 模式下已被降级的浏览器 UA 在
                    # 这里切回自报身份；切无可切就明确报错，不再空转重试。
                    if self._revert_user_agent():
                        continue
                    if self.user_agent_mode == "browser":
                        hint = (
                            "当前 crawler.user_agent_mode=browser（伪装浏览器），"
                            "本站会把它拦到人机验证页；改成 bot 或 auto 即可"
                        )
                    else:
                        hint = (
                            "自报身份 UA 也被拒，站点反爬策略可能又变了，"
                            "请把这条日志反馈给插件作者"
                        )
                    raise VCPediaPermanentError(
                        f"请求失败: HTTP {status}（人机验证页）。{hint}"
                    )
                elif status in (404, 410):
                    raise VCPediaPermanentError(f"请求失败: HTTP {status}（页面不存在）")
                elif status in _RETRY_STATUS:
                    wait = parse_retry_after(headers, self._backoff(attempt))
                    self.logger.info(
                        "VCPedia: HTTP %d（第 %d/%d 次），等待 %.1fs 后重试",
                        status, attempt, self.max_retries, wait,
                    )
                    if wait > _MAX_BACKOFF_WAIT:
                        raise VCPediaRateLimited(
                            f"HTTP {status} 要求等待 {wait:.0f}s，超过本层上限", retry_after=wait
                        )
                    last_error = VCPediaError(f"请求失败: HTTP {status}")
                    if attempt < self.max_retries:
                        time.sleep(wait)
                    continue
                else:
                    last_error = VCPediaError(f"请求失败: HTTP {status}")
            except AnubisError as exc:
                # 解题失败以前会直接穿出重试循环；现在按瞬时故障重试一次
                last_error = exc
                self.logger.info(
                    "VCPedia: 解题失败（第 %d/%d 次）: %s", attempt, self.max_retries, exc
                )
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                self.logger.info(
                    "VCPedia: 请求异常（第 %d/%d 次）: %s", attempt, self.max_retries, exc
                )
            if attempt < self.max_retries:
                time.sleep(self._backoff(attempt))
        raise VCPediaError(self._describe_failure(url, last_error))

    def get(self, url: str, retry_on_challenge: bool = True) -> str:
        """兼容旧调用的薄壳，见 :meth:`request`。"""
        return self.request(url, retry_on_challenge=retry_on_challenge)
        raise VCPediaError(self._describe_failure(url, last_error))

    def _describe_failure(self, url: str, error: Optional[Exception]) -> str:
        """拼错误信息，遇到常见故障补一句能直接照做的处理办法。"""
        text = f"请求 {url.split('?')[0]} 失败（已重试 {self.max_retries} 次）: {error}"
        detail = str(error) or ""
        if "CERTIFICATE_VERIFY_FAILED" in detail or "certificate verify failed" in detail:
            text += (
                "。这通常是网络出口做了 TLS 中间人（公司代理或安全软件替换了证书），"
                "把代理根证书路径填进 crawler.ca_bundle 即可（在系统根证书库之上追加信任，"
                "证书校验仍然开启）"
            )
        elif "getaddrinfo failed" in detail or "Name or service not known" in detail:
            text += "。DNS 解析失败，请检查网络环境能否访问该域名"
        return text

    #: API 层限流类错误码（站点开着 maxlag 或命中 rate limit 时返回）。
    _RATE_LIMIT_CODES = frozenset({"maxlag", "ratelimited", "readonly"})
    #: API 层永久错误码（标题/页面本身有问题，重试无意义）。
    _PERMANENT_CODES = frozenset(
        {"missingtitle", "invalidtitle", "nosuchpageid", "badvalue"}
    )

    def get_json(
        self,
        params: Dict[str, Any],
        *,
        post: bool = False,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """调用 api.php 并返回已解析的 JSON。

        ``post=True`` 时用 POST 表单（批量查询的 URL 会超长）。
        **会检查响应里的 ``error`` 字段**——不检查的话，限流错误会被上层
        读成"分类为空"，让一次失败伪装成"同步成功、新增 0 首"。
        """
        clean = {k: v for k, v in params.items() if v is not None}
        api_url = f"{self.base_url}/api.php"
        if post:
            body = self.request(api_url, data=clean, timeout=timeout)
        else:
            body = self.request(
                f"{api_url}?{urllib.parse.urlencode(clean)}", timeout=timeout
            )
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise VCPediaError(f"api.php 返回非 JSON 内容: {exc}") from exc
        if not isinstance(data, dict):
            raise VCPediaAPIError("api.php 返回的 JSON 不是对象")
        err = data.get("error")
        if isinstance(err, dict) and err.get("code"):
            code = str(err["code"])
            info = str(err.get("info") or "")
            if code in self._RATE_LIMIT_CODES:
                raise VCPediaRateLimited(f"API 限流 {code}: {info}", retry_after=5.0)
            if code in self._PERMANENT_CODES:
                raise VCPediaPermanentError(f"API 错误 {code}: {info}")
            raise VCPediaAPIError(f"API 错误 {code}: {info}")
        warnings = data.get("warnings")
        if warnings:
            self.logger.debug("VCPedia: API warnings=%s", warnings)
        return data

    # ── 列表枚举 ────────────────────────────────────────────────

    def fetch_category_members(
        self,
        category: str,
        subcats: bool = False,
        max_pages: int = 50,
        should_stop: Optional[Callable[[], bool]] = None,
        report: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """用 list=categorymembers 分页拉取分类成员标题。

        subcats=True 时枚举子分类（cmtype=subcat，返回 "Category:xxx" 形式标题）。

        ``report`` 非空时，触达 ``max_pages`` 上限且仍有 ``cmcontinue`` 就记进
        ``report["truncated"]`` 并告警。以前这里是静默截断，单分类超过
        ``max_pages * 500`` 个标题时成员会凭空消失且日志无痕。
        """
        titles: List[str] = []
        seen: set[str] = set()
        cmcontinue = ""
        for _ in range(max_pages):
            if should_stop and should_stop():
                break
            params: Dict[str, Any] = {
                "action": "query",
                "list": "categorymembers",
                "cmtitle": category,
                "cmlimit": "500",
                "format": "json",
            }
            # 子分类在 ns=14，与 cmnamespace=0 冲突，二者互斥
            params["cmtype"] = "subcat" if subcats else None
            if not subcats:
                params["cmnamespace"] = "0"
            if cmcontinue:
                params["cmcontinue"] = cmcontinue

            data = self.get_json(params)
            members = (data.get("query") or {}).get("categorymembers") or []
            for member in members:
                title = str(member.get("title") or "").strip()
                if title and title not in seen:
                    seen.add(title)
                    titles.append(title)
            cmcontinue = str((data.get("continue") or {}).get("cmcontinue") or "")
            if not cmcontinue:
                break
        if cmcontinue:
            self.logger.warning(
                "VCPedia: 分类 %s 达到单页上限 %d，仍有未取成员（cmcontinue 非空）",
                category, max_pages,
            )
            if report is not None:
                report.setdefault("truncated", []).append(category)
        return titles

    def fetch_category_tree(
        self,
        category: str,
        max_depth: int = 2,
        should_stop: Optional[Callable[[], bool]] = None,
        report: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """BFS 枚举分类及其子分类下的全部页面标题。

        用于「殿堂曲 / 传说曲」这类父分类：它们本身只含按引擎/语言划分的子分类
        （如 VOCALOID中文殿堂曲），真实词条在叶子分类里。带环防护与去重。
        """
        from collections import deque

        titles: List[str] = []
        seen_titles: set[str] = set()
        seen_cats: set[str] = set()
        queue = deque([(category, 0)])
        while queue:
            if should_stop and should_stop():
                break
            cat, depth = queue.popleft()
            if cat in seen_cats or depth > max_depth:
                continue
            seen_cats.add(cat)
            for title in self.fetch_category_members(
                cat, should_stop=should_stop, report=report
            ):
                if title not in seen_titles:
                    seen_titles.add(title)
                    titles.append(title)
            if depth < max_depth:
                for sub in self.fetch_category_members(
                    cat, subcats=True, should_stop=should_stop, report=report
                ):
                    if sub not in seen_cats:
                        queue.append((sub, depth + 1))
        return titles

    def fetch_titles(
        self,
        categories: Iterable[str],
        max_depth: int = 2,
        should_stop: Optional[Callable[[], bool]] = None,
        report: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """汇总多个分类（含子分类树）的页面标题，去重保序。"""
        titles: List[str] = []
        seen: set[str] = set()
        for category in categories:
            for title in self.fetch_category_tree(
                category, max_depth, should_stop, report=report
            ):
                if title not in seen:
                    seen.add(title)
                    titles.append(title)
        return titles

    # ── 批量探测 / 批量取正文 ──────────────────────────────────

    @staticmethod
    def _chunks(items: List[str], size: int) -> List[List[str]]:
        """按固定大小切块（size<=0 时整块返回）。"""
        if size <= 0:
            return [list(items)]
        return [items[i:i + size] for i in range(0, len(items), size)]

    @staticmethod
    def _pages_list(data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """取 query.pages，兼容 formatversion=2（数组）与 1（字典）。"""
        pages = (data.get("query") or {}).get("pages") or []
        if isinstance(pages, dict):
            return list(pages.values())
        return list(pages)

    @staticmethod
    def _slot_text(revision: Dict[str, Any]) -> str:
        """取修订的正文，兼容 formatversion=2（content）与 1（"*"）。"""
        slot = (revision.get("slots") or {}).get("main") or {}
        return str(slot.get("content") or slot.get("*") or "")

    def _with_split(
        self,
        titles: List[str],
        fetch_fn: Callable[[List[str]], Dict[str, Any]],
        depth: int = 0,
    ) -> Dict[str, Any]:
        """整批失败时二分降级，最多 3 层（50→25→12→6）。

        **限流与挑战不拆批**：拆批只会把一次 429 放大成四次，必须整体退出
        交给上层退避。这正是不检查 API error 时"空分类"事故的根因。
        """
        if not titles:
            return {}
        try:
            return fetch_fn(titles)
        except (VCPediaRateLimited, AnubisError):
            raise
        except VCPediaError as exc:
            # 永久错误（单个标题非法会让整批报错）也要拆，拆到单条才放弃
            if len(titles) <= 1 or depth >= 3:
                self.logger.warning(
                    "VCPedia: 批量请求失败（%d 个标题，第 %d 层）: %s",
                    len(titles), depth, exc,
                )
                return {}
            mid = len(titles) // 2
            self.logger.info(
                "VCPedia: 批量失败，拆分重试（%d → %d + %d）",
                len(titles), mid, len(titles) - mid,
            )
            merged = self._with_split(titles[:mid], fetch_fn, depth + 1)
            merged.update(self._with_split(titles[mid:], fetch_fn, depth + 1))
            return merged

    def _fetch_meta_chunk(self, titles: List[str]) -> Dict[str, PageMeta]:
        """一个探测批次：只取 revid/size/sha1/redirect，不取正文。"""
        data = self.get_json(
            {
                "action": "query",
                "format": "json",
                "formatversion": "2",
                "prop": "info|revisions",
                "rvprop": "ids|timestamp|size|sha1",
                "rvslots": "main",
                "maxlag": "3",
                "titles": "|".join(titles),
            },
            post=True,
        )
        by_title: Dict[str, PageMeta] = {}
        for page in self._pages_list(data):
            title = str(page.get("title") or "")
            if not title:
                continue
            revision = (page.get("revisions") or [{}])[0] or {}
            by_title[title] = PageMeta(
                title=title,
                pageid=int(page.get("pageid") or 0),
                revid=int(revision.get("revid") or 0),
                timestamp=str(revision.get("timestamp") or ""),
                size=int(revision.get("size") or page.get("length") or 0),
                sha1=str(revision.get("sha1") or ""),
                redirect=bool(page.get("redirect")),
                missing=bool(page.get("missing")),
                missingreason=str(page.get("missingreason") or ""),
            )
        # 标题被规范化（下划线→空格、首字母大写、全半角）后要与入参对齐
        normalized = {
            str(item.get("from") or ""): str(item.get("to") or "")
            for item in ((data.get("query") or {}).get("normalized") or [])
        }
        result: Dict[str, PageMeta] = {}
        for title in titles:
            mapped = by_title.get(title) or by_title.get(normalized.get(title, ""))
            # 每个入参都必须有条目：调用方靠"键是否存在"判断是否探测过
            result[title] = mapped or PageMeta(
                title=title, missing=True, missingreason="unresolved"
            )
        return result

    def fetch_page_meta(
        self,
        titles: Iterable[str],
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, PageMeta]:
        """批量探测页面元信息（50 个标题/请求，POST）。

        返回以**入参标题**为键的字典，保证每个入参都有条目（缺失的页记
        ``missing=True``）。探测请求很轻（响应只有几 KB），7753 首约 156 次。
        """
        clean: List[str] = []
        seen: set[str] = set()
        for raw in titles:
            title = str(raw or "").strip()
            if not title or "|" in title or title in seen:
                continue
            seen.add(title)
            clean.append(title)
        result: Dict[str, PageMeta] = {}
        for chunk in self._chunks(clean, _PROBE_CHUNK):
            if should_stop and should_stop():
                break
            try:
                result.update(self._with_split(chunk, self._fetch_meta_chunk))
            except AnubisError:
                # POST 被挑战拦截时降级为 GET + 更小的块（URL 长度可控）
                for smaller in self._chunks(chunk, 20):
                    result.update(self._with_split(smaller, self._fetch_meta_chunk_get))
        return result

    def _fetch_meta_chunk_get(self, titles: List[str]) -> Dict[str, PageMeta]:
        """``_fetch_meta_chunk`` 的 GET 版本（POST 被拦时的退路）。"""
        data = self.get_json(
            {
                "action": "query",
                "format": "json",
                "formatversion": "2",
                "prop": "info|revisions",
                "rvprop": "ids|timestamp|size|sha1",
                "rvslots": "main",
                "titles": "|".join(titles),
            }
        )
        by_title: Dict[str, PageMeta] = {}
        for page in self._pages_list(data):
            title = str(page.get("title") or "")
            if not title:
                continue
            revision = (page.get("revisions") or [{}])[0] or {}
            by_title[title] = PageMeta(
                title=title,
                pageid=int(page.get("pageid") or 0),
                revid=int(revision.get("revid") or 0),
                timestamp=str(revision.get("timestamp") or ""),
                size=int(revision.get("size") or page.get("length") or 0),
                sha1=str(revision.get("sha1") or ""),
                redirect=bool(page.get("redirect")),
                missing=bool(page.get("missing")),
                missingreason=str(page.get("missingreason") or ""),
            )
        normalized = {
            str(item.get("from") or ""): str(item.get("to") or "")
            for item in ((data.get("query") or {}).get("normalized") or [])
        }
        result: Dict[str, PageMeta] = {}
        for title in titles:
            mapped = by_title.get(title) or by_title.get(normalized.get(title, ""))
            result[title] = mapped or PageMeta(
                title=title, missing=True, missingreason="unresolved"
            )
        return result

    def _fetch_content_chunk(self, titles: List[str]) -> Dict[str, PageContent]:
        """一个正文批次：连带 revid/sha1 一起取回，供变更判定与存档。"""
        data = self.get_json(
            {
                "action": "query",
                "format": "json",
                "formatversion": "2",
                "prop": "info|revisions",
                "rvprop": "ids|timestamp|size|sha1|content",
                "rvslots": "main",
                "titles": "|".join(titles),
            },
            post=True,
            # 20 页 × 数十 KB，慢出口上可能超过默认 20s
            timeout=max(float(self.timeout or 20.0), 45.0),
        )
        by_title: Dict[str, PageContent] = {}
        for page in self._pages_list(data):
            title = str(page.get("title") or "")
            if not title:
                continue
            revision = (page.get("revisions") or [{}])[0] or {}
            text = self._slot_text(revision)
            oversize = len(text.encode("utf-8")) > _MAX_CONTENT_BYTES
            by_title[title] = PageContent(
                title=title,
                pageid=int(page.get("pageid") or 0),
                revid=int(revision.get("revid") or 0),
                sha1=str(revision.get("sha1") or ""),
                size=int(revision.get("size") or len(text)),
                wikitext="" if oversize else text,
                redirect=bool(page.get("redirect")),
                missing=bool(page.get("missing")),
                oversize=oversize,
            )
        normalized = {
            str(item.get("from") or ""): str(item.get("to") or "")
            for item in ((data.get("query") or {}).get("normalized") or [])
        }
        result: Dict[str, PageContent] = {}
        for title in titles:
            mapped = by_title.get(title) or by_title.get(normalized.get(title, ""))
            result[title] = mapped or PageContent(
                title=title, missing=True
            )
        return result

    def fetch_pages(
        self,
        titles: Iterable[str],
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, PageContent]:
        """批量取正文（20 个标题/请求）。

        返回以**入参标题**为键的字典。只对 revid 变了的页面调用；单页超过
        512KB 记 ``oversize=True`` 且正文留空（防止模板页把整批拖垮）。
        """
        clean: List[str] = []
        seen: set[str] = set()
        for raw in titles:
            title = str(raw or "").strip()
            if not title or "|" in title or title in seen:
                continue
            seen.add(title)
            clean.append(title)
        result: Dict[str, PageContent] = {}
        for chunk in self._chunks(clean, _CONTENT_CHUNK):
            if should_stop and should_stop():
                break
            result.update(self._with_split(chunk, self._fetch_content_chunk))
        return result

    # ── 词条 ────────────────────────────────────────────────────

    def fetch_wikitext(self, title: str) -> Optional[str]:
        """取词条 wikitext 源码；页面不存在或无内容返回 None。"""
        data = self.get_json({
            "action": "query",
            "prop": "revisions",
            "rvprop": "content",
            "rvslots": "main",
            "format": "json",
            "titles": title,
        })
        pages = (data.get("query") or {}).get("pages") or {}
        for page in pages.values():
            if "missing" in page:
                return None
            revisions = page.get("revisions") or []
            if revisions:
                slot = (revisions[0].get("slots") or {}).get("main") or {}
                return slot.get("*") or None
        return None

    def close(self) -> None:
        """释放资源（urllib opener 无需显式关闭，仅清理引用）。"""
        self._opener = None  # type: ignore[assignment]

    def page_url(self, title: str) -> str:
        """词条页面地址（供展示）。"""
        return f"{self.base_url}/wiki/{urllib.parse.quote(title.replace(' ', '_'), safe='')}"

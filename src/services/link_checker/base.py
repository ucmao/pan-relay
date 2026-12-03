# src/services/link_checker/base.py

import logging
import random
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

import requests

from src.configs.app_config import user_agents
from .constants import STATE_OK, STATE_BAD, STATE_LOCKED, STATE_UNCERTAIN, STATE_UNSUPPORTED
from .models import CheckResult

logger = logging.getLogger(__name__)


def is_allowed_http_url(url: Optional[str], allowed_domains: List[str]) -> bool:
    """
    严格校验 URL 是否为允许域名下的 http/https 链接，防止 SSRF 与重定向越界。
    """
    if not url or not allowed_domains:
        return False
    try:
        parsed = urlparse(str(url).strip())
    except ValueError:
        return False

    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if parsed.username or parsed.password:
        return False
    if parsed.port not in (None, 80, 443):
        return False

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        return False

    for domain in allowed_domains:
        d = str(domain or "").strip().lower().lstrip(".")
        if not d:
            continue
        if hostname == d or hostname.endswith(f".{d}"):
            return True
    return False


def safe_get_allowed_url(
    session: requests.Session,
    url: str,
    allowed_domains: List[str],
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 8,
    max_redirects: int = 5,
) -> requests.Response:
    """
    仅在允许的域名白名单内发起 GET 请求并安全跟随重定向，拦截跨域名/内网 SSRF。
    """
    current_url = str(url or "").strip()
    if not is_allowed_http_url(current_url, allowed_domains):
        raise ValueError("URL 域名不在允许的网盘白名单范围内")

    for _ in range(max_redirects + 1):
        resp = session.get(current_url, headers=headers, timeout=timeout, allow_redirects=False)
        status_code = getattr(resp, "status_code", None)
        if isinstance(status_code, int) and status_code in (301, 302, 303, 307, 308):
            resp_headers = getattr(resp, "headers", None) or {}
            location = resp_headers.get("Location") or resp_headers.get("location")
            if not location:
                return resp
            next_url = urljoin(current_url, str(location).strip())
            if not is_allowed_http_url(next_url, allowed_domains):
                raise ValueError("重定向目标域名不在允许的网盘白名单范围内")
            current_url = next_url
            continue
        return resp

    raise ValueError("重定向次数过多")


def contains_any(text: Optional[str], targets: List[str]) -> bool:
    """检查文本是否包含 targets 列表中的任意一个子串 (忽略大小写)"""
    if not text:
        return False
    lower = str(text).lower()
    return any(t.lower() in lower for t in targets)


class BaseDetector(ABC):
    """
    网盘免登录探测器基类
    """
    platform_name: str = "unknown"
    domain_patterns: List[str] = []
    supported_keywords: List[str] = []

    def get_headers(self, custom: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        ua = random.choice(user_agents) if user_agents else (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
        headers = {"User-Agent": ua}
        if custom:
            headers.update(custom)
        return headers

    def can_handle(self, url: str, disk_type: Optional[str] = None) -> bool:
        """
        判断当前探测器是否支持该链接或指定网盘类型
        """
        # 1. 优先按 disk_type 精确分类
        if disk_type:
            dtype_norm = disk_type.replace("网盘", "").replace("云盘", "").strip().lower()
            if any(k.lower() in dtype_norm for k in self.supported_keywords):
                return True

        # 2. 按 URL 域名严格匹配（解析 hostname，防止通过 path/query 伪造域名）
        if is_allowed_http_url(url, self.domain_patterns):
            return True

        return False

    @abstractmethod
    def check(
        self,
        url: str,
        password: Optional[str] = None,
        session: Optional[requests.Session] = None,
    ) -> Dict[str, Any]:
        """
        执行具体探测逻辑，返回状态字典 (包含 state, summary, 可选 file_count 等)
        """
        pass

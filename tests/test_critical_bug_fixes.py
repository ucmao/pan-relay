import os
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from app import app
from src.configs import app_config
from src.db import connection as db_connection
from src.models.search_item import SearchResultItem
from src.services.link_checker.base import is_allowed_http_url, safe_get_allowed_url
from src.services.link_checker.constants import STATE_BAD, STATE_OK, STATE_UNCERTAIN
from src.services.link_checker.detectors.cmcc import CMCCDetector
from src.services.link_checker.detectors.uc import UCDetector
from src.services.link_checker.detectors.unicom import UnicomDetector
from src.services.link_checker.engine import LinkCheckEngine
from src.services.search_service import (
    clear_search_cache,
    filter_results_by_title,
    get_cached_search_items,
    set_cached_search_items,
)


class CriticalBugFixesTest(unittest.TestCase):
    def setUp(self):
        clear_search_cache()

    def tearDown(self):
        clear_search_cache()

    # --- C1: 插件管理旧接口必须鉴权 ---
    def test_legacy_plugin_routes_require_auth(self):
        client = app.test_client()
        for method, path in [
            ("GET", "/api/plugins"),
            ("POST", "/api/plugins/nonexistent/toggle"),
            ("POST", "/api/plugins/nonexistent/test"),
            ("GET", "/api/plugins/nonexistent/health"),
        ]:
            resp = client.open(path, method=method, json={})
            self.assertIn(resp.status_code, (401, 302), f"{method} {path} should require auth")

    # --- C2: SECRET_KEY 自动生成并持久化，不使用默认硬编码值 ---
    def test_secret_key_auto_generated_and_persisted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_db = os.path.join(tmpdir, "test.db")
            with patch.object(app_config, "SQLITE_DB_PATH", fake_db), \
                 patch.dict(os.environ, {"SECRET_KEY": "pan-relay-secret-key-default"}, clear=False):
                key1 = app_config._load_or_create_secret_key()
                key2 = app_config._load_or_create_secret_key()
                self.assertEqual(key1, key2)
                self.assertGreaterEqual(len(key1), 32)
                self.assertNotIn(key1, app_config._INSECURE_SECRET_KEYS)
                self.assertTrue(os.path.exists(os.path.join(tmpdir, ".secret_key")))

    # --- C3: SQLite 连接不泄漏 & 广告过滤批量仅查一次配置 ---
    def test_get_db_connection_no_extra_check_connection_in_steady_state(self):
        # 先确保已初始化
        conn0 = db_connection.get_db_connection()
        self.assertIsNotNone(conn0)
        conn0.close()

        real_connect = sqlite3.connect
        connect_calls = []

        def tracked_connect(*args, **kwargs):
            connect_calls.append(args)
            return real_connect(*args, **kwargs)

        with patch.object(db_connection.sqlite3, "connect", side_effect=tracked_connect):
            conn1 = db_connection.get_db_connection()
            self.assertIsNotNone(conn1)
            conn1.close()

        self.assertEqual(len(connect_calls), 1, "steady-state get_db_connection should open exactly 1 SQLite connection")

    def test_filter_results_by_title_loads_ad_config_once(self):
        items = [
            SearchResultItem(source="test", title=f"测试电影 第{i}集", share_link=f"https://pan.quark.cn/s/a{i}", cloud_name="夸克网盘")
            for i in range(20)
        ]
        items.append(
            SearchResultItem(source="test", title="关注公众号免费领测试电影", share_link="https://pan.quark.cn/s/ad1", cloud_name="夸克网盘")
        )
        with patch("src.services.search_service.get_title_filter_mode", return_value="off"), \
             patch("src.services.search_service.get_ad_filter_config", return_value={"enabled": True, "keywords": ["关注公众号"]}) as mock_cfg:
            filtered = filter_results_by_title(items, "测试电影")
            self.assertEqual(mock_cfg.call_count, 1)
            self.assertEqual(len(filtered), 20)

    # --- C4: 批量验链异常不导致索引错位 ---
    def test_check_links_batch_preserves_index_alignment_on_exception(self):
        engine = LinkCheckEngine()

        def fake_check_link(url, password=None, disk_type=None, force_refresh=False):
            if "boom" in url:
                raise RuntimeError("模拟单条异常")
            if "bad" in url:
                return {"url": url, "state": STATE_BAD, "summary": "已失效"}
            return {"url": url, "state": STATE_OK, "summary": "有效"}

        with patch.object(engine, "check_link", side_effect=fake_check_link):
            payload = [
                {"url": "https://pan.quark.cn/s/boom1"},
                {"url": "https://pan.quark.cn/s/good2"},
                {"url": "https://pan.quark.cn/s/bad3"},
            ]
            results = engine.check_links_batch(payload, max_workers=2, force_refresh=True)

        self.assertEqual(len(results), 3)
        self.assertEqual(results[0]["url"], "https://pan.quark.cn/s/boom1")
        self.assertEqual(results[0]["state"], STATE_UNCERTAIN)
        self.assertEqual(results[1]["url"], "https://pan.quark.cn/s/good2")
        self.assertEqual(results[1]["state"], STATE_OK)
        self.assertEqual(results[2]["url"], "https://pan.quark.cn/s/bad3")
        self.assertEqual(results[2]["state"], STATE_BAD)

    # --- C5: 搜索缓存键隔离 scope / target_clouds / frontend_filter / limit ---
    def test_search_cache_isolates_query_dimensions(self):
        own_item = SearchResultItem(source="db", title="自有资源", share_link="https://pan.quark.cn/s/own1", cloud_name="夸克网盘")
        all_item = SearchResultItem(source="api", title="全网资源", share_link="https://pan.baidu.com/s/all1", cloud_name="百度网盘")

        set_cached_search_items("流浪地球", [own_item], scope="own", target_clouds=["夸克网盘"], frontend_filter=True, limit=5)

        # 不同维度均不应命中被截断/过滤的缓存
        self.assertIsNone(get_cached_search_items("流浪地球", scope="all", target_clouds=["夸克网盘"], frontend_filter=True, limit=5))
        self.assertIsNone(get_cached_search_items("流浪地球", scope="own", target_clouds=None, frontend_filter=True, limit=5))
        self.assertIsNone(get_cached_search_items("流浪地球", scope="own", target_clouds=["夸克网盘"], frontend_filter=False, limit=5))
        self.assertIsNone(get_cached_search_items("流浪地球", scope="own", target_clouds=["夸克网盘"], frontend_filter=True, limit=50))

        # 相同维度应精准命中
        hit = get_cached_search_items("流浪地球", scope="own", target_clouds=["夸克网盘"], frontend_filter=True, limit=5)
        self.assertIsNotNone(hit)
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0].share_link, "https://pan.quark.cn/s/own1")

        # 独立写入另一维度互不覆盖
        set_cached_search_items("流浪地球", [all_item], scope="all", target_clouds=None, frontend_filter=False, limit=50)
        hit_all = get_cached_search_items("流浪地球", scope="all", target_clouds=None, frontend_filter=False, limit=50)
        self.assertEqual(hit_all[0].share_link, "https://pan.baidu.com/s/all1")

    # --- C6: 验链探测器拦截 SSRF 与跨域名重定向 ---
    def test_link_checker_blocks_ssrf_urls_and_redirects(self):
        self.assertFalse(is_allowed_http_url("http://127.0.0.1/139.com", ["139.com"]))
        self.assertFalse(is_allowed_http_url("http://evil.com/?q=drive.uc.cn/s/abc", ["drive.uc.cn"]))
        self.assertFalse(is_allowed_http_url("http://139.com@127.0.0.1/s/abc", ["139.com"]))
        self.assertFalse(is_allowed_http_url("http://yun.139.com:8080/s/abc", ["139.com"]))
        self.assertTrue(is_allowed_http_url("https://yun.139.com/shareweb/#/w/i/abc", ["139.com"]))

        mock_session = MagicMock()
        for detector, bad_url in [
            (CMCCDetector(), "http://127.0.0.1/yun.139.com/shareweb/#/w/i/abc"),
            (UCDetector(), "http://169.254.169.254/drive.uc.cn/s/abc123"),
            (UnicomDetector(), "http://evil.example/pan.wo.cn/s/abc123"),
        ]:
            res = detector.check(bad_url, session=mock_session)
            self.assertEqual(res["state"], STATE_UNCERTAIN)
            mock_session.get.assert_not_called()

        # 测试跨域名重定向拦截
        redirect_resp = MagicMock()
        redirect_resp.status_code = 302
        redirect_resp.headers = {"Location": "http://127.0.0.1/admin"}
        mock_session.get.return_value = redirect_resp
        with self.assertRaises(ValueError):
            safe_get_allowed_url(mock_session, "https://yun.139.com/shareweb/#/w/i/abc", ["139.com"])


if __name__ == "__main__":
    unittest.main()

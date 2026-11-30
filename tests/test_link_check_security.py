import unittest
from unittest.mock import patch

from app import app
from src.services import security_service
from src.services.system_config_service import (
    get_security_config,
    save_api_mode_config,
    save_frontend_link_check_config,
    save_public_search_api_config,
    save_security_config,
    save_transfer_api_key,
)


class LinkCheckAndApiSecurityTest(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self._orig_testing = app.config.get("TESTING", False)
        self._orig_rl_flag = app.config.get("ENABLE_SECURITY_RATE_LIMIT_IN_TESTS", False)
        self._orig_security_cfg = get_security_config()
        app.config["TESTING"] = True
        app.config["ENABLE_SECURITY_RATE_LIMIT_IN_TESTS"] = False
        security_service._link_check_req_records.clear()
        security_service._link_check_item_records.clear()
        security_service._active_link_checks.clear()
        save_api_mode_config(api_only=False, enable_frontend=True, search_scope="all", transfer_api_key="")
        save_public_search_api_config(True)
        save_frontend_link_check_config(True)
        save_security_config({**self._orig_security_cfg, "ip_blacklist": []})

    def tearDown(self):
        app.config["TESTING"] = self._orig_testing
        app.config["ENABLE_SECURITY_RATE_LIMIT_IN_TESTS"] = self._orig_rl_flag
        security_service._link_check_req_records.clear()
        security_service._link_check_item_records.clear()
        security_service._active_link_checks.clear()
        save_api_mode_config(api_only=False, enable_frontend=True, search_scope="all", transfer_api_key="")
        save_public_search_api_config(True)
        save_frontend_link_check_config(True)
        save_security_config(self._orig_security_cfg)

    def test_status_does_not_leak_transfer_api_key(self):
        save_transfer_api_key("super-secret-key-xyz")
        resp = self.client.get("/api/v1/status")
        self.assertEqual(200, resp.status_code)
        data = resp.get_json()
        api_mode = data["api_mode"]
        self.assertNotIn("transfer_api_key", api_mode)
        self.assertTrue(api_mode["transfer_api_key_configured"])
        self.assertNotIn("super-secret-key-xyz", resp.get_data(as_text=True))

    @patch("src.routes.search_routes.check_links_batch", return_value=[{"state": "ok"}])
    def test_frontend_check_links_blocks_missing_and_cross_origin(self, mock_batch):
        payload = {"items": [{"url": "https://pan.quark.cn/s/123"}]}

        # 无 Origin/Referer 直接脚本调用 -> 403
        resp = self.client.post("/api/check/links", json=payload)
        self.assertEqual(403, resp.status_code)
        mock_batch.assert_not_called()

        # 跨站来源 -> 403
        resp_cross = self.client.post(
            "/api/check/links",
            headers={"Origin": "https://evil.example.com"},
            json=payload,
        )
        self.assertEqual(403, resp_cross.status_code)
        mock_batch.assert_not_called()

        # 同源但缺少前台签名令牌（模拟脚本伪造 Origin 头）-> 403
        resp_no_token = self.client.post(
            "/api/check/links",
            headers={"Origin": "http://localhost"},
            json=payload,
        )
        self.assertEqual(403, resp_no_token.status_code)
        mock_batch.assert_not_called()

        # 同源 + 有效前台签名令牌 -> 200
        resp_ok = self.client.post(
            "/api/check/links",
            headers={
                "Origin": "http://localhost",
                "X-Frontend-Token": security_service.generate_frontend_token(),
            },
            json=payload,
        )
        self.assertEqual(200, resp_ok.status_code)
        mock_batch.assert_called_once()

    def test_frontend_check_links_respects_switches_and_batch_limit(self):
        headers = {
            "Origin": "http://localhost",
            "X-Frontend-Token": security_service.generate_frontend_token(),
        }

        # 关闭后台验链开关 -> 403
        save_frontend_link_check_config(False)
        resp = self.client.post("/api/check/links", headers=headers, json={"items": [{"url": "https://pan.quark.cn/s/1"}]})
        self.assertEqual(403, resp.status_code)

        # 关闭前台 -> 403
        save_frontend_link_check_config(True)
        save_api_mode_config(enable_frontend=False)
        resp_fe = self.client.get("/api/check/link?url=https://pan.quark.cn/s/1", headers=headers)
        self.assertEqual(403, resp_fe.status_code)

        # 单次批量超过 20 条 -> 400
        save_api_mode_config(enable_frontend=True)
        oversized = [{"url": f"https://pan.quark.cn/s/{i}"} for i in range(21)]
        resp_big = self.client.post("/api/check/links", headers=headers, json={"items": oversized})
        self.assertEqual(400, resp_big.status_code)

    @patch("src.routes.api_v1_routes.check_link", return_value={"state": "ok"})
    def test_api_v1_link_check_respects_public_api_switch_and_api_key(self, mock_check):
        # 关闭公开 API -> 403
        save_public_search_api_config(False)
        resp_closed = self.client.post("/api/v1/link/check", json={"url": "https://pan.quark.cn/s/123"})
        self.assertEqual(403, resp_closed.status_code)

        resp_res_closed = self.client.get("/api/v1/resources")
        self.assertEqual(403, resp_res_closed.status_code)

        # 开启公开 API + 配置 API Key -> 未带 Key 401，带正确 Key 200
        save_public_search_api_config(True)
        save_transfer_api_key("link-check-secret")
        resp_no_key = self.client.post("/api/v1/link/check", json={"url": "https://pan.quark.cn/s/123"})
        self.assertEqual(401, resp_no_key.status_code)

        resp_ok = self.client.post(
            "/api/v1/link/check",
            headers={"X-API-Key": "link-check-secret"},
            json={"url": "https://pan.quark.cn/s/123"},
        )
        self.assertEqual(200, resp_ok.status_code)
        mock_check.assert_called_once()

    @patch("src.routes.search_routes.check_link", return_value={"state": "ok"})
    def test_link_check_blacklist_and_rate_limit(self, mock_check):
        app.config["ENABLE_SECURITY_RATE_LIMIT_IN_TESTS"] = True
        headers = {
            "Origin": "http://localhost",
            "X-Frontend-Token": security_service.generate_frontend_token(),
        }

        # 黑名单拦截 -> 403
        save_security_config({"ip_blacklist": ["127.0.0.1"]})
        resp_bl = self.client.get("/api/check/link?url=https://pan.quark.cn/s/1", headers=headers)
        self.assertEqual(403, resp_bl.status_code)

        # 解除黑名单，验证频控 -> 超过 20 次返回 429
        save_security_config({"ip_blacklist": []})
        for _ in range(security_service.LINK_CHECK_RATE_LIMIT_REQS_PER_MIN):
            r = self.client.get("/api/check/link?url=https://pan.quark.cn/s/1", headers=headers)
            self.assertEqual(200, r.status_code)
        r_limited = self.client.get("/api/check/link?url=https://pan.quark.cn/s/1", headers=headers)
        self.assertEqual(429, r_limited.status_code)

    def test_transfer_and_view_link_security(self):
        # 关闭公开 API 时，即使 transfer_api_key 为空，/api/v1/transfer 也必须返回 403
        save_public_search_api_config(False)
        save_transfer_api_key("")
        resp_transfer = self.client.post("/api/v1/transfer", json={"url": "https://pan.quark.cn/s/123"})
        self.assertEqual(403, resp_transfer.status_code)

        # /api/view-link 缺少 Origin 或缺少前台签名令牌 -> 403
        resp_view_no_origin = self.client.post("/api/view-link", json={"url": "https://pan.quark.cn/s/123"})
        self.assertEqual(403, resp_view_no_origin.status_code)

        resp_view_no_token = self.client.post(
            "/api/view-link",
            headers={"Origin": "http://localhost"},
            json={"url": "https://pan.quark.cn/s/123"},
        )
        self.assertEqual(403, resp_view_no_token.status_code)

    def test_create_and_del_share_require_admin_auth(self):
        resp_create = self.client.post("/create_share", json={"title": "test", "share_url": "https://pan.quark.cn/s/1"})
        self.assertEqual(401, resp_create.status_code)

        resp_del = self.client.post("/del_share", json={"share_url": "https://pan.quark.cn/s/1"})
        self.assertEqual(401, resp_del.status_code)


if __name__ == "__main__":
    unittest.main()

import io
import os
import unittest
from unittest.mock import MagicMock, patch

from app import app
from src.routes import auth_routes
from src.services.account_pool_manager import AccountPoolManager
from src.services.log_service import get_current_client_ip
from src.services.resource_health_service import cleanup_dead_resources
from src.services.resource_service import delete_resource_and_share
from src.services.security_service import verify_same_origin_request
from src.utils.auth_utils import create_jwt_token


class HighBugFixesTest(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        with auth_routes._LOGIN_FAIL_LOCK:
            auth_routes._LOGIN_FAIL_RECORDS.clear()

    def tearDown(self):
        with auth_routes._LOGIN_FAIL_LOCK:
            auth_routes._LOGIN_FAIL_RECORDS.clear()

    # --- H1: 后台模板不再使用 onclick 单引号拼接 ---
    def test_admin_templates_avoid_inline_onclick_interpolation(self):
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(base_dir, "templates", "dashboard.html"), "r", encoding="utf-8") as f:
            dash_html = f.read()
        self.assertNotIn("openQuickAddModal('${safeKw}')", dash_html)
        self.assertIn("openQuickAddModal(this.dataset.keyword)", dash_html)

        with open(os.path.join(base_dir, "templates", "admin_logs.html"), "r", encoding="utf-8") as f:
            logs_html = f.read()
        self.assertNotIn("blockIpFromLogs('${escapeHtml", logs_html)
        self.assertIn("blockIpFromLogs(this.dataset.clientIp)", logs_html)

    # --- H2: pan_operator 异常上报不再被吞噬 & 场景 A 规范化 list file_id ---
    def test_pan_operator_reports_fatal_failure_and_normalizes_list_file_id(self):
        from src import pan_operator

        bad_client = MagicMock()
        bad_client.store.side_effect = RuntimeError("401 token expired")

        good_client = MagicMock()
        good_client.store.return_value = (["fid_a", "fid_b"], "测试片源", "https://pan.quark.cn/s/new123")

        mock_pool = MagicMock()
        mock_pool.get_candidate_accounts.return_value = [
            {"id": 1, "account_name": "bad_acc"},
            {"id": 2, "account_name": "good_acc"},
        ]
        mock_pool.select_account_for_transfer.return_value = ({"id": 1, "account_name": "bad_acc"}, bad_client)
        mock_pool.create_client_for_account.return_value = good_client

        with patch("src.services.account_pool_manager.AccountPoolManager.get_instance", return_value=mock_pool), \
             patch.object(pan_operator, "check_link", return_value={"state": "ok", "summary": "ok"}), \
             patch.object(pan_operator, "_resolve_target_dir", return_value="0"), \
             patch.object(pan_operator, "update_share_link") as mock_update:
            res = pan_operator.create_share({
                "id": 99,
                "share_url": "https://pan.quark.cn/s/raw123",
                "title": "测试片源",
                "save_to_netdisk": {"quark": True},
            })

        self.assertIsNotNone(res)
        mock_pool.report_failure.assert_called_once()
        args, kwargs = mock_pool.report_failure.call_args
        self.assertEqual(args[0], 1)
        self.assertTrue(kwargs.get("is_fatal"))
        mock_pool.report_success.assert_called_once_with(2)
        # 场景 A 传入 update_share_link 的 file_id 必须是字符串而非 list
        update_file_id = mock_update.call_args[0][2]
        self.assertIsInstance(update_file_id, str)
        self.assertIn("fid_a", update_file_id)

    # --- H3: 多账号删除透传 account_id 与 cloud_name ---
    def test_delete_resource_and_cleanup_dead_forward_account_id(self):
        fake_res = {
            "share_link": "https://pan.quark.cn/s/abc",
            "file_id": "fid_99",
            "cloud_name": "夸克网盘",
            "account_id": 42,
        }
        with patch("src.services.resource_service.delete_resource_by_id", return_value=(True, "ok", fake_res)), \
             patch("src.services.resource_service.del_share") as mock_del:
            ok, _ = delete_resource_and_share(10, delete_netdisk_file=True)
            self.assertTrue(ok)
            mock_del.assert_called_once()
            payload = mock_del.call_args[0][0]
            self.assertEqual(payload["account_id"], 42)
            self.assertEqual(payload["cloud_name"], "夸克网盘")

        dead_item = {
            "id": 11,
            "name": "失效资源",
            "share_link": "https://pan.quark.cn/s/dead",
            "file_id": "fid_dead",
            "cloud_name": "夸克网盘",
            "account_id": 77,
            "origin_type": "relay",
            "health_message": "失效",
        }
        with patch("src.services.resource_health_service.get_dead_resources", return_value=[dead_item]), \
             patch("src.services.resource_health_service.del_share") as mock_del_dead, \
             patch("src.services.resource_health_service.delete_resource_by_id"), \
             patch("src.services.resource_health_service.insert_system_log"):
            cleanup_dead_resources(limit=10, dry_run=False)
            mock_del_dead.assert_called_once()
            dead_payload = mock_del_dead.call_args[0][0]
            self.assertEqual(dead_payload["account_id"], 77)
            self.assertEqual(dead_payload["cloud_name"], "夸克网盘")

    # --- H4: 满盘账号不绕过容量熔断，未知容量账号放行 ---
    def test_account_pool_capacity_filter_rejects_full_account(self):
        mgr = AccountPoolManager.get_instance()
        accounts = [
            {"id": 1, "total_space_bytes": 1000, "left_space_bytes": 0},      # 已满
            {"id": 2, "total_space_bytes": 0, "left_space_bytes": 0},         # 未知容量
            {"id": 3, "total_space_bytes": 1000, "left_space_bytes": 500},    # 充裕
        ]
        with patch("src.services.account_pool_manager.get_accounts_by_cloud", return_value=accounts):
            candidates = mgr.get_candidate_accounts("夸克网盘", min_left_space_bytes=200)
        ids = [a["id"] for a in candidates]
        self.assertNotIn(1, ids)
        self.assertIn(2, ids)
        self.assertIn(3, ids)

    # --- H5: 代理头防伪造 & IP 格式校验 & 同源防 X-Forwarded-Host 绕过 ---
    def test_proxy_headers_ignored_from_untrusted_public_remote_addr(self):
        # 公网直连伪造 X-Forwarded-For 应被忽略
        with app.test_request_context(
            "/",
            environ_base={"REMOTE_ADDR": "8.8.8.8"},
            headers={"X-Forwarded-For": "1.2.3.4"},
        ):
            self.assertEqual(get_current_client_ip(), "8.8.8.8")

        # 可信代理内非法 XSS 字符串 IP 应被拒绝并回退
        with app.test_request_context(
            "/",
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
            headers={"X-Forwarded-For": "1.2.3.4'alert(1)"},
        ):
            self.assertEqual(get_current_client_ip(), "127.0.0.1")

        # 公网直连伪造 X-Forwarded-Host 不能绕过同源校验
        with app.test_request_context(
            "/api/check/links",
            method="POST",
            environ_base={"REMOTE_ADDR": "8.8.8.8", "HTTP_HOST": "site.example.com"},
            headers={"X-Forwarded-Host": "evil.example.com", "Origin": "https://evil.example.com"},
        ):
            ok, _, status = verify_same_origin_request()
            self.assertFalse(ok)
            self.assertEqual(status, 403)

    # --- H6: 登录防爆破限流、Cookie 安全属性、禁止 SVG Logo 上传 ---
    def test_login_rate_limit_and_cookie_attributes(self):
        with patch("src.routes.auth_routes.verify_admin_credentials", return_value=(False, "错误")):
            for _ in range(auth_routes._LOGIN_MAX_FAILS):
                resp = self.client.post(
                    "/login",
                    data={"username": "admin", "password": "wrong"},
                    environ_base={"REMOTE_ADDR": "198.51.100.20"},
                )
                self.assertEqual(resp.status_code, 200)
            blocked = self.client.post(
                "/login",
                data={"username": "admin", "password": "wrong"},
                environ_base={"REMOTE_ADDR": "198.51.100.20"},
            )
            self.assertEqual(blocked.status_code, 429)

        with patch("src.routes.auth_routes.verify_admin_credentials", return_value=(True, "ok")):
            ok_resp = self.client.post(
                "/login",
                data={"username": "admin", "password": "correct"},
                environ_base={"REMOTE_ADDR": "198.51.100.21"},
            )
            self.assertEqual(ok_resp.status_code, 302)
            set_cookie = ok_resp.headers.get("Set-Cookie", "")
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Lax", set_cookie)

    def test_svg_logo_upload_rejected(self):
        self.client.set_cookie("token", create_jwt_token())
        resp = self.client.post(
            "/api/site/logo/upload",
            data={"file": (io.BytesIO(b"<svg><script>alert(1)</script></svg>"), "evil.svg")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["success"])


if __name__ == "__main__":
    unittest.main()

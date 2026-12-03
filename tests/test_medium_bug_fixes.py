import unittest
from unittest.mock import MagicMock, patch

from src.clients.baidu_client import BaiduPanClient
from src.clients.quark_client import QuarkPanClient
from src.clients.uc_client import UcPanClient
from src.clients.xunlei_client import XunleiPanClient
from src.db.accounts import update_account
from src.services.account_csv_service import import_accounts_from_csv
from src.services.api_config_service import _request_api, test_single_api
from src.services.link_checker.constants import STATE_LOCKED, STATE_OK
from src.services.link_checker.engine import LinkCheckEngine


class MediumBugFixesTest(unittest.TestCase):
    # --- M1: 迅雷多文件列表 ["id1,id2"] 正确拆分删除 ---
    def test_xunlei_del_file_splits_comma_ids_inside_list(self):
        client = XunleiPanClient({"refresh_token": "fake_token"})
        with patch.object(client, "_request_pan", return_value={"status": "ok"}) as mock_req:
            ok = client.del_file(["fid_1,fid_2"])
        self.assertTrue(ok)
        self.assertEqual(mock_req.call_count, 2)
        called_urls = [c[0][1] for c in mock_req.call_args_list]
        self.assertIn("https://api-pan.xunlei.com/drive/v1/files/fid_1", called_urls)
        self.assertIn("https://api-pan.xunlei.com/drive/v1/files/fid_2", called_urls)

    # --- M2: 百度 add_ad 正确识别 (None, None) 失败并触发同盘拷贝回退 ---
    def test_baidu_add_ad_triggers_fallback_when_transfer_returns_none_tuple(self):
        client = BaiduPanClient("BDUSS=fake; STOKEN=fake")
        with patch.object(client, "_verify_pwd", return_value=True), \
             patch.object(client, "_get_share_page_info", return_value=("sid", "uk", [123], ["ad.txt"])), \
             patch.object(client, "_transfer_file", return_value=(None, None)), \
             patch.object(client, "copy_file", return_value=True) as mock_copy:
            res = client.add_ad("/target_dir", ad_share_url="https://pan.baidu.com/s/1adlink?pwd=abcd")
        self.assertTrue(res)
        mock_copy.assert_called_once()

    # --- M3: UC 网盘全广告清理后终止分享，不回退分享已删 fid ---
    def test_uc_store_aborts_when_all_files_cleaned_as_ads(self):
        client = UcPanClient("fake_cookie")
        with patch.object(client, "_parse_share_url", return_value=("pwd123", "")), \
             patch.object(client, "_request", side_effect=[
                 {"status": 200, "data": {"token_info": {"stoken": "stoken"}}},
                 {"status": 200, "data": {"list": [{"fid": "f1", "share_fid_token": "t1", "file_name": "广告"}], "share": {"title": "广告"}}},
                 {"status": 200, "data": {"task_id": "tk1"}},
             ]) as mock_req, \
             patch.object(client, "_wait_task", return_value={"save_as": {"save_as_top_fids": ["f1"]}}), \
             patch.object(client, "_clean_ad_files_and_folders", return_value=[]):
            fid, name, url = client.store("https://drive.uc.cn/s/pwd123")
        self.assertIsNone(fid)
        self.assertIsNone(name)
        self.assertIsNone(url)
        # token + detail + save 共 3 次请求，未发起第 4 次 share 请求
        self.assertEqual(mock_req.call_count, 3)

    # --- M4: 夸克 store 支持提取码参数透传至 get_stoken ---
    def test_quark_store_forwards_passcode_to_get_stoken(self):
        client = QuarkPanClient("fake_cookie")
        with patch.object(client, "get_stoken", return_value="") as mock_stoken:
            client.store("https://pan.quark.cn/s/abcdef123456?pwd=9876")
        mock_stoken.assert_called_once_with("abcdef123456", passcode="9876")

        with patch.object(client, "get_stoken", return_value="") as mock_stoken2:
            client.store("https://pan.quark.cn/s/abcdef123456", password="4321")
        mock_stoken2.assert_called_once_with("abcdef123456", passcode="4321")

    # --- M5: API POST 测试中文关键词 UTF-8 编码 & 遵守 update_status=False ---
    def test_api_config_post_utf8_and_update_status_false(self):
        with patch("src.services.system_config_service.get_api_proxy", return_value=""), \
             patch("src.services.api_config_service.requests.post") as mock_post:
            mock_post.return_value = MagicMock(status_code=200, text='{"data": [{"title": "流浪地球"}]}')
            _request_api({
                "method": "POST",
                "url": "https://example.com/search",
                "request": '{"kw": "流浪地球"}',
            })
            sent_data = mock_post.call_args.kwargs["data"]
            self.assertIsInstance(sent_data, bytes)
            self.assertIn("流浪地球".encode("utf-8"), sent_data)

        fake_resp = MagicMock(status_code=200, text='{"items": [{"title": "测试", "url": "https://pan.quark.cn/s/1"}]}')
        with patch("src.services.api_config_service._request_api", return_value=fake_resp), \
             patch("src.services.api_config_service.update_api_status_in_db") as mock_update_db:
            ok = test_single_api(
                api_id="123",
                api_config={"id": "123", "method": "GET", "url": "https://example.com/?q=[[keyword]]", "response": "items"},
                update_status=False,
                keywords=["测试"],
            )
            self.assertTrue(ok[1])
            mock_update_db.assert_not_called()

    # --- M6: CSV 导出再导入不会把已禁用账号静默重新启用 ---
    def test_account_csv_import_preserves_disabled_flag_with_status_column(self):
        csv_text = (
            "网盘平台,账号备注,凭据内容,优先级,轮询权重,是否启用,已用空间(GB),状态\n"
            "夸克网盘,备用号,cookie_abc,10,1,否,1.2,正常就绪\n"
        )
        with patch("src.services.account_csv_service.get_all_accounts", return_value=[]), \
             patch("src.services.account_csv_service.create_account", return_value=1) as mock_create:
            summary = import_accounts_from_csv(csv_text)
        self.assertEqual(summary["imported"], 1)
        self.assertFalse(mock_create.call_args[0][0]["is_active"])

    # --- M7: LinkCheckEngine 缓存区分提取码并限制缓存大小 ---
    def test_link_check_engine_cache_key_includes_password(self):
        engine = LinkCheckEngine()
        engine.clear_cache()

        fake_detector = MagicMock()
        fake_detector.can_handle.return_value = True
        fake_detector.check.side_effect = [
            {"state": STATE_LOCKED, "summary": "需要提取码"},
            {"state": STATE_OK, "summary": "有效", "file_count": 1},
        ]

        with patch.object(engine, "_detectors", [fake_detector]):
            r1 = engine.check_link("https://pan.quark.cn/s/locktest1")
            r2 = engine.check_link("https://pan.quark.cn/s/locktest1", password="1234")

        self.assertEqual(r1["state"], STATE_LOCKED)
        self.assertEqual(r2["state"], STATE_OK)
        self.assertEqual(fake_detector.check.call_count, 2)

    # --- M8: update_account 空更新时关闭数据库连接 ---
    def test_update_account_closes_conn_on_empty_update(self):
        fake_conn = MagicMock()
        with patch("src.db.accounts.get_db_connection", return_value=fake_conn):
            ok = update_account(1, {})
        self.assertTrue(ok)
        fake_conn.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()

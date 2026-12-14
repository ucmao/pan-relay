import base64
import json
import unittest
from unittest.mock import MagicMock, patch

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

from src.clients.caiyun_client import CaiyunPanClient
from src.clients.caiyun_protocol import SHARE_AES_KEY, decode_share_response, encode_share_payload


class CaiyunProtocolTests(unittest.TestCase):
    def test_share_payload_round_trip(self):
        payload = {"getOutLinkInfoReq": {"linkID": "2yrhPJgg1Nd7g", "pCaID": "root"}}
        raw = base64.b64decode(encode_share_payload(payload))
        body = unpad(AES.new(SHARE_AES_KEY, AES.MODE_CBC, raw[:16]).decrypt(raw[16:]), 16)
        self.assertEqual(json.loads(body), payload)

        response = {"success": True, "data": {"caLst": [{"caId": "folder-1", "caName": "专辑"}]}}
        iv = bytes(range(16))
        ciphertext = AES.new(SHARE_AES_KEY, AES.MODE_CBC, iv).encrypt(pad(json.dumps(response).encode(), 16))
        self.assertEqual(decode_share_response(base64.b64encode(iv + ciphertext)), response)
        self.assertEqual(decode_share_response(json.dumps(response).encode()), response)

    @patch("requests.Session.post")
    def test_public_share_request_uses_new_endpoint(self, post):
        response = MagicMock()
        response.content = b'{"success":true,"code":"0","data":{"caLst":[{"caID":"folder-1"}]}}'
        post.return_value = response

        client = CaiyunPanClient("Basic example")
        result = client.get_share_items("https://yun.139.com/shareweb/#/w/i/2yrhPJgg1Nd7g")

        self.assertEqual(result["data"]["caLst"][0]["caID"], "folder-1")
        args, kwargs = post.call_args
        self.assertIn("/richlifeApp/devapp/IOutLink/getOutLinkInfoV6", args[0])
        self.assertEqual(kwargs["headers"]["Authorization"], "Basic example")
        raw = base64.b64decode(kwargs["data"])
        body = unpad(AES.new(SHARE_AES_KEY, AES.MODE_CBC, raw[:16]).decrypt(raw[16:]), 16)
        self.assertEqual(json.loads(body)["getOutLinkInfoReq"]["linkID"], "2yrhPJgg1Nd7g")

    def test_business_error_is_rejected_even_when_success_true(self):
        self.assertFalse(CaiyunPanClient._ok({"success": True, "code": "9530"}))

    def test_create_share_appends_server_passwd(self):
        client = CaiyunPanClient({"token": "example", "account": "13800000000"})
        response = {
            "code": "0",
            "data": {
                "getOutLinkRes": {
                    "getOutLinkResSet": [{
                        "linkID": "abc123",
                        "linkUrl": "https://yun.139.com/shareweb/#/w/i/abc123",
                        "passwd": "x9k2",
                    }]
                }
            },
        }
        with patch.object(client, "_request_signed_api", return_value=response) as req:
            url = client._create_share(["f1"], [], "测试资源")
        self.assertEqual(url, "https://yun.139.com/shareweb/#/w/i/abc123?pwd=x9k2")
        self.assertEqual(req.call_count, 1)
        self.assertEqual(req.call_args.args[1]["getOutLinkReq"]["encrypt"], 0)

    def test_create_share_falls_back_to_encrypt_1_when_open_share_rejected(self):
        client = CaiyunPanClient({"token": "example", "account": "13800000000"})
        encrypted_resp = {
            "code": "0",
            "data": {
                "getOutLinkRes": {
                    "getOutLinkResSet": [{
                        "linkID": "enc456",
                        "passwd": "4321",
                    }]
                }
            },
        }
        with patch.object(client, "_request_signed_api", side_effect=[None, encrypted_resp]) as req:
            url = client._create_share(["f1"], [], "加密资源")
        self.assertEqual(url, "https://yun.139.com/shareweb/#/w/i/enc456?pwd=4321")
        self.assertEqual(req.call_count, 2)
        self.assertEqual(req.call_args_list[0].args[1]["getOutLinkReq"]["encrypt"], 0)
        self.assertEqual(req.call_args_list[1].args[1]["getOutLinkReq"]["encrypt"], 1)

    def test_create_share_falls_back_to_share_gateway_with_user_domain_id(self):
        client = CaiyunPanClient({"token": "example", "account": "13800000000"})
        gateway_resp = {
            "code": "0",
            "data": {
                "getOutLinkResSet": [{
                    "linkID": "gw789",
                    "linkUrl": "https://yun.139.com/shareweb/#/w/i/gw789",
                    "passwd": "abcd",
                }]
            },
        }
        with patch.object(client, "_request_signed_api", side_effect=[None, None, {"code": "0", "data": {"userDomainId": "998877"}}]), \
             patch.object(client, "_request_share_api", return_value=gateway_resp) as share_req:
            url = client._create_share(["f1"], ["d1"], "新网关资源")
        self.assertEqual(url, "https://yun.139.com/shareweb/#/w/i/gw789?pwd=abcd")
        self.assertEqual(share_req.call_args.kwargs["extra_headers"], {"x-yun-userDomainId": "enabled"})
        payload = share_req.call_args.args[1]["getOutLinkReq"]
        self.assertEqual(payload["userDomainId"], "998877")
        self.assertEqual(payload["coIDLst"], {"item": ["f1"]})
        self.assertEqual(payload["caIDLst"], {"item": ["d1"]})

    def test_format_share_url_does_not_duplicate_pwd(self):
        url = CaiyunPanClient._format_share_url({
            "linkUrl": "https://yun.139.com/shareweb/#/w/i/abc123?pwd=1234",
            "passwd": "1234",
        })
        self.assertEqual(url, "https://yun.139.com/shareweb/#/w/i/abc123?pwd=1234")

    def test_store_forwards_explicit_password_and_parses_passwd_query(self):
        client = CaiyunPanClient({"token": "example", "account": "13800000000"})
        sid, pwd = client._parse_share_url("https://yun.139.com/shareweb/#/w/i/cy999?passwd=qwer")
        self.assertEqual(sid, "cy999")
        self.assertEqual(pwd, "qwer")

        with patch.object(client, "_request_share_api", return_value={"code": "0", "data": {}}) as req:
            client.get_share_items("https://yun.139.com/shareweb/#/w/i/cy999", password="zxcv")
        self.assertEqual(req.call_args.args[1]["getOutLinkInfoReq"]["passwd"], "zxcv")


if __name__ == "__main__":
    unittest.main()

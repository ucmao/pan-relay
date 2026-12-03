import logging
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.clients.base_client import BasePanClient
from src.services.ad_filter_service import is_ad_filename
from src.utils.netdisk_utils import extract_password_from_url

logger = logging.getLogger(__name__)

BAIDU_ERRNO_MAP: Dict[int, str] = {
    -1: "链接失效、缺少提取码或触发访问频繁安全风控",
    -4: "无效登录，请重新登录账号",
    -6: "Cookie已失效，请使用浏览器无痕模式重新获取",
    -7: "转存目录名包含非法字符（不能包含 < > | * ? \\ :）",
    -8: "转存失败，目录中已有同名文件或文件夹存在",
    -9: "链接不存在或提取码错误",
    -10: "网盘总存储空间容量不足",
    -12: "提取码错误",
    -62: "链接访问次数过多，请稍后再试",
    0: "操作成功",
    2: "目标目录不存在或文件不存在",
    4: "目录中存在同名文件",
    12: "转存文件数超过网盘单次限制",
    20: "目标目录配额不足",
    105: "所访问的分享页面不存在",
    115: "该文件涉及敏感违规，禁止分享",
    132: "账号触发百度安全风控，请浏览器登录网盘完成人机验证后重试",
    200025: "提取码已过期或验证失败",
}


def get_baidu_errno_message(errno: Any) -> str:
    """获取百度网盘 errno 对应的中文诊断信息"""
    try:
        code = int(errno)
        return BAIDU_ERRNO_MAP.get(code, f"百度网盘未知错误 (errno={errno})")
    except (ValueError, TypeError):
        return f"百度网盘未知异常 (errno={errno})"


class BaiduPanClient(BasePanClient):
    def __init__(self, credential: str) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Host": "pan.baidu.com",
                "Connection": "keep-alive",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/114.0.0.0 Safari/537.36"
                ),
                "Referer": "https://pan.baidu.com/disk/home",
            }
        )
        self._set_cookie(credential)
        self.randsk = ""
        self.bdstoken = self._get_bdstoken()

    def _set_cookie(self, credential: str) -> None:
        for item in credential.split(";"):
            item = item.strip()
            if not item or "=" not in item:
                continue
            k, v = item.split("=", 1)
            self.session.cookies.set(k.strip(), v.strip(), domain=".baidu.com")

    def store(
        self, share_url: str, to_dir: str = "/"
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        try:
            surl, pwd = self._parse_share_url(share_url)
            if not surl:
                logger.error("百度网盘链接解析失败: %s", share_url)
                return None, None, None

            if pwd and not self._verify_pwd(surl, pwd):
                logger.error("百度网盘提取码验证失败: surl=%s", surl)
                return None, None, None

            share_info = self._get_share_page_info(surl)
            if not share_info:
                logger.error("百度网盘无法获取分享页面详情: surl=%s", surl)
                return None, None, None

            share_id, from_uk, fs_id_list, file_names = share_info
            target_fs_id = fs_id_list[0]
            file_name = file_names[0]

            if to_dir and to_dir != "/":
                self.ensure_dir(to_dir)

            trans_res, actual_to_path = self._transfer_file(share_id, from_uk, [target_fs_id], to_dir, surl=surl)
            if not trans_res:
                logger.error("百度网盘转存失败: %s", file_name)
                return None, None, None

            new_fs_id = trans_res if isinstance(trans_res, int) and trans_res > 1 else None
            # 优先使用百度网盘实际转存路径（兼容 ondup=newcopy 自动重命名场景）
            full_path = actual_to_path or (f"{to_dir.rstrip('/')}/{file_name}" if to_dir != "/" else f"/{file_name}")

            # 广告过滤与净化
            if not self._clean_ad_files(full_path):
                logger.warning("百度网盘转存内容全为广告，已删除并终止分享: %s", full_path)
                return None, None, None

            # 尝试植入个人自定义引流广告 (若已配置并启用)
            try:
                self.add_ad(full_path)
            except Exception:
                pass

            if not new_fs_id:
                new_fs_id = self._get_file_id_by_path(full_path)
            if not new_fs_id:
                logger.error("百度网盘未找到转存后的文件 ID: %s", full_path)
                return full_path, file_name, ""

            new_share_link = self._create_share(new_fs_id)
            if not new_share_link:
                logger.error("百度网盘创建新分享失败: %s", full_path)
                return full_path, file_name, ""

            return full_path, file_name, new_share_link
        except Exception as exc:
            logger.exception("百度网盘 store 异常: %s", exc)
            return None, None, None

    def get_or_create_dir(self, dir_name: str, parent_id: str = "/") -> str:
        """获取或创建百度网盘目标目录"""
        if not dir_name or dir_name.strip() in ("", "/"):
            return parent_id if parent_id else "/"
        clean_dir = dir_name.strip().strip("/")
        parent_clean = "/" + parent_id.strip("/") if parent_id and parent_id != "/" else ""
        target_path = f"{parent_clean}/{clean_dir}"
        self.ensure_dir(target_path)
        return target_path

    def copy_file(self, src_path: str, dest_dir: str, new_name: Optional[str] = None) -> bool:
        """在百度网盘内部快速复制文件或文件夹到指定目录"""
        clean_src = "/" + src_path.strip("/")
        clean_dest = "/" + dest_dir.strip("/")
        filename = new_name or clean_src.rsplit("/", 1)[-1]
        logger.info("百度网盘内部复制文件: %s -> %s (%s)", clean_src, clean_dest, filename)
        payload = {
            "filelist": self._to_json([{"path": clean_src, "dest": clean_dest, "newname": filename, "ondup": "newcopy"}])
        }
        params = {
            "async": 0,
            "onnest": "fail",
            "opera": "copy",
            "bdstoken": self.bdstoken,
            "newVerify": 1,
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        try:
            data = self._request("POST", "https://pan.baidu.com/api/filemanager", params=params, data=payload)
            if data and data.get("errno") == 0:
                return True
            logger.warning("百度网盘内部复制返回非零 errno: %s", data)
            return False
        except Exception as exc:
            logger.error("百度网盘内部复制请求异常: %s", exc)
            return False

    def _search_file_path(self, keyword: str) -> Optional[str]:
        """按关键字搜索网盘内的文件，返回匹配项的完整路径"""
        try:
            res = self._request("GET", "https://pan.baidu.com/api/search", params={
                "key": keyword,
                "bdstoken": self.bdstoken,
                "clienttype": 0,
                "web": 1,
                "page": 1,
                "num": 20,
            })
            for item in (res or {}).get("list", []):
                if item.get("server_filename") == keyword and item.get("path"):
                    return item["path"]
        except Exception as exc:
            logger.warning("百度网盘搜索文件异常: %s", exc)
        return None

    def add_ad(self, target_path: str, ad_share_url: Optional[str] = None) -> bool:
        """
        向百度网盘指定的转存目录植入个人自定义引流/广告文件。
        支持转存他人分享链接，或通过同盘内部快速拷贝支持本账号分享链接。
        """
        target_url = (ad_share_url or "").strip()
        if not target_url:
            from src.services.system_config_service import get_ad_share_url_for_disk
            target_url = get_ad_share_url_for_disk("baidu")
        if not target_url:
            return False

        surl, pwd = self._parse_share_url(target_url)
        if not surl:
            logger.warning("百度网盘广告植入链接无效: %s", target_url)
            return False

        try:
            if pwd:
                self._verify_pwd(surl, pwd)
            share_info = self._get_share_page_info(surl)
            if not share_info:
                return False
            share_id, from_uk, fs_id_list, file_names = share_info
            if not fs_id_list:
                return False
            clean_target = "/" + target_path.strip("/")

            # 1. 尝试常规外部分享转存方式
            res = self._transfer_file(share_id, from_uk, [fs_id_list[0]], clean_target, surl=surl)
            trans_ok = res[0] if isinstance(res, tuple) else res
            if trans_ok:
                logger.info("百度网盘已向目录 %s 成功转存引流文件 (surl=%s)", clean_target, surl)
                return True

            # 2. 若转存失败（如属于本账号分享触发 errno: 2 '文件已存在'），降级尝试本账号同盘内部拷贝
            target_filename = file_names[0] if (file_names and len(file_names) > 0) else ""
            if target_filename:
                logger.info("百度网盘外部分享转存未成功，尝试通过同盘内部快速拷贝: %s -> %s", target_filename, clean_target)
                # 先尝试根目录
                src_path = f"/{target_filename}"
                copy_res = self.copy_file(src_path, clean_target, target_filename)
                if not copy_res:
                    # 尝试通过搜索定位该广告文件在当前网盘中的实际路径
                    found_path = self._search_file_path(target_filename)
                    if found_path and found_path != f"{clean_target}/{target_filename}":
                        copy_res = self.copy_file(found_path, clean_target, target_filename)
                if copy_res:
                    logger.info("百度网盘已通过内部拷贝成功植入引流文件至目录 %s", clean_target)
                    return True
        except Exception as exc:
            logger.error("百度网盘植入自定义广告异常: %s", exc)
        return False


    def _clean_ad_files(self, target_path: str) -> bool:
        """
        扫描百度网盘转存目标目录/文件，清理广告引流文件。
        若转存内容全为广告，则删除并返回 False；否则返回 True。
        """
        clean_path = "/" + target_path.strip("/")
        normalized_path = clean_path[:-1] if clean_path.endswith("/") else clean_path
        filename = normalized_path.rsplit("/", 1)[-1]

        # 1. 检查根文件/文件夹本身是否为广告
        if is_ad_filename(filename):
            logger.info("百度网盘转存项本身命中广告关键词，正在清理: %s", clean_path)
            self.del_file([clean_path])
            return False

        # 2. 尝试作为目录列取子文件
        try:
            params = {
                "dir": clean_path,
                "bdstoken": self.bdstoken,
                "clienttype": 0,
                "web": 1,
                "page": 1,
                "num": 1000,
                "order": "time",
                "desc": 1,
            }
            data = self._request("GET", "https://pan.baidu.com/api/list", params=params)
            if data.get("errno") == 0:
                sub_list = data.get("list") or []
                if sub_list:
                    total_count = len(sub_list)
                    ad_paths_to_del = []
                    for item in sub_list:
                        s_name = item.get("server_filename", "")
                        s_path = item.get("path", "")
                        if s_path and is_ad_filename(s_name):
                            logger.info("百度网盘检测到广告文件并准备清理: %s", s_path)
                            ad_paths_to_del.append(s_path)

                    if ad_paths_to_del:
                        self.del_file(ad_paths_to_del)
                        logger.info("百度网盘已清理 %d 个广告文件", len(ad_paths_to_del))

                    if len(ad_paths_to_del) >= total_count:
                        logger.warning("百度网盘目录 %s 内容全为广告，正在删除空目录...", clean_path)
                        self.del_file([clean_path])
                        return False
        except Exception as exc:
            logger.debug("百度网盘非目录或列目录异常 (跳过子目录广告清理): %s", exc)

        return True

    def del_file(self, file_path_list: List[str]) -> bool:
        if not file_path_list:
            return True

        # 规范化清理文件路径列表，确保每个路径非空且以 / 开头
        clean_paths = []
        for p in file_path_list:
            if not p:
                continue
            p_str = str(p).strip()
            if not p_str.startswith("/"):
                p_str = "/" + p_str
            clean_paths.append(p_str)

        if not clean_paths:
            return True

        logger.info("正在删除百度网盘文件: %s", clean_paths)
        if not self.bdstoken:
            self.bdstoken = self._get_bdstoken()

        params = {
            "async": 2,
            "onnest": "fail",
            "opera": "delete",
            "bdstoken": self.bdstoken,
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        payload = {"filelist": self._to_json(clean_paths)}

        try:
            data = self._request(
                "POST",
                "https://pan.baidu.com/api/filemanager",
                params=params,
                data=payload,
            )
            errno = data.get("errno")
            if errno == 0:
                logger.info("百度网盘删除请求已提交: task=%s", data.get("taskid"))
                return True
            if errno == 2:
                logger.warning("百度网盘文件不存在，按删除成功处理: %s", clean_paths)
                return True
            logger.error("百度网盘删除失败: %s (%s)", get_baidu_errno_message(errno), data)
            return False
        except Exception as exc:
            logger.error("百度网盘删除请求异常: %s", exc)
            return False

    def ensure_dir(self, dir_path: str) -> bool:
        """检查并确保百度网盘目录存在，若不存在则自动创建"""
        if not dir_path or dir_path.strip() in ("", "/"):
            return True
        clean_path = "/" + dir_path.strip("/")
        try:
            params = {
                "a": "commit",
                "channel": "chunlei",
                "clienttype": 0,
                "web": 1,
                "app_id": 250528,
                "bdstoken": self.bdstoken,
            }
            payload = {
                "path": clean_path,
                "isdir": 1,
                "size": 0,
                "block_list": "[]",
                "rtype": 0,
            }
            data = self._request("POST", "https://pan.baidu.com/api/create", params=params, data=payload)
            errno = data.get("errno")
            # 0: 成功创建; -8: 目录已存在
            if errno in (0, -8):
                logger.info("百度网盘目标目录确认正常: %s", clean_path)
                return True
            logger.warning("百度网盘创建目录响应: %s (%s)", get_baidu_errno_message(errno), data)
            return False
        except Exception as exc:
            logger.error("百度网盘检查/创建目录异常: %s", exc)
            return False

    def _get_bdstoken(self) -> str:
        try:
            data = self._request(
                "GET",
                "https://pan.baidu.com/api/gettemplatevariable?fields=[%22bdstoken%22]",
            )
            token = (data.get("result") or {}).get("bdstoken", "")
            if token:
                return token
        except Exception as exc:
            logger.warning("获取百度网盘 bdstoken 异常: %s", exc)

        # 备选获取方案：从百度网盘主页 HTML 正则提取 bdstoken
        try:
            resp = self.session.get("https://pan.baidu.com/disk/home", timeout=10)
            if resp.status_code == 200:
                match = re.search(r'["\']bdstoken["\']\s*:\s*["\']([a-zA-Z0-9]+)["\']', resp.text)
                if match:
                    return match.group(1)
        except Exception as exc:
            logger.debug("从百度主页提取 bdstoken 备选方案失败: %s", exc)
        return ""

    def _parse_share_url(self, url: str) -> Tuple[str, str]:
        surl_match = re.search(r"s/1([a-zA-Z0-9-_]+)", url) or re.search(
            r"surl=([a-zA-Z0-9-_]+)", url
        )
        surl = surl_match.group(1) if surl_match else ""
        if not surl and "baidu.com/s/" in url:
            candidate = url.split("baidu.com/s/")[-1].split(" ")[0].split("?")[0]
            surl = candidate[1:] if candidate.startswith("1") else candidate

        pwd = extract_password_from_url(url) or ""
        return surl, pwd

    def _verify_pwd(self, surl: str, pwd: str) -> bool:
        import urllib.parse

        params = {
            "surl": surl,
            "t": int(time.time() * 1000),
            "bdstoken": self.bdstoken,
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        payload = {"pwd": pwd, "vcode": "", "vcode_str": ""}
        try:
            data = self._request(
                "POST",
                "https://pan.baidu.com/share/verify",
                params=params,
                data=payload,
                headers={"Referer": f"https://pan.baidu.com/s/1{surl}"},
            )
            if data.get("errno") == 0:
                raw_randsk = data.get("randsk", "")
                if raw_randsk:
                    self.randsk = raw_randsk
                    self.session.cookies.set("BDCLND", raw_randsk, domain=".baidu.com")
                    self.session.cookies.set("BDCLND", raw_randsk, domain="pan.baidu.com")
                return True
            errno = data.get("errno")
            logger.warning("百度网盘提取码校验失败: %s (%s)", get_baidu_errno_message(errno), data)
            return False
        except Exception as exc:
            logger.error("百度网盘提取码验证异常: %s", exc)
            return False

    def _get_share_page_info(
        self, surl: str
    ) -> Optional[Tuple[str, str, List[str], List[str]]]:
        # 1. 优先调用官方 JSON 接口 share/list 获取结构化分享详情
        list_url = "https://pan.baidu.com/share/list"
        params = {
            "web": "1",
            "page": "1",
            "num": "100",
            "order": "time",
            "desc": "1",
            "showempty": "0",
            "shorturl": surl,
            "root": "1",
            "clienttype": "0",
            "app_id": "250528",
        }

        try:
            headers = {"Referer": f"https://pan.baidu.com/s/1{surl}", "Accept-Encoding": "identity"}
            data = self._request("GET", list_url, params=params, headers=headers)
            if data.get("errno") == 0:
                share_id = str(data.get("share_id") or "")
                share_uk = str(data.get("uk") or data.get("share_uk") or "")
                file_list = data.get("list") or []
                fs_ids = [str(item["fs_id"]) for item in file_list if "fs_id" in item]
                file_names = [item["server_filename"] for item in file_list if "server_filename" in item]

                if share_id and share_uk and fs_ids and file_names:
                    logger.info("通过 share/list 接口成功获取分享详情: share_id=%s, files=%s", share_id, file_names)
                    return share_id, share_uk, fs_ids, file_names
            else:
                logger.warning("share/list 接口返回非0状态: %s (%s)", get_baidu_errno_message(data.get("errno")), data)
        except Exception as exc:
            logger.warning("通过 share/list 接口获取详情异常，尝试 HTML 页面解析兜底: %s", exc)

        # 2. 兜底方案：请求页面 HTML 正则解析
        try:
            headers = {"Referer": f"https://pan.baidu.com/s/1{surl}", "Accept-Encoding": "identity"}
            response = self.session.get(f"https://pan.baidu.com/s/1{surl}", headers=headers, timeout=20)
            response.raise_for_status()
            html = response.text

            share_id = re.search(r'"shareid":(\d+),', html) or re.search(r'"share_id":(\d+),', html)
            share_uk = re.search(r'"share_uk":"?(\d+)"?,', html) or re.search(r'"uk":"?(\d+)"?,', html)
            fs_ids = list(dict.fromkeys(re.findall(r'"fs_id":(\d+),', html)))
            file_names = list(dict.fromkeys(re.findall(r'"server_filename":"(.+?)",', html)))

            if share_id and share_uk and fs_ids and file_names:
                return share_id.group(1), share_uk.group(1), fs_ids, file_names
            logger.error("百度网盘分享页面 HTML 正则未能匹配到必要参数 (surl=%s)", surl)
            return None
        except Exception as exc:
            logger.error("百度网盘解析分享页面异常: %s", exc)
            return None

    def _transfer_file(
        self, share_id: str, from_uk: str, fs_id_list: List[str], to_path: str, surl: str = ""
    ) -> Tuple[Optional[int], Optional[str]]:
        params = {
            "shareid": share_id,
            "from": from_uk,
            "ondup": "newcopy",
            "async": 1,
            "bdstoken": self.bdstoken,
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        payload = {
            "fsidlist": f"[{','.join(str(item) for item in fs_id_list)}]",
            "path": to_path,
        }
        headers = {
            "Referer": f"https://pan.baidu.com/s/1{surl}" if surl else "https://pan.baidu.com/disk/home"
        }
        try:
            data = self._request(
                "POST",
                "https://pan.baidu.com/share/transfer",
                params=params,
                data=payload,
                headers=headers,
            )
            errno = data.get("errno")
            if errno == 0:
                to_fs_id = None
                actual_path = None
                try:
                    first_item = data.get("extra", {}).get("list", [{}])[0]
                    raw_id = first_item.get("to_fs_id")
                    if raw_id:
                        to_fs_id = int(raw_id)
                    actual_path = first_item.get("to")
                except Exception:
                    pass
                return to_fs_id or 1, actual_path
            logger.error("百度网盘转存失败: %s (%s)", get_baidu_errno_message(errno), data)
            return None, None
        except Exception as exc:
            logger.error("百度网盘转存请求异常: %s", exc)
            return None, None

    def _get_file_id_by_path(self, path: str) -> Optional[int]:
        if path == "/":
            return None

        normalized_path = path[:-1] if path.endswith("/") else path
        dir_path, filename = normalized_path.rsplit("/", 1)
        dir_path = dir_path or "/"

        params = {
            "dir": dir_path,
            "bdstoken": self.bdstoken,
            "clienttype": 0,
            "web": 1,
            "page": 1,
            "num": 1000,
            "order": "time",
            "desc": 1,
        }
        try:
            data = self._request("GET", "https://pan.baidu.com/api/list", params=params)
            if data.get("errno") != 0:
                logger.warning("百度网盘列目录失败: %s", get_baidu_errno_message(data.get("errno")))
                return None
            for item in data.get("list", []):
                if item.get("server_filename") == filename:
                    return item.get("fs_id")
            return None
        except Exception as exc:
            logger.error("百度网盘按路径查询文件 ID 异常: %s", exc)
            return None

    def _create_share(self, fs_id: int) -> Optional[str]:
        params = {
            "bdstoken": self.bdstoken,
            "channel": "chunlei",
            "clienttype": 0,
            "web": 1,
            "app_id": 250528,
        }
        pwd = "".join(random.sample("0123456789abcdefghijklmnopqrstuvwxyz", 4))
        payload = {
            "fid_list": f"[{fs_id}]",
            "schannel": 4,
            "channel_list": "[]",
            "period": 0,
            "pwd": pwd,
        }

        try:
            data = self._request(
                "POST",
                "https://pan.baidu.com/share/set",
                params=params,
                data=payload,
            )
            errno = data.get("errno")
            if errno == 0 and (data.get("shorturl") or data.get("link")):
                link = data.get("shorturl") or data.get("link")
                if not link.startswith("http"):
                    link = f"https://pan.baidu.com/s/{link}"
                return f"{link}?pwd={pwd}" if "?pwd=" not in link else link
            logger.error("百度网盘创建分享失败: %s (%s)", get_baidu_errno_message(errno), data)
            return None
        except Exception as exc:
            logger.error("百度网盘创建分享请求异常: %s", exc)
            return None

    def _request(
        self,
        method: str,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        req_headers = {"Accept-Encoding": "identity"}
        if headers:
            req_headers.update(headers)
        response = self.session.request(method, url, params=params, data=data, headers=req_headers, timeout=20)
        response.raise_for_status()
        return response.json()

    def get_user_and_space_info(self) -> Dict[str, Any]:
        """
        获取百度网盘用户信息与空间容量配额。
        """
        info = {
            "username": "",
            "total_space_bytes": 0,
            "used_space_bytes": 0,
            "vip_status": 0,
        }
        try:
            quota_resp = self._request("GET", "https://pan.baidu.com/api/quota", params={"checkfree": 1, "checkexpire": 1})
            if quota_resp and quota_resp.get("errno") == 0:
                info["total_space_bytes"] = int(quota_resp.get("total") or 0)
                info["used_space_bytes"] = int(quota_resp.get("used") or 0)
        except Exception as e:
            logger.warning(f"百度网盘获取容量配额异常: {e}")

        try:
            uinfo_resp = self._request("GET", "https://pan.baidu.com/rest/2.0/xpan/nas", params={"method": "uinfo"})
            if uinfo_resp and uinfo_resp.get("errno") == 0:
                name = uinfo_resp.get("netdisk_name") or uinfo_resp.get("baidu_name") or ""
                if name:
                    info["username"] = name
                vip_type = int(uinfo_resp.get("vip_type", 0))
                info["vip_status"] = vip_type
        except Exception as e:
            logger.warning(f"百度网盘获取用户信息异常: {e}")

        return info

    @staticmethod
    def _to_json(value: Any) -> str:
        import json

        return json.dumps(value, ensure_ascii=False)


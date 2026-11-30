# src/routes/search_routes.py

from flask import Blueprint, request, jsonify, Response, stream_with_context

import json
import logging
import time

from src.pan_operator import create_share, del_share
from src.services.log_service import record_log
from src.services.search_service import (
    generate_search_stream_events,
    search_public_resources,
)
from src.services.link_checker import (
    check_link,
    check_links_batch,
    STATE_BAD,
)
from src.services.security_service import (
    check_request_security,
    check_link_check_security,
    check_view_link_security,
    verify_same_origin_request,
    verify_frontend_token,
    IPConcurrencyGuard,
    LinkCheckConcurrencyGuard,
)
from src.services.system_config_service import (
    is_public_search_api_enabled,
    is_frontend_enabled,
    get_frontend_link_check_config,
    get_security_config,
)
from src.services.log_service import record_log, get_current_client_ip
from src.services.temp_share_service import cleanup_expired_temp_shares, resolve_view_url
from src.utils.auth_utils import token_required
from src.utils.netdisk_utils import FRONTEND_DISPLAY_NETDISK_OPTIONS, parse_netdisk_names

logger = logging.getLogger(__name__)

search_bp = Blueprint("search", __name__)


@search_bp.route("/api/search_stream", methods=["GET"])
def search_stream():
    """
    使用 Server-Sent Events (SSE) 实时流式返回搜索结果。
    """
    if not is_frontend_enabled():
        return jsonify({"error": "前台 Web 搜索界面当前已关闭"}), 403

    keyword = (request.args.get("keyword") or "").strip()
    if not keyword:
        return jsonify({"error": "请提供搜索关键词"}), 400

    sec_cfg = get_security_config()
    min_len = sec_cfg.get("min_keyword_length", 2)
    if len(keyword) < min_len:
        return jsonify({"error": f"搜索关键词过短，请至少输入 {min_len} 个字符"}), 400

    allowed, err_msg, status_code = check_request_security()
    if not allowed:
        return jsonify({"error": err_msg}), status_code

    client_ip = get_current_client_ip()
    logger.info(f"用户 SSE 搜索关键词: {keyword} (IP: {client_ip})")

    def generate_events():
        with IPConcurrencyGuard(client_ip):
            for payload in generate_search_stream_events(keyword, action="search.web"):
                yield f"data: {payload}\n\n"

    return Response(stream_with_context(generate_events()), mimetype="text/event-stream")


@search_bp.route("/api", methods=["GET"])
def search_api():
    """
    对外公开的聚合搜索接口
    """
    if not is_public_search_api_enabled():
        return jsonify({"success": False, "message": "公开聚合接口当前已关闭"}), 403

    keyword = (request.args.get("keyword", "", type=str) or "").strip()
    if not keyword:
        return jsonify({"success": False, "message": "请提供搜索关键词"}), 400

    sec_cfg = get_security_config()
    min_len = sec_cfg.get("min_keyword_length", 2)
    if len(keyword) < min_len:
        return jsonify({"success": False, "message": f"搜索关键词过短，请至少输入 {min_len} 个字符"}), 400

    allowed, err_msg, status_code = check_request_security()
    if not allowed:
        return jsonify({"success": False, "message": err_msg}), status_code

    client_ip = get_current_client_ip()
    limit = request.args.get("limit", 100, type=int)
    raw_clouds = request.args.getlist("cloud_name") + request.args.getlist("cloud_names")
    target_clouds = parse_netdisk_names(raw_clouds)

    invalid_clouds = [c for c in target_clouds if c not in FRONTEND_DISPLAY_NETDISK_OPTIONS]
    if invalid_clouds:
        invalid_str = ", ".join(invalid_clouds)
        return jsonify({
            "success": False,
            "message": f"不支持的网盘类型: {invalid_str}",
            "supported_cloud_names": FRONTEND_DISPLAY_NETDISK_OPTIONS,
        }), 400

    passed_cloud = (
        next(iter(target_clouds))
        if len(target_clouds) == 1
        else (target_clouds if target_clouds else "")
    )

    with IPConcurrencyGuard(client_ip):
        success, message, results = search_public_resources(
            keyword=keyword,
            limit=limit,
            cloud_name=passed_cloud,
        )

    if not success:
        status_code = 400 if "请提供搜索关键词" in message else 500
        return jsonify({"success": False, "message": message}), status_code

    return jsonify({"success": True, "total": len(results), "results": results})



@search_bp.route("/api/check/links", methods=["POST"])
def check_links_api():
    """
    批量检测网盘分享链接有效性接口（前台专用，含同源校验、开关检查、批量上限与频率限制）
    """
    start_time = time.time()
    if not is_frontend_enabled():
        return jsonify({"success": False, "message": "前台 Web 搜索界面当前已关闭"}), 403

    link_check_cfg = get_frontend_link_check_config()
    if not link_check_cfg.get("enable_link_check", True):
        return jsonify({"success": False, "message": "前台链接有效性检测功能当前已关闭"}), 403

    origin_ok, origin_err, origin_status = verify_same_origin_request()
    if not origin_ok:
        record_log(
            log_type="api",
            action="web.link_check.batch",
            query_text="来源校验拦截",
            status_code=origin_status,
            error_message=origin_err,
        )
        return jsonify({"success": False, "message": origin_err}), origin_status

    token_ok, token_err, token_status = verify_frontend_token()
    if not token_ok:
        record_log(
            log_type="api",
            action="web.link_check.batch",
            query_text="前台令牌校验拦截",
            status_code=token_status,
            error_message=token_err,
        )
        return jsonify({"success": False, "message": token_err}), token_status

    data = request.get_json(silent=True) or {}
    items = data.get("items")
    if not items or not isinstance(items, list):
        return jsonify({"success": False, "message": "缺少有效的 items 列表参数"}), 400

    allowed, err_msg, status_code = check_link_check_security(batch_size=len(items))
    if not allowed:
        record_log(
            log_type="api",
            action="web.link_check.batch",
            query_text=f"批量检测 {len(items)} 条链接",
            status_code=status_code,
            error_message=err_msg,
        )
        return jsonify({"success": False, "message": err_msg}), status_code

    client_ip = get_current_client_ip()
    with LinkCheckConcurrencyGuard(client_ip):
        results = check_links_batch(items)

    duration_ms = int((time.time() - start_time) * 1000)
    record_log(
        log_type="api",
        action="web.link_check.batch",
        query_text=f"批量检测 {len(items)} 条链接",
        status_code=200,
        duration_ms=duration_ms,
        result_count=len(results),
    )
    return jsonify({"success": True, "total": len(results), "results": results})


@search_bp.route("/api/check/link", methods=["GET"])
def check_single_link_api():
    """
    单条网盘分享链接检测接口（前台专用，含同源校验、开关检查与频率限制）
    """
    start_time = time.time()
    if not is_frontend_enabled():
        return jsonify({"success": False, "message": "前台 Web 搜索界面当前已关闭"}), 403

    link_check_cfg = get_frontend_link_check_config()
    if not link_check_cfg.get("enable_link_check", True):
        return jsonify({"success": False, "message": "前台链接有效性检测功能当前已关闭"}), 403

    origin_ok, origin_err, origin_status = verify_same_origin_request()
    if not origin_ok:
        record_log(
            log_type="api",
            action="web.link_check.single",
            query_text=request.args.get("url", "").strip(),
            status_code=origin_status,
            error_message=origin_err,
        )
        return jsonify({"success": False, "message": origin_err}), origin_status

    token_ok, token_err, token_status = verify_frontend_token()
    if not token_ok:
        record_log(
            log_type="api",
            action="web.link_check.single",
            query_text=request.args.get("url", "").strip(),
            status_code=token_status,
            error_message=token_err,
        )
        return jsonify({"success": False, "message": token_err}), token_status

    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"success": False, "message": "请提供待检测的网盘链接 (url)"}), 400

    allowed, err_msg, status_code = check_link_check_security(batch_size=1)
    if not allowed:
        record_log(
            log_type="api",
            action="web.link_check.single",
            query_text=url,
            status_code=status_code,
            error_message=err_msg,
        )
        return jsonify({"success": False, "message": err_msg}), status_code

    password = request.args.get("password")
    disk_type = request.args.get("disk_type")
    force_refresh = request.args.get("refresh", "false").lower() in ("true", "1")

    client_ip = get_current_client_ip()
    with LinkCheckConcurrencyGuard(client_ip):
        res = check_link(url, password=password, disk_type=disk_type, force_refresh=force_refresh)

    duration_ms = int((time.time() - start_time) * 1000)
    record_log(
        log_type="api",
        action="web.link_check.single",
        query_text=url,
        status_code=200,
        duration_ms=duration_ms,
        result_count=1,
    )
    return jsonify({"success": True, "data": res})


@search_bp.route("/create_share", methods=["POST"])
@token_required
def create_share_route():
    start_time = time.time()
    try:
        share_data = request.get_json()
        if not share_data:
            record_log(
                log_type="transfer",
                action="transfer.create_share",
                query_text="",
                status_code=400,
                error_message="缺少参数",
                duration_ms=0,
            )
            return jsonify({"error": "缺少参数"}), 400
        result = create_share(share_data)
        duration_ms = int((time.time() - start_time) * 1000)
        query_text = share_data.get("share_url") or share_data.get("title")
        if result:
            logger.info(f"分享创建成功: {share_data.get('title')}")
            record_log(
                log_type="transfer",
                action="transfer.create_share",
                query_text=query_text,
                status_code=200,
                duration_ms=duration_ms,
                result_count=1,
            )
            return jsonify({"message": "分享创建成功", "success": True}), 200
        else:
            logger.warning(f"分享创建失败: {share_data.get('title')}")
            record_log(
                log_type="transfer",
                action="transfer.create_share",
                query_text=query_text,
                status_code=500,
                error_message="网盘转存/分享创建失败",
                duration_ms=duration_ms,
            )
            return jsonify({"error": "分享创建失败", "success": False}), 500
    except Exception as e:
        duration_ms = int((time.time() - start_time) * 1000)
        record_log(
            log_type="transfer",
            action="transfer.create_share",
            query_text=str(request.get_json(silent=True) or {}),
            status_code=500,
            error_message=str(e),
            duration_ms=duration_ms,
        )
        logger.error(f"创建分享时发生未知错误: {str(e)}", exc_info=True)
        return jsonify({"error": f"发生未知错误: {str(e)}"}), 500


@search_bp.route("/del_share", methods=["POST"])
@token_required
def del_share_route():
    start_time = time.time()
    try:
        share_data = request.get_json()
        if not share_data:
            return jsonify({"error": "缺少参数"}), 400
        result = del_share(share_data)
        duration_ms = int((time.time() - start_time) * 1000)
        query_text = share_data.get("share_url") or ""
        if result:
            logger.info(f"分享删除成功: URL={share_data.get('share_url')}")
            record_log(
                log_type="transfer",
                action="transfer.del_share",
                query_text=query_text,
                status_code=200,
                duration_ms=duration_ms,
            )
            return jsonify({"message": "分享删除成功", "success": True}), 200
        else:
            logger.warning(f"分享删除失败: URL={share_data.get('share_url')}")
            record_log(
                log_type="transfer",
                action="transfer.del_share",
                query_text=query_text,
                status_code=500,
                error_message="删除转存分享失败",
                duration_ms=duration_ms,
            )
            return jsonify({"error": "分享删除失败", "success": False}), 500
    except Exception as e:
        duration_ms = int((time.time() - start_time) * 1000)
        record_log(
            log_type="transfer",
            action="transfer.del_share",
            query_text=str(request.get_json(silent=True) or {}),
            status_code=500,
            error_message=str(e),
            duration_ms=duration_ms,
        )
        logger.error(f"删除分享时发生未知错误: {str(e)}", exc_info=True)
        return jsonify({"error": f"发生未知错误: {str(e)}"}), 500


@search_bp.route("/api/view-link", methods=["POST"])
def resolve_view_link():
    if not is_frontend_enabled():
        return jsonify({"success": False, "message": "前台 Web 搜索界面当前已关闭"}), 403

    origin_ok, origin_err, origin_status = verify_same_origin_request()
    if not origin_ok:
        record_log(
            log_type="transfer",
            action="transfer.view_link",
            query_text="来源校验拦截",
            status_code=origin_status,
            error_message=origin_err,
        )
        return jsonify({"success": False, "message": origin_err}), origin_status

    token_ok, token_err, token_status = verify_frontend_token()
    if not token_ok:
        record_log(
            log_type="transfer",
            action="transfer.view_link",
            query_text="前台令牌校验拦截",
            status_code=token_status,
            error_message=token_err,
        )
        return jsonify({"success": False, "message": token_err}), token_status

    sec_ok, sec_err, sec_status = check_view_link_security()
    if not sec_ok:
        record_log(
            log_type="transfer",
            action="transfer.view_link",
            query_text="安全限流拦截",
            status_code=sec_status,
            error_message=sec_err,
        )
        return jsonify({"success": False, "message": sec_err}), sec_status

    start_time = time.time()
    data = request.get_json() or {}
    original_url = data.get("url", "")
    title = data.get("title", "未命名资源")
    netdisk_name = data.get("netdisk_name", "")

    if not original_url:
        record_log(
            log_type="transfer",
            action="transfer.view_link",
            query_text="",
            status_code=400,
            error_message="缺少链接参数",
            duration_ms=0,
        )
        return jsonify({"success": False, "message": "缺少链接参数"}), 400

    resolved = resolve_view_url(title=title, original_url=original_url, netdisk_name=netdisk_name)
    duration_ms = int((time.time() - start_time) * 1000)
    record_log(
        log_type="transfer",
        action="transfer.view_link",
        query_text=f"{original_url} [{netdisk_name or 'auto'}]",
        status_code=200 if resolved.get("mode") != "error" else 500,
        error_message=resolved.get("message") if resolved.get("mode") == "error" else None,
        duration_ms=duration_ms,
    )
    return jsonify({"success": True, **resolved})


@search_bp.route("/api/temp-shares/cleanup", methods=["POST"])
@token_required
def cleanup_temp_shares():
    cleaned_count = cleanup_expired_temp_shares()
    record_log(
        log_type="system",
        action="system.temp_shares_cleanup",
        status_code=200,
        result_count=cleaned_count,
    )
    return jsonify({"success": True, "cleaned_count": cleaned_count})


# 简单的内存防刷限流器 (IP -> timestamp)
_request_resource_rate_limit = {}


@search_bp.route("/api/request_resource", methods=["POST"])
def submit_resource_request():
    """前台用户提交求片/需求提交接口"""
    if not is_frontend_enabled():
        return jsonify({"success": False, "message": "前台服务当前已关闭"}), 403

    from src.services.system_config_service import is_resource_request_enabled
    if not is_resource_request_enabled():
        return jsonify({"success": False, "message": "求片功能当前已关闭"}), 403

    data = request.get_json(silent=True) or {}
    resource_name = str(data.get("resource_name") or "").strip()
    contact = str(data.get("contact") or "").strip()
    note = str(data.get("note") or "").strip()

    if not resource_name:
        return jsonify({"success": False, "message": "请输入要寻找的资源名称"}), 400

    if len(resource_name) > 120:
        return jsonify({"success": False, "message": "资源名称不能超过 120 个字符"}), 400

    client_ip = get_current_client_ip()
    now = time.time()
    last_req_time = _request_resource_rate_limit.get(client_ip, 0)
    if now - last_req_time < 5.0:
        return jsonify({"success": False, "message": "提交过于频繁，请稍候再试"}), 429
    _request_resource_rate_limit[client_ip] = now

    from src.db.resource_requests import create_resource_request
    ok, msg, req_id = create_resource_request(
        resource_name=resource_name,
        contact=contact,
        note=note,
        client_ip=client_ip,
    )
    if not ok:
        return jsonify({"success": False, "message": msg}), 500

    return jsonify({"success": True, "message": "需求已提交，感谢您的反馈！", "request_id": req_id})


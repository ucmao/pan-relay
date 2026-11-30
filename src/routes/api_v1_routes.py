# src/routes/api_v1_routes.py

from flask import Blueprint, jsonify, request, Response, render_template, stream_with_context
import json
import logging
import time

from src.services.log_service import record_log
from src.services.search_service import (
    generate_search_stream_events,
    search_public_resources,
    search_in_database,
)
from src.services.link_checker import (
    check_link,
    check_links_batch,
    STATE_BAD,
    STATE_LOCKED,
)
from src.services.temp_share_service import resolve_view_url
from src.services.resource_service import list_resources
from src.services.system_config_service import (
    get_api_mode_config,
    get_search_api_scope,
    get_search_api_limit,
    get_search_api_scope_lock,
    get_search_api_limit_lock,
    get_transfer_api_key,
    is_public_search_api_enabled,
    get_security_config,
)
from src.services.security_service import (
    check_request_security,
    check_link_check_security,
    verify_api_key_if_configured,
    IPConcurrencyGuard,
    LinkCheckConcurrencyGuard,
)
from src.services.log_service import record_log, get_current_client_ip
from src.utils.netdisk_utils import FRONTEND_DISPLAY_NETDISK_OPTIONS, parse_netdisk_names


logger = logging.getLogger(__name__)

api_v1_bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")


@api_v1_bp.route("/status", methods=["GET"])
def api_status():
    """
    获取服务运行状态、API 模式配置及所有可用 API 节点列表（脱敏，不暴露密钥）。
    """
    mode_config = dict(get_api_mode_config())
    raw_key = mode_config.pop("transfer_api_key", "")
    mode_config["transfer_api_key_configured"] = bool(raw_key)
    mode_config["public_api_enabled"] = is_public_search_api_enabled()
    return jsonify({
        "success": True,
        "service": "pan-relay",
        "version": "1.0.0",
        "status": "healthy",
        "api_mode": mode_config,
        "endpoints": {
            "status": "/api/v1/status",
            "search": "/api/v1/search",
            "search_stream": "/api/v1/search/stream",
            "transfer": "/api/v1/transfer",
            "link_check": "/api/v1/link/check",
            "resources": "/api/v1/resources",
            "docs": "/api/v1/docs",
        },
    })


def _resolve_search_api_options(req):
    keyword = req.args.get("keyword", "", type=str).strip()

    # 结果上限与防护锁
    default_limit = get_search_api_limit()
    limit_lock = get_search_api_limit_lock()
    req_limit = req.args.get("limit", None, type=int)
    if limit_lock:
        limit = min(req_limit, default_limit) if (req_limit is not None and req_limit > 0) else default_limit
    else:
        limit = req_limit if (req_limit is not None and req_limit > 0) else default_limit

    raw_clouds = req.args.getlist("cloud_name") + req.args.getlist("cloud_names")
    target_clouds = parse_netdisk_names(raw_clouds)

    # 作用域与防护锁
    scope_lock = get_search_api_scope_lock()
    req_scope = req.args.get("scope", "", type=str).strip().lower()
    if scope_lock:
        scope = get_search_api_scope()
    else:
        scope = req_scope if req_scope in ("own", "all", "local") else get_search_api_scope()
    if scope == "local":
        scope = "own"

    return {
        "keyword": keyword,
        "limit": limit,
        "target_clouds": target_clouds,
        "scope": scope,
    }


@api_v1_bp.route("/search", methods=["GET"])
def api_search():
    """
    步骤 1: 聚合资源查询接口
    - scope=own: 仅查询站长私有收益库资源 (响应极快、0开销、专属收益)
    - scope=all: 全网并发聚合查询 (私有库 + 爬虫 + TG)
    """
    start_time = time.time()
    if not is_public_search_api_enabled():
        record_log(
            log_type="search",
            action="search.api.v1",
            query_text=request.args.get("keyword", ""),
            status_code=403,
            error_message="公开聚合查询接口已被关闭",
        )
        return jsonify({"success": False, "message": "公开聚合查询接口已被关闭"}), 403

    opts = _resolve_search_api_options(request)
    keyword = (opts["keyword"] or "").strip()
    limit = opts["limit"]
    target_clouds = opts["target_clouds"]
    scope = opts["scope"]

    if not keyword:
        record_log(
            log_type="search",
            action="search.api.v1",
            query_text="",
            status_code=400,
            error_message="缺少必填参数: keyword",
        )
        return jsonify({"success": False, "message": "缺少必填参数: keyword"}), 400

    sec_cfg = get_security_config()
    min_len = sec_cfg.get("min_keyword_length", 2)
    if len(keyword) < min_len:
        return jsonify({"success": False, "message": f"搜索关键词过短，请至少输入 {min_len} 个字符"}), 400

    allowed, err_msg, status_code = check_request_security()
    if not allowed:
        return jsonify({"success": False, "message": err_msg}), status_code

    client_ip = get_current_client_ip()

    invalid_clouds = [c for c in target_clouds if c not in FRONTEND_DISPLAY_NETDISK_OPTIONS]
    if invalid_clouds:
        invalid_str = ", ".join(invalid_clouds)
        record_log(
            log_type="search",
            action="search.api.v1",
            query_text=f"{keyword} [cloud={invalid_str}]",
            status_code=400,
            error_message=f"不支持的网盘类型: {invalid_str}",
        )
        return jsonify({
            "success": False,
            "message": f"不支持的网盘类型: {invalid_str}",
            "supported_cloud_names": list(FRONTEND_DISPLAY_NETDISK_OPTIONS),
        }), 400

    cloud_display = ",".join(sorted(target_clouds)) if target_clouds else "all"

    if scope == "own":
        raw_items = search_in_database(keyword)
        filtered_items = raw_items
        if target_clouds:
            filtered_items = [
                item for item in filtered_items
                if (getattr(item, "cloud_name", "") or item.get("cloud_name", "")) in target_clouds
            ]
        results = [
            item.to_dict() if hasattr(item, "to_dict") else item
            for item in filtered_items[:limit]
        ]
        duration_ms = int((time.time() - start_time) * 1000)
        record_log(
            log_type="search",
            action="search.api.v1.own",
            query_text=f"{keyword} [cloud={cloud_display}]",
            status_code=200,
            duration_ms=duration_ms,
            result_count=len(results),
        )
        return jsonify({
            "success": True,
            "scope": "own",
            "total": len(results),
            "results": results,
        })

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
        return jsonify({"success": False, "message": message}), 500

    return jsonify({
        "success": True,
        "scope": "all",
        "total": len(results),
        "results": results,
    })


@api_v1_bp.route("/search/stream", methods=["GET"])
def api_search_stream():
    """
    步骤 1 (流式): SSE 实时流式返回搜索结果 (遵循后台默认控制与防护锁)
    """
    if not is_public_search_api_enabled():
        return jsonify({"success": False, "message": "公开聚合查询接口已被关闭"}), 403

    opts = _resolve_search_api_options(request)
    keyword = (opts["keyword"] or "").strip()
    limit = opts["limit"]
    target_clouds = opts["target_clouds"]
    scope = opts["scope"]

    if not keyword:
        return jsonify({"success": False, "message": "缺少必填参数: keyword"}), 400

    sec_cfg = get_security_config()
    min_len = sec_cfg.get("min_keyword_length", 2)
    if len(keyword) < min_len:
        return jsonify({"success": False, "message": f"搜索关键词过短，请至少输入 {min_len} 个字符"}), 400

    allowed, err_msg, status_code = check_request_security()
    if not allowed:
        return jsonify({"success": False, "message": err_msg}), status_code

    client_ip = get_current_client_ip()

    def generate_events():
        with IPConcurrencyGuard(client_ip):
            for payload in generate_search_stream_events(
                keyword,
                action="search.api.v1",
                limit=limit,
                target_clouds=target_clouds,
                scope=scope,
            ):
                yield f"data: {payload}\n\n"

    return Response(stream_with_context(generate_events()), mimetype="text/event-stream")



@api_v1_bp.route("/transfer", methods=["POST"])
def api_transfer():
    """
    步骤 2: 替换/转存为系统专属资源接口。
    受后台公开 API 开关控制，支持通过 Header 'X-API-Key' 或 'Authorization: Bearer <key>' 校验转存权限。
    """
    start_time = time.time()
    if not is_public_search_api_enabled():
        record_log(
            log_type="api",
            action="api.v1.transfer",
            query_text="",
            status_code=403,
            error_message="公开 API 接口当前已关闭",
        )
        return jsonify({"success": False, "message": "公开 API 接口当前已关闭"}), 403

    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    title = data.get("title", "未命名资源")
    netdisk_name = (data.get("netdisk_name") or "").strip()

    # API Key 校验
    expected_api_key = get_transfer_api_key()
    if expected_api_key:
        req_key = (
            request.headers.get("X-API-Key")
            or request.headers.get("X-Api-Key")
            or request.args.get("api_key")
            or data.get("api_key")
        )
        if not req_key and request.headers.get("Authorization"):
            auth = request.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                req_key = auth[7:].strip()
            else:
                req_key = auth.strip()

        if not req_key or req_key != expected_api_key:
            record_log(
                log_type="api",
                action="api.v1.transfer",
                query_text=url,
                status_code=401,
                error_message="API Key 校验失败",
            )
            return jsonify({
                "success": False,
                "message": "API Key 校验失败，缺乏转存调用的有效授权",
            }), 401

    if not url:
        record_log(
            log_type="api",
            action="api.v1.transfer",
            query_text="",
            status_code=400,
            error_message="缺少必填参数: url",
        )
        return jsonify({"success": False, "message": "缺少必填参数: url"}), 400

    # 前置免登录测活检查 (提前阻断失效、下架、空文件或密码缺失的链接)
    skip_check = bool(data.get("skip_check", False))
    password = data.get("password")
    if not skip_check:
        chk = check_link(url, password=password, disk_type=netdisk_name)
        if chk.get("state") == STATE_BAD:
            duration_ms = int((time.time() - start_time) * 1000)
            record_log(
                log_type="api",
                action=f"api.v1.transfer.{netdisk_name or 'auto'}.invalid",
                query_text=f"{url} [reason={chk.get('summary')}]",
                status_code=422,
                error_message=f"源链接已失效或为空: {chk.get('summary')}",
                duration_ms=duration_ms,
            )
            return jsonify({
                "success": False,
                "code": "LINK_INVALID",
                "message": f"源链接已失效、被下架或内容为空: {chk.get('summary')}",
                "data": chk,
            }), 422

        if chk.get("state") == STATE_LOCKED and not password:
            duration_ms = int((time.time() - start_time) * 1000)
            record_log(
                log_type="api",
                action=f"api.v1.transfer.{netdisk_name or 'auto'}.locked",
                query_text=url,
                status_code=422,
                error_message="源链接需要提取码",
                duration_ms=duration_ms,
            )
            return jsonify({
                "success": False,
                "code": "LINK_LOCKED",
                "message": "源链接需要提取码，请在请求体中提供 password 参数",
                "data": chk,
            }), 422

    try:
        resolved = resolve_view_url(title=title, original_url=url, netdisk_name=netdisk_name)
        duration_ms = int((time.time() - start_time) * 1000)
        record_log(
            log_type="api",
            action=f"api.v1.transfer.{netdisk_name or 'auto'}",
            query_text=f"{url} [title={title}]",
            status_code=200 if resolved.get("mode") != "error" else 500,
            error_message=resolved.get("message") if resolved.get("mode") == "error" else None,
            duration_ms=duration_ms,
            result_count=1,
        )
        return jsonify({
            "success": True,
            "message": "资源转换与链接生成成功",
            "data": resolved,
        })
    except Exception as exc:
        duration_ms = int((time.time() - start_time) * 1000)
        record_log(
            log_type="api",
            action=f"api.v1.transfer.{netdisk_name or 'auto'}",
            query_text=url,
            status_code=500,
            error_message=str(exc),
            duration_ms=duration_ms,
        )
        logger.error(f"API v1 转存异常: {exc}", exc_info=True)
        return jsonify({"success": False, "message": f"转存处理失败: {str(exc)}"}), 500


@api_v1_bp.route("/link/check", methods=["POST"])
def api_link_check():
    """
    网盘链接有效性检测接口 (支持单条及批量检测，受开放 API 开关、API Key、限流与批量上限保护)
    """
    start_time = time.time()
    if not is_public_search_api_enabled():
        record_log(
            log_type="api",
            action="api.v1.link_check",
            query_text="",
            status_code=403,
            error_message="公开 API 接口当前已关闭",
        )
        return jsonify({"success": False, "message": "公开 API 接口当前已关闭"}), 403

    data = request.get_json(silent=True) or {}

    auth_ok, auth_err, auth_status = verify_api_key_if_configured(data)
    if not auth_ok:
        record_log(
            log_type="api",
            action="api.v1.link_check",
            query_text="",
            status_code=auth_status,
            error_message=auth_err,
        )
        return jsonify({"success": False, "message": auth_err}), auth_status

    # 1. 批量检测模式
    items = data.get("items")
    if items and isinstance(items, list):
        allowed, err_msg, status_code = check_link_check_security(batch_size=len(items))
        if not allowed:
            record_log(
                log_type="api",
                action="api.v1.link_check.batch",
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
            action="api.v1.link_check.batch",
            query_text=f"批量检测 {len(items)} 条链接",
            status_code=200,
            duration_ms=duration_ms,
            result_count=len(results),
        )
        return jsonify({"success": True, "mode": "batch", "total": len(results), "results": results})

    # 2. 单条检测模式
    url = data.get("url") or request.args.get("url", "").strip()
    if not url:
        record_log(
            log_type="api",
            action="api.v1.link_check.single",
            query_text="",
            status_code=400,
            error_message="缺少待检测链接",
        )
        return jsonify({"success": False, "message": "请提供待检测的网盘链接 (url 或 items 列表)"}), 400

    allowed, err_msg, status_code = check_link_check_security(batch_size=1)
    if not allowed:
        record_log(
            log_type="api",
            action="api.v1.link_check.single",
            query_text=url,
            status_code=status_code,
            error_message=err_msg,
        )
        return jsonify({"success": False, "message": err_msg}), status_code

    password = data.get("password")
    disk_type = data.get("disk_type")
    force_refresh = bool(data.get("refresh", False))

    client_ip = get_current_client_ip()
    with LinkCheckConcurrencyGuard(client_ip):
        res = check_link(url, password=password, disk_type=disk_type, force_refresh=force_refresh)
    duration_ms = int((time.time() - start_time) * 1000)
    record_log(
        log_type="api",
        action="api.v1.link_check.single",
        query_text=url,
        status_code=200,
        duration_ms=duration_ms,
        result_count=1,
    )
    return jsonify({"success": True, "mode": "single", "data": res})


@api_v1_bp.route("/resources", methods=["GET"])
def api_list_resources():
    """
    查看库内已保存的转存资源列表接口
    """
    if not is_public_search_api_enabled():
        return jsonify({"success": False, "message": "公开 API 接口当前已关闭"}), 403

    auth_ok, auth_err, auth_status = verify_api_key_if_configured()
    if not auth_ok:
        return jsonify({"success": False, "message": auth_err}), auth_status

    allowed, err_msg, status_code = check_request_security()
    if not allowed:
        return jsonify({"success": False, "message": err_msg}), status_code

    page = request.args.get("page", 1, type=int)
    page_size = request.args.get("page_size", 10, type=int)
    search = request.args.get("search", "", type=str)

    success, message, data = list_resources(page=page, page_size=page_size, search=search)
    if not success:
        return jsonify({"success": False, "message": message}), 500
    return jsonify({"success": True, "data": data})


@api_v1_bp.route("/docs", methods=["GET"])
def api_docs():
    """
    开发者 API 接入指南说明接口 (支持网页 HTML 渲染与 JSON 规范返回)
    """
    docs_payload = {
        "title": "pan-relay 开发者 REST API 指南",
        "description": "提供两步走 (1. 查询资源 -> 2. 转存替换) 及网盘连接检测服务",
        "workflow": [
            "步骤 1 (强烈推荐): 调用 GET /api/v1/search/stream?keyword=... 实时流式打字机推送搜索资源 (0等待避免卡顿)。传统同步可调用 GET /api/v1/search。",
            "步骤 2: 当用户选中资源时，调用 POST /api/v1/transfer 将链接转换为本系统转存链接 (支持 Header X-API-Key)。",
            "步骤 3: 前端/小程序直接向用户展示步骤 2 生成的转存链接。",
        ],
        "endpoints": [
            {
                "path": "/api/v1/status",
                "method": "GET",
                "summary": "获取服务运行状态与 API 模式配置",
            },
            {
                "path": "/api/v1/search",
                "method": "GET",
                "summary": "步骤 1 (同步): 搜索资源 (全网聚合时可能卡顿等待全量完成，推荐改用 /search/stream)",
                "parameters": {
                    "keyword": "关键词 (必填)",
                    "scope": "搜索范围 (own: 仅站长收益库; all: 全网聚合，默认按后台配置)",
                    "cloud_name": "指定网盘筛选，支持全称或常见简称/别名（如 百度、阿里、夸克、quark、115、123、uc 等），支持单个或逗号分隔多个 (可选)",
                    "cloud_names": "多网盘筛选别名 (可选)",
                    "limit": "条数限制 (默认 100)",
                },
            },
            {
                "path": "/api/v1/search/stream",
                "method": "GET",
                "summary": "步骤 1 (SSE / 强烈推荐⭐): 实时流式打字机搜索 (前端 UI 交互首选)",
                "parameters": {"keyword": "关键词 (必填)"},
            },
            {
                "path": "/api/v1/transfer",
                "method": "POST",
                "summary": "步骤 2: 将资源转存并替换为专属网盘链接 (内置前置免登录测活防护)",
                "headers": {"X-API-Key": "后台配置的转存 Key (推荐)", "Authorization": "Bearer <API_KEY>"},
                "body": {
                    "url": "待中转的原始分享链接 (必填)",
                    "title": "资源标题 (默认：未命名资源)",
                    "netdisk_name": "指定网盘类型 (可选，留空智能推断)",
                    "password": "原始分享链接提取码 (可选)",
                    "skip_check": "是否跳过前置免登录测活检查 (默认 false，异常时返回 HTTP 422 拦截)",
                    "api_key": "鉴权密钥 (可选 fallback)",
                },
            },
            {
                "path": "/api/v1/link/check",
                "method": "POST",
                "summary": "网盘分享链接免登录测活检测 (支持12大网盘，单条或批量；受公开 API 开关、API Key、限流与单次 20 条上限保护)",
                "headers": {"X-API-Key": "若后台配置了 API Key 则必填", "Authorization": "Bearer <API_KEY>"},
                "body": {
                    "url": "单条检测链接 (单条必填)",
                    "password": "提取码 (可选)",
                    "disk_type": "网盘类型 (可选，留空智能推断)",
                    "refresh": "是否强制刷新跳过缓存 (默认 false)",
                    "items": "批量检测对象列表 (批量必填，单次最多 20 条，如 [{'url':'...', 'password':''}])",
                },
            },
            {
                "path": "/api/v1/resources",
                "method": "GET",
                "summary": "获取已保存转存资源库列表 (受公开 API 开关、API Key 与频控保护)",
                "headers": {"X-API-Key": "若后台配置了 API Key 则必填", "Authorization": "Bearer <API_KEY>"},
                "parameters": {"page": "页码 (默认 1)", "page_size": "每页条数 (默认 10)", "search": "标题或链接关键字筛选 (可选)"},
            },
        ],
    }

    accept = request.headers.get("Accept", "")
    wants_json = (
        request.args.get("format") == "json"
        or "application/json" in accept
        or request.is_json
    )

    if wants_json and "text/html" not in accept:
        return jsonify(docs_payload)

    return render_template("api_docs.html")


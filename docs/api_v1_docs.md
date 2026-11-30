# pan-relay 开发者 REST API 接入指南 (v1)

本文档面向第三方应用（如微信小程序、APP、自定义 Web 客户端、Telegram 机器人等）开发者，提供基于 `pan-relay` 中转系统的标准化 API 接入规范。

---

## 核心设计理念：两步走接入架构 (Two-Step Relay Architecture)

```mermaid
sequenceDiagram
    autonumber
    actor User as 用户 (小程序/APP)
    participant Client as 第三方客户端/服务端
    participant Relay as pan-relay 后端 API
    participant Netdisk as 云盘 API (夸克/百度/阿里/UC/迅雷/光鸭/悟空/移动等)

    Note over User, Relay: 步骤 1: 搜索获取资源
    User->>Client: 搜关键词 (如 "黑神话")
    Client->>Relay: GET /api/v1/search?keyword=黑神话
    Relay-->>Client: 返回资源列表 (包含库内已保存资源与全网搜索资源)
    Client-->>User: 展示资源选择列表

    Note over User, Netdisk: 步骤 2: 触发转存与替换
    User->>Client: 点击某个资源 "获取/转存/播放"
    Client->>Relay: POST /api/v1/transfer (传入选中的原始 url 及 title)
    Relay->>Netdisk: 校验/转存文件至专属网盘
    Netdisk-->>Relay: 返回生成的专属网盘分享链接
    Relay-->>Client: 返回专属转存链接及生效状态
    Client-->>User: 唤起网盘 App 或展示专属下载/查看链接
```

---

## 全局服务通道与 UI 控制

系统支持在管理后台中独立控制服务通道与 UI 开关：**前台搜索开关**位于「前台 Web 配置 → 前台 Web 搜索界面」，**默认搜索作用域**与**默认单次结果上限**位于「开放 API 配置 → 默认搜索策略」，**转存 API 鉴权密钥**位于「开放 API 配置 → 转存接口鉴权密钥」。

| 配置项 | 可选值 | 防护锁机制 | 说明 |
| :--- | :--- | :--- | :--- |
| **前台搜索开关** | 开启 / 关闭 | - | 控制是否开放前台 Web 搜索界面 (关闭时访问根路径 `GET /` 自动重定向至后台管理登录页面 `/login`) |
| **默认搜索作用域** | `own`, `all` | 支持锁定 | 未传参 `scope` 时的搜索范围 (`own`: 仅站长收益库 / `all`: 全网并发)。锁定后外部无法强行穿透 |
| **默认单次结果上限** | 数字 (如 `50`) | 支持锁定 | 未传参 `limit` 时的单次最大条数。锁定后外部请求即便传入更大的 `limit` 也无法穿透该上限 |
| **转存 API 鉴权密钥** | 字符串 / 留空 | - | 保护敏感转存写接口 `POST /api/v1/transfer` (留空表示公开允许转存，设置后需携带 `X-API-Key` 或 Bearer Token) |

> 🔒 **防护锁 (Lock) 说明**：各项策略右侧的“防护锁”勾选锁定后，外部 API 请求即便显式传入对应参数（如 `?limit=1000`），系统亦会强制按管理员预设执行，有效防止恶意刷量与带宽滥用。

---

## 标准 API 节点列表 (`/api/v1`)

### 1. 服务健康状态与 API 概览

- **接口地址**: `GET /api/v1/status`
- **说明**: 检查后端服务是否可用，并获取当前开启的服务模式及可用端点。

**响应示例**:
```json
{
  "success": true,
  "service": "pan-relay",
  "version": "1.0.0",
  "status": "healthy",
  "api_mode": {
    "api_only": false,
    "enable_frontend": true,
    "search_scope": "all",
    "transfer_api_key_configured": false,
    "public_api_enabled": true
  },
  "endpoints": {
    "status": "/api/v1/status",
    "search": "/api/v1/search",
    "search_stream": "/api/v1/search/stream",
    "transfer": "/api/v1/transfer",
    "link_check": "/api/v1/link/check",
    "resources": "/api/v1/resources",
    "docs": "/api/v1/docs"
  }
}
```

---

### 2. 步骤 1 (传统同步): 聚合资源查询接口

- **接口地址**: `GET /api/v1/search`
- **说明**: 采用同步一次性 JSON 响应。在全网聚合查询（`scope=all`）下，服务端需等待所有上游爬虫响应完毕后统一返回（可能存在数秒阻塞等待）。如开发 Web 前端/小程序，**强烈推荐改用下方 3. SSE 流式接口**。
- **请求参数**:
  - `keyword` (string, **必填**): 搜索关键词，例如 `黑神话`
  - `cloud_name` / `cloud_names` (string, **可选**): 指定筛选网盘类型，支持全称或常见简称/别名（如 `百度`、`夸克`、`115`、`123` 等），支持单个网盘、逗号分隔多个网盘
  - `limit` (int, **可选**): 限制最大返回结果条数，默认 `100`
  - `scope` (string, **可选**): 查询作用域 (`own` 仅自有库, `all` 全网聚合，默认按后台配置)

**响应示例**:
```json
{
  "success": true,
  "scope": "all",
  "total": 2,
  "results": [
    {
      "source": "plugin",
      "title": "黑神话：悟空 v1.0.8 官方中文版",
      "name": "黑神话：悟空 v1.0.8 官方中文版",
      "share_link": "https://pan.quark.cn/s/raw_public_link_123",
      "url": "https://pan.quark.cn/s/raw_public_link_123",
      "cloud_name": "夸克网盘",
      "drive_type": "quark",
      "source_type": "plugin",
      "source_display": "插件",
      "source_id": "demo_plugin",
      "source_name": "示例插件",
      "password": "ABCD",
      "datetime": "2026-10-17 12:30:00",
      "description": "资源简介",
      "cover_url": "https://example.com/cover.jpg",
      "image": "https://example.com/cover.jpg",
      "cover": "https://example.com/cover.jpg",
      "metadata": {"category": "电影", "rating": 8.5}
    },
    {
      "title": "黑神话：悟空 高清原画合集",
      "share_link": "https://pan.quark.cn/s/already_relayed_link_888",
      "cloud_name": "夸克网盘",
      "password": "",
      "source": "hot"
    }
  ]
}
```

**资源对象字段说明**：`source` 是兼容旧版本的原始来源标记；`source_type` 是稳定的来源分类（`api`、`telegram`、`plugin`、`internal` 等），`source_id` 与 `source_name` 标识具体 API、TG 频道或插件，`source_display` 是适合直接展示的来源分类名称。`title`/`name`、`share_link`/`url` 是兼容别名；`drive_type` 表示网盘类型。`password`、`datetime`、`description`、`cover_url` 在有值时返回，图片同时提供 `image`、`cover` 兼容别名。`metadata` 在有安全的扩展字段时返回；字段会按来源而异，敏感凭据不会放入其中。可选资源字段缺失时不会出现在 JSON 中。

---

### 3. 步骤 1 (流式·强烈推荐⭐): SSE 实时流式搜索接口

- **接口地址**: `GET /api/v1/search/stream`
- **推荐等级**: **强烈推荐 (前端 UI / 小程序交互首选)**
- **优势**: 使用 Server-Sent Events 协议，0 等待秒级推流首屏结果，渐进式展现聚合搜索过程，大幅提升用户感知响应体验（避免同步接口卡顿）。
- **请求参数**:
  - 请求参数与 `GET /api/v1/search` 完全一致（包含 `keyword` 必填，以及可选的 `cloud_name` / `cloud_names`、`limit`、`scope`）
- **说明**: 返回 `text/event-stream` 格式的 Server-Sent Events，支持前端/小程序实现打字机式流式加载。
- **事件结构**:
  ```text
  data: {"type": "start", "keyword": "黑神话"}

  data: {"type": "item", "data": {"title": "黑神话：悟空", "share_link": "...", "cloud_name": "夸克网盘", "source_type": "api", "source_id": "api_1", "source_name": "示例 API", "datetime": "2026-10-17", "description": "资源简介", "cover_url": "https://example.com/cover.jpg", "metadata": {"category": "电影"}}}

  data: {"type": "done", "total": 12}
  ```

---

### 4. 步骤 2: 资源转存与替换接口 (内置测活防护)

- **接口地址**: `POST /api/v1/transfer`
- **请求 Content-Type**: `application/json`
- **请求头鉴权**:
  - `X-API-Key`: `<YOUR_API_KEY>` (推荐)
  - `Authorization: Bearer <YOUR_API_KEY>`
- **请求参数**:
  - `url` (string, **必填**): 步骤 1 获取到的原始网盘链接 (`share_link`)
  - `title` (string, **可选**): 资源标题，默认 `未命名资源`
  - `netdisk_name` (string, **可选**): 网盘类型，如 `夸克网盘`（留空则智能推断）
  - `password` (string, **可选**): 原始链接提取码 (若有)
  - `skip_check` (bool, **可选**): 是否跳过前置免登录测活检查，默认 `false`。保持 false 时，系统自动核验链接有效性与非空状态，异常时返回 HTTP 422 拦截拒绝转存
  - `api_key` (string, **可选**): 鉴权密钥 (当无法自定义 Header 时的 fallback)

**请求示例**:
```json
{
  "url": "https://pan.quark.cn/s/raw_public_link_123",
  "title": "黑神话：悟空 v1.0.8 官方中文版",
  "netdisk_name": "夸克网盘"
}
```

**成功响应示例**:
```json
{
  "success": true,
  "message": "资源转换与链接生成成功",
  "data": {
    "url": "https://pan.quark.cn/s/my_relay_link_999",
    "mode": "temp_share",
    "netdisk_name": "夸克网盘"
  }
}
```

**失败响应示例 (HTTP 422 拦截失效或空链接)**:
```json
{
  "success": false,
  "code": "LINK_INVALID",
  "message": "源链接已失效、被下架或内容为空: 分享链接无效：文件列表为空",
  "data": {
    "url": "https://pan.quark.cn/s/raw_public_link_123",
    "state": "bad",
    "summary": "分享链接无效：文件列表为空",
    "disk_type": "夸克网盘"
  }
}
```

**失败响应示例 (HTTP 422 缺少提取码)**:
```json
{
  "success": false,
  "code": "LINK_LOCKED",
  "message": "源链接需要提取码，请在请求体中提供 password 参数",
  "data": {
    "url": "https://pan.quark.cn/s/locked_link",
    "state": "locked",
    "summary": "需要提取码",
    "disk_type": "夸克网盘"
  }
}
```

---

### 5. 网盘链接免登录测活接口

- **接口地址**: `POST /api/v1/link/check`
- **说明**: 原生免登录探测 12 大网盘（夸克、百度、阿里、UC、迅雷、123盘、天翼、115、移动云盘、联通云盘、悟空网盘、光鸭云盘），实时返回有效性、提取码要求及文件数量。
- **访问限制与安全规则**:
  - 受后台“公开 API 开关”控制，关闭后返回 `403`。
  - 若后台配置了 API Key（`transfer_api_key`），需在请求头携带 `X-API-Key` 或 `Authorization: Bearer <API_KEY>`（否则返回 `401`）。
  - 批量模式单次最多 **20 条**（超限返回 `400`）；单 IP 限并发 2、每分钟最多 20 次请求 / 80 条链接（超限返回 `429`），受 IP 黑名单限制。

**单条测活请求**:
```json
{
  "url": "https://pan.quark.cn/s/raw_public_link_123",
  "password": "ABCD",
  "disk_type": "夸克网盘",
  "refresh": false
}
```

**单条测活响应**:
```json
{
  "success": true,
  "mode": "single",
  "data": {
    "url": "https://pan.quark.cn/s/raw_public_link_123",
    "state": "ok",
    "summary": "链接有效",
    "file_count": 5,
    "disk_type": "夸克网盘",
    "requires_pwd": false
  }
}
```

**批量测活请求**:
```json
{
  "items": [
    {"url": "https://pan.quark.cn/s/xxx1", "password": ""},
    {"url": "https://pan.quark.cn/s/xxx2", "password": "1234"}
  ]
}
```

**批量测活响应**:
```json
{
  "success": true,
  "mode": "batch",
  "total": 2,
  "results": [
    {
      "url": "https://pan.quark.cn/s/xxx1",
      "state": "ok",
      "summary": "链接有效",
      "file_count": 3,
      "disk_type": "夸克网盘"
    },
    {
      "url": "https://pan.quark.cn/s/xxx2",
      "state": "locked",
      "summary": "需要提取码",
      "file_count": 0,
      "disk_type": "夸克网盘"
    }
  ]
}
```

---

### 6. 查询本地收益资源库

- **接口地址**: `GET /api/v1/resources`
- **访问限制**: 受后台“公开 API 开关”控制；若配置了 API Key，需携带 `X-API-Key` 或 `Authorization: Bearer <API_KEY>`；受单 IP 频控与黑名单保护。
- **请求参数**:
  - `page` (int, 默认 1): 当前页码
  - `page_size` (int, 默认 10): 每页数量
  - `search` (string, 可选): 标题或链接关键字筛选

**响应示例**:
```json
{
  "success": true,
  "data": {
    "items": [
      {
        "id": 1,
        "title": "黑神话：悟空 高清原画",
        "cloud_name": "夸克网盘",
        "share_link": "https://pan.quark.cn/s/my_relay_link_123",
        "password": "",
        "created_at": "2026-09-23 00:00:00"
      }
    ],
    "page": 1,
    "page_size": 10,
    "total": 1
  }
}
```

---

### 7. 开发者 API 规范与文档接口

- **接口地址**: `GET /api/v1/docs`
- **说明**: 浏览器访问直接展示交互式开发者文档 UI；当请求头携带 `Accept: application/json` 或传参 `?format=json` 时返回 JSON 格式的 OpenAPI 规范元数据。

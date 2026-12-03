import os
import secrets
from dotenv import load_dotenv

# 加载 .env 文件中的环境变量
load_dotenv()


def _get_bool_env(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _get_int_env(name, default, minimum=1):
    try:
        return max(int(os.getenv(name, default)), minimum)
    except (TypeError, ValueError):
        return default


# 获取项目根目录 (pan-relay/)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# SQLite 数据库配置
default_db_path = os.path.join(BASE_DIR, "data", "pan_relay.db")
SQLITE_DB_PATH = os.getenv("SQLITE_DB_PATH", os.path.abspath(default_db_path))

_INSECURE_SECRET_KEYS = {
    "",
    "pan-relay-secret-key-default",
    "your_secret_key_here",
}


def _load_or_create_secret_key() -> str:
    """加载或自动生成持久化的高熵 SECRET_KEY，避免使用可预测的默认值。"""
    env_key = (os.getenv("SECRET_KEY") or "").strip()
    if env_key and env_key not in _INSECURE_SECRET_KEYS:
        return env_key

    data_dir = os.path.dirname(os.path.abspath(SQLITE_DB_PATH)) or os.path.join(BASE_DIR, "data")
    key_file = os.path.join(data_dir, ".secret_key")
    try:
        if os.path.exists(key_file):
            with open(key_file, "r", encoding="utf-8") as f:
                stored = f.read().strip()
            if stored and stored not in _INSECURE_SECRET_KEYS:
                return stored
    except OSError:
        pass

    generated = secrets.token_hex(32)
    try:
        os.makedirs(data_dir, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        try:
            fd = os.open(key_file, flags, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(generated)
        except FileExistsError:
            with open(key_file, "r", encoding="utf-8") as f:
                stored = f.read().strip()
            if stored and stored not in _INSECURE_SECRET_KEYS:
                return stored
            with open(key_file, "w", encoding="utf-8") as f:
                f.write(generated)
            try:
                os.chmod(key_file, 0o600)
            except OSError:
                pass
    except OSError:
        pass
    return generated


# 设置 SECRET_KEY，用于会话管理与 JWT 签名
SECRET_KEY = _load_or_create_secret_key()

# 网盘信息
QUARK_PAN_COOKIE = os.getenv('QUARK_PAN_COOKIE')
BAIDU_PAN_COOKIE = os.getenv('BAIDU_PAN_COOKIE')
DEFAULT_SAVE_DIR = os.getenv('DEFAULT_SAVE_DIR')

# 管理员账号密码（默认: admin / admin123）
ADMIN_USERNAME = os.getenv('ADMIN_USERNAME') or 'admin'
ADMIN_PASSWORD = os.getenv('ADMIN_PASSWORD') or 'admin123'

# Telegram 搜索全局选项与配置
TG_SEARCH_ENABLED = _get_bool_env("TG_SEARCH_ENABLED", True)
TG_SEARCH_TIMEOUT = _get_int_env("TG_SEARCH_TIMEOUT", 10)
TG_SEARCH_MAX_WORKERS = _get_int_env("TG_SEARCH_MAX_WORKERS", 4)
TG_PROXY = os.getenv("TG_PROXY", "").strip()
API_SEARCH_TIMEOUT = _get_int_env("API_SEARCH_TIMEOUT", 10)
API_PROXY = os.getenv("API_PROXY", "").strip()
API_SEARCH_MAX_WORKERS = _get_int_env("API_SEARCH_MAX_WORKERS", 8)
PLUGIN_SEARCH_TIMEOUT = _get_int_env("PLUGIN_SEARCH_TIMEOUT", 10)
PLUGIN_SEARCH_MAX_WORKERS = _get_int_env("PLUGIN_SEARCH_MAX_WORKERS", 6)

# 网盘链接测活代理（前台测活、资源库巡检、开放 API 测活统一生效；留空直连）
LINK_CHECK_PROXY = os.getenv("LINK_CHECK_PROXY", "").strip()

# User-Agent 列表配置
user_agents = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:90.0) Gecko/20100101 Firefox/90.0',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36 Edg/91.0.864.59',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.1.1 Safari/605.1.15',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36 OPR/77.0.4054.203',
    'Mozilla/5.0 (Windows NT 10.0; WOW64; Trident/7.0; rv:11.0) like Gecko',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:90.0) Gecko/20100101 Firefox/90.0',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36 Edg/91.0.864.59',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36 OPR/77.0.4054.203',
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
    'Mozilla/5.0 (X11; Linux x86_64; rv:90.0) Gecko/20100101 Firefox/90.0',
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36 OPR/77.0.4054.203'
]

import logging
import os

from apscheduler.schedulers.background import BackgroundScheduler

from src.services.log_service import cleanup_old_logs
from src.services.resource_health_service import scheduled_resource_health_audit_job
from src.services.storage_cleanup_service import cleanup_all_storage
from src.services.system_config_service import get_storage_cleanup_config
from src.services.temp_share_service import cleanup_expired_temp_shares

logger = logging.getLogger(__name__)

_scheduler = None
DEFAULT_LOG_RETENTION_DAYS = 30


def _get_log_retention_days() -> int:
    raw = os.getenv("LOG_RETENTION_DAYS")
    if raw is None or not str(raw).strip():
        return DEFAULT_LOG_RETENTION_DAYS
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_LOG_RETENTION_DAYS


def _get_cleanup_trigger_kwargs(config: dict) -> tuple:
    unit = str(config.get("cleanup_interval_unit", "hours")).strip().lower()
    val = config.get("cleanup_interval_value")
    if val is None:
        val = config.get("auto_cleanup_interval_hours", 12)
        unit = "hours"

    if unit == "minutes":
        mins = max(15, int(val))
        return {"minutes": mins}, f"每 {mins} 分钟"
    elif unit == "days":
        days = max(1, int(val))
        return {"days": days}, f"每 {days} 天"
    else:
        hours = max(1, int(val))
        return {"hours": hours}, f"每 {hours} 小时"


def reload_storage_cleanup_job():
    """重新载入存储清理定时任务"""
    global _scheduler
    if not _scheduler:
        return
    try:
        config = get_storage_cleanup_config()
        trigger_kwargs, desc = _get_cleanup_trigger_kwargs(config)
        _scheduler.add_job(
            cleanup_all_storage,
            trigger="interval",
            **trigger_kwargs,
            id="cleanup_all_storage",
            max_instances=1,
            replace_existing=True,
        )
        logger.info(f"已更新存储定时清理任务: {desc}执行一次")
    except Exception as exc:
        logger.error(f"重载存储清理定时任务异常: {exc}")


def reload_account_keepalive_job():
    """重新载入网盘账号池自动保活与静默续期定时任务"""
    global _scheduler
    if not _scheduler:
        return
    try:
        from src.services.system_config_service import get_account_keepalive_config

        config = get_account_keepalive_config()
        if not config.get("enabled", True):
            if _scheduler.get_job("keepalive_cloud_accounts"):
                _scheduler.remove_job("keepalive_cloud_accounts")
                logger.info("已移除网盘账号池定时保活任务（已停用）")
            return

        hours = max(1, int(config.get("interval_hours", 24)))
        _scheduler.add_job(
            scheduled_account_keepalive_job,
            trigger="interval",
            hours=hours,
            id="keepalive_cloud_accounts",
            max_instances=1,
            replace_existing=True,
        )
        logger.info(f"已更新网盘账号池定时保活任务: 每 {hours} 小时执行一次")
    except Exception as exc:
        logger.error(f"重载网盘账号池定时保活任务异常: {exc}")


def start_scheduler():
    global _scheduler

    if _scheduler is not None:
        return _scheduler

    if os.environ.get("WERKZEUG_RUN_MAIN") == "false":
        return None

    scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    scheduler.add_job(
        cleanup_expired_temp_shares,
        trigger="interval",
        minutes=30,
        id="cleanup_expired_temp_shares",
        max_instances=1,
        replace_existing=True,
    )

    config = get_storage_cleanup_config()
    trigger_kwargs, desc = _get_cleanup_trigger_kwargs(config)
    scheduler.add_job(
        cleanup_all_storage,
        trigger="interval",
        **trigger_kwargs,
        id="cleanup_all_storage",
        max_instances=1,
        replace_existing=True,
    )

    # 每日自动执行一次入库资源全盘巡检与测活更新
    scheduler.add_job(
        scheduled_resource_health_audit_job,
        trigger="interval",
        hours=24,
        id="audit_resources_health",
        max_instances=1,
        replace_existing=True,
    )

    # 动态载入多网盘账号池凭证保活与续期任务
    from src.services.system_config_service import get_account_keepalive_config

    keepalive_cfg = get_account_keepalive_config()
    keepalive_desc = "已停用"
    if keepalive_cfg.get("enabled", True):
        k_hours = max(1, int(keepalive_cfg.get("interval_hours", 24)))
        scheduler.add_job(
            scheduled_account_keepalive_job,
            trigger="interval",
            hours=k_hours,
            id="keepalive_cloud_accounts",
            max_instances=1,
            replace_existing=True,
        )
        keepalive_desc = f"每{k_hours}小时"
    else:
        logger.info("网盘多账号池定时保活未开启，跳过注册")

    # 每日自动清理超过保留天数的数据库系统日志（默认 30 天，设 LOG_RETENTION_DAYS=0 可停用）
    log_retention_days = _get_log_retention_days()
    log_cleanup_desc = "已停用"
    if log_retention_days > 0:
        scheduler.add_job(
            scheduled_system_logs_cleanup_job,
            trigger="interval",
            hours=24,
            id="cleanup_old_system_logs",
            max_instances=1,
            replace_existing=True,
        )
        log_cleanup_desc = f"每24小时清理{log_retention_days}天前日志"
    else:
        logger.info("系统日志自动清理已停用（LOG_RETENTION_DAYS=0），跳过注册")

    scheduler.start()
    logger.info(
        f"定时任务已启动: 每30分钟清理过期动态分享, {desc}清理存储, 每24小时资源健康巡检, "
        f"账号池保活({keepalive_desc}), 系统日志清理({log_cleanup_desc})"
    )
    _scheduler = scheduler
    return _scheduler


def scheduled_system_logs_cleanup_job():
    """每日自动清理超过保留天数的 system_logs 历史记录"""
    days = _get_log_retention_days()
    if days <= 0:
        return
    try:
        success, message, deleted_count = cleanup_old_logs(days=days)
        if success:
            logger.info(f"系统日志定时清理完成: 保留近 {days} 天，共删除 {deleted_count} 条记录")
        else:
            logger.warning(f"系统日志定时清理失败: {message}")
    except Exception as exc:
        logger.error(f"系统日志定时清理异常: {exc}")


def scheduled_account_keepalive_job():
    """每日对多账号池中依赖 Token 自动轮转的账号执行保活与自检"""
    try:
        from src.services.account_pool_manager import AccountPoolManager
        res = AccountPoolManager.get_instance().keepalive_all_accounts()
        logger.info(f"多网盘账号定时保活完成: {res}")
    except Exception as exc:
        logger.error(f"多网盘账号定时保活异常: {exc}")


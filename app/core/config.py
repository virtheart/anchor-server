from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"

    app_name: str = "Anchor API"
    app_version: str = "0.1.0"
    api_prefix: str = "/api"
    public_base_url: str = "https://hostbox.virtheart.com"
    app_secret_key: SecretStr = Field(min_length=32)

    admin_session_cookie_name: str = "anchor_admin_session"
    admin_csrf_cookie_name: str = "anchor_admin_csrf"
    admin_session_idle_minutes: int = 480
    admin_session_absolute_days: int = 7
    admin_login_ip_limit: int = 10
    admin_login_email_limit: int = 5
    admin_login_window_seconds: int = 900

    app_access_token_minutes: int = 30
    app_refresh_token_days: int = 60
    app_login_ip_limit: int = 30
    app_login_account_limit: int = 5
    app_login_window_seconds: int = 900
    app_otp_ttl_seconds: int = 300
    app_otp_cooldown_seconds: int = 60
    app_otp_max_attempts: int = 5
    app_otp_send_ip_hourly: int = 20

    ops_backup_dir: str = "../anchor-deploy/backups"
    ops_backup_script: str = "../anchor-deploy/ops/backup.sh"
    backup_worker_enabled: bool = True
    alert_poll_seconds: int = 120

    rate_limit_enabled: bool = True
    rate_limit_per_minute: int = 300

    reminder_worker_enabled: bool = True
    reminder_poll_seconds: int = 20
    reminder_grace_seconds: int = 900

    membership_expiry_worker_enabled: bool = True

    search_enabled: bool = True
    search_index_prefix: str = "anchor"
    search_timeout_seconds: float = 2.0

    # 兼容首次启动时从环境变量导入 AI 助手配置；日常由管理后台维护。
    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-flash"
    deepseek_timeout_seconds: float = 30.0
    assistant_daily_limit: int = 60
    assistant_pro_daily_limit: int = 200

    # Top 3 的 AI 注解（理由 / 体检提示）总开关。关闭后不调用模型、不写注解，
    # 行为与没有这层功能时完全一致；App 侧还有独立的本地展示开关。
    top3_annotations_enabled: bool = True

    database_url: str
    redis_url: str
    meili_url: str
    meili_master_key: str
    rabbitmq_url: str

    # 兼容首次启动时从环境变量导入对象存储配置；日常由管理后台维护。
    s3_endpoint: str = ""
    s3_bucket: str = ""
    s3_region: str = "us-east-1"
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_force_path_style: bool = True
    s3_key_prefix: str = "anchor"
    s3_signed_url_ttl_seconds: int = 3600

    cors_origins: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:7101",
            "http://127.0.0.1:7101",
            "https://hostbox.virtheart.com",
        ]
    )
    trusted_hosts: list[str] = Field(
        default_factory=lambda: [
            "hostbox.virtheart.com",
            "localhost",
            "127.0.0.1",
            "testserver",
        ]
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()

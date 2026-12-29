from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    DATABASE_URL: str
    SECRET_KEY: str
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"

    # SMTP & Email Outreach (Gmail App Password or custom SMTP)
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USE_SSL: bool = False
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_NAME: str = "Acquarius Hire Gate"
    SMTP_FROM_EMAIL: str = ""
    APP_BASE_URL: str = "http://127.0.0.1:8000"
    EMAIL_AUTO_SEND: bool = False

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
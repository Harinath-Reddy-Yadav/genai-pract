from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import SecretStr

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    GEMINI_API_KEY: SecretStr
    GROQ_API_KEY: SecretStr
    HF_TOKEN: SecretStr
    OPENAI_API_KEY: SecretStr


settings = Settings()
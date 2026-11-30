"""Application settings, read from environment variables / a .env file."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:  # python-dotenv is optional
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:  # pragma: no cover
    pass


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    db_host: str = os.getenv("DB_HOST", "127.0.0.1")
    db_port: int = _int("DB_PORT", 3306)
    db_name: str = os.getenv("DB_NAME", "farm_market")
    # application account (read/write through parameterized queries)
    db_user: str = os.getenv("DB_USER", "root")
    db_password: str = os.getenv("DB_PASSWORD", "")
    # used by setup_db.py only
    db_admin_user: str = os.getenv("DB_ADMIN_USER", os.getenv("DB_USER", "root"))
    db_admin_password: str = os.getenv("DB_ADMIN_PASSWORD", os.getenv("DB_PASSWORD", ""))
    # read-only account for the LangChain assistant (see sql/farm_market.sql)
    assistant_db_user: str = os.getenv("ASSISTANT_DB_USER", "farm_assistant")
    assistant_db_password: str = os.getenv("ASSISTANT_DB_PASSWORD", "Assistant#ReadOnly1")
    # LLM for the LangChain assistant. Default = Google Gemini, as in the LangChain lab
    # (GEMINI_API_KEY and GEMINI_MODEL in .env). LLM_MODEL="provider:model" overrides it.
    llm_model: str = os.getenv("LLM_MODEL") or ("gemini:" + os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"))
    secret_key: str = os.getenv("FLASK_SECRET_KEY", "dev-only-change-me")
    max_image_bytes: int = _int("MAX_IMAGE_BYTES", 5 * 1024 * 1024)
    image_dir: str = os.getenv("IMAGE_DIR", str(Path(__file__).resolve().parent.parent / "images"))


settings = Settings()

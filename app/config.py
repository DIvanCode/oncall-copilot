"""Настройки сервиса из переменных окружения. Имена переменных совпадают с именами полей."""
from __future__ import annotations

from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

SourceMode = Literal["replay", "live", "off"]

# Единственные алерты, которые анализируются в MVP (FR-01).
SUPPORTED_SERVICES = ("payment",)
SUPPORTED_ALERTNAMES = ("HighHttp5xx", "DeployFailed")

# Допустимые классы причин (R-02). Модели класс передаётся кодом без национальных символов:
# так ответ не «плывёт» по языку. Код однозначно превращается в класс карточки.
CLASS_CODES: dict[str, str] = {
    "pipeline": "pipeline",
    "dependency": "зависимость",
    "resources": "ресурсы",
    "config": "конфиг",
}
HYPOTHESIS_CLASSES = tuple(CLASS_CODES.values())

# Итоги анализа (раздел 8 analysis.md).
STATUS_RECEIVED = "RECEIVED"
STATUS_COLLECTING = "COLLECTING"
STATUS_GENERATING = "GENERATING"
STATUS_READY = "READY"
STATUS_INSUFFICIENT = "INSUFFICIENT"
STATUS_ERROR = "ERROR"
TERMINAL_STATUSES = (STATUS_READY, STATUS_INSUFFICIENT, STATUS_ERROR)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+psycopg://oncall:oncall@127.0.0.1:5433/oncall"

    # Режим каждого источника выбирается отдельно: replay — локальный пример из dev/,
    # live — настоящий HTTP-клиент, off — источник отключён.
    prometheus_mode: SourceMode = "replay"
    prometheus_url: str = "http://127.0.0.1:9090"
    prometheus_job: str = "payment"
    gitlab_mode: SourceMode = "replay"
    gitlab_url: str = ""
    gitlab_project: str = "payment"
    gitlab_token: SecretStr = SecretStr("")
    loki_mode: SourceMode = "off"
    replay_file: str = "dev/d01.json"

    source_timeout_s: float = 5.0

    ollama_url: str = "http://127.0.0.1:11434"
    # Основная модель выбрана по замерам на отладочных примерах (см. docs/progress.md);
    # qwen2.5:7b-instruct остаётся резервной — меняется только эта переменная.
    ollama_model: str = "qwen2.5:3b-instruct"
    model_timeout_s: float = 30.0
    model_temperature: float = 0.0
    model_num_predict: int = 400
    # Контекст модели: запрос занимает около полутора тысяч токенов, большего контекста не нужно.
    # Меньший контекст — меньше видеопамяти под KV-кэш.
    model_num_ctx: int = 4096
    model_seed: int = 42
    model_warmup: bool = True
    # Загрузка модели с холодного диска может занять больше минуты; прогрев ждёт дольше,
    # чем тайм-аут анализа, потому что это не обращение к модели по инциденту.
    model_warmup_timeout_s: float = 300.0
    # Сколько модель остаётся в памяти после последнего вызова.
    model_keep_alive: str = "1h"

    worker_enabled: bool = True
    worker_poll_s: float = 0.5
    worker_concurrency: int = 2

    log_level: str = "INFO"

    @property
    def gitlab_token_value(self) -> str:
        return self.gitlab_token.get_secret_value()


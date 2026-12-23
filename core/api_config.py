import os
from decimal import Decimal

OPENAI_API_BASE = os.getenv("OPENAI_API_BASE", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")


MODEL_NAME = os.getenv("MODEL_NAME") or "Qwen3.6-35B-A3B"

API_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "1200"))
if API_TIMEOUT_SECONDS <= 0:
    raise ValueError("LLM_TIMEOUT_SECONDS must be greater than 0")

# Total attempts for a call that exhausts its generation budget, including the first.
LENGTH_MAX_ATTEMPTS = int(os.getenv("LLM_LENGTH_MAX_ATTEMPTS", "4"))
if not 1 <= LENGTH_MAX_ATTEMPTS <= 4:
    raise ValueError("LLM_LENGTH_MAX_ATTEMPTS must be between 1 and 4")


def length_retry_temperatures(base_temperature: float) -> tuple[float, ...]:
    """Calculate each retry temperature from the original request temperature."""
    base = Decimal(str(base_temperature))
    return tuple(min(1.0, float(base + Decimal(offset))) for offset in ("0.1", "0.6", "1.0"))

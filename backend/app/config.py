"""Central configuration. All secrets come from environment variables (or a local .env file) - never hard-coded."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv():
    p = ROOT / ".env"
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()


def _f(name, default):
    return float(os.getenv(name, default))


class Settings:
    SIM_URL = os.getenv("SIM_URL", "http://127.0.0.1:8090")
    SIM_TIMEOUT_S = _f("SIM_TIMEOUT_S", 10)
    SIM_RETRIES = int(os.getenv("SIM_RETRIES", "3"))

    # LLM: provider = none | anthropic | openai (openai = any OpenAI-compatible endpoint)
    LLM_PROVIDER = os.getenv("LLM_PROVIDER", "none").lower()
    LLM_MODEL = os.getenv("LLM_MODEL", "")
    LLM_TIMEOUT_S = _f("LLM_TIMEOUT_S", 20)
    LLM_RETRIES = int(os.getenv("LLM_RETRIES", "2"))
    ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
    OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
    OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    LLM_EXPLAIN = os.getenv("LLM_EXPLAIN", "1") == "1"   # use the LLM to polish plan summaries

    # Security
    JWT_SECRET = os.getenv("JWT_SECRET", "")           # generated at start-up if empty (dev only)
    JWT_TTL_MIN = int(os.getenv("JWT_TTL_MIN", "480"))
    USERS_FILE = os.getenv("USERS_FILE", str(ROOT / "data" / "users.json"))

    # Planning policy
    DATA_DIR = Path(os.getenv("DATA_DIR", str(ROOT / "data")))
    HORIZON_DAYS = int(os.getenv("HORIZON_DAYS", "12"))
    APPROVAL_EXPEDITE_RM = _f("APPROVAL_EXPEDITE_RM", 1500)    # expedite premium above this needs a human
    APPROVAL_OVERTIME_RM = _f("APPROVAL_OVERTIME_RM", 1080)    # daily overtime cost above this needs a human (3 stations x 120 min)
    APPROVAL_PURCHASE_RM = _f("APPROVAL_PURCHASE_RM", 40000)   # single purchase value above this needs a human
    AUTOPILOT = os.getenv("AUTOPILOT", "0") == "1"            # auto-approve and commit (evaluation / unattended runs)
    AUTO_COMMIT_SECONDS_LEFT = _f("AUTO_COMMIT_SECONDS_LEFT", 8)  # auto clock: commit when this many seconds are left
    REPLAN_TARGET_S = _f("REPLAN_TARGET_S", 5)                 # stated response-time target for a re-plan


settings = Settings()
settings.DATA_DIR.mkdir(parents=True, exist_ok=True)

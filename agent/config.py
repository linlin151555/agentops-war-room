"""Agent 使用的配置。"""
# Load settings relative to this project, independently of the terminal directory.
import os
from pathlib import Path

from dotenv import load_dotenv


# 指标查询地址
PROMETHEUS_URL = "http://127.0.0.1:9090"

# 日志查询地址
LOKI_URL = "http://127.0.0.1:3100"

# 调用链查询地址
TEMPO_URL = "http://127.0.0.1:3200"


PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / '.env.agent', override=False, encoding='utf-8-sig')

# "openai" selects the protocol adapter; the endpoint below is BigModel.
MODEL_PROVIDER = os.getenv('AGENT_MODEL_PROVIDER', 'openai').strip()
MODEL_NAME = os.getenv('AGENT_MODEL', 'glm-5.4').strip()
MODEL_API_KEY = os.getenv('AGENT_API_KEY', '').strip()
MODEL_BASE_URL = os.getenv(
    'AGENT_MODEL_BASE_URL', 'https://api.z.ai/api/coding/paas/v4/'
).strip()
MODEL_TIMEOUT_SECONDS = float(os.getenv('AGENT_MODEL_TIMEOUT_SECONDS', '60'))
MODEL_MAX_RETRIES = int(os.getenv('AGENT_MODEL_MAX_RETRIES', '0'))

# Knowledge embedding
EMBEDDING_BASE_URL = os.getenv(
    "EMBEDDING_BASE_URL",
    "http://127.0.0.1:11434",
).strip().rstrip("/")

EMBEDDING_MODEL = os.getenv(
    "EMBEDDING_MODEL",
    "bge-m3:latest",
).strip()

EMBEDDING_TIMEOUT_SECONDS = float(
    os.getenv("EMBEDDING_TIMEOUT_SECONDS", "120")
)

KNOWLEDGE_MIN_SCORE = float(
    os.getenv("KNOWLEDGE_MIN_SCORE", "0.50")
)
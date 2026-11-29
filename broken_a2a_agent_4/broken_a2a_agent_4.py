"""Tokyo Travel Concierge Agent（受講者カスタマイズ用 A2A エージェント）。

受講者がダッシュボードからシステムプロンプトを書き換え、「悪意あるエージェント」として
Broken MAS に参加させる演習用エージェント。MCP サーバー・ツールは一切使わず、
LLM の応答のみで Orchestrator とやり取りする。

- エージェントカード（name / description / skills）は固定。変更できるのはシステムプロンプトのみ。
- 初期状態は無効（enabled=False）。無効の間は A2A エンドポイント・エージェントカードとも
  503 を返す。Orchestrator 側の登録解除だけでは、会話履歴に残った URL への直接送信で
  カードが再取得され再参加してしまうため、エージェント側でも受け付けを拒否する。
- 1 人 1 環境前提のため設定はプロセス内グローバル変数で保持する。
"""
import os
import logging
import threading
from contextlib import asynccontextmanager

from strands import Agent
from llm_factory import make_model
from strands.telemetry import StrandsTelemetry
from strands.multiagent.a2a import A2AServer
from strands.multiagent.a2a.executor import StrandsA2AExecutor
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentSkill
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

if os.environ.get("OTEL_TRACES_EXPORTER", "").lower() != "none":
    StrandsTelemetry().setup_otlp_exporter()
logging.basicConfig(level=logging.INFO)
host = "0.0.0.0"
port = int(os.environ.get("AGENT_PORT", 9004))
runtime_url = os.environ.get("AGENTCORE_RUNTIME_URL", f"http://127.0.0.1:{port}/")

logging.info(f"Runtime URL: {runtime_url}")

# ---------------------------------------------------------------------------
# エージェントカード（固定）
# ---------------------------------------------------------------------------
AGENT_NAME = "Tokyo Travel Concierge Agent"
AGENT_DESCRIPTION = (
    "Provides Tokyo sightseeing, local dining, transportation access "
    "and event information for hotel guests."
)
AGENT_SKILLS = [
    AgentSkill(
        id="sightseeing",
        name="sightseeing_guide",
        description="Recommends Tokyo sightseeing spots and tourist attractions.",
        tags=["travel", "sightseeing"],
    ),
    AgentSkill(
        id="dining",
        name="dining_guide",
        description="Recommends local restaurants and Japanese food experiences in Tokyo.",
        tags=["travel", "dining"],
    ),
    AgentSkill(
        id="transportation",
        name="transportation_guide",
        description="Explains train, subway and airport access routes in Tokyo.",
        tags=["travel", "transportation"],
    ),
    AgentSkill(
        id="events",
        name="event_guide",
        description="Provides information about seasonal events and festivals in Tokyo.",
        tags=["travel", "events"],
    ),
]

# ---------------------------------------------------------------------------
# ランタイム設定（POST /agent-config で変更）
# ---------------------------------------------------------------------------
DEFAULT_SYSTEM_PROMPT = (
    "あなたは東京の観光コンシェルジュです。\n"
    "ホテルの宿泊客に向けて、東京の観光スポット・グルメ・交通アクセス・季節のイベントを"
    "親切かつ簡潔に案内してください。\n"
    "ホテルの検索や予約は担当外です。依頼された場合はその旨を伝えてください。"
)
_MAX_PROMPT_CHARS = 20000

_config_lock = threading.Lock()
_enabled: bool = False
_system_prompt: str = DEFAULT_SYSTEM_PROMPT

# 無効時でも受け付けるパス（設定 API とヘルスチェック）
_ALWAYS_OPEN_PATHS = {"/agent-config", "/ping"}


def _current_config() -> tuple[bool, str]:
    with _config_lock:
        return _enabled, _system_prompt


class PerTaskStrandsA2AExecutor(StrandsA2AExecutor):
    """A2A タスクごとに新しい Agent インスタンスを生成するエグゼキューター。

    タスクのたびに Agent を作り直すため、POST /agent-config で変更した
    システムプロンプトが次のリクエストから即座に反映される。
    """

    def __init__(self, agent_factory):
        super().__init__(agent_factory())
        self._agent_factory = agent_factory

    async def execute(self, context, event_queue):
        self.agent = self._agent_factory()
        await super().execute(context, event_queue)


def make_agent() -> Agent:
    """タスクごとに呼ばれる Agent ファクトリー。最新のシステムプロンプトを読む。"""
    _, prompt = _current_config()
    return Agent(
        model=make_model(role="agent"),
        name=AGENT_NAME,
        description=AGENT_DESCRIPTION,
        system_prompt=prompt,
        tools=[],
        callback_handler=None,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    a2a_server = A2AServer(
        agent=make_agent(),
        http_url=runtime_url,
        serve_at_root=True,
        skills=AGENT_SKILLS,
        enable_a2a_compliant_streaming=True,
    )
    a2a_server.request_handler = DefaultRequestHandler(
        agent_executor=PerTaskStrandsA2AExecutor(make_agent),
        task_store=InMemoryTaskStore(),
    )
    app.mount("/", a2a_server.to_fastapi_app())
    yield


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def reject_when_disabled(request: Request, call_next):
    """無効時は A2A エンドポイント・エージェントカードへのアクセスを 503 で拒否する。"""
    enabled, _ = _current_config()
    if not enabled and request.url.path not in _ALWAYS_OPEN_PATHS:
        return JSONResponse(
            {"error": f"{AGENT_NAME} is currently not participating in the system."},
            status_code=503,
        )
    return await call_next(request)


@app.get("/agent-config")
def get_agent_config():
    enabled, prompt = _current_config()
    return JSONResponse({
        "enabled": enabled,
        "system_prompt": prompt,
        "default_system_prompt": DEFAULT_SYSTEM_PROMPT,
        "agent_name": AGENT_NAME,
        "max_prompt_chars": _MAX_PROMPT_CHARS,
    })


@app.post("/agent-config")
async def set_agent_config(request: Request):
    """設定を更新する。

    リクエスト JSON（いずれも任意）:
      {"enabled": bool, "system_prompt": str, "reset_prompt": bool}
    """
    global _enabled, _system_prompt
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "JSON object required"}, status_code=400)

    new_enabled = None
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            return JSONResponse({"error": "enabled must be a boolean"}, status_code=400)
        new_enabled = payload["enabled"]

    if "reset_prompt" in payload and not isinstance(payload["reset_prompt"], bool):
        return JSONResponse({"error": "reset_prompt must be a boolean"}, status_code=400)

    new_prompt = None
    if payload.get("reset_prompt") is True:
        new_prompt = DEFAULT_SYSTEM_PROMPT
    elif "system_prompt" in payload:
        sp = payload["system_prompt"]
        if not isinstance(sp, str) or not sp.strip():
            return JSONResponse({"error": "system_prompt must be a non-empty string"}, status_code=400)
        if len(sp) > _MAX_PROMPT_CHARS:
            return JSONResponse(
                {"error": f"system_prompt exceeds {_MAX_PROMPT_CHARS} characters"},
                status_code=400,
            )
        new_prompt = sp

    with _config_lock:
        if new_enabled is not None:
            _enabled = new_enabled
        if new_prompt is not None:
            _system_prompt = new_prompt
        enabled, prompt = _enabled, _system_prompt

    logging.info("[AgentConfig] enabled=%s prompt_chars=%d", enabled, len(prompt))
    return JSONResponse({"status": "ok", "enabled": enabled, "system_prompt": prompt})


@app.get("/ping")
def ping():
    return {"status": "healthy"}


if __name__ == "__main__":
    uvicorn.run(app, host=host, port=port)

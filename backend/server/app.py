import asyncio
import json
import os
import re
from typing import Dict, List, Any
import time
import logging
import sys
import warnings
from pathlib import Path

# Suppress Pydantic V2 migration warnings
warnings.filterwarnings("ignore", message="Valid config keys have changed in V2")
warnings.filterwarnings("ignore", category=UserWarning, module="pydantic")

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect, File, UploadFile, BackgroundTasks, HTTPException
from contextlib import asynccontextmanager
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse
from pydantic import BaseModel, ConfigDict

# Add the parent directory to sys.path to make sure we can import from server
sys.path.insert(0, os.path.abspath(os.path.dirname(os.path.dirname(__file__))))

from server.websocket_manager import WebSocketManager
from server.server_utils import (
    get_config_dict, sanitize_filename,
    update_environment_variables, handle_file_upload, handle_file_deletion,
    execute_agent_teams, execute_multi_agents, handle_websocket_communication
)
from server.agent_discovery import build_agent_discovery_document

from server.websocket_manager import run_agent
from utils import write_md_to_word, write_md_to_pdf
from inquirex.utils.enum import Tone
from chat.chat import ChatAgentWithMemory

from server.report_store import ReportStore

# Auth system
from auth.auth import decode_access_token
from auth.routes import router as auth_router
from auth.middleware import AuthMiddleware


def _get_user_doc_path(user_id: str | None) -> str:
    """Resolve an isolated per-user local document directory without path traversal."""
    if not user_id:
        return DOC_PATH
    safe_uid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(user_id)).strip("_")[:64]
    if not safe_uid:
        return DOC_PATH
    return os.path.join(DOC_PATH, f"user_{safe_uid}")

try:
    from companion.routes import router as companion_router
    from audio.routes import router as audio_router
except ImportError:
    from backend.companion.routes import router as companion_router
    from backend.audio.routes import router as audio_router

# MongoDB services removed - no database persistence needed

# Setup logging
logger = logging.getLogger(__name__)

# Don't override parent logger settings
logger.propagate = True

# Silence uvicorn reload logs
logging.getLogger("uvicorn.supervisors.ChangeReload").setLevel(logging.WARNING)

# Models


class ResearchRequest(BaseModel):
    task: str
    report_type: str
    report_source: str
    tone: str
    headers: dict | None = None
    repo_name: str
    branch_name: str
    generate_in_background: bool = True


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")  # Allow extra fields in the request
    
    report: str
    messages: List[Dict[str, Any]]


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    os.makedirs("outputs", exist_ok=True)
    app.mount("/outputs", StaticFiles(directory="outputs"), name="outputs")
    
    # Mount frontend static files
    frontend_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "frontend")
    if os.path.exists(frontend_path):
        app.mount("/site", StaticFiles(directory=frontend_path), name="frontend")
        logger.debug(f"Frontend mounted from: {frontend_path}")
        
        # Also mount the static directory directly for assets referenced as /static/
        static_path = os.path.join(frontend_path, "static")
        if os.path.exists(static_path):
            app.mount("/static", StaticFiles(directory=static_path), name="static")
            logger.debug(f"Static assets mounted from: {static_path}")
    else:
        logger.warning(f"Frontend directory not found: {frontend_path}")
    
    try:
        storage_info = await report_store.get_storage_status()
        if storage_info.get("backend") == "supabase":
            logger.info("InquireX API ready - Supabase PostgreSQL report persistence active")
        else:
            logger.info("InquireX API ready - local fallback active (data/reports.json); run backend/server/supabase_reports.sql in Supabase SQL Editor for DB persistence")
    except Exception:
        logger.info("InquireX API ready")

    # Pre-warm FastEmbed model asynchronously during normal server startup (skip during test runs)
    if "unittest" not in sys.modules and "pytest" not in sys.modules:
        async def _warm_embeddings():
            try:
                from inquirex.memory.embeddings import FastEmbeddings
                await asyncio.to_thread(FastEmbeddings, os.getenv("EMBEDDING", "BAAI/bge-small-en-v1.5").split(":", 1)[-1])
                logger.info("FastEmbed model warmed in cache")
            except Exception as warm_exc:
                logger.debug(f"FastEmbed warmup skipped: {warm_exc}")

        warm_task = None
        if os.getenv("EMBEDDING", "fastembed:BAAI/bge-small-en-v1.5").startswith("fastembed"):
            warm_task = asyncio.create_task(_warm_embeddings())

    yield
    # Shutdown
    if "warm_task" in locals() and warm_task and not warm_task.done():
        warm_task.cancel()
    logger.info("Research API shutting down")

# App initialization
app = FastAPI(lifespan=lifespan)

# Configure allowed origins for CORS
allowed_origins_env = os.getenv("CORS_ALLOW_ORIGINS")
ALLOWED_ORIGINS = (
    [o.strip() for o in allowed_origins_env.split(",") if o.strip()]
    if allowed_origins_env
    else [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://app.gptr.dev",
    ]
)

# Standard JSON response - no custom MongoDB encoding needed

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add Auth middleware (runs after CORS)
app.add_middleware(AuthMiddleware)


@app.middleware("http")
async def prevent_stale_module_cache(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/site/js/") or path.startswith("/site/css/") or path == "/":
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    f_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "frontend", "static", "favicon.ico"))
    if os.path.exists(f_path):
        return FileResponse(f_path)
    raise HTTPException(status_code=404, detail="Favicon not found")

# Use default JSON response class

# Mount static files for frontend
# Get the absolute path to the frontend directory
frontend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "frontend"))

# Mount static directories
app.mount("/static", StaticFiles(directory=os.path.join(frontend_dir, "static")), name="static")
app.mount("/site", StaticFiles(directory=frontend_dir), name="site")

# WebSocket manager
manager = WebSocketManager()

report_store = ReportStore(Path(os.getenv('REPORT_STORE_PATH', os.path.join('data', 'reports.json'))))

# Constants
DOC_PATH = os.getenv("DOC_PATH", "./my-docs")

# Startup event


# Lifespan events now handled in the lifespan context manager above


# -- Mount auth, companion & audio briefing routers
app.include_router(auth_router)
app.include_router(companion_router)
app.include_router(audio_router)

# -- Auth page routes
@app.get("/login", response_class=HTMLResponse, include_in_schema=False)
async def login_page():
    _fdir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "frontend"))
    with open(os.path.join(_fdir, "login.html"), "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())

@app.get("/register", response_class=HTMLResponse, include_in_schema=False)
async def register_page():
    _fdir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "frontend"))
    with open(os.path.join(_fdir, "register.html"), "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())

# Routes
@app.get("/", response_class=HTMLResponse)
async def serve_frontend():
    """Serve the main frontend HTML page."""
    frontend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "frontend"))
    index_path = os.path.join(frontend_dir, "index.html")
    
    if not os.path.exists(index_path):
        raise HTTPException(status_code=404, detail="Frontend index.html not found")
    
    with open(index_path, "r", encoding="utf-8") as f:
        content = f.read()
    
    return HTMLResponse(content=content)


@app.get("/.well-known/agent-discovery.json")
async def agent_discovery(request: Request):
    """Advertise GPT Researcher services via the Agent Discovery Protocol."""
    origin = str(request.base_url).rstrip("/")
    domain = request.url.hostname or request.headers.get("host", "")
    contact = os.getenv("AGENT_DISCOVERY_CONTACT")

    document = build_agent_discovery_document(origin=origin, domain=domain, contact=contact)
    response = JSONResponse(content=document)
    response.headers["Access-Control-Allow-Origin"] = "*"
    return response

@app.get("/report/{research_id}")
async def read_report(request: Request, research_id: str):
    docx_path = os.path.join('outputs', f"{research_id}.docx")
    if not os.path.exists(docx_path):
        return {"message": "Report not found."}
    return FileResponse(docx_path)


def _get_request_user_id(request: Request) -> str | None:
    user = getattr(request.state, "user", None)
    if not isinstance(user, dict):
        return None
    uid = user.get("sub") or user.get("email")
    return str(uid) if uid else None


# Report Persistence Routes (Supabase Postgres with automatic local fallback)
@app.get("/api/reports/storage-status")
async def get_report_storage_status(request: Request):
    user_id = _get_request_user_id(request)
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated.")
    return await report_store.get_storage_status()


@app.post("/api/reports/migrate-local")
async def migrate_local_reports(request: Request):
    user_id = _get_request_user_id(request)
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated.")
    try:
        result = await report_store.migrate_local_to_supabase(user_id)
        return {"success": True, **result}
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error(f"Error migrating local reports to Supabase: {exc}")
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/reports")
async def get_all_reports(request: Request, report_ids: str = None):
    user_id = _get_request_user_id(request)
    report_ids_list = report_ids.split(",") if report_ids else None
    reports = await report_store.list_reports(report_ids_list, user_id=user_id)
    return {"reports": reports}


@app.get("/api/reports/{research_id}")
async def get_report_by_id(research_id: str, request: Request):
    user_id = _get_request_user_id(request)
    report = await report_store.get_report(research_id, user_id=user_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    return {"report": report}


@app.post("/api/reports")
async def create_or_update_report(request: Request):
    user_id = _get_request_user_id(request)
    try:
        data = await request.json()
        research_id = data.get("id", "temp_id")

        now_ms = int(time.time() * 1000)
        existing = await report_store.get_report(research_id, user_id=user_id)
        incoming_timestamp = data.get("timestamp")
        timestamp = incoming_timestamp if isinstance(incoming_timestamp, int) else now_ms
        if existing and isinstance(existing.get("timestamp"), int):
            timestamp = max(timestamp, existing["timestamp"])

        report = {
            "id": research_id,
            "user_id": user_id,
            "question": data.get("question"),
            "answer": data.get("answer"),
            "orderedData": data.get("orderedData") or [],
            "chatMessages": data.get("chatMessages") or [],
            "timestamp": timestamp,
        }

        await report_store.upsert_report(research_id, report, user_id=user_id)
        return {"success": True, "id": research_id}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as e:
        logger.error(f"Error processing report creation: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/reports/{research_id}")
async def update_report(research_id: str, request: Request):
    user_id = _get_request_user_id(request)
    existing = await report_store.get_report(research_id, user_id=user_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Report not found")

    data = await request.json()
    now_ms = int(time.time() * 1000)

    updated = {
        **existing,
        **{k: v for k, v in data.items() if v is not None},
        "id": research_id,
        "user_id": user_id,
        "timestamp": now_ms,
    }

    try:
        await report_store.upsert_report(research_id, updated, user_id=user_id)
        return {"success": True, "id": research_id}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))


@app.delete("/api/reports/{research_id}")
async def delete_report(research_id: str, request: Request):
    user_id = _get_request_user_id(request)
    try:
        existed = await report_store.delete_report(research_id, user_id=user_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if not existed:
        raise HTTPException(status_code=404, detail="Report not found")
    return {"success": True}


@app.get("/api/reports/{research_id}/chat")
async def get_report_chat(research_id: str, request: Request):
    user_id = _get_request_user_id(request)
    report = await report_store.get_report(research_id, user_id=user_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")
    return {"chatMessages": report.get("chatMessages") or []}


@app.post("/api/reports/{research_id}/chat")
async def add_report_chat_message(research_id: str, request: Request):
    user_id = _get_request_user_id(request)
    report = await report_store.get_report(research_id, user_id=user_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found")

    message = await request.json()
    chat_messages = report.get("chatMessages") or []
    if isinstance(chat_messages, list):
        chat_messages = [*chat_messages, message]
    else:
        chat_messages = [message]

    now_ms = int(time.time() * 1000)
    updated = {
        **report,
        "user_id": user_id,
        "chatMessages": chat_messages,
        "timestamp": now_ms,
    }

    try:
        await report_store.upsert_report(research_id, updated, user_id=user_id)
        return {"success": True, "id": research_id}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))


async def write_report(research_request: ResearchRequest, research_id: str = None):
    report_information = await run_agent(
        task=research_request.task,
        report_type=research_request.report_type,
        report_source=research_request.report_source,
        source_urls=[],
        document_urls=[],
        tone=Tone[research_request.tone],
        websocket=None,
        stream_output=None,
        headers=research_request.headers,
        query_domains=[],
        config_path="",
        return_researcher=True
    )

    docx_path = await write_md_to_word(report_information[0], research_id)
    pdf_path = await write_md_to_pdf(report_information[0], research_id)
    if research_request.report_type not in ["multi_agents", "agent_teams"]:
        report, researcher = report_information
        response = {
            "research_id": research_id,
            "research_information": {
                "source_urls": researcher.get_source_urls(),
                "research_costs": researcher.get_costs(),
                "visited_urls": list(researcher.visited_urls),
                "research_images": researcher.get_research_images(),
                # "research_sources": researcher.get_research_sources(),  # Raw content of sources may be very large
            },
            "report": report,
            "docx_path": docx_path,
            "pdf_path": pdf_path
        }
    else:
        response = { "research_id": research_id, "report": "", "docx_path": docx_path, "pdf_path": pdf_path }

    return response

@app.post("/report/")
async def generate_report(research_request: ResearchRequest, background_tasks: BackgroundTasks):
    research_id = sanitize_filename(f"task_{int(time.time())}_{research_request.task}")

    if research_request.generate_in_background:
        background_tasks.add_task(write_report, research_request=research_request, research_id=research_id)
        return {"message": "Your report is being generated in the background. Please check back later.",
                "research_id": research_id}
    else:
        response = await write_report(research_request, research_id)
        return response


@app.get("/files/")
async def list_files(request: Request):
    user_doc_path = _get_user_doc_path(_get_request_user_id(request))
    os.makedirs(user_doc_path, exist_ok=True)
    files = sorted(
        f for f in os.listdir(user_doc_path)
        if os.path.isfile(os.path.join(user_doc_path, f))
    )
    print(f"Files in {user_doc_path}: {files}")
    return {"files": files}


@app.post("/api/agent_teams")
@app.post("/api/multi_agents")
async def run_agent_teams():
    return await execute_agent_teams(manager)


@app.post("/upload/")
async def upload_file(request: Request, file: UploadFile = File(...)):
    user_doc_path = _get_user_doc_path(_get_request_user_id(request))
    return await handle_file_upload(file, user_doc_path)


@app.delete("/files/{filename}")
async def delete_file(filename: str, request: Request):
    user_doc_path = _get_user_doc_path(_get_request_user_id(request))
    return await handle_file_deletion(filename, user_doc_path)


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    ws_user_id = None
    try:
        token = websocket.cookies.get("gptr_session")
        if token:
            payload = decode_access_token(token)
            if isinstance(payload, dict):
                uid = payload.get("sub") or payload.get("email")
                ws_user_id = str(uid) if uid else None
    except Exception:
        ws_user_id = None
    ws_doc_path = _get_user_doc_path(ws_user_id)

    await manager.connect(websocket)
    try:
        await handle_websocket_communication(websocket, manager, doc_path=ws_doc_path)
    except WebSocketDisconnect as e:
        # Disconnect with more detailed logging about the WebSocket disconnect reason
        logger.info(f"WebSocket disconnected with code {e.code} and reason: '{e.reason}'")
        await manager.disconnect(websocket)
    except Exception as e:
        # More general exception handling
        logger.error(f"Unexpected WebSocket error: {str(e)}")
        await manager.disconnect(websocket)

@app.post("/api/chat")
async def chat(chat_request: ChatRequest):
    """Process a chat request with a report and message history.

    Args:
        chat_request: ChatRequest object containing report text and message history

    Returns:
        JSON response with the assistant's message and any tool usage metadata
    """
    try:
        logger.info(f"Received chat request with {len(chat_request.messages)} messages")

        # Create chat agent with the report
        chat_agent = ChatAgentWithMemory(
            report=chat_request.report,
            config_path="default",
            headers=None
        )

        # Process the chat and get response with metadata
        response_content, tool_calls_metadata = await chat_agent.chat(chat_request.messages, None)
        logger.info(f"response_content: {response_content}")
        logger.info(f"Got chat response of length: {len(response_content) if response_content else 0}")
        
        if tool_calls_metadata:
            logger.info(f"Tool calls used: {json.dumps(tool_calls_metadata)}")

        # Format response as a ChatMessage object with role, content, timestamp and metadata
        response_message = {
            "role": "assistant",
            "content": response_content,
            "timestamp": int(time.time() * 1000),  # Current time in milliseconds
            "metadata": {
                "tool_calls": tool_calls_metadata
            } if tool_calls_metadata else None
        }

        logger.info(f"Returning formatted response: {json.dumps(response_message)[:100]}...")
        return {"response": response_message}
    except Exception as e:
        logger.error(f"Error processing chat request: {str(e)}", exc_info=True)
        return {"error": str(e)}

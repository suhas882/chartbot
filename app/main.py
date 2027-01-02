import os
from pathlib import Path
from typing import Dict, Any, List, Literal, Optional
from uuid import UUID, uuid4
from fastapi import Header, Depends, FastAPI, UploadFile, File, HTTPException, Form, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.routing import Route
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.config import (
    BASE_DIR, DATA_DIR, RAW_DOCS_DIR, CHROMA_DIR, REPORTS_DIR,
    DEFAULT_LLM_MODEL, EMBEDDING_MODEL_NAME, LOCAL_ONLY_MODE
)
from app.core.ingestion import DocumentIngestionEngine
from app.core.vector_store import HybridVectorStore
from app.core.llm import LocalLLMClient
from app.agent.permissions import gatekeeper
from app.agent.router import AgentRouter
from app.agent.event_agent import EventAgent
from app.browser.session import any_task, light_pages, window_mode
from app.agent.task_runs import CodeNeeded, RunProblem, TaskRun, TaskRunner
from app.mcp_server import MCP_PATH, McpEndpoint
from app.core.cloud_llm import ToolCallingClient
from app.core.db_security import DatabaseSecurityEngine
from app.agent.found_events import cities_in
from app.core.event_db import DB_PATH
from app.core.auth import agent_code, knows_agent_code, require_admin
from app.core import checkout
from app.core.reservations import MAX_QUANTITY, apply_holds
from app.core.files import safe_document_path
from init_event_db import ensure_india_demo_database

ensure_india_demo_database()

MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# Initialize core services
vector_store = HybridVectorStore()
llm_client = LocalLLMClient()
router = AgentRouter(vector_store, llm_client)
agent = EventAgent(router, ToolCallingClient.all_from_env())
task_runner = TaskRunner(agent.clients, DATA_DIR / "agent_runs.db")
mcp_endpoint = McpEndpoint(router.event_db)

app = FastAPI(
    title="Chartbot",
    description="Assistant that answers questions, books event seats and does tasks on websites.",
    version="2.0.0",
    lifespan=mcp_endpoint.lifespan,
)
app.router.routes.append(Route(MCP_PATH, endpoint=mcp_endpoint))

# CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def add_no_cache_headers(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static") or request.url.path in {"/", "/seats", "/payment", "/agent"}:
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# Request schemas
class ChatRequest(BaseModel):
    message: str
    conversation_id: Optional[UUID] = None

class ConversationResetRequest(BaseModel):
    conversation_id: UUID

class ApprovalRequest(BaseModel):
    ticket_id: str
    action: str  # "approve" or "reject"

class ConfirmRequest(BaseModel):
    ticket_id: str
    conversation_id: UUID
    action: Literal["approve", "reject"]

class CheckoutItem(BaseModel):
    tier_id: int
    quantity: int = Field(ge=1, le=MAX_QUANTITY)
    seats: List[str] = Field(default_factory=list, max_length=MAX_QUANTITY)

class CheckoutRequest(BaseModel):
    schedule_id: int
    items: List[CheckoutItem] = Field(min_length=1, max_length=MAX_QUANTITY)
    replaces: Optional[UUID] = None  # the visitor's earlier unpaid order

class PayRequest(BaseModel):
    method: Literal["upi", "card", "netbanking"]

class TaskRequest(BaseModel):
    task: str = Field(min_length=3, max_length=1000)
    conversation_id: UUID

class TaskApprovalRequest(BaseModel):
    approval_id: str
    approve: bool

class CreateEventRequest(BaseModel):
    name: str
    category: str = "Technology"
    description: str = ""
    organizer: str = "Event Management"
    venue_name: str
    city: str
    state: str = ""
    address: str = ""
    event_date: str # YYYY-MM-DD
    start_time: str = "09:00 AM"
    end_time: str = "05:00 PM"
    doors_open: str = "08:00 AM"
    capacity: int = 5000
    ticket_tiers: Optional[List[Dict[str, Any]]] = None
    booking_url: Optional[str] = None
    official_url: Optional[str] = None
    seat_prefix: Optional[str] = None

@app.get("/api/health")
def get_health() -> Dict[str, Any]:
    ollama_info = llm_client.check_ollama_status()
    docs = vector_store.list_documents()
    total_chunks = vector_store.collection.count()
    
    # Check relational DB stats
    events_count = 0
    if DB_PATH.exists():
        try:
            res = DatabaseSecurityEngine.execute_safe_query(DB_PATH, "SELECT COUNT(*) as cnt FROM events")
            events_count = res["data"][0]["cnt"] if res["data"] else 0
        except Exception:
            pass

    return {
        "status": "ONLINE",
        "local_only": LOCAL_ONLY_MODE and not (agent.client and agent.client.is_cloud),
        "agent": {
            "model_connected": agent.client is not None,
            "provider": agent.client.provider if agent.client else None,
            "model": agent.client.model if agent.client else None,
            "recent_errors": agent.last_errors,
            "cloud": bool(agent.client and agent.client.is_cloud)
        },
        "agent_mode": {"available": not task_runner.available, "reason": task_runner.available, "photos": not light_pages(), "window": window_mode(), "any_task": any_task(), "access_code": bool(agent_code()) and not any_task()},
        "llm_engine": {
            "target_model": DEFAULT_LLM_MODEL,
            "ollama_available": ollama_info["available"],
            "active_model": ollama_info["active_model"],
            "installed_models": ollama_info.get("installed_models", [])
        },
        "embeddings": {
            "model": EMBEDDING_MODEL_NAME,
            "provider": "ChromaDB ONNX / PyTorch (Local)",
            "total_chunks_indexed": total_chunks
        },
        "relational_db": {
            "engine": "SQLite3 (Read-Only Least Privilege URI)",
            "database_file": "data/events.db",
            "events_count": events_count,
            "whitelisted_tables": list(DatabaseSecurityEngine.ALLOWED_TABLES.keys()),
            "restricted_tables_blocked": list(DatabaseSecurityEngine.FORBIDDEN_TABLES),
            "security_policy": "STRICT_BACKEND_ACCESS_CONTROL_ENFORCED"
        },
        "indexed_documents_count": len(docs),
        "pending_agent_tickets": len(gatekeeper.list_pending())
    }

@app.get("/api/events")
def list_events() -> List[Dict[str, Any]]:
    """Returns public events from the relational database via safe whitelisted query."""
    if not DB_PATH.exists():
        return []
    res = DatabaseSecurityEngine.execute_safe_query(
        DB_PATH,
        """
        SELECT e.event_id, e.name, e.category, e.description, e.organizer,
               l.city, l.state, l.country, l.venue_name, s.event_date
        FROM events e
        JOIN event_schedules s ON e.event_id = s.event_id
        JOIN event_locations l ON s.location_id = l.location_id
        ORDER BY e.event_id, s.event_date
        """
    )
    return res.get("data", [])

@app.get("/api/seat-pages")
def find_seat_pages(event: str = "", city: str = "") -> List[Dict[str, Any]]:
    """Seat pages of the demo events, narrowed down to the event and city if they are recognised."""
    sessions = DatabaseSecurityEngine.execute_safe_query(
        DB_PATH,
        """SELECT e.event_id, e.name, s.schedule_id, s.event_date, l.city FROM events e
           JOIN event_schedules s ON e.event_id = s.event_id
           JOIN event_locations l ON s.location_id = l.location_id
           ORDER BY s.event_date"""
    ).get("data", [])
    name = router.event_db.find_event_name(event[:200])
    found = [s for s in sessions if s["name"] == name] or sessions
    cities = cities_in(f"{city[:100]} {event[:200]}")
    return [s for s in found if s["city"].lower() in cities] or found

@app.get("/api/seats-page")
def get_seats_page(event_id: int, schedule_id: int) -> Dict[str, Any]:
    """Return public event, ticket availability, and seat details for the local demo booking view."""
    if event_id <= 0 or schedule_id <= 0:
        raise HTTPException(status_code=400, detail="Invalid event or schedule.")
    event = DatabaseSecurityEngine.execute_safe_query(
        DB_PATH,
        f"""SELECT e.event_id, e.name, e.category, s.schedule_id, s.event_date,
                   s.start_time, s.end_time, l.venue_name, l.city, l.state
            FROM events e
            JOIN event_schedules s ON e.event_id = s.event_id
            JOIN event_locations l ON s.location_id = l.location_id
            WHERE e.event_id = {event_id} AND s.schedule_id = {schedule_id}
            LIMIT 1"""
    ).get("data", [])
    if not event:
        raise HTTPException(status_code=404, detail="Event session not found.")
    tickets = DatabaseSecurityEngine.execute_safe_query(
        DB_PATH,
        f"""SELECT t.ticket_id, t.tier_name, t.price, t.currency, t.perks,
                   a.tickets_available, a.status
            FROM tickets t
            JOIN availability a ON t.ticket_id = a.ticket_id
            WHERE t.schedule_id = {schedule_id}
            ORDER BY t.price LIMIT 25"""
    ).get("data", [])
    apply_holds(tickets, "ticket_id", "status")
    seats = DatabaseSecurityEngine.execute_safe_query(
        DB_PATH,
        f"""SELECT seat_code, section, row_num, seat_number, tier_name, is_accessible
            FROM seats WHERE schedule_id = {schedule_id}
            ORDER BY section, seat_number LIMIT 250"""
    ).get("data", [])
    taken = checkout.taken_seats(schedule_id)
    for seat in seats:
        seat["taken"] = seat["seat_code"] in taken
    return {"event": event[0], "tickets": tickets, "seats": seats, "max_tickets": MAX_QUANTITY}

@app.post("/api/checkout")
def create_checkout(request: CheckoutRequest) -> Dict[str, Any]:
    """Hold the chosen seats and return the order for the demo payment page."""
    try:
        return checkout.create_order(
            request.schedule_id, [item.model_dump() for item in request.items], replaces=str(request.replaces or ""))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

@app.get("/api/checkout/{token}")
def get_checkout(token: UUID) -> Dict[str, Any]:
    order = checkout.get_order(str(token))
    if order is None:
        raise HTTPException(status_code=404, detail="This order was not found.")
    return order

@app.post("/api/checkout/{token}/pay")
def pay_checkout(token: UUID, request: PayRequest) -> Dict[str, Any]:
    """Demo payment. Only the chosen method is recorded: there are no card or bank details to send."""
    order = checkout.pay_order(str(token), request.method)
    if order is None:
        raise HTTPException(status_code=404, detail="This order was not found.")
    if order["status"] != "paid":
        raise HTTPException(status_code=410, detail="Your 30-minute seat hold has ended. Please choose your seats again.")
    return order

@app.post("/api/checkout/{token}/release")
def release_checkout(token: UUID) -> Dict[str, str]:
    checkout.release_order(str(token))
    return {"status": "RELEASED"}

@app.get("/api/seats")
def list_seats() -> List[Dict[str, Any]]:
    """Returns public seat codes for the demo events (whitelisted columns only)."""
    if not DB_PATH.exists():
        return []
    res = DatabaseSecurityEngine.execute_safe_query(
        DB_PATH,
        """
        SELECT e.name AS event_name, l.city, l.venue_name, st.seat_code, st.section,
               st.row_num, st.seat_number, st.tier_name, st.is_accessible
        FROM seats st
        JOIN event_schedules s ON st.schedule_id = s.schedule_id
        JOIN events e ON s.event_id = e.event_id
        JOIN event_locations l ON st.location_id = l.location_id
        ORDER BY e.name, st.section, st.seat_number
         LIMIT 250
        """
    )
    return res.get("data", [])

@app.post("/api/events/create", dependencies=[Depends(require_admin)])
def create_event_endpoint(req: CreateEventRequest) -> Dict[str, Any]:
    """Administrative endpoint to register a new event across all 7 relational tables."""
    try:
        from add_event import add_new_event
        res = add_new_event(
            name=req.name,
            category=req.category,
            description=req.description,
            organizer=req.organizer,
            venue_name=req.venue_name,
            city=req.city,
            state=req.state,
            address=req.address,
            event_date=req.event_date,
            start_time=req.start_time,
            end_time=req.end_time,
            doors_open=req.doors_open,
            capacity=req.capacity,
            ticket_tiers=req.ticket_tiers,
            booking_url=req.booking_url,
            official_url=req.official_url,
            seat_prefix=req.seat_prefix
        )
        return res
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/database/schema")
def get_database_schema() -> Dict[str, Any]:
    """Provides backend security schema transparency: whitelisted vs restricted."""
    return {
        "whitelisted_tables": {tbl: sorted(list(cols)) for tbl, cols in DatabaseSecurityEngine.ALLOWED_TABLES.items()},
        "restricted_tables": sorted(list(DatabaseSecurityEngine.FORBIDDEN_TABLES)),
        "restricted_columns": sorted(list(DatabaseSecurityEngine.FORBIDDEN_COLUMNS)),
        "enforcement_layer": "SQLite Authorizer + Read-Only Connection + Backend Table/Column Whitelist"
    }

@app.post("/api/chat")
def chat_endpoint(request: ChatRequest) -> Dict[str, Any]:
    if not request.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")
    conversation_id = str(request.conversation_id or uuid4())
    result = agent.respond(request.message, conversation_id)
    return result

@app.post("/api/chat/reset")
def reset_chat_endpoint(request: ConversationResetRequest) -> Dict[str, str]:
    agent.clear_conversation(str(request.conversation_id))
    return {"status": "SUCCESS"}

@app.post("/api/chat/confirm")
def confirm_action_endpoint(request: ConfirmRequest) -> Dict[str, Any]:
    """Lets the chat user approve or reject a reservation or cancellation proposed in their own conversation."""
    ticket = gatekeeper.get_ticket(request.ticket_id)
    if (
        not ticket
        or ticket.tool_name not in {"create_demo_reservation", "cancel_demo_reservation"}
        or ticket.conversation_id != str(request.conversation_id)
    ):
        raise HTTPException(status_code=404, detail="That request was not found.")
    if request.action == "reject":
        if not gatekeeper.reject_ticket(ticket.ticket_id):
            raise HTTPException(status_code=409, detail="That request has expired or was already answered.")
        agent.record_outcome(ticket.conversation_id, f"Rejected, so nothing was changed: {ticket.description}")
        return {"status": "REJECTED", "message": "OK, nothing was changed."}
    if not gatekeeper.approve_ticket(ticket.ticket_id):
        raise HTTPException(status_code=409, detail="That request has expired or was already answered.")
    result = gatekeeper.execute_ticket(ticket.ticket_id, vector_store)
    if result["status"] != "SUCCESS":
        raise HTTPException(status_code=409, detail=result["message"])
    agent.record_outcome(ticket.conversation_id, result["message"])
    return {"status": "APPROVED", "message": result["message"]}

# ---- Agent Mode: tasks carried out in a browser ----

def _own_url(request: Request) -> str:
    """This site's address for the agent's browser. Never taken from the Host header, which a visitor controls."""
    public = os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL")
    server = request.scope.get("server") or ("127.0.0.1", 8000)
    return public.rstrip("/") if public else f"http://127.0.0.1:{server[1]}"

def _find_run(run_id: UUID) -> TaskRun:
    run = task_runner.get(str(run_id))
    if run is None:
        raise HTTPException(status_code=404, detail="This task was not found.")
    return run

@app.post("/api/agent/runs")
def start_task(body: TaskRequest, request: Request, x_agent_code: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    any_website = knows_agent_code(x_agent_code)
    try:
        run = task_runner.start(body.task, str(body.conversation_id), _own_url(request), any_website)
    except CodeNeeded as e:
        raise HTTPException(status_code=401, detail=str(e))
    except RunProblem as e:
        raise HTTPException(status_code=409, detail=str(e))
    return task_runner.view(run)

@app.get("/api/agent/runs/{run_id}")
def follow_task(run_id: UUID, after: int = 0) -> Dict[str, Any]:
    """Progress so far. `after` leaves out the first events, which the page already has."""
    return task_runner.view(_find_run(run_id), max(after, 0))

@app.get("/api/agent/runs/{run_id}/screenshot")
def task_screenshot(run_id: UUID, n: int = 0) -> Response:
    """One of the newest pictures, by its number. 0 means the last one."""
    picture = _find_run(run_id).picture(n)
    if picture is None:
        raise HTTPException(status_code=404, detail="There is no screenshot yet.")
    return Response(picture, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

@app.post("/api/agent/runs/{run_id}/approval")
def answer_task(run_id: UUID, body: TaskApprovalRequest) -> Dict[str, str]:
    try:
        task_runner.answer(_find_run(run_id), body.approval_id, body.approve)
    except RunProblem as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"status": "APPROVED" if body.approve else "REJECTED"}

@app.post("/api/agent/runs/{run_id}/stop")
def stop_task(run_id: UUID) -> Dict[str, str]:
    task_runner.stop(_find_run(run_id))
    return {"status": "STOPPING"}

@app.post("/api/agent/runs/{run_id}/resume")
def resume_task(run_id: UUID, request: Request) -> Dict[str, Any]:
    run = _find_run(run_id)
    try:
        task_runner.resume(run, _own_url(request))
    except RunProblem as e:
        raise HTTPException(status_code=409, detail=str(e))
    return task_runner.view(run)

@app.get("/api/documents")
def list_documents() -> List[Dict[str, Any]]:
    return vector_store.list_documents()

@app.post("/api/documents/upload", dependencies=[Depends(require_admin)])
async def upload_document(file: UploadFile = File(...)) -> Dict[str, Any]:
    supported_extensions = [".pdf", ".txt", ".md", ".docx"]
    try:
        target_path = safe_document_path(file.filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    file_ext = target_path.suffix.lower()
    
    if file_ext not in supported_extensions:
        raise HTTPException(
            status_code=400, 
            detail=f"Unsupported format '{file_ext}'. Allowed formats: {', '.join(supported_extensions)}"
        )

    # Save to RAW_DOCS_DIR
    content_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File is too large. The limit is 10 MB.")
    previous_bytes = target_path.read_bytes() if target_path.exists() else None
    with open(target_path, "wb") as f:
        f.write(content_bytes)

    # Ingest, scrub PII, chunk, and embed
    try:
        chunks = DocumentIngestionEngine.process_document(target_path)
        if not chunks:
            raise HTTPException(status_code=400, detail="No readable text extracted from document.")
            
        vector_store.add_chunks(chunks)
        return {
            "status": "SUCCESS",
            "filename": file.filename,
            "chunks_created": len(chunks),
            "message": f"Successfully indexed '{file.filename}' into local vector database."
        }
    except Exception as e:
        # Undo the save: restore the earlier version of the file, or remove the new one.
        if previous_bytes is not None:
            target_path.write_bytes(previous_bytes)
        else:
            target_path.unlink(missing_ok=True)
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(status_code=500, detail=f"Ingestion failed: {str(e)}")

@app.delete("/api/documents/{filename}", dependencies=[Depends(require_admin)])
def delete_document(filename: str) -> Dict[str, Any]:
    try:
        raw_path = safe_document_path(filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    purged_chunks = vector_store.delete_document(filename)
    if raw_path.exists():
        raw_path.unlink()
    return {
        "status": "SUCCESS",
        "filename": filename,
        "purged_chunks": purged_chunks,
        "message": f"Purged all vector chunks and files for '{filename}'."
    }

@app.get("/api/agent/tickets", dependencies=[Depends(require_admin)])
def list_tickets() -> List[Dict[str, Any]]:
    return [t.dict() for t in gatekeeper.list_pending()]

@app.post("/api/agent/approve", dependencies=[Depends(require_admin)])
def handle_approval(request: ApprovalRequest) -> Dict[str, Any]:
    ticket = gatekeeper.get_ticket(request.ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found or expired.")

    if request.action == "approve":
        gatekeeper.approve_ticket(request.ticket_id)
        result = gatekeeper.execute_ticket(request.ticket_id, vector_store)
        return {
            "status": "SUCCESS",
            "action": "APPROVED",
            "ticket_id": request.ticket_id,
            "execution_result": result
        }
    elif request.action == "reject":
        gatekeeper.reject_ticket(request.ticket_id)
        return {
            "status": "SUCCESS",
            "action": "REJECTED",
            "ticket_id": request.ticket_id,
            "message": "Mutating action rejected by user."
        }
    else:
        raise HTTPException(status_code=400, detail="Invalid action. Use 'approve' or 'reject'.")

@app.get("/api/reports")
def list_reports() -> List[Dict[str, Any]]:
    reports = []
    if REPORTS_DIR.exists():
        for r in REPORTS_DIR.glob("*.md"):
            reports.append({
                "filename": r.name,
                "size_bytes": r.stat().st_size,
                "modified": r.stat().st_mtime
            })
    return reports

# Frontend static files mounting
FRONTEND_DIR = BASE_DIR / "frontend"
if not FRONTEND_DIR.exists():
    FRONTEND_DIR.mkdir(parents=True, exist_ok=True)

app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

@app.get("/seats")
def serve_seat_page(event: str = "", city: str = "", event_id: str = "", schedule_id: str = ""):
    """The seat selection view. A link that only names the event leads to its seats, unless the event has several dates."""
    if event and not (event_id and schedule_id) and router.event_db.find_event_name(event[:200]):
        pages = find_seat_pages(event, city)
        if len(pages) == 1:
            return RedirectResponse(f"/seats?event_id={int(pages[0]['event_id'])}&schedule_id={int(pages[0]['schedule_id'])}")
    return serve_booking_page()

@app.get("/payment")
@app.get("/agent")
def serve_booking_page():
    """Serve the page that holds the seat selection, demo payment and Agent Mode views."""
    return FileResponse(FRONTEND_DIR / "index.html")
@app.get("/")
def serve_index():
    index_file = FRONTEND_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return JSONResponse({"message": "Agentic RAG Chatbot API is operational."})

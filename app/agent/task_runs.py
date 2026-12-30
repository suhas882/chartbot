"""Starts, follows, pauses, stops and resumes Agent Mode tasks. Each task runs on its own thread."""

import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from app.agent.found_events import about_events, spread
from app.agent.task_graph import MAX_SECONDS, RECURSION_LIMIT, TaskContext, TaskStopped, build_task_graph, first_state
from app.browser.session import BrowserError, BrowserSession, any_task, window_mode
from app.core.auth import agent_code
from app.core.cloud_llm import ModelUnavailable
from app.core.privacy import PIIScrubber
from app.mcp_client import discover

logger = logging.getLogger(__name__)

KEEP_FRAMES = 30
APPROVAL_SECONDS = 300  # an unanswered request must not keep the agent busy for everyone else
HANDOVER_SECONDS = 1800  # paying or signing in takes longer
KEEP_RUNS = 20  # saved tasks, oldest removed first
TASKS_PER_HOUR = int(os.getenv("AGENT_TASKS_PER_HOUR", "30"))
ACTIVE = {"running", "waiting_approval"}
BOOKING = re.compile(r"\b(?:book|buy|reserve|register|pay|payment|check\s?out|tickets?|seats?|order|cart)\b", re.IGNORECASE)
WAITING = {"approval": "Waiting for your approval", "control": "May the agent take control?", "yourself": "Your turn in the window",
           "payment": "Your turn: pay in the window", "finish": "The window is yours"}
IN_WINDOW = {"payment": "Your turn: pay here. The agent has stopped.", "yourself": "Your turn. Press “Done” in Chartbot when the agent can carry on.",
             "finish": "Your turn: the agent has stopped."}  # what the window says while the user is using it


class RunProblem(Exception):
    """A request that cannot be done right now, in words for the user."""


class CodeNeeded(RunProblem):
    """A task that only people with the access code may start."""


class TaskRun:
    def __init__(self, run_id: str, task: str, conversation_id: str):
        self.id, self.task, self.conversation_id = run_id, task, conversation_id
        self.status, self.activity = "running", "Understanding task"
        self.events: List[Dict[str, Any]] = []
        self.approval: Optional[Dict[str, Any]] = None
        self.frames: List[Dict[str, Any]] = []  # the newest pictures, only kept in memory
        self.picture_number, self.page_url = 0, ""
        self.window = False  # works in a visible window, so there is no need for pictures
        self.message = ""  # why it ended, if not normally
        self.stop, self.answered = threading.Event(), threading.Event()
        self.choice: Optional[bool] = None
        self.lock = threading.Lock()

    def report(self, kind: str, title: str, detail: str = "", ok: Optional[bool] = None, summary: str = "") -> None:
        with self.lock:
            self.events.append({"n": len(self.events) + 1, "time": time.time(), "kind": kind, "title": title, "detail": detail, "ok": ok,
                                "summary": summary, "frame": self.picture_number})
            if kind != "result":
                self.activity = title

    def show_picture(self, picture: Optional[bytes], url: str = "", caption: str = "", box: Optional[List[float]] = None) -> None:
        """Add a picture of the browser, with what is happening in it. Without a picture, the last one is used again."""
        with self.lock:
            last = self.frames[-1] if self.frames else None
            if picture is None and last is None or last and (last["caption"], last["box"], last["url"]) == (caption, box, url or last["url"]):
                return
            self.page_url = url or last["url"]
            self.picture_number += 1
            self.frames.append({"n": self.picture_number, "url": self.page_url, "caption": caption, "box": box, "picture": picture or last["picture"]})
            del self.frames[:-KEEP_FRAMES]

    def picture(self, number: int = 0) -> Optional[bytes]:
        """A picture by its number, or the newest one."""
        with self.lock:
            return next((f["picture"] for f in reversed(self.frames) if number in (0, f["n"])), None)


class TaskRunner:
    def __init__(self, clients: List[Any], database: Path):
        self.clients = clients
        self._connection = sqlite3.connect(database, check_same_thread=False)
        self._saver = SqliteSaver(self._connection)
        self._saver.setup()
        self.graph = build_task_graph(self._saver)
        self._runs: Dict[str, TaskRun] = {}
        self._started: List[float] = []
        self._lock = threading.Lock()

    @property
    def available(self) -> str:
        """Empty when Agent Mode can run, otherwise the reason it cannot."""
        if os.getenv("AGENT_MODE", "on").strip().lower() in ("off", "0", "false"):
            return "Agent Mode is switched off on this server."
        if not self.clients:
            return "Agent Mode needs an AI model. Set GROQ_API_KEY or GEMINI_API_KEY, or AGENT_PROVIDER=ollama."
        return ""

    # ---- Requests ----

    def start(self, task: str, conversation_id: str, own_url: str, any_website: bool = False) -> TaskRun:
        clean, _ = PIIScrubber.scrub(task.strip())
        last = next((r for r in reversed(self._runs.values()) if r.conversation_id == conversation_id and r.status == "completed"), None)
        previous = self.graph.get_state(_config(last.id)).values if last else {}
        background = f"{previous['task']}\nResult: {previous['answer']}" if previous.get("answer") else ""
        was_general = bool(previous.get("general"))
        general = (any_task() or bool(agent_code())) and not about_events(clean, before=not was_general if previous else None)
        if general and not any_task() and not any_website:
            raise CodeNeeded("This task is not about events, so it needs the access code. Event tasks work without one.")
        run = TaskRun(str(uuid4()), clean, conversation_id)
        self._launch(run, first_state(clean, background, previous.get("events") if was_general == general else None, general, window_mode()), own_url)
        return run

    def _launch(self, run: TaskRun, start: Any, own_url: str) -> None:
        with self._lock:
            if self.available:
                raise RunProblem(self.available)
            if any(r.status in ACTIVE for r in self._runs.values() if r is not run):
                raise RunProblem("The agent is already working on a task. Please wait for it to finish.")
            now = time.time()
            self._started = [t for t in self._started if t > now - 3600]
            if len(self._started) >= TASKS_PER_HOUR:
                raise RunProblem("The agent has reached its hourly task limit. Please try again later.")
            self._started.append(now)
            self._runs[run.id] = run
        self._forget_old()
        threading.Thread(target=self._work, args=(run, start, own_url), name="agent-task", daemon=True).start()

    def get(self, run_id: str) -> Optional[TaskRun]:
        """A task in memory, or one that was cut off by a restart and is still in the checkpoints."""
        if run_id in self._runs:
            return self._runs[run_id]
        saved = self.graph.get_state(_config(run_id))
        if not saved.values.get("task"):
            return None
        run = TaskRun(run_id, saved.values["task"], "")
        run.status = "interrupted" if saved.next else "completed"
        run.activity = "Task completed" if not saved.next else "Interrupted"
        for entry in saved.values.get("log", []):
            run.report("tool", entry["label"], "", None)
            run.report("result", "Verified" if entry["ok"] else "That didn’t work", entry["note"], entry["ok"])
        return self._runs.setdefault(run_id, run)

    def view(self, run: TaskRun, after: int = 0) -> Dict[str, Any]:
        status = run.status  # read first: once it says completed, the saved state holds the answer
        values = self.graph.get_state(_config(run.id)).values
        with run.lock:
            finished = status == "completed"
            return {
                "run_id": run.id, "task": run.task, "status": status, "activity": run.activity, "message": run.message,
                "events": run.events[after:], "approval": run.approval, "picture": run.picture_number, "page_url": run.page_url,
                "frames": [{k: v for k, v in f.items() if k != "picture"} for f in run.frames],
                "found": [{k: e.get(k) for k in ("name", "date", "price", "currency", "url", "details")} for e in spread(_new_events(values), 30)],
                "plan": values.get("plan", []), "current": values.get("current", 1), "answer": values.get("answer", "") if finished else "",
                "completed": bool(values.get("completed")) if finished else False, "warnings": values.get("warnings", []) if finished else [], "window": run.window, "general": bool(values.get("general")),
                "summary": _summary(values),
            }

    def answer(self, run: TaskRun, approval_id: str, approved: bool) -> None:
        with run.lock:
            if run.status != "waiting_approval" or not run.approval or run.approval["id"] != approval_id:
                raise RunProblem("That request was already answered or has expired.")
            run.choice, run.approval, run.status = approved, None, "running"
        run.answered.set()

    def stop(self, run: TaskRun) -> None:
        if run.status in ACTIVE:
            run.activity = "Stopping…"
            run.stop.set()
            run.answered.set()

    def resume(self, run: TaskRun, own_url: str) -> None:
        if run.status != "interrupted":
            raise RunProblem("Only an interrupted task can be resumed.")
        run.status, run.message = "running", ""
        run.stop.clear(), run.answered.clear()
        run.report("start", "Resuming the task", "Carrying on from the last saved step")
        try:
            self._launch(run, None, own_url)
        except RunProblem:
            run.status = "interrupted"
            raise

    # ---- The task's own thread ----

    def _work(self, run: TaskRun, start: Any, own_url: str) -> None:
        # A general task was let through by start(), so it may use any public website, also when it is resumed.
        general = (start or self.graph.get_state(_config(run.id)).values).get("general")
        browser = BrowserSession(own_url, [] if general else None)
        status, message = "failed", ""
        run.window = browser.window
        def stopped() -> bool:
            return run.stop.is_set() or browser.window_closed
        try:
            if browser.window:
                question = {"kind": "control", "title": run.task, "url": "", "details": "A new browser window opens on this computer. The agent moves, clicks and types "
                            "in it by itself, chooses tickets and seats, and stops at the payment page for you. It cannot reach your own tabs or accounts. "
                            "Press Stop or close the window to end it at any time."}
                if not self._wait_for_user(run, question, browser) or not run.choice:
                    status, message = "stopped", "You did not give the agent control, so nothing was opened."
                    return
                run.report("approval", "You gave the agent control", "It stops at the payment page", True)
            run.report("start", "Understanding task", run.task)
            mcp_tools = discover(own_url)
            if mcp_tools:
                run.report("note", f"Found {len(mcp_tools)} MCP tools", ", ".join(t.tool.name.removeprefix("mcp_") for t in mcp_tools), True)
            ctx = TaskContext(self.clients, browser, mcp_tools, run.report, run.show_picture, stopped, time.monotonic() + MAX_SECONDS)
            config = {**_config(run.id), "recursion_limit": RECURSION_LIMIT}
            request = start
            while True:
                pending = self.graph.get_state(config).interrupts if request is None else ()
                if not pending:
                    result = self.graph.invoke(request, config, context=ctx)
                    pending = result.get("__interrupt__") or ()
                if not pending:
                    break
                waited = time.monotonic()
                if not self._wait_for_user(run, pending[0].value, browser):
                    status, message = "interrupted", "No answer was given in time. You can resume the task and answer then."
                    return
                ctx.deadline += time.monotonic() - waited
                ctx.check_stop()
                request = Command(resume=run.choice)
            if browser.window and browser.is_open and not browser.handed_over and BOOKING.search(run.task):
                self._wait_for_user(run, {"kind": "finish", "title": "The agent got this far", "url": "", "details": f"{result.get('answer', '')[:600]}\n\n"
                                          "The window stays open, so you can carry on in it yourself."}, browser)
            status = "completed"
            run.report("done", "Task completed" if result.get("completed") else "Finished, but not everything could be done", ok=bool(result.get("completed")))
        except TaskStopped:
            status, message = "stopped", "You closed the window, so the task ended." if browser.window_closed else "You stopped this task. Nothing more was done."
            run.report("done", "Stopped", ok=False)
        except ModelUnavailable as e:
            logger.warning("Agent task stopped: %s", e)
            status, message = "interrupted", f"The AI model {e.reason}. You can resume the task from here {'then' if e.retry_after > 90 else 'in a moment'}."
        except BrowserError as e:
            message = str(e)
        except Exception:
            logger.exception("Agent task failed")
            message = "Something went wrong while running this task."
        finally:
            browser.close()
            with run.lock:
                run.approval, run.message = None, message
                if status in ("failed", "interrupted"):
                    run.activity = "Interrupted" if status == "interrupted" else "Failed"
                run.status = status

    @staticmethod
    def _wait_for_user(run: TaskRun, question: Dict[str, Any], browser: BrowserSession) -> bool:
        kind = question.setdefault("kind", "approval") if isinstance(question, dict) else "approval"
        if browser.window and kind in IN_WINDOW:
            if not browser.is_open:  # carrying on after a restart
                browser.navigate(question["url"])
            browser.hand_over(IN_WINDOW[kind])
        with run.lock:
            run.answered.clear()
            run.choice = None
            run.approval = {"id": uuid4().hex, **question}
            run.status, run.activity = "waiting_approval", WAITING[kind]
        if run.stop.is_set():
            return True
        run.report("wait", WAITING[kind], question["title"])
        end = time.monotonic() + (HANDOVER_SECONDS if kind in IN_WINDOW else APPROVAL_SECONDS)
        in_window = browser.window and browser.is_open
        while not run.answered.wait(0.05 if in_window else APPROVAL_SECONDS):
            if time.monotonic() >= end:
                return False
            if in_window and not browser.idle(0.3):
                with run.lock:
                    if run.approval:  # the window was closed instead of answering
                        run.approval, run.status = None, "running"
                        run.choice = kind in ("payment", "finish")
                        if not run.choice:
                            run.stop.set()
                break
        if kind == "yourself":
            browser.take_back()
        return True

    def _forget_old(self) -> None:
        with self._saver.cursor(transaction=False) as cursor:
            rows = cursor.execute("SELECT thread_id, MAX(checkpoint_id) FROM checkpoints GROUP BY thread_id ORDER BY 2 DESC").fetchall()
        for thread_id, _ in rows[KEEP_RUNS:]:
            if thread_id not in self._runs or self._runs[thread_id].status not in ACTIVE:
                self._saver.delete_thread(thread_id)
                self._runs.pop(thread_id, None)


def _config(run_id: str) -> Dict[str, Any]:
    return {"configurable": {"thread_id": run_id}}


def _new_events(values: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Events found in this task, without those remembered from the one before."""
    return values.get("events", [])[values.get("earlier_events", 0):]


def _summary(values: Dict[str, Any]) -> Dict[str, Any]:
    log = values.get("log", [])
    sites = dict.fromkeys(u.split("/")[2] for e in log if e["ok"] for u in e["note"][:250].split() if u.count("/") > 2 and u.startswith("http") and e["label"].startswith("Opening "))
    return {"actions": len(log), "worked": sum(e["ok"] for e in log), "sites": list(sites), "events_found": len(_new_events(values)),
            "approved": [a["title"] for a in values.get("approvals", []) if a["choice"] == "approved"],
            "rejected": [a["title"] for a in values.get("approvals", []) if a["choice"] == "rejected"]}

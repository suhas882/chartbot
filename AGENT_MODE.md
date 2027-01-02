# Agent Mode

Give Chartbot a task in plain words. It makes a plan, works through it in a real browser, checks each action, asks you before
anything with consequences, and finishes with a checked answer. Open it from **Agent Mode** in the sidebar, or at `/agent`.

It is an addition to the chat: the Planner and Booking chat agents (`app/agent/graph.py`) work as before, and both share the same
model connection, price check and wording check.

## Architecture

```mermaid
graph TD
    UI["/agent page<br>frontend/agent.js"] -->|"start, stop, approve, resume"| API["FastAPI<br>app/main.py"]
    API --> Runs["Task runner<br>app/agent/task_runs.py"]
    Runs --> Graph["LangGraph workflow<br>app/agent/task_graph.py"]
    Graph <-->|"every step saved"| DB[("Checkpoints<br>data/agent_runs.db")]
    Graph -->|"LangChain tool calling"| LLM["Groq, Gemini or Ollama<br>app/core/cloud_llm.py"]
    Graph --> Tools["LangChain tools<br>app/agent/task_tools.py"]
    Tools --> Rules["Approval rules<br>app/browser/safety.py"]
    Tools --> Browser["Playwright browser<br>app/browser/session.py"]
    Tools --> Events["Compare and budget<br>app/agent/found_events.py"]
    Tools --> Client["MCP client<br>app/mcp_client.py"]
    Browser --> Proxy["Address filter<br>app/browser/proxy.py"] --> Web["Public websites"]
    Client -->|"list tools, call tools"| Server["MCP server /mcp<br>app/mcp_server.py"]
```

## The LangGraph workflow

```mermaid
graph LR
    S([Task]) --> planner --> observe --> handover --> reason
    reason -->|tool chosen| approve --> act --> verify --> planner
    reason -->|finished| review
    review -->|needs correction| planner
    review --> E([Final answer])
```

| Node | What it does |
| :--- | :--- |
| `planner` | Turns the task into 2 to 7 steps. It makes a new plan after three failures in a row, at most twice |
| `handover` | Only in a window: ends the work at a payment page and leaves it to the user |
| `observe` | Reads the page: visible text, usable elements by role and name, and a screenshot. Collects events that the page publishes as schema.org data |
| `reason` | The model picks one tool, from those that can work right now. A tool that fails twice in a row is withheld for a while |
| `approve` | Pauses with LangGraph's `interrupt()` when the action needs your permission |
| `act` | Runs the tool |
| `verify` | Compares the page before and after: address, text, field values and screenshot. A click that changed nothing counts as a failure |
| `review` | Checks the final answer: prices and links must have been seen, nothing over the budget may be recommended, and it may only say something was booked if an approved action worked. It sends the answer back once, then marks whatever is still unproven |

The shared state (`TaskState`) holds the plan, current step, page, chosen tool, result, history, collected events, approvals and limits.
A task ends after 24 tool choices or 10 minutes, not counting time spent waiting for you.

**Memory.** A SQLite checkpointer saves the state after every node. If the server restarts or the AI is unavailable, the page offers
**Resume task**, which continues from the last saved step. The next task in the same tab knows the last result and its events. The 20
newest tasks are kept. Emails and phone numbers are removed from a task before it is saved or sent to a model, and screenshots are never saved.

## LangChain tool calling

Each tool is a LangChain `StructuredTool` with a Pydantic input schema. `TeamChatModel.bind_tools()` sends the schemas to the model,
the model answers with a tool call, and LangChain checks the inputs before the tool runs. Errors go back to the model as results.

| Tool | Purpose |
| :--- | :--- |
| `browser_navigate`, `browser_read_page`, `browser_click`, `browser_type`, `browser_scroll` | Use web pages |
| `browser_screenshot` | Takes a picture. With a Gemini key, Gemini also describes it |
| `extract_event_details` | Opens chosen events' own pages to find missing prices. On pages without schema.org data, the model reads the text, and every name, date and price is checked against the page |
| `compare_events`, `calculate_budget` | Rank events and add up costs in code, not by the model |
| `verify_action` | Checks that expected words are on the page |
| `request_human_approval` | Lets the model ask you something |
| `mcp_…` | Tools found on MCP servers |
| `make_plan`, `finish_task` | Structured plan and final answer |

A price of 0 in a website's data counts as free only if the site also says the event is free, because many sites write 0 when no price
was given.

## Browser

Playwright drives headless Chromium. Elements get a number, with the role and name that assistive technology would use, so there are no
selectors written for particular websites. Before a click, the element is checked again: if its name or link has changed since you
approved it, nothing is pressed. Failed page loads are tried twice.

**Limits that protect you and the server**

- Agent Mode is open to every visitor, so all browser traffic goes through a filter that only connects to public addresses. This also covers redirects and names that point to private addresses.
- On a public server the agent keeps to a list of event websites, unless you change it.
- One task at a time, and 30 tasks per hour.
- API keys are not passed to the browser. Downloads are off.
- When memory runs low, the browser restarts before the next page and keeps its cookies. It does not open at all when there is too little.

**What you see.** The button or field the agent is about to use is outlined in the picture, with a caption. Each step shows its reason and
its result in one sentence, and the events found so far are listed under the picture. The arrows go back through the last 30 pictures.

## In a window on your computer

`start_agent_window.bat` starts Chartbot with `AGENT_WINDOW=on`. Instead of showing pictures, the agent then works in a real Chrome or
Edge window:

1. **It asks first.** Nothing opens until you press **Allow and start**.
2. **It does the steps.** A pointer shows where it clicks and what it types. Buttons that lead towards the payment, such as "Get tickets"
   or "Continue to payment", need no further question. Sending a form, registering, confirming or sending a message still does.
3. **You pay.** At a payment button or card field the agent stops. From then on it neither reads the page nor takes pictures of it.

If a website needs you to sign in, you do that part in the window and the agent carries on. Pressing **Stop** or closing the window ends
the task. The window has an empty profile, so your own tabs and accounts stay out of reach.

When a task is done the window stays open for up to 30 minutes. A small search bar over the website takes the next
task and shows the last answer on request. The website itself cannot reach the bar. In the bar you choose
**About this** (a question about the last answer or the open page) or **New task** (the last one is left behind). The task starts right away in the same window and remembers the last answer. A task started on Chartbot's page opens a new window and
closes the waiting one. After a payment the window closes when you say you are finished.

Payment pages are recognised by English button names and card fields. Fields inside another website's frame cannot be seen, so there the
agent may stop earlier. A public server never opens a window, even with this setting.

### Any task, not only events

In this window the agent also takes other website tasks, such as "Find three laptops under ₹60,000 and compare them". Tasks that mention
events, seats or Chartbot work as before. For the others it:

- opens a website you name, a well-known one, or a DuckDuckGo search
- collects products, jobs and similar things. A name must be on the page, and a price must stand between that name and the next one
- takes notes, so that facts from one page are still there on the next. A note with numbers that are not on the page is refused
- follows the same rules for buying, sending and signing in

In the window it needs no code, and `BROWSER_ALLOWED_SITES` switches it off. It works in the browser only, not with files or other
programs, and some websites block automated browsers.

### Any task on a public server

Set `AGENT_ACCESS_CODE` (at least 8 characters) on the server. Agent Mode then shows a field for the code. With the right code a task that is
not about events may use any public website. Without it, only event tasks run, on the event websites. Leave the variable out to keep general
tasks off. The code keeps strangers from using up your AI allowance and your server, so share it only with people you trust.

You follow the task in the pictures on the page, since a server cannot open a window on your computer. Web search engines refuse hidden
browsers, so there the agent goes straight to a website and uses that site's own search. Signing in and paying are not possible there.

## Approval

Fixed rules in `app/browser/safety.py` decide, not the model:

| Always asks | Never done |
| :--- | :--- |
| Book, buy, reserve, register, confirm, submit, send, subscribe, accept, delete and similar buttons | Typing passwords, codes, card, bank or ID details |
| Forms that are not a search | Signing in to accounts |
| Buttons without a readable name | Paying on other websites |
| MCP tools that are not marked read-only | Getting past a CAPTCHA: the agent uses another website |

As a second safeguard, the browser stops any page from submitting a form by itself without your approval. These rules recognise English
button names, so watch more closely on websites in other languages. An approval covers one action only, and expires after 5 minutes.
The demo payment on Chartbot's own page can be approved, because it takes no money.

## MCP

The agent is a real MCP client. At the start of each task it connects to this app's own server at `/mcp`, asks which tools it has and
offers them to the model. Set `MCP_SERVER_URLS` to add other Streamable HTTP servers, separated by commas.

## Run it on your computer

```powershell
pip install -r requirements.txt
```
```powershell
python -m playwright install --only-shell chromium
```

Set a key in the same terminal, without writing it into any file, then start the app:

```powershell
$env:GROQ_API_KEY = Read-Host "Groq key"
```
```powershell
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

To watch the agent in a real window, double-click `start_agent_window.bat` instead. It asks for the key and opens the page.

Open http://127.0.0.1:8000/agent. A local model works too, with `AGENT_PROVIDER=ollama` and `LLM_MODEL` set to one that supports tools,
but small models are slow and often choose badly.

## Deploy to Render

The Dockerfile installs Chromium and its system libraries, so a normal deploy is enough.

- **Memory:** on Windows, the app used about 180 MB and the browser about 220 MB more. Heavy sites needed over 500 MB, which restarted a 512 MB instance in a live test. Below 1 GB, other websites are therefore opened without their scripts and images, which needs about 120 MB for the pages. Their events, text and links still work, but menus and filters that need scripts do not. Use 1 GB or more for complete pages.
- **Storage:** checkpoints are lost on each deploy unless `/app/data` is on a persistent disk.
- **Groq's free limits** are per minute. The agent waits and shows that it is waiting. A Gemini key as backup makes tasks faster.

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `AGENT_MODE` | `on` | `off` hides Agent Mode's tasks from visitors |
| `BROWSER_ALLOWED_SITES` | event websites on a public server, any public website on your computer | Websites the agent may open, such as `allevents.in,eventbrite.*`. `*` allows all, but then any visitor can send your server to any website |
| `AGENT_TASKS_PER_HOUR` | `30` | Limit for all visitors together |
| `AGENT_MAX_MINUTES` | `10` | Time limit of one task. Slow local models may need more |
| `BROWSER_LIGHT` | `auto` | `on` loads other websites without their scripts and images, `off` loads everything. `auto` means on below 1 GB of memory |
| `AGENT_MIN_FREE_MB` | `240` for light pages, `300` for complete ones | Free memory needed to open the browser |
| `MCP_SERVER_URLS` | none | More MCP servers |

## Tests

```powershell
pip install -r requirements-dev.txt
```
```powershell
python -m pytest
```

`tests/test_browser.py` covers the browser, the address filter and the approval rules. `tests/test_task_agent.py` covers planning, routes,
tools, retries, approvals, stopping, resuming, MCP and the API. They use real Chromium pages, a small local website and the app's own
seat and payment pages. The model's choices are scripted there so that results repeat; they are not evidence of how a real model behaves.

**Real run.** On 30 December 2026 the example task below ran to the end on allevents.in with the small local model `qwen2.5:3b`, in 13
minutes without a graphics card. It planned, collected 15 events, looked up prices, compared them and answered with real dates and links.
The review rejected an invented price of ₹8,000 on the way. The model's choices were still weak: it repeated steps, and two of its three
suggestions had no published price. The app now points that out. Agent Mode has not yet been run with Groq or Gemini.

## Demonstration

Use a Groq key: small local models are too slow and unreliable for a live demo. Try both parts yourself beforehand, because real
websites change.

**Part 1: research on a real website.** Open `/agent` and enter:

> Find upcoming AI events in Chennai, compare their dates and prices, identify the best options within ₹5,000, and prepare an event plan.

Point out the plan, the live browser picture, each step with its check, and the links in the final answer. Many event pages publish no
price. The agent should then say "price not shown" and must not guess one.

**Part 2: approval.** Enter:

> Open Chartbot's own seat page at /seats?event_id=2&schedule_id=3, choose one seat and continue to payment.

The agent pauses before the button that holds the seat. Press **Reject** once and see that nothing is held, then run it again and
approve. The payment on this page is a demo, and no money moves.

**Part 3: control.** Start any task and press **Stop**. For recovery, restart the server during a task, reload the page and press
**Resume task**.

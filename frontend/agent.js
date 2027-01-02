// Agent Mode (/agent): starts a browser task, follows it live and lets the user approve, reject, stop or resume it.
document.addEventListener("DOMContentLoaded", () => {
  if (location.pathname !== "/agent") return;
  const $ = (id) => document.getElementById(id);
  const make = (tag, className = "", text = "") => { const node = document.createElement(tag); node.className = className; node.textContent = text; return node; };
  const SAVED = "chartbot-agent-run", CONVERSATION = "chartbot-agent-conversation", CODE = "chartbot-agent-code";
  const LABELS = { running: "Working", waiting_approval: "Needs you", completed: "Done", stopped: "Stopped", failed: "Failed", interrupted: "Paused" };
  let photos = true;
  const form = $("agentForm"), input = $("agentTask"), startBtn = $("agentStart"), stopBtn = $("agentStop");
  let runId = "", seen = 0, timer = 0, misses = 0, shownApproval = "";
  let frames = [], at = -1, live = true, player = 0, running = false; // pictures received, the one on screen, and whether it follows the agent

  $("conversation").classList.add("hidden"); document.querySelector(".composer-area").classList.add("hidden"); $("agentPage").classList.remove("hidden");
  document.querySelector(".crumb").lastChild.textContent = " Agent Mode"; $("agentNav").setAttribute("aria-current", "page");

  async function api(path, body, headers = {}) {
    const response = await fetch(`/api/agent/runs${path}`, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(body) });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw Object.assign(new Error(typeof data.detail === "string" ? data.detail : "Something went wrong. Please try again."), { status: response.status });
    return data;
  }
  function conversationId() {
    let id = sessionStorage.getItem(CONVERSATION);
    if (!id) { id = window.chartbot.newId(); sessionStorage.setItem(CONVERSATION, id); }
    return id;
  }
  function setBusy(busy) { startBtn.disabled = busy; input.disabled = busy; stopBtn.classList.toggle("hidden", !busy); stopBtn.disabled = false; }

  function reset() {
    clearTimeout(timer); clearTimeout(player); player = 0; frames = []; at = -1; live = true; seen = 0; misses = 0; shownApproval = "";
    $("agentSteps").replaceChildren(); $("agentPlan").replaceChildren(); $("agentApproval").replaceChildren(); $("agentResult").replaceChildren();
    $("agentResult").classList.add("hidden"); $("agentShot").classList.add("hidden"); $("agentShotEmpty").classList.remove("hidden");
    for (const id of ["agentMark", "agentCaptionBar", "agentPhotos", "agentFound"]) $(id).classList.add("hidden");
    $("agentLast").textContent = "";
    $("agentUrl").textContent = "No page open"; $("agentError").textContent = ""; $("agentLive").classList.remove("hidden"); $("agentIntro").classList.add("hidden");
  }

  // ---- Browser pictures ----
  // Each picture stays long enough to be seen, even when the agent is faster.
  function draw(index) {
    const frame = frames[index]; if (!frame) return;
    at = index;
    const image = new Image(), src = `/api/agent/runs/${runId}/screenshot?n=${frame.n}`;
    image.onload = () => {
      if (frames[at] !== frame) return;
      const mark = $("agentMark");
      $("agentShot").src = src; $("agentShot").alt = `The agent’s browser: ${frame.caption}`; $("agentShot").classList.remove("hidden"); $("agentShotEmpty").classList.add("hidden");
      mark.classList.toggle("hidden", !frame.box);
      if (frame.box) ["left", "top", "width", "height"].forEach((side, i) => { mark.style[side] = `${frame.box[i] * 100}%`; });
      $("agentUrl").textContent = frame.url; $("agentCaption").textContent = frame.caption;
    };
    image.src = src;
    $("agentCaptionBar").classList.remove("hidden"); $("agentPhotos").classList.toggle("hidden", photos);
    count();
  }
  // The agent works in a real window on this computer, so this page only says what is going on.
  function showWindow(run) {
    $("agentShotEmpty").textContent = run.window_open ? "The window is still open. Type your next task there, or here." : !running ? "The agent’s window is closed." : run.page_url ? "Watch the browser window that opened on this computer." : "A browser window opens on this computer once you allow it.";
    $("agentShotEmpty").parentElement.classList.add("in-window");
    $("agentUrl").textContent = run.page_url || "No page open";
  }
  function count() {
    $("agentCount").textContent = `${at + 1} of ${frames.length}`; $("agentPrev").disabled = at <= 0; $("agentNext").disabled = at >= frames.length - 1;
  }
  function play() {
    player = 0;
    if (!live || at >= frames.length - 1) return;
    draw(running ? at + 1 : frames.length - 1);
    player = setTimeout(play, frames.length - at > 5 ? 600 : 1400);
  }
  function addFrames(list) {
    const last = frames.length ? frames[frames.length - 1].n : 0, fresh = list.filter(f => f.n > last);
    if (!fresh.length) return;
    if (!frames.length && fresh.length > 3) at = fresh.length - 2; // reconnected to a running task: start at the present
    frames.push(...fresh); count(); if (!player) play();
  }
  function browse(step) { live = at + step >= frames.length - 1; draw(Math.min(Math.max(at + step, 0), frames.length - 1)); if (live && !player) play(); }
  function showFound(run) {
    const total = run.summary.events_found; $("agentFound").classList.toggle("hidden", !total); if (!total) return;
    $("agentFoundTitle").textContent = `${total} ${run.general ? "item" : "event"}${total === 1 ? "" : "s"} found so far`;
    $("agentFoundList").replaceChildren(...run.found.map(e => {
      const item = make("li"), link = make(/^https?:/.test(e.url || "") ? "a" : "span", "", e.name);
      if (link.href !== undefined) { link.href = e.url; link.target = "_blank"; link.rel = "noopener"; }
      item.append(link, make("small", "", `${run.general ? [e.details?.slice(0, 60), e.date].filter(Boolean).map(t => `${t} · `).join("") : `${e.date || "date not shown"} · `}${e.price == null ? "price not shown" : e.price === 0 ? "free" : e.currency === "INR" ? `₹${e.price.toLocaleString("en-IN")}` : `${e.price} ${e.currency}`}`));
      return item;
    }));
  }

  // ---- Progress ----
  function addEvent(event) {
    const list = $("agentSteps");
    if (event.kind === "result") { // the outcome belongs to the action above it
      const last = [...list.children].reverse().find(item => item.dataset.kind === "tool" || item.dataset.kind === "review");
      if (last && !last.dataset.ok) {
        last.dataset.ok = event.ok ? "yes" : "no"; last.querySelector("i").textContent = event.ok ? "✓" : "!";
        if (event.summary) last.querySelector("div").append(make("p", "agent-outcome", event.summary));
        const more = make("details"); more.append(make("summary", "", event.ok ? "Checked. Show details" : "Show details"), make("pre", "", event.detail)); last.querySelector("div").append(more);
        $("agentLast").textContent = `Last step: ${last.querySelector("strong").textContent}${event.summary ? ` → ${event.summary}` : ""}`;
        return;
      }
    }
    if (event.kind === "plan" && event.title === "Creating execution plan" || event.kind === "think" || event.kind === "wait" && list.lastElementChild?.dataset.kind === "wait" && list.lastElementChild.querySelector("strong").textContent === event.title) return;
    const item = make("li"); item.dataset.kind = event.kind;
    if (event.ok !== null) item.dataset.ok = event.ok ? "yes" : "no";
    const body = make("div"); body.append(make("strong", "", event.title));
    if (event.detail && event.detail !== event.title && event.kind !== "plan_ready") body.append(make("small", "", event.detail));
    item.append(make("i", "", event.ok === true ? "✓" : event.ok === false ? "!" : event.kind === "wait" ? "…" : "•"), body,
      make("time", "", new Date(event.time * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })));
    const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
    list.append(item); if (atEnd) list.scrollTop = list.scrollHeight;
  }
  function showPlan(plan, current, status) {
    $("agentPlan").replaceChildren(...plan.map((step, i) => {
      const item = make("li", "", step), done = i + 1 < current;
      item.className = done ? "done" : i + 1 === current && status !== "completed" ? "now" : ""; return item;
    }));
  }
  // What each kind of question is called. "control", "yourself" and "payment" only come up when the agent works in a window.
  const ASKS = {
    approval: ["Allow this action?", "Approve", "Reject"], control: ["Let the agent take control of a browser window?", "Allow and start", "Don’t allow"],
    yourself: ["Your turn: please do this yourself", "Done, carry on", "Skip this"], payment: ["Your turn: the payment page is open", "I’m finished, close the window", "I won’t pay, close it"],
  };
  function showApproval(approval) {
    if ((approval?.id || "") === shownApproval) return;
    shownApproval = approval?.id || "";
    const box = $("agentApproval"); box.replaceChildren();
    if (!approval) return;
    const [heading, yes, no] = ASKS[approval.kind] || ASKS.approval;
    const card = make("div", "approval-card"), buttons = make("div", "approval-actions"), status = make("p", "approval-status"); status.setAttribute("role", "status");
    card.append(make("strong", "", heading), make("p", "approval-what", approval.title), ...approval.details.split(/\n+/).filter(Boolean).map(text => make("p", "", text)));
    if (approval.url) card.append(make("p", "approval-url", `On ${approval.url}`));
    for (const [label, approve] of [[yes, true], [no, false]].filter(([text]) => text)) {
      const button = make("button", approve ? "approve" : "reject", label); button.type = "button";
      button.addEventListener("click", async () => {
        buttons.querySelectorAll("button").forEach(b => { b.disabled = true; });
        try { await api(`/${runId}/approval`, { approval_id: approval.id, approve }); status.textContent = approval.kind && approval.kind !== "approval" ? "" : approve ? "Approved." : "Rejected."; follow(); }
        catch (error) { status.textContent = error.message; if (!error.status) buttons.querySelectorAll("button").forEach(b => { b.disabled = false; }); }
      });
      buttons.append(button);
    }
    card.append(buttons, status); box.append(card); card.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
  function showResult(run) {
    const box = $("agentResult"); box.replaceChildren(); box.classList.remove("hidden");
    const s = run.summary, title = run.status === "completed" ? (run.completed ? "Task completed" : "Finished, with something missing") : LABELS[run.status];
    box.append(make("strong", "agent-result-title", title));
    if (run.message) box.append(make("p", "agent-notice", run.message));
    if (run.answer) { const body = make("div", "message-body"); body.innerHTML = window.chartbot.renderAnswer(run.answer); body.querySelectorAll("a").forEach(a => { a.target = "_blank"; }); box.append(body); }
    for (const warning of run.warnings) box.append(make("p", "agent-notice", `Please double-check: ${warning}`));
    const facts = [`${s.worked} of ${s.actions} actions worked`, `${s.events_found} ${run.general ? "items" : "events"} collected`, s.sites.length && `Sites: ${s.sites.join(", ")}`,
      s.approved.length && `You approved: ${s.approved.join("; ")}`, s.rejected.length && `You rejected: ${s.rejected.join("; ")}`].filter(Boolean);
    const list = make("ul", "agent-facts"); list.append(...facts.map(f => make("li", "", f))); box.append(list);
    if (run.status === "interrupted") {
      if (!run.message) box.append(make("p", "", "This task was cut off. It can continue from its last saved step."));
      const button = make("button", "pay-btn", "Resume task"); button.type = "button";
      button.addEventListener("click", async () => { button.disabled = true; try { await api(`/${runId}/resume`, {}); box.classList.add("hidden"); setBusy(true); follow(); } catch (error) { $("agentError").textContent = error.message; button.disabled = false; } });
      box.append(button);
    }
  }
  function show(run) {
    run.events.forEach(addEvent); seen += run.events.length;
    $("agentStatus").textContent = LABELS[run.status]; $("agentStatus").dataset.status = run.status; $("agentActivity").textContent = run.activity;
    $("agentTaskShown").textContent = `${run.follow_up ? "About the last result: " : ""}${run.task}`;
    showPlan(run.plan, run.current, run.status); showApproval(run.approval);
    running = run.status === "running" || run.status === "waiting_approval"; if (run.window) showWindow(run); else addFrames(run.frames); showFound(run);
    if (!running) $("agentLast").textContent = "";
  }
  async function follow() {
    clearTimeout(timer);
    const id = runId;
    try {
      const run = await api(`/${id}?after=${seen}`);
      if (id !== runId) return;
      misses = 0; show(run);
      if (run.status === "running" || run.status === "waiting_approval") { setBusy(true); timer = setTimeout(follow, 900); }
      else if (run.next_run) { reset(); runId = run.next_run; sessionStorage.setItem(SAVED, runId); input.value = ""; follow(); } // given in the window
      else {
        setBusy(false); if ($("agentResult").classList.contains("hidden")) showResult(run);
        if (run.window_open) timer = setTimeout(follow, 1500); // the next task may come from there
      }
    } catch (error) {
      if (id !== runId) return;
      if (error.status === 404) { sessionStorage.removeItem(SAVED); setBusy(false); $("agentError").textContent = "This task is no longer on the server. Please start it again."; $("agentActivity").textContent = "Not running"; return; }
      if (++misses > 20) { setBusy(false); $("agentError").textContent = "Lost the connection to the server. Reload this page to reconnect."; return; }
      timer = setTimeout(follow, 2500);
    }
  }

  // ---- Controls ----
  $("agentPrev").addEventListener("click", () => browse(-1)); $("agentNext").addEventListener("click", () => browse(1));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const task = input.value.trim(); if (task.length < 3 || startBtn.disabled) return;
    const code = $("agentCodeBox").classList.contains("hidden") ? "" : $("agentCode").value.trim();
    setBusy(true); $("agentError").textContent = "";
    try {
      const run = await api("", { task, conversation_id: conversationId() }, code ? { "X-Agent-Code": code } : {});
      if (code) sessionStorage.setItem(CODE, code);
      reset(); runId = run.run_id; sessionStorage.setItem(SAVED, runId); $("agentTaskShown").textContent = run.task; follow();
    } catch (error) {
      setBusy(false); $("agentError").textContent = error.message;
      if (error.status === 401) { sessionStorage.removeItem(CODE); $("agentCode").focus(); }
    }
  });
  input.addEventListener("keydown", (event) => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); form.requestSubmit(); } });
  stopBtn.addEventListener("click", async () => { stopBtn.disabled = true; $("agentActivity").textContent = "Stopping…"; try { await api(`/${runId}/stop`, {}); } catch (error) { $("agentError").textContent = error.message; stopBtn.disabled = false; } });
  document.querySelectorAll("[data-task]").forEach(button => button.addEventListener("click", () => { input.value = button.dataset.task; input.focus(); }));

  fetch("/api/health").then(r => r.json()).then(health => { photos = health.agent_mode?.photos !== false; if (health.agent_mode?.window) $("agentIntro").querySelector(".welcome-copy").textContent = "It asks for control, opens a browser window on this computer and does the steps while you watch. At the payment page it stops, and you take over."; if (!health.agent_mode?.available) { startBtn.disabled = true; $("agentError").textContent = health.agent_mode?.reason || ""; } }).catch(() => {});
  // In a window on the user's own computer the agent takes any website task. On a public server that needs the access code.
  fetch("/api/health").then(r => r.json()).then(health => {
    const locked = Boolean(health.agent_mode?.access_code);
    if (!health.agent_mode?.any_task && !locked) return;
    if (locked) { $("agentCodeBox").classList.remove("hidden"); $("agentCode").value = sessionStorage.getItem(CODE) || ""; }
    input.placeholder = "Describe any task that can be done on a website…";
    for (const [name, task] of [["Compare laptops under ₹60,000", "Find three laptops under ₹60,000, compare their prices and main features, and recommend one."],
      ["Research a topic", "Read the Wikipedia pages about solar power and wind power in India and tell me which has more installed capacity."],
      ["Find internships", "Find three data science internships in India and list the company, stipend and link of each."]]) {
      const button = make("button", "", name); button.type = "button"; button.addEventListener("click", () => { input.value = task; input.focus(); });
      document.querySelector(".agent-examples").append(button);
    }
  }).catch(() => {});
  const saved = sessionStorage.getItem(SAVED);
  if (saved) { reset(); runId = saved; api(`/${saved}`).then(run => { $("agentTaskShown").textContent = run.task; }).catch(() => {}); follow(); }
});

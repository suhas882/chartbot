document.addEventListener("DOMContentLoaded", () => {
  const $ = (id) => document.getElementById(id);
  const form = $("chatForm"), input = $("userInput"), send = $("sendBtn");
  const messages = $("messagesList"), welcome = $("welcomeHero"), eventList = $("eventList");
  const conversation = $("conversation"), scrollLatestBtn = $("scrollLatestBtn");
  const sidebar = $("sidebar"), statusTitle = $("statusTitle"), modelLabel = $("activeModel");
  const createConversationId = () => window.crypto?.randomUUID?.() || "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, c => { const r = Math.random() * 16 | 0; return (c === "x" ? r : (r & 3 | 8)).toString(16); });
  let conversationId = createConversationId(), chatEpoch = 0, activeRequest = null;
  const demoSeatRoutes = {"ai-summit-2027-bengaluru":[1,1],"ai-summit-2027-hyderabad":[1,2],"neon-nights-jazz-mumbai":[2,3],"cyber-defense-expo-delhi":[3,4],"world-symphony-gala-chennai":[4,5],"culinary-wine-expo-goa":[5,6]};
  const escapeHTML = (value) => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

  // The seat and payment pages hide the chat, so questions asked there continue on the chat page.
  const onChatPage = location.pathname === "/", NEXT_QUESTION = "chartbot-next-question";

  function isNearLatest() { return conversation.scrollHeight - conversation.scrollTop - conversation.clientHeight < 96; }
  function updateScrollControl() { scrollLatestBtn.classList.toggle("hidden", messages.childElementCount < 2 || isNearLatest()); }
  function scrollConversationToLatest() { requestAnimationFrame(() => { conversation.scrollTo({ top: conversation.scrollHeight, behavior: "smooth" }); updateScrollControl(); }); }
  conversation.addEventListener("scroll", updateScrollControl, { passive: true });
  scrollLatestBtn.addEventListener("click", scrollConversationToLatest);

  function renderAnswer(text) {
    // Route demo-only ticket URLs into this prototype’s local seat view.
    text = String(text ?? "").replace(/https?:\/\/events\.example\.com\/([^/\s)]+)\/(?:tickets|seats|register|seat-map)/gi, (url, slug) => {
      const target = demoSeatRoutes[slug.toLowerCase()];
      return target ? `/seats?event_id=${target[0]}&schedule_id=${target[1]}` : url;
    });
    let safe = escapeHTML(text);
    safe = safe.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+|\/seats\?[^\s)]+)\)/g, '<a class="chat-event-link" href="$2" target="_self" rel="noopener noreferrer">$1 ↗</a>');
    safe = safe.replace(/(^|[\s>])(https?:\/\/[^\s<]+)/g, '$1<a class="chat-event-link" href="$2" target="_blank" rel="noopener noreferrer">$2</a>');
    safe = safe.replace(/\*\*(.*?)\*\*/g, "<strong>$1</strong>").replace(/`([^`]+)`/g,"<code>$1</code>").replace(/^#{1,4}\s+(.+)$/gm,"<strong>$1</strong>");
    return safe.split(/\n{2,}/).map(renderBlock).join("");
  }
  // Groups neighbouring lines of the same kind, so a list or table can follow a line of text.
  function renderBlock(block) {
    const kindOf = line => /^\s*[-•*]\s+/.test(line) ? "list" : /^\s*\|.*\|\s*$/.test(line) ? "table" : "text";
    const groups = [];
    block.split("\n").filter(line => line.trim()).forEach(line => {
      const kind = kindOf(line), last = groups[groups.length - 1];
      if (last?.kind === kind) last.lines.push(line); else groups.push({ kind, lines: [line] });
    });
    return groups.map(({ kind, lines }) => {
      if (kind === "list") return "<ul>" + lines.map(line => `<li>${line.replace(/^\s*[-•*]\s+/,"")}</li>`).join("") + "</ul>";
      if (kind === "table") return renderTable(lines);
      return `<p>${lines.join("<br>")}</p>`;
    }).join("");
  }
  function renderTable(lines) {
    const rows = lines.map(line => line.trim().slice(1, -1).split("|").map(cell => cell.trim()));
    const isRule = row => row.every(cell => /^:?[-‐‑–]+:?$/.test(cell));
    const hasHead = rows.length > 1 && isRule(rows[1]);
    const html = (row, tag) => "<tr>" + row.map(cell => `<${tag}>${cell}</${tag}>`).join("") + "</tr>";
    const body = rows.slice(hasHead ? 2 : 0).filter(row => !isRule(row)).map(row => html(row, "td")).join("");
    return `<div class="table-wrap"><table>${hasHead ? `<thead>${html(rows[0], "th")}</thead>` : ""}<tbody>${body}</tbody></table></div>`;
  }
  window.chartbot = { renderAnswer, newId: createConversationId }; // shared with Agent Mode
  function addMessage(role, text, loading = false) {
    const row = document.createElement("article"); row.className = `message ${role}-msg`;
    const avatar = role === "user" ? "Y" : "✳";
    row.innerHTML = `<div class="message-avatar">${avatar}</div><div class="message-main"><div class="message-label">${role === "user" ? "You" : "Chartbot"}</div><div class="message-body">${loading ? '<span class="typing"><i></i><i></i><i></i></span>' : role === "user" ? escapeHTML(text).replace(/\n/g,"<br>") : renderAnswer(text)}</div></div>`;
    messages.appendChild(row); scrollConversationToLatest(); return row;
  }
  function addAgentDetails(row, data) {
    const main = row.querySelector(".message-main");
    if (data.notice) { const note = document.createElement("div"); note.className = "agent-notice"; note.textContent = data.notice; main.prepend(note); }
    if (data.agents?.length) main.querySelector(".message-label").textContent = `Chartbot · ${data.agents.join(" → ")} agent`;
    if (data.intent === "AGENT" && data.steps?.length) {
      const steps = document.createElement("div"); steps.className = "agent-steps";
      for (const step of data.steps) { const item = document.createElement("span"); item.textContent = `✓ ${step}`; steps.append(item); }
      main.insertBefore(steps, main.querySelector(".message-body"));
    }
    if (/^\/payment\?order=[\w-]+$/.test(data.redirect || "")) {
      const link = document.createElement("a"); link.className = "pay-link"; link.href = data.redirect; link.textContent = "Continue to payment →"; main.append(link);
      const epoch = chatEpoch; setTimeout(() => { if (epoch === chatEpoch) location.assign(data.redirect); }, 2500);
    }
    for (const action of data.actions_proposed || []) main.append(approvalCard(action));
    scrollConversationToLatest();
  }
  function approvalCard(action) {
    const owner = conversationId, card = document.createElement("div"); card.className = "approval-card";
    const title = document.createElement("strong"); title.textContent = action.tool_name === "cancel_demo_reservation" ? "Cancel this demo reservation?" : "Approve this demo reservation?";
    const detail = document.createElement("p"); detail.textContent = action.description;
    const buttons = document.createElement("div"); buttons.className = "approval-actions";
    const status = document.createElement("p"); status.className = "approval-status"; status.setAttribute("role", "status");
    for (const [label, choice] of [["Approve", "approve"], ["Reject", "reject"]]) {
      const button = document.createElement("button"); button.type = "button"; button.className = choice; button.textContent = label;
      button.addEventListener("click", async () => {
        buttons.querySelectorAll("button").forEach(b => { b.disabled = true; });
        try {
          const response = await fetch("/api/chat/confirm", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ticket_id: action.ticket_id, conversation_id: owner, action: choice }) });
          const result = await response.json();
          status.textContent = response.ok ? result.message : (typeof result.detail === "string" ? result.detail : "That didn’t work. Please ask again.");
          buttons.remove();
        } catch { status.textContent = "Couldn’t reach the server. Please try again."; buttons.querySelectorAll("button").forEach(b => { b.disabled = false; }); }
        scrollConversationToLatest();
      });
      buttons.append(button);
    }
    card.append(title, detail, buttons, status); return card;
  }
  function newChat() {
    if (!onChatPage) return location.assign("/");
    document.dispatchEvent(new Event("chartbot:new-chat"));
    const oldConversationId = conversationId;
    conversationId = createConversationId();
    chatEpoch++;
    activeRequest?.abort(); activeRequest = null; send.disabled = false;
    messages.replaceChildren(); welcome.classList.remove("hidden"); input.value=""; input.style.height="auto";
    conversation.scrollTo({ top: 0, behavior: "auto" }); scrollLatestBtn.classList.add("hidden"); input.focus();
    if (oldConversationId) fetch("/api/chat/reset", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ conversation_id: oldConversationId }), keepalive: true }).catch(() => {});
  }
  $("clearChatBtn").addEventListener("click", newChat); $("clearTopBtn").addEventListener("click", newChat);
  document.querySelectorAll("[data-query]").forEach(button => button.addEventListener("click", () => { input.value=button.dataset.query; form.requestSubmit(); sidebar.classList.remove("open"); }));
  input.addEventListener("input", () => { input.style.height="auto"; input.style.height=Math.min(input.scrollHeight,140)+"px"; });
  input.addEventListener("keydown", event => { if(event.key==="Enter"&&!event.shiftKey){event.preventDefault();form.requestSubmit();} });
  form.addEventListener("submit", async event => {
    event.preventDefault(); const question=input.value.trim(); if(!question||send.disabled)return;
    if (!onChatPage) { sessionStorage.setItem(NEXT_QUESTION, question); return location.assign("/"); }
    const requestEpoch = chatEpoch, requestController = new AbortController(); activeRequest = requestController;
    welcome.classList.add("hidden"); addMessage("user",question); input.value="";input.style.height="auto";send.disabled=true;
    const pending=addMessage("bot","",true);
    try {
      const response=await fetch("/api/chat",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({message:question,conversation_id:conversationId}),signal:requestController.signal});
      const data=await response.json(); if(!response.ok)throw new Error(data.detail||"The chat service could not answer right now.");
      if(requestEpoch!==chatEpoch)return;
      pending.remove();const row=addMessage("bot",data.response||"I couldn’t find an answer in the event data.");addAgentDetails(row,data);
      document.dispatchEvent(new CustomEvent("chartbot:answer",{detail:row.querySelector(".message-body").innerText}));
    } catch(error) { if(requestEpoch!==chatEpoch||error.name==="AbortError")return; pending.remove();addMessage("bot",`I couldn’t reach the event assistant. ${error.message||"Please try again."}`); }
    finally { if(requestEpoch===chatEpoch){activeRequest=null;send.disabled=false;input.focus();} }
  });
  async function fetchHealth(){try{const res=await fetch("/api/health");if(!res.ok)throw 0;const data=await res.json();const ai=data.agent||{},ollama=data.llm_engine?.ollama_available;statusTitle.textContent=ai.model_connected?`${ai.provider} agent ready`:ollama?"Ollama connected":"Event data ready";modelLabel.textContent=ai.model_connected?`${ai.provider} · ${ai.model}`:ollama?data.llm_engine.active_model:"built-in answers";$("modelTag").textContent=ai.cloud?"CLOUD AI":ai.model_connected||ollama?"LOCAL AI":"BUILT-IN";}catch{statusTitle.textContent="Waiting for local service";}}
  async function fetchEvents(){eventList.innerHTML='<div class="side-loading">Loading events…</div>';try{const res=await fetch("/api/events");if(!res.ok)throw 0;const rows=await res.json();const grouped=new Map();for(const event of rows){const key=event.name||event.event_name;if(!key)continue;if(!grouped.has(key))grouped.set(key,{name:key,category:event.category||"Live event",cities:[]});const item=grouped.get(key);if(event.city&&!item.cities.includes(event.city))item.cities.push(event.city);}eventList.replaceChildren();[...grouped.values()].slice(0,8).forEach(event=>{const button=document.createElement("button");button.className="event-link";button.type="button";const title=document.createElement("span");title.className="event-name";title.textContent=event.name;const meta=document.createElement("span");meta.className="event-meta";meta.textContent=[event.category,event.cities.join(" · ")||"India"].join(" · ");button.append(title,meta);button.addEventListener("click",()=>{input.value=`Tell me about ${event.name}: dates, venue, tickets, and booking link`;form.requestSubmit();});eventList.append(button);});if(!eventList.childElementCount)eventList.innerHTML='<div class="side-loading">No events to show yet</div>';}catch{eventList.innerHTML='<div class="side-loading">Events will appear when the service is ready</div>';}}
  $("refreshEventsBtn").addEventListener("click",fetchEvents);$("menuBtn").addEventListener("click",()=>sidebar.classList.toggle("open"));
  const nextQuestion = onChatPage && sessionStorage.getItem(NEXT_QUESTION);
  if (nextQuestion) { sessionStorage.removeItem(NEXT_QUESTION); input.value = nextQuestion; form.requestSubmit(); }
  fetchHealth();fetchEvents();setInterval(fetchHealth,30000);
});

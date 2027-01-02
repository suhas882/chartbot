"""The search bar for the next task, which floats over the website in the agent's window.

It runs in an isolated world of the page: the website's own scripts can neither reach its code nor look into it, and only real key
presses and clicks count. So a website cannot give the agent a task by itself."""

import json

BAR_JS = r"""(title, answer, focus, last, unfold) => {
  document.querySelectorAll("[data-chartbot-bar],[data-agent-pointer]").forEach(old => old.remove());  // the agent's pointer is not needed now
  const make = (tag, className, text = "") => { const node = document.createElement(tag); node.className = className; node.textContent = text; return node; };
  const host = document.createElement("div"); host.dataset.chartbotBar = ""; host.popover = "manual";
  host.style.cssText = "all:initial;position:fixed;inset:auto 0 22px 0;margin:0 auto;width:min(560px,calc(100vw - 32px));height:auto;border:0;padding:0;background:none;overflow:visible;z-index:2147483647";
  const root = host.attachShadow({ mode: "closed" }), style = new CSSStyleSheet();
  style.replaceSync(`*{box-sizing:border-box;font:15px/22px "Segoe UI",system-ui,sans-serif}
    form{background:#fff;border:1px solid #273d34;border-radius:20px;padding:7px;box-shadow:0 6px 28px #0004}
    .row{display:flex;align-items:flex-end;gap:6px}.kinds{margin-bottom:3px}.kinds span{flex:1}.type{padding-left:9px}
    button.kind{background:none;color:#4c5750;height:28px;padding:0 12px;font-size:13px}button.kind[aria-pressed=true]{background:#dfe9e0;color:#1d3a2c}
    button.small{height:28px;padding:0 12px;font-size:13px}
    textarea{flex:1;min-width:0;border:0;outline:0;resize:none;min-height:34px;max-height:110px;padding:6px 0;field-sizing:content;background:none;color:#25302b}
    button{border:0;border-radius:17px;height:34px;padding:0 16px;font-size:14px;font-weight:600;cursor:pointer;background:#273d34;color:#fff}
    button.plain{background:#eceae2;color:#25302b}button:disabled{opacity:.55}
    .card{background:#fff;color:#25302b;border:1px solid #d6d3c8;border-radius:16px;padding:14px 18px;margin-bottom:8px;max-height:46vh;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;box-shadow:0 6px 28px #0003}
    .card b{font-weight:600}.card a{color:#a63d25}.problem{color:#a63d25}[hidden]{display:none!important}`);
  root.adoptedStyleSheets = [style];
  const card = make("div", "card"), problem = make("div", "card problem"), form = make("form", ""), box = make("textarea", ""), show = make("button", "plain small", "Last answer"), start = make("button", "", "Start");
  const kinds = make("div", "row kinds"), line = make("div", "row type"), about = make("button", "kind", "About this"), fresh = make("button", "kind", "New task");
  card.hidden = problem.hidden = true; card.append(make("b", "", title + "\n"));
  // The answer comes from a model that read websites, so it is added as text. Only bold words and web links get a form.
  for (const part of answer.split(/(\[[^\]\n]+\]\(https?:\/\/[^\s)]+\)|\*\*[^*\n]+\*\*)/)) {
    const link = part.match(/^\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)$/), bold = part.match(/^\*\*([^*\n]+)\*\*$/);
    if (link) { const a = make("a", "", link[1]); a.href = link[2]; a.target = "_blank"; a.rel = "noopener noreferrer"; card.append(a); }
    else card.append(bold ? make("b", "", bold[1]) : part);
  }
  box.rows = 1; box.maxLength = 1000; box.setAttribute("aria-label", "Next task for the agent");
  // The user always sees whether the words will be taken as a question about the last result or as something separate.
  const short = last.length > 44 ? `${last.slice(0, 42).trim()}…` : last;
  let kind = "about";
  const choose = (chosen) => {
    kind = chosen; about.setAttribute("aria-pressed", String(chosen === "about")); fresh.setAttribute("aria-pressed", String(chosen === "new"));
    box.placeholder = chosen === "about" ? `Ask about “${short}”` : "Type a new task. The last one is left behind"; start.textContent = chosen === "about" ? "Ask" : "Start";
  };
  choose("about"); about.title = "Uses the last answer and the page that is open"; fresh.title = "Starts from the beginning, without the last answer";
  for (const [button, chosen] of [[about, "about"], [fresh, "new"]]) { button.type = "button"; button.addEventListener("click", () => { if (!start.disabled) { choose(chosen); box.focus(); } }); }
  show.type = start.type = "button"; show.setAttribute("aria-expanded", "false");
  let task = null;
  const send = () => { if (box.value.trim().length < 3 || start.disabled) return; task = { task: box.value.trim(), about: kind }; start.disabled = true; start.textContent = "Starting…"; problem.hidden = true; };
  start.addEventListener("click", e => { if (e.isTrusted) send(); });
  show.addEventListener("click", () => { card.hidden = !card.hidden; show.setAttribute("aria-expanded", String(!card.hidden)); });
  box.addEventListener("keydown", e => { if (e.isTrusted && e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } });
  for (const kind of ["keydown", "keypress", "keyup"]) root.addEventListener(kind, e => e.stopPropagation()); // the website's shortcuts stay quiet
  form.addEventListener("submit", e => e.preventDefault());
  kinds.append(about, fresh, make("span", ""), show); line.append(box, start); form.append(kinds, line);
  if (unfold || location.href === "about:blank") { card.hidden = false; show.setAttribute("aria-expanded", "true"); } // nothing else to look at
  root.append(card, problem, form); document.documentElement.append(host); host.showPopover();
  if (focus) box.focus();
  globalThis.chartbotBar = {
    take: () => { const given = task; task = null; return given; },
    problem: text => { problem.textContent = text; problem.hidden = false; start.disabled = false; choose(kind); box.focus(); },
    text: () => root.textContent, remove: () => host.remove(), here: () => host.isConnected,
  };
}"""


def bar_script(title: str, answer: str, last: str, unfold: bool, focus: bool) -> str:
    return f"({BAR_JS})({json.dumps(title)}, {json.dumps(answer.strip())}, {json.dumps(focus)}, {json.dumps(last)}, {json.dumps(unfold)})"

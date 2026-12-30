"""The search bar for the next task, which floats over the website in the agent's window.

It runs in an isolated world of the page: the website's own scripts can neither reach its code nor look into it, and only real key
presses and clicks count. So a website cannot give the agent a task by itself."""

import json

BAR_JS = r"""(title, answer, focus) => {
  document.querySelectorAll("[data-chartbot-bar],[data-agent-pointer]").forEach(old => old.remove());  // the agent's pointer is not needed now
  const make = (tag, className, text = "") => { const node = document.createElement(tag); node.className = className; node.textContent = text; return node; };
  const host = document.createElement("div"); host.dataset.chartbotBar = ""; host.popover = "manual";
  host.style.cssText = "all:initial;position:fixed;inset:auto 0 22px 0;margin:0 auto;width:min(560px,calc(100vw - 32px));height:auto;border:0;padding:0;background:none;overflow:visible;z-index:2147483647";
  const root = host.attachShadow({ mode: "closed" }), style = new CSSStyleSheet();
  style.replaceSync(`*{box-sizing:border-box;font:15px/22px "Segoe UI",system-ui,sans-serif}
    form{display:flex;align-items:flex-end;gap:6px;background:#fff;border:1px solid #273d34;border-radius:24px;padding:5px 5px 5px 16px;box-shadow:0 6px 28px #0004}
    textarea{flex:1;min-width:0;border:0;outline:0;resize:none;min-height:34px;max-height:110px;padding:6px 0;field-sizing:content;background:none;color:#25302b}
    button{border:0;border-radius:17px;height:34px;padding:0 16px;font-size:14px;font-weight:600;cursor:pointer;background:#273d34;color:#fff}
    button.plain{background:#eceae2;color:#25302b}button:disabled{opacity:.55}
    .card{background:#fff;color:#25302b;border:1px solid #d6d3c8;border-radius:16px;padding:14px 18px;margin-bottom:8px;max-height:46vh;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;box-shadow:0 6px 28px #0003}
    .card b{font-weight:600}.card a{color:#a63d25}.problem{color:#a63d25}[hidden]{display:none!important}`);
  root.adoptedStyleSheets = [style];
  const card = make("div", "card"), problem = make("div", "card problem"), form = make("form", ""), box = make("textarea", ""), show = make("button", "plain", "Answer"), start = make("button", "", "Start");
  card.hidden = problem.hidden = true; card.append(make("b", "", title + "\n"));
  // The answer comes from a model that read websites, so it is added as text. Only bold words and web links get a form.
  for (const part of answer.split(/(\[[^\]\n]+\]\(https?:\/\/[^\s)]+\)|\*\*[^*\n]+\*\*)/)) {
    const link = part.match(/^\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)$/), bold = part.match(/^\*\*([^*\n]+)\*\*$/);
    if (link) { const a = make("a", "", link[1]); a.href = link[2]; a.target = "_blank"; a.rel = "noopener noreferrer"; card.append(a); }
    else card.append(bold ? make("b", "", bold[1]) : part);
  }
  box.rows = 1; box.maxLength = 1000; box.placeholder = "What should I do next?"; box.setAttribute("aria-label", "Next task for the agent");
  show.type = start.type = "button"; show.setAttribute("aria-expanded", "false");
  let task = "";
  const send = () => { if (box.value.trim().length < 3 || start.disabled) return; task = box.value.trim(); start.disabled = true; start.textContent = "Starting…"; problem.hidden = true; };
  start.addEventListener("click", e => { if (e.isTrusted) send(); });
  show.addEventListener("click", () => { card.hidden = !card.hidden; show.setAttribute("aria-expanded", String(!card.hidden)); });
  box.addEventListener("keydown", e => { if (e.isTrusted && e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } });
  for (const kind of ["keydown", "keypress", "keyup"]) root.addEventListener(kind, e => e.stopPropagation()); // the website's shortcuts stay quiet
  form.addEventListener("submit", e => e.preventDefault());
  form.append(box, show, start); root.append(card, problem, form); document.documentElement.append(host); host.showPopover();
  if (focus) box.focus();
  globalThis.chartbotBar = {
    take: () => { const given = task; task = ""; return given; },
    problem: text => { problem.textContent = text; problem.hidden = false; start.disabled = false; start.textContent = "Start"; box.focus(); },
    text: () => root.textContent, remove: () => host.remove(), here: () => host.isConnected,
  };
}"""


def bar_script(title: str, answer: str, focus: bool) -> str:
    return f"({BAR_JS})({json.dumps(title)}, {json.dumps(answer.strip())}, {json.dumps(focus)})"

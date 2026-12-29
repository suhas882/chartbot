// Voice questions and spoken answers, using the browser's own speech features. No audio is sent to this app's server.
document.addEventListener("DOMContentLoaded", () => {
  const $ = (id) => document.getElementById(id);
  const mic = $("micBtn"), speakBtn = $("speakBtn"), status = $("voiceStatus"), input = $("userInput");
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  const canSpeak = "speechSynthesis" in window, READ_ALOUD = "chartbot-read-aloud";
  let listening = null, askedByVoice = false;

  // ---- Spoken answers ----
  const readAloud = () => localStorage.getItem(READ_ALOUD) === "on";
  const showReadAloud = () => { speakBtn.setAttribute("aria-pressed", String(readAloud())); speakBtn.title = `Read answers aloud: ${readAloud() ? "on" : "off"}`; };
  const stopSpeaking = () => { if (canSpeak) speechSynthesis.cancel(); };
  function speak(text) {
    const words = text.replace(/https?:\/\/\S+/g, "").replace(/\s*×\s*(?=₹)/g, " at ").replace(/\s*=\s*(?=₹)/g, ", total ").replace(/([^.:!?,\s])\s*\n+/g, "$1. ").replace(/₹\s*([\d,]+)/g, (_, n) => `${n.replace(/,/g, "")} rupees`).replace(/[^\p{L}\p{N}\p{P}\s]/gu, " ").replace(/\s+/g, " ").trim();
    // Long answers are cut at a sentence or word, since the full text is on screen.
    const short = words.length <= 500 ? words : words.slice(0, 500).replace(/\s+\S*$/, "") + ". The rest is on screen.";
    const speech = new SpeechSynthesisUtterance(short); speech.lang = "en-IN";
    stopSpeaking(); speechSynthesis.speak(speech);
  }
  if (canSpeak) {
    speakBtn.classList.remove("hidden"); showReadAloud();
    speakBtn.addEventListener("click", () => { localStorage.setItem(READ_ALOUD, readAloud() ? "off" : "on"); showReadAloud(); if (!readAloud()) stopSpeaking(); });
    document.addEventListener("chartbot:answer", (event) => { if (askedByVoice || readAloud()) speak(event.detail); askedByVoice = false; });
    document.addEventListener("chartbot:new-chat", stopSpeaking);
    window.addEventListener("pagehide", stopSpeaking);
  }

  // ---- Spoken questions ----
  if (!Recognition) return;
  const problems = {
    "not-allowed": "Microphone access is blocked. Allow it in your browser’s site settings to ask by voice.",
    "service-not-allowed": "Voice input isn’t allowed in this browser. Please type your question.",
    "no-speech": "I didn’t hear anything. Please try again.",
    "audio-capture": "No microphone was found.",
    "network": "Voice input needs an internet connection. Please try again or type your question.",
  };
  mic.classList.remove("hidden");
  mic.addEventListener("click", () => {
    if (listening) return listening.stop();
    stopSpeaking(); status.textContent = "";
    const recognition = new Recognition(); let heard = "", failed = false;
    recognition.lang = "en-IN"; recognition.interimResults = true;
    recognition.onresult = (event) => {
      const results = [...event.results]; heard = results.filter(r => r.isFinal).map(r => r[0].transcript).join(" ").trim();
      input.value = results.map(r => r[0].transcript).join(" ").trim();
    };
    recognition.onerror = (event) => { failed = true; if (event.error !== "aborted") status.textContent = problems[event.error] || "Voice input didn’t work. Please try again."; };
    recognition.onend = () => {
      listening = null; mic.setAttribute("aria-pressed", "false"); mic.setAttribute("aria-label", "Ask by voice");
      if (!heard || failed) return;
      if ($("sendBtn").disabled) { status.textContent = "Still answering your last question. Press send when it’s done."; return; }
      input.value = heard; askedByVoice = true; $("chatForm").requestSubmit();
    };
    try { recognition.start(); } catch { status.textContent = problems["service-not-allowed"]; return; }
    listening = recognition; mic.setAttribute("aria-pressed", "true"); mic.setAttribute("aria-label", "Stop listening");
  });
  document.addEventListener("chartbot:new-chat", () => { listening?.abort(); status.textContent = ""; });
});

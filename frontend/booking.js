// Seat selection (/seats) and the demo payment page (/payment).
document.addEventListener("DOMContentLoaded", () => {
  const $ = (id) => document.getElementById(id);
  const PENDING = "chartbot-pending-order";
  const money = (amount) => new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 0 }).format(amount);
  const make = (tag, className = "", text = "") => { const node = document.createElement(tag); node.className = className; node.textContent = text; return node; };
  const params = new URLSearchParams(location.search);

  async function api(path, body) {
    const response = await fetch(path, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Something went wrong. Please try again.");
    return data;
  }
  function showPage(id) {
    $("conversation").classList.add("hidden"); document.querySelector(".composer-area").classList.add("hidden"); $(id).classList.remove("hidden");
  }

  // ---- Seat selection ----
  const picked = new Map(); // tier_id -> { ticket, seats: Set, quantity }
  let maxTickets = 10;
  const countOf = (choice) => choice.seats.size || choice.quantity;
  const totalCount = () => [...picked.values()].reduce((sum, choice) => sum + countOf(choice), 0);
  const choiceFor = (ticket) => picked.get(ticket.ticket_id) || picked.set(ticket.ticket_id, { ticket, seats: new Set(), quantity: 0 }).get(ticket.ticket_id);

  function limitReached(ticket) {
    const mine = picked.has(ticket.ticket_id) ? countOf(picked.get(ticket.ticket_id)) : 0;
    if (totalCount() >= maxTickets) return `You can book up to ${maxTickets} tickets at a time.`;
    if (mine >= ticket.tickets_available) return `Only ${ticket.tickets_available} ${ticket.tier_name} tickets are left.`;
    return "";
  }
  function updateBar(error = "") {
    const chosen = [...picked.values()].filter(countOf), count = totalCount();
    $("seatBar").classList.toggle("hidden", !count && !error); $("toPaymentBtn").disabled = !count;
    $("seatBarTotal").textContent = count ? `${count} ${count === 1 ? "ticket" : "tickets"} · ${money(chosen.reduce((sum, c) => sum + c.ticket.price * countOf(c), 0))}` : "No seats selected";
    $("seatBarSeats").textContent = chosen.map(c => c.seats.size ? [...c.seats].join(", ") : `${c.quantity} × ${c.ticket.tier_name}`).join(" · ");
    $("seatError").textContent = error;
  }
  function seatButton(seat, ticket) {
    const button = make("button", "seat-code" + (seat.is_accessible ? " accessible" : ""), seat.seat_code);
    button.type = "button"; button.setAttribute("aria-pressed", "false");
    button.disabled = seat.taken || !ticket || ticket.tickets_available < 1;
    button.title = `${seat.row_num}, seat ${seat.seat_number}${seat.is_accessible ? " · Accessible" : ""}${button.disabled ? " · Not available" : ""}`;
    button.addEventListener("click", () => {
      const { seats } = choiceFor(ticket);
      if (!seats.delete(seat.seat_code)) {
        const problem = limitReached(ticket);
        if (problem) return updateBar(problem);
        seats.add(seat.seat_code);
      }
      button.setAttribute("aria-pressed", String(seats.has(seat.seat_code))); updateBar();
    });
    return button;
  }
  function quantityPicker(ticket) {
    const box = make("div", "qty"), less = make("button", "", "−"), value = make("span", "", "0"), more = make("button", "", "+");
    less.type = more.type = "button"; less.disabled = true;
    less.setAttribute("aria-label", `Fewer ${ticket.tier_name} tickets`); more.setAttribute("aria-label", `More ${ticket.tier_name} tickets`);
    const change = (step) => {
      const choice = choiceFor(ticket), problem = step > 0 ? limitReached(ticket) : "";
      if (!problem) choice.quantity = Math.max(0, choice.quantity + step);
      value.textContent = choice.quantity; less.disabled = !choice.quantity; updateBar(problem);
    };
    less.addEventListener("click", () => change(-1)); more.addEventListener("click", () => change(1));
    box.append(less, value, more); return box;
  }
  async function loadSeatPage() {
    const eventId = Number(params.get("event_id")), scheduleId = Number(params.get("schedule_id"));
    showPage("seatPage"); picked.clear(); updateBar();
    try {
      if (!eventId || !scheduleId) { // the link does not say which date is meant, so let the user choose
        const pages = await api(`/api/seat-pages?event=${encodeURIComponent(params.get("event") || "")}&city=${encodeURIComponent(params.get("city") || "")}`);
        $("seatEventName").textContent = "Choose an event."; $("seatEventMeta").textContent = "Its seats open next.";
        document.querySelector("#seatPage .seat-panel").classList.add("hidden"); document.querySelector("#seatPage .ticket-panel strong").textContent = "Events and dates"; document.querySelector("#seatPage .ticket-panel small").textContent = "From the demo catalogue";
        $("ticketOptions").replaceChildren(...pages.map(p => {
          const link = make("a", "ticket-option"); link.href = `/seats?event_id=${p.event_id}&schedule_id=${p.schedule_id}`; link.style.cssText = "display:block;color:inherit;text-decoration:none";
          link.append(make("strong", "", p.name), make("small", "", ` ${p.city} · ${p.event_date}`)); return link;
        }));
        return;
      }
      // Coming back from the payment page frees the seats held there.
      const earlier = sessionStorage.getItem(PENDING);
      if (earlier) { await api(`/api/checkout/${earlier}/release`, {}).catch(() => {}); sessionStorage.removeItem(PENDING); }
      const data = await api(`/api/seats-page?event_id=${eventId}&schedule_id=${scheduleId}`), e = data.event;
      maxTickets = data.max_tickets;
      $("seatEventName").textContent = e.name; $("seatEventMeta").textContent = `${e.venue_name} · ${e.city}, ${e.state} · ${e.event_date} · ${e.start_time}–${e.end_time}`;
      const byName = new Map(data.tickets.map(t => [t.tier_name, t])), numbered = new Set(data.seats.map(s => s.tier_name));
      $("ticketOptions").replaceChildren(...data.tickets.map(ticket => {
        const card = make("article", "ticket-option"), open = ticket.tickets_available > 0;
        card.append(make("strong", "", ticket.tier_name), make("b", "", money(ticket.price)), make("span", "availability-tag", open ? `${ticket.tickets_available} available` : "Sold out"), make("p", "", ticket.perks || "Event admission"));
        if (open && !numbered.has(ticket.tier_name)) card.append(quantityPicker(ticket));
        return card;
      }));
      const sections = new Map();
      for (const seat of data.seats) sections.set(seat.section, [...(sections.get(seat.section) || []), seat]);
      $("seatSections").replaceChildren(...[...sections].map(([section, seats]) => {
        const group = make("div", "seat-section"), heading = make("div", "seat-section-heading"), title = make("strong", "", section), list = make("div", "seat-code-list");
        const ticket = byName.get(seats[0].tier_name);
        if (ticket) title.append(make("b", "", `${ticket.tier_name} · ${money(ticket.price)}`));
        heading.append(title, make("span", "", `${seats.filter(s => !s.taken).length} of ${seats.length} free`));
        list.append(...seats.map(seat => seatButton(seat, byName.get(seat.tier_name)))); group.append(heading, list); return group;
      }));
      if (!data.tickets.length) $("ticketOptions").textContent = "No ticket types are listed for this session.";
      if (!data.seats.length) $("seatSections").textContent = "This session has no numbered seats.";
    } catch (error) { $("seatEventName").textContent = "Seats couldn’t be loaded"; $("seatEventMeta").textContent = error.message || "Try again from the event chat."; }
  }
  $("toPaymentBtn").addEventListener("click", async () => {
    const button = $("toPaymentBtn"); button.disabled = true;
    const items = [...picked.values()].filter(countOf).map(c => ({ tier_id: c.ticket.ticket_id, quantity: countOf(c), seats: [...c.seats] }));
    try {
      const order = await api("/api/checkout", { schedule_id: Number(params.get("schedule_id")), items, replaces: sessionStorage.getItem(PENDING) });
      sessionStorage.setItem(PENDING, order.token); location.assign(`/payment?order=${order.token}`);
    } catch (error) { await loadSeatPage(); updateBar(error.message); }
  });

  // ---- Demo payment ----
  let countdown;
  function showOrder(order) {
    const paid = order.status === "paid", expired = order.status === "expired";
    clearInterval(countdown);
    if (order.status === "pending") sessionStorage.setItem(PENDING, order.token); else sessionStorage.removeItem(PENDING);
    $("payKicker").textContent = paid ? "BOOKING CONFIRMED" : "CHECKOUT";
    $("payTitle").textContent = paid ? "You’re all set." : expired ? "Your seat hold has ended." : "Complete your booking.";
    $("payEvent").textContent = `${order.event} · ${order.venue}, ${order.city} · ${order.date} · ${order.time}`;
    $("payLines").replaceChildren(...order.lines.map(line => {
      const card = make("article", "ticket-option");
      card.append(make("strong", "", `${line.quantity} × ${line.ticket}`), make("b", "", money(line.total)), make("p", "", line.seats.length ? `Seats: ${line.seats.join(", ")}` : "No numbered seats")); return card;
    }));
    $("payTotal").textContent = money(order.total); $("payBtn").textContent = `Pay ${money(order.total)} (demo)`;
    $("payGrid").classList.remove("hidden"); $("payForm").classList.toggle("hidden", paid || expired);
    const back = $("changeSeats");
    back.href = paid ? "/" : `/seats?event_id=${order.event_id}&schedule_id=${order.schedule_id}`;
    back.querySelector("span").textContent = paid ? "Back to Chartbot" : expired ? "Choose seats again" : "Change seats";
    if (paid) $("payIntro").textContent = `Booking reference ${order.reference}. This is a demo booking: no money was taken.`;
    else if (expired) $("payIntro").textContent = "Seats are held for 30 minutes. Please choose your seats again.";
    else {
      const ends = Date.now() + order.seconds_left * 1000;
      const tick = () => {
        const left = Math.max(0, Math.round((ends - Date.now()) / 1000));
        $("payIntro").textContent = `Your seats are held for ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}.`;
        if (!left) showOrder({ ...order, status: "expired" });
      };
      countdown = setInterval(tick, 1000); tick();
    }
  }
  async function loadPaymentPage() {
    showPage("paymentPage");
    try { showOrder(await api(`/api/checkout/${encodeURIComponent(params.get("order") || "")}`)); }
    catch { $("payTitle").textContent = "We couldn’t find that order."; $("payIntro").textContent = "Go back to the chat and choose your seats again."; }
  }
  $("payForm").addEventListener("submit", async (event) => {
    event.preventDefault(); $("payBtn").disabled = true; $("payError").textContent = "";
    try { showOrder(await api(`/api/checkout/${params.get("order")}/pay`, { method: new FormData(event.target).get("method") })); }
    catch (error) { $("payError").textContent = error.message; }
    finally { $("payBtn").disabled = false; }
  });

  const load = { "/seats": loadSeatPage, "/payment": loadPaymentPage }[location.pathname];
  if (load) { load(); window.addEventListener("pageshow", (event) => { if (event.persisted) load(); }); }
});

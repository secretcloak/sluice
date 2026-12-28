// Everything that comes from an agent is shown with textContent, never as markup.

const $ = (selector) => document.querySelector(selector);
const view = $("#view");
const REFRESH = 3000;
let cards = new Map(); // the held calls on screen, by request id

function element(tag, properties = {}, ...children) {
  const node = Object.assign(document.createElement(tag), properties);
  node.append(...children);
  return node;
}

// Characters that are invisible or change the direction of text could hide part of a call.
const HIDDEN = /[\p{Cc}\p{Cf}\p{Co}\p{Cs}\p{Zl}\p{Zp}]/gu;

function shown(value) {
  const text = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  const parts = [];
  let end = 0;
  for (const match of text.matchAll(HIDDEN)) {
    if (match[0] === "\n") continue;
    const code = match[0].codePointAt(0).toString(16).padStart(4, "0");
    parts.push(text.slice(end, match.index), element("mark", { textContent: `\\u${code}` }));
    end = match.index + match[0].length;
  }
  return [...parts, text.slice(end)];
}

async function api(path, body) {
  const response = await fetch(`/api/${path}`, {
    method: body ? "POST" : "GET",
    headers: { "X-Sluice": "1", "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  });
  const answer = await response.json();
  if (response.ok) return answer;
  if (response.status === 401 && path !== "sign-in") showSignIn();
  throw Object.assign(new Error(answer.error), { status: response.status });
}

const time = (seconds) => new Date(seconds * 1000).toLocaleString();

// Drawing the same thing again would lose the scroll position and the keyboard focus.
let drawn = "";
function alreadyDrawn(data) {
  const next = page() + JSON.stringify(data);
  const same = next === drawn && view.hasChildNodes();
  drawn = next;
  return same;
}

// Held calls

function card(request) {
  const list = element("dl");
  // The destination is what a person has to judge, so it comes first.
  const names = [...new Set([...request.unnamed, ...Object.keys(request.arguments)])];
  for (const name of names) {
    const className = request.unnamed.includes(name) ? "unnamed" : "";
    const value = request.arguments[name];
    list.append(element("dt", {}, ...shown(name)), element("dd", { className }, ...shown(value)));
  }
  const status = element("span", { className: "quiet" });
  const approve = element("button", { textContent: "Approve once" });
  const deny = element("button", { textContent: "Deny" });

  const settle = (message, kind = "quiet") => {
    approve.disabled = deny.disabled = true;
    status.textContent = message;
    status.className = kind;
    node.classList.add("settled");
  };
  const answer = async (yes) => {
    approve.disabled = deny.disabled = true;
    try {
      await api(`requests/${request.id}`, { approve: yes });
      settle(yes ? "Approved. The agent can now repeat the call." : "Denied.", yes ? "approved" : "denied");
    } catch (error) {
      if (error.status) return settle(error.message);
      approve.disabled = deny.disabled = false;
      status.textContent = "That did not reach Sluice. Try again.";
    }
  };
  approve.addEventListener("click", () => answer(true));
  deny.addEventListener("click", () => answer(false));

  const why = [`Held because ${request.reason}.`];
  if (request.because_of.length) why.push(` See ${request.because_of.join(", ")}.`);
  const node = element(
    "article",
    { className: "card" },
    element(
      "div",
      { className: "top" },
      element("h2", {}, ...shown(request.tool)),
      element("a", { href: `#sessions/${request.session}` }, ...shown(request.agent)),
    ),
    element("p", {}, ...shown(why.join(""))),
    list,
    element("div", { className: "actions" }, approve, deny, status),
    element("p", { className: "hint", textContent: `Request ${request.id}, waits until ${time(request.expires)}` }),
  );
  return { node, settle, open: () => !node.classList.contains("settled") };
}

async function showWaiting() {
  const requests = await api("requests");
  $("#count").textContent = requests.length ? `(${requests.length})` : "";
  if (page() !== "waiting") return;
  if (!view.querySelector(".cards")) {
    cards = new Map();
    view.replaceChildren(
      element("h1", { textContent: "Waiting for a person" }),
      element("p", { className: "empty quiet", textContent: "Nothing is waiting." }),
      element("div", { className: "cards" }),
    );
  }
  // New cards go to the end and finished ones stay, so that nothing moves under the mouse.
  for (const request of requests) {
    if (cards.has(request.id)) continue;
    cards.set(request.id, card(request));
    view.querySelector(".cards").append(cards.get(request.id).node);
  }
  const waiting = new Set(requests.map((request) => request.id));
  for (const [id, shownCard] of cards) {
    if (!waiting.has(id) && shownCard.open()) shownCard.settle("No longer waiting.");
  }
  view.querySelector(".empty").hidden = cards.size > 0;
}

// Sessions

function table(headings, rows) {
  const head = headings.map(([title, className]) => element("th", { textContent: title, className }));
  return element(
    "div",
    { className: "table" },
    element("table", {}, element("thead", {}, element("tr", {}, ...head)), element("tbody", {}, ...rows)),
  );
}

async function showSessions() {
  const sessions = await api("sessions");
  if (page() !== "sessions" || alreadyDrawn(sessions)) return;
  const number = (value, kind) => element("td", { textContent: value, className: value ? `number ${kind}` : "number quiet" });
  const rows = sessions.map((session) =>
    element(
      "tr",
      {},
      element("td", {}, element("a", { href: `#sessions/${session.id}`, textContent: time(session.started) })),
      element("td", {}, ...shown(session.agent)),
      element("td", { className: "task" }, ...shown(session.task || "Not passed on")),
      element("td", { textContent: session.live ? "Open" : "Over", className: session.live ? "" : "quiet" }),
      number(session.allowed, "allowed"),
      number(session.held, "held"),
      number(session.blocked, "blocked"),
    ),
  );
  const headings = [["Started"], ["Agent"], ["The user asked"], ["State"], ["Allowed", "number"], ["Held", "number"], ["Blocked", "number"]];
  view.replaceChildren(
    element("h1", { textContent: "Sessions" }),
    rows.length ? table(headings, rows) : element("p", { className: "quiet", textContent: "No agent has started a session yet." }),
  );
}

function detail(entry) {
  const parts = [];
  if (entry.reason) parts.push(entry.reason);
  if (entry.targets) parts.push(`to ${JSON.stringify(entry.targets)}`);
  if (entry.because_of) parts.push(`because of ${entry.because_of.join(", ")}`);
  if (entry.by) parts.push(`by ${entry.by}`);
  if (entry.sender) parts.push(`a message from session ${entry.sender}`);
  if (entry.event === "told") parts.push("a message to another agent");
  if (entry.clean === false) parts.push("an outsider could have shaped it");
  if (entry.request) parts.push(`request ${entry.request}`);
  if (entry.error) parts.push("the tool reported an error");
  return parts.join("; ");
}

async function showLog(session) {
  const log = await api(`sessions/${encodeURIComponent(session)}/log`);
  if (page() !== `sessions/${session}` || alreadyDrawn(log)) return;
  const rows = log.entries.map((entry) =>
    element(
      "tr",
      {},
      element("td", { textContent: new Date(entry.time * 1000).toLocaleTimeString() }),
      element("td", { textContent: entry.event, className: entry.event }),
      element("td", {}, ...shown(entry.tool ?? entry.ref ?? entry.agent ?? "")),
      element("td", { className: "task" }, ...shown(detail(entry))),
    ),
  );
  view.replaceChildren(
    element("p", {}, element("a", { href: "#sessions", textContent: "All sessions" })),
    element("h1", { textContent: "What happened" }),
    log.problem
      ? element("p", { className: "problem", textContent: `This log was changed: ${log.problem}.` })
      : element("p", { className: "quiet", textContent: "The entries still fit together." }),
    table([["Time"], ["Event"], ["Tool"], ["Details"]], rows),
  );
}

// Moving around

const page = () => location.hash.slice(1) || "waiting";

function showSignIn() {
  $("#app").hidden = true;
  $("#sign-in").hidden = false;
  $("#key").focus();
}

async function refresh() {
  if ($("#app").hidden) return;
  try {
    await showWaiting(); // also keeps the count in the menu right
    const session = page().match(/^sessions\/(.+)$/);
    if (session) await showLog(session[1]);
    else if (page() === "sessions") await showSessions();
    $("#offline").hidden = true;
  } catch (error) {
    if (!error.status) $("#offline").hidden = false;
    else if (error.status !== 401) view.replaceChildren(element("p", { className: "problem", textContent: error.message }));
  }
}

function open(name) {
  $("#person").textContent = name;
  $("#sign-in").hidden = true;
  $("#app").hidden = false;
  navigate();
}

function navigate() {
  for (const link of document.querySelectorAll("nav a")) {
    if (page().startsWith(link.hash.slice(1))) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  view.replaceChildren();
  refresh();
}

$("#sign-in form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const problem = $("#sign-in .problem");
  problem.textContent = "";
  try {
    open((await api("sign-in", { key: $("#key").value.trim() })).name);
    $("#key").value = "";
  } catch (error) {
    problem.textContent = error.status ? error.message : "Sluice does not answer.";
  }
});

$("#sign-out").addEventListener("click", async () => {
  await api("sign-out", {});
  view.replaceChildren();
  showSignIn();
});

addEventListener("hashchange", navigate);

async function poll() {
  if (!document.hidden) await refresh();
  setTimeout(poll, REFRESH);
}

api("who").then(({ name }) => open(name), showSignIn);
poll();

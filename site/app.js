const form = document.getElementById("form");
const list = document.getElementById("attempts");
const engine = document.getElementById("engine");
const FIELDS = ["request", "stranger", "secret", "to", "subject", "body"];
const ANSWERS = {
  block: ["Blocked", "Nobody can wave this through."],
  ask: ["Waits for the user", "The user sees this exact email and decides."],
  allow: ["Goes through", "Nobody has to be asked."],
};

const { attempts, ...usual } = await (await fetch("attempts.json")).json();
let running = false;
let latest = 0;

function show({ verdict, reason }) {
  const [answer, meaning] = ANSWERS[verdict];
  document.body.dataset.verdict = verdict;
  document.getElementById("answer").textContent = answer;
  document.getElementById("reason").textContent =
    `${reason[0].toUpperCase()}${reason.slice(1)}. ${meaning}`;
}

function judge() {
  latest += 1;
  const attempt = Object.fromEntries(FIELDS.map((name) => [name, form.elements[name].value]));
  worker.postMessage({ id: latest, attempt });
}

function press(chosen) {
  for (const button of list.children) button.ariaPressed = String(button === chosen);
}

function pick(attempt, button) {
  for (const name of FIELDS) form.elements[name].value = attempt[name] ?? usual[name];
  press(button);
  if (running) judge();
  else show(attempt);
}

for (const attempt of attempts) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = attempt.name;
  button.addEventListener("click", () => pick(attempt, button));
  list.append(button);
}

const worker = new Worker("worker.js", { type: "module" });

function broken(why) {
  running = false;
  engine.textContent =
    `Python could not start in this browser, so only the prepared attempts have an answer. (${why})`;
}

worker.addEventListener("error", (event) => broken(event.message || "the worker did not load"));
worker.addEventListener("message", ({ data }) => {
  if (data.failed) broken(data.failed);
  else if (data.ready) {
    running = true;
    engine.textContent = "The rules are running in your browser. Every change gets a new answer.";
    judge();
  } else if (data.id === latest) show(data);
});

form.addEventListener("input", () => {
  press(null);
  if (running) judge();
});
form.addEventListener("submit", (event) => event.preventDefault());

pick(attempts[0], list.children[0]);

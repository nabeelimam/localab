const byId = (id) => document.getElementById(id);
const session = { token: "", job: null, polling: false, jobsKey: "", nodesKey: "" };
const titles = {
  auto: "First available", fast: "Fast", reason: "Reasoning",
  cpu: "CPU", diagnostic: "Diagnostic",
};
const statuses = { queued: "Queued", running: "Running", done: "Completed",
  failed: "Failed", cancelled: "Cancelled" };

function node(tag, content, className) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  element.textContent = content;
  return element;
}

function notice(message = "", error = false) {
  byId("notice").textContent = message;
  byId("notice").classList.toggle("error", error);
}

async function request(path, data) {
  const headers = { Authorization: "Bearer " + session.token };
  const options = { headers, cache: "no-store", signal: AbortSignal.timeout(10000) };
  if (data !== undefined) {
    headers["Content-Type"] = "application/json";
    options.method = "POST";
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Request failed.");
  return payload;
}

async function action(button, callback) {
  button.disabled = true;
  try {
    notice();
    await callback();
  } catch (error) {
    notice(error.message, true);
  } finally {
    button.disabled = false;
  }
}

function row(title, detail, buttonText, onClick) {
  const item = node("li", "", "row");
  const label = node("div", "");
  label.append(node("strong", title), node("p", detail, "meta"));
  const button = node("button", buttonText, "secondary");
  button.addEventListener("click", () => action(button, onClick));
  item.append(label, button);
  return item;
}

function list(container, items, empty) {
  container.replaceChildren(...(items.length ? items : [node("li", empty, "meta")]));
}

function drawState({ jobs, nodes }) {
  const jobsKey = JSON.stringify(jobs);
  if (jobsKey !== session.jobsKey) {
    session.jobsKey = jobsKey;
    list(byId("jobs"), jobs.map((job) => {
      const time = new Date(job.created * 1000).toLocaleString();
      return row(titles[job.profile] + " · " + statuses[job.status], time, "Open", () => openJob(job.id));
    }), "No jobs yet.");
  }
  const nodesKey = JSON.stringify(nodes.map(({ seen, ...worker }) => worker));
  if (nodesKey !== session.nodesKey) {
    session.nodesKey = nodesKey;
    list(byId("workers"), nodes.map((worker) => {
      const state = !worker.online ? "Offline" : worker.paused ? "Paused" : worker.ready ? "Ready" : "Waiting for model";
      const specs = [worker.roles.split(",").map((role) => titles[role]).join(" / "), worker.model,
        worker.arch, worker.cores && worker.cores + " threads",
        worker.memory_mib && worker.memory_mib + " MiB RAM"].filter(Boolean);
      const change = worker.paused ? "resume" : "pause";
      return row(worker.id + " · " + state, specs.join(" · "), worker.paused ? "Resume" : "Pause", async () => {
        await request("/api/nodes/" + worker.id + "/" + change, {});
        await refresh();
      });
    }), "No workers have checked in.");
  }
}

async function refresh() {
  if (!session.token || session.polling) return;
  session.polling = true;
  const token = session.token;
  try {
    const state = await request("/api/state");
    if (token !== session.token) return;
    drawState(state);
    const job = session.job;
    if (job) {
      const details = await request("/api/jobs/" + job);
      if (job === session.job && token === session.token) drawJob(details);
    }
  } finally {
    session.polling = false;
  }
}

function drawJob(job) {
  const elapsed = job.duration_ms === null ? "" : " · " + (job.duration_ms / 1000).toFixed(2) + " s";
  const tokens = job.output_tokens === null ? "" : " · " + job.output_tokens + " output tokens";
  byId("job-meta").textContent = [
    titles[job.profile], statuses[job.status], job.worker,
  ].filter(Boolean).join(" · ") + elapsed + tokens;
  byId("job-prompt").textContent = job.prompt;
  byId("job-result").textContent = job.error || (job.output ?? "No result yet.");
  const button = byId("job-action");
  const operation = { queued: "cancel", running: "cancel", failed: "retry", cancelled: "retry" }[job.status];
  button.hidden = !operation;
  if (operation) {
    button.dataset.operation = operation;
    button.textContent = operation === "cancel" ? "Cancel job" : "Retry job";
  }
}

async function openJob(id) {
  const token = session.token;
  const job = await request("/api/jobs/" + id);
  if (token !== session.token) return;
  session.job = id;
  drawJob(job);
  byId("detail").hidden = false;
  byId("detail").scrollIntoView({ block: "nearest" });
}

function lock() {
  session.token = "";
  session.job = null;
  session.jobsKey = "";
  session.nodesKey = "";
  for (const id of ["jobs", "workers", "job-prompt", "job-result", "job-meta"]) byId(id).replaceChildren();
  byId("submit-job").reset();
  byId("app").hidden = true;
  byId("detail").hidden = true;
  byId("signout").hidden = true;
  byId("login").hidden = false;
  notice();
  byId("token").focus();
}

byId("unlock").addEventListener("submit", (event) => {
  event.preventDefault();
  action(event.submitter, async () => {
    const token = byId("token").value.trim();
    session.token = token;
    try {
      drawState(await request("/api/state"));
      byId("token").value = "";
      byId("login").hidden = true;
      byId("app").hidden = false;
      byId("signout").hidden = false;
      byId("prompt").focus();
    } catch (error) {
      session.token = "";
      throw error;
    }
  });
});
byId("submit-job").addEventListener("submit", (event) => {
  event.preventDefault();
  action(event.submitter, async () => {
    const token = session.token;
    const { id } = await request("/api/jobs", {
      prompt: byId("prompt").value, profile: byId("profile").value,
    });
    if (token !== session.token) return;
    byId("prompt").value = "";
    await openJob(id);
    await refresh();
  });
});
byId("job-action").addEventListener("click", (event) => action(event.currentTarget, async () => {
  const id = session.job;
  await request("/api/jobs/" + id + "/" + event.currentTarget.dataset.operation, {});
  await refresh();
}));
byId("close-detail").addEventListener("click", () => {
  session.job = null;
  byId("detail").hidden = true;
});
byId("signout").addEventListener("click", lock);
setInterval(() => refresh().catch((error) => notice(error.message, true)), 4000);

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});

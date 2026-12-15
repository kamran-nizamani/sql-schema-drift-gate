"use strict";
const byId = id => document.getElementById(id);
const form = byId("compare");
const report = byId("report");
const status = byId("status");
const details = byId("details");
const differences = byId("differences");
const limit = 4 * 1024 * 1024;
const caps = ["changed", "missing", "new"];
let result = null;
let working = false;

function updateSchema() {
  byId("schema").textContent = report.value === "monthly-revenue"
    ? "Requires reporting_sales(month, usd_cents). Rows are matched by month."
    : "Requires orders(id, month, usd_cents). Rows are matched by ID.";
}
function show(message, state = "") {
  status.textContent = message;
  status.dataset.state = state;
}
function reset() {
  details.hidden = true;
  differences.replaceChildren();
  result = null;
}
function cell(pair) {
  const [type, value] = pair;
  const text = JSON.stringify(value);
  return `${type}: ${text.length > 240 ? text.slice(0, 240) + "…" : text}`;
}
function render(data) {
  for (const key of caps) byId(key).textContent = data[key].length;
  show(data.status === "drift" ? "Drift detected. At least one report row differs." :
    "Unchanged. The selected report returned the same rows.", data.status);
  let remaining = 50;
  for (const kind of caps) {
    for (const diff of data[kind].slice(0, remaining)) {
      const row = document.createElement("article");
      row.className = "change";
      const heading = document.createElement("strong");
      heading.textContent = `${kind[0].toUpperCase() + kind.slice(1)} · ${diff.key.map(cell).join(", ")}`;
      row.append(heading);
      const body = document.createElement("pre");
      body.textContent = diff.fields ? Object.entries(diff.fields).map(([name, change]) =>
        `${name}: ${cell(change.before)} → ${cell(change.after)}`).join("\n") :
        Object.entries(diff.row).map(([name, v]) => `${name}: ${cell(v)}`).join("\n");
      row.append(body);
      differences.append(row);
      remaining -= 1;
    }
  }
  if (remaining === 0 && caps.reduce((sum, k) => sum + data[k].length, 0) > 50) {
    const note = document.createElement("p");
    note.textContent = "Showing the first 50 differences. Download JSON for all rows and exact values.";
    differences.append(note);
  }
  result = data;
  details.hidden = false;
}

function onChange() {
  updateSchema();
  if (!working) {
    reset();
    show("Ready to compare when both snapshots are selected.");
  }
}
form.addEventListener("change", onChange);
updateSchema();
form.addEventListener("submit", async event => {
  event.preventDefault();
  if (working) return;
  reset();
  const before = byId("before").files[0], after = byId("after").files[0];
  if (!before || !after) return show("Choose both snapshots.", "error");
  if (Math.max(before.size, after.size) > limit) return show("Each snapshot must be 4 MiB or smaller.", "error");
  const selected = report.value;
  const inputs = [...form.querySelectorAll("button, select, input")];
  for (const item of inputs) item.disabled = true;
  working = true;
  show("Comparing snapshots…");
  try {
    const reply = await fetch("/compare", {
      method:"POST",
      headers:{
        "Content-Type":"application/octet-stream",
        "X-Drift-Request":"1",
        "X-Drift-Before-Bytes":String(before.size),
        "X-Drift-Report":selected,
      },
      body:new Blob([before, after]),
    });
    const data = await reply.json();
    if (!reply.ok) {
      show(data.message || "Could not complete the comparison.", "error");
      return;
    }
    render(data);
  } catch {
    show("Could not reach the local comparison service. Check that it is running and try again.", "error");
  } finally {
    for (const item of inputs) item.disabled = false;
    working = false;
  }
});

byId("download").addEventListener("click", () => {
  if (!result) return;
  const url = URL.createObjectURL(new Blob([JSON.stringify(result, null, 2) + "\n"],
    {type:"application/json"}));
  const link = document.createElement("a");
  link.href = url;
  link.download = `sql-drift-${result.report}.json`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
});

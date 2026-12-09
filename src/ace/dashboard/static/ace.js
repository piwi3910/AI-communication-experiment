// Dashboard behaviour: live run table (server-sent events), run controls, charts.
// No agent-written text is ever inserted as HTML: only textContent.
"use strict";

function cell(text) {
  const td = document.createElement("td");
  td.textContent = text;
  return td;
}

function pill(status) {
  const span = document.createElement("span");
  span.className = "pill " + status;
  span.textContent = status;
  return span;
}

async function control(runId, action) {
  const r = await fetch(`/api/runs/${runId}/${action}`, {
    method: "POST",
    credentials: "same-origin",
  });
  if (!r.ok) alert(`${action} failed: ${r.status}`);
}

function controls(runId, status) {
  const td = document.createElement("td");
  const actions =
    status === "paused"
      ? ["resume", "cancel"]
      : ["pending", "running"].includes(status)
        ? ["pause", "cancel"]
        : [];
  for (const action of actions) {
    const b = document.createElement("button");
    b.className = action === "cancel" ? "link danger-link" : "link";
    b.textContent = action;
    b.style.marginRight = "0.6rem";
    b.addEventListener("click", () => control(runId, action));
    td.appendChild(b);
  }
  return td;
}

function renderRuns(table, runs) {
  const body = table.querySelector("tbody");
  body.replaceChildren();
  runs.sort((a, b) =>
    (a.label + a.seed).localeCompare(b.label + b.seed, undefined, {
      numeric: true,
    }),
  );
  for (const r of runs) {
    const tr = document.createElement("tr");
    const name = document.createElement("td");
    const a = document.createElement("a");
    a.href = `/ui/runs/${r.id}`;
    a.textContent = r.label;
    name.appendChild(a);
    tr.appendChild(name);
    tr.appendChild(cell(r.seed));
    const st = document.createElement("td");
    st.appendChild(pill(r.status));
    if (r.pause_requested && r.status !== "paused")
      st.appendChild(pill("pause requested"));
    if (r.cancel_requested && r.status !== "cancelled")
      st.appendChild(pill("cancel requested"));
    tr.appendChild(st);
    tr.appendChild(cell(r.generation ?? ""));
    const prog = document.createElement("td");
    if (r.planned) {
      const p = document.createElement("progress");
      p.max = r.planned;
      p.value = r.episodes;
      prog.appendChild(p);
      prog.appendChild(document.createTextNode(` ${r.episodes}/${r.planned}`));
    } else {
      prog.textContent = `${r.episodes} episodes`;
    }
    tr.appendChild(prog);
    tr.appendChild(controls(r.id, r.status));
    if (r.error) tr.title = r.error;
    body.appendChild(tr);
  }
}

function liveRuns() {
  const table = document.getElementById("runs");
  if (!table) return;
  const id = table.dataset.experiment;
  const live = document.getElementById("live");
  fetch(`/api/experiments/${id}/progress`, { credentials: "same-origin" })
    .then((r) => r.json())
    .then((runs) => renderRuns(table, runs));
  const source = new EventSource(`/api/experiments/${id}/events`);
  let wasLive = false;
  source.addEventListener("progress", (e) => {
    live.hidden = false;
    wasLive = true;
    renderRuns(table, JSON.parse(e.data));
  });
  source.addEventListener("done", () => {
    source.close();
    live.hidden = true;
    if (wasLive) setTimeout(() => location.reload(), 800); // refresh results
  });
  source.onerror = () => {
    live.hidden = true;
  };
}

function runControls() {
  const box = document.querySelector(".controls[data-run]");
  if (!box) return;
  for (const b of box.querySelectorAll("button[data-action]")) {
    b.addEventListener("click", async () => {
      await control(box.dataset.run, b.dataset.action);
      location.reload();
    });
  }
}

const LAYOUT = {
  margin: { l: 56, r: 16, t: 40, b: 48 },
  font: { size: 12 },
  showlegend: false,
};

function paretoChart(el, arms, key, title, axis) {
  const pts = arms.filter((a) => a[key] !== null && a.accuracy !== null);
  const trace = {
    x: pts.map((a) => a[key]),
    y: pts.map((a) => a.accuracy),
    text: pts.map((a) => a.label),
    mode: "markers+text",
    textposition: "top center",
    type: "scatter",
    marker: {
      size: 11,
      symbol: pts.map((a) => (a.pareto ? "star" : "circle")),
      color: pts.map((a) => (a.pareto ? "#0969da" : "#8c959f")),
    },
    error_y: {
      type: "data",
      symmetric: false,
      array: pts.map((a) => a.accuracy_plus ?? 0),
      arrayminus: pts.map((a) => a.accuracy_minus ?? 0),
      thickness: 1,
    },
    hovertemplate:
      "%{text}<br>" + axis + ": %{x:.1f}<br>accuracy: %{y:.3f}<extra></extra>",
  };
  Plotly.newPlot(
    el,
    [trace],
    {
      ...LAYOUT,
      title: { text: title },
      xaxis: { title: axis },
      yaxis: { title: "field accuracy (95% CI)", range: [0, 1.08] },
    },
    { displayModeBar: false, responsive: true },
  );
}

function charts() {
  const box = document.getElementById("charts");
  if (!box || typeof Plotly === "undefined") return;
  const { arms } = JSON.parse(box.dataset.charts);
  paretoChart(
    "pareto-bytes",
    arms,
    "bytes",
    "Bytes against accuracy",
    "mean amortized bytes per episode",
  );
  paretoChart(
    "pareto-tokens",
    arms,
    "tokens",
    "Tokens against accuracy",
    "tokens per success",
  );
  paretoChart(
    "pareto-latency",
    arms,
    "latency",
    "Latency against accuracy",
    "median episode seconds",
  );
  const labels = arms.map((a) => a.label);
  Plotly.newPlot(
    "scores",
    [
      {
        name: "success rate",
        type: "bar",
        x: labels,
        y: arms.map((a) => a.success),
        error_y: {
          type: "data",
          symmetric: false,
          array: arms.map((a) => a.success_plus ?? 0),
          arrayminus: arms.map((a) => a.success_minus ?? 0),
        },
      },
      {
        name: "field accuracy",
        type: "bar",
        x: labels,
        y: arms.map((a) => a.accuracy),
        error_y: {
          type: "data",
          symmetric: false,
          array: arms.map((a) => a.accuracy_plus ?? 0),
          arrayminus: arms.map((a) => a.accuracy_minus ?? 0),
        },
      },
    ],
    {
      ...LAYOUT,
      showlegend: true,
      barmode: "group",
      title: {
        text: "Score breakdown per arm (95% CI; star = Pareto-optimal)",
      },
      yaxis: { range: [0, 1.08] },
    },
    { displayModeBar: false, responsive: true },
  );
}

function lineage() {
  const el = document.getElementById("lineage");
  if (!el || typeof Plotly === "undefined") return;
  const g = JSON.parse(el.dataset.graph);
  const edges = g.edges.map((e) => ({
    x: e.x,
    y: e.y,
    mode: "lines",
    type: "scatter",
    line: { color: "#d1d9e0", width: 2 },
    hoverinfo: "skip",
  }));
  const nodes = {
    x: g.nodes.map((n) => n.x),
    y: g.nodes.map((n) => n.y),
    text: g.nodes.map((n) => n.label),
    customdata: g.nodes.map((n) => [n.status, n.decision ?? "not evaluated"]),
    mode: "markers+text",
    textposition: "top center",
    type: "scatter",
    marker: {
      size: 16,
      color: g.nodes.map((n) => n.color),
      symbol: g.nodes.map((n) =>
        n.decision === "promote" ? "star" : "circle",
      ),
      line: { width: 1, color: "#fff" },
    },
    hovertemplate:
      "%{text}<br>%{customdata[0]} · %{customdata[1]}<extra></extra>",
  };
  Plotly.newPlot(
    el,
    [...edges, nodes],
    {
      ...LAYOUT,
      xaxis: { title: "order proposed", dtick: 1 },
      yaxis: { title: "descent depth", dtick: 1 },
    },
    { displayModeBar: false, responsive: true },
  );
  el.on("plotly_click", (ev) => {
    const i = ev.points[0].pointIndex;
    const node = g.nodes[i];
    if (node && ev.points[0].curveNumber === edges.length)
      location.href = `/ui/protocols/${node.id}`;
  });
}

window.addEventListener("DOMContentLoaded", () => {
  liveRuns();
  runControls();
  charts();
  lineage();
});

/* Offline VXLAN/EVPN troubleshooting SPA — vanilla JS, no dependencies. */
(function () {
  "use strict";

  const META = window.STEPS_META;
  const SCENARIO = window.SCENARIO;
  const VTEP_MAP = Object.fromEntries(SCENARIO.vteps.map((v) => [v.id, v]));
  let current = 0;
  let lastForm = { vni: "100", mac: "00:1a:2b:3c:4d:5e" };

  const $ = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  /** Escape a value for use inside a double-quoted HTML attribute. */
  const attr = (s) => String(s).replace(/[&<>"]/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;",
  }[c]));

  // --------------------------------------------------------------------------
  // navigation
  // --------------------------------------------------------------------------

  const select = $("step-select");
  META.forEach((s) => {
    const opt = document.createElement("option");
    opt.value = s.index;
    opt.textContent = `${s.index} · ${s.title}`;
    select.appendChild(opt);
  });

  function gotoStep(idx) {
    idx = Math.max(0, Math.min(META.length - 1, idx));
    current = idx;
    Promise.all([
      fetch(`/api/steps/${idx}`).then((r) => r.json()),
      fetch(
        `/api/probe?step=${idx}&vni=${encodeURIComponent(lastForm.vni)}` +
        `&mac=${encodeURIComponent(lastForm.mac)}`
      ).then((r) => r.json()),
    ])
      .then(([step, probeData]) => {
        renderStep(step);
        syncGroupingStep(step);
        if (probeData.error) {
          renderProbeError(probeData.error);
        } else {
          renderProbe(probeData);
        }
      })
      .catch((e) => renderProbeError(String(e)));
  }

  $("btn-first").addEventListener("click", () => gotoStep(0));
  $("btn-prev").addEventListener("click", () => gotoStep(current - 1));
  $("btn-next").addEventListener("click", () => gotoStep(current + 1));
  $("btn-last").addEventListener("click", () => gotoStep(META.length - 1));
  select.addEventListener("change", (e) => gotoStep(Number(e.target.value)));
  document.addEventListener("keydown", (e) => {
    if (e.target.tagName === "INPUT") return;
    if (e.key === "ArrowLeft") gotoStep(current - 1);
    if (e.key === "ArrowRight") gotoStep(current + 1);
  });

  // --------------------------------------------------------------------------
  // step rendering
  // --------------------------------------------------------------------------

  function renderStep(step) {
    select.value = step.index;
    $("step-label").textContent = `步骤 ${step.index} / ${META.length - 1}`;
    $("step-title").textContent = step.title;
    $("step-narrative").textContent = step.narrative;

    // actual attachment
    const body = $("attach-body");
    body.innerHTML = "";
    if (step.attachment.length === 0) {
      body.innerHTML = `<tr><td colspan="3" class="empty">（无接入记录）</td></tr>`;
    }
    step.attachment.forEach((a) => {
      const tr = document.createElement("tr");
      tr.innerHTML =
        `<td>${a.vni}</td><td><code>${esc(a.mac)}</code></td>` +
        `<td><strong>${esc(a.vtep)}</strong> <span class="dim">${esc(VTEP_MAP[a.vtep]?.ip || "")}</span></td>`;
      body.appendChild(tr);
    });

    $("attach-log").innerHTML = step.attachment_log
      .map(
        (l) => `<div class="tl-item ${l.action}">
          <span class="tl-step">步${l.step}</span>
          <span class="badge ${l.action}">${l.action === "attached" ? "接入" : "断开"}</span>
          VNI ${l.vni} · <code>${esc(l.mac)}</code>
          ${l.before ? `离开 ${esc(l.before)}` : ""}
          ${l.after ? `→ 接入 ${esc(l.after)}` : "→ （未接入）"}
        </div>`
      )
      .join("");

    // RIBs
    $("ribs").innerHTML = step.vteps
      .map((v) => {
        const routes = step.ribs[v.id] || [];
        const rows = routes.length
          ? routes
              .map(
                (r) => `<tr>
                    <td>${r.vni}</td>
                    <td><code>${esc(r.mac)}</code></td>
                    <td>${esc(r.origin)}</td>
                    <td>${r.seq}</td>
                    <td class="dim">步${r.received_step}</td>
                  </tr>`
              )
              .join("")
          : `<tr><td colspan="5" class="empty">（RIB 为空）</td></tr>`;
        return `<div class="rib-block">
            <h3>${esc(v.id)} <span class="dim">${esc(v.ip)}</span></h3>
            <table class="data">
              <thead><tr><th>VNI</th><th>MAC</th><th>通告来源</th><th>移动序号</th><th>学习步</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </div>`;
      })
      .join("");

    // per-VTEP events of this step
    $("events").innerHTML = step.vteps
      .map((v) => {
        const evs = step.events[v.id] || [];
        if (!evs.length) return "";
        const items = evs
          .map((e) => {
            const cls = e.kind === "advertise" ? "adv" : "wd";
            const label = e.kind === "advertise" ? "通告" : "撤回";
            const effectMap = {
              installed: "新装入",
              updated: "更新（更高/同序号）",
              ignored_lower_seq: "忽略（序号更低）",
              withdrawn: "已撤回",
              no_match: "无匹配，忽略",
            };
            return `<li>
              <span class="badge ${cls}">${label}</span>
              VNI ${e.vni} · <code>${esc(e.mac)}</code> · 来源 ${esc(e.origin)}
              · seq ${e.seq} · <em>${esc(effectMap[e.effect] || e.effect)}</em>
            </li>`;
          })
          .join("");
        return `<div class="rib-block"><h3>${esc(v.id)} 收到的事件</h3><ul class="evlist">${items}</ul></div>`;
      })
      .filter(Boolean)
      .join("") || `<p class="empty">本步无 EVPN 控制面事件。</p>`;
  }

  // --------------------------------------------------------------------------
  // probe
  // --------------------------------------------------------------------------

  $("probe-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const vni = $("in-vni").value.trim();
    const mac = $("in-mac").value.trim();
    lastForm = { vni, mac };
    fetch(
      `/api/probe?step=${current}&vni=${encodeURIComponent(vni)}` +
      `&mac=${encodeURIComponent(mac)}`
    )
      .then((r) => r.json())
      .then((d) => (d.error ? renderProbeError(d.error) : renderProbe(d)))
      .catch((err) => renderProbeError(String(err)));
  });

  document.querySelectorAll(".chip").forEach((btn) =>
    btn.addEventListener("click", () => {
      $("in-vni").value = btn.dataset.vni;
      $("in-mac").value = btn.dataset.mac;
      lastForm = { vni: btn.dataset.vni, mac: btn.dataset.mac };
      $("probe-form").requestSubmit();
    })
  );

  function renderProbeError(msg) {
    $("probe-results").innerHTML =
      `<div class="probe-error">输入有误：${esc(msg)}</div>`;
  }

  function renderProbe(data) {
    const actualTxt = data.actual_vtep
      ? `${esc(data.actual_vtep)} 的 VNI ${data.vni}`
      : "该 (VNI, MAC) 当前无实际接入";
    const header = `<div class="probe-head">
        查询：VNI <strong>${data.vni}</strong> · MAC <code>${esc(data.mac)}</code>
        ｜数据面实际位置：<strong>${actualTxt}</strong>
      </div>`;
    const cards = data.results
      .map((r) => {
        const sel = r.selected_vtep
          ? `${esc(r.selected_vtep)}` +
            (r.selected_route
              ? ` <span class="dim">(seq ${r.selected_route.seq}，步${r.selected_route.received_step} 学到)</span>`
              : "")
          : `<span class="dim">无 — RIB 查空</span>`;
        const cls = r.delivered ? "ok" : "drop";
        const verdict = r.delivered
          ? `<span class="verdict ok">✔ 投递成功</span>`
          : `<span class="verdict drop">✘ 丢包：${esc(stageLabel(r.drop_stage))}</span>`;
        return `<div class="sender-card ${cls}">
            <h3>发端 ${esc(r.sender)} <span class="dim">${esc(VTEP_MAP[r.sender]?.ip || "")}</span></h3>
            <p>选中的目的 VTEP：${sel}</p>
            <p>${verdict}</p>
            <p class="detail">${esc(r.detail)}</p>
          </div>`;
      })
      .join("");
    $("probe-results").innerHTML = header + `<div class="sender-grid">${cards}</div>`;
  }

  function stageLabel(stage) {
    return {
      ingress_lookup_miss: "入向 RIB 查空（首个丢包环节：入端封装失败）",
      egress_vni_miss: "出端 VNI 接入查空（首个丢包环节：解封装后丢弃）",
    }[stage] || stage;
  }

  // --------------------------------------------------------------------------
  // multicast grouping trial
  // --------------------------------------------------------------------------

  const G = {
    groups: ["239.1", "239.2", "239.3", "239.4"],
    caps: { leaf1: 100, leaf2: 100, leaf3: 100, leaf4: 100 },
    existing: [],   // {vni, group, sender, rate}
    pending: [],    // {vni, members:[], sender, rate}
    lastStep: null,
    lastResult: null,
  };

  function syncGroupingStep(step) {
    G.lastStep = step;
    const byVni = step.attachment_members || {};
    const existing = new Map(G.existing.map((x) => [x.vni, x]));
    G.existing = Object.keys(byVni)
      .map(Number)
      .sort((a, b) => a - b)
      .map((vni) => {
        const members = byVni[vni].members;
        const prev = existing.get(vni);
        const sender = prev && members.includes(prev.sender) ? prev.sender : members[0];
        return {
          vni,
          members,
          macs: byVni[vni].macs,
          group: prev && G.groups.includes(prev.group) ? prev.group : G.groups[0],
          sender,
          rate: prev ? prev.rate : 0,
        };
      });
    renderGroupEditor();
    renderCapEditor();
    renderExistingEditor();
    // A plan belongs to one step's attachment table: never carry it over.
    G.lastResult = null;
    $("grouping-result").innerHTML =
      `<p class="empty">步骤已切换，成员来自当前步骤的实际接入表；请重新试算。</p>`;
    setSolveStatus("");
  }

  function renderGroupEditor() {
    const box = $("group-editor");
    box.innerHTML = "";
    G.groups.forEach((name, i) => {
      const row = document.createElement("div");
      row.className = "group-row";
      row.innerHTML =
        `<span class="idx">${i + 1}</span>
         <input type="text" value="${attr(name)}" spellcheck="false" data-i="${i}"
                aria-label="用组标识">
         <button type="button" class="icon" title="移除该组" data-i="${i}">✕</button>`;
      box.appendChild(row);
    });
    box.querySelectorAll("input").forEach((input) =>
      input.addEventListener("change", () => {
        const next = input.value.trim();
        const i = Number(input.dataset.i);
        if (!next) {
          input.value = G.groups[i];
          setSolveStatus("组标识不能为空", true);
          return;
        }
        if (G.groups.some((g, j) => j !== i && g === next)) {
          input.value = G.groups[i];
          setSolveStatus(`组标识重复：${next}`, true);
          return;
        }
        const old = G.groups[i];
        G.groups[i] = next;
        G.existing.forEach((x) => { if (x.group === old) x.group = next; });
        setSolveStatus("");
        renderGroupEditor();
        renderExistingEditor();
      })
    );
    box.querySelectorAll(".icon").forEach((btn) =>
      btn.addEventListener("click", () => removeGroup(Number(btn.dataset.i)))
    );
    $("btn-add-group").disabled = G.groups.length >= 4;
  }

  function removeGroup(i) {
    if (G.groups.length <= 1) {
      setSolveStatus("至少保留 1 个可用组", true);
      return;
    }
    const name = G.groups[i];
    if (G.existing.some((x) => x.group === name)) {
      setSolveStatus(`组 ${name} 仍被已有 VNI 使用；已有 VNI 必须保留原组，不能删`, true);
      return;
    }
    G.groups.splice(i, 1);
    setSolveStatus("");
    renderGroupEditor();
  }

  function renderCapEditor() {
    const box = $("cap-editor");
    box.innerHTML = SCENARIO.vteps
      .map(
        (v) => `<label class="cap-row">
            <span>${esc(v.id)} <span class="dim">${esc(v.ip)}</span></span>
            <input type="number" min="0" step="1" data-cap="${esc(v.id)}"
                   value="${G.caps[v.id] ?? 100}" aria-label="${esc(v.id)} 接收上限 Mbps">
            <span class="unit">Mbps</span>
          </label>`
      )
      .join("");
    box.querySelectorAll("input").forEach((input) =>
      input.addEventListener("input", () => {
        const v = input.dataset.cap;
        const raw = input.value.trim();
        // keep the model on integers; an empty/decimal box blocks solving
        G.caps[v] = /^[0-9]+$/.test(raw) ? Number(raw) : null;
        setSolveStatus("");
      })
    );
  }

  function renderExistingEditor() {
    const box = $("existing-editor");
    if (!G.existing.length) {
      box.innerHTML = `<p class="empty">当前步骤的实际接入表里没有 VNI。</p>`;
      return;
    }
    const groupOpts = (current) =>
      `<option value=""${current ? "" : " selected"} disabled>（请选择原组）</option>` +
      G.groups
        .map(
          (g) =>
            `<option value="${attr(g)}"${g === current ? " selected" : ""}>${esc(g)}</option>`
        )
        .join("");
    box.innerHTML = G.existing
      .map(
        (x, i) => `<div class="vni-row existing">
            <div class="vni-head">
              <strong>VNI ${x.vni}</strong>
              <span class="dim">已接入：${x.members.map(esc).join("、")}</span>
              <span class="tag">原组（固定）</span>
            </div>
            <div class="vni-fields">
              <label>组
                <select data-existing="${i}" data-field="group">${groupOpts(x.group)}</select>
              </label>
              <label>发端
                <select data-existing="${i}" data-field="sender">
                  ${x.members
                    .map(
                      (m) =>
                        `<option value="${attr(m)}"${m === x.sender ? " selected" : ""}>${esc(m)}</option>`
                    )
                    .join("")}
                </select>
              </label>
              <label>广播速率
                <input type="number" min="0" step="1" data-existing="${i}" data-field="rate"
                       value="${x.rate}" aria-label="VNI ${x.vni} 广播速率 Mbps">
                <span class="unit">Mbps</span>
              </label>
            </div>
          </div>`
      )
      .join("");
    box.querySelectorAll("[data-existing]").forEach((el) =>
      el.addEventListener("change", () => {
        const i = Number(el.dataset.existing);
        const field = el.dataset.field;
        if (field === "rate") {
          const raw = el.value.trim();
          G.existing[i].rate = /^[0-9]+$/.test(raw) ? Number(raw) : null;
          renderExistingEditor();
        } else {
          G.existing[i][field] = el.value;
        }
        setSolveStatus("");
      })
    );
  }

  function renderNewEditor() {
    const box = $("new-editor");
    if (!G.pending.length) {
      box.innerHTML = `<p class="empty">暂无待开通 VNI；点击下方按钮添加（至多 8 个）。</p>`;
      $("btn-add-new").disabled = false;
      return;
    }
    box.innerHTML = G.pending
      .map((n, i) => {
        const memberOpts = SCENARIO.vteps
          .map(
            (v) => `<label class="chk">
                <input type="checkbox" data-new="${i}" data-vtep="${esc(v.id)}"
                  ${n.members.includes(v.id) ? "checked" : ""}> ${esc(v.id)}
              </label>`
          )
          .join("");
        const senderOpts = n.members
          .map(
            (m) =>
              `<option value="${attr(m)}"${m === n.sender ? " selected" : ""}>${esc(m)}</option>`
          )
          .join("");
        return `<div class="vni-row">
            <div class="vni-head">
              <strong>待开通 #${i + 1}</strong>
              <label>VNI
                <input type="number" min="1" step="1" class="vni-num"
                       data-new="${i}" data-field="vni" value="${n.vni ?? ""}"
                       aria-label="待开通 VNI 编号">
              </label>
              <button type="button" class="icon" data-remove-new="${i}" title="移除">✕</button>
            </div>
            <div class="vni-fields">
              <div class="members"><span class="lbl">成员</span>${memberOpts}
                ${n.members.length ? "" : `<span class="warn">请至少勾选一个 VTEP</span>`}
              </div>
              <label>发端
                <select data-new="${i}" data-field="sender">${senderOpts}</select>
              </label>
              <label>广播速率
                <input type="number" min="0" step="1" data-new="${i}" data-field="rate"
                       value="${n.rate}" aria-label="待开通 VNI 广播速率 Mbps">
                <span class="unit">Mbps</span>
              </label>
            </div>
          </div>`;
      })
      .join("");
    $("btn-add-new").disabled = G.pending.length >= 8;

    box.querySelectorAll("[data-remove-new]").forEach((btn) =>
      btn.addEventListener("click", () => {
        G.pending.splice(Number(btn.dataset.removeNew), 1);
        renderNewEditor();
        setSolveStatus("");
      })
    );
    box.querySelectorAll("[data-new]").forEach((el) =>
      el.addEventListener("change", () => {
        const i = Number(el.dataset.new);
        const item = G.pending[i];
        if (el.type === "checkbox") {
          const v = el.dataset.vtep;
          item.members = el.checked
            ? [...new Set([...item.members, v])]
            : item.members.filter((m) => m !== v);
          if (!item.members.includes(item.sender)) {
            item.sender = item.members[0] || null;
          }
          setSolveStatus("");
          renderNewEditor();
          return;
        }
        const field = el.dataset.field;
        const raw = el.value.trim();
        if (field === "vni") item.vni = raw === "" ? null : Number(raw);
        else if (field === "rate") item.rate = /^[0-9]+$/.test(raw) ? Number(raw) : null;
        else item.sender = el.value;
        setSolveStatus("");
      })
    );
  }

  function addPending(template = {}) {
    if (G.pending.length >= 8) return;
    const members = template.members || [SCENARIO.vteps[0].id];
    G.pending.push({
      vni: template.vni ?? null,
      members,
      sender: template.sender && members.includes(template.sender) ? template.sender : members[0],
      rate: template.rate ?? 0,
    });
    renderNewEditor();
  }

  $("btn-add-new").addEventListener("click", () => addPending());

  $("btn-reset-caps").addEventListener("click", () => {
    SCENARIO.vteps.forEach((v) => { G.caps[v.id] = 100; });
    renderCapEditor();
    setSolveStatus("");
  });

  function setSolveStatus(msg, isError = false) {
    const el = $("solve-status");
    el.textContent = msg || "";
    el.className = "solve-status" + (msg ? (isError ? " error" : " ok") : "");
  }

  // The two built-in demo inputs, kept in JS so they follow the current step's
  // actual members for the existing VNIs.
  function samplePlan(overloaded) {
    SCENARIO.vteps.forEach((v) => { G.caps[v.id] = 120; });
    G.groups = ["239.1", "239.2", "239.3", "239.4"];
    const byVni = (G.lastStep && G.lastStep.attachment_members) || {};
    G.existing = Object.keys(byVni)
      .map(Number)
      .sort((a, b) => a - b)
      .map((vni) => {
        const members = byVni[vni].members;
        return {
          vni,
          members,
          group: vni === 100 ? "239.1" : "239.2",
          sender: members[0],
          rate: 10,
        };
      });
    if (overloaded) {
      G.caps.leaf1 = 10; // below the unavoidable existing traffic already
    }
    G.pending = [
      { vni: 300, members: ["leaf1", "leaf2"], sender: "leaf1", rate: 20, },
      { vni: 301, members: ["leaf3", "leaf4"], sender: "leaf3", rate: 20, },
      { vni: 302, members: ["leaf2", "leaf4"], sender: "leaf2", rate: 15, },
      { vni: 303, members: ["leaf1", "leaf3"], sender: "leaf3", rate: 15, },
    ];
    renderGroupEditor();
    renderCapEditor();
    renderExistingEditor();
    renderNewEditor();
    setSolveStatus("");
    $("grouping-result").innerHTML =
      `<p class="empty">样例已填入${overloaded ? "（leaf1 上限 10 Mbps，低于必有流量，必然超限）" : ""}，点击“试算分配”。</p>`;
    if (overloaded) setSolveStatus("该样例故意让 leaf1 超限，用来演示无解与撤下旧方案", true);
  }

  $("btn-sample-ok").addEventListener("click", () => samplePlan(false));
  $("btn-sample-bad").addEventListener("click", () => samplePlan(true));

  function buildPayload() {
    const errors = [];
    if (!G.groups.length) errors.push("至少需要 1 个可用组");
    for (const group of G.groups) if (!group.trim()) errors.push("组标识不能为空");
    if (new Set(G.groups).size !== G.groups.length) errors.push("组标识不能重复");

    const caps = {};
    SCENARIO.vteps.forEach((v) => {
      const cap = G.caps[v.id];
      if (cap === null || cap === undefined) errors.push(`${v.id} 的上限必须是整数 Mbps`);
      else caps[v.id] = cap;
    });

    const existing = G.existing.map((x) => {
      if (x.rate === null || x.rate === undefined) errors.push(`已有 VNI ${x.vni} 的速率必须是整数`);
      if (!G.groups.includes(x.group)) errors.push(`已有 VNI ${x.vni} 的原组不在可用组中`);
      return { vni: x.vni, group: x.group, sender: x.sender, rate: x.rate };
    });

    const seen = new Set(G.existing.map((x) => x.vni));
    const list = G.pending.map((n, i) => {
      const label = `待开通 #${i + 1}`;
      if (!n.vni || !Number.isInteger(n.vni)) errors.push(`${label} 的 VNI 必须是正整数`);
      else if (seen.has(n.vni)) errors.push(`${label} 的 VNI ${n.vni} 重复`);
      else seen.add(n.vni);
      if (!n.members.length) errors.push(`${label} 至少需要一个成员`);
      if (!n.members.includes(n.sender)) errors.push(`${label} 的发端必须是本 VNI 成员`);
      if (n.rate === null || n.rate === undefined) errors.push(`${label} 的速率必须是整数 Mbps`);
      return {
        vni: n.vni, members: n.members, sender: n.sender, rate: n.rate,
      };
    });
    return { errors, payload: { groups: G.groups, caps, existing, new: list } };
  }

  function solveGrouping() {
    const built = buildPayload();
    if (built.errors.length) {
      setSolveStatus(built.errors[0], true);
      return;
    }
    setSolveStatus("计算中…");
    fetch(`/api/grouping?step=${current}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(built.payload),
    })
      .then((r) => r.json().then((body) => ({ status: r.status, body })))
      .then(({ status, body }) => {
        if (status !== 200) {
          setSolveStatus(body.error || "请求失败", true);
          return;
        }
        setSolveStatus(`已核算 ${body.summary.combinations_checked} 种分组组合`);
        G.lastResult = body;
        renderGrouping(body);
      })
      .catch((e) => setSolveStatus(String(e), true));
  }

  function renderGrouping(data) {
    const box = $("grouping-result");
    if (!data.feasible) {
      // Never show a stale plan next to "no solution": the plan is withdrawn.
      const rows = data.vteps
        .map(
          (v) => `<tr class="${v.min_possible_load !== null && v.min_possible_load > v.cap ? "over" : ""}">
              <td><strong>${esc(v.id)}</strong></td>
              <td>${v.cap}</td>
              <td>${v.min_possible_load === null ? "—" : v.min_possible_load}</td>
              <td>${v.baseline_load}</td>
              <td>${v.min_possible_load !== null && v.min_possible_load > v.cap ? `超出 ${v.min_possible_load - v.cap}` : "—"}</td>
            </tr>`
        )
        .join("");
      box.innerHTML = `<div class="no-solution">
          <h3>✘ 无解 — 旧方案已撤下</h3>
          <p>${esc(data.reason)}</p>
          <p class="dim tiny">下表的“最低可达接收”是把每个端点各自的最优情况单算出来的下限；
            共组时各 VNI 的接收范围会叠加，因此它们未必能同时成立。没有输出任何分配。</p>
          <table class="data">
            <thead><tr><th>VTEP</th><th>上限 Mbps</th><th>最低可达接收</th><th>仅已有 VNI 流量</th><th>超出</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>`;
      return;
    }

    const groupRows = data.groups
      .filter((g) => (g.existing_vnis.length + g.new_vnis.length) > 0)
      .map(
        (g) => `<tr>
            <td><strong>${esc(g.group)}</strong></td>
            <td>${g.existing_vnis.length ? `已有 ${g.existing_vnis.join("、")}` : ""}
                ${g.existing_vnis.length && g.new_vnis.length ? " ｜ " : ""}
                ${g.new_vnis.length ? `新开 ${g.new_vnis.join("、")}` : ""}</td>
            <td>${g.scope.map(esc).join("、") || "—"}</td>
            <td>${g.vnis.join("、")}</td>
          </tr>`
      )
      .join("");

    const vniRows = data.vnis
      .map(
        (v) => `<tr>
            <td><strong>${v.vni}</strong> <span class="tag ${v.kind === "existing" ? "old" : "new"}">${v.kind === "existing" ? "已有" : "新开"}</span></td>
            <td>${esc(v.group)}</td>
            <td>${v.members.map(esc).join("、")}</td>
            <td>${esc(v.sender)}</td>
            <td>${v.rate}</td>
            <td>${v.receivers.map(esc).join("、") || "—"}</td>
            <td>${v.cross_receivers.length ? v.cross_receivers.map(esc).join("、") : "—"}</td>
            <td>${v.cross_rate}</td>
          </tr>`
      )
      .join("");

    const vtepRows = data.vteps
      .map(
        (v) => `<tr class="${v.load > v.cap ? "over" : ""}">
            <td><strong>${esc(v.id)}</strong></td>
            <td>${v.load} / ${v.cap}</td>
            <td>${v.own}</td>
            <td>${v.cross}</td>
            <td>${v.baseline_load}</td>
            <td>${v.new_load}</td>
            <td>${v.headroom}</td>
            <td>${v.utilization_pct === null ? "—" : v.utilization_pct + "%"}</td>
          </tr>`
      )
      .join("");

    const sum = data.summary;
    const extra = sum.co_group_extra_cross_mbps;
    box.innerHTML = `<div class="solution">
        <h3>✔ 可行分配（共组新增旧流量 ${extra >= 0 ? "+" : ""}${extra} Mbps，总量 ${sum.total_cross_mbps} Mbps 最小）</h3>
        <p class="dim tiny">
          优化目标 = 所有 VNI 发往非本 VNI 成员的速率之和（已有 VNI 部分从
          ${sum.baseline_existing_cross_mbps} Mbps 增至 ${sum.existing_cross_mbps} Mbps）；
          新开 VNI 部分 ${sum.new_cross_mbps} Mbps。已检查 ${sum.combinations_checked} 种分组组合，
          取最优且全部端点不超限。
        </p>
      </div>
      <h3>分组结果</h3>
      <table class="data">
        <thead><tr><th>组</th><th>组内 VNI</th><th>接收范围（成员并集）</th><th>全部 VNI</th></tr></thead>
        <tbody>${groupRows}</tbody>
      </table>
      <h3>逐 VNI 明细</h3>
      <table class="data">
        <thead><tr><th>VNI</th><th>组</th><th>本 VNI 成员</th><th>发端</th><th>速率 Mbps</th><th>帧的接收端（除发端）</th><th>其中非本 VNI 成员</th><th>外溢速率 Mbps</th></tr></thead>
        <tbody>${vniRows}</tbody>
      </table>
      <h3>各 VTEP 接收速率（Mbps）</h3>
      <p class="dim tiny">“本 VNI / 外溢”是按该帧是否为接收端所属 VNI 拆分；外溢流量也计入上限。容量上限为整数 Mbps。</p>
      <table class="data">
        <thead><tr><th>VTEP</th><th>接收 / 上限</th><th>本 VNI</th><th>外溢（非本 VNI）</th><th>仅已有 VNI</th><th>新开部分</th><th>余量</th><th>利用率</th></tr></thead>
        <tbody>${vtepRows}</tbody>
      </table>`;
  }

  $("btn-solve").addEventListener("click", solveGrouping);
  renderNewEditor();

  // initial load
  gotoStep(0);
})();

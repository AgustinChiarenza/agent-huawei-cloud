// =========================================================================
// Vista "Solución" — página long-form de explicación. Show/hide + ejemplos.
// =========================================================================
import { EXAMPLES, loadExample } from "./agents.js";
import { initArchitecture, architectureStats } from "./architecture.js";
import { esc } from "./dom.js";
import { highlightHcl } from "./render.js";
import { tfMark, bolt, shield, cloud, refresh, file as fileIcon } from "./icons.js";

let built = false;

function exampleIcon(kind) {
  const k = {
    ecs: '<rect x="3" y="4" width="18" height="6" rx="1.5"/><rect x="3" y="13" width="18" height="6" rx="1.5"/><circle cx="7" cy="7" r="0.8" fill="currentColor" stroke="none"/><circle cx="7" cy="16" r="0.8" fill="currentColor" stroke="none"/>',
    obs: '<path d="M4 7l8-4 8 4-8 4-8-4z"/><path d="M4 12l8 4 8-4"/><path d="M4 17l8 4 8-4" opacity="0.5"/>',
    elb: '<circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1M5.6 18.4l2.1-2.1M16.3 7.7l2.1-2.1"/>',
    rds: '<ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v12c0 1.7 3.6 3 8 3s8-1.3 8-3V6"/><path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>',
    cce: '<rect x="3" y="3" width="8" height="8" rx="1.5"/><rect x="13" y="3" width="8" height="8" rx="1.5"/><rect x="3" y="13" width="8" height="8" rx="1.5"/><rect x="13" y="13" width="8" height="8" rx="1.5"/>',
    vpc: '<path d="M3 6h18M3 12h18M3 18h18" opacity="0.4"/><rect x="5" y="3" width="6" height="18" rx="1"/><rect x="13" y="3" width="6" height="18" rx="1"/>',
  };
  return `<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">${k[kind] || k.ecs}</svg>`;
}

function build() {
  if (built) return;
  const root = document.getElementById("solution-view");
  const examples = EXAMPLES.map((ex) =>
    `<button class="example-card" data-example="${esc(ex.prompt)}">
       <span class="example-ico">${exampleIcon(ex.icon)}</span>
       <span class="example-title">${esc(ex.title)}</span>
       <span class="example-prompt">${esc(ex.prompt)}</span>
     </button>`).join("");
  root.innerHTML = `
    <div class="solution-wrap">
      <header class="solution-hero">
        <span class="solution-mark">${tfMark(32)}</span>
        <h1>Cloud Copilot</h1>
        <p>A reactive copilot over your Huawei Cloud account. Not just a Terraform chat: an agent that watches your infrastructure, measures costs, generates code, and alerts you before you sleep on a billing ECS. Four lanes, one console.</p>
      </header>

      <section class="sol-block">
        <div class="sol-head"><span class="sol-ico">${bolt(20)}</span><h2>Four lanes, one agent</h2></div>
        <div class="sol-lanes">
          <div class="sol-lane"><span class="sol-lane-ico">${tfMark(20)}</span><h3>IaC</h3><p>Generate Terraform from natural language. The copilot writes <code>.tf</code> files one by one and runs <span class="empty-pipe">init → validate → plan → apply</span> with auto-remediation on failure.</p></div>
          <div class="sol-lane"><span class="sol-lane-ico">${cloud(20)}</span><h3>FinOps</h3><p>Exact BSS billing per service and per resource, multi-month history and decommissioned instances. Not an estimate: what Huawei actually charged.</p></div>
          <div class="sol-lane"><span class="sol-lane-ico">${refresh(20)}</span><h3>Ops</h3><p>Live inventory of the entire account (RMS) + real-time CloudEye metrics + MCP queries. Read-only by design: never mutates behind your back.</p></div>
          <div class="sol-lane"><span class="sol-lane-ico">${shield(20)}</span><h3>Insights</h3><p>A proactive loop runs detectors every few minutes (idle ECS, CPU spike, projected cost &gt; budget) and drafts alerts with the LLM. They land in the topbar — you don't have to go looking.</p></div>
        </div>
      </section>

      <section class="sol-block">
        <div class="sol-head"><span class="sol-ico">${refresh(20)}</span><h2>Reactive, not just reactive when you ask</h2></div>
        <p>The copilot runs in a backend loop. Each tick runs pure detectors over your account snapshot; new findings are deduped by fingerprint over 24 h and only those trigger an LLM-drafted insight. While you type in chat, the agent already detected the SHUTOFF ECS still billing and toasted you. Once a day it builds an automatic FinOps/SRE report.</p>
      </section>

      <section class="sol-block">
        <div class="sol-head"><span class="sol-ico">${shield(20)}</span><h2>Security</h2></div>
        <p>AK/SK credentials are entered at login and injected into the pipeline via environment (<code>TF_VAR_*</code>). The copilot <strong>never</strong> writes them into <code>.tf</code> code or persists them to disk: they live only in the backend session. Real resource mutation always goes through Terraform plan/apply — the MCP is read-only by hard allowlist.</p>
      </section>

      <section class="sol-block is-wide">
        <div class="sol-head"><span class="sol-ico">${cloud(20)}</span><h2>Architecture</h2></div>
        <p>Every block below is a module that exists, and the numbers on them are read from
          that code at load time — not written into this page. Click any block for what it
          does, how it does it and the file behind it, or take the guided tour.</p>
        <div class="arch-kpis" id="arch-kpis"></div>
        <div class="arch" id="architecture"></div>
      </section>

      <section class="sol-block">
        <div class="sol-head"><span class="sol-ico">${fileIcon(20)}</span><h2>IaC configuration example</h2></div>
        <p>The IaC lane generates one file per resource. Here's a typical output for an ECS with a security group — three files, navigable by tabs:</p>
        ${codeTabsHtml()}
      </section>

      <section class="sol-block">
        <div class="sol-head"><h2>Shortcuts</h2></div>
        <div class="example-grid">${examples}</div>
      </section>
    </div>
  `;
  // Delegación de ejemplos: cargan el input y pasan a la vista IaC.
  root.querySelectorAll("[data-example]").forEach((b) => {
    b.addEventListener("click", () => {
      loadExample(b.dataset.example);
      const iacBtn = document.getElementById("view-iac");
      if (iacBtn) iacBtn.click();
    });
  });
  // Tabs de code-block: activar panel de código correspondiente.
  root.querySelectorAll("[data-sol-tab]").forEach((tab) => {
    tab.addEventListener("click", () => {
      const name = tab.dataset.solTab;
      const wrap = tab.closest(".sol-code-tabbed");
      if (!wrap) return;
      wrap.querySelectorAll("[data-sol-tab]").forEach((t) =>
        t.classList.toggle("active", t.dataset.solTab === name));
      wrap.querySelectorAll(".sol-code-panel").forEach((p) =>
        p.classList.toggle("active", p.dataset.solPanel === name));
    });
  });
  // El diagrama se monta después del innerHTML — necesita sus nodos en el DOM.
  // No se await-ea: si la llamada tarda o falla, el resto de la página ya está
  // armado y el diagrama se resuelve solo con su propio aviso.
  initArchitecture(document.getElementById("architecture")).then(paintKpis);
  built = true;
}

/** Los KPIs, con los conteos que trajo el diagrama. */
function paintKpis() {
  const st = architectureStats();
  const el = document.getElementById("arch-kpis");
  if (!st || !el) return;
  const n = (v) => v.toLocaleString("en-US");
  el.innerHTML = [
    [n(st.kinds), "billable service kinds"],
    [n(st.prices), "prices in the catalog"],
    [n(st.flavors), "flavors resolved offline"],
    [`${st.regions}`, "Huawei regions covered"],
    [n(st.detectors), "detectors on the account"],
    [st.model, "model behind the agent"],
  ].map(([v, l]) =>
    `<div><span class="arch-kpi-v">${esc(String(v))}</span><span class="arch-kpi-l">${esc(l)}</span></div>`).join("");
}

/** Bloque de código tabbed (main.tf / variables.tf / outputs.tf) con sintaxis HCL. */
function codeTabsHtml() {
  const files = [
    { name: "main.tf", code: `resource "huaweicloud_compute_instance" "web" {
  name              = "web-01"
  image_id          = data.huaweicloud_images_image.default.id
  flavor_id         = "s6.large.1"
  security_group_ids = [huaweicloud_security_group.web.id]
  subnet_id         = huaweicloud_vpc_subnet.web.id
}

resource "huaweicloud_security_group" "web" {
  name = "sg-web"
}` },
    { name: "variables.tf", code: `variable "region" {
  type    = string
  default = "la-south-2"
}

variable "instance_count" {
  type    = number
  default = 1
}` },
    { name: "outputs.tf", code: `output "instance_id" {
  value = huaweicloud_compute_instance.web.id
}

output "security_group_id" {
  value = huaweicloud_security_group.web.id
}` },
  ];
  const tabs = files.map((f, i) =>
    `<button class="sol-code-tab${i === 0 ? " active" : ""}" data-sol-tab="${esc(f.name)}" type="button">${esc(f.name)}</button>`).join("");
  const panels = files.map((f, i) =>
    `<div class="sol-code-panel${i === 0 ? " active" : ""}" data-sol-panel="${esc(f.name)}"><pre class="sol-code"><code>${highlightHcl(f.code)}</code></pre></div>`).join("");
  return `<div class="sol-code-tabbed"><div class="sol-code-tabs">${tabs}</div><div class="sol-code-panels">${panels}</div></div>`;
}

export function showSolutionView() {
  document.querySelector(".chat-area").style.display = "none";
  document.getElementById("obs-view").style.display = "none";
  const fp = document.getElementById("finops-view"); if (fp) fp.style.display = "none";
  const ins = document.getElementById("insights-view"); if (ins) ins.style.display = "none";
  const root = document.getElementById("solution-view");
  build();
  root.style.display = "block";
}

export function hideSolutionView() {
  document.getElementById("solution-view").style.display = "none";
}

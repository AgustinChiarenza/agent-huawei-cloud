// =========================================================================
// Vista "Solución" — página long-form de explicación. Show/hide + ejemplos.
// =========================================================================
import { EXAMPLES, loadExample } from "./agents.js";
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
        <h1>Huawei IaC Studio</h1>
        <p>Generá Terraform en lenguaje natural, corré el pipeline con auto-curación y observá tu cuenta en tiempo real. Una sola consola para infraestructura como código sobre Huawei Cloud.</p>
      </header>

      <section class="sol-block">
        <div class="sol-head"><span class="sol-ico">${bolt(20)}</span><h2>Qué resuelve</h2></div>
        <p>En lugar de escribir HCL a mano o pelear con plantillas, describís la infraestructura en español. El asistente genera los archivos <code>.tf</code> archivo por archivo, los escribe a disco y ejecuta el pipeline de Terraform. Si <code>validate</code> o <code>plan</code> fallan, intenta auto-curar el código y reintentar.</p>
      </section>

      <section class="sol-block">
        <div class="sol-head"><span class="sol-ico">${refresh(20)}</span><h2>Pipeline</h2></div>
        <div class="sol-rail">
          <div class="sol-rail-step"><span class="sol-node">1</span><span>init</span></div>
          <div class="sol-rail-step"><span class="sol-node">2</span><span>validate</span></div>
          <div class="sol-rail-step"><span class="sol-node">3</span><span>plan</span></div>
          <div class="sol-rail-step"><span class="sol-node">4</span><span>apply</span></div>
        </div>
        <p>Cuando el plan es verde, se habilitan <code>apply</code> y <code>destroy</code>. El output del CLI se muestra inline con sintaxis HCL resaltada y los archivos se descargan individualmente o como ZIP.</p>
      </section>

      <section class="sol-block">
        <div class="sol-head"><span class="sol-ico">${shield(20)}</span><h2>Seguridad</h2></div>
        <p>Las credenciales AK/SK se ingresan por el login y se inyectan al pipeline por entorno (<code>TF_VAR_*</code>). El agente <strong>nunca</strong> las escribe en el código <code>.tf</code> ni se persisten a disco: viven solo en la sesión del backend.</p>
      </section>

      <section class="sol-block">
        <div class="sol-head"><span class="sol-ico">${cloud(20)}</span><h2>Arquitectura</h2></div>
        <p>Backend FastAPI que orquesta <strong>MaaS</strong> (modelo) + <strong>MCP Terraform</strong> (ejecución) + el SDK de Huawei Cloud (<strong>CloudEye/CES</strong> para métricas, <strong>RMS</strong> para inventario de toda la cuenta). El frontend es vanilla JS con gráficos SVG hand-rolled.</p>
      </section>

      <section class="sol-block">
        <div class="sol-head"><span class="sol-ico">${fileIcon(20)}</span><h2>Ejemplo de configuración</h2></div>
        <p>El agente genera un archivo por recurso. Así se ve una salida típica para un ECS con security group — tres archivos, navegables por tabs:</p>
        ${codeTabsHtml()}
      </section>

      <section class="sol-block">
        <div class="sol-head"><h2>Ejemplos de ejecución</h2></div>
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
  built = true;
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
  const root = document.getElementById("solution-view");
  build();
  root.style.display = "block";
}

export function hideSolutionView() {
  document.getElementById("solution-view").style.display = "none";
}

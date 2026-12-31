from __future__ import annotations

import ipaddress
import json
import threading
import urllib.parse
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from . import network
from .config import AddonConfig
from .status import collect_status
from .support import support_report


MAX_BODY_BYTES = 64 * 1024


@dataclass(slots=True)
class PanelActions:
    """Callbacks the running add-on provides to the panel."""

    issue_client: Callable[[str], dict[str, Any]]
    revoke_client: Callable[[str], dict[str, Any]]
    export_profile: Callable[[str], str]
    refresh_crl: Callable[[], dict[str, Any]]
    restart_openvpn: Callable[[], dict[str, Any]]
    runtime_info: Callable[[], dict[str, Any]]


class PanelServer:
    def __init__(self, config: AddonConfig, actions: PanelActions, host: str, port: int) -> None:
        self.config = config
        self.actions = actions
        handler = _build_handler(config, actions)
        self._httpd = ThreadingHTTPServer((host, port), handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="panel", daemon=True)

    @property
    def address(self) -> tuple[str, int]:
        return self._httpd.server_address[:2]

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def panel_bind_addresses(config: AddonConfig) -> list[str]:
    """Bind every internal address so Home Assistant ingress can reach the panel.

    The local network is deliberately excluded: this port issues certificates and serves client
    private keys, so it must not be reachable from the LAN.
    """
    interfaces = network._host_ipv4_addresses()
    if not interfaces:
        return _lan_exposed_fallback()

    try:
        lan_interface = network._default_interface()
    except RuntimeError:
        lan_interface = ""

    lan_networks = _configured_networks(config)
    candidates: list[str] = []
    for name, address in interfaces:
        ip = str(address.ip)
        if name == "lo" or name == lan_interface:
            continue
        if ip.startswith("169.254."):
            continue
        if any(address.ip in subnet for subnet in lan_networks):
            continue
        candidates.append(ip)

    if not candidates:
        return _lan_exposed_fallback()
    return list(dict.fromkeys([*candidates, "127.0.0.1"]))


def _configured_networks(config: AddonConfig) -> list[ipaddress.IPv4Network]:
    networks: list[ipaddress.IPv4Network] = []
    for item in config.local_networks:
        try:
            networks.append(ipaddress.IPv4Network(item, strict=False))
        except ValueError:
            continue
    return networks


def _lan_exposed_fallback() -> list[str]:
    return ["0.0.0.0"]


def _build_handler(config: AddonConfig, actions: PanelActions) -> type[BaseHTTPRequestHandler]:
    class PanelHandler(BaseHTTPRequestHandler):
        server_version = "openvpn-addon-panel"

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
            if path == "/":
                self._send_html(PAGE)
                return
            if path == "/api/status":
                self._send_json(collect_status(config))
                return
            if path in {"/api/diagnostics", "/api/support"}:
                try:
                    report = support_report(collect_status(config), actions.runtime_info())
                except Exception:  # A failing probe may include sensitive paths in its error.
                    self._send_json({"message": "Support report unavailable. Check the panel locally."},
                                    HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                if path == "/api/support":
                    self._send_json(report)
                else:
                    self._send_text("# OpenVPN add-on diagnostics\n\n## status\n" + json.dumps(report, indent=2),
                                    filename="openvpn-diagnostics.txt")
                return
            profile = _match_client_route(path, "/api/clients/", "/profile")
            if profile:
                try:
                    body = actions.export_profile(profile)
                except Exception as error:  # noqa: BLE001 - surfaced to the caller
                    self._send_json({"status": "error", "message": str(error)}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_text(body, filename=f"{profile}.ovpn")
                return
            self._send_json({"status": "error", "message": "not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802 - http.server API
            path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
            try:
                payload = self._read_json()
            except ValueError as error:
                self._send_json({"status": "error", "message": str(error)}, HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/clients":
                name = str(payload.get("client_name", "")).strip()
                self._call(actions.issue_client, name)
                return
            if path == "/api/crl/refresh":
                self._call(lambda _: actions.refresh_crl(), "")
                return
            if path == "/api/openvpn/restart":
                self._call(lambda _: actions.restart_openvpn(), "")
                return
            revoke = _match_client_route(path, "/api/clients/", "/revoke")
            if revoke:
                self._call(actions.revoke_client, revoke)
                return
            self._send_json({"status": "error", "message": "not found"}, HTTPStatus.NOT_FOUND)

        def _call(self, action: Callable[[str], dict[str, Any]], argument: str) -> None:
            try:
                self._send_json(action(argument))
            except Exception as error:  # noqa: BLE001 - surfaced to the caller
                self._send_json({"status": "error", "message": str(error)}, HTTPStatus.BAD_REQUEST)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                raise ValueError("request body too large")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as error:
                raise ValueError(f"invalid JSON body: {error}") from error
            if not isinstance(payload, dict):
                raise ValueError("request body must be a JSON object")
            return payload

        def _send_json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, text: str) -> None:
            body = text.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_text(self, text: str, filename: str | None = None) -> None:
            body = text.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:  # pragma: no cover - log plumbing
            print(f"[panel] {self.address_string()} {fmt % args}", flush=True)

    return PanelHandler


def _match_client_route(path: str, prefix: str, suffix: str) -> str | None:
    if not path.startswith(prefix) or not path.endswith(suffix):
        return None
    name = path[len(prefix) : -len(suffix)].strip("/")
    if not name or "/" in name:
        return None
    return name


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenVPN Server</title>
<style>
:root{color-scheme:light dark;--bg:#fafafa;--fg:#1c1c1c;--card:#fff;--border:#e0e0e0;--muted:#707070;--ok:#2e7d32;--warn:#ed6c02;--err:#c62828;--accent:#03a9f4}
@media (prefers-color-scheme:dark){:root{--bg:#111418;--fg:#e8e8e8;--card:#1b1f24;--border:#2c3138;--muted:#9aa0a6}}
*{box-sizing:border-box}body{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:0 0 8px}
.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(min(320px,100%),1fr));max-width:1100px;margin:0 auto}
.card{min-width:0;overflow-wrap:anywhere;background:var(--card);border:1px solid var(--border);border-radius:12px;padding:16px}
table{width:100%;border-collapse:collapse;font-size:13px;white-space:nowrap;overflow-wrap:normal}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--border)}
th{color:var(--muted);font-weight:600}
button{cursor:pointer;border:1px solid var(--border);background:transparent;color:var(--fg);border-radius:8px;padding:5px 10px;font-size:13px}
button.primary{background:var(--accent);border-color:var(--accent);color:#00131c;font-weight:600}
input[type=text]{background:transparent;color:var(--fg);border:1px solid var(--border);border-radius:8px;padding:6px 8px;font-size:13px;width:100%}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:8px}
.badge{display:inline-block;border-radius:999px;padding:1px 8px;font-size:12px;border:1px solid currentColor}
.ok{color:var(--ok)}.warn{color:var(--warn)}.err{color:var(--err)}.muted{color:var(--muted)}
ul.health{list-style:none;margin:0;padding:0}ul.health li{padding:4px 0;border-bottom:1px solid var(--border);font-size:13px}
code{background:rgba(127,127,127,.15);border-radius:4px;padding:1px 4px}
#toast{position:fixed;left:16px;bottom:16px;background:var(--card);border:1px solid var(--border);border-radius:10px;padding:10px 14px;display:none;max-width:60ch}
#report{padding:22px;background:var(--card);color:var(--fg);width:min(680px,95vw);max-height:90vh;border:1px solid var(--border);border-radius:16px}
#report::backdrop{background:#0d213b99}
#report header{display:flex;justify-content:space-between;align-items:center}
#report h2{margin:0;font-size:19px}
#report p{margin:12px 0}
#report ul{padding-left:22px}
#report li+li{margin-top:6px}
#report pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;background:rgba(127,127,127,.1);max-height:26vh;overflow:auto;padding:12px;border-radius:8px}
#report .totals{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.totals>div{border:1px solid var(--border);border-radius:10px;padding:10px;font-size:12px}
.totals b{display:block;font-size:19px}
#report summary{font-weight:600;cursor:pointer}
#copyresult{font-size:12px}
@media(max-width:480px){#report{padding:15px}.totals>div{padding:7px}.totals b{font-size:16px}}
</style>
</head>
<body>
<div class="grid">
  <div class="card" style="grid-column:1/-1">
    <h1>OpenVPN Server</h1>
    <div id="summary" class="muted">loading…</div>
  </div>

  <div class="card">
    <h2>Health</h2>
    <ul class="health" id="health"></ul>
  </div>

  <div class="card">
    <h2>Clients</h2>
    <div style="overflow:auto" tabindex="0" aria-label="Client list"><table><thead><tr><th>name</th><th>state</th><th>VPN IP</th><th>online</th><th></th></tr></thead>
    <tbody id="clients"></tbody></table></div>
    <div class="row">
      <input type="text" id="newclient" placeholder="new client name">
      <button class="primary" id="issue">Issue</button>
    </div>
  </div>

  <div class="card" style="grid-column:1/-1">
    <h2>Maintenance</h2>
    <div class="row">
      <button id="refreshcrl">Rebuild CRL</button>
      <button id="restart">Restart OpenVPN</button>
      <button id="diag">Review support report</button>
      <button id="reload">Refresh page data</button>
    </div>
    <p class="muted" style="margin:10px 0 0">Revoking a client rebuilds the CRL and briefly restarts OpenVPN so the change takes effect immediately.</p>
  </div>
</div>
<dialog id="report" aria-labelledby="report-title">
  <header><h2 id="report-title">Support report</h2><button id="close-report" autofocus>Close</button></header>
  <p>Only health checks, service settings and counts are included. Client names, addresses, logs and files stay out of the report.</p>
  <div class="totals">
    <div>Health<b id="report-health"></b></div>
    <div>Online / total<b id="report-online"></b></div>
    <div>Routes<b id="report-routes"></b></div>
  </div>
  <h3>What to check</h3>
  <ul id="advice"></ul>
  <details id="preview"><summary>Preview exact JSON</summary><pre id="report-data" tabindex="0"></pre></details>
  <p class="muted">The counts and settings can still describe your network. Review before sharing. Nothing is uploaded.</p>
  <div class="row"><button class="primary" id="save-report">Download JSON</button><button id="copy-report">Copy JSON</button>
    <span role="status" id="copyresult"></span></div>
</dialog>
<div id="toast" role="status"></div>
<script>
const $ = (id) => document.getElementById(id);
function toast(message, isError){
  const el = $("toast");
  el.textContent = message;
  el.style.display = "block";
  el.className = isError ? "err" : "";
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = "none"; }, 6000);
}
async function api(path, options){
  const response = await fetch(path, options);
  const text = await response.text();
  let payload;
  try { payload = JSON.parse(text); } catch(e) { payload = {raw: text}; }
  if (!response.ok) throw new Error(payload.message || payload.raw || response.statusText);
  return payload;
}
async function reviewReport(){
  $("diag").disabled = true;
  try {
    const report = await api("api/support");
    $("report-health").textContent = report.health;
    $("report-online").textContent = report.clients.online + " / " + report.clients.total;
    $("report-routes").textContent = report.network.pushed_routes;
    $("advice").replaceChildren();
    for (const text of report.next_steps.length ? report.next_steps : ["No suggested actions from these checks."]){
      const item = document.createElement("li");
      item.textContent = text;
      $("advice").append(item);
    }
    $("report-data").textContent = JSON.stringify(report, null, 2);
    $("copyresult").textContent = "";
    $("preview").open = false;
    $("report").showModal();
  } finally { $("diag").disabled = false; }
}
function downloadReport(){
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([$("report-data").textContent], {type:"application/json"}));
  link.download = "openvpn-support.json";
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
function element(tag, text, className){
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}
function badge(status){
  const cls = status === "ok" ? "ok" : status === "warn" ? "warn" : "err";
  return element("span", status, "badge " + cls);
}
async function load(){
  const status = await api("api/status");
  const s = status.summary;
  $("summary").replaceChildren(
    badge(status.health.status), "  listens on ", element("code", s.listen_address),
    " · clients connect to ", element("code", s.public_address), " · protocol ", element("code", s.protocol),
    " · LAN access ", element("b", s.nat_enabled && s.lan_access ? "on" : "off"),
    " · routes ", element("code", status.routes.join(", ") || "none"),
    " · CRL " + (status.crl.days_remaining ?? "?") + " day(s) left"
  );
  $("health").replaceChildren(...status.health.checks.map(c => {
    const li = element("li");
    li.append(badge(c.status), " ", element("b", c.name), element("br"), element("span", c.detail, "muted"));
    return li;
  }));
  const rows = status.clients.map(c => {
    const row = element("tr"), name = element("td"), actions = element("td");
    name.append(element("code", c.name));
    const download = element("button", ".ovpn");
    download.dataset.download = c.name;
    actions.append(download);
    if (c.status === "valid"){
      const revoke = element("button", "revoke");
      revoke.dataset.revoke = c.name;
      actions.append(" ", revoke);
    }
    row.append(name, element("td", c.status), element("td", c.vpn_address || "—"),
      element("td", c.online ? "yes" : "no"), actions);
    return row;
  });
  if (!rows.length){
    const row = element("tr"), cell = element("td", "no clients yet", "muted");
    cell.colSpan = 5;
    row.append(cell);
    rows.push(row);
  }
  $("clients").replaceChildren(...rows);
}
document.addEventListener("click", async (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  try {
    if (button.dataset.download){
      window.location = `api/clients/${encodeURIComponent(button.dataset.download)}/profile`;
    } else if (button.dataset.revoke){
      if (!confirm(`Revoke ${button.dataset.revoke}?`)) return;
      const result = await api(`api/clients/${encodeURIComponent(button.dataset.revoke)}/revoke`, {method:"POST"});
      toast(`revoked ${result.client_name}`); load();
    } else if (button.id === "issue"){
      const name = $("newclient").value.trim();
      if (!name) return;
      const result = await api("api/clients", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({client_name: name})});
      toast(`issued ${result.client_name} (${result.action})`); $("newclient").value = ""; load();
    } else if (button.id === "refreshcrl"){
      const result = await api("api/crl/refresh", {method:"POST"});
      toast(`CRL rebuilt, next update ${result.next_update}`); load();
    } else if (button.id === "restart"){
      const result = await api("api/openvpn/restart", {method:"POST"});
      toast(result.message); load();
    } else if (button.id === "diag"){
      await reviewReport();
    } else if (button.id === "close-report"){
      $("report").close();
    } else if (button.id === "save-report"){
      downloadReport();
    } else if (button.id === "copy-report"){
      try {
        await navigator.clipboard.writeText($("report-data").textContent);
        $("copyresult").textContent = "Copied";
      } catch {
        $("preview").open = true;
        const selection = window.getSelection();
        selection.selectAllChildren($("report-data"));
        $("copyresult").textContent = "Select copy in your browser.";
      }
    } else if (button.id === "reload"){
      load();
    }
  } catch (error) {
    toast(String(error.message || error), true);
  }
});
load().catch((error) => toast(String(error.message || error), true));
</script>
</body>
</html>
"""

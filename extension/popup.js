const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function ago(t) {
  const s = (Date.now() - t) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return Math.round(s / 60) + " min ago";
  if (s < 86400) return Math.round(s / 3600) + " h ago";
  return new Date(t).toLocaleString();
}

function render(last) {
  const el = $("#status");
  if (!last) { el.innerHTML = '<span class="muted">Not synced yet</span>'; return; }
  const u = last.usps;
  const amazonLine = last.ok_amazon === false || (last.ok === false && last.shipments === undefined) ? "" :
    `<span>Amazon: ${last.shipments} shipment${last.shipments === 1 ? "" : "s"} (30 days), ${last.added ? `${last.added} new` : "nothing new"}</span>`;
  const uspsLine = !u ? "" : !u.ok ? "" : u.pending ? `<span>USPS: checked ${u.checked} of ${u.pending} on usps.com, ${u.updated} updated</span>`
    : `<span class="muted">USPS: nothing to check</span>`;
  el.innerHTML = (last.ok ? `<span class="ok">✓ Synced ${ago(last.at)}</span>` : `<span class="bad">⚠ ${esc(last.error)}</span><span class="muted">${ago(last.at)}</span>`)
    + amazonLine + uspsLine;
}

chrome.storage.local.get("last").then(({ last }) => render(last));

$("#sync").onclick = async () => {
  const b = $("#sync");
  b.disabled = true; b.textContent = "Syncing…";
  const { last } = await chrome.runtime.sendMessage({ type: "sync-now" }) || {};
  render(last || (await chrome.storage.local.get("last")).last);
  b.disabled = false; b.textContent = "Sync now";
};

$("#open").onclick = async () => {
  const { server } = await chrome.storage.sync.get({ server: "" });
  server ? chrome.tabs.create({ url: server }) : chrome.runtime.openOptionsPage();
};
$("#opts").onclick = e => { e.preventDefault(); chrome.runtime.openOptionsPage(); };

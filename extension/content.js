// Runs on Amazon order, tracking and sign-in pages, and on USPS tracking pages. Hands the page to the
// extension so that (a) background syncs can fall back to a real tab, and (b) pages you open yourself are
// imported too.
function send() {
  chrome.runtime.sendMessage({ type: "page-html", url: location.href, html: document.documentElement.outerHTML }).catch(() => {});
}
if (location.pathname.includes("TrackConfirmAction")) {
  // USPS fills in tracking details after the page loads: wait for them (up to ~12 s).
  const ready = () => {
    const text = document.body?.innerText || "";
    return document.querySelector(".tb-step, .red-banner, .banner-content") ||
      /not yet in system|Status Not Available|could not locate/i.test(text) ||
      (/Tracking Number/i.test(text) && /[A-Z][a-z]+ \d{1,2}, \d{4}/.test(text));  // any layout with scan dates
  };
  let tries = 0;
  const iv = setInterval(() => { if (ready() || ++tries > 24) { clearInterval(iv); setTimeout(send, 300); } }, 500);
} else {
  send();
}

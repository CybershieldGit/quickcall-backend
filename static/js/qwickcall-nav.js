/*
 * Adds pages that live outside the compiled dashboard (no frontend source in the repo) to its sidebar.
 * The dashboard is a React app, so the items are (re)inserted whenever the sidebar renders, and they reuse
 * the sidebar's own classes so they look like every other item.
 */
(function () {
  "use strict";
  var ITEMS = [
    {
      key: "workflows", icon: "🔀", text: "Workflows", href: "/portal/workflows",
      // Placed right after the first anchor found: tenant view, reseller view, admin view
      after: ["Leads CRM Pipeline", "Sub-Client Accounts", "All Tenants"]
    }
  ];

  function itemText(btn) {
    var t = btn.querySelector(".nav-item-text");
    return (t ? t.textContent : btn.textContent || "").trim();
  }

  function makeItem(item) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "sidebar-nav-item";
    btn.setAttribute("data-qc-extra", item.key);
    btn.title = item.text;
    var icon = document.createElement("span");
    icon.className = "nav-item-icon";
    icon.textContent = item.icon;
    var text = document.createElement("span");
    text.className = "nav-item-text";
    text.textContent = item.text;
    btn.appendChild(icon);
    btn.appendChild(text);
    btn.addEventListener("click", function () { window.location.href = item.href; });
    return btn;
  }

  function inject() {
    var navs = document.querySelectorAll("nav.sidebar-nav");
    for (var n = 0; n < navs.length; n++) {
      var nav = navs[n];
      var buttons = nav.querySelectorAll("button.sidebar-nav-item:not([data-qc-extra])");
      ITEMS.forEach(function (item) {
        if (nav.querySelector('[data-qc-extra="' + item.key + '"]')) return;
        var anchor = null;
        for (var a = 0; a < item.after.length && !anchor; a++) {
          for (var b = 0; b < buttons.length; b++) {
            if (itemText(buttons[b]) === item.after[a]) { anchor = buttons[b]; break; }
          }
        }
        if (anchor) anchor.insertAdjacentElement("afterend", makeItem(item));
      });
    }
  }

  var scheduled = false;
  function schedule() {
    if (scheduled) return;
    scheduled = true;
    window.requestAnimationFrame(function () { scheduled = false; inject(); });
  }

  function start() {
    inject();
    new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();

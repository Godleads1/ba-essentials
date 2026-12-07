/* Pipeline board: filters, the journey drawer, and a refresh every 30 seconds that slides
   moved cards into their new column. The board's HTML comes from the server already escaped. */
(function () {
  "use strict";
  var live = document.getElementById("pl-live");
  if (!live) return;
  var drawer = document.getElementById("pl-drawer");
  var q = document.getElementById("pl-q");
  var who = document.getElementById("pl-who");
  var spec = document.getElementById("pl-specialist");
  var plan = document.getElementById("pl-plan");
  var late = document.getElementById("pl-late");
  var updated = document.getElementById("pl-updated");
  var reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var openRef = null;
  var opener = null;

  function cards() { return live.querySelectorAll(".pl-card"); }

  function fillSpecialists() {
    var data = live.querySelector(".pl-board-data");
    if (!data) return;
    var names = (data.getAttribute("data-specialists") || "").split("|").filter(Boolean);
    var keep = spec.value;
    while (spec.options.length > 2) spec.remove(2);
    names.forEach(function (n) { spec.add(new Option(n, n)); });
    spec.value = names.indexOf(keep) >= 0 || keep === "-" ? keep : "";
    if (updated) updated.textContent = "Updated " + data.getAttribute("data-updated");
  }

  function applyFilters() {
    var text = q.value.trim().toLowerCase();
    live.querySelectorAll(".pl-lane").forEach(function (lane) {
      var shown = 0;
      lane.querySelectorAll(".pl-card").forEach(function (c) {
        var ok = (!text || c.getAttribute("data-search").indexOf(text) >= 0) &&
          (!who.value || c.getAttribute("data-who").indexOf(who.value) >= 0) &&
          (!spec.value || c.getAttribute("data-specialist") === spec.value) &&
          (!plan.value || c.getAttribute("data-plan") === plan.value) &&
          (!late.checked || c.getAttribute("data-attention") === "1");
        c.hidden = !ok;
        if (ok) shown++;
      });
      var count = lane.querySelector(".pl-count");
      if (count) count.textContent = shown;
    });
  }

  function openDrawer(ref, from) {
    var tpl = document.getElementById("pl-j-" + ref);
    if (!tpl) { closeDrawer(); return; }
    openRef = ref;
    if (from) opener = from;
    drawer.textContent = "";
    var close = document.createElement("button");
    close.type = "button";
    close.className = "btn-outline btn-sm pl-close";
    close.textContent = "Close";
    close.addEventListener("click", closeDrawer);
    drawer.appendChild(close);
    drawer.appendChild(tpl.content.cloneNode(true));
    drawer.classList.add("pl-open");
    drawer.setAttribute("aria-hidden", "false");
    if (from) close.focus();
  }

  function closeDrawer() {
    if (!openRef) return;
    openRef = null;
    drawer.classList.remove("pl-open");
    drawer.setAttribute("aria-hidden", "true");
    if (opener && document.body.contains(opener)) opener.focus();
    opener = null;
  }

  function positions() {
    var map = {};
    cards().forEach(function (c) {
      map[c.getAttribute("data-ref")] = { rect: c.getBoundingClientRect(), lane: c.closest(".pl-lane").getAttribute("data-lane") };
    });
    return map;
  }

  function slide(before) {
    cards().forEach(function (c) {
      var ref = c.getAttribute("data-ref");
      var old = before[ref];
      var lane = c.closest(".pl-lane").getAttribute("data-lane");
      if (!old || old.lane === lane || c.hidden) return;
      c.classList.add("pl-moved");
      if (reduce || !c.animate) return;
      var now = c.getBoundingClientRect();
      c.animate([
        { transform: "translate(" + (old.rect.left - now.left) + "px," + (old.rect.top - now.top) + "px)" },
        { transform: "none" }
      ], { duration: 850, easing: "cubic-bezier(.4,.1,.2,1)" });
    });
  }

  var busy = false;
  function refresh() {
    if (busy || document.hidden) return;
    busy = true;
    var board = live.querySelector(".pl-board");
    var scroll = board ? board.scrollLeft : 0;
    fetch(live.getAttribute("data-refresh-url"), { credentials: "same-origin", headers: { "X-Requested-With": "fetch" } })
      .then(function (r) {
        if (!r.ok || r.redirected) throw new Error("refresh failed");
        return r.text();
      })
      .then(function (html) {
        var before = positions();
        live.innerHTML = html;
        var nb = live.querySelector(".pl-board");
        if (nb) nb.scrollLeft = scroll;
        fillSpecialists();
        applyFilters();
        slide(before);
        if (openRef) openDrawer(openRef, null);
        document.querySelector(".pl-live").classList.remove("pl-offline");
      })
      .catch(function () {
        document.querySelector(".pl-live").classList.add("pl-offline");
        if (updated) updated.textContent = "Couldn't refresh. Trying again";
      })
      .then(function () { busy = false; });
  }

  live.addEventListener("click", function (e) {
    var c = e.target.closest(".pl-card");
    if (c) openDrawer(c.getAttribute("data-ref"), c);
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeDrawer(); });
  [q, who, spec, plan, late].forEach(function (el) { el.addEventListener("input", applyFilters); el.addEventListener("change", applyFilters); });
  document.getElementById("pl-filters").addEventListener("submit", function (e) { e.preventDefault(); });
  document.addEventListener("visibilitychange", function () { if (!document.hidden) refresh(); });

  fillSpecialists();
  applyFilters();
  setInterval(refresh, 30000);
})();

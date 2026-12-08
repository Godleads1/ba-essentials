/* First-visit guided tour and "What's new" tips (apps/core/tours.py writes the steps).
   Each step highlights the element with a matching data-tour; if it isn't visible (a hidden
   menu on a phone, or a role without that page) the tip shows in the middle instead.
   Finishing, skipping or "Not now" tells the server, so it shows once on any device.
   Everything is built with textContent: no text from the page is treated as HTML. */
(function () {
  "use strict";
  var data = document.getElementById("banda-tour");
  if (!data) return;
  var tour;
  try { tour = JSON.parse(data.textContent); } catch (e) { return; }
  var steps = tour.steps || [];
  if (!steps.length) return;
  var reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var layer, spot, box, step = -1, lastFocus = null;

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }
  function button(text, cls, fn) {
    var b = el("button", cls, text);
    b.type = "button";
    b.addEventListener("click", fn);
    return b;
  }
  function seen() {
    var body = new URLSearchParams({ key: tour.key });
    fetch(tour.seenUrl, { method: "POST", credentials: "same-origin", body: body,
      headers: { "X-CSRFToken": tour.csrf } }).catch(function () {});
  }
  function targetFor(name) {
    if (!name) return null;
    var found = document.querySelector('[data-tour="' + name.replace(/"/g, "") + '"]');
    if (!found) return null;
    // On a phone the menu slides off-screen rather than disappearing, so check it's on screen.
    var r = found.getBoundingClientRect();
    return r.width && r.height && r.right > 0 && r.left < window.innerWidth ? found : null;
  }
  function open() {
    lastFocus = document.activeElement;
    layer = el("div", "tour-layer");
    document.body.appendChild(layer);
    document.addEventListener("keydown", keys);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, { passive: true });
  }
  function close(markSeen) {
    if (markSeen) seen();
    document.removeEventListener("keydown", keys);
    window.removeEventListener("resize", place);
    window.removeEventListener("scroll", place);
    if (layer) layer.remove();
    layer = spot = box = null;
    step = -1;
    if (lastFocus && document.body.contains(lastFocus)) lastFocus.focus();
  }
  function welcome() {
    open();
    var w = el("div", "tour-welcome");
    var card = el("div", "tour-card");
    card.setAttribute("role", "dialog");
    card.setAttribute("aria-modal", "true");
    card.setAttribute("aria-labelledby", "tour-wt");
    card.appendChild(el("p", "tour-eyebrow", "Welcome to banda"));
    var h = el("h2", "tour-h", tour.welcome.title);
    h.id = "tour-wt";
    card.appendChild(h);
    card.appendChild(el("p", "tour-p", tour.welcome.body + " You can skip at any time."));
    var acts = el("div", "tour-acts");
    var go = button("Show me around", "tour-btn tour-solid", function () { w.remove(); show(0); });
    acts.appendChild(go);
    acts.appendChild(button("Not now", "tour-btn tour-ghost", function () { close(true); }));
    card.appendChild(acts);
    w.appendChild(card);
    layer.appendChild(w);
    box = card;
    go.focus();
  }
  function show(i) {
    step = i;
    var s = steps[i], single = steps.length === 1, target = targetFor(s.target);
    if (spot) spot.remove();
    if (box && box.parentNode) box.remove();
    spot = el("div", target ? "tour-spot" : "tour-dim");
    layer.appendChild(spot);
    box = el("div", "tour-tip" + (target ? "" : " tour-center"));
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-modal", "true");
    box.setAttribute("aria-labelledby", "tour-tt");
    box.setAttribute("aria-describedby", "tour-tb");
    var top = el("div", "tour-n");
    top.appendChild(el("span", "", single ? "New" : (i + 1) + "/" + steps.length));
    var x = button("×", "tour-x", function () { close(true); });
    x.setAttribute("aria-label", "Close the tour");
    top.appendChild(x);
    box.appendChild(top);
    var h = el("h3", "tour-h3", s.title);
    h.id = "tour-tt";
    box.appendChild(h);
    var hidden = s.target && !target && s.target !== "waiting";
    var p = el("p", "tour-p", s.body + (hidden && /^(staff-|task-|files-|plan-|support-|help$)/.test(s.target) ? " (You'll find it in the menu.)" : ""));
    p.id = "tour-tb";
    box.appendChild(p);
    var acts = el("div", "tour-acts");
    var dots = el("div", "tour-dots");
    dots.setAttribute("aria-hidden", "true");
    if (!single) steps.forEach(function (_, j) { dots.appendChild(el("i", j === i ? "on" : "")); });
    acts.appendChild(dots);
    var right = el("div", "tour-right");
    if (!single && i > 0) right.appendChild(button("Back", "tour-btn tour-ghost", function () { show(i - 1); }));
    var main = single ? button("Got it", "tour-btn tour-solid", function () { close(true); })
      : i < steps.length - 1 ? button("Next", "tour-btn tour-solid", function () { show(i + 1); })
      : button("Done", "tour-btn tour-solid", function () { close(true); });
    right.appendChild(main);
    acts.appendChild(right);
    box.appendChild(acts);
    if (!single && i === 0) box.appendChild(el("p", "tour-later", "Replay it any time: \"Show me around again\" in your account menu."));
    layer.appendChild(box);
    if (target) target.scrollIntoView({ block: "center", behavior: reduce ? "auto" : "smooth" });
    place();
    setTimeout(place, reduce ? 0 : 320);
    main.focus();
  }
  function place() {
    if (step < 0 || !box) return;
    var target = targetFor(steps[step].target);
    if (!target || !spot.classList.contains("tour-spot")) return;
    var r = target.getBoundingClientRect(), pad = 6, g = 14;
    spot.style.top = (r.top - pad) + "px";
    spot.style.left = (r.left - pad) + "px";
    spot.style.width = (r.width + pad * 2) + "px";
    spot.style.height = (r.height + pad * 2) + "px";
    var tw = box.offsetWidth, th = box.offsetHeight, vw = window.innerWidth, vh = window.innerHeight, top, left;
    if (r.right + g + tw < vw - 8) { left = r.right + g; top = r.top; }
    else if (r.bottom + g + th < vh - 8) { top = r.bottom + g; left = r.left; }
    else { top = r.top - th - g; left = r.left; }
    box.style.left = Math.min(Math.max(8, left), vw - tw - 8) + "px";
    box.style.top = Math.min(Math.max(8, top), vh - th - 8) + "px";
  }
  function keys(e) {
    if (e.key === "Escape") { close(true); return; }
    if (step >= 0 && e.key === "ArrowRight" && step < steps.length - 1) show(step + 1);
    else if (step >= 0 && e.key === "ArrowLeft" && step > 0) show(step - 1);
    else if (e.key === "Tab" && box) {
      var f = box.querySelectorAll("button");
      if (!f.length) return;
      var first = f[0], last = f[f.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  }
  function start() {
    if (tour.welcome) welcome();
    else { open(); show(0); }
  }
  if (document.readyState === "complete") setTimeout(start, 400);
  else window.addEventListener("load", function () { setTimeout(start, 400); });
})();

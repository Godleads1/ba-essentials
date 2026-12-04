/* Sign-in globe: orange dot continents that turn on their own axis; drag to spin it any way.
   Needs globe-land.js first.
   - Laptops and desktops: centred on the right edge of the dark panel, half of it showing.
   - Phones and tablets: rising from the bottom of the dark band. Swiping left or right spins
     it; up and down still scrolls the page (touch-action: pan-y in auth.css).
   Stops drawing while it is off screen. */
(function () {
  var canvas = document.getElementById('globe');
  if (!canvas) return;
  var ctx = canvas.getContext('2d');
  var land = window.BANDA_LAND || [];
  var labels = [
    ['Africa', 4, 20], ['Europe', 52, 18], ['Asia', 46, 92], ['North America', 46, -102],
    ['South America', -14, -60], ['Australia', -25, 134], ['Antarctica', -82, 30]
  ];
  var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function vec(lat, lon) {
    var a = lat * Math.PI / 180, b = lon * Math.PI / 180;
    return [Math.cos(a) * Math.sin(b), Math.sin(a), Math.cos(a) * Math.cos(b)];
  }
  var dots = [];
  for (var i = 0; i < land.length; i += 2) dots.push(vec(land[i], land[i + 1]));
  var names = labels.map(function (l) { return { text: l[0], v: vec(l[1], l[2]) }; });

  // orientation as a quaternion [w, x, y, z]; start tilted like the Earth, Africa facing
  function qmul(a, b) {
    return [a[0]*b[0]-a[1]*b[1]-a[2]*b[2]-a[3]*b[3], a[0]*b[1]+a[1]*b[0]+a[2]*b[3]-a[3]*b[2],
            a[0]*b[2]-a[1]*b[3]+a[2]*b[0]+a[3]*b[1], a[0]*b[3]+a[1]*b[2]-a[2]*b[1]+a[3]*b[0]];
  }
  function qaxis(x, y, z, ang) { var s = Math.sin(ang / 2); return [Math.cos(ang / 2), x * s, y * s, z * s]; }
  function qnorm(q) { var n = Math.hypot(q[0], q[1], q[2], q[3]); return [q[0]/n, q[1]/n, q[2]/n, q[3]/n]; }
  function rotate(q, v) {
    var x = v[0], y = v[1], z = v[2], w = q[0], a = q[1], b = q[2], c = q[3];
    var ix = w*x + b*z - c*y, iy = w*y + c*x - a*z, iz = w*z + a*y - b*x, iw = -a*x - b*y - c*z;
    return [ix*w + iw*-a + iy*-c - iz*-b, iy*w + iw*-b + iz*-a - ix*-c, iz*w + iw*-c + ix*-b - iy*-a];
  }
  var q = qmul(qaxis(0, 0, 1, -23.4 * Math.PI / 180), qaxis(0, 1, 0, -1.05));  // Africa and Europe in view
  var spin = 0.12;            // radians per second, about the globe's own north-south axis
  var vel = [0, 0];           // extra turn from a drag, decaying back to the steady spin
  var dragging = false, last = null;

  var ripples = document.getElementById('globe-ripples');
  var W, H, R, CX, CY, dpr;
  function size() {
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    var box = canvas.getBoundingClientRect();
    W = box.width; H = box.height;
    canvas.width = Math.round(W * dpr); canvas.height = Math.round(H * dpr);
    if (window.innerWidth >= 1024) {
      R = Math.max(120, Math.min(H * 0.27, W * 0.27, 230));
      CX = W; CY = H * 0.56;   // centred on the panel edge, so half of it shows
    } else {
      R = Math.min(W * 0.36, 150);
      CX = W / 2; CY = H;      // rising from the bottom of the dark band
    }
    if (ripples) {             // ripples start at the globe's edge, from its centre
      ripples.style.setProperty('--d', (R * 2 * 1.04) + 'px');
      ripples.style.setProperty('--cx', CX + 'px');
      ripples.style.setProperty('--cy', CY + 'px');
    }
  }

  function draw() {
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    // sphere: soft glow and edge
    var g = ctx.createRadialGradient(CX - R * 0.35, CY - R * 0.35, R * 0.1, CX, CY, R);
    g.addColorStop(0, 'rgba(217,102,46,0.16)'); g.addColorStop(1, 'rgba(217,102,46,0.03)');
    ctx.fillStyle = g; ctx.beginPath(); ctx.arc(CX, CY, R, 0, Math.PI * 2); ctx.fill();
    ctx.strokeStyle = 'rgba(217,102,46,0.55)'; ctx.lineWidth = 1; ctx.stroke();
    // land dots, nearer ones brighter and bigger
    for (var i = 0; i < dots.length; i++) {
      var p = rotate(q, dots[i]);
      if (p[2] <= 0) continue;
      var a = 0.25 + 0.75 * p[2];
      ctx.fillStyle = 'rgba(240,167,124,' + a.toFixed(3) + ')';
      ctx.beginPath(); ctx.arc(CX + p[0] * R, CY - p[1] * R, 0.7 + 0.9 * p[2], 0, Math.PI * 2); ctx.fill();
    }
    // continent names: on the front of the globe, fading in towards the middle
    ctx.letterSpacing && (ctx.letterSpacing = '1.5px'); ctx.font = '600 12.5px Inter, system-ui, sans-serif'; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    for (var j = 0; j < names.length; j++) {
      var s = rotate(q, names[j].v);
      if (s[2] < 0.2) continue;
      var x = CX + s[0] * R, y = CY - s[1] * R;
      var half = ctx.measureText(names[j].text).width / 2;
      if (x + half > W - 6 || x - half < 6 || y > H - 8) continue;   // would be cut by an edge
      var alpha = Math.min(1, (s[2] - 0.2) / 0.3);
      ctx.shadowColor = 'rgba(28,23,18,0.95)'; ctx.shadowBlur = 6;
      ctx.fillStyle = 'rgba(253,251,246,' + alpha.toFixed(3) + ')';
      ctx.fillText(names[j].text.toUpperCase(), x, y);
      ctx.shadowBlur = 0;
    }
  }

  var prev = performance.now();
  function frame(now) {
    var dt = Math.min(0.05, (now - prev) / 1000); prev = now;
    if (!dragging) {
      if (!reduce) q = qnorm(qmul(q, qaxis(0, 1, 0, spin * dt)));        // own axis
      if (Math.abs(vel[0]) + Math.abs(vel[1]) > 0.0005) {               // drag momentum
        q = qnorm(qmul(qaxis(0, 1, 0, vel[0] * dt), q));
        q = qnorm(qmul(qaxis(1, 0, 0, vel[1] * dt), q));
        var k = Math.pow(0.04, dt); vel[0] *= k; vel[1] *= k;
      }
    }
    draw();
    if (visible) requestAnimationFrame(frame); else running = false;
  }
  var visible = true, running = false;
  function start() {
    if (running || !visible) return;
    running = true; prev = performance.now(); requestAnimationFrame(frame);
  }

  function inside(e) {
    var box = canvas.getBoundingClientRect();
    return Math.hypot(e.clientX - box.left - CX, e.clientY - box.top - CY) <= R;
  }
  canvas.addEventListener('pointermove', function (e) {
    canvas.style.cursor = dragging ? 'grabbing' : (inside(e) ? 'grab' : 'default');
    if (!dragging) return;
    var dx = e.clientX - last[0], dy = e.clientY - last[1], t = performance.now(), dtt = Math.max(1, t - last[2]);
    last = [e.clientX, e.clientY, t];
    var ax = dx / R, ay = e.pointerType === 'touch' ? 0 : dy / R;     // touch: sideways only, so scrolling still works
    q = qnorm(qmul(qaxis(0, 1, 0, ax), q));
    q = qnorm(qmul(qaxis(1, 0, 0, ay), q));
    vel = [ax * 1000 / dtt, ay * 1000 / dtt];
  });
  canvas.addEventListener('pointerdown', function (e) {
    if (!inside(e)) return;
    dragging = true; last = [e.clientX, e.clientY, performance.now()]; vel = [0, 0];
    canvas.setPointerCapture(e.pointerId); canvas.style.cursor = 'grabbing'; e.preventDefault();
  });
  function release() { dragging = false; canvas.style.cursor = 'grab'; }
  canvas.addEventListener('pointerup', release);
  canvas.addEventListener('pointercancel', release);
  window.addEventListener('resize', size);
  size();
  if ('IntersectionObserver' in window) {   // pause while scrolled out of view
    new IntersectionObserver(function (entries) {
      visible = entries[0].isIntersecting;
      start();
    }).observe(canvas);
  }
  start();
})();

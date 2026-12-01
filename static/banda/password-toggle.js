// Show / Hide on every password box. A convenience only: the forms work without it.
// Styles are set from script (allowed by the site's security policy); no inline script.
(function () {
  document.querySelectorAll('input[type="password"]').forEach(function (input, i) {
    if (input.dataset.revealReady) return;
    input.dataset.revealReady = '1';
    if (!input.id) input.id = 'pw-' + i;
    var wrap = document.createElement('div');
    wrap.style.position = 'relative';
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    input.style.paddingRight = '4.75rem';

    var btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = 'Show';
    btn.setAttribute('aria-controls', input.id);
    btn.setAttribute('aria-pressed', 'false');
    btn.setAttribute('aria-label', 'Show password');
    var s = btn.style;
    s.position = 'absolute'; s.right = '6px'; s.top = '50%'; s.transform = 'translateY(-50%)';
    s.padding = '6px 10px'; s.border = '0'; s.borderRadius = '8px'; s.background = 'transparent';
    s.font = '600 13px/1 Inter, system-ui, sans-serif'; s.color = '#33397F'; s.cursor = 'pointer';
    // The input carries a top margin; keep the button centred on the box itself.
    var mt = parseFloat(getComputedStyle(input).marginTop) || 0;
    if (mt) s.top = 'calc(50% + ' + (mt / 2) + 'px)';
    btn.addEventListener('click', function () {
      var show = input.type === 'password';
      input.type = show ? 'text' : 'password';
      btn.textContent = show ? 'Hide' : 'Show';
      btn.setAttribute('aria-pressed', String(show));
      btn.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
      input.focus({ preventScroll: true });
    });
    wrap.appendChild(btn);
    // Never leave a password showing when the form is sent.
    if (input.form) input.form.addEventListener('submit', function () { input.type = 'password'; });
  });
})();

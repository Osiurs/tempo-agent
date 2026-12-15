// ============================================================
// Tempo - client glue
// Dark mode toggle, HTMX notifications, cron to Vietnamese
// ============================================================

// -----------------------------------------------------------
// Dark mode toggle
// -----------------------------------------------------------
(function () {
  function setTheme(t) {
    document.documentElement.classList.toggle('dark', t === 'dark');
    try { localStorage.setItem('tempo-theme', t); } catch (e) {}
  }
  function currentTheme() {
    return document.documentElement.classList.contains('dark') ? 'dark' : 'light';
  }
  document.addEventListener('DOMContentLoaded', () => {
    const btn = document.getElementById('theme-toggle');
    if (btn) btn.addEventListener('click', () => {
      setTheme(currentTheme() === 'dark' ? 'light' : 'dark');
    });
  });
  // Follow system changes only if user never picked
  try {
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    mq.addEventListener('change', (e) => {
      if (!localStorage.getItem('tempo-theme')) {
        document.documentElement.classList.toggle('dark', e.matches);
      }
    });
  } catch (e) {}
})();

// -----------------------------------------------------------
// Cron → tiếng Việt
// Accepts 5-field cron. Returns a short human string.
// -----------------------------------------------------------
window.cronToVi = function cronToVi(expr) {
  if (!expr || typeof expr !== 'string') return '';
  const parts = expr.trim().split(/\s+/);
  if (parts.length !== 5) return expr;
  const [mi, hr, dom, mon, dow] = parts;
  const DOW_VI = { '0': 'CN', '1': 'T2', '2': 'T3', '3': 'T4', '4': 'T5', '5': 'T6', '6': 'T7', '7': 'CN' };

  // Every N minutes
  let m;
  if ((m = mi.match(/^\*\/(\d+)$/)) && hr === '*' && dom === '*' && mon === '*' && dow === '*') {
    return 'mỗi ' + m[1] + ' phút';
  }
  // Every N hours at minute 0
  if (mi === '0' && (m = hr.match(/^\*\/(\d+)$/)) && dom === '*' && mon === '*' && dow === '*') {
    return 'mỗi ' + m[1] + ' giờ';
  }
  // Every hour at specific minute
  if (/^\d+$/.test(mi) && hr === '*' && dom === '*' && mon === '*' && dow === '*') {
    return 'mỗi giờ, phút :' + String(mi).padStart(2, '0');
  }
  // Daily at HH:MM
  if (/^\d+$/.test(mi) && /^\d+$/.test(hr) && dom === '*' && mon === '*' && dow === '*') {
    return 'mỗi ngày lúc ' + String(hr).padStart(2, '0') + ':' + String(mi).padStart(2, '0');
  }
  // Weekly on specific days at HH:MM
  if (/^\d+$/.test(mi) && /^\d+$/.test(hr) && dom === '*' && mon === '*' && dow !== '*') {
    const days = dow.split(/[,\-]/).map(d => DOW_VI[d] || d).join(' ');
    // range (3-5) vs list (1,3,5)
    const label = dow.includes('-')
      ? dow.split('-').map(d => DOW_VI[d] || d).join('-')
      : days;
    return label + ' lúc ' + String(hr).padStart(2, '0') + ':' + String(mi).padStart(2, '0');
  }
  // Monthly on day N at HH:MM
  if (/^\d+$/.test(mi) && /^\d+$/.test(hr) && /^\d+$/.test(dom) && mon === '*' && dow === '*') {
    return 'ngày ' + dom + ' hàng tháng lúc ' + String(hr).padStart(2, '0') + ':' + String(mi).padStart(2, '0');
  }
  return expr;  // fallback: raw cron
};

// Hydrate elements marked data-cron with the translated label.
// Usage: <span data-cron="0 9 * * 1-5"></span>
function hydrateCron(root) {
  (root || document).querySelectorAll('[data-cron]').forEach(el => {
    const raw = el.getAttribute('data-cron');
    const vi = window.cronToVi(raw);
    if (vi && vi !== raw) {
      el.textContent = vi;
      el.setAttribute('title', raw);
    } else {
      el.textContent = raw;
    }
  });
}
document.addEventListener('DOMContentLoaded', () => hydrateCron());
document.addEventListener('htmx:afterSwap', (e) => hydrateCron(e.target));

// -----------------------------------------------------------
// HTMX global behavior - toast on run
// -----------------------------------------------------------
document.addEventListener('htmx:afterRequest', (e) => {
  const xhr = e.detail.xhr;
  if (xhr.responseURL && xhr.responseURL.includes('/run')) {
    try {
      const body = JSON.parse(xhr.responseText);
      const msg = body.status === 'success' ? 'Chạy xong' :
                  body.status === 'skipped' ? 'Bỏ qua: ' + (body.reason || '') :
                  body.status === 'failed'  ? 'Lỗi: ' + (body.error || '').slice(0, 60) :
                  'Status: ' + body.status;
      window.dispatchEvent(new CustomEvent('toast', { detail: msg }));
    } catch { /* ignore */ }
  }
});

document.addEventListener('htmx:responseError', (e) => {
  window.dispatchEvent(new CustomEvent('toast', { detail: 'Lỗi: ' + e.detail.xhr.status }));
});

// Register service worker for PWA
if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/static/sw.js').catch(() => {});
  });
}

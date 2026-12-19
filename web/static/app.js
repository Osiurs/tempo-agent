// ============================================================
// Tempo - client glue
// Dark mode toggle, HTMX notifications, cron to Vietnamese
// ============================================================

// -----------------------------------------------------------
// Dark mode toggle (both Desktop & Mobile buttons)
// -----------------------------------------------------------
(function () {
  function setTheme(t) {
    document.documentElement.classList.add('theme-transitioning');
    document.documentElement.classList.toggle('dark', t === 'dark');
    try { localStorage.setItem('tempo-theme', t); } catch (e) {}
    setTimeout(() => document.documentElement.classList.remove('theme-transitioning'), 200);
  }
  function currentTheme() {
    return document.documentElement.classList.contains('dark') ? 'dark' : 'light';
  }
  document.addEventListener('DOMContentLoaded', () => {
    ['theme-toggle', 'theme-toggle-mobile'].forEach((id) => {
      const btn = document.getElementById(id);
      if (btn) {
        btn.addEventListener('click', () => {
          setTheme(currentTheme() === 'dark' ? 'light' : 'dark');
        });
      }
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
// Cron → tiếng Việt tự nhiên
// Accepts 5-field cron. Returns a friendly Vietnamese sentence.
// -----------------------------------------------------------
window.cronToVi = function cronToVi(expr) {
  if (!expr || typeof expr !== 'string') return '';
  const parts = expr.trim().split(/\s+/);
  if (parts.length !== 5) return expr;
  const [mi, hr, dom, mon, dow] = parts;
  const DOW_VI = {
    '0': 'CN', '1': 'T2', '2': 'T3', '3': 'T4', '4': 'T5', '5': 'T6', '6': 'T7', '7': 'CN',
    'mon': 'T2', 'tue': 'T3', 'wed': 'T4', 'thu': 'T5', 'fri': 'T6', 'sat': 'T7', 'sun': 'CN'
  };

  function dowLabel(rawDow) {
    const low = rawDow.toLowerCase();
    if (low === '*') return '';
    return low.split(',').map((seg) => {
      if (seg.includes('-')) {
        const [a, b] = seg.split('-');
        return (DOW_VI[a] || a) + ' đến ' + (DOW_VI[b] || b);
      }
      return DOW_VI[seg] || seg;
    }).join(', ');
  }

  let m;
  const dPrefix = dow !== '*' ? dowLabel(dow) + ', ' : '';

  // Every N minutes
  if ((m = mi.match(/^\*\/(\d+)$/)) && hr === '*' && dom === '*' && mon === '*') {
    return dPrefix + 'mỗi ' + m[1] + ' phút';
  }
  // Every N hours
  if (/^\d+$/.test(mi) && (m = hr.match(/^\*\/(\d+)$/)) && dom === '*' && mon === '*') {
    return dPrefix + 'mỗi ' + m[1] + ' giờ';
  }
  // Range step hours (e.g. 0 8-18/2 * * 1-5)
  if (/^\d+$/.test(mi) && (m = hr.match(/^(\d+)-(\d+)\/(\d+)$/)) && dom === '*' && mon === '*') {
    return dPrefix + 'mỗi ' + m[3] + ' giờ (' + String(m[1]).padStart(2, '0') + 'h–' + String(m[2]).padStart(2, '0') + 'h)';
  }
  // Every hour at specific minute
  if (/^\d+$/.test(mi) && hr === '*' && dom === '*' && mon === '*' && dow === '*') {
    return 'mỗi giờ, phút :' + String(mi).padStart(2, '0');
  }
  // Daily or Weekly at multiple hours (e.g. 0 8,20 * * *)
  if (/^\d+$/.test(mi) && /^\d+(,\d+)+$/.test(hr) && dom === '*' && mon === '*') {
    const times = hr.split(',').map(h => String(h).padStart(2, '0') + ':' + String(mi).padStart(2, '0')).join(', ');
    if (dow === '*') return 'mỗi ngày lúc ' + times;
    return dowLabel(dow) + ' lúc ' + times;
  }
  // Daily at HH:MM
  if (/^\d+$/.test(mi) && /^\d+$/.test(hr) && dom === '*' && mon === '*' && dow === '*') {
    return 'mỗi ngày lúc ' + String(hr).padStart(2, '0') + ':' + String(mi).padStart(2, '0');
  }
  // Weekly on specific days at HH:MM
  if (/^\d+$/.test(mi) && /^\d+$/.test(hr) && dom === '*' && mon === '*' && dow !== '*') {
    return dowLabel(dow) + ' lúc ' + String(hr).padStart(2, '0') + ':' + String(mi).padStart(2, '0');
  }
  // Monthly on day N at HH:MM
  if (/^\d+$/.test(mi) && /^\d+$/.test(hr) && /^\d+$/.test(dom) && mon === '*' && dow === '*') {
    return 'ngày ' + dom + ' hàng tháng lúc ' + String(hr).padStart(2, '0') + ':' + String(mi).padStart(2, '0');
  }
  return expr;
};

function hydrateCron(root) {
  (root || document).querySelectorAll('[data-cron]').forEach(el => {
    const raw = el.getAttribute('data-cron');
    const vi = window.cronToVi(raw);
    if (vi && vi !== raw) {
      el.textContent = vi;
      el.setAttribute('title', 'Biểu thức lịch: ' + raw);
    } else {
      el.textContent = raw;
    }
  });
}
document.addEventListener('DOMContentLoaded', () => hydrateCron());
document.addEventListener('htmx:afterSwap', (e) => hydrateCron(e.target));

// -----------------------------------------------------------
// HTMX global behavior - friendly Vietnamese toast on run
// (Single source of truth so elements don't double-fire toasts)
// -----------------------------------------------------------
document.addEventListener('htmx:beforeRequest', (e) => {
  const elt = e.detail?.elt;
  if (elt && elt.hasAttribute('data-custom-toast')) return;
  const path = e.detail?.requestConfig?.path || '';
  if (path.endsWith('/run')) {
    window.dispatchEvent(new CustomEvent('toast', {
      detail: { message: '⟳ Đang chạy tác vụ AI...', kind: 'info' }
    }));
  }
});

document.addEventListener('htmx:afterRequest', (e) => {
  const elt = e.detail?.elt;
  if (elt && elt.hasAttribute('data-custom-toast')) return;
  const xhr = e.detail.xhr;
  if (xhr && xhr.responseURL && xhr.responseURL.includes('/run')) {
    try {
      const body = JSON.parse(xhr.responseText);
      let detail;
      if (body.status === 'pending_approval' || (Array.isArray(body.queued_approvals) && body.queued_approvals.length > 0)) {
        detail = {
          message: '✋ AI đã soạn xong bản nháp — đang chờ bạn duyệt gửi!',
          kind: 'warn',
          duration: 6000,
          actionLabel: 'Mở duyệt →',
          actionHref: '/inbox#approvals'
        };
      } else if (body.status === 'success') {
        detail = {
          message: '✓ Đã chạy xong thành công!',
          kind: 'success',
          actionLabel: body.execution_id ? 'Xem kết quả →' : null,
          actionHref: '/inbox'
        };
      } else if (body.status === 'blocked') {
        detail = {
          message: '⚠ ' + (body.reason || 'Đã chạm hạn mức Token'),
          kind: 'warn',
          duration: 6500
        };
      } else if (body.status === 'skipped') {
        detail = { message: 'Đã bỏ qua: ' + (body.reason || 'đang tắt'), kind: 'info' };
      } else if (body.status === 'timeout') {
        detail = { message: '⏱ Quá thời gian chạy cho phép', kind: 'error', duration: 6000 };
      } else if (body.status === 'failed') {
        detail = {
          message: '✗ Lỗi: ' + (body.error || 'Xem chi tiết trong Nhật ký').slice(0, 95),
          kind: 'error',
          duration: 6500
        };
      } else {
        detail = { message: 'Trạng thái: ' + body.status, kind: 'info' };
      }
      window.dispatchEvent(new CustomEvent('toast', { detail }));
      if (window.htmx) window.htmx.trigger(document.body, 'run-finished');
    } catch { /* ignore */ }
  }
});

document.addEventListener('htmx:responseError', (e) => {
  const xhr = e.detail?.xhr;
  if (xhr && xhr.status === 429 && xhr.responseText) {
    try {
      const b = JSON.parse(xhr.responseText);
      if (b && b.reason) {
        window.dispatchEvent(new CustomEvent('toast', {
          detail: { message: '⚠ ' + b.reason, kind: 'warn', duration: 6500 }
        }));
        return;
      }
    } catch {}
  }
  window.dispatchEvent(new CustomEvent('toast', {
    detail: { message: 'Không thực hiện được (mã lỗi ' + (xhr ? xhr.status : '?') + ')', kind: 'error', duration: 5500 }
  }));
});

// Register root service worker for PWA
if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
  });
}

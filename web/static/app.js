// HTMX global behavior
document.addEventListener('htmx:afterRequest', (e) => {
  const xhr = e.detail.xhr;
  // Notify on run
  if (xhr.responseURL && xhr.responseURL.includes('/run')) {
    try {
      const body = JSON.parse(xhr.responseText);
      const msg = body.status === 'success' ? '✓ Chạy xong' :
                  body.status === 'skipped' ? '⊘ Bỏ qua: ' + (body.reason || '') :
                  body.status === 'failed'  ? '✗ Lỗi: ' + (body.error || '').slice(0, 60) :
                  'Status: ' + body.status;
      window.dispatchEvent(new CustomEvent('toast', {detail: msg}));
    } catch { /* ignore */ }
  }
});

document.addEventListener('htmx:responseError', (e) => {
  window.dispatchEvent(new CustomEvent('toast', {detail: 'Lỗi: ' + e.detail.xhr.status}));
});

// Register service worker for PWA
if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/static/sw.js').catch(() => {});
  });
}

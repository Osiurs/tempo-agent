#!/usr/bin/env node
/* Copy vendored JS / CSS / font files from node_modules into web/static/vendor.
 * Run after `npm install` and the tailwindcss build. Idempotent. */
const fs = require('fs');
const path = require('path');

const WEB = path.resolve(__dirname, '..');
const VENDOR = path.join(WEB, 'static', 'vendor');
const FONTS = path.join(WEB, 'static', 'fonts');
fs.mkdirSync(VENDOR, { recursive: true });
fs.mkdirSync(FONTS, { recursive: true });

function copy(src, dst) {
  fs.copyFileSync(src, dst);
  console.log(`  ${path.relative(WEB, dst)}`);
}

console.log('[vendor] copying JS libs');
copy(path.join(WEB, 'node_modules/htmx.org/dist/htmx.min.js'),      path.join(VENDOR, 'htmx.min.js'));
copy(path.join(WEB, 'node_modules/alpinejs/dist/cdn.min.js'),       path.join(VENDOR, 'alpine.min.js'));

console.log('[vendor] copying Phosphor icons');

// Rewrite each Phosphor style.css to reference only the woff2 file we ship.
// Browsers all support woff2; dropping the ttf/woff/svg fallbacks saves ~1 MB.
function trimPhosphorCss(src, dst) {
  let text = fs.readFileSync(src, 'utf8');
  text = text.replace(
    /src:\s*url\("(\.\/[^"]+\.woff2)"\)\s*format\("woff2"\),\s*(?:url\("[^"]+"\)\s*format\("[^"]+"\),?\s*)+;/g,
    (_, woff2Path) => `src: url("${woff2Path}") format("woff2");`,
  );
  fs.writeFileSync(dst, text);
  console.log(`  ${path.relative(WEB, dst)}`);
}
trimPhosphorCss(path.join(WEB, 'node_modules/@phosphor-icons/web/src/regular/style.css'), path.join(VENDOR, 'ph-regular.css'));
trimPhosphorCss(path.join(WEB, 'node_modules/@phosphor-icons/web/src/fill/style.css'),    path.join(VENDOR, 'ph-fill.css'));
trimPhosphorCss(path.join(WEB, 'node_modules/@phosphor-icons/web/src/bold/style.css'),    path.join(VENDOR, 'ph-bold.css'));
// Phosphor ships its font files next to each style — bundle only woff2 (modern
// browsers all support it; the ttf/woff fallbacks add ~1 MB for near-zero reach).
for (const variant of ['regular', 'fill', 'bold']) {
  const srcDir = path.join(WEB, 'node_modules/@phosphor-icons/web/src', variant);
  for (const f of fs.readdirSync(srcDir)) {
    if (f.endsWith('.woff2')) {
      copy(path.join(srcDir, f), path.join(VENDOR, f));
    }
  }
}

console.log('[vendor] copying Be Vietnam Pro (Vietnamese + Latin) & Geist Mono font files');
const fontMap = [
  ['@fontsource/be-vietnam-pro/files/be-vietnam-pro-vietnamese-400-normal.woff2', 'bvp-vi-400.woff2'],
  ['@fontsource/be-vietnam-pro/files/be-vietnam-pro-latin-ext-400-normal.woff2',  'bvp-le-400.woff2'],
  ['@fontsource/be-vietnam-pro/files/be-vietnam-pro-latin-400-normal.woff2',      'bvp-la-400.woff2'],
  ['@fontsource/be-vietnam-pro/files/be-vietnam-pro-vietnamese-500-normal.woff2', 'bvp-vi-500.woff2'],
  ['@fontsource/be-vietnam-pro/files/be-vietnam-pro-latin-ext-500-normal.woff2',  'bvp-le-500.woff2'],
  ['@fontsource/be-vietnam-pro/files/be-vietnam-pro-latin-500-normal.woff2',      'bvp-la-500.woff2'],
  ['@fontsource/be-vietnam-pro/files/be-vietnam-pro-vietnamese-600-normal.woff2', 'bvp-vi-600.woff2'],
  ['@fontsource/be-vietnam-pro/files/be-vietnam-pro-latin-ext-600-normal.woff2',  'bvp-le-600.woff2'],
  ['@fontsource/be-vietnam-pro/files/be-vietnam-pro-latin-600-normal.woff2',      'bvp-la-600.woff2'],
  ['@fontsource/be-vietnam-pro/files/be-vietnam-pro-vietnamese-700-normal.woff2', 'bvp-vi-700.woff2'],
  ['@fontsource/be-vietnam-pro/files/be-vietnam-pro-latin-ext-700-normal.woff2',  'bvp-le-700.woff2'],
  ['@fontsource/be-vietnam-pro/files/be-vietnam-pro-latin-700-normal.woff2',      'bvp-la-700.woff2'],
  ['@fontsource/geist-sans/files/geist-sans-latin-400-normal.woff2', 'geist-400.woff2'],
  ['@fontsource/geist-sans/files/geist-sans-latin-500-normal.woff2', 'geist-500.woff2'],
  ['@fontsource/geist-sans/files/geist-sans-latin-600-normal.woff2', 'geist-600.woff2'],
  ['@fontsource/geist-sans/files/geist-sans-latin-700-normal.woff2', 'geist-700.woff2'],
  ['@fontsource/geist-mono/files/geist-mono-latin-400-normal.woff2', 'geist-mono-400.woff2'],
  ['@fontsource/geist-mono/files/geist-mono-latin-500-normal.woff2', 'geist-mono-500.woff2'],
];
for (const [src, dst] of fontMap) {
  copy(path.join(WEB, 'node_modules', src), path.join(FONTS, dst));
}
console.log('[vendor] done');

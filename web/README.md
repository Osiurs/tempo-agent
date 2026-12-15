# web/

Front-end assets. Everything served at `/static/*` is committed into the repo so
the app runs offline without any CDN. Node is only needed when you change CSS
tokens, bump a vendored library version, or add new Tailwind classes that aren't
yet in the built `app.tailwind.css`.

## Rebuilding after a change

```bash
cd web
npm install          # one-time, grabs tailwindcss + the vendored libs
npm run build        # rebuild app.tailwind.css then re-copy vendor files
```

`npm run build` does two things in order:

1. `tailwindcss -i src/input.css -o static/app.tailwind.css --minify` — scans
   `templates/**/*.html` (per `tailwind.config.js`) and produces the single
   minified stylesheet that `base.html` loads.
2. `node scripts/vendor.js` — copies HTMX, Alpine.js, Phosphor icon CSS/woff2
   and Geist font files from `node_modules/` into `static/vendor/` and
   `static/fonts/`, trimming Phosphor's `@font-face` to woff2-only.

Commit the regenerated `static/app.tailwind.css`, `static/vendor/*` and
`static/fonts/*` so a fresh clone can serve them directly.

## What's self-hosted

| Asset | Source package | Served at |
| --- | --- | --- |
| Tailwind utilities | `tailwindcss` CLI (build time) | `/static/app.tailwind.css` |
| HTMX 1.9.12 | `htmx.org` | `/static/vendor/htmx.min.js` |
| Alpine 3.14.1 | `alpinejs` | `/static/vendor/alpine.min.js` |
| Phosphor icons (regular + fill) | `@phosphor-icons/web` | `/static/vendor/ph-{regular,fill}.css` + `Phosphor*.woff2` |
| Geist (400/500/600/700) | `@fontsource/geist-sans` | `/static/fonts/geist-*.woff2` |
| Geist Mono (400/500) | `@fontsource/geist-mono` | `/static/fonts/geist-mono-*.woff2` |

Total vendored size is ≈700 KB (Phosphor icon fonts dominate). The old
`cdn.tailwindcss.com` script alone was ≈3 MB *and* parsed the DOM at runtime on
every page load, which the Tailwind team warns not to use in production.
`app.tailwind.css` is a static 32 KB file — no runtime parser, no console
warning, and no external DNS lookups on first paint.

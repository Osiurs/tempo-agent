/** Tailwind config — mirrors the inline config that used to live in base.html. */
module.exports = {
  darkMode: 'class',
  content: ['./templates/**/*.html', './static/app.js', '../api/auth.py', '../api/web.py'],
  theme: {
    extend: {
      fontFamily: {
        sans: ['"Be Vietnam Pro"', 'Geist', 'ui-sans-serif', 'system-ui', '-apple-system', 'sans-serif'],
        mono: ['"Be Vietnam Pro"', '"Geist Mono"', 'ui-monospace', 'monospace'],
      },
      colors: {
        accent: {
          50:  '#ecfdf5',
          100: '#d1fae5',
          400: '#34d399',
          500: '#10b981',
          600: '#059669',
          700: '#047857',
        },
      },
    },
  },
}

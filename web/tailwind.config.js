/** Tailwind config — mirrors the inline config that used to live in base.html. */
module.exports = {
  darkMode: 'class',
  content: ['./templates/**/*.html', './static/app.js', '../api/auth.py', '../api/web.py'],
  theme: {
    extend: {
      fontFamily: {
        sans: ['Geist', 'ui-sans-serif', 'system-ui', 'sans-serif'],
        mono: ['"Geist Mono"', 'ui-monospace', 'monospace'],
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

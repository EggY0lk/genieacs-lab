/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    './static/index.html',
    './static/tools/speedtest/index.html',
    './static/tools/wifi/index.html',
    './static/tools/*/index.html'
  ],
  theme: {
    extend: {
      fontFamily: {
        sans: ["Inter", "ui-sans-serif", "system-ui", "Segoe UI", "sans-serif"],
      },
    },
  },
  plugins: [],
};

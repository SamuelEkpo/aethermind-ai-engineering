/** @type {import('tailwindcss').config} */
module.exports = {
  darkMode: ["class"],
  content: [
    "./src/**/*.{js,ts,jsx,tsx}",
    "./app/**/*.{js,ts,jsx,tsx}",
  ],
  theme: {
    extend: {
      fontFamily: {
        inter: ["Inter", "sans-serif"],
        "space-grotesk": ["Space Grotesk", "sans-serif"],
        "jetbrains-mono": ["JetBrains Mono", "monospace"],
      },
      colors: {
        navy: "#101B32",
        blue: "#2563EB",
        cyan: "#06B6D4",
        background: "var(--background)",
        foreground: "var(--foreground)",
      },
    },
  },
  plugins: [require("tailwindcss-animate")],
}
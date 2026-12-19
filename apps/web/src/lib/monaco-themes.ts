/* AetherMind Monaco Themes — Locked Identity */

/* Dark theme for Monaco editor — matching navy #101B32, blue #2563EB, cyan #06B6D4 */
export const MONACO_DARK_THEME = {
  base: "vs-dark",
  inherit: true,
  rules: [
    { token: "comment", foreground: "#5a737c", fontStyle: "italic" },
    { token: "keyword", foreground: "#c85825", fontStyle: "bold" },
    { token: "string", foreground: "#032f62" },
    { token: "number", foreground: "#005cc5" },
    { token: "function", foreground: "#06B6D4" },
    { token: "type", foreground: "#2563EB" },
    { token: "variable", foreground: "#101B32" },
    { token: "class-name", foreground: "#2563EB" },
    { token: "boolean", foreground: "#8a0fbf" },
  ],
  colors: {
    "editor.background": "#0f172a",
    "editor.foreground": "#f1f5f9",
    "editorLineNumber.foreground": "#64748b",
    "editorCursor.foreground": "#06B6D4",
    "selection.background": "rgba(6, 182, 212, 0.3)",
  },
};

/* Light theme for Monaco editor */
export const MONACO_LIGHT_THEME = {
  base: "vs",
  inherit: true,
  rules: [
    { token: "comment", foreground: "#5a737c", fontStyle: "italic" },
    { token: "keyword", foreground: "#c85825", fontStyle: "bold" },
    { token: "string", foreground: "#062f4a" },
    { token: "number", foreground: "#032f62" },
    { token: "function", foreground: "#06B6D4" },
    { token: "type", foreground: "#2563EB" },
    { token: "variable", foreground: "#1e293b" },
    { token: "class-name", foreground: "#2563EB" },
    { token: "boolean", foreground: "#8a0fbf" },
  ],
  colors: {
    "editor.background": "#ffffff",
    "editor.foreground": "#1e293b",
    "editorLineNumber.foreground": "#64748b",
    "editorCursor.foreground": "#06B6D4",
    "selection.background": "rgba(6, 182, 212, 0.15)",
  },
};
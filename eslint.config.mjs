import js from "@eslint/js";
import globals from "globals";

// The pages load these as classic scripts sharing one global scope, so what one file
// defines for the others is declared here, and unused top-level names aren't flagged.
const shared = {
  nekoEngine: "readonly", // engine.js
  localSeek: "readonly", // seekrun.js
  gettext: "readonly", // Django's JavaScript catalog
  ngettext: "readonly",
  interpolate: "readonly",
};

export default [
  { ignores: ["planner/static/planner/fonts/**", "planner/static/planner/icons/**"] },
  js.configs.recommended,
  {
    files: ["planner/static/planner/**/*.js"],
    languageOptions: {
      ecmaVersion: "latest",
      sourceType: "script",
      globals: { ...globals.browser, ...shared },
    },
    rules: { "no-unused-vars": ["error", { vars: "local" }] },
  },
  {
    files: ["planner/static/planner/*-worker.js"],
    languageOptions: { globals: { ...globals.worker } },
  },
];

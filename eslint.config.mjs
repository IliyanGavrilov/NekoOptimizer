import js from "@eslint/js";
import globals from "globals";

// The pages load these as classic scripts sharing one global scope, so what one file
// defines for the others is declared here, and unused top-level names aren't flagged.
const shared = Object.fromEntries(
  [
    ...["DISPLAY_KEY", "FORM_KEY", "restorePick", "renameForms", "syncCatDisplay"], // app.js
    ...["seedKeeper", "wireFollowAlong", "copyToClipboard"], // app.js
    "nekoEngine", // engine.js
    "localSeek", // seekrun.js
    ...["gettext", "ngettext", "interpolate"], // Django's JavaScript catalog
  ].map((name) => [name, "readonly"]),
);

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
    rules: {
      "no-unused-vars": ["error", { vars: "local", ignoreRestSiblings: true }],
      // The file that defines a shared name is allowed to; the others read it.
      "no-redeclare": ["error", { builtinGlobals: false }],
      // Flags `let ok = false; try { ok = ... } catch {}`, where the default is the point.
      "no-useless-assignment": "off",
    },
  },
  {
    files: ["planner/static/planner/*-worker.js"],
    languageOptions: { globals: { ...globals.worker } },
  },
];

// Lint for the dashboard (sellbird/web). These are classic browser scripts, not
// modules: auth.js and app.js share one global scope, and index.html calls
// app.js's functions from inline handlers.
import js from '@eslint/js';
import globals from 'globals';

export default [
  { ignores: ['node_modules/', '.venv/', 'sellbird/web/fonts/'] },
  js.configs.recommended,
  {
    files: ['sellbird/web/**/*.js'],
    languageOptions: {
      ecmaVersion: 'latest',
      sourceType: 'script',
      globals: { ...globals.browser },
    },
  },
];

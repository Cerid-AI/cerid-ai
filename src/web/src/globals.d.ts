// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

/**
 * Version baked at build time from `src/web/package.json` — see the `define`
 * block in `vite.config.ts`. That manifest tracks `pyproject.toml`
 * `[project].version`, which is what the API reports.
 *
 * `window.__ENV__.VITE_APP_VERSION` is the runtime value (the container
 * entrypoint fills it from the same toml when the operator does not set it)
 * and wins when it is non-empty.
 */
declare const __APP_VERSION__: string

declare module "*.html?raw" {
  const src: string
  export default src
}

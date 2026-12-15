// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

// Runtime env from the container, then the build-time constant. A blank env
// value is the compose default (${VITE_APP_VERSION:-}) and is not a version.
function webAppVersion(): string {
  const env = (globalThis as { __ENV__?: { VITE_APP_VERSION?: string } }).__ENV__
  const fromEnv = env?.VITE_APP_VERSION?.trim()
  if (fromEnv) return fromEnv
  return typeof __APP_VERSION__ === "string" ? __APP_VERSION__.trim() : ""
}

export function AppVersionLabel() {
  const version = webAppVersion()
  if (!version) return null
  return (
    <span data-testid="app-version" className="font-mono tabular-nums" title="App version">
      v{version}
    </span>
  )
}

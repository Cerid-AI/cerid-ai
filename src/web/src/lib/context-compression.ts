// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { logSwallowedError } from "@/lib/log-swallowed"

/** Matches the server's ENABLE_CONTEXT_COMPRESSION default. */
export const CONTEXT_COMPRESSION_KEY = "cerid-context-compression"
export const CONTEXT_COMPRESSION_EVENT = "cerid-context-compression"

export function readContextCompression(): boolean {
  try {
    const stored = localStorage.getItem(CONTEXT_COMPRESSION_KEY)
    if (stored === null) return true
    return stored === "true"
  } catch (err) {
    logSwallowedError(err, "localStorage.getItem", { key: CONTEXT_COMPRESSION_KEY })
    return true
  }
}

/** The settings page and the chat share this. A storage event does not fire
 *  in the tab that wrote the key, so the chat also listens for the event. */
export function publishContextCompression(value: boolean): void {
  try {
    localStorage.setItem(CONTEXT_COMPRESSION_KEY, String(value))
  } catch (err) {
    logSwallowedError(err, "localStorage.setItem", { key: CONTEXT_COMPRESSION_KEY })
  }
  window.dispatchEvent(new CustomEvent(CONTEXT_COMPRESSION_EVENT, { detail: value }))
}

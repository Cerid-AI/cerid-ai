// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

/**
 * Frontend error reporting.
 *
 * With `VITE_SENTRY_DSN_WEB` (runtime `window.__ENV__`, else the build-time
 * Vite env), this initializes `@sentry/react`. Without a DSN, a production
 * build posts a small record to the MCP API through the same `/api/mcp`
 * proxy the SPA already uses. nginx injects the API key there. Dev builds
 * stay quiet.
 */

import { MCP_BASE } from "./api/common"

// Read at send time. This file, log-swallowed.ts, and api/common.ts import
// each other, so MCP_BASE is still unset while the modules initialize.
function clientErrorEndpoint(): string {
  return `${MCP_BASE.replace(/\/$/, "")}/client-errors`
}

// @sentry/react is loaded dynamically — typing it here would force
// every build env to have the package installed even when DSN is unset.
interface SentryShape {
  init: (options: Record<string, unknown>) => void
  captureException: (err: unknown, hint?: { extra?: Record<string, unknown> }) => void
  addBreadcrumb: (crumb: {
    category: string
    message: string
    data?: Record<string, unknown>
    level?: string
  }) => void
}

interface ClientErrorRecord {
  message: string
  name: string
  stack: string
  path: string
  release: string
  timestamp: string
}

const MAX_PER_MINUTE = 10
const WINDOW_MS = 60_000
const MAX_BODY_BYTES = 4096
const MAX_MESSAGE = 500
const MAX_NAME = 80
const MAX_STACK = 2000
const MAX_PATH = 300
const MAX_RELEASE = 80

let _sentry: SentryShape | null = null
let _initialized = false
let _fallback = false
let _onError: ((event: ErrorEvent) => void) | null = null
let _onRejection: ((event: PromiseRejectionEvent) => void) | null = null
let _windowStarted = 0
let _sentInWindow = 0
const _seen = new Set<string>()

function runtimeEnv(): Record<string, string> | undefined {
  return (globalThis as { __ENV__?: Record<string, string> }).__ENV__
}

function readDsn(): string {
  const dsn = runtimeEnv()?.VITE_SENTRY_DSN_WEB || import.meta.env.VITE_SENTRY_DSN_WEB || ""
  return typeof dsn === "string" ? dsn.trim() : ""
}

function clip(value: string, max: number): string {
  return value.length <= max ? value : value.slice(0, max)
}

function releaseTag(): string {
  const value =
    runtimeEnv()?.VITE_APP_VERSION || import.meta.env.VITE_APP_VERSION || __APP_VERSION__ || "dev"
  return clip(String(value || "dev"), MAX_RELEASE)
}

function urlPath(): string {
  if (typeof window === "undefined") return "/"
  const path = window.location?.pathname || "/"
  const normalized = path.startsWith("/") ? path : `/${path}`
  return clip(normalized.split("?")[0].split("#")[0], MAX_PATH) || "/"
}

function errorName(name: string): string {
  const cleaned = name.replace(/[^A-Za-z0-9_$]/g, "")
  return clip(cleaned || "Error", MAX_NAME)
}

function recordFrom(err: unknown): ClientErrorRecord | null {
  let name = "Error"
  let message = ""
  let stack = ""
  if (err instanceof Error) {
    name = err.name || "Error"
    message = err.message || err.name || "Error"
    stack = err.stack || ""
  } else if (typeof err === "string") {
    message = err
  } else {
    return null
  }
  message = message.trim()
  if (!message) return null
  return {
    message: clip(message, MAX_MESSAGE),
    name: errorName(name),
    stack: clip(stack, MAX_STACK),
    path: urlPath(),
    release: releaseTag(),
    timestamp: new Date().toISOString(),
  }
}

function allow(message: string): boolean {
  const now = Date.now()
  if (_windowStarted === 0 || now - _windowStarted >= WINDOW_MS) {
    _windowStarted = now
    _sentInWindow = 0
    _seen.clear()
  }
  if (_seen.has(message) || _sentInWindow >= MAX_PER_MINUTE) return false
  _seen.add(message)
  _sentInWindow += 1
  return true
}

function sendRecord(record: ClientErrorRecord): void {
  if (!allow(record.message)) return
  let body = JSON.stringify(record)
  if (body.length > MAX_BODY_BYTES) {
    const overflow = body.length - MAX_BODY_BYTES
    record.stack = record.stack.slice(0, Math.max(0, record.stack.length - overflow - 32))
    body = JSON.stringify(record)
  }
  if (body.length > MAX_BODY_BYTES) return
  const url = clientErrorEndpoint()
  try {
    if (typeof navigator !== "undefined" && typeof navigator.sendBeacon === "function") {
      const blob = new Blob([body], { type: "application/json" })
      if (navigator.sendBeacon(url, blob)) return
    }
  } catch {
    // sendBeacon can throw if the URL is unusable; fetch is the fallback.
  }
  if (typeof fetch !== "function") return
  void fetch(url, {
    method: "POST",
    body,
    headers: {
      "Content-Type": "application/json",
      "X-Client-ID": "gui",
    },
    credentials: "same-origin",
    keepalive: true,
  }).catch(() => {
    // Reporting must not raise a second error.
  })
}

function report(err: unknown): void {
  if (!_fallback) return
  const record = recordFrom(err)
  if (record) sendRecord(record)
}

function installFallback(): void {
  _fallback = true
  if (typeof window === "undefined" || _onError) return
  _onError = (event: ErrorEvent) => {
    if (event.error instanceof Error) {
      report(event.error)
      return
    }
    if (typeof event.message === "string" && event.message.trim()) {
      report(new Error(event.message))
    }
  }
  _onRejection = (event: PromiseRejectionEvent) => {
    const reason = event.reason
    if (reason instanceof Error) {
      report(reason)
      return
    }
    if (typeof reason === "string" && reason.trim()) {
      const err = new Error(reason)
      err.name = "UnhandledRejection"
      report(err)
    }
  }
  window.addEventListener("error", _onError)
  window.addEventListener("unhandledrejection", _onRejection)
}

/** Drop listeners and module state. Tests call this between cases. */
export function resetClientErrorReportingForTests(): void {
  if (typeof window !== "undefined") {
    if (_onError) window.removeEventListener("error", _onError)
    if (_onRejection) window.removeEventListener("unhandledrejection", _onRejection)
  }
  _onError = null
  _onRejection = null
  _sentry = null
  _initialized = false
  _fallback = false
  _windowStarted = 0
  _sentInWindow = 0
  _seen.clear()
}

/** Idempotent init. Returns the Sentry module when a DSN loaded, else null. */
export async function initSentry(): Promise<SentryShape | null> {
  if (_initialized) return _sentry
  _initialized = true

  if (import.meta.env.DEV) return null
  const dsn = readDsn()
  const release = releaseTag()
  if (!dsn) {
    installFallback()
    return null
  }

  try {
    // Plain dynamic import so Vite resolves and code-splits it. It carried a
    // `/* @vite-ignore */` pragma and an `as string` cast, which together told
    // Vite to leave the specifier alone — so the built bundle asked the browser
    // to import a bare "@sentry/react", which no browser can resolve without an
    // import map. Sentry could therefore never initialize in a built app; the
    // catch below swallowed the failure and returned null, so it looked like
    // "no DSN configured" rather than a broken import. @sentry/react is a real
    // dependency (^10.69.0), so nothing needed to be hidden from the bundler.
    const Sentry = (await import("@sentry/react")) as unknown as SentryShape
    Sentry.init({
      dsn,
      release,
      environment: import.meta.env.MODE,
      tracesSampleRate: 0.1,
      replaysSessionSampleRate: 0,
      replaysOnErrorSampleRate: 1.0,
      beforeSend(event: { contexts?: { react?: { componentStack?: unknown } } }) {
        // Truncate component stacks — they may contain user-typed text.
        const stack = event.contexts?.react?.componentStack
        if (typeof stack === "string" && stack.length > 10_000) {
          event.contexts!.react!.componentStack = stack.slice(0, 10_000) + "...[truncated]"
        }
        return event
      },
    })
    _sentry = Sentry
    return Sentry
  } catch {
    // A configured DSN that fails to load must still leave a local record.
    installFallback()
    return null
  }
}

/**
 * Capture an exception. With Sentry up, that SDK gets it (including `extra`).
 * Otherwise a production build with no DSN posts the capped local record.
 * `extra` is never part of that record — it can hold typed text.
 */
export function captureException(err: unknown, extra?: Record<string, unknown>): void {
  if (_sentry) {
    _sentry.captureException(err, { extra })
    return
  }
  report(err)
}

/** Add a breadcrumb (used for intentional swallows). No-op when Sentry is down. */
export function addBreadcrumb(
  category: string,
  message: string,
  data?: Record<string, unknown>,
  level: "info" | "warning" | "error" = "info",
): void {
  if (!_sentry) return
  _sentry.addBreadcrumb({ category, message, data, level })
}

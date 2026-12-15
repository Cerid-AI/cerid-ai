// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { afterEach, describe, expect, it, vi } from "vitest"

vi.mock("@sentry/react", () => ({
  init: vi.fn(),
  captureException: vi.fn(),
  addBreadcrumb: vi.fn(),
}))

const ENDPOINT = "/api/mcp/client-errors"

async function loadSentry() {
  vi.stubEnv("DEV", false)
  vi.stubEnv("MODE", "production")
  vi.stubEnv("VITE_SENTRY_DSN_WEB", "")
  vi.stubEnv("VITE_MCP_URL", "")
  vi.resetModules()
  return import("../lib/sentry")
}

function recordFrom(body: Blob | string): Promise<Record<string, unknown>> {
  if (typeof body === "string") return Promise.resolve(JSON.parse(body) as Record<string, unknown>)
  return body.text().then((text) => JSON.parse(text) as Record<string, unknown>)
}

describe("browser error fallback", () => {
  const sendBeacon = vi.fn<(url: string, body?: BodyInit | null) => boolean>(() => true)

  afterEach(async () => {
    const sentry = await import("../lib/sentry")
    sentry.resetClientErrorReportingForTests()
    sendBeacon.mockReset()
    sendBeacon.mockReturnValue(true)
    vi.unstubAllGlobals()
    vi.unstubAllEnvs()
    delete (globalThis as { __ENV__?: unknown }).__ENV__
    vi.resetModules()
  })

  it("posts captureException and window errors when no DSN is configured", async () => {
    delete (globalThis as { __ENV__?: unknown }).__ENV__
    Object.defineProperty(navigator, "sendBeacon", {
      configurable: true,
      writable: true,
      value: sendBeacon,
    })
    const fetchSpy = vi.fn(() => Promise.resolve(new Response(null, { status: 204 })))
    vi.stubGlobal("fetch", fetchSpy)

    const { initSentry, captureException } = await loadSentry()
    expect(await initSentry()).toBeNull()

    const captured = new Error("fallback-capture")
    captured.name = "TypeError"
    captureException(captured, { fullMessage: "user typed this into the composer" })

    const windowErr = new Error("fallback-window")
    windowErr.name = "Error"
    window.dispatchEvent(new ErrorEvent("error", { message: windowErr.message, error: windowErr }))

    expect(sendBeacon).toHaveBeenCalledTimes(2)
    expect(fetchSpy).not.toHaveBeenCalled()

    const [captureUrl, captureBody] = sendBeacon.mock.calls[0]
    const [windowUrl, windowBody] = sendBeacon.mock.calls[1]
    expect(captureUrl).toBe(ENDPOINT)
    expect(windowUrl).toBe(ENDPOINT)

    const captureRecord = await recordFrom(captureBody as Blob)
    const windowRecord = await recordFrom(windowBody as Blob)
    expect(captureRecord).toMatchObject({
      message: "fallback-capture",
      name: "TypeError",
      path: window.location.pathname,
      release: "1.0.10",
    })
    expect(String(captureRecord.stack)).toContain("fallback-capture")
    expect(String(captureRecord.timestamp)).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}/)
    expect(captureRecord).not.toHaveProperty("fullMessage")
    expect(JSON.stringify(captureRecord)).not.toContain("user typed this")
    expect(windowRecord).toMatchObject({
      message: "fallback-window",
      name: "Error",
      path: window.location.pathname,
    })
  })

  it("does not use the fallback when a DSN is configured", async () => {
    ;(globalThis as { __ENV__?: Record<string, string> }).__ENV__ = {
      VITE_SENTRY_DSN_WEB: "https://public@example.ingest.sentry.io/1",
    }
    Object.defineProperty(navigator, "sendBeacon", {
      configurable: true,
      writable: true,
      value: sendBeacon,
    })
    const fetchSpy = vi.fn(() => Promise.resolve(new Response(null, { status: 204 })))
    vi.stubGlobal("fetch", fetchSpy)

    const { initSentry, captureException } = await loadSentry()
    const sentrySdk = await import("@sentry/react")
    expect(await initSentry()).toBe(sentrySdk)

    captureException(new Error("with-dsn"))
    // Vitest's jsdom reports a window "error" event as an uncaught exception
    // when no listener is registered. A configured DSN correctly installs none;
    // this listener only stops that report from failing the run.
    const observed = () => {}
    window.addEventListener("error", observed)
    try {
      window.dispatchEvent(
        new ErrorEvent("error", { message: "dsn-window", error: new Error("dsn-window") }),
      )
    } finally {
      window.removeEventListener("error", observed)
    }

    expect(sentrySdk.init).toHaveBeenCalled()
    expect(sentrySdk.captureException).toHaveBeenCalledTimes(1)
    expect(sendBeacon).not.toHaveBeenCalled()
    expect(fetchSpy).not.toHaveBeenCalled()
  })
})

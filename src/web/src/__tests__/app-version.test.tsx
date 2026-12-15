// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { StatusBar } from "@/components/layout/status-bar"

function wrapper({ children }: { children: React.ReactNode }) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
}

afterEach(() => {
  delete (globalThis as Record<string, unknown>).__ENV__
  vi.restoreAllMocks()
})

describe("status bar app version", () => {
  it("renders window.__ENV__.VITE_APP_VERSION", async () => {
    ;(globalThis as Record<string, unknown>).__ENV__ = { VITE_APP_VERSION: "9.8.7-env" }
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ status: "healthy", services: {} }),
      }),
    )

    render(<StatusBar />, { wrapper })

    expect(await screen.findByTestId("app-version")).toHaveTextContent("v9.8.7-env")
  })

  it("falls back to the build version when the env value is blank", async () => {
    ;(globalThis as Record<string, unknown>).__ENV__ = { VITE_APP_VERSION: "  " }
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ status: "healthy", services: {} }),
      }),
    )

    render(<StatusBar />, { wrapper })

    expect(await screen.findByTestId("app-version")).toHaveTextContent(`v${__APP_VERSION__}`)
  })
})

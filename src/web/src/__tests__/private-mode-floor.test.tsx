// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

/**
 * In multi-user mode an operator floor can hold Private Mode above the level a
 * user asked for. The server's reply names the level it enforces and the floor;
 * the settings page says so instead of showing the level that was requested.
 */
import { describe, it, expect, vi, beforeEach } from "vitest"
import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import PrivacyCategory from "@/components/settings/categories/privacy"
import { PRIVATE_MODE_LEVELS } from "@/lib/private-mode-levels"
import type { ServerSettings } from "@/lib/types"
import type { SettingsCategoryPageProps } from "@/components/settings/categories/page-props"

const settings = {
  feature_tier: "community", feature_flags: {}, categorize_mode: "smart", chunk_max_tokens: 512,
  chunk_overlap: 64, cost_sensitivity: "medium", enable_encryption: false, enable_feedback_loop: true,
  enable_hallucination_check: true, enable_memory_extraction: true, enable_model_router: false,
  hallucination_threshold: 0.7, enable_auto_inject: true, auto_inject_threshold: 0.55, auto_inject_max: 3,
  domains: [], taxonomy: {}, storage_mode: "extract_only", sync_backend: "", machine_id: "test",
  version: "1.0.0",
} as unknown as ServerSettings

const props: SettingsCategoryPageProps = { settings, patch: vi.fn().mockResolvedValue({ ok: true }), onRefresh: vi.fn() }

function wrapper({ children }: { children: React.ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>
}

function ok(data: unknown) {
  return Promise.resolve({
    ok: true, status: 200,
    json: () => Promise.resolve(data),
    text: () => Promise.resolve(JSON.stringify(data)),
  })
}

let serverReply: Record<string, unknown>
beforeEach(() => {
  localStorage.clear()
  serverReply = { level: 0 }
  vi.stubGlobal("fetch", vi.fn().mockImplementation((url: string) => {
    if (url.includes("/billing/capabilities")) return ok({ tier: "community", features: {}, buckets: {} })
    if (url.includes("/settings/egress")) return ok({ egress: [] })
    if (url.includes("/settings/private-mode")) return ok(serverReply)
    return ok({})
  }))
})

describe("Private Mode under an operator floor", () => {
  it("names the floor on load when it holds the level above the user's own", async () => {
    serverReply = { level: 2, operator_floor: 2 }
    render(<PrivacyCategory {...props} />, { wrapper })
    const note = await screen.findByTestId("private-mode-floor")
    expect(note).toHaveTextContent("at least Level 2")
    expect(note).toHaveTextContent("stays at Level 2")
  })

  it("shows no floor note when none applies", async () => {
    render(<PrivacyCategory {...props} />, { wrapper })
    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalled())
    expect(screen.queryByTestId("private-mode-floor")).toBeNull()
  })

  it("turning it off under a floor shows the enforced level, not 0", async () => {
    const user = userEvent.setup()
    render(<PrivacyCategory {...props} />, { wrapper })
    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalled())

    serverReply = { level: 2, operator_floor: 2 }
    await user.click(screen.getByRole("button", { name: new RegExp(PRIVATE_MODE_LEVELS[0].label) }))
    // The user chose L0; the page reports the L2 the server enforces and why.
    const note = await screen.findByTestId("private-mode-floor")
    expect(note).toHaveTextContent("stays at Level 2")
  })
})

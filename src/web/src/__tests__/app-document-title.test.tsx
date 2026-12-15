// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

/**
 * The tab title App sets on mount is the title index.html resolves to for
 * that tier, before settings return. A stored tier wins over the build env
 * so a return visit does not paint the community name and then flip.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { fireEvent, render, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import {
  FEATURE_TIER_ENV,
  LAST_KNOWN_FEATURE_TIER_KEY,
  SUPPORTED_FEATURE_TIERS,
  TIER_ICON_MAP_PLACEHOLDER,
  TIER_STORAGE_KEY_PLACEHOLDER,
  TIER_TITLE_MAP_PLACEHOLDER,
  documentTitleForTier,
  tierDocumentTitlePlugin,
  tierIconHref,
} from "@/lib/tier-document-title"

const mockFetchSetupStatus = vi.fn()
const mockFetchSettings = vi.fn()
const mockSetTierOverride = vi.fn()

vi.mock("@/lib/api", () => ({
  fetchSetupStatus: (...args: unknown[]) => mockFetchSetupStatus(...args),
  fetchSettings: (...args: unknown[]) => mockFetchSettings(...args),
  setTierOverride: (...args: unknown[]) => mockSetTierOverride(...args),
}))

vi.mock("@/components/setup/setup-wizard", () => ({
  SetupWizard: () => <div data-testid="setup-wizard" />,
}))

vi.mock("@/components/layout/app-layout", () => ({
  AppLayout: ({ onCycleTier }: { onCycleTier?: () => void }) => (
    <div data-testid="app-layout">
      <button type="button" onClick={() => onCycleTier?.()}>cycle-tier</button>
    </div>
  ),
}))

type Passthrough = { children?: React.ReactNode }

vi.mock("@/components/layout/app-error-boundary", () => ({ AppErrorBoundary: ({ children }: Passthrough) => <>{children}</> }))
vi.mock("@/components/ui/pane-error-boundary", () => ({ PaneErrorBoundary: ({ children }: Passthrough) => <>{children}</> }))
vi.mock("@/components/chat/chat-panel", () => ({ ChatPanel: () => null }))
vi.mock("@/components/quick-capture/quick-capture-fab", () => ({ QuickCaptureFab: () => null }))
vi.mock("@/contexts/kb-injection-context", () => ({ KBInjectionProvider: ({ children }: Passthrough) => <>{children}</> }))
vi.mock("@/contexts/conversations-context", () => ({
  ConversationsProvider: ({ children }: Passthrough) => <>{children}</>,
  useConversationsContext: () => ({ conversations: [] }),
}))
vi.mock("@/contexts/auth-context", () => ({ AuthProvider: ({ children }: Passthrough) => <>{children}</> }))
vi.mock("@/components/ui/tooltip", () => ({ TooltipProvider: ({ children }: Passthrough) => <>{children}</> }))
vi.mock("@/components/auth/protected-route", () => ({ ProtectedRoute: ({ children }: Passthrough) => <>{children}</> }))
vi.mock("@/hooks/use-theme", () => ({ useTheme: () => {} }))
vi.mock("@/components/ui/liquid-glass-defs", () => ({ LiquidGlassDefs: () => null }))
vi.mock("@/components/ui/opening-sequence", () => ({ OpeningSequence: () => null }))

import indexHtml from "../../index.html?raw"
import App from "@/App"

function paintedHtml(tier: string | null | undefined): string {
  return tierDocumentTitlePlugin(tier).transformIndexHtml(indexHtml)
}

function firstPaintTitle(tier: string): string {
  const title = paintedHtml(tier).match(/<title>([^<]*)<\/title>/)?.[1]
  if (!title) throw new Error("index.html has no <title> after the tier plugin")
  return title
}

/** Synchronous head script, after the plugin has filled its tier map. */
function bootScript(html: string): string {
  const source = html.match(/<script>([\s\S]*?)<\/script>/)?.[1]
  if (!source) throw new Error("index.html is missing the synchronous tier script")
  if (source.includes(TIER_STORAGE_KEY_PLACEHOLDER) || source.includes(TIER_TITLE_MAP_PLACEHOLDER)) {
    throw new Error("tier plugin left a head-script placeholder in place")
  }
  return source
}

function hangSettings(): (value: unknown) => void {
  let resolveSettings: (value: unknown) => void = () => {}
  mockFetchSettings.mockImplementation(
    () => new Promise((resolve) => { resolveSettings = resolve }),
  )
  mockFetchSetupStatus.mockImplementation(() => new Promise(() => {}))
  return (value) => resolveSettings(value)
}

function renderApp() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <App />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  document.title = ""
})

afterEach(() => {
  vi.unstubAllEnvs()
  Reflect.deleteProperty(document, "title")
})

describe("document title matches the index.html first paint", () => {
  it.each(SUPPORTED_FEATURE_TIERS)("tier %s", async (tier) => {
    vi.stubEnv(FEATURE_TIER_ENV, tier)
    const painted = firstPaintTitle(tier)
    expect(painted).toBe(documentTitleForTier(tier))

    const resolveSettings = hangSettings()

    const assigned: string[] = []
    const desc = Object.getOwnPropertyDescriptor(Document.prototype, "title")
    if (!desc?.get || !desc.set) throw new Error("document.title is not configurable here")
    Object.defineProperty(document, "title", {
      configurable: true,
      get: () => desc.get!.call(document),
      set: (value: string) => {
        assigned.push(value)
        desc.set!.call(document, value)
      },
    })

    renderApp()

    // Set from the build-time tier, before settings resolve. Same string the
    // static document already showed.
    expect(document.title).toBe(painted)
    expect(assigned).toEqual([painted])

    resolveSettings({ multi_user: false, feature_tier: tier })
    await waitFor(() => expect(mockFetchSettings).toHaveBeenCalled())
    await waitFor(() => expect(document.title).toBe(painted))
    expect(assigned.every((value) => value === painted)).toBe(true)
    expect(localStorage.getItem(LAST_KNOWN_FEATURE_TIER_KEY)).toBe(tier)
  })
})

describe("stored tier wins before settings resolve", () => {
  it("a stored tier of pro gives Cerid Pro at mount, before settings resolve", () => {
    vi.stubEnv(FEATURE_TIER_ENV, "community")
    localStorage.setItem(LAST_KNOWN_FEATURE_TIER_KEY, "pro")
    hangSettings()

    renderApp()

    expect(document.title).toBe("Cerid Pro")
    expect(document.title).toBe(documentTitleForTier("pro"))
    expect(mockFetchSettings).toHaveBeenCalled()
    expect(localStorage.getItem(LAST_KNOWN_FEATURE_TIER_KEY)).toBe("pro")
  })

  it("settings returning enterprise updates the title and the stored key", async () => {
    vi.stubEnv(FEATURE_TIER_ENV, "community")
    localStorage.setItem(LAST_KNOWN_FEATURE_TIER_KEY, "pro")
    const resolveSettings = hangSettings()

    renderApp()
    expect(document.title).toBe("Cerid Pro")

    resolveSettings({ multi_user: false, feature_tier: "enterprise" })
    await waitFor(() => expect(document.title).toBe("Cerid Vault"))
    expect(localStorage.getItem(LAST_KNOWN_FEATURE_TIER_KEY)).toBe("enterprise")
  })

  it("with nothing stored and no env, the result is Cerid AI", () => {
    vi.stubEnv(FEATURE_TIER_ENV, "")
    hangSettings()

    renderApp()

    expect(localStorage.getItem(LAST_KNOWN_FEATURE_TIER_KEY)).toBeNull()
    expect(document.title).toBe("Cerid AI")
    expect(document.title).toBe(documentTitleForTier("community"))
  })

  it("an override stores the tier it learns", async () => {
    vi.stubEnv(FEATURE_TIER_ENV, "")
    mockFetchSetupStatus.mockResolvedValue({ setup_required: false })
    mockFetchSettings.mockResolvedValue({ multi_user: false, feature_tier: "community" })
    mockSetTierOverride.mockResolvedValue({ status: "ok", tier: "pro", feature_flags: {} })

    const view = renderApp()
    await waitFor(() => expect(view.getByTestId("app-layout")).toBeInTheDocument())
    await waitFor(() => expect(localStorage.getItem(LAST_KNOWN_FEATURE_TIER_KEY)).toBe("community"))
    expect(document.title).toBe("Cerid AI")

    fireEvent.click(view.getByRole("button", { name: "cycle-tier" }))
    await waitFor(() => expect(document.title).toBe("Cerid Pro"))
    expect(localStorage.getItem(LAST_KNOWN_FEATURE_TIER_KEY)).toBe("pro")
    expect(mockSetTierOverride).toHaveBeenCalledWith("pro")
  })
})

describe("head script paints the stored tier before React", () => {
  it("sets document.title and the icon from the module's map", () => {
    const html = paintedHtml("community")
    expect(html).not.toContain(TIER_TITLE_MAP_PLACEHOLDER)
    expect(html).not.toContain(TIER_ICON_MAP_PLACEHOLDER)
    expect(html).toContain(LAST_KNOWN_FEATURE_TIER_KEY)
    const run = new Function(bootScript(html)) as () => void

    const previousIcons = [...document.querySelectorAll('link[rel="icon"]')]
    previousIcons.forEach((node) => node.remove())
    const link = document.createElement("link")
    link.rel = "icon"
    link.href = "/favicon.ico"
    document.head.appendChild(link)
    try {
      for (const tier of SUPPORTED_FEATURE_TIERS) {
        localStorage.setItem(LAST_KNOWN_FEATURE_TIER_KEY, tier)
        document.title = "unset"
        run()
        expect(document.title).toBe(documentTitleForTier(tier))
        expect(link.getAttribute("href")).toContain(tierIconHref(tier).slice(1))
      }
      localStorage.clear()
      document.title = "Cerid AI"
      run()
      expect(document.title).toBe("Cerid AI")
    } finally {
      link.remove()
      previousIcons.forEach((node) => document.head.appendChild(node))
    }
  })
})

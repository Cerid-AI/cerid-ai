// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

/**
 * Home Recent list shows the conversation title (the first user message, as
 * stored on c.title), the same string the sidebar history row renders.
 */

import { describe, it, expect, vi, beforeEach } from "vitest"
import { render, within } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import type { Conversation } from "@/lib/types"

if (typeof window.matchMedia !== "function") {
  Object.defineProperty(window, "matchMedia", {
    writable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }),
  })
}

const convState = vi.hoisted(() => ({
  conversations: [] as Conversation[],
}))

vi.mock("@/contexts/conversations-context", () => ({
  useConversationsContext: () => ({
    active: null,
    activeId: null,
    conversations: convState.conversations,
    visibleConversations: convState.conversations,
    showArchived: false,
    toggleShowArchived: vi.fn(),
    archivedCount: 0,
    setActiveId: vi.fn(),
    create: vi.fn(),
    addMessage: vi.fn(),
    updateLastMessage: vi.fn(),
    updateLastMessageModel: vi.fn(),
    updateModel: vi.fn(),
    replaceMessages: vi.fn(),
    clearMessages: vi.fn(),
    remove: vi.fn(),
    rename: vi.fn(),
    archive: vi.fn(),
    unarchive: vi.fn(),
  }),
}))

vi.mock("@/hooks/use-settings", () => ({
  useSettings: () => ({
    feedbackLoop: false, toggleFeedbackLoop: vi.fn(),
    showDashboard: false, toggleDashboard: vi.fn(),
    ragMode: "smart", setRagMode: vi.fn(),
    routingMode: "auto", setRoutingMode: vi.fn(), cycleRoutingMode: vi.fn(),
    autoInject: false, toggleAutoInject: vi.fn(),
    autoInjectThreshold: 0.8, setAutoInjectThreshold: vi.fn(),
    costSensitivity: "medium",
    hallucinationEnabled: false, toggleHallucinationEnabled: vi.fn(),
    memoryExtraction: false, toggleMemoryExtraction: vi.fn(),
    inlineMarkups: false, toggleInlineMarkups: vi.fn(),
    expertVerification: false, toggleExpertVerification: vi.fn(),
    privateModeEnabled: false, privateModeLevel: "none",
    togglePrivateMode: vi.fn(), changePrivateModeLevel: vi.fn(),
  }),
}))

vi.mock("@/hooks/use-chat", () => ({
  useChat: () => ({ send: vi.fn(), stop: vi.fn(), isStreaming: false }),
}))

vi.mock("@/hooks/use-chat-send", () => ({
  useChatSend: () => ({
    autoRouteNotice: null,
    lastAutoInjectCount: 0,
    resetAutoInjectCount: vi.fn(),
    handleSend: vi.fn(),
  }),
}))

vi.mock("@/hooks/use-kb-context", () => ({
  useKBContext: () => ({
    results: [],
    activeDomains: new Set(),
    injectedContext: [],
    clearInjected: vi.fn(),
    setSelectedArtifactId: vi.fn(),
  }),
}))

vi.mock("@/hooks/use-orchestrated-query", () => ({
  useOrchestratedQuery: () => ({
    results: [],
    activeDomains: new Set(),
    degradedReason: null,
    sourceBreakdown: null,
  }),
}))

vi.mock("@/hooks/use-context-sources", () => ({
  useContextSources: () => ({ sources: [], toggleSource: vi.fn() }),
}))

vi.mock("@/hooks/use-model-router", () => ({
  useModelRouter: () => ({ recommendation: null, dismiss: vi.fn(), resetDismiss: vi.fn() }),
}))

vi.mock("@/hooks/use-model-switch", () => ({
  useModelSwitch: () => ({
    pendingSwitch: null,
    isSummarizing: false,
    initSwitch: vi.fn(),
    executeSwitch: vi.fn(),
    cancelSwitch: vi.fn(),
  }),
}))

vi.mock("@/hooks/use-smart-suggestions", () => ({
  useSmartSuggestions: () => ({ suggestions: [], clear: vi.fn() }),
}))

vi.mock("@/hooks/use-verification-orchestrator", () => ({
  useVerificationOrchestrator: () => ({
    halReport: null,
    halLoading: false,
    verification: { phase: "idle" },
    verificationStatusForMsg: () => null,
    verificationRecBanner: null,
    setVerificationRecBanner: vi.fn(),
    handleVerifyMessage: vi.fn(),
    selectedVerificationMsgId: null,
    setSelectedVerificationMsgId: vi.fn(),
    allVerificationReports: {},
    claimUpdates: {},
    expertVerifiedClaims: new Set(),
    handleClaimUpdate: vi.fn(),
  }),
}))

vi.mock("@/lib/api", () => ({
  fetchSetupStatus: vi.fn().mockResolvedValue({
    configured: true,
    configured_providers: ["openai"],
    setup_complete: true,
  }),
  fetchHealthStatus: vi.fn().mockResolvedValue({
    can_verify: true,
    degradation_tier: "full",
    pipeline_providers: {},
  }),
  enableOllama: vi.fn(),
  fetchOllamaStatus: vi.fn().mockResolvedValue({ reachable: false, models: [] }),
  fetchOllamaRecommendations: vi.fn().mockResolvedValue({ recommended: "llama3.2:3b", hardware: { ram_gb: 16 }, models: [] }),
  pullOllamaModel: vi.fn().mockResolvedValue({ ok: true, body: null }),
  retestServices: vi.fn(),
  uploadFile: vi.fn(),
  previewForget: vi.fn(),
  MCP_BASE: "http://localhost:8888",
  mcpHeaders: () => ({}),
}))

vi.mock("@/lib/api/settings", () => ({
  fetchSetupStatus: vi.fn().mockResolvedValue({
    configured: true,
    configured_providers: ["openai"],
    setup_complete: true,
  }),
}))

vi.mock("@/components/chat/chat-toolbar", () => ({
  ChatToolbar: () => <div data-testid="chat-toolbar" />,
}))
vi.mock("@/components/chat/chat-messages", () => ({
  ChatMessages: () => <div data-testid="chat-messages" />,
}))
vi.mock("@/components/chat/chat-input", () => ({
  ChatInput: () => <input aria-label="Chat input" data-testid="chat-input" />,
}))
vi.mock("@/components/chat/credit-banner", () => ({
  CreditBanner: () => null,
}))
vi.mock("@/components/chat/degradation-banner", () => ({
  DegradationBanner: () => null,
}))
vi.mock("@/components/chat/chat-dashboard", () => ({
  ChatDashboard: () => null,
}))
vi.mock("@/components/chat/model-switch-dialog", () => ({
  ModelSwitchDialog: () => null,
}))
vi.mock("@/components/kb/kb-context-panel", () => ({
  KBContextPanel: () => null,
}))
vi.mock("@/components/kb/knowledge-console", () => ({
  KnowledgeConsole: () => null,
}))
vi.mock("@/components/audit/hallucination-panel", () => ({
  HallucinationPanel: () => null,
}))
vi.mock("@/components/audit/verification-status-bar", () => ({
  VerificationStatusBar: () => null,
}))
vi.mock("@/components/kb/upload-dialog", () => ({
  UploadDialog: () => null,
}))
vi.mock("@/components/layout/split-pane", () => ({
  SplitPane: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}))
vi.mock("react-resizable-panels", () => ({
  Group: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  Panel: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  Separator: () => <hr />,
  PanelSeparator: () => <hr />,
}))

import { ChatPanel } from "@/components/chat/chat-panel"
import { ConversationList } from "@/components/chat/conversation-list"

function makeWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  return ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  )
}

const now = Date.now()

function conversation(partial: Pick<Conversation, "id" | "title" | "messages">): Conversation {
  return {
    model: "openrouter/openai/gpt-4o",
    createdAt: now - 1000,
    updatedAt: now,
    ...partial,
  }
}

/** Title node in the home Recent block (not the sidebar). */
function recentTitle(container: HTMLElement): string {
  const recent = within(container).getByText("Recent").parentElement
  if (!recent) throw new Error("Recent block missing")
  const title = recent.querySelector("p.truncate")
  if (!title) throw new Error("Recent title missing")
  return title.textContent ?? ""
}

/** Title node the sidebar history row renders for the same conversation. */
function sidebarTitle(container: HTMLElement): string {
  const title = container.querySelector(".scroll-title-inner")
  if (!title) throw new Error("sidebar title missing")
  return title.textContent ?? ""
}

const listProps = {
  activeId: null as string | null,
  onSelect: vi.fn(),
  onForget: vi.fn(),
  onArchive: vi.fn(),
  onUnarchive: vi.fn(),
  showArchived: false,
  archivedCount: 0,
  onToggleShowArchived: vi.fn(),
  onBulkArchive: vi.fn(),
}

beforeEach(() => {
  convState.conversations = []
  localStorage.clear()
})

describe("ChatPanel Recent list", () => {
  it("shows the conversation title, not the last message, matching the sidebar", () => {
    const firstUser = "Draft the Q3 hiring plan"
    const lastMessage = "Open these five roles in October and revisit bands in January"
    const convo = conversation({
      id: "c-title",
      // use-conversations names the chat from the first user message.
      title: firstUser,
      messages: [
        { id: "m1", role: "user", content: firstUser, timestamp: now - 50 },
        { id: "m2", role: "assistant", content: lastMessage, timestamp: now },
      ],
    })
    convState.conversations = [convo]

    const home = render(<ChatPanel />, { wrapper: makeWrapper() })
    const recent = within(home.container).getByText("Recent").parentElement!
    expect(within(recent).getByText(firstUser)).toBeInTheDocument()
    expect(within(recent).queryByText(lastMessage)).not.toBeInTheDocument()
    expect(within(recent).getByText("2 messages")).toBeInTheDocument()
    const shown = recentTitle(home.container)

    home.unmount()

    const side = render(
      <ConversationList conversations={[convo]} {...listProps} />,
    )
    expect(sidebarTitle(side.container)).toBe(shown)
    expect(sidebarTitle(side.container)).toBe(firstUser)
  })

  it("uses the sidebar's untitled label instead of an empty-conversation preview", () => {
    const convo = conversation({
      id: "c-empty",
      title: "New conversation",
      messages: [],
    })
    convState.conversations = [convo]

    const home = render(<ChatPanel />, { wrapper: makeWrapper() })
    const recent = within(home.container).getByText("Recent").parentElement!
    expect(within(recent).getByText("New conversation")).toBeInTheDocument()
    expect(within(recent).queryByText("Empty conversation")).not.toBeInTheDocument()
    expect(within(recent).getByText("0 messages")).toBeInTheDocument()
    const shown = recentTitle(home.container)

    home.unmount()

    const side = render(
      <ConversationList conversations={[convo]} {...listProps} />,
    )
    expect(sidebarTitle(side.container)).toBe(shown)
  })
})

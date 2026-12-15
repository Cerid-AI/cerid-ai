// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

// Probe: promoteDraft runs persist inside a setConversations updater. Under
// React StrictMode updaters run twice. This pins what actually reaches the server.

import { describe, it, expect, vi, beforeEach } from "vitest"
import { StrictMode, createElement, type ReactNode } from "react"

vi.mock("@/lib/api", () => ({
  syncConversation: vi.fn().mockResolvedValue(undefined),
  deleteConversationSync: vi.fn().mockResolvedValue(undefined),
  forgetSubjects: vi.fn().mockResolvedValue({ forget_id: "fg_1", state: "trashed", receipt: null }),
  restoreForget: vi.fn().mockResolvedValue({ restored: 1 }),
  ForgetHttpError: class ForgetHttpError extends Error { status = 0 },
  fetchSyncedConversations: vi.fn().mockResolvedValue([]),
  fetchForgottenConversations: vi.fn().mockResolvedValue({ items: [], cursor: null }),
  storeVerificationReports: vi.fn().mockResolvedValue([]),
  ConversationGoneError: class ConversationGoneError extends Error { id = "" },
}))

import { renderHook, act } from "@testing-library/react"
import { useConversations } from "@/hooks/use-conversations"
import * as api from "@/lib/api"

const wrapper = ({ children }: { children: ReactNode }) => createElement(StrictMode, null, children)

describe("useConversations draft promotion under StrictMode", () => {
  beforeEach(() => {
    localStorage.clear()
    vi.clearAllMocks()
  })

  it("persists the first message once and never an empty conversation", async () => {
    const { result } = renderHook(() => useConversations(), { wrapper })
    await vi.waitFor(() => expect(api.fetchSyncedConversations).toHaveBeenCalled())
    vi.mocked(api.syncConversation).mockClear()

    let id = ""
    act(() => { id = result.current.create("openrouter/openai/gpt-4o-mini") })
    expect(api.syncConversation).not.toHaveBeenCalled()
    act(() => {
      result.current.addMessage(id, { id: "u1", role: "user", content: "hi", timestamp: 1 })
    })

    expect(result.current.conversations).toHaveLength(1)
    expect(result.current.conversations[0].messages).toHaveLength(1)
    for (const call of vi.mocked(api.syncConversation).mock.calls) {
      expect(call[0].messages).toHaveLength(1)
    }
    expect(api.syncConversation).toHaveBeenCalledTimes(1)
  })
})

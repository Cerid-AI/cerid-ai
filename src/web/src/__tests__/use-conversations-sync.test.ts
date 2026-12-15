// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { describe, it, expect, vi, beforeEach } from "vitest"

vi.mock("@/lib/api", () => ({
  syncConversation: vi.fn().mockResolvedValue(undefined),
  deleteConversationSync: vi.fn().mockResolvedValue(undefined),
  forgetSubjects: vi.fn().mockResolvedValue({ forget_id: "fg_1", state: "trashed", receipt: null }),
  restoreForget: vi.fn().mockResolvedValue({ restored: 1 }),
  ForgetHttpError: class ForgetHttpError extends Error { status = 0 },
  fetchSyncedConversations: vi.fn().mockResolvedValue([]),
  fetchForgottenConversations: vi.fn().mockResolvedValue({ items: [], cursor: null }),
  ConversationGoneError: class ConversationGoneError extends Error { id = "" },
}))

import { renderHook, act } from "@testing-library/react"
import { useConversations } from "@/hooks/use-conversations"
import * as api from "@/lib/api"

describe("useConversations cloud sync", () => {
  beforeEach(() => {
    localStorage.clear()
    vi.clearAllMocks()
  })

  it("does not sync an empty draft, and syncs the first message", async () => {
    const { result } = renderHook(() => useConversations())
    await vi.waitFor(() => {
      expect(api.fetchSyncedConversations).toHaveBeenCalledTimes(1)
    })
    let id = ""
    act(() => { id = result.current.create("openrouter/openai/gpt-4o-mini") })
    expect(api.syncConversation).not.toHaveBeenCalled()
    act(() => {
      result.current.addMessage(id, { id: "m1", role: "user", content: "hello", timestamp: 1 })
    })
    await vi.waitFor(() => {
      expect(api.syncConversation).toHaveBeenCalledTimes(1)
    })
    expect(api.syncConversation).toHaveBeenCalledWith(
      expect.objectContaining({
        id,
        messages: [expect.objectContaining({ content: "hello" })],
      }),
    )
  })

  it("moves a removed conversation to the Trash through the forget engine", async () => {
    const { result } = renderHook(() => useConversations())
    let id = ""
    act(() => { id = result.current.create("openrouter/openai/gpt-4o-mini") })
    act(() => {
      result.current.addMessage(id, { id: "m1", role: "user", content: "hello", timestamp: 1 })
    })
    vi.mocked(api.syncConversation).mockClear()
    act(() => { result.current.remove(id) })
    await vi.waitFor(() => {
      expect(api.forgetSubjects).toHaveBeenCalledWith([{ kind: "conversation", id: id! }], "trash")
    })
  })

  it("fetches server conversations on mount", async () => {
    renderHook(() => useConversations())
    await vi.waitFor(() => {
      expect(api.fetchSyncedConversations).toHaveBeenCalledTimes(1)
    })
  })

  it("merges server conversations not in localStorage", async () => {
    const serverConvo = {
      id: "server-only", title: "From server", messages: [],
      model: "openrouter/openai/gpt-4o-mini",
      createdAt: 1710000000000, updatedAt: 1710000000000,
    }
    vi.mocked(api.fetchSyncedConversations).mockResolvedValueOnce([serverConvo])
    const { result } = renderHook(() => useConversations())
    await vi.waitFor(() => {
      expect(result.current.conversations.some(c => c.id === "server-only")).toBe(true)
    })
  })

  // ── Audit F-7: per-conversation version-vector reconciliation ───────────
  it("replaces local record when server.updatedAt is newer", async () => {
    // Seed localStorage with an older copy of convo "shared".
    localStorage.setItem("cerid-conversations", JSON.stringify([
      {
        id: "shared", title: "Old title", messages: [],
        model: "openrouter/openai/gpt-4o-mini",
        createdAt: 1_000, updatedAt: 1_000, archived: false,
      },
    ]))

    const newer = {
      id: "shared", title: "New title from other machine", messages: [],
      model: "openrouter/openai/gpt-4o-mini",
      createdAt: 1_000, updatedAt: 9_000, archived: false,
    }
    vi.mocked(api.fetchSyncedConversations).mockResolvedValueOnce([newer])

    const { result } = renderHook(() => useConversations())

    await vi.waitFor(() => {
      const c = result.current.conversations.find((x) => x.id === "shared")
      expect(c?.title).toBe("New title from other machine")
      expect(c?.updatedAt).toBe(9_000)
    })
    // Server was fresher — do NOT push the stale local copy back.
    expect(api.syncConversation).not.toHaveBeenCalled()
  })

  it("pushes local record when localUpdatedAt is newer than server", async () => {
    // Local convo edited more recently than the server copy — the previous
    // syncConversation() must have failed, so this hydrate should re-push.
    localStorage.setItem("cerid-conversations", JSON.stringify([
      {
        id: "shared", title: "Local edit", messages: [],
        model: "openrouter/openai/gpt-4o-mini",
        createdAt: 1_000, updatedAt: 9_000, archived: false,
      },
    ]))

    const stale = {
      id: "shared", title: "Stale server copy", messages: [],
      model: "openrouter/openai/gpt-4o-mini",
      createdAt: 1_000, updatedAt: 1_000, archived: false,
    }
    vi.mocked(api.fetchSyncedConversations).mockResolvedValueOnce([stale])

    const { result } = renderHook(() => useConversations())

    await vi.waitFor(() => {
      expect(api.syncConversation).toHaveBeenCalledWith(
        expect.objectContaining({ id: "shared", updatedAt: 9_000, title: "Local edit" }),
      )
    })
    // Local record preserved — server's stale version must not clobber it.
    const c = result.current.conversations.find((x) => x.id === "shared")
    expect(c?.title).toBe("Local edit")
    expect(c?.updatedAt).toBe(9_000)
  })

  // WB-46: the mount merge re-pushes on every reload; without a persistent
  // indicator a repeatedly-failing push looks identical to a healthy one.
  it("surfaces syncFailing when the mount-merge re-push fails", async () => {
    localStorage.setItem("cerid-conversations", JSON.stringify([
      {
        id: "shared", title: "Local edit", messages: [],
        model: "openrouter/openai/gpt-4o-mini",
        createdAt: 1_000, updatedAt: 9_000, archived: false,
      },
    ]))
    const stale = {
      id: "shared", title: "Stale server copy", messages: [],
      model: "openrouter/openai/gpt-4o-mini",
      createdAt: 1_000, updatedAt: 1_000, archived: false,
    }
    vi.mocked(api.fetchSyncedConversations).mockResolvedValueOnce([stale])
    vi.mocked(api.syncConversation).mockRejectedValueOnce(new Error("500"))

    const { result } = renderHook(() => useConversations())

    await vi.waitFor(() => {
      expect(result.current.syncFailing).toBe(true)
    })
  })

  it("clears syncFailing once a subsequent sync succeeds", async () => {
    const { result } = renderHook(() => useConversations())
    // Let the empty-store mount merge finish first so its own push logic (which
    // would otherwise race the create() below on the same new id) has nothing
    // to push.
    await vi.waitFor(() => {
      expect(api.fetchSyncedConversations).toHaveBeenCalledTimes(1)
    })

    vi.mocked(api.syncConversation).mockRejectedValueOnce(new Error("500"))
    let failedId = ""
    act(() => { failedId = result.current.create("openrouter/openai/gpt-4o-mini") })
    act(() => {
      result.current.addMessage(failedId, { id: "m1", role: "user", content: "hello", timestamp: 1 })
    })
    await vi.waitFor(() => {
      expect(result.current.syncFailing).toBe(true)
    })

    vi.mocked(api.syncConversation).mockResolvedValueOnce(undefined)
    let okId = ""
    act(() => { okId = result.current.create("openrouter/openai/gpt-4o-mini") })
    act(() => {
      result.current.addMessage(okId, { id: "m2", role: "user", content: "again", timestamp: 2 })
    })
    await vi.waitFor(() => {
      expect(result.current.syncFailing).toBe(false)
    })
  })
})

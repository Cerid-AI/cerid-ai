// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

// A new conversation is an in-memory draft until its first message. create()
// must not touch localStorage or the server. The first message promotes it
// in one local write and one upsert that already contain that message.
// Switching away, opening another new chat, or unmounting drops an unused draft.

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest"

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

const MODEL = "openrouter/openai/gpt-4o-mini"
const OTHER_MODEL = "openrouter/anthropic/claude-sonnet-4.5"
const STORAGE_KEY = "cerid-conversations"

function storedConversations(): { id: string; messages: { content: string }[]; model: string }[] {
  const raw = localStorage.getItem(STORAGE_KEY)
  return raw ? JSON.parse(raw) : []
}

let setItemSpy: ReturnType<typeof vi.spyOn>

function setItemCalls(): number {
  return setItemSpy.mock.calls.length
}

async function settleHydration() {
  await vi.waitFor(() => {
    expect(api.fetchSyncedConversations).toHaveBeenCalled()
  })
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

describe("useConversations drafts", () => {
  beforeEach(() => {
    localStorage.clear()
    vi.clearAllMocks()
    setItemSpy = vi.spyOn(Storage.prototype, "setItem")
  })

  afterEach(() => {
    setItemSpy.mockRestore()
    vi.useRealTimers()
  })

  it("create() alone writes nothing locally and upserts nothing", async () => {
    const { result, unmount } = renderHook(() => useConversations())
    await settleHydration()
    const baseline = setItemCalls()

    let id = ""
    act(() => { id = result.current.create(MODEL) })

    expect(id).not.toBe("")
    expect(result.current.activeId).toBe(id)
    expect(result.current.active?.model).toBe(MODEL)
    expect(result.current.active?.messages).toEqual([])
    expect(setItemCalls()).toBe(baseline)
    expect(storedConversations()).toEqual([])
    expect(api.syncConversation).not.toHaveBeenCalled()
    expect(api.deleteConversationSync).not.toHaveBeenCalled()

    unmount()
    expect(setItemCalls()).toBe(baseline)
    expect(api.syncConversation).not.toHaveBeenCalled()
    expect(storedConversations()).toEqual([])
  })

  it("promotes a draft on its first message with one local write and one upsert", async () => {
    const { result } = renderHook(() => useConversations())
    await settleHydration()
    vi.useFakeTimers()
    const baseline = setItemCalls()

    let id = ""
    act(() => {
      id = result.current.create(MODEL)
      result.current.addMessage(id, { id: "m1", role: "user", content: "hello draft", timestamp: 1 })
    })

    expect(api.syncConversation).toHaveBeenCalledTimes(1)
    expect(api.syncConversation).toHaveBeenCalledWith(
      expect.objectContaining({
        id,
        model: MODEL,
        messages: [expect.objectContaining({ id: "m1", content: "hello draft" })],
      }),
    )
    expect(setItemCalls()).toBe(baseline + 1)
    const stored = storedConversations()
    expect(stored).toHaveLength(1)
    expect(stored[0].id).toBe(id)
    expect(stored[0].messages.map((m) => m.content)).toEqual(["hello draft"])
    expect(result.current.conversations.map((c) => c.id)).toEqual([id])
    expect(result.current.active?.messages).toHaveLength(1)

    act(() => { vi.advanceTimersByTime(5000) })
    expect(api.syncConversation).toHaveBeenCalledTimes(1)
    expect(setItemCalls()).toBe(baseline + 1)
  })

  it("keeps repeated create() calls out of the conversation list", async () => {
    const { result } = renderHook(() => useConversations())
    await settleHydration()

    let first = ""
    let second = ""
    let third = ""
    act(() => {
      first = result.current.create(MODEL)
      second = result.current.create(MODEL)
      third = result.current.create(MODEL)
    })

    expect(result.current.activeId).toBe(third)
    expect(result.current.active?.messages).toEqual([])
    expect(result.current.conversations).toEqual([])
    expect(result.current.visibleConversations).toEqual([])
    expect(result.current.conversations.some((c) => c.messages.length === 0)).toBe(false)
    expect(result.current.visibleConversations.some((c) => c.messages.length === 0)).toBe(false)
    expect([first, second].every((id) => !result.current.conversations.some((c) => c.id === id))).toBe(true)
    expect(api.syncConversation).not.toHaveBeenCalled()
    expect(storedConversations()).toEqual([])
  })

  it("discards an unused draft when the selection moves away", async () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify([{
      id: "existing",
      title: "Existing",
      messages: [{ id: "m0", role: "user", content: "already here", timestamp: 1 }],
      model: MODEL,
      createdAt: 1,
      updatedAt: 1,
    }]))
    const { result } = renderHook(() => useConversations())
    await settleHydration()
    const baseline = setItemCalls()
    const syncs = vi.mocked(api.syncConversation).mock.calls.length

    let id = ""
    act(() => { id = result.current.create(MODEL) })
    expect(result.current.activeId).toBe(id)

    act(() => { result.current.setActiveId("existing") })

    expect(result.current.activeId).toBe("existing")
    expect(result.current.active?.id).toBe("existing")
    expect(result.current.conversations.some((c) => c.id === id)).toBe(false)
    expect(result.current.visibleConversations.some((c) => c.id === id)).toBe(false)
    expect(result.current.conversations.map((c) => c.id)).toEqual(["existing"])
    expect(setItemCalls()).toBe(baseline)
    expect(vi.mocked(api.syncConversation).mock.calls.length).toBe(syncs)
    expect(storedConversations().some((c) => c.id === id)).toBe(false)
  })

  it("updates the model of a draft in memory only", async () => {
    const { result } = renderHook(() => useConversations())
    await settleHydration()
    const baseline = setItemCalls()

    let id = ""
    act(() => { id = result.current.create(MODEL) })
    act(() => { result.current.updateModel(id, OTHER_MODEL) })

    expect(result.current.active?.model).toBe(OTHER_MODEL)
    expect(result.current.conversations).toEqual([])
    expect(setItemCalls()).toBe(baseline)
    expect(api.syncConversation).not.toHaveBeenCalled()

    act(() => {
      result.current.addMessage(id, { id: "m1", role: "user", content: "with the new model", timestamp: 1 })
    })
    expect(api.syncConversation).toHaveBeenCalledTimes(1)
    expect(api.syncConversation).toHaveBeenCalledWith(
      expect.objectContaining({
        id,
        model: OTHER_MODEL,
        messages: [expect.objectContaining({ content: "with the new model" })],
      }),
    )
  })

  it("keeps a private first message off the server and out of storage", async () => {
    localStorage.setItem("cerid-private-mode", "true")
    const { result } = renderHook(() => useConversations())
    await settleHydration()

    let id = ""
    act(() => { id = result.current.create(MODEL) })
    act(() => {
      result.current.addMessage(id, {
        id: "m1", role: "user", content: "velvet-otter-draft", timestamp: 1,
      })
    })

    expect(result.current.active?.private).toBe(true)
    expect(result.current.active?.messages[0].content).toBe("velvet-otter-draft")
    expect(api.syncConversation).not.toHaveBeenCalled()
    expect(JSON.stringify(storedConversations())).not.toContain("velvet-otter-draft")
  })

  it("keeps both messages when the user and streaming assistant messages land in one tick", async () => {
    const { result, unmount } = renderHook(() => useConversations())
    await settleHydration()

    let id = ""
    act(() => {
      id = result.current.create(MODEL)
      result.current.addMessage(id, { id: "u1", role: "user", content: "first", timestamp: 1 })
      result.current.addMessage(id, { id: "a1", role: "assistant", content: "", timestamp: 2 })
      result.current.updateLastMessage(id, "streamed answer")
      result.current.updateModel(id, OTHER_MODEL)
    })

    expect(result.current.conversations).toHaveLength(1)
    expect(result.current.conversations[0].messages.map((m) => m.content)).toEqual(["first", "streamed answer"])
    expect(result.current.conversations[0].model).toBe(OTHER_MODEL)
    expect(result.current.active?.messages).toHaveLength(2)
    unmount()
    const stored = storedConversations()
    expect(stored).toHaveLength(1)
    expect(stored[0].messages.map((m) => m.content)).toEqual(["first", "streamed answer"])
  })

  it("forget and archive of a draft write and send nothing", async () => {
    const { result } = renderHook(() => useConversations())
    await settleHydration()
    const baseline = setItemCalls()

    let id = ""
    act(() => { id = result.current.create(MODEL) })
    act(() => { result.current.archive(id) })
    expect(result.current.activeId).toBeNull()

    act(() => { id = result.current.create(MODEL) })
    act(() => { result.current.bulkArchive([id]) })
    expect(result.current.activeId).toBeNull()

    act(() => { id = result.current.create(MODEL) })
    await act(async () => { await result.current.forget([id], { mode: "trash" }) })
    expect(result.current.activeId).toBeNull()

    expect(result.current.conversations).toEqual([])
    expect(setItemCalls()).toBe(baseline)
    expect(api.syncConversation).not.toHaveBeenCalled()
    expect(api.forgetSubjects).not.toHaveBeenCalled()
  })
})

// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

/**
 * The compression switch skips the summarizer. The client sliding window
 * still drops history past 70% of the window, so a long thread cannot
 * overflow the model when the operator turns compression off.
 *
 * Token estimates are stubbed here, in this file only. A real string long
 * enough to cross the smallest window is about two megabytes, and a stub in
 * a shared send test would prune fixtures that are meant to be sent whole.
 */

import { describe, it, expect, vi, beforeEach } from "vitest"
import { renderHook, act } from "@testing-library/react"
import type { ChatMessage } from "@/lib/types"
import { MODELS } from "@/lib/types"

vi.mock("@/lib/utils", async () => {
  const actual = await vi.importActual<typeof import("@/lib/utils")>("@/lib/utils")
  return {
    ...actual,
    estimateTokenCount: (text: string) => (text.length === 0 ? 0 : 1_000_000),
  }
})

vi.mock("@/lib/api", () => ({
  queryKB: vi.fn().mockResolvedValue({ results: [] }),
  recallMemories: vi.fn().mockResolvedValue([]),
  compressConversation: vi.fn().mockResolvedValue({
    messages: [{ role: "user", content: "summary" }],
    original_tokens: 100,
    compressed_tokens: 10,
  }),
  summarizeConversation: vi.fn().mockResolvedValue("summary"),
}))

import { useChatSend } from "@/hooks/use-chat-send"
import { useModelSwitch } from "@/hooks/use-model-switch"
import { compressConversation } from "@/lib/api"

const mockCompress = compressConversation as ReturnType<typeof vi.fn>

function history(turns: number): ChatMessage[] {
  return Array.from({ length: turns }, (_, i) => ({
    id: `m${i}`,
    role: i % 2 === 0 ? "user" : "assistant",
    content: `turn-${i}`,
    timestamp: i + 1,
  }))
}

function sendOptions(overrides: Record<string, unknown> = {}) {
  const send = vi.fn()
  const mergeCompressedHistory = vi.fn()
  return {
    activeId: "conv-1",
    activeMessages: history(16),
    create: vi.fn().mockReturnValue("conv-new"),
    addMessage: vi.fn(),
    updateModel: vi.fn(),
    replaceMessages: vi.fn(),
    mergeCompressedHistory,
    send,
    selectedModel: MODELS[0].id,
    setSelectedModel: vi.fn(),
    routingMode: "manual",
    costSensitivity: "medium" as const,
    autoInject: false,
    autoInjectThreshold: 0.5,
    includePacks: true,
    injectedContext: [],
    kbResults: [],
    clearInjected: vi.fn(),
    privateModeLevel: 0,
    memoryEnabled: false,
    ...overrides,
    sendSpy: send,
    mergeSpy: mergeCompressedHistory,
  }
}

beforeEach(() => {
  mockCompress.mockClear()
})

describe("compression off still prunes the send", () => {
  it("skips the summarizer and keeps only the last three pairs", async () => {
    const opts = sendOptions({ contextCompression: false })
    const { result } = renderHook(() => useChatSend(opts))

    await act(async () => {
      await result.current.handleSend("the new question")
    })

    expect(mockCompress).not.toHaveBeenCalled()
    const sent = opts.sendSpy.mock.calls[0][1] as { content: string }[]
    expect(sent.map((m) => m.content)).toEqual([
      "turn-11",
      "turn-12",
      "turn-13",
      "turn-14",
      "turn-15",
      "the new question",
    ])
  })

  it("asks the summarizer when the switch is on, and still prunes this send", async () => {
    const opts = sendOptions()
    const { result } = renderHook(() => useChatSend(opts))

    await act(async () => {
      await result.current.handleSend("the new question")
    })

    expect(mockCompress).toHaveBeenCalledTimes(1)
    expect(mockCompress.mock.calls[0][0]).toHaveLength(16)
    const sent = opts.sendSpy.mock.calls[0][1] as { content: string }[]
    expect(sent.map((m) => m.content)).toEqual([
      "turn-11",
      "turn-12",
      "turn-13",
      "turn-14",
      "turn-15",
      "the new question",
    ])
    expect(sent.some((m) => m.content === "turn-0")).toBe(false)
  })
})

describe("an automatic model switch", () => {
  it("changes model without summarizing when compression is off", () => {
    const onModelChange = vi.fn()
    const { result } = renderHook(() =>
      useModelSwitch({
        currentModel: MODELS[0],
        messages: history(2),
        onModelChange,
        onReplaceMessages: vi.fn(),
        onClearMessages: vi.fn(),
        contextCompression: false,
      }),
    )

    act(() => {
      result.current.initSwitch(MODELS[1].id, { autoRouted: true })
    })

    expect(mockCompress).not.toHaveBeenCalled()
    expect(onModelChange).toHaveBeenCalledWith(MODELS[1].id)
  })

  it("summarizes a thread that does not fit the target when compression is on", async () => {
    const onModelChange = vi.fn()
    const { result } = renderHook(() =>
      useModelSwitch({
        currentModel: MODELS[0],
        messages: history(2),
        onModelChange,
        onReplaceMessages: vi.fn(),
        onClearMessages: vi.fn(),
      }),
    )

    await act(async () => {
      result.current.initSwitch(MODELS[1].id, { autoRouted: true })
      await Promise.resolve()
    })

    expect(mockCompress).toHaveBeenCalledTimes(1)
    expect(onModelChange).toHaveBeenCalledWith(MODELS[1].id)
  })
})

// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

/** Private Mode: a message never reaches a cloud model without a notice. */

import { describe, it, expect, vi, beforeEach, type Mock } from "vitest"
import { renderHook, act } from "@testing-library/react"
import { useChatSend } from "@/hooks/use-chat-send"
import { classifyModelHost, describeCloudModel, pickLocalModel } from "@/lib/private-send-guard"
import type { ChatMessage, KBQueryResult, OllamaStatus } from "@/lib/types"
import { MODELS } from "@/lib/types"

vi.mock("@/lib/api", () => ({
  queryKB: vi.fn().mockResolvedValue({ results: [] }),
  recallMemories: vi.fn().mockResolvedValue([]),
  compressConversation: vi.fn(),
}))

const CLOUD = MODELS[0].id
const LOCAL = "ollama/llama3.2:3b"

function makeOptions(overrides: Record<string, unknown> = {}) {
  const base = {
    activeId: "conv-1",
    activeMessages: [] as ChatMessage[],
    create: vi.fn().mockReturnValue("conv-1"),
    addMessage: vi.fn(),
    updateModel: vi.fn(),
    send: vi.fn(),
    selectedModel: CLOUD,
    setSelectedModel: vi.fn(),
    routingMode: "manual",
    costSensitivity: "medium" as const,
    autoInject: false,
    autoInjectThreshold: 0.5,
    includePacks: true,
    injectedContext: [] as KBQueryResult[],
    kbResults: [] as KBQueryResult[],
    clearInjected: vi.fn(),
    privateModeLevel: 1,
    cloudGuard: { localModel: null as string | null },
  }
  // The regenerate tests pass these two as overrides.
  return { ...base, ...overrides } as typeof base & {
    replaceMessages: Mock<(convoId: string, msgs: ChatMessage[]) => void>
    stop: Mock<() => void>
  }
}

/** Start a send and let it run until it finishes or waits on the notice. */
async function start(result: { current: { handleSend: (s: string) => Promise<void> } }, text = "hello") {
  let done!: Promise<void>
  await act(async () => {
    done = result.current.handleSend(text)
    await Promise.resolve()
  })
  // Boxed: returning the promise itself would make this function await it.
  return { done }
}

beforeEach(() => vi.clearAllMocks())

describe("provider classification", () => {
  it("separates local from cloud model ids", () => {
    expect(classifyModelHost(LOCAL)).toBe("local")
    expect(classifyModelHost("quenchforge/llama3.1-8b")).toBe("local")
    expect(classifyModelHost(CLOUD)).toBe("cloud")
    expect(classifyModelHost("openai/gpt-4o-mini")).toBe("cloud")
  })

  it("names the cloud provider and model", () => {
    expect(describeCloudModel("openai/gpt-4o-mini")).toEqual({ provider: "openai", model: "gpt-4o-mini" })
    expect(describeCloudModel(CLOUD).provider).toContain("OpenRouter")
  })

  it("offers a local model only when Ollama is enabled, reachable and serving one", () => {
    const status: OllamaStatus = {
      enabled: true, url: "http://x", reachable: true, models: ["a:1b"],
      default_model: "a:1b", default_model_installed: true,
    }
    expect(pickLocalModel(status)).toBe("ollama/a:1b")
    expect(pickLocalModel({ ...status, reachable: false })).toBeNull()
    expect(pickLocalModel({ ...status, enabled: false })).toBeNull()
    expect(pickLocalModel({ ...status, models: [] })).toBeNull()
    expect(pickLocalModel(undefined)).toBeNull()
  })
})

describe("useChatSend: Private Mode cloud guard", () => {
  it("shows a notice and sends nothing until a cloud send is confirmed", async () => {
    const opts = makeOptions()
    const { result } = renderHook(() => useChatSend(opts))

    const { done } = await start(result)
    expect(result.current.cloudSendNotice?.model).toBe(MODELS[0].label)
    expect(result.current.cloudSendNotice?.localModel).toBeNull()
    expect(opts.send).not.toHaveBeenCalled()
    expect(opts.addMessage).not.toHaveBeenCalled()

    await act(async () => {
      result.current.resolveCloudSend("cloud")
      await done
    })
    expect(result.current.cloudSendNotice).toBeNull()
    expect(opts.send).toHaveBeenCalledTimes(1)
    expect(opts.send.mock.calls[0][2]).toBe(CLOUD)
  })

  it("sends nothing when the notice is cancelled", async () => {
    const opts = makeOptions()
    const { result } = renderHook(() => useChatSend(opts))

    const { done } = await start(result)
    await act(async () => {
      result.current.resolveCloudSend("cancel")
      await done
    })
    expect(opts.send).not.toHaveBeenCalled()
    expect(opts.addMessage).not.toHaveBeenCalled()
  })

  it("does not ask again within the private session, but asks again after private mode is cycled", async () => {
    let level = 1
    const opts = makeOptions()
    const { result, rerender } = renderHook(() => useChatSend({ ...opts, privateModeLevel: level }))

    const { done: first } = await start(result)
    await act(async () => { result.current.resolveCloudSend("cloud"); await first })
    await act(async () => { await result.current.handleSend("again") })
    expect(opts.send).toHaveBeenCalledTimes(2)

    level = 0
    rerender()
    level = 1
    rerender()
    const { done: third } = await start(result)
    expect(result.current.cloudSendNotice).not.toBeNull()
    await act(async () => { result.current.resolveCloudSend("cancel"); await third })
    expect(opts.send).toHaveBeenCalledTimes(2)
  })

  it("asks again for a different cloud provider after one was accepted", async () => {
    const opts = makeOptions()
    const { result, rerender } = renderHook(
      ({ model }) => useChatSend({ ...opts, selectedModel: model }),
      { initialProps: { model: CLOUD } },
    )
    const { done: first } = await start(result)
    await act(async () => { result.current.resolveCloudSend("cloud"); await first })

    rerender({ model: "openai/gpt-4o-mini" })
    const { done: second } = await start(result)
    expect(result.current.cloudSendNotice?.provider).toBe("openai")
    expect(opts.send).toHaveBeenCalledTimes(1)
    await act(async () => { result.current.resolveCloudSend("cancel"); await second })
  })

  it("keeps the conversation when a regenerate is cancelled at the notice", async () => {
    const msgs = [
      { id: "u", role: "user", content: "q", timestamp: 1 },
      { id: "a", role: "assistant", content: "answer", timestamp: 2 },
    ] as ChatMessage[]
    const opts = makeOptions({ activeMessages: msgs, replaceMessages: vi.fn(), stop: vi.fn() })
    const { result } = renderHook(() => useChatSend(opts))

    let done!: Promise<void>
    await act(async () => { done = result.current.handleRegenerate(); await Promise.resolve() })
    expect(result.current.cloudSendNotice).not.toBeNull()
    expect(opts.replaceMessages).not.toHaveBeenCalled()
    expect(opts.stop).not.toHaveBeenCalled()

    await act(async () => { result.current.resolveCloudSend("cancel"); await done })
    expect(opts.replaceMessages).not.toHaveBeenCalled()
    expect(opts.send).not.toHaveBeenCalled()
  })

  it("replaces the last answer once a regenerate is confirmed", async () => {
    const msgs = [
      { id: "u", role: "user", content: "q", timestamp: 1 },
      { id: "a", role: "assistant", content: "answer", timestamp: 2 },
    ] as ChatMessage[]
    const opts = makeOptions({ activeMessages: msgs, replaceMessages: vi.fn(), stop: vi.fn() })
    const { result } = renderHook(() => useChatSend(opts))

    let done!: Promise<void>
    await act(async () => { done = result.current.handleRegenerate(); await Promise.resolve() })
    await act(async () => { result.current.resolveCloudSend("cloud"); await done })
    expect(opts.replaceMessages).toHaveBeenCalledWith("conv-1", [])
    expect(opts.send).toHaveBeenCalledTimes(1)
  })

  it("offers the local model and sends to it, never to the cloud", async () => {
    const opts = makeOptions({ cloudGuard: { localModel: LOCAL } })
    const { result } = renderHook(() => useChatSend(opts))

    const { done } = await start(result)
    expect(result.current.cloudSendNotice?.localModel).toBe(LOCAL)
    expect(opts.send).not.toHaveBeenCalled()

    await act(async () => { result.current.resolveCloudSend("local"); await done })
    expect(opts.send).toHaveBeenCalledTimes(1)
    expect(opts.send.mock.calls[0][2]).toBe(LOCAL)
  })

  it("sends a local model with no prompt", async () => {
    const opts = makeOptions({ selectedModel: LOCAL, cloudGuard: { localModel: LOCAL } })
    const { result } = renderHook(() => useChatSend(opts))

    await act(async () => { await result.current.handleSend("hi") })
    expect(result.current.cloudSendNotice).toBeNull()
    expect(opts.send.mock.calls[0][2]).toBe(LOCAL)
  })

  it("shows no notice when private mode is off", async () => {
    const opts = makeOptions({ privateModeLevel: 0, cloudGuard: { localModel: LOCAL } })
    const { result } = renderHook(() => useChatSend(opts))

    await act(async () => { await result.current.handleSend("hi") })
    expect(result.current.cloudSendNotice).toBeNull()
    expect(opts.send.mock.calls[0][2]).toBe(CLOUD)
  })
})

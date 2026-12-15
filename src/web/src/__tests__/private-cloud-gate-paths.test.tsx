// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

/**
 * Private Mode asks (or skips) before every user-facing path to a cloud model,
 * through one shared acceptance rule: the model-switch summary, automatic and
 * manual verification. The agent console makes no model request at all.
 */

import { describe, it, expect, vi, beforeEach, afterEach, type Mock } from "vitest"
import { act, renderHook, waitFor } from "@testing-library/react"
import type { ChatMessage } from "@/lib/types"
import { MODELS } from "@/lib/types"

const mockSummarize: Mock = vi.fn(async () => "a summary")
const mockCompress: Mock = vi.fn(async () => ({ messages: [] }))
const mockFetchReports: Mock = vi.fn(async () => ({}))
vi.mock("@/lib/api", () => ({
  summarizeConversation: (...a: unknown[]) => mockSummarize(...a),
  compressConversation: (...a: unknown[]) => mockCompress(...a),
  fetchVerificationReports: (...a: unknown[]) => mockFetchReports(...a),
}))

const mockStreamHook: Mock = vi.fn()
vi.mock("@/hooks/use-verification-stream", () => ({
  useVerificationStream: (...args: unknown[]) => {
    mockStreamHook(...args)
    return {
      claims: [], phase: "idle", summary: null, loading: false, verifiedCount: 0, totalClaims: 0,
      extractionMethod: null, report: null, sessionClaimsChecked: 0, sessionEstCost: 0,
      creditError: null, activityLog: [],
    }
  },
}))
vi.mock("@/contexts/conversations-context", () => ({
  useConversationsContext: () => ({ markVerified: vi.fn(), clearVerified: vi.fn() }),
}))
vi.mock("@/contexts/kb-injection-context", () => ({
  useKBInjection: () => ({ injectedContext: [] }),
}))

import { usePrivateCloudGate } from "@/hooks/use-private-cloud-gate"
import { useModelSwitch } from "@/hooks/use-model-switch"
import { useVerificationOrchestrator } from "@/hooks/use-verification-orchestrator"
import { useAgentConsole } from "@/hooks/use-agent-console"

const cloud = MODELS.find((m) => m.id.startsWith("openrouter/anthropic/")) ?? MODELS[0]
const other = MODELS.find((m) => m.id !== cloud.id) ?? MODELS[1]
const LOCAL = "ollama/llama3"

const history: ChatMessage[] = [
  { id: "u1", role: "user", content: "hello there", timestamp: 1 },
  { id: "a1", role: "assistant", content: "hi, how can I help you today?", timestamp: 2, model: cloud.id },
]

function useSwitchHarness(level: number, localModel: string | null) {
  const gate = usePrivateCloudGate(level, localModel)
  const sw = useModelSwitch({
    currentModel: cloud,
    messages: history,
    onModelChange: vi.fn(),
    onReplaceMessages: vi.fn(),
    onClearMessages: vi.fn(),
    cloudGate: gate,
  })
  return { gate, sw }
}

function startSummarize(result: { current: ReturnType<typeof useSwitchHarness> }) {
  // Open the switch dialog on a model, then run the summarize strategy. Wrapped
  // so awaiting the start does not await the user's answer.
  act(() => result.current.sw.initSwitch(other.id))
  expect(result.current.sw.pendingSwitch).not.toBeNull()
  let pending: Promise<void> | undefined
  act(() => { pending = result.current.sw.executeSwitch("summarize") })
  return { pending: pending! }
}

describe("model-switch summarize in Private Mode", () => {
  beforeEach(() => { mockSummarize.mockClear() })

  it("asks before sending history to a cloud model, and summarizes once the provider is accepted", async () => {
    const { result } = renderHook(() => useSwitchHarness(1, null))
    const { pending } = startSummarize(result)

    await waitFor(() => expect(result.current.gate.notice).not.toBeNull())
    expect(mockSummarize).not.toHaveBeenCalled()

    act(() => result.current.gate.resolve("cloud"))
    await act(async () => { await pending })
    expect(mockSummarize).toHaveBeenCalledTimes(1)
    expect(mockSummarize.mock.calls[0][1]).toBe(cloud.id)
  })

  it("sends nothing when the notice is cancelled, and leaves the switch dialog open", async () => {
    const { result } = renderHook(() => useSwitchHarness(1, null))
    const { pending } = startSummarize(result)
    await waitFor(() => expect(result.current.gate.notice).not.toBeNull())

    act(() => result.current.gate.resolve("cancel"))
    await act(async () => { await pending })
    expect(mockSummarize).not.toHaveBeenCalled()
    expect(result.current.sw.pendingSwitch).not.toBeNull()
  })

  it("summarizes on the local model when the user picks it", async () => {
    const { result } = renderHook(() => useSwitchHarness(1, LOCAL))
    const { pending } = startSummarize(result)
    await waitFor(() => expect(result.current.gate.notice?.localModel).toBe(LOCAL))

    act(() => result.current.gate.resolve("local"))
    await act(async () => { await pending })
    expect(mockSummarize.mock.calls[0][1]).toBe(LOCAL)
  })

  it("does not ask when Private Mode is off", async () => {
    const { result } = renderHook(() => useSwitchHarness(0, null))
    const { pending } = startSummarize(result)
    await act(async () => { await pending })
    expect(result.current.gate.notice).toBeNull()
    expect(mockSummarize).toHaveBeenCalledTimes(1)
  })
})

describe("verification in Private Mode", () => {
  beforeEach(() => { mockStreamHook.mockClear() })

  function useVerifyHarness(level: number, answerModel: string) {
    const gate = usePrivateCloudGate(level, null)
    const msgs: ChatMessage[] = [
      history[0],
      { id: "a1", role: "assistant", content: "The capital of France is Paris.", timestamp: 2, model: answerModel },
    ]
    const orch = useVerificationOrchestrator({
      activeMessages: msgs,
      activeId: "c1",
      isStreaming: false,
      hallucinationEnabled: true,
      currentModel: cloud,
      cloudGate: gate,
    })
    return { gate, orch }
  }
  const enabledArg = () => mockStreamHook.mock.calls.at(-1)![2] as boolean

  it("skips the cloud verifier until the provider is accepted, and says it skipped", async () => {
    const { result } = renderHook(() => useVerifyHarness(1, cloud.id))
    expect(enabledArg()).toBe(false)
    expect(result.current.orch.privateSkip?.provider).toBeTruthy()

    // The user accepts the provider through the chat send's notice (same gate).
    let p: Promise<string | null> | undefined
    act(() => { p = result.current.gate.confirm(cloud.id) })
    await waitFor(() => expect(result.current.gate.notice).not.toBeNull())
    act(() => result.current.gate.resolve("cloud"))
    await act(async () => { await p })

    expect(enabledArg()).toBe(true)
    expect(result.current.orch.privateSkip).toBeNull()
  })

  it("does not skip when Private Mode is off", () => {
    const { result } = renderHook(() => useVerifyHarness(0, cloud.id))
    expect(enabledArg()).toBe(true)
    expect(result.current.orch.privateSkip).toBeNull()
  })

  it("does not skip an answer from a local model", () => {
    const { result } = renderHook(() => useVerifyHarness(1, LOCAL))
    expect(enabledArg()).toBe(true)
    expect(result.current.orch.privateSkip).toBeNull()
  })

  it("a manual verify asks first and re-verifies only once accepted", async () => {
    const { result } = renderHook(() => useVerifyHarness(1, cloud.id))
    const before = mockStreamHook.mock.calls.length
    let done: Promise<void> | void
    act(() => { done = result.current.orch.handleVerifyMessage() })
    await waitFor(() => expect(result.current.gate.notice).not.toBeNull())

    act(() => result.current.gate.resolve("cancel"))
    await act(async () => { await done })
    // Cancelled: the trigger key (4th arg) never bumped.
    expect(mockStreamHook.mock.calls.slice(before).every((c) => c[3] === mockStreamHook.mock.calls[0][3])).toBe(true)
    expect(enabledArg()).toBe(false)
  })
})

describe("agent console", () => {
  let fetchMock: Mock
  const realFetch = globalThis.fetch
  const realES = (globalThis as { EventSource?: unknown }).EventSource

  beforeEach(() => {
    fetchMock = vi.fn(async () => ({ json: async () => ({ events: [] }) }))
    globalThis.fetch = fetchMock as unknown as typeof fetch
    class FakeES {
      onopen: unknown
      onmessage: unknown
      onerror: unknown
      close() {}
      constructor(url: string) { esUrls.push(url) }
    }
    ;(globalThis as { EventSource?: unknown }).EventSource = FakeES
  })
  afterEach(() => {
    globalThis.fetch = realFetch
    ;(globalThis as { EventSource?: unknown }).EventSource = realES
    esUrls.length = 0
  })
  const esUrls: string[] = []

  it("only reads and clears its own event feed: no request reaches a model", async () => {
    const { result } = renderHook(() => useAgentConsole(true))
    await act(async () => { result.current.clearEvents() })

    const urls = [...fetchMock.mock.calls.map((c) => String(c[0])), ...esUrls]
    expect(urls.length).toBeGreaterThan(0)
    expect(urls.every((u) => u.includes("/agent-console/"))).toBe(true)
  })
})

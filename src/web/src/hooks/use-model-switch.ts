// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { useState, useCallback } from "react"
import { buildSwitchOptions } from "@/lib/model-router"
import { compressConversation, summarizeConversation } from "@/lib/api"
import { estimateTokenCount, uuid } from "@/lib/utils"
import { MODELS } from "@/lib/types"
import type { PrivateCloudGate } from "@/hooks/use-private-cloud-gate"
import type { ChatMessage, ModelOption, ModelSwitchOptions, SwitchStrategy } from "@/lib/types"

interface UseModelSwitchOptions {
  currentModel: ModelOption
  messages: ChatMessage[]
  onModelChange: (modelId: string) => void
  onReplaceMessages: (messages: ChatMessage[]) => void
  onClearMessages: () => void
  /** Private Mode gate shared with the chat send; absent, summaries are not gated. */
  cloudGate?: PrivateCloudGate
  /** Server enable_context_compression. Defaults on. Off skips the auto compress. */
  contextCompression?: boolean
}

export function useModelSwitch({
  currentModel,
  messages,
  onModelChange,
  onReplaceMessages,
  onClearMessages,
  cloudGate,
  contextCompression,
}: UseModelSwitchOptions) {
  const [pendingSwitch, setPendingSwitch] = useState<ModelSwitchOptions | null>(null)
  const [isSummarizing, setIsSummarizing] = useState(false)

  const initSwitch = useCallback(
    (targetModelId: string, opts?: { autoRouted?: boolean }) => {
      const targetModel = MODELS.find((m) => m.id === targetModelId)
      if (!targetModel) return

      // No messages → direct switch, no dialog needed
      if (messages.length === 0) {
        onModelChange(targetModelId)
        return
      }

      // Auto-routed switch: auto-compress if history exceeds 70% of target context
      if (opts?.autoRouted) {
        const historyTokens = messages.reduce((sum, m) => sum + estimateTokenCount(m.content), 0)
        const threshold = Math.floor(targetModel.effectiveContextWindow * 0.7)
        if (historyTokens > threshold && contextCompression !== false) {
          compressConversation(
            messages.map((m) => ({ role: m.role, content: m.content })),
            threshold,
          ).then(({ messages: compressedMessages }) => {
            const compressedMsgs: ChatMessage[] = compressedMessages.map((m: { role: string; content: string }) => ({
              id: uuid(),
              role: m.role as ChatMessage["role"],
              content: m.content,
              timestamp: Date.now(),
            }))
            onReplaceMessages(compressedMsgs)
            onModelChange(targetModelId)
            if (import.meta.env.DEV) console.log(`[model-switch] Auto-compressed: ${historyTokens} → ${threshold} tokens target`)
          }).catch((err) => {
            if (import.meta.env.DEV) console.warn("[model-switch] Auto-compress failed, switching without compression:", err)
            onModelChange(targetModelId)
          })
          return
        }
        // Fits without compression
        onModelChange(targetModelId)
        return
      }

      const options = buildSwitchOptions(targetModel, currentModel, messages)
      setPendingSwitch(options)
    },
    [currentModel, messages, onModelChange, onReplaceMessages, contextCompression],
  )

  const executeSwitch = useCallback(
    async (strategy: SwitchStrategy) => {
      if (!pendingSwitch) return

      const targetModelId = pendingSwitch.targetModel.id

      switch (strategy) {
        case "continue":
          onModelChange(targetModelId)
          break

        case "summarize": {
          // Private Mode: the history goes to the current model to be
          // summarized, so a cloud model asks first. Cancel leaves the switch
          // dialog open and sends nothing.
          let summarizer = currentModel.id
          if (cloudGate) {
            const confirmed = await cloudGate.confirm(currentModel.id)
            if (confirmed === null) return
            summarizer = confirmed
          }
          setIsSummarizing(true)
          try {
            // Abort if summarization takes >20s — don't leave user stuck
            const controller = new AbortController()
            const timer = setTimeout(() => controller.abort(), 20_000)
            const summary = await summarizeConversation(
              messages.map((m) => ({ role: m.role, content: m.content })),
              summarizer,
              controller.signal,
            )
            clearTimeout(timer)
            const summaryMessage: ChatMessage = {
              id: uuid(),
              role: "system",
              content: `[Conversation summary from ${currentModel.label}]\n\n${summary}`,
              timestamp: Date.now(),
            }
            onReplaceMessages([summaryMessage])
            onModelChange(targetModelId)
          } catch (err) {
            if (import.meta.env.DEV) console.error("[model-switch] Summarization failed, switching without summary:", err)
            onModelChange(targetModelId)
          } finally {
            setIsSummarizing(false)
          }
          break
        }

        case "fresh":
          setIsSummarizing(false)  // Clear any stuck summarizing state
          onClearMessages()
          onModelChange(targetModelId)
          break
      }

      setPendingSwitch(null)
    },
    [pendingSwitch, currentModel, messages, onModelChange, onReplaceMessages, onClearMessages, cloudGate],
  )

  const cancelSwitch = useCallback(() => {
    setPendingSwitch(null)
  }, [])

  return {
    pendingSwitch,
    isSummarizing,
    initSwitch,
    executeSwitch,
    cancelSwitch,
  }
}

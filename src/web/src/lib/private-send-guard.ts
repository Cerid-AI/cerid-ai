// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

/**
 * Provider classification for the Private Mode send guard: with private mode
 * on, a message must not reach a cloud model without the user knowing.
 * Pure, so the chat send path and its tests share one definition.
 */
import { MODELS, type OllamaStatus } from "./types"

/** Model-id prefixes served on the user's own machine. */
const LOCAL_PREFIXES = ["ollama/", "quenchforge/"]

export type ModelHost = "local" | "cloud"

export function classifyModelHost(modelId: string): ModelHost {
  const id = modelId.toLowerCase()
  return LOCAL_PREFIXES.some((p) => id.startsWith(p)) ? "local" : "cloud"
}

/** Who a cloud model's request goes to and what it is called, for the notice.
 *  `openrouter/anthropic/claude-x` is a request to OpenRouter, relayed to Anthropic. */
export function describeCloudModel(modelId: string): { provider: string; model: string } {
  const known = MODELS.find((m) => m.id === modelId)
  const parts = modelId.split("/")
  const model = known?.label ?? parts[parts.length - 1] ?? modelId
  const routed = parts[0] === "openrouter"
  const maker = known?.provider ?? (routed ? parts[1] : parts[0])
  return { provider: routed ? `OpenRouter (${maker})` : maker || "a cloud provider", model }
}

/** The local chat model to offer, or null when none is configured and reachable. */
export function pickLocalModel(status: OllamaStatus | null | undefined): string | null {
  if (!status?.enabled || !status.reachable || status.models.length === 0) return null
  const name = status.default_model_installed && status.models.includes(status.default_model)
    ? status.default_model
    : status.models[0]
  return `ollama/${name}`
}

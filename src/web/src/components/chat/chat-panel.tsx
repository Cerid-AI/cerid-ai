// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { useEffect, useCallback, useState, useMemo, useRef, useSyncExternalStore } from "react"
import { Group, Panel, Separator as PanelSeparator } from "react-resizable-panels"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { cn } from "@/lib/utils"
import { RelevanceBar } from "@/components/ui/relevance-bar"
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet"
import { AlertTriangle, Check, Cpu, Copy, Database, Loader2 as Loader2Icon, X, Zap, Sparkles, MessageSquarePlus, Clock, ShieldCheck, Menu } from "lucide-react"
import { CreditBanner } from "./credit-banner"
import { ChatToolbar } from "./chat-toolbar"
import { ChatMessages } from "./chat-messages"
import { ChatConfirmLink } from "./chat-confirm-link"
import { ChatInput } from "./chat-input"
import { SplitPane } from "@/components/layout/split-pane"
import { KBContextPanel } from "@/components/kb/kb-context-panel"
import { KnowledgeConsole } from "@/components/kb/knowledge-console"
import { HallucinationPanel } from "@/components/audit/hallucination-panel"
import { VerificationStatusBar } from "@/components/audit/verification-status-bar"
import { ChatDashboard } from "./chat-dashboard"
import { ModelSwitchDialog } from "./model-switch-dialog"
import { PrivateCloudNotice } from "./private-cloud-notice"
import { pickLocalModel } from "@/lib/private-send-guard"
import { useChat, type ModelFallbackEvent } from "@/hooks/use-chat"
import { useChatSend } from "@/hooks/use-chat-send"
import { useConversationsContext } from "@/contexts/conversations-context"
import { useKBContext } from "@/hooks/use-kb-context"
import { useOrchestratedQuery } from "@/hooks/use-orchestrated-query"
import { useContextSources } from "@/hooks/use-context-sources"
import { useSettings } from "@/hooks/use-settings"
import { useModelRouter } from "@/hooks/use-model-router"
import { useModelSwitch } from "@/hooks/use-model-switch"
import { usePrivateCloudGate } from "@/hooks/use-private-cloud-gate"
import { useSmartSuggestions } from "@/hooks/use-smart-suggestions"
import { useVerificationOrchestrator } from "@/hooks/use-verification-orchestrator"
import { UploadDialog } from "@/components/kb/upload-dialog"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { invalidateKnowledgeCounts } from "@/lib/invalidate-knowledge-counts"
import { fetchSetupStatus } from "@/lib/api/settings"
import { fetchRoutingInfo } from "@/lib/api/routing"
import { deriveDefaultModel } from "@/lib/derive-defaults"
import { uploadFile, enableOllama, fetchOllamaStatus, fetchOllamaRecommendations, pullOllamaModel, fetchHealthStatus, retestServices } from "@/lib/api"
import { findInstalledModel, isModelInstalled } from "@/lib/model-alias"
import { notifyError } from "@/lib/query-client"
import { MODELS } from "@/lib/types"
import { externalToKBResult } from "@/lib/kb-utils"
import { logSwallowedError } from "@/lib/log-swallowed"

const NARROW_MQ = "(max-width: 1024px)"
const narrowSubscribe = (cb: () => void) => {
  const mq = window.matchMedia(NARROW_MQ)
  mq.addEventListener("change", cb)
  return () => mq.removeEventListener("change", cb)
}
const getIsNarrow = () => window.matchMedia(NARROW_MQ).matches

function OllamaCopyRow({ os, cmd, accent }: { os: string; cmd: string; accent: "teal" | "yellow" }) {
  const [copied, setCopied] = useState(false)
  const color = accent === "teal" ? "text-teal-400" : "text-yellow-400"
  const border = accent === "teal" ? "border-teal-500/20" : "border-yellow-500/20"
  return (
    <div className={`flex items-center gap-1.5 rounded border ${border} bg-background/50 px-2 py-1`}>
      <span className={`text-label-xs font-semibold ${color} w-10 shrink-0`}>{os}</span>
      <code className="flex-1 text-label-xs truncate select-all font-mono text-muted-foreground">{cmd}</code>
      <button
        className="shrink-0 rounded p-0.5 hover:bg-muted"
        onClick={() => { navigator.clipboard.writeText(cmd).then(() => { setCopied(true); setTimeout(() => setCopied(false), 2000) }) }}
        aria-label="Copy"
      >
        <span key={copied ? "check" : "copy"} className="inline-flex animate-in zoom-in-50 duration-150">
          {copied ? <Check className="h-3 w-3 text-green-500" /> : <Copy className="h-3 w-3 text-muted-foreground" />}
        </span>
      </button>
    </div>
  )
}

interface ChatPanelProps {
  onOpenSidebar?: () => void
}

export function ChatPanel({ onOpenSidebar }: ChatPanelProps = {}) {
  const isNarrow = useSyncExternalStore(narrowSubscribe, getIsNarrow)
  const {
    active,
    activeId,
    conversations,
    setActiveId,
    create,
    addMessage,
    updateLastMessage,
    updateLastMessageModel,
    updateModel,
    replaceMessages,
    mergeCompressedHistory,
    clearMessages,
  } = useConversationsContext()

  const {
    feedbackLoop, toggleFeedbackLoop,
    showDashboard, toggleDashboard,
    ragMode, setRagMode,
    routingMode, setRoutingMode, cycleRoutingMode,
    autoInject, toggleAutoInject, autoInjectThreshold, setAutoInjectThreshold,
    autoInjectMax,
    includePacks, toggleIncludePacks,
    costSensitivity,
    hallucinationEnabled, toggleHallucinationEnabled,
    memoryExtraction, toggleMemoryExtraction,
    inlineMarkups, toggleInlineMarkups,
    expertVerification, toggleExpertVerification,
    privateModeEnabled, privateModeLevel, togglePrivateMode, changePrivateModeLevel,
    contextCompression,
  } = useSettings()

  const [fallbackNotice, setFallbackNotice] = useState<string | null>(null)

  const { send, stop, isStreaming } = useChat({
    onMessageStart: (convoId, msg) => addMessage(convoId, msg),
    onMessageUpdate: (convoId, content) => updateLastMessage(convoId, content),
    onModelResolved: (convoId, model) => updateLastMessageModel(convoId, model),
    onModelFallback: (event: ModelFallbackEvent) => {
      const reason = event.originalError === 402
        ? "API credits exhausted"
        : event.originalError
          ? "primary model unavailable"
          : "provider temporarily unreachable"
      const modelName = event.fallbackModel.split("/").pop() ?? event.fallbackModel
      setFallbackNotice(
        `Using fallback model (${modelName}) — ${reason}. Responses may be slower or lower quality.`,
      )
      setTimeout(() => setFallbackNotice(null), 10_000)
    },
    feedbackEnabled: feedbackLoop,
    privateModeLevel,
    // E1 CR-026: forward the user's cost preference so the backend smart-router
    // (model='auto') can honor it — chatSettings were accepted-never-sent.
    chatSettings: { cost_sensitivity: costSensitivity },
  })

  // Default model derived from the user's actually-configured providers —
  // previously hardcoded to MODELS[0] (Claude Sonnet 4.6), which failed on
  // the first message for users who only configured OpenAI or no provider
  // capable of that model. See lib/derive-defaults.ts for the priority table.
  const queryClient = useQueryClient()
  const { data: setupStatusForDefault } = useQuery({
    queryKey: ["setup-status"],
    queryFn: fetchSetupStatus,
    staleTime: 60_000,
  })
  // Live tier registry — supplies the current cheap-tier id so the OpenRouter
  // default tracks the weekly catalog overlay instead of a pinned literal.
  // A failed fetch leaves `registry` undefined and deriveDefaultModel falls
  // back to the static PROVIDER_DEFAULTS table.
  const { data: routingInfo } = useQuery({
    queryKey: ["providers-routing"],
    queryFn: fetchRoutingInfo,
    staleTime: 300_000,
    retry: 1,
  })
  const [selectedModel, setSelectedModel] = useState(() => {
    const configuredProviders = setupStatusForDefault?.configured_providers ?? []
    const providers = configuredProviders.map((id) => ({ id, configured: true }))
    const derived = deriveDefaultModel(providers, routingInfo?.model_registry)
    return derived ?? MODELS[0].id
  })
  // Track whether the user has manually picked a model — if so, never
  // overwrite on late-arriving setup status.
  const userPickedModelRef = useRef(false)
  useEffect(() => {
    if (userPickedModelRef.current) return
    if (!setupStatusForDefault) return
    const configuredProviders = setupStatusForDefault.configured_providers ?? []
    const providers = configuredProviders.map((id) => ({ id, configured: true }))
    const derived = deriveDefaultModel(providers, routingInfo?.model_registry)
    if (derived && derived !== selectedModel) {
      // eslint-disable-next-line react-hooks/set-state-in-effect -- intentional setState driven by external state (streaming / fetch / subscription); behavior validated in tests
      setSelectedModel(derived)
    }
  }, [setupStatusForDefault, routingInfo, selectedModel])
  const [showKB, setShowKB] = useState(() => window.innerWidth >= 1024)
  const [pendingChatFiles, setPendingChatFiles] = useState<File[]>([])
  const [focusedClaimIndex, setFocusedClaimIndex] = useState<number | null>(null)

  // Ollama recommendation banner state
  const [ollamaDismissed, setOllamaDismissed] = useState(() => {
    try { return localStorage.getItem("cerid-ollama-dismissed") === "1" } catch { return false }
  })
  const [ollamaShowSetup, setOllamaShowSetup] = useState(false)
  const [ollamaSetupActive, setOllamaSetupActive] = useState(false)
  const [setupSteps, setSetupSteps] = useState<Array<{ label: string; status: "done" | "active" | "pending" }>>([])

  const { data: ollamaHealth } = useQuery({
    queryKey: ["health-ollama-banner"],
    queryFn: fetchHealthStatus,
    refetchInterval: 30_000,
    retry: 1,
    staleTime: 15_000,
  })
  // E1 R5 / CR-024: quenchforge is local too — literal 'ollama' alone showed 0/N on primary deploy.
  const ollamaLocalCount = ollamaHealth?.pipeline_providers
    ? Object.values(ollamaHealth.pipeline_providers).filter(
        (p) => typeof p === "string" && (p === "ollama" || p === "quenchforge"),
      ).length
    : 0
  const verificationUnavailable = ollamaHealth?.can_verify === false
  const verificationDegraded = !verificationUnavailable && (ollamaHealth?.degradation_tier === "lite")

  const runOllamaSetup = useCallback(async () => {
    setOllamaSetupActive(true)
    const steps: Array<{ label: string; status: "done" | "active" | "pending" }> = [
      { label: "Checking Ollama...", status: "active" },
      { label: "Detecting hardware...", status: "pending" },
      { label: "Enabling local pipeline", status: "pending" },
      { label: "Setup complete", status: "pending" },
    ]
    setSetupSteps([...steps])

    try {
      // Step 1: Check status
      const status = await fetchOllamaStatus()

      if (!status.reachable) {
        steps[0] = { label: "\u2717 Ollama not running", status: "done" }
        steps[1] = { label: "Install from ollama.com, then run: ollama serve", status: "done" }
        steps[2] = { label: "Click \u201cRetry\u201d below after starting Ollama", status: "done" }
        steps[3] = { label: "Waiting for Ollama...", status: "pending" }
        setSetupSteps([...steps])
        return
      }

      steps[0] = { label: "Ollama detected", status: "done" }

      // Step 2: Get hardware-aware recommendation and pull model
      steps[1] = { ...steps[1], status: "active" }
      setSetupSteps([...steps])

      let modelToUse = status.default_model || "llama3.2:3b"
      try {
        const recs = await fetchOllamaRecommendations()
        modelToUse = recs.recommended
        steps[1] = { label: `${recs.hardware.ram_gb}GB RAM detected \u2014 using ${recs.models.find(m => m.id === recs.recommended)?.name ?? recs.recommended}`, status: "done" }
      } catch {
        steps[1] = { label: `Using ${modelToUse}`, status: "done" }
      }
      setSetupSteps([...steps])

      // The gateway may serve the target under a different alias (Ollama
      // colon-tags `llama3.1:8b` vs Quenchforge dash-aliases `llama3.1-8b`),
      // so resolve against the served list before deciding to pull, and
      // address the backend by the alias it actually serves.
      const servedMatch = findInstalledModel(modelToUse, status.models)
      if (servedMatch) {
        modelToUse = servedMatch
      } else {
        steps[2] = { label: `Pulling ${modelToUse}...`, status: "active" }
        setSetupSteps([...steps])
        try {
          const pullRes = await pullOllamaModel(modelToUse)
          if (!pullRes.ok) throw new Error("Model pull failed")
          const reader = pullRes.body?.getReader()
          if (reader) {
            while (true) {
              const { done } = await reader.read()
              if (done) break
            }
          }
        } catch (pullErr) {
          // Pull can be structurally unsupported (Quenchforge answers
          // not_implemented) -- fall back to a model the backend already
          // serves instead of failing the whole setup. Only fail when
          // nothing is served at all.
          const fallback = status.default_model && isModelInstalled(status.default_model, status.models)
            ? status.default_model
            : status.models[0]
          if (!fallback) throw pullErr
          modelToUse = fallback
          steps[1] = { label: `Model pull unavailable \u2014 using served model ${fallback}`, status: "done" }
          setSetupSteps([...steps])
        }
      }

      // Step 3: Enable with selected model
      steps[2] = { label: "Enabling local pipeline...", status: "active" }
      setSetupSteps([...steps])
      await enableOllama(modelToUse)
      steps[2] = { label: "\u2713 Local pipeline enabled", status: "done" }

      // Step 4: Done
      steps[3] = { label: "\u2713 Setup complete \u2014 pipeline tasks now run locally for $0", status: "done" }
      setSetupSteps([...steps])

      setTimeout(() => {
        setOllamaSetupActive(false)
        setOllamaDismissed(true)
        try { localStorage.setItem("cerid-ollama-dismissed", "1") } catch (err) { logSwallowedError(err, "localStorage.setItem", { key: "cerid-ollama-dismissed" }) }
      }, 3000)
    } catch (err) {
      const activeIdx = steps.findIndex(s => s.status === "active")
      if (activeIdx >= 0) {
        // Surface the backend's remediation hint (ModelPullError.hint) so
        // "pull unsupported + nothing served" failures tell the user what
        // to actually do next.
        const hint = err instanceof Error ? (err as Error & { hint?: string }).hint : undefined
        steps[activeIdx] = {
          ...steps[activeIdx],
          status: "done",
          label: "\u2717 Setup failed: " + (err instanceof Error ? err.message : "unknown error") + (hint ? ` \u2014 ${hint}` : ""),
        }
      }
      setSetupSteps([...steps])
    }
  }, [])

  const currentModelObj = useMemo(() => MODELS.find((m) => m.id === selectedModel) ?? MODELS[0], [selectedModel])

  // --- Private Mode cloud gate: one acceptance rule for the chat send, the
  // model-switch summary and automatic verification ---
  const { data: localChatStatus } = useQuery({
    queryKey: ["ollama-status-private-send"],
    queryFn: fetchOllamaStatus,
    enabled: privateModeLevel >= 1,
    staleTime: 15_000,
    retry: false,
  })
  const cloudGate = usePrivateCloudGate(privateModeLevel, pickLocalModel(localChatStatus))

  // --- Verification orchestrator ---
  const {
    halReport,
    halLoading,
    verification,
    verificationStatusForMsg,
    verificationRecBanner,
    setVerificationRecBanner,
    handleVerifyMessage,
    selectedVerificationMsgId,
    setSelectedVerificationMsgId,
    allVerificationReports,
    claimUpdates,
    expertVerifiedClaims,
    handleClaimUpdate,
    privateSkip,
  } = useVerificationOrchestrator({
    cloudGate,
    activeMessages: active?.messages,
    activeId: activeId ?? null,
    isStreaming,
    hallucinationEnabled,
    currentModel: currentModelObj,
    expertVerification,
  })

  // --- KB context ---
  const messages = active?.messages
  const latestUserMessage = useMemo(() => {
    if (!messages) return ""
    const userMsgs = messages.filter((m) => m.role === "user")
    return userMsgs.length > 0 ? userMsgs[userMsgs.length - 1].content : ""
  }, [messages])

  const recentMessages = useMemo(() => {
    if (!messages || messages.length === 0) return undefined
    const userMsgs = messages
      .filter((m) => m.role === "user")
      .slice(-5)
      .map((m) => ({ role: m.role, content: m.content }))
    return userMsgs.length > 0 ? userMsgs : undefined
  }, [messages])

  const kbContext = useKBContext(latestUserMessage, recentMessages, {
    enabled: ragMode === "off",
  })
  const { sources: contextSources, toggleSource } = useContextSources()
  const orchestratedContext = useOrchestratedQuery(
    latestUserMessage,
    ragMode,
    recentMessages,
    contextSources,
    { enabled: ragMode !== "off" },
  )
  const { injectedContext, clearInjected } = kbContext

  // Merge orchestrated results into KB results pool for auto-inject.
  // In smart/always modes, orchestrated results are conversation-aware
  // and higher quality — prefer them over basic KB results.
  // In off mode, orchestrated results are ignored (user injects via @mentions).
  const effectiveKBResults = useMemo(() => {
    if (ragMode === "off") return kbContext.results
    const r = orchestratedContext.results
    if (r.length > 0) return r
    // Degraded path (F-2 remediation): if the orchestrator returned no KB
    // results but external sources are present in the source_breakdown,
    // promote them into the candidate pool so the sources pane and auto-inject
    // can still surface the Wikipedia/DuckDuckGo content the backend used.
    const ext = orchestratedContext.sourceBreakdown?.external ?? []
    if (ext.length > 0) return ext.map(externalToKBResult)
    return kbContext.results
  }, [ragMode, orchestratedContext.results, orchestratedContext.sourceBreakdown, kbContext.results])

  // The send's retrieval. With the orchestrator on it is the panel's own
  // request for the same text, asked for one render early; the panel's query
  // for the message then finds it in flight or cached.
  const { retrieveFor } = orchestratedContext
  const retrieveForSend = useMemo(() => {
    if (ragMode === "off") return undefined
    return async (content: string) => {
      const recentAfterSend = [
        ...(recentMessages ?? []),
        { role: "user" as const, content },
      ].slice(-5)
      const data = await retrieveFor(content, recentAfterSend)
      if (data.results?.length) return data
      const ext = data.source_breakdown?.external ?? []
      return ext.length > 0 ? { ...data, results: ext.map(externalToKBResult) } : data
    }
  }, [ragMode, recentMessages, retrieveFor])

  // The domain filter of the panel on screen, for a send that queries the
  // knowledge base directly.
  const kbActiveDomains = kbContext.activeDomains
  const orchestratedActiveDomains = orchestratedContext.activeDomains
  const sendKBDomains = useMemo(
    () => [...(ragMode === "off" ? kbActiveDomains : orchestratedActiveDomains)],
    [ragMode, kbActiveDomains, orchestratedActiveDomains],
  )

  // --- Model routing ---
  const { recommendation, dismiss: dismissRec, resetDismiss } = useModelRouter({
    routingMode,
    costSensitivity,
    currentModel: currentModelObj,
    messages: active?.messages ?? [],
    kbInjections: kbContext.injectedContext.length,
  })

  const { pendingSwitch, isSummarizing, initSwitch, executeSwitch, cancelSwitch } =
    useModelSwitch({
      cloudGate,
      currentModel: currentModelObj,
      messages: active?.messages ?? [],
      onModelChange: (modelId) => {
        userPickedModelRef.current = true
        setSelectedModel(modelId)
        if (activeId) updateModel(activeId, modelId)
      },
      onReplaceMessages: (msgs) => {
        if (activeId) replaceMessages(activeId, msgs)
      },
      onClearMessages: () => {
        if (activeId) clearMessages(activeId)
      },
      contextCompression,
    })

  // Sync model selector and reset router when switching conversations
  const activeModel = active?.model
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- intentional setState driven by external state (streaming / fetch / subscription); behavior validated in tests
    if (activeModel) setSelectedModel(activeModel)
    resetDismiss()
    setVerificationRecBanner(null)
  }, [activeId, activeModel, resetDismiss, setVerificationRecBanner])

  // --- Smart suggestions ---
  const injectedArtifactIds = useMemo(
    () => injectedContext.map((r) => r.artifact_id),
    [injectedContext],
  )
  const smartSuggestions = useSmartSuggestions({
    enabled: true,
    injectedArtifactIds,
  })

  // --- Chat send (extracted hook) ---
  const { cloudSendNotice, resolveCloudSend, autoRouteNotice, lastAutoInjectCount, resetAutoInjectCount, handleSend, handleRegenerate } = useChatSend({
    cloudGate,
    activeId: activeId ?? null,
    activeMessages: active?.messages,
    create,
    addMessage,
    updateModel,
    replaceMessages,
    mergeCompressedHistory,
    send,
    stop,
    selectedModel,
    setSelectedModel,
    routingMode,
    costSensitivity,
    autoInject,
    autoInjectThreshold,
    autoInjectMax,
    includePacks,
    injectedContext,
    kbResults: effectiveKBResults,
    kbResultsQuery: latestUserMessage,
    retrieve: retrieveForSend,
    kbDomains: sendKBDomains,
    clearInjected,
    privateModeLevel,
    memoryEnabled: contextSources.memory !== false,
    contextSources,
    contextCompression,
    // Do not stamp the previous turn's orchestrated degradation onto this
    // send — that made every follow-up show an instant "budget exceeded"
    // banner. handleSend still records degradation from a THIS-turn query.
    onBeforeSend: () => setVerificationRecBanner(null),
  })

  // --- Callbacks ---
  const handleModelChange = useCallback(
    (newModel: string) => {
      initSwitch(newModel)
    },
    [initSwitch],
  )

  const handleChatFileDrop = useCallback((files: File[]) => {
    setPendingChatFiles(files)
  }, [])

  const handleChatFileUpload = useCallback(
    async (options: { domain?: string; categorize_mode?: string }) => {
      const files = [...pendingChatFiles]
      setPendingChatFiles([])
      for (const file of files) {
        try {
          await uploadFile(file, {
            domain: options.domain, categorizeMode: options.categorize_mode,
            // A private chat is never stored, so nothing is linked to it.
            conversationId: active && !active.private ? active.id : undefined,
          })
          invalidateKnowledgeCounts(queryClient)
        } catch (err) {
          notifyError(err, { op: "chat.fileUpload", file: file.name })
        }
      }
    },
    [pendingChatFiles, active, queryClient],
  )

  const handleCorrection = useCallback(
    (messageId: string, correction: string) => {
      if (!activeId || !active) return
      const msgs = active.messages
      const idx = msgs.findIndex((m) => m.id === messageId)
      if (idx < 0) return

      // Truncate conversation at the corrected message (remove it and everything after)
      const truncated = msgs.slice(0, idx)
      // E1 CR-079: re-send the correction through the SAME payload-assembly path
      // as a normal send (handleSend) so it gets KB auto-injection, private-mode
      // gating, degradedReason, and auto-routing — the raw send() bypassed all of
      // that, so corrections reached the model context-free and unrouted. Pass the
      // truncated history explicitly (baseMessages) to avoid handleSend reading the
      // stale pre-truncation activeMessages from its closure.
      // The truncation runs after the Private Mode notice, so cancelling it
      // keeps the corrected answer.
      handleSend(`[Correction] ${correction}`, truncated, () => replaceMessages(activeId, truncated))
    },
    [activeId, active, replaceMessages, handleSend],
  )

  // --- Welcome state (no active conversation) ---
  const recentConversations = conversations.slice(0, 3)

  if (!active) {
    return (
      <div className="relative flex h-full items-center justify-center bg-background bg-brand-gradient bg-hero-glow">
        {isNarrow && onOpenSidebar && (
          <Button
            variant="ghost"
            size="icon"
            className="absolute top-2 left-2 h-8 w-8"
            aria-label="Open navigation"
            onClick={onOpenSidebar}
          >
            <Menu className="h-4 w-4" />
          </Button>
        )}
        <div className="relative flex min-w-0 max-w-md flex-col items-center gap-6 px-6 text-center">
          {/* Subtle pulsing brand glow */}
          <div className="pointer-events-none absolute -top-12 h-32 w-32 animate-pulse rounded-full bg-brand/10 blur-2xl" />
          <div className="relative space-y-2">
            <h1 className="text-2xl font-semibold tracking-tight">Cerid <span className="text-brand-gradient">AI</span></h1>
            <p className="text-sm text-muted-foreground">
              Your personal knowledge companion — ask questions, explore your knowledge base, and get verified answers.
            </p>
          </div>

          <Button
            size="lg"
            className="gap-2"
            onClick={() => create(selectedModel)}
          >
            <MessageSquarePlus className="h-4 w-4" />
            New Conversation
          </Button>

          {recentConversations.length > 0 && (
            <div className="w-full space-y-2">
              <p className="text-xs font-medium text-muted-foreground">Recent</p>
              <div className="space-y-1.5">
                {recentConversations.map((c) => (
                  <button
                    key={c.id}
                    className="flex w-full items-start gap-2.5 rounded-lg border bg-card px-3 py-2.5 text-left transition-colors hover:bg-accent"
                    onClick={() => setActiveId(c.id)}
                  >
                    <Clock className="mt-0.5 h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                    <div className="min-w-0 flex-1">
                      <p className="truncate text-sm">{c.title}</p>
                      <p className="text-label-sm text-muted-foreground">
                        {c.messages.length} message{c.messages.length !== 1 ? "s" : ""}
                      </p>
                    </div>
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    )
  }

  // --- Render ---
  const chatArea = (
    <div className="flex h-full min-h-0 flex-col overflow-hidden">
      <ChatToolbar
        isNarrow={isNarrow}
        onOpenSidebar={onOpenSidebar}
        showKB={showKB}
        onToggleKB={() => setShowKB(!showKB)}
        autoInject={autoInject}
        toggleAutoInject={toggleAutoInject}
        autoInjectThreshold={autoInjectThreshold}
        setAutoInjectThreshold={setAutoInjectThreshold}
        includePacks={includePacks}
        toggleIncludePacks={toggleIncludePacks}
        hallucinationEnabled={hallucinationEnabled}
        toggleHallucinationEnabled={toggleHallucinationEnabled}
        inlineMarkups={inlineMarkups}
        toggleInlineMarkups={toggleInlineMarkups}
        expertVerification={expertVerification}
        toggleExpertVerification={toggleExpertVerification}
        onVerifyMessage={handleVerifyMessage}
        verificationDegraded={verificationDegraded}
        verificationUnavailable={verificationUnavailable}
        feedbackLoop={feedbackLoop}
        toggleFeedbackLoop={toggleFeedbackLoop}
        memoryExtraction={memoryExtraction}
        toggleMemoryExtraction={toggleMemoryExtraction}
        showDashboard={showDashboard}
        toggleDashboard={toggleDashboard}
        ragMode={ragMode}
        setRagMode={setRagMode}
        routingMode={routingMode}
        setRoutingMode={setRoutingMode}
        cycleRoutingMode={cycleRoutingMode}
        selectedModel={selectedModel}
        onModelChange={handleModelChange}
        configuredProviders={setupStatusForDefault?.configured_providers ?? []}
        privateModeEnabled={privateModeEnabled}
        privateModeLevel={privateModeLevel}
        togglePrivateMode={togglePrivateMode}
        changePrivateModeLevel={changePrivateModeLevel}
        onNewChat={() => create(selectedModel)}
      />

      {/* Credit exhaustion banner */}
      <CreditBanner />

      {/* Dashboard metrics bar */}
      {showDashboard && (
        <ChatDashboard
          model={selectedModel}
          messages={active?.messages ?? []}
          injectedCount={kbContext.injectedContext.length}
        />
      )}

      {/* Model recommendation banner (recommend mode) */}
      {recommendation && routingMode === "recommend" && (
        <div className="flex items-center gap-2 border-b bg-muted/50 px-4 py-1.5 text-xs">
          <Zap className="h-3.5 w-3.5 text-yellow-500" />
          <span className="flex-1">{recommendation.reasoning}</span>
          <Button
            variant="ghost"
            size="sm"
            className="h-6 text-xs"
            onClick={() => {
              initSwitch(recommendation.model.id)
              dismissRec()
            }}
          >
            Switch
          </Button>
          <Button variant="ghost" size="sm" className="h-6 text-xs" onClick={dismissRec}>
            Dismiss
          </Button>
        </div>
      )}

      {/* V1b: Proactive switch banner */}
      {verificationRecBanner && (
        <div className="flex items-center gap-2 border-b bg-blue-500/10 px-4 py-1.5 text-xs">
          <Zap className="h-3.5 w-3.5 text-blue-500" />
          <span className="flex-1">{verificationRecBanner.reason}</span>
          <Button
            variant="ghost"
            size="sm"
            className="h-6 text-xs"
            onClick={() => {
              initSwitch(verificationRecBanner.model.id)
              setVerificationRecBanner(null)
            }}
          >
            Switch
          </Button>
          <Button variant="ghost" size="sm" className="h-6 text-xs" onClick={() => setVerificationRecBanner(null)}>
            Dismiss
          </Button>
        </div>
      )}

      {/* Model switch options dialog */}
      {pendingSwitch && (
        <ModelSwitchDialog
          options={pendingSwitch}
          currentModelId={selectedModel}
          onSelect={executeSwitch}
          onCancel={cancelSwitch}
        />
      )}

      {/* Summarizing indicator */}
      {isSummarizing && (
        <div className="flex items-center gap-2 border-b bg-muted/50 px-4 py-1.5 text-xs">
          <span className="h-2 w-2 animate-pulse rounded-full bg-yellow-500" />
          <span>Summarizing conversation history...</span>
        </div>
      )}

      {/* Expert verification cost indicator */}
      {expertVerification && hallucinationEnabled && (verification.phase === "extracting" || verification.phase === "verifying") && (
        <div className="flex items-center gap-2 px-3 py-1 text-label-sm text-amber-500 bg-amber-500/5 border-b border-amber-500/10">
          <ShieldCheck className="h-3 w-3" />
          Expert verification active — ~15× standard cost
        </div>
      )}

      {/* Ollama setup progress panel */}
      {ollamaSetupActive && (
        <div className="mx-4 mb-2 rounded-lg border border-teal-500/30 bg-teal-500/10 px-4 py-3">
          <div className="flex items-center gap-2 mb-2">
            <Cpu className="h-4 w-4 text-teal-400" />
            <span className="text-xs font-medium">
              {setupSteps.some(s => s.label.includes("not running")) ? "Ollama Setup Required" : "Setting up Ollama..."}
            </span>
          </div>
          <div className="space-y-1 font-mono text-label-xs text-muted-foreground">
            {setupSteps.map((step, i) => (
              <div key={i} className="flex items-center gap-1.5">
                {step.status === "done" && step.label.startsWith("\u2717") && <X className="h-3 w-3 text-red-400" />}
                {step.status === "done" && !step.label.startsWith("\u2717") && <Check className="h-3 w-3 text-green-400" />}
                {step.status === "active" && <Loader2Icon className="h-3 w-3 animate-spin" />}
                {step.status === "pending" && <span className="h-3 w-3 text-muted-foreground/30">○</span>}
                <span>{step.label}</span>
              </div>
            ))}
          </div>
          {/* Show install instructions + retry when Ollama not detected */}
          {setupSteps.some(s => s.label.includes("not running")) && (
            <div className="mt-3 space-y-2">
              <p className="text-label-sm text-muted-foreground">Open Terminal (Spotlight → &quot;Terminal&quot;), then copy &amp; paste:</p>
              {[
                { os: "macOS", cmd: "curl -fsSL https://ollama.com/install.sh | sh && open -a Ollama" },
                { os: "Linux", cmd: "curl -fsSL https://ollama.com/install.sh | sh && ollama serve" },
              ].map(({ os, cmd }) => (
                <OllamaCopyRow key={os} os={os} cmd={cmd} accent="teal" />
              ))}
              <div className="flex items-center gap-2">
                <button onClick={() => runOllamaSetup()} className="rounded-md border border-teal-500/40 px-2.5 py-1 text-label-sm font-medium text-teal-400 hover:bg-teal-500/10">
                  Retry
                </button>
                <button onClick={() => { setOllamaSetupActive(false); setOllamaDismissed(true); try { localStorage.setItem("cerid-ollama-dismissed", "1") } catch (err) { logSwallowedError(err, "localStorage.setItem", { key: "cerid-ollama-dismissed" }) } }} className="ml-auto text-label-xs text-muted-foreground hover:text-foreground">
                  Dismiss
                </button>
              </div>
            </div>
          )}
        </div>
      )}

      {/* Ollama recommendation — shown when no local stages and user has chatted */}
      {!ollamaSetupActive && ollamaLocalCount === 0 && (active?.messages?.length ?? 0) > 2 && !ollamaDismissed && (
        ollamaShowSetup ? (
          <div className="mx-4 mb-2 rounded-lg border border-yellow-500/30 bg-yellow-500/10 px-4 py-3">
            <p className="text-xs font-medium text-yellow-400">Ollama not detected</p>
            <p className="mt-1 text-label-sm text-muted-foreground">Open Terminal (Spotlight → &quot;Terminal&quot;), then copy &amp; paste:</p>
            <div className="mt-1.5 space-y-1">
              {[
                { os: "macOS", cmd: "curl -fsSL https://ollama.com/install.sh | sh && open -a Ollama" },
                { os: "Linux", cmd: "curl -fsSL https://ollama.com/install.sh | sh && ollama serve" },
              ].map(({ os, cmd }) => (
                <OllamaCopyRow key={os} os={os} cmd={cmd} accent="yellow" />
              ))}
            </div>
            <div className="mt-2 flex items-center gap-2">
              <button onClick={() => runOllamaSetup()} className="rounded-md border border-yellow-500/40 px-2.5 py-1 text-label-sm font-medium text-yellow-400 hover:bg-yellow-500/10">
                I&apos;ve installed it
              </button>
              <button
                onClick={() => { setOllamaShowSetup(false); setOllamaDismissed(true); try { localStorage.setItem("cerid-ollama-dismissed", "1") } catch (err) { logSwallowedError(err, "localStorage.setItem", { key: "cerid-ollama-dismissed" }) } }}
                className="text-label-xs text-muted-foreground hover:text-foreground"
              >
                Dismiss
              </button>
            </div>
          </div>
        ) : (
          <div className="mx-4 mb-2 rounded-lg border border-teal-500/30 bg-teal-500/10 px-4 py-2.5">
            <div className="flex items-center gap-3">
              <Cpu className="h-4 w-4 shrink-0 text-teal-400" />
              <div className="min-w-0 flex-1">
                <p className="text-xs font-medium">Speed up with local AI</p>
                <p className="text-label-sm text-muted-foreground">Enable Ollama for faster verification — runs locally, no API costs.</p>
              </div>
              <button
                onClick={() => { runOllamaSetup() }}
                className="shrink-0 rounded-md border border-teal-500/40 px-2 py-1 text-label-sm font-medium text-teal-400 hover:bg-teal-500/10"
              >
                Enable
              </button>
              <button
                onClick={() => { setOllamaDismissed(true); try { localStorage.setItem("cerid-ollama-dismissed", "1") } catch (err) { logSwallowedError(err, "localStorage.setItem", { key: "cerid-ollama-dismissed" }) } }}
                className="shrink-0 text-muted-foreground hover:text-foreground"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
        )
      )}

      {/* Messages */}
      <ChatMessages
        messages={active?.messages ?? []}
        conversationId={activeId ?? ""}
        isStreaming={isStreaming}
        selectedVerificationMsgId={selectedVerificationMsgId}
        verificationStatusForMsg={verificationStatusForMsg}
        halReport={halReport}
        inlineMarkups={inlineMarkups}
        allVerificationReports={allVerificationReports}
        onCorrect={handleCorrection}
        onToggleMarkup={toggleInlineMarkups}
        onClaimFocus={(idx) => {
          setFocusedClaimIndex(idx)
          if (isNarrow) setShowKB(true)
        }}
        onArtifactClick={(artifactId) => {
          kbContext.setSelectedArtifactId(artifactId)
          setShowKB(true)
        }}
        onSelectVerificationMsg={(msgId) => {
          setSelectedVerificationMsgId(msgId ?? null)
          setFocusedClaimIndex(null)
        }}
        onRetry={(userContent) => {
          handleSend(userContent)
          smartSuggestions.clear()
        }}
        onReVerify={handleVerifyMessage}
        onRegenerate={() => {
          void handleRegenerate()
          smartSuggestions.clear()
        }}
        onPickSuggestion={(prompt) => {
          // First-run suggestion clicked — send immediately so the user sees
          // Cerid respond right away. Alternative would be to populate the
          // input and let them edit; we pick send because the suggestions
          // are already well-formed introductory prompts.
          handleSend(prompt)
        }}
      />

      {/* Smart KB suggestions */}
      {smartSuggestions.suggestions.length > 0 && !isStreaming && (
        <div className="flex items-center gap-1.5 overflow-x-auto border-t bg-muted/30 px-4 py-1.5">
          <Sparkles className="h-3 w-3 shrink-0 text-muted-foreground" />
          {smartSuggestions.suggestions.map((s) => (
            <Badge
              key={s.artifact_id}
              variant="secondary"
              className="shrink-0 cursor-pointer text-xs hover:bg-accent gap-1.5"
              onClick={() => {
                kbContext.injectResult(s)
                smartSuggestions.dismissSuggestion(s.artifact_id)
              }}
            >
              <span
                className={cn(
                  "inline-block h-1.5 w-1.5 rounded-full",
                  s.relevance >= 0.7 ? "bg-green-500" : s.relevance >= 0.5 ? "bg-yellow-500" : "bg-orange-500",
                )}
              />
              {s.filename}
              <RelevanceBar
                relevance={s.relevance}
                among={smartSuggestions.suggestions.map((x) => x.relevance)}
                className="w-8"
              />
            </Badge>
          ))}
        </div>
      )}

      {/* Verification degraded (stream idle timeout) — distinct from the hard
          error state: the backend was alive-but-slow, results shown are
          partial, and re-verifying usually succeeds. Retry routes through the
          orchestrator's manual re-verify (manualVerifyBump). */}
      {hallucinationEnabled && verification.phase === "degraded" && (
        <div className="flex items-center gap-2 border-t bg-amber-500/10 px-4 py-1">
          <Clock className="h-3 w-3 shrink-0 text-amber-500" />
          <span className="flex-1 text-xs text-amber-700 dark:text-amber-400">
            Verification is taking longer than expected — showing partial results.
          </span>
          <Button variant="ghost" size="sm" className="h-6 text-xs" onClick={handleVerifyMessage}>
            Retry
          </Button>
        </div>
      )}

      {/* Verification status bar — in the degraded phase it renders whatever
          claims settled, marked "partial"; the amber banner above carries the
          timeout messaging and the Retry affordance. */}
      <VerificationStatusBar
        report={halReport}
        loading={halLoading}
        featureEnabled={hallucinationEnabled}
        streamPhase={verification.phase}
        verifiedCount={verification.verifiedCount}
        totalClaims={verification.totalClaims}
        extractionMethod={verification.extractionMethod}
        streamingClaims={verification.phase !== "idle" && verification.phase !== "done" ? verification.claims : undefined}
        sessionClaimsChecked={verification.sessionClaimsChecked}
        sessionEstCost={verification.sessionEstCost}
        onArtifactClick={(artifactId) => {
          kbContext.setSelectedArtifactId(artifactId)
          setShowKB(true)
        }}
        creditError={verification.creditError}
        onRetry={() => {
          retestServices().catch(() => {})
          handleVerifyMessage()
        }}
      />

      {/* Auto-route notice */}
      {autoRouteNotice && (
        <div className="flex items-center gap-1.5 border-t bg-yellow-500/10 px-4 py-1">
          <Zap className="h-3 w-3 shrink-0 text-yellow-500" />
          <span className="text-xs text-muted-foreground">{autoRouteNotice}</span>
        </div>
      )}

      {/* Model fallback notice — visible to all users */}
      {fallbackNotice && (
        <div className="flex items-center gap-1.5 border-t bg-amber-500/10 px-4 py-1">
          <AlertTriangle className="h-3 w-3 shrink-0 text-amber-500" />
          <span className="text-xs text-amber-700 dark:text-amber-400">{fallbackNotice}</span>
        </div>
      )}

      {/* Auto-inject indicator */}
      {lastAutoInjectCount > 0 && isStreaming && (
        <div className="flex items-center gap-1.5 border-t bg-primary/5 px-4 py-1">
          <Database className="h-3 w-3 shrink-0 text-primary" />
          <span className="text-xs text-muted-foreground">
            {lastAutoInjectCount} source{lastAutoInjectCount > 1 ? "s" : ""} auto-injected
          </span>
        </div>
      )}

      {/* Chat file drop dialog */}
      <UploadDialog
        files={pendingChatFiles}
        defaultDomain={null}
        onConfirm={handleChatFileUpload}
        onCancel={() => setPendingChatFiles([])}
      />

      {/* Candidates this chat proposed, for the operator to confirm on the Deck. */}
      <ChatConfirmLink conversationId={active.id} streaming={isStreaming} />

      {cloudSendNotice && <PrivateCloudNotice notice={cloudSendNotice} onChoose={resolveCloudSend} />}
      {privateSkip && !cloudSendNotice && (
        <div role="status" className="border-t bg-amber-500/10 px-4 py-1 text-xs">
          Verification skipped: Private Mode is on and {privateSkip.model} runs in the cloud ({privateSkip.provider}). Send to {privateSkip.provider} once, or press Verify, to check this answer.
        </div>
      )}

      {/* Input */}
      <ChatInput
        onSend={(content) => {
          handleSend(content)
          smartSuggestions.clear()
        }}
        onStop={stop}
        isStreaming={isStreaming}
        injectedCount={kbContext.injectedContext.length}
        injectedSources={kbContext.injectedContext.map((r) => ({
          filename: r.filename,
          domain: r.domain,
          content: r.content,
        }))}
        onInputChange={(text) => {
          smartSuggestions.debouncedSearch(text)
          if (lastAutoInjectCount > 0) resetAutoInjectCount()
        }}
        onFileDrop={handleChatFileDrop}
        onArtifactDrop={(artifact) => kbContext.injectResult(artifact)}
      />
    </div>
  )

  // Right column: vertical split — Verification (top) + KB Context (bottom)
  const rightColumn = (
    <Group orientation="vertical" className="h-full" resizeTargetMinimumSize={{ coarse: 22, fine: 5 }}>
      <Panel defaultSize={33} minSize={15}>
        <HallucinationPanel
          report={halReport}
          loading={halLoading}
          featureEnabled={hallucinationEnabled}
          conversationId={activeId ?? undefined}
          messageId={selectedVerificationMsgId ?? undefined}
          streamingClaims={verification.phase !== "idle" && verification.phase !== "done" ? verification.claims : undefined}
          verificationPhase={verification.phase}
          activityLog={verification.activityLog}
          focusedClaimIndex={focusedClaimIndex}
          onClaimFocus={setFocusedClaimIndex}
          onClose={() => setShowKB(false)}
          expertVerification={expertVerification}
          toggleExpertVerification={toggleExpertVerification}
          inlineMarkups={inlineMarkups}
          toggleInlineMarkups={toggleInlineMarkups}
          claimUpdates={claimUpdates}
          expertVerifiedClaims={expertVerifiedClaims}
          onClaimUpdate={handleClaimUpdate}
        />
      </Panel>
      <PanelSeparator className="h-1 bg-border transition-colors hover:bg-primary/20 active:bg-primary/30" />
      <Panel defaultSize={67} minSize={20}>
        {ragMode === "off" ? (
          <KBContextPanel
            {...kbContext}
            onClose={() => setShowKB(false)}
            contextSources={contextSources}
            toggleKB={() => toggleSource("kb")}
            toggleMemory={() => toggleSource("memory")}
            toggleExternal={() => toggleSource("external")}
          />
        ) : (
          <KnowledgeConsole
            {...orchestratedContext}
            toggleKB={() => toggleSource("kb")}
            toggleMemory={() => toggleSource("memory")}
            toggleExternal={() => toggleSource("external")}
            ragMode={ragMode}
            onRagModeChange={setRagMode}
            onClose={() => setShowKB(false)}
          />
        )}
      </Panel>
    </Group>
  )

  // On narrow viewports, show KB as a bottom drawer instead of split pane
  if (isNarrow) {
    return (
      <>
        {chatArea}
        <Sheet open={showKB} onOpenChange={setShowKB}>
          <SheetContent side="bottom" className="h-[70vh] flex flex-col">
            <SheetTitle className="sr-only">Knowledge Context</SheetTitle>
            <div className="min-h-0 flex-1 overflow-auto">{rightColumn}</div>
          </SheetContent>
        </Sheet>
      </>
    )
  }

  return (
    <SplitPane
      left={chatArea}
      right={rightColumn}
      showRight={showKB}
    />
  )
}

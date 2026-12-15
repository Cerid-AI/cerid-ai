// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { useState, useCallback, useEffect, useRef } from "react"
import { logSwallowedError } from "@/lib/log-swallowed"
import { fetchSettings, updateSettings, syncPreferences, fetchUserState, fetchPrivateMode, enablePrivateMode, disablePrivateMode } from "@/lib/api"
import { getTabSessionId } from "@/hooks/use-private-session-wipe"
import type { RagMode, RoutingMode, SettingsUpdate } from "@/lib/types"
import {
  CONTEXT_COMPRESSION_EVENT,
  CONTEXT_COMPRESSION_KEY,
  readContextCompression,
} from "@/lib/context-compression"

function readBool(key: string): boolean {
  try { return localStorage.getItem(key) === "true" } catch (err) { logSwallowedError(err, "localStorage.getItem", { key }); return false }
}

function readFloat(key: string, fallback: number): number {
  try {
    const v = localStorage.getItem(key)
    if (v !== null) { const n = parseFloat(v); if (!isNaN(n)) return n }
  } catch (err) { logSwallowedError(err, "localStorage.getItem", { key }) }
  return fallback
}

function readInt(key: string, fallback: number): number {
  try {
    const v = localStorage.getItem(key)
    if (v !== null) { const n = parseInt(v, 10); if (!isNaN(n)) return n }
  } catch (err) { logSwallowedError(err, "localStorage.getItem", { key }) }
  return fallback
}

function persist(key: string, value: string): void {
  try { localStorage.setItem(key, value) } catch (err) { logSwallowedError(err, "localStorage.setItem", { key }) }
}

// ── Version-vector reconciliation (audit F-7) ───────────────────────────────
// The server and each machine stamp `updatedAt` on every settings/preferences
// write.  On hydrate we compare the local stamp against the server stamp.
// A newer settings document wins per key: only keys actually stored in that
// document replace a value the user set locally. GET /settings also returns
// defaults for keys nobody saved; those must not ride along on updated_at.
// Preferences are a separate document (user/state.json) with their own stamp.

const SETTINGS_UPDATED_AT_KEY = "cerid-settings-updated-at"

// write_settings / write_preferences stamp these onto the JSON document.
// They are not operator-chosen values, so they do not count as persisted keys.
const PERSISTED_DOCUMENT_META_KEYS = new Set(["updated_at", "machine_id"])

/**
 * Keys stored in a sync document (`user/settings.json` via GET /user-state
 * `settings`, or `user/state.json` via `preferences`). Absent keys are
 * defaults filled in by GET /settings, not explicit overrides.
 */
function persistedDocumentKeys(doc: unknown): Set<string> {
  if (!doc || typeof doc !== "object") return new Set()
  const keys = new Set<string>()
  for (const key of Object.keys(doc as Record<string, unknown>)) {
    if (!PERSISTED_DOCUMENT_META_KEYS.has(key)) keys.add(key)
  }
  return keys
}

/** Read local settings revision as epoch ms. Returns 0 if unset. */
function readSettingsUpdatedAt(): number {
  try {
    const v = localStorage.getItem(SETTINGS_UPDATED_AT_KEY)
    if (v !== null) {
      const n = parseInt(v, 10)
      if (!isNaN(n) && n > 0) return n
    }
  } catch (err) { logSwallowedError(err, "localStorage.getItem", { key: SETTINGS_UPDATED_AT_KEY }) }
  return 0
}

/** Bump the local settings revision to now (call after any local write). */
function bumpSettingsUpdatedAt(): void {
  persist(SETTINGS_UPDATED_AT_KEY, String(Date.now()))
}

/** Parse an ISO-8601 or epoch-ms timestamp to epoch ms, 0 on failure. */
function parseServerUpdatedAt(v: unknown): number {
  if (typeof v === "number" && v > 0) return v
  if (typeof v === "string" && v) {
    const n = Date.parse(v)
    if (!isNaN(n)) return n
  }
  return 0
}

/** Boolean setting with localStorage persistence + server sync. */
function useSyncedToggle(
  localKey: string,
  serverKey: keyof SettingsUpdate,
): [boolean, () => void, (v: boolean, force?: boolean) => void] {
  const [value, setValue] = useState(() => readBool(localKey))

  const toggle = useCallback(() => {
    setValue((prev) => {
      const next = !prev
      persist(localKey, String(next))
      bumpSettingsUpdatedAt()
      updateSettings({ [serverKey]: next }).catch(() => { /* noop */ })
      return next
    })
  }, [localKey, serverKey])

  /**
   * Accept value from server hydration.
   *
   * First-time setup (no local value yet): always accept.
   *
   * Audit F-7: when `force=true`, this key is present in the persisted
   * server settings document and that document's `updated_at` is strictly
   * newer than the local stamp, so replace the local value. A newer
   * document stamp alone is not enough — keys the server holds only as
   * defaults must not clobber a value the user set locally. Without the
   * force path, the first local write permanently shadowed cross-machine
   * updates of keys that were actually saved.
   */
  const hydrate = useCallback((v: boolean, force: boolean = false) => {
    try {
      if (!force && localStorage.getItem(localKey) !== null) return
    } catch (err) { logSwallowedError(err, "localStorage.getItem", { key: localKey }) }
    setValue(v)
    persist(localKey, String(v))
  }, [localKey])

  return [value, toggle, hydrate]
}

export function useSettings() {
  const [feedbackLoop, toggleFeedbackLoop, hydrateFeedback] = useSyncedToggle(
    "cerid-feedback-loop", "enable_feedback_loop",
  )
  const [autoInject, toggleAutoInject, hydrateAutoInject] = useSyncedToggle(
    "cerid-auto-inject", "enable_auto_inject",
  )
  const [hallucinationEnabled, toggleHallucinationEnabled, hydrateHallucination] = useSyncedToggle(
    "cerid-hallucination-check", "enable_hallucination_check",
  )
  const [memoryExtraction, toggleMemoryExtraction, hydrateMemory] = useSyncedToggle(
    "cerid-memory-extraction", "enable_memory_extraction",
  )
  const [contextCompression, setContextCompression] = useState(readContextCompression)
  useEffect(() => {
    const onFlag = (event: Event) => {
      const detail = (event as CustomEvent<boolean>).detail
      if (typeof detail === "boolean") setContextCompression(detail)
    }
    const onStorage = (event: StorageEvent) => {
      if (event.key === CONTEXT_COMPRESSION_KEY && event.newValue !== null) {
        setContextCompression(event.newValue === "true")
      }
    }
    window.addEventListener(CONTEXT_COMPRESSION_EVENT, onFlag)
    window.addEventListener("storage", onStorage)
    return () => {
      window.removeEventListener(CONTEXT_COMPRESSION_EVENT, onFlag)
      window.removeEventListener("storage", onStorage)
    }
  }, [])

  const [showDashboard, setShowDashboard] = useState(() => readBool("cerid-show-dashboard"))
  const [routingMode, setRoutingModeState] = useState<RoutingMode>(() => {
    try {
      const v = localStorage.getItem("cerid-routing-mode")
      if (v === "manual" || v === "recommend" || v === "auto") return v
      const old = localStorage.getItem("cerid-auto-model-switch")
      if (old === "true") return "recommend"
    } catch (err) { logSwallowedError(err, "localStorage.getItem", { key: "cerid-routing-mode" }) }
    return "manual"
  })
  const [autoInjectThreshold, setAutoInjectThresholdState] = useState(() => readFloat("cerid-auto-inject-threshold", 0.15))
  // Mirrors the server's AUTO_INJECT_MAX default (src/mcp/config/settings.py) so
  // a client that never hydrates from the server still matches it.
  const [autoInjectMax, setAutoInjectMaxState] = useState(() => readInt("cerid-auto-inject-max", 3))

  const [inlineMarkups, setInlineMarkupsState] = useState(() => {
    try { const v = localStorage.getItem("cerid-inline-markups"); return v === null ? true : v === "true" } catch { return true }
  })
  const toggleInlineMarkups = useCallback(() => {
    setInlineMarkupsState((prev) => {
      const next = !prev
      persist("cerid-inline-markups", String(next))
      bumpSettingsUpdatedAt()
      syncPreferences({ inline_markups: next }).catch(() => { /* fire-and-forget */ })
      return next
    })
  }, [])

  // Include knowledge packs in chat KB retrieval (Slice 7.3). Per-query client
  // preference (default ON), persisted locally — it maps to per-query
  // exclude_packs, not a stored server setting (that's pack_relevance_weight).
  const [includePacks, setIncludePacksState] = useState(() => {
    try { return localStorage.getItem("cerid-include-packs") !== "false" } catch { return true }
  })
  const toggleIncludePacks = useCallback(() => {
    setIncludePacksState((prev) => {
      const next = !prev
      persist("cerid-include-packs", String(next))
      return next
    })
  }, [])

  const [expertVerification, setExpertVerificationState] = useState(() => readBool("cerid-expert-verification"))
  const toggleExpertVerification = useCallback(() => {
    setExpertVerificationState((prev) => {
      const next = !prev
      persist("cerid-expert-verification", String(next))
      bumpSettingsUpdatedAt()
      syncPreferences({ expert_verification: next }).catch(() => { /* fire-and-forget */ })
      return next
    })
  }, [])

  const [ragMode, setRagModeState] = useState<RagMode>(() => {
    try {
      const v = localStorage.getItem("cerid-rag-mode")
      if (v === "smart" || v === "always" || v === "off") return v
    } catch (err) { logSwallowedError(err, "localStorage.getItem", { key: "cerid-rag-mode" }) }
    return "smart"
  })

  const [costSensitivity, setCostSensitivity] = useState<"low" | "medium" | "high">(() => {
    try {
      const v = localStorage.getItem("cerid-cost-sensitivity")
      return v === "low" || v === "medium" || v === "high" ? v : "medium"
    } catch { return "medium" }
  })

  // Private Mode state
  const [privateModeEnabled, setPrivateModeEnabled] = useState(() => readBool("cerid-private-mode"))
  const [privateModeLevel, setPrivateModeLevel] = useState(() => {
    try {
      const v = localStorage.getItem("cerid-private-mode-level")
      if (v !== null) { const n = parseInt(v, 10); if (!isNaN(n) && n >= 0 && n <= 4) return n }
    } catch (err) { logSwallowedError(err, "localStorage.getItem", { key: "cerid-private-mode-level" }) }
    return 0
  })
  // The operator's floor, named only while it is what holds the enforced level
  // above the one this user asked for (multi-user mode).
  const [privateModeFloor, setPrivateModeFloor] = useState<number | null>(null)
  // WB-37: mirrors privateModeLevel so the optimistic setters below can read
  // the pre-change value to revert to on a failed server write, without
  // adding privateModeLevel to their useCallback deps (they intentionally
  // stay referentially stable, matching the rest of this file's setters).
  const privateModeLevelRef = useRef(privateModeLevel)
  useEffect(() => { privateModeLevelRef.current = privateModeLevel }, [privateModeLevel])
  // WB-38: set the instant an optimistic private-mode write starts
  // (togglePrivateMode / changePrivateModeLevel below), so the mount-time
  // hydration below can tell "the user just changed this locally, don't let
  // the in-flight GET clobber it" apart from "nothing local has touched this
  // yet, the server's answer is authoritative."
  const privateModeLocalWriteRef = useRef(false)


  // Hydrate from server on mount (non-blocking, localStorage is immediate fallback)
  const hydratedRef = useRef(false)
  useEffect(() => {
    if (hydratedRef.current) return
    hydratedRef.current = true

    // Fetch runtime settings + full user-state + private mode in parallel.
    // `fetchSettings()` is the live effective config, including defaults for
    // keys nobody saved. `fetchUserState().settings` is the persisted sync
    // document (user/settings.json): its keys, other than updated_at and
    // machine_id, are the explicit overrides, and its updated_at is the
    // cross-machine revision stamp (audit F-7). `fetchPrivateMode()` is in
    // the same batch (WB-38) but private mode does NOT use this stamp —
    // private-mode writes never advance it.
    Promise.all([
      fetchSettings().catch(() => null),
      fetchUserState().catch(() => null),
      fetchPrivateMode().catch(() => null),
    ]).then(([s, state, pm]) => {
      // ── Version-vector reconciliation ────────────────────────────────────
      // Compare local `cerid-settings-updated-at` against server
      // `settings.updated_at`. When the server document is strictly newer,
      // adopt a key only if that key is actually stored in the document.
      // A key the server holds only as a default (returned by GET /settings,
      // absent from the document) keeps the local value. When no local
      // value exists yet, still take the effective server value so a fresh
      // browser matches the server. When local is strictly newer, push
      // current local toggles back to the server.
      const serverStamp = parseServerUpdatedAt(state?.settings?.updated_at)
      const localStamp = readSettingsUpdatedAt()
      const serverWins = serverStamp > 0 && serverStamp > localStamp
      const localWins = localStamp > 0 && localStamp > serverStamp
      const persistedSettings = persistedDocumentKeys(state?.settings)
      // Local value already chosen: replace it only when this key was saved
      // on the server and that document is newer. Otherwise fill an empty
      // local slot from the effective server value (first-time hydrate).
      const adoptSetting = (serverKey: string, localKey: string): boolean => {
        const hasLocal = localStorage.getItem(localKey) !== null
        if (!hasLocal) return true
        return serverWins && persistedSettings.has(serverKey)
      }

      if (s) {
        if (s.enable_feedback_loop !== undefined) {
          hydrateFeedback(s.enable_feedback_loop, serverWins && persistedSettings.has("enable_feedback_loop"))
        }
        if (s.cost_sensitivity) {
          const v = s.cost_sensitivity as "low" | "medium" | "high"
          if (v === "low" || v === "medium" || v === "high") {
            if (adoptSetting("cost_sensitivity", "cerid-cost-sensitivity")) {
              setCostSensitivity(v)
              persist("cerid-cost-sensitivity", v)
            }
          }
        }
        if (s.enable_auto_inject !== undefined) {
          hydrateAutoInject(s.enable_auto_inject, serverWins && persistedSettings.has("enable_auto_inject"))
        }
        if (s.auto_inject_threshold !== undefined) {
          if (adoptSetting("auto_inject_threshold", "cerid-auto-inject-threshold")) {
            setAutoInjectThresholdState(s.auto_inject_threshold)
            persist("cerid-auto-inject-threshold", String(s.auto_inject_threshold))
          }
        }
        if (s.auto_inject_max !== undefined) {
          if (adoptSetting("auto_inject_max", "cerid-auto-inject-max")) {
            setAutoInjectMaxState(s.auto_inject_max)
            persist("cerid-auto-inject-max", String(s.auto_inject_max))
          }
        }
        if (s.enable_hallucination_check !== undefined) {
          hydrateHallucination(s.enable_hallucination_check, serverWins && persistedSettings.has("enable_hallucination_check"))
        }
        if (s.enable_memory_extraction !== undefined) {
          hydrateMemory(s.enable_memory_extraction, serverWins && persistedSettings.has("enable_memory_extraction"))
        }
        if (typeof s.enable_context_compression === "boolean") {
          if (adoptSetting("enable_context_compression", CONTEXT_COMPRESSION_KEY)) {
            setContextCompression(s.enable_context_compression)
            persist(CONTEXT_COMPRESSION_KEY, String(s.enable_context_compression))
          }
        }
        if (s.rag_mode && adoptSetting("rag_mode", "cerid-rag-mode")) {
          const rm = s.rag_mode as string
          if (rm === "smart" || rm === "always" || rm === "off") {
            setRagModeState(rm as RagMode)
            persist("cerid-rag-mode", rm)
          }
        }
        if (s.enable_model_router !== undefined) {
          const current = localStorage.getItem("cerid-routing-mode")
          const routerPersisted = serverWins && persistedSettings.has("enable_model_router")
          // Preserve a local routing choice (including explicit "auto", which
          // the boolean server flag cannot express) when the server stamp is
          // newer but this key was never saved. Still replace a non-"auto"
          // local choice when the server is not newer — that path predates
          // per-key reconciliation and is how an unset stamp picks up the flag.
          if (routerPersisted || current === null || (!serverWins && current !== "auto")) {
            const mode: RoutingMode = s.enable_model_router ? "recommend" : "manual"
            setRoutingModeState(mode)
            persist("cerid-routing-mode", mode)
          }
        }

        if (serverWins) {
          // This settings revision has been reconciled (explicit keys adopted,
          // defaults left local). Record the stamp so the next hydrate is a
          // no-op against the same document.
          persist(SETTINGS_UPDATED_AT_KEY, String(serverStamp))
        } else if (localWins) {
          // Push the divergent local toggle state to the server. We don't
          // need to push scalar setters (threshold/rag_mode/etc.) because
          // the write-path already bumps the timestamp — if they disagree
          // a follow-up setter call will reconcile naturally.
          const reconcile: SettingsUpdate = {}
          const pushBool = (
            localKey: string,
            serverVal: boolean | undefined,
            assign: (r: SettingsUpdate, v: boolean) => void,
          ) => {
            try {
              const stored = localStorage.getItem(localKey)
              if (stored !== null && (stored === "true") !== serverVal) {
                assign(reconcile, stored === "true")
              }
            } catch (err) { logSwallowedError(err, "localStorage.getItem", { key: localKey }) }
          }
          pushBool("cerid-feedback-loop", s.enable_feedback_loop, (r, v) => { r.enable_feedback_loop = v })
          pushBool("cerid-auto-inject", s.enable_auto_inject, (r, v) => { r.enable_auto_inject = v })
          pushBool("cerid-hallucination-check", s.enable_hallucination_check, (r, v) => { r.enable_hallucination_check = v })
          pushBool("cerid-memory-extraction", s.enable_memory_extraction, (r, v) => { r.enable_memory_extraction = v })
          if (Object.keys(reconcile).length > 0) {
            updateSettings(reconcile).catch(() => { /* best-effort */ })
          }
        }
      }

      // ── UI preferences (their own document, not settings.json) ────────
      // user/state.json is the persisted preferences document. A key present
      // there was explicitly saved. Its updated_at — not settings.json's —
      // decides whether those keys replace local values, so a settings-only
      // PATCH that bumps settings.updated_at cannot clobber routing_mode /
      // expert_verification / inline_markups. A missing local value is still
      // filled from whatever the document holds.
      const p = (state?.preferences ?? {}) as Record<string, unknown>
      const prefsStamp = parseServerUpdatedAt(p.updated_at)
      const prefsNewer = prefsStamp > 0 && prefsStamp > localStamp
      if (p.routing_mode && (prefsNewer || !localStorage.getItem("cerid-routing-mode"))) {
        const m = p.routing_mode as string
        if (m === "manual" || m === "recommend" || m === "auto") {
          setRoutingModeState(m as RoutingMode)
          persist("cerid-routing-mode", m)
        }
      }
      if (p.expert_verification !== undefined && (prefsNewer || localStorage.getItem("cerid-expert-verification") === null)) {
        const v = Boolean(p.expert_verification)
        setExpertVerificationState(v)
        persist("cerid-expert-verification", String(v))
      }
      if (p.inline_markups !== undefined && (prefsNewer || localStorage.getItem("cerid-inline-markups") === null)) {
        const v = Boolean(p.inline_markups)
        setInlineMarkupsState(v)
        persist("cerid-inline-markups", String(v))
      }

      // ── Private mode (WB-38) ────────────────────────────────────────────
      // Private mode is a single GLOBAL server flag (Redis
      // cerid:private_mode:global) — the server is authoritative, and
      // `get_private_mode_level()` now holds the last-known level rather than
      // failing open to 0 on a Redis blip, so a successful GET here is trustworthy
      // as-is. This must NOT gate on `serverWins`: that revision comes from
      // settings.json's `updated_at`, which private-mode writes (POST/DELETE
      // /settings/private-mode) never advance on either the client or the
      // server, so gating on it made this hydration a near-permanent no-op for
      // any client that hadn't also touched an unrelated setting. Instead,
      // gate only on `privateModeLocalWriteRef`: skip the overwrite solely
      // when the user just fired an optimistic local write (togglePrivateMode
      // / changePrivateModeLevel) that this same-tick GET raced ahead of.
      // `fetchPrivateMode()` throws on failure (CR-020), so `pm` is `null`
      // here when the server was unreachable — the local value is kept
      // either way in that case.
      if (pm && !privateModeLocalWriteRef.current) {
        setPrivateModeEnabled(pm.enabled)
        setPrivateModeLevel(pm.level)
        setPrivateModeFloor(pm.operatorFloor ?? null)
        persist("cerid-private-mode", String(pm.enabled))
        persist("cerid-private-mode-level", String(pm.level))
      }
    }).catch(() => { /* Server unavailable — use localStorage values */ })
  }, [hydrateFeedback, hydrateAutoInject, hydrateHallucination, hydrateMemory])

  const toggleDashboard = useCallback(() => {
    setShowDashboard((prev) => {
      const next = !prev
      persist("cerid-show-dashboard", String(next))
      return next
    })
  }, [])

  const setRoutingMode = useCallback((mode: RoutingMode) => {
    setRoutingModeState(mode)
    persist("cerid-routing-mode", mode)
    bumpSettingsUpdatedAt()
    updateSettings({ enable_model_router: mode !== "manual" }).catch(() => { /* noop */ })
    syncPreferences({ routing_mode: mode }).catch(() => { /* fire-and-forget */ })
  }, [])

  const cycleRoutingMode = useCallback(() => {
    setRoutingModeState((prev) => {
      const next: RoutingMode = prev === "manual" ? "recommend" : prev === "recommend" ? "auto" : "manual"
      persist("cerid-routing-mode", next)
      bumpSettingsUpdatedAt()
      updateSettings({ enable_model_router: next !== "manual" }).catch(() => { /* noop */ })
      syncPreferences({ routing_mode: next }).catch(() => { /* fire-and-forget */ })
      return next
    })
  }, [])

  const setAutoInjectThreshold = useCallback((value: number) => {
    setAutoInjectThresholdState(value)
    persist("cerid-auto-inject-threshold", String(value))
    bumpSettingsUpdatedAt()
    updateSettings({ auto_inject_threshold: value }).catch(() => { /* noop */ })
  }, [])

  const setAutoInjectMax = useCallback((value: number) => {
    setAutoInjectMaxState(value)
    persist("cerid-auto-inject-max", String(value))
    bumpSettingsUpdatedAt()
    updateSettings({ auto_inject_max: value }).catch(() => { /* noop */ })
  }, [])

  const setRagMode = useCallback((mode: RagMode) => {
    setRagModeState(mode)
    persist("cerid-rag-mode", mode)
    bumpSettingsUpdatedAt()
    return updateSettings({ rag_mode: mode })
  }, [])

  const updateCostSensitivity = useCallback((value: "low" | "medium" | "high") => {
    setCostSensitivity(value)
    persist("cerid-cost-sensitivity", value)
    bumpSettingsUpdatedAt()
    updateSettings({ cost_sensitivity: value }).catch(() => { /* noop */ })
  }, [])

  // WB-37: revert the optimistically-applied state + localStorage record to
  // whatever they were before the failed write, rather than leaving the UI
  // showing a private-mode state the server never actually adopted.
  const revertPrivateMode = useCallback((enabled: boolean, level: number) => {
    setPrivateModeEnabled(enabled)
    setPrivateModeLevel(level)
    persist("cerid-private-mode", String(enabled))
    persist("cerid-private-mode-level", String(level))
  }, [])

  // The server replies with the level it enforces. When an operator floor holds
  // it above the requested level, show that level (the notice and gates follow
  // it) and keep the floor to say why.
  const adoptServerLevel = useCallback((res: { level: number; operatorFloor: number | null } | undefined | void) => {
    if (!res || res.level < 0) return
    setPrivateModeFloor(res.operatorFloor ?? null)
    // No floor: the reply is the level just requested, already applied.
    if (res.operatorFloor == null) return
    setPrivateModeLevel(res.level)
    setPrivateModeEnabled(res.level > 0)
    persist("cerid-private-mode", String(res.level > 0))
    persist("cerid-private-mode-level", String(res.level))
  }, [])

  const togglePrivateMode = useCallback(() => {
    privateModeLocalWriteRef.current = true
    setPrivateModeEnabled((prev) => {
      const next = !prev
      const prevLevel = privateModeLevelRef.current
      if (next) {
        const level = 1
        setPrivateModeLevel(level)
        persist("cerid-private-mode", "true")
        persist("cerid-private-mode-level", String(level))
        enablePrivateMode(level, getTabSessionId()).then(adoptServerLevel).catch(() => { revertPrivateMode(prev, prevLevel) })
      } else {
        setPrivateModeLevel(0)
        persist("cerid-private-mode", "false")
        persist("cerid-private-mode-level", "0")
        disablePrivateMode(false).then(adoptServerLevel).catch(() => { revertPrivateMode(prev, prevLevel) })
      }
      return next
    })
  }, [revertPrivateMode, adoptServerLevel])

  const changePrivateModeLevel = useCallback((level: number) => {
    privateModeLocalWriteRef.current = true
    const prevLevel = privateModeLevelRef.current
    const prevEnabled = prevLevel > 0
    setPrivateModeLevel(level)
    setPrivateModeEnabled(level > 0)
    persist("cerid-private-mode", String(level > 0))
    persist("cerid-private-mode-level", String(level))
    if (level > 0) {
      enablePrivateMode(level, getTabSessionId()).then(adoptServerLevel).catch(() => { revertPrivateMode(prevEnabled, prevLevel) })
    } else {
      disablePrivateMode(false).then(adoptServerLevel).catch(() => { revertPrivateMode(prevEnabled, prevLevel) })
    }
  }, [revertPrivateMode, adoptServerLevel])

  return {
    feedbackLoop, toggleFeedbackLoop,
    showDashboard, toggleDashboard,
    ragMode, setRagMode,
    routingMode, setRoutingMode, cycleRoutingMode,
    autoInject, toggleAutoInject,
    autoInjectThreshold, setAutoInjectThreshold,
    autoInjectMax, setAutoInjectMax,
    includePacks, toggleIncludePacks,
    costSensitivity, updateCostSensitivity,
    hallucinationEnabled, toggleHallucinationEnabled,
    memoryExtraction, toggleMemoryExtraction,
    inlineMarkups, toggleInlineMarkups,
    expertVerification, toggleExpertVerification,
    privateModeEnabled, privateModeLevel, privateModeFloor, togglePrivateMode, changePrivateModeLevel,
    contextCompression,
  }
}

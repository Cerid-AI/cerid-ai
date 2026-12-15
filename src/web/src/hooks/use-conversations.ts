// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { useState, useCallback, useRef, useEffect, useMemo } from "react"
import type { Conversation, ChatMessage, HallucinationReport } from "@/lib/types"
import { MODELS } from "@/lib/types"
import { uuid } from "@/lib/utils"
import {
  syncConversation,
  deleteConversationSync,
  fetchSyncedConversations,
  fetchForgottenConversations,
  ConversationGoneError,
  forgetSubjects,
  restoreForget,
  ForgetHttpError,
  storeVerificationReports,
} from "@/lib/api"
import type { ForgetMode, ForgetResult, ForgetSubject } from "@/lib/api"
import { logSwallowedError } from "@/lib/log-swallowed"
import { CONVERSATIONS_FORGOTTEN_EVENT, CONVERSATIONS_RESTORED_EVENT } from "@/lib/forget-items-with-undo"

/** What became of a forget: done on the server, held back because private
 *  mode keeps everything local (the tombstone outbox sends it later), or not
 *  reachable (the tombstone outbox retries a plain move to Trash). */
export type ForgetOutcome =
  | { status: "done"; result: ForgetResult }
  | { status: "deferred" }
  | { status: "failed" }
  | { status: "refused"; message: string }

const STORAGE_KEY = "cerid-conversations"
// Delete tombstones: ids whose local delete hasn't been acked by the server.
// Persisted so a failed/remote-replica delete can't resurrect on mount (CR-092).
const TOMBSTONE_KEY = "cerid-conversation-tombstones"
// Cursor into the server's forgotten feed (GET /user-state/forgotten?since=).
// The server registry is the authority for every forget it has acknowledged;
// the tombstones above are only an outbox for deletes it has not yet seen.
const FORGOTTEN_CURSOR_KEY = "cerid-forgotten-cursor"
const MAX_CONVERSATIONS = 50
const LOCAL_DEBOUNCE_MS = 500
const SERVER_DEBOUNCE_MS = 2000

/** Read private mode flag from localStorage (avoids cross-hook coupling). */
function isPrivateModeActive(): boolean {
  try { return localStorage.getItem("cerid-private-mode") === "true" } catch { return false }
}

/** Mark a conversation private once it takes message content while private
 *  mode is on. The mark is never cleared: turning private mode off later must
 *  not let what was said under it reach storage or the server. */
function markPrivate(c: Conversation): Conversation {
  return !c.private && isPrivateModeActive() ? { ...c, private: true } : c
}

/** Append one message, naming the conversation from its first user message. */
function appendMessage(c: Conversation, message: ChatMessage): Conversation {
  const messages = [...c.messages, message]
  const title = c.messages.length === 0 && message.role === "user"
    ? message.content.slice(0, 60) + (message.content.length > 60 ? "..." : "")
    : c.title
  return markPrivate({ ...c, messages, title, updatedAt: Date.now() })
}

const VALID_MODEL_IDS = new Set(MODELS.map((m) => m.id))

/** Migrate old model IDs (missing openrouter/ prefix), validate against current MODELS list,
 *  and add archived default. Reports a conversation still embeds are handed to
 *  the server by the hook (``embeddedReports``), not migrated here. */
function migrateConversations(convos: Conversation[]): Conversation[] {
  let changed = false
  const migrated = convos.map((c) => {
    let model = c.model
    if (model && !model.startsWith("openrouter/")) {
      model = `openrouter/${model}`
      changed = true
    }
    if (model && !VALID_MODEL_IDS.has(model)) {
      model = MODELS[0].id
      changed = true
    }
    // Add archived default for pre-existing conversations
    if (c.archived === undefined) {
      c.archived = false
      changed = true
    }
    return model !== c.model ? { ...c, model } : c
  })
  if (changed) saveConversations(migrated)
  return migrated
}

/** Verification reports a conversation kept before they were stored once on the
 *  server (forget spec §6.2), by message id. The singular legacy field belonged
 *  to the last assistant message. */
function embeddedReports(c: Conversation): Record<string, HallucinationReport> {
  const legacy = c as unknown as { verificationReports?: Record<string, HallucinationReport>; verificationReport?: HallucinationReport }
  const reports = { ...(legacy.verificationReports ?? {}) }
  if (legacy.verificationReport) {
    const lastAssistant = c.messages.filter((m) => m.role === "assistant" && m.content).pop()
    if (lastAssistant && !reports[lastAssistant.id]) reports[lastAssistant.id] = legacy.verificationReport
  }
  return reports
}

/** The conversation without the embedded reports the server now holds. */
function withoutStoredReports(c: Conversation, stored: Set<string>): Conversation {
  const left = Object.fromEntries(Object.entries(embeddedReports(c)).filter(([mid]) => !stored.has(mid)))
  const rest = { ...c } as Conversation & { verificationReports?: unknown; verificationReport?: unknown }
  delete rest.verificationReports
  delete rest.verificationReport
  return Object.keys(left).length ? ({ ...rest, verificationReports: left } as Conversation) : rest
}

function loadConversations(): Conversation[] {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    const stored: Conversation[] = raw ? JSON.parse(raw) : []
    const convos = stored.filter((c) => !c.private)
    if (convos.length !== stored.length) saveConversations(convos)
    return migrateConversations(convos)
  } catch {
    return []
  }
}

function saveConversations(convos: Conversation[]) {
  try {
    const storable = convos.filter((c) => !c.private)
    localStorage.setItem(STORAGE_KEY, JSON.stringify(storable.slice(0, MAX_CONVERSATIONS)))
  } catch {
    // localStorage may be full or unavailable
  }
}

function loadTombstones(): Set<string> {
  try {
    const raw = localStorage.getItem(TOMBSTONE_KEY)
    return new Set(raw ? (JSON.parse(raw) as string[]) : [])
  } catch {
    return new Set()
  }
}

function saveTombstones(ids: Set<string>) {
  try {
    localStorage.setItem(TOMBSTONE_KEY, JSON.stringify([...ids]))
  } catch {
    // localStorage may be full or unavailable
  }
}

/** A queued server mutation for one conversation id. */
type ServerOp = { kind: "upsert"; convo: Conversation } | { kind: "delete" }

export function useConversations() {
  const [conversations, setConversations] = useState<Conversation[]>(loadConversations)
  const [activeId, setActiveId] = useState<string | null>(null)
  // A new chat is a draft until its first message. It lives beside the saved
  // list so Recent/History (which read `conversations` / `visibleConversations`)
  // never render a row, and so every save/sync path that dumps that list
  // cannot write it. `draftRef` is the synchronous copy: create() and
  // addMessage() run in the same turn, before this state re-renders.
  const [draft, setDraft] = useState<Conversation | null>(null)
  const draftRef = useRef<Conversation | null>(null)

  const active =
    (draft && draft.id === activeId ? draft : conversations.find((c) => c.id === activeId)) ?? null

  // Switching to another conversation drops an unused draft. Nothing was
  // stored, so there is no local delete and no server op.
  useEffect(() => {
    const pending = draftRef.current
    if (pending && activeId !== pending.id) {
      draftRef.current = null
      setDraft(null)
    }
  }, [activeId])

  // Set when a server sync op fails and cleared on the next success — a
  // persistent "not syncing" signal instead of the previous fire-and-forget
  // catches that swallowed failures with no visible trace (WB-46). The mount
  // merge below re-pushes on every reload, so without this a failing sync
  // just retried silently forever with no way to tell.
  const [syncFailing, setSyncFailing] = useState(false)

  // Verification tracking — persists across ChatPanel unmount/remount (lives in ConversationsContext)
  const [verifiedConversations, setVerifiedConversations] = useState<Set<string>>(() => new Set())

  const markVerified = useCallback((id: string) => {
    setVerifiedConversations((prev) => {
      if (prev.has(id)) return prev
      const next = new Set(prev)
      next.add(id)
      return next
    })
  }, [])

  const clearVerified = useCallback((id: string) => {
    setVerifiedConversations((prev) => {
      if (!prev.has(id)) return prev
      const next = new Set(prev)
      next.delete(id)
      return next
    })
  }, [])

  // ── Persistence coordinator ─────────────────────────────────────────────
  // Single owner of localStorage + server sync for every mutator. Each mutator
  // reduces to a pure state update plus `persist(next, …)`: one localStorage
  // channel and a per-id server queue. This replaces the old scatter where
  // some mutators synced and others didn't (CR-060/CR-110), a single-slot
  // server debounce dropped syncs (CR-083), a stale debounced snapshot could
  // clobber an immediate write (CR-101), and deletes left no tombstone (CR-092).

  // Delete tombstones — persisted; consulted by the mount merge so a deleted
  // conversation can't be re-added from a server replica (CR-092).
  const tombstonesRef = useRef<Set<string>>(loadTombstones())

  const addTombstone = useCallback((id: string) => {
    if (!tombstonesRef.current.has(id)) {
      tombstonesRef.current.add(id)
      saveTombstones(tombstonesRef.current)
    }
  }, [])

  const clearTombstone = useCallback((id: string) => {
    if (tombstonesRef.current.delete(id)) {
      saveTombstones(tombstonesRef.current)
    }
  }, [])

  // localStorage channel — one debounce timer. `flushLocalNow` cancels the
  // pending timer before writing, so a stale streaming snapshot can never fire
  // after (and revert) a delete/archive (CR-101). The timer always persists the
  // freshest snapshot handed to `scheduleLocal`.
  const localTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const localPendingRef = useRef<Conversation[] | null>(null)

  const flushLocalNow = useCallback((convos: Conversation[]) => {
    if (localTimerRef.current) {
      clearTimeout(localTimerRef.current)
      localTimerRef.current = null
    }
    localPendingRef.current = null
    saveConversations(convos)
  }, [])

  const scheduleLocal = useCallback((convos: Conversation[]) => {
    localPendingRef.current = convos
    if (!localTimerRef.current) {
      localTimerRef.current = setTimeout(() => {
        localTimerRef.current = null
        if (localPendingRef.current) {
          saveConversations(localPendingRef.current)
          localPendingRef.current = null
        }
      }, LOCAL_DEBOUNCE_MS)
    }
  }, [])

  // Drop conversations the server has forgotten (from the feed, or a 410 on a
  // save). The server acked the forget, so any local tombstone is done too.
  const dropLocal = useCallback((ids: Set<string>) => {
    if (ids.size === 0) return
    setConversations((prev) => {
      const next = prev.filter((c) => !ids.has(c.id))
      if (next.length === prev.length) return prev
      flushLocalNow(next)
      return next
    })
    setActiveId((currentId) => (currentId && ids.has(currentId) ? null : currentId))
    for (const id of ids) clearTombstone(id)
  }, [flushLocalNow, clearTombstone])

  const pushConversation = useCallback((convo: Conversation) => {
    syncConversation(convo)
      .then(() => setSyncFailing(false))
      .catch((err) => {
        if (err instanceof ConversationGoneError) dropLocal(new Set([err.id]))
        else setSyncFailing(true)  // mount merge re-pushes
      })
  }, [dropLocal])

  // Server channel — per-id debounced flush (a Map, not one shared slot), so a
  // second conversation syncing inside the window can't drop the first's
  // pending sync (CR-083). Private mode is resolved at flush time and applies
  // symmetrically to upserts AND deletes — private means local-only, so neither
  // leaves the browser (CR-061). Local tombstones still suppress resurrection.
  const serverTimersRef = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map())
  const serverPendingRef = useRef<Map<string, ServerOp>>(new Map())

  const flushServer = useCallback((id: string) => {
    const timer = serverTimersRef.current.get(id)
    if (timer) {
      clearTimeout(timer)
      serverTimersRef.current.delete(id)
    }
    const op = serverPendingRef.current.get(id)
    serverPendingRef.current.delete(id)
    if (!op) return
    if (isPrivateModeActive()) return  // local-only; symmetric for upsert + delete
    if (op.kind === "upsert" && op.convo.private) return
    if (op.kind === "delete") {
      deleteConversationSync(id)
        .then(() => { clearTombstone(id); setSyncFailing(false) })  // server acked → forget the tombstone
        .catch(() => setSyncFailing(true))       // keep tombstone; retried by the mount merge
    } else {
      pushConversation(op.convo)
    }
  }, [clearTombstone, pushConversation])

  const enqueueServer = useCallback((id: string, op: ServerOp, immediate = false) => {
    serverPendingRef.current.set(id, op)  // latest op per id wins
    if (immediate) {
      flushServer(id)
      return
    }
    if (!serverTimersRef.current.has(id)) {
      serverTimersRef.current.set(id, setTimeout(() => flushServer(id), SERVER_DEBOUNCE_MS))
    }
  }, [flushServer])

  // Persist a post-mutation state: localStorage (immediate for structural
  // changes, debounced for high-frequency streaming) + an optional server op.
  const persist = useCallback((
    next: Conversation[],
    opts: { convoId?: string; server?: ServerOp; streaming?: boolean; immediateServer?: boolean } = {},
  ) => {
    if (opts.streaming) scheduleLocal(next)
    else flushLocalNow(next)
    if (opts.convoId && opts.server) enqueueServer(opts.convoId, opts.server, opts.immediateServer)
  }, [scheduleLocal, flushLocalNow, enqueueServer])

  // Flush any pending local write + drain queued server ops on unmount. The
  // timer/queue Maps are created once and never reassigned, so capturing them
  // at setup is identical to reading the refs in cleanup.
  useEffect(() => {
    const serverTimers = serverTimersRef.current
    const serverPending = serverPendingRef.current
    return () => {
      if (localTimerRef.current) clearTimeout(localTimerRef.current)
      if (localPendingRef.current) saveConversations(localPendingRef.current)
      for (const timer of serverTimers.values()) clearTimeout(timer)
      if (!isPrivateModeActive()) {
        for (const [id, op] of serverPending) {
          if (op.kind === "delete") {
            deleteConversationSync(id).then(() => clearTombstone(id)).catch(() => {})
          } else if (!op.convo.private) {
            syncConversation(op.convo).catch(() => {})
          }
        }
      }
      serverTimers.clear()
      serverPending.clear()
    }
  }, [clearTombstone])

  // First message on a draft: move it into the saved list and write it once,
  // already containing that message. The server upsert is immediate, matching
  // the old create() flush, so the row exists as soon as the user has spoken.
  const promoteDraft = useCallback((promoted: Conversation) => {
    draftRef.current = null
    setDraft(null)
    // Only the idempotent local write runs inside the updater. React StrictMode
    // invokes updaters twice, and the immediate server upsert would go out twice.
    setConversations((prev) => {
      const next = [promoted, ...prev.filter((c) => c.id !== promoted.id)]
      flushLocalNow(next)
      return next
    })
    enqueueServer(promoted.id, { kind: "upsert", convo: promoted }, true)
  }, [flushLocalNow, enqueueServer])

  // True when `convoId` is the open draft. Gaining a message promotes it.
  // Every other edit (model switch included) stays in memory and writes nothing.
  const editDraft = useCallback((convoId: string, fn: (c: Conversation) => Conversation): boolean => {
    const current = draftRef.current
    if (!current || current.id !== convoId) return false
    const next = fn(current)
    if (next.messages.length > 0) promoteDraft(next)
    else {
      draftRef.current = next
      setDraft(next)
    }
    return true
  }, [promoteDraft])

  const create = useCallback((model: string) => {
    const convo: Conversation = {
      id: uuid(),
      title: "New conversation",
      messages: [],
      model,
      createdAt: Date.now(),
      updatedAt: Date.now(),
    }
    // A brand-new id can't be a deleted one; drop any stale tombstone.
    // A fresh uuid is not in the set, so this does not write storage.
    clearTombstone(convo.id)
    // Replacing an unused draft discards it. It was never stored.
    draftRef.current = convo
    setDraft(convo)
    setActiveId(convo.id)
    return convo.id
  }, [clearTombstone])

  const addMessage = useCallback((convoId: string, message: ChatMessage) => {
    if (editDraft(convoId, (c) => appendMessage(c, message))) return
    setConversations((prev) => {
      const next = prev.map((c) => (c.id === convoId ? appendMessage(c, message) : c))
      const updated = next.find((c) => c.id === convoId)
      persist(next, { convoId, server: updated ? { kind: "upsert", convo: updated } : undefined })
      return next
    })
  }, [persist, editDraft])

  const updateLastMessage = useCallback((convoId: string, content: string) => {
    const apply = (c: Conversation): Conversation => {
      const messages = [...c.messages]
      if (messages.length > 0) {
        messages[messages.length - 1] = { ...messages[messages.length - 1], content }
      }
      return markPrivate({ ...c, messages, updatedAt: Date.now() })
    }
    if (editDraft(convoId, apply)) return
    setConversations((prev) => {
      const next = prev.map((c) => (c.id === convoId ? apply(c) : c))
      const updated = next.find((c) => c.id === convoId)
      persist(next, { convoId, server: updated ? { kind: "upsert", convo: updated } : undefined, streaming: true })
      return next
    })
  }, [persist, editDraft])

  const updateLastMessageModel = useCallback((convoId: string, model: string) => {
    const apply = (c: Conversation): Conversation => {
      const messages = [...c.messages]
      const last = messages[messages.length - 1]
      if (last?.role === "assistant") {
        messages[messages.length - 1] = { ...last, model }
      }
      return { ...c, messages, updatedAt: Date.now() }
    }
    if (editDraft(convoId, apply)) return
    setConversations((prev) => {
      const next = prev.map((c) => (c.id === convoId ? apply(c) : c))
      // Route through the server too — model-fallback attribution on an aborted
      // stream was previously localStorage-only and never reached the server (CR-110).
      const updated = next.find((c) => c.id === convoId)
      persist(next, { convoId, server: updated ? { kind: "upsert", convo: updated } : undefined, streaming: true })
      return next
    })
  }, [persist, editDraft])

  const updateModel = useCallback((convoId: string, model: string) => {
    const apply = (c: Conversation): Conversation => ({ ...c, model, updatedAt: Date.now() })
    if (editDraft(convoId, apply)) return
    setConversations((prev) => {
      const next = prev.map((c) => (c.id === convoId ? apply(c) : c))
      const updated = next.find((c) => c.id === convoId)
      persist(next, { convoId, server: updated ? { kind: "upsert", convo: updated } : undefined })
      return next
    })
  }, [persist, editDraft])

  // Forget conversations (and whatever derived items the delete dialog
  // selected) through the server's forget engine. The tombstone is written
  // first, so a failed or deferred forget is still retried by the mount merge
  // as a plain move to Trash and the conversation can't resurrect (CR-092).
  const forget = useCallback(async (
    ids: string[],
    opts: { mode: ForgetMode; derived?: ForgetSubject[] },
  ): Promise<ForgetOutcome> => {
    // A draft was never stored. Drop it with no tombstone and no server call,
    // then forget whatever saved conversations were actually named.
    let targetIds = ids
    const draftId = draftRef.current?.id
    if (draftId && targetIds.includes(draftId)) {
      draftRef.current = null
      setDraft(null)
      targetIds = targetIds.filter((id) => id !== draftId)
      if (targetIds.length === 0) {
        setConversations((prev) => {
          setActiveId((current) => (
            current === draftId ? (prev.find((c) => !c.archived)?.id ?? null) : current
          ))
          return prev
        })
        return { status: "done", result: { forget_id: "", state: "trashed", receipt: null } }
      }
    }
    if (targetIds.length === 0) return { status: "failed" }
    const idSet = new Set(targetIds)
    // A save still waiting in the debounce must not land after the forget.
    for (const id of targetIds) {
      const timer = serverTimersRef.current.get(id)
      if (timer) clearTimeout(timer)
      serverTimersRef.current.delete(id)
      serverPendingRef.current.delete(id)
      addTombstone(id)
    }
    let removed: Conversation[] = []
    setConversations((prev) => {
      removed = prev.filter((c) => idSet.has(c.id))
      const next = prev.filter((c) => !idSet.has(c.id))
      flushLocalNow(next)
      setActiveId((currentId) => {
        if (!currentId || !idSet.has(currentId)) return currentId
        return next[0]?.id ?? null
      })
      return next
    })
    if (isPrivateModeActive()) return { status: "deferred" }  // CR-061: nothing leaves the browser
    try {
      const result = await forgetSubjects(
        [...targetIds.map((id) => ({ kind: "conversation" as const, id })), ...(opts.derived ?? [])],
        opts.mode,
      )
      for (const id of targetIds) clearTombstone(id)
      setSyncFailing(false)
      return { status: "done", result }
    } catch (err) {
      logSwallowedError(err, "use-conversations.forget")
      if (!(err instanceof ForgetHttpError) || err.status < 400 || err.status >= 500) {
        // Unreachable or a server failure: the tombstone stays, and the mount
        // merge retries a move to Trash.
        setSyncFailing(true)
        return { status: "failed" }
      }
      // The server refused (4xx): nothing was forgotten, so put the chats back.
      for (const id of targetIds) clearTombstone(id)
      setConversations((prev) => {
        const have = new Set(prev.map((c) => c.id))
        const next = [...removed.filter((c) => !have.has(c.id)), ...prev].sort((a, b) => b.updatedAt - a.updatedAt)
        flushLocalNow(next)
        return next
      })
      return { status: "refused", message: err instanceof Error ? err.message : String(err) }
    }
  }, [addTombstone, clearTombstone, flushLocalNow])

  // Undo a move to Trash. The server still holds the conversation, so the
  // local copy is put back as it was and nothing is pushed again.
  const restore = useCallback(async (forgetId: string, convos: Conversation[]): Promise<void> => {
    await restoreForget(forgetId)
    for (const c of convos) clearTombstone(c.id)
    setConversations((prev) => {
      const have = new Set(prev.map((c) => c.id))
      const next = [...convos.filter((c) => !have.has(c.id)), ...prev].sort((a, b) => b.updatedAt - a.updatedAt)
      flushLocalNow(next)
      return next
    })
  }, [clearTombstone, flushLocalNow])

  const remove = useCallback((convoId: string) => {
    void forget([convoId], { mode: "trash" })
  }, [forget])

  const replaceMessages = useCallback((convoId: string, newMessages: ChatMessage[]) => {
    const apply = (c: Conversation): Conversation =>
      markPrivate({ ...c, messages: newMessages, updatedAt: Date.now() })
    if (editDraft(convoId, apply)) return
    setConversations((prev) => {
      const next = prev.map((c) => (c.id === convoId ? apply(c) : c))
      const updated = next.find((c) => c.id === convoId)
      persist(next, { convoId, server: updated ? { kind: "upsert", convo: updated } : undefined })
      return next
    })
  }, [persist, editDraft])

  /** Apply a compressed history summary, preserving any messages appended after
   *  the snapshot the compression ran on (e.g. the in-flight turn). Reads the
   *  conversation's CURRENT messages atomically here, so a compression that
   *  resolves after the turn advanced replaces only the summarized prefix
   *  instead of wholesale-overwriting and wiping the live turn (CR-003). */
  const mergeCompressedHistory = useCallback(
    (convoId: string, compressed: ChatMessage[], originalCount: number) => {
      const applyMerge = (c: Conversation): Conversation | null => {
        // Skip if the list shrank below the snapshot (cleared/replaced under us)
        // — the compression is stale; don't corrupt the conversation.
        if (c.messages.length < originalCount) return null
        const tail = c.messages.slice(originalCount)
        return { ...c, messages: [...compressed, ...tail], updatedAt: Date.now() }
      }
      if (draftRef.current?.id === convoId) {
        editDraft(convoId, (c) => applyMerge(c) ?? c)
        return
      }
      setConversations((prev) => {
        const target = prev.find((c) => c.id === convoId)
        if (!target) return prev
        const merged = applyMerge(target)
        if (!merged) return prev
        const next = prev.map((c) => (c.id === convoId ? merged : c))
        persist(next, { convoId, server: { kind: "upsert", convo: merged } })
        return next
      })
    },
    [persist, editDraft],
  )

  const clearMessages = useCallback((convoId: string) => {
    const apply = (c: Conversation): Conversation => ({ ...c, messages: [], updatedAt: Date.now() })
    if (editDraft(convoId, apply)) return
    setConversations((prev) => {
      const next = prev.map((c) => (c.id === convoId ? apply(c) : c))
      const updated = next.find((c) => c.id === convoId)
      persist(next, { convoId, server: updated ? { kind: "upsert", convo: updated } : undefined })
      return next
    })
  }, [persist, editDraft])

  // Reports this browser kept inside conversations before they were stored
  // once on the server go there now, once; each conversation keeps whatever
  // the server did not take (offline, the feature off) and tries again on the
  // next load. Local only: the server copy of a conversation sheds its reports
  // when it is next written.
  useEffect(() => {
    const pending = conversations.filter((c) => !c.private && Object.keys(embeddedReports(c)).length > 0)
    if (pending.length === 0) return
    let cancelled = false
    void (async () => {
      for (const c of pending) {
        try {
          const stored = new Set(await storeVerificationReports(c.id, embeddedReports(c)))
          if (cancelled || stored.size === 0) continue
          setConversations((prev) => {
            const next = prev.map((x) => (x.id === c.id ? withoutStoredReports(x, stored) : x))
            persist(next)
            return next
          })
        } catch (err) {
          logSwallowedError(err, "conversations.storeVerificationReports", { conversationId: c.id })
        }
      }
    })()
    return () => { cancelled = true }
  // eslint-disable-next-line react-hooks/exhaustive-deps -- once, at load: the conversations as they were stored
  }, [])

  // Archive / unarchive
  const [showArchived, setShowArchived] = useState(false)

  const toggleShowArchived = useCallback(() => {
    setShowArchived((prev) => !prev)
  }, [])

  const rename = useCallback((convoId: string, newTitle: string) => {
    const apply = (c: Conversation): Conversation => ({ ...c, title: newTitle, updatedAt: Date.now() })
    if (editDraft(convoId, apply)) return
    setConversations((prev) => {
      const next = prev.map((c) => (c.id === convoId ? apply(c) : c))
      const updated = next.find((c) => c.id === convoId)
      persist(next, { convoId, server: updated ? { kind: "upsert", convo: updated } : undefined })
      return next
    })
  }, [persist, editDraft])

  const archive = useCallback((convoId: string) => {
    if (draftRef.current?.id === convoId) {
      // Archiving a draft just leaves it. The selection move drops it, and
      // nothing is written.
      setConversations((prev) => {
        setActiveId((current) => {
          if (current !== convoId) return current
          return prev.find((c) => !c.archived)?.id ?? null
        })
        return prev
      })
      return
    }
    setConversations((prev) => {
      const next = prev.map((c) =>
        c.id === convoId ? { ...c, archived: true, updatedAt: Date.now() } : c
      )
      const updated = next.find((c) => c.id === convoId)
      persist(next, { convoId, server: updated ? { kind: "upsert", convo: updated } : undefined })
      setActiveId((currentId) => {
        if (currentId !== convoId) return currentId
        const firstActive = next.find((c) => !c.archived)
        return firstActive?.id ?? null
      })
      return next
    })
  }, [persist])

  const unarchive = useCallback((convoId: string) => {
    const apply = (c: Conversation): Conversation => ({ ...c, archived: false, updatedAt: Date.now() })
    if (editDraft(convoId, apply)) return
    setConversations((prev) => {
      const next = prev.map((c) => (c.id === convoId ? apply(c) : c))
      const updated = next.find((c) => c.id === convoId)
      persist(next, { convoId, server: updated ? { kind: "upsert", convo: updated } : undefined })
      return next
    })
  }, [persist, editDraft])

  const archivedCount = useMemo(
    () => conversations.filter((c) => c.archived).length,
    [conversations],
  )

  const visibleConversations = useMemo(
    () => showArchived
      ? conversations.filter((c) => c.archived)
      : conversations.filter((c) => !c.archived),
    [conversations, showArchived],
  )

  // Bulk operations
  const bulkDelete = useCallback((ids: string[]) => {
    if (ids.length === 0) return
    void forget(ids, { mode: "trash" })
  }, [forget])

  const bulkArchive = useCallback((ids: string[]) => {
    if (ids.length === 0) return
    const idSet = new Set(ids)
    const draftId = draftRef.current?.id
    const archivingDraft = draftId !== undefined && idSet.delete(draftId)
    if (idSet.size === 0) {
      if (!archivingDraft) return
      // The only id was the draft. Leave it by moving the selection; the
      // draft effect drops it, and the saved list is not rewritten.
      setConversations((prev) => {
        setActiveId((current) => (
          current === draftId ? (prev.find((c) => !c.archived)?.id ?? null) : current
        ))
        return prev
      })
      return
    }
    setConversations((prev) => {
      const next = prev.map((c) =>
        idSet.has(c.id) ? { ...c, archived: true, updatedAt: Date.now() } : c
      )
      flushLocalNow(next)
      for (const c of next) {
        if (idSet.has(c.id)) enqueueServer(c.id, { kind: "upsert", convo: c })
      }
      setActiveId((currentId) => {
        const leavingDraft = archivingDraft && currentId === draftId
        if (!leavingDraft && (!currentId || !idSet.has(currentId))) return currentId
        const firstActive = next.find((c) => !c.archived)
        return firstActive?.id ?? null
      })
      return next
    })
  }, [flushLocalNow, enqueueServer])

  // Hydrate from server on mount — per-conversation version-vector merge
  // (audit F-7). For each ID we compare `updatedAt` on both sides:
  //   - server-only      → add to local
  //   - local-only       → push to server
  //   - server newer     → replace local record with server's
  //   - local newer      → push local record to server (existing
  //                         fire-and-forget semantics)
  //   - equal/unset      → no-op
  // A tombstoned id (locally deleted, delete not yet acked) is never re-added;
  // the delete is re-attempted instead. A tombstone is only cleared when the
  // server actually acks the delete (flushServer's success path) — NOT when a
  // fetch merely omits the id, since an empty/partial response is ambiguous and
  // would drop a still-needed tombstone, resurrecting the conversation (CR-092).
  // The server's forgotten feed is read first: those ids are dropped locally and
  // neither re-added from a server row nor pushed back.
  const serverHydratedRef = useRef(false)
  useEffect(() => {
    if (serverHydratedRef.current) return
    serverHydratedRef.current = true

    let since: string | undefined
    try { since = localStorage.getItem(FORGOTTEN_CURSOR_KEY) ?? undefined } catch { since = undefined }
    fetchForgottenConversations(since)
      .catch(() => ({ items: [], cursor: since ?? null }))
      .then((feed) => {
        const forgotten = new Set(
          feed.items.filter((i) => i.state === "trashed" || i.state === "purged").map((i) => i.id),
        )
        dropLocal(forgotten)
        if (feed.cursor) {
          try { localStorage.setItem(FORGOTTEN_CURSOR_KEY, feed.cursor) } catch { /* storage unavailable */ }
        }
        return fetchSyncedConversations().then((serverConvos) => ({ serverConvos, forgotten }))
      })
      .then(({ serverConvos, forgotten }) => {
        setConversations((local) => {
          const tombstones = tombstonesRef.current
          const byId = new Map(local.map((c) => [c.id, c] as const))
          const serverIds = new Set<string>()
          let changed = false

          for (const sc of serverConvos) {
            serverIds.add(sc.id)
            if (forgotten.has(sc.id)) continue
            if (tombstones.has(sc.id)) {
              // Deleted locally but the server still has it → re-attempt the
              // delete and do NOT resurrect the record.
              enqueueServer(sc.id, { kind: "delete" })
              continue
            }
            const existing = byId.get(sc.id)
            if (!existing) {
              byId.set(sc.id, sc)
              changed = true
              continue
            }
            const localTs = existing.updatedAt ?? 0
            const serverTs = sc.updatedAt ?? 0
            if (serverTs > localTs) {
              byId.set(sc.id, sc)
              changed = true
            } else if (localTs > serverTs && !existing.private && !isPrivateModeActive()) {
              // Local has newer changes the server never received (e.g.
              // previous syncConversation() failed). Push now.
              pushConversation(existing)
            }
          }

          // Push any local-only conversations the server is missing (never a
          // tombstoned or forgotten id — that would re-create what was deleted).
          if (!isPrivateModeActive()) {
            for (const c of local) {
              if (!c.private && !serverIds.has(c.id) && !tombstones.has(c.id) && !forgotten.has(c.id)) {
                pushConversation(c)
              }
            }
          }

          if (!changed) return local
          const merged = Array.from(byId.values())
            .sort((a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0))
            .slice(0, MAX_CONVERSATIONS)
          saveConversations(merged)
          return merged
        })
      })
      .catch(() => { /* Server unavailable */ })
  }, [enqueueServer, dropLocal, pushConversation])

  // Conversations forgotten or restored elsewhere in this tab (the forget
  // assistant in Settings → Data) leave or rejoin the list without a reload.
  useEffect(() => {
    const onForgotten = (e: Event) => dropLocal(new Set((e as CustomEvent<string[]>).detail ?? []))
    const onRestored = (e: Event) => {
      const ids = new Set((e as CustomEvent<string[]>).detail ?? [])
      if (ids.size === 0) return
      fetchSyncedConversations()
        .then((serverConvos) => {
          const back = serverConvos.filter((c) => ids.has(c.id))
          if (back.length === 0) return
          setConversations((prev) => {
            const have = new Set(prev.map((c) => c.id))
            const merged = [...back.filter((c) => !have.has(c.id)), ...prev]
              .sort((a, b) => (b.updatedAt ?? 0) - (a.updatedAt ?? 0))
              .slice(0, MAX_CONVERSATIONS)
            saveConversations(merged)
            return merged
          })
        })
        .catch(() => { /* Server unavailable: the next load brings them back */ })
    }
    window.addEventListener(CONVERSATIONS_FORGOTTEN_EVENT, onForgotten)
    window.addEventListener(CONVERSATIONS_RESTORED_EVENT, onRestored)
    return () => {
      window.removeEventListener(CONVERSATIONS_FORGOTTEN_EVENT, onForgotten)
      window.removeEventListener(CONVERSATIONS_RESTORED_EVENT, onRestored)
    }
  }, [dropLocal])

  return {
    conversations, visibleConversations, active, activeId, setActiveId,
    create, addMessage, updateLastMessage, updateLastMessageModel, updateModel, remove, rename,
    replaceMessages, mergeCompressedHistory, clearMessages,
    verifiedConversations, markVerified, clearVerified,
    archive, unarchive, showArchived, toggleShowArchived, archivedCount,
    bulkDelete, bulkArchive, forget, restore,
    syncFailing,
  }
}

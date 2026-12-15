// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { useState, useCallback, useRef, useMemo, lazy, Suspense, useEffect } from "react"
import { logSwallowedError } from "@/lib/log-swallowed"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Input } from "@/components/ui/input"
import { Button } from "@/components/ui/button"
import { Separator } from "@/components/ui/separator"
import { Badge } from "@/components/ui/badge"
import { Skeleton } from "@/components/ui/skeleton"
import { PaneError } from "@/components/ui/pane-error"
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Search, X, Loader2, AlertCircle, Upload, CheckCircle, Tag, Settings2, ArrowUpDown, ArrowDownAZ, CalendarArrowDown, Star, FileUp, Clock, CircleHelp, LayoutGrid, List, Eye, ArrowRightLeft, Trash2, FolderOpen, Copy, Library } from "lucide-react"
import { DomainBadge } from "@/components/ui/domain-badge"
import { cn } from "@/lib/utils"
import { ArtifactCard } from "./artifact-card"
import { TaxonomyTree } from "./taxonomy-tree"
import { GraphPreview } from "./graph-preview"
import { UploadDialog, type FileUploadStatus } from "./upload-dialog"
import { ImportDialog } from "./import-dialog"
import { KnowledgeLibraryDialog } from "./knowledge-library-dialog"
import { ActivityFeed } from "./ActivityFeed"
import { TagManager } from "./tag-manager"
import { TAGS_TRUSTED } from "@/lib/tag-trust"
import { DuplicateDetector } from "./duplicate-detector"
import { ForgetSelectionBar, PassageSelectList } from "./forget-selection"
import { useForgetItemsFlow } from "@/hooks/use-forget-items-flow"
import { documentSubjects, groupByDocument, useForgetSelection } from "@/hooks/use-forget-selection"
import { fetchAllArtifacts, fetchAllTags, queryKB, uploadFile, recategorizeArtifact, updateArtifactTags, reIngestArtifact } from "@/lib/api"
import type { TagsPage } from "@/lib/api"
import { ARTIFACTS_QUERY_KEY, invalidateKnowledgeCounts } from "@/lib/invalidate-knowledge-counts"
import { notifyError } from "@/lib/query-client"
import { useKBInjection } from "@/contexts/kb-injection-context"
import { useNavigation } from "@/contexts/navigation-context"
import { useDragDrop } from "@/hooks/use-drag-drop"
import type { KBQueryResult, Artifact } from "@/lib/types"

const ArtifactPreview = lazy(() => import("./artifact-preview"))

/** Drop `?artifact=` once the preview it opened is dismissed. Left in place it
    would re-open on the next navigation that bumps navVersion, for reasons the
    user could not connect to anything they did. */
function clearArtifactParam(): void {
  if (typeof window === "undefined") return
  const params = new URLSearchParams(window.location.search)
  if (!params.has("artifact")) return
  params.delete("artifact")
  const next = params.toString()
  window.history.replaceState(
    {},
    "",
    `${window.location.pathname}${next ? `?${next}` : ""}${window.location.hash}`,
  )
}

const UPLOAD_STATUS_RESET_MS = 4000
const PAGE_SIZE = 50

const CLIENT_SOURCE_OPTIONS = [
  { value: "all", label: "All sources" },
  { value: "gui", label: "Personal" },
  { value: "trading-agent", label: "Trading Agent" },
  { value: "external", label: "External" },
] as const

const DATE_FILTER_OPTIONS = [
  { value: "all", label: "All time" },
  { value: "7", label: "Last 7 days" },
  { value: "30", label: "Last 30 days" },
  { value: "90", label: "Last 90 days" },
] as const

function parseJsonArray(json: string | undefined): string[] {
  if (!json) return []
  try {
    const arr = JSON.parse(json)
    return Array.isArray(arr) ? arr.filter((s): s is string => typeof s === "string" && s.trim().length > 0) : []
  } catch { return [] }
}

function artifactToResult(a: Artifact): KBQueryResult & { chunk_count?: number; source_type?: string; client_source?: string } {
  let tags: string[]
  if (a.tags && a.tags.length > 0) {
    tags = a.tags
  } else {
    // Fallback: derive display tags from NLP keywords. Keywords are often
    // stemmed or partial tokens (e.g. "invest", "portfol"), so we filter to
    // full words >= 4 chars, title-case them, limit to 3, and prefix with
    // "~" so the renderer can style them as auto-generated.
    tags = parseJsonArray(a.keywords)
      .filter((kw) => kw.length >= 4 && /^[a-zA-Z]+$/.test(kw))
      .slice(0, 3)
      .map((kw) => `~${kw.charAt(0).toUpperCase()}${kw.slice(1).toLowerCase()}`)
  }

  return {
    content: a.summary || "",
    relevance: 0,
    artifact_id: a.id,
    filename: a.filename,
    domain: a.domain,
    sub_category: a.sub_category,
    tags,
    chunk_index: 0,
    collection: `domain_${a.domain}`,
    ingested_at: a.ingested_at,
    quality_score: a.quality_score,
    chunk_count: a.chunk_count,
    source_type: a.source_type as "kb" | "memory" | "external" | undefined,
    client_source: a.client_source,
  }
}

/** Deduplicate search results by artifact_id, keeping the highest-relevance chunk. */
function deduplicateByArtifact(results: KBQueryResult[]): KBQueryResult[] {
  const best = new Map<string, KBQueryResult>()
  for (const r of results) {
    const existing = best.get(r.artifact_id)
    if (!existing || r.relevance > existing.relevance) {
      best.set(r.artifact_id, r)
    }
  }
  return [...best.values()]
}

/** Calculate ISO date string for N days ago. */
function daysAgoISO(days: number): string {
  const d = new Date()
  d.setDate(d.getDate() - days)
  return d.toISOString()
}

/** Collapsible recent uploads list — shows 4 by default, expandable. */
function RecentUploads({ entries }: { entries: Array<{ name: string; time: number; status: "success" | "error" }> }) {
  const [expanded, setExpanded] = useState(false)
  const visible = expanded ? entries : entries.slice(0, 4)
  const hiddenCount = entries.length - 4

  return (
    <div className="space-y-0.5">
      <div className="flex items-center gap-1">
        <Clock className="h-2.5 w-2.5 text-muted-foreground" />
        <span className="text-label-xs text-muted-foreground font-medium">Recent uploads</span>
      </div>
      <div className={cn("space-y-0.5 overflow-y-auto", expanded && "max-h-32")}>
        {visible.map((entry) => (
          <div key={`${entry.name}-${entry.time}`} className="flex items-center gap-1.5 text-label-xs">
            {entry.status === "success" ? (
              <CheckCircle className="h-2.5 w-2.5 shrink-0 text-green-500" />
            ) : (
              <AlertCircle className="h-2.5 w-2.5 shrink-0 text-destructive" />
            )}
            <span className="min-w-0 truncate text-muted-foreground">{entry.name}</span>
            <span className="ml-auto shrink-0 text-muted-foreground">
              {new Date(entry.time).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
            </span>
          </div>
        ))}
      </div>
      {hiddenCount > 0 && !expanded && (
        <button
          className="text-label-xs text-muted-foreground hover:text-foreground transition-colors"
          onClick={() => setExpanded(true)}
        >
          Show {hiddenCount} more
        </button>
      )}
      {expanded && entries.length > 4 && (
        <button
          className="text-label-xs text-muted-foreground hover:text-foreground transition-colors"
          onClick={() => setExpanded(false)}
        >
          Show less
        </button>
      )}
    </div>
  )
}

export function KnowledgePane() {
  const { injectResult, injectedContext } = useKBInjection()
  const [searchInput, setSearchInput] = useState("")
  const [activeSearch, setActiveSearch] = useState("")
  const [taxonomyFilter, setTaxonomyFilter] = useState<{ domain: string | null; subCategory: string | null }>({
    domain: null,
    subCategory: null,
  })
  const [selectedArtifactId, setSelectedArtifactId] = useState<string | null>(null)
  const [activeTag, setActiveTag] = useState<string | null>(null)
  const [sortBy, setSortBy] = useState<"relevance" | "quality" | "date" | "name">("relevance")
  const [previewArtifactId, setPreviewArtifactId] = useState<string | null>(null)
  const [tagManagerOpen, setTagManagerOpen] = useState(false)
  // `?artifact=` — written by goTo("knowledge", { artifact }) and, at mount, by
  // whatever the app was launched with. This is what turns a cerid://kb/<id>
  // Spotlight result into the artifact rather than just a raised window.
  // navVersion covers the same-pane case: navigating to knowledge while already
  // on knowledge changes no state React would otherwise re-render for.
  const { navVersion } = useNavigation()
  useEffect(() => {
    if (typeof window === "undefined") return
    const id = new URLSearchParams(window.location.search).get("artifact")
    if (id) setPreviewArtifactId(id)
  }, [navVersion])
  const [tagBrowseMode, setTagBrowseMode] = useState(false)
  const [uploadStatus, setUploadStatus] = useState<"idle" | "uploading" | "success" | "error">("idle")
  const [uploadMessage, setUploadMessage] = useState("")
  const [pendingFiles, setPendingFiles] = useState<File[]>([])
  const [showImportDialog, setShowImportDialog] = useState(false)
  const [showDuplicates, setShowDuplicates] = useState(false)
  const [showKnowledgeLibrary, setShowKnowledgeLibrary] = useState(false)
  const [ingestionLog, setIngestionLog] = useState<Array<{ name: string; time: number; status: "success" | "error" }>>([])
  const [fileStatuses, setFileStatuses] = useState<FileUploadStatus[]>([])
  const [uploadingFiles, setUploadingFiles] = useState(false)
  const [clientSource, setClientSource] = useState("gui")
  const [dateFilter, setDateFilter] = useState("all")
  const [displayLimit, setDisplayLimit] = useState(PAGE_SIZE)
  const [viewMode, setViewMode] = useState<"grid" | "list">(() => {
    try { return (localStorage.getItem("cerid-kb-view") as "grid" | "list") ?? "grid" } catch { return "grid" }
  })
  const { isDragOver, dragHandlers } = useDragDrop(setPendingFiles)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const queryClient = useQueryClient()

  const toggleView = (mode: "grid" | "list") => {
    setViewMode(mode)
    try { localStorage.setItem("cerid-kb-view", mode) } catch (err) { logSwallowedError(err, "localStorage.setItem", { key: "cerid-kb-view" }) }
  }

  // Load ingestion log from sessionStorage on mount
  useEffect(() => {
    try {
      const stored = sessionStorage.getItem("cerid-ingestion-log")
      // eslint-disable-next-line react-hooks/set-state-in-effect -- intentional setState driven by external state (streaming / fetch / subscription); behavior validated in tests
      if (stored) setIngestionLog(JSON.parse(stored))
    } catch (err) { logSwallowedError(err, "sessionStorage.getItem", { key: "cerid-ingestion-log" }) }
  }, [])

  // Reset pagination when filters change
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- intentional setState driven by external state (streaming / fetch / subscription); behavior validated in tests
    setDisplayLimit(PAGE_SIZE)
  }, [taxonomyFilter.domain, taxonomyFilter.subCategory, clientSource, dateFilter, activeSearch, activeTag])

  // Persist ingestion log to sessionStorage
  const addToIngestionLog = useCallback((name: string, status: "success" | "error") => {
    setIngestionLog((prev) => {
      const next = [{ name, time: Date.now(), status }, ...prev].slice(0, 10)
      try { sessionStorage.setItem("cerid-ingestion-log", JSON.stringify(next)) } catch (err) { logSwallowedError(err, "sessionStorage.setItem", { key: "cerid-ingestion-log" }) }
      return next
    })
  }, [])

  const activeDomain = taxonomyFilter.domain

  const handleFileUpload = useCallback(async (
    file: File,
    options?: { domain?: string; categorize_mode?: string },
  ) => {
    setUploadStatus("uploading")
    setUploadMessage("")
    try {
      const domain = options?.domain ?? activeDomain ?? undefined
      const categorize_mode = options?.categorize_mode
      const result = await uploadFile(file, { domain, categorizeMode: categorize_mode })
      setUploadStatus("success")
      setUploadMessage(`${result.filename} ingested (${result.chunks} chunks)`)
      addToIngestionLog(result.filename ?? file.name, "success")
      invalidateKnowledgeCounts(queryClient)
      setTimeout(() => setUploadStatus("idle"), UPLOAD_STATUS_RESET_MS)
    } catch (err) {
      setUploadStatus("error")
      setUploadMessage(err instanceof Error ? err.message : "Upload failed")
      addToIngestionLog(file.name, "error")
      setTimeout(() => setUploadStatus("idle"), UPLOAD_STATUS_RESET_MS)
    }
  }, [activeDomain, queryClient, addToIngestionLog])

  const handleUploadConfirm = useCallback(async (
    options: { domain?: string; categorize_mode?: string },
  ) => {
    const files = [...pendingFiles]
    // Keep dialog open — don't clear pendingFiles until all uploads finish
    setUploadingFiles(true)
    setUploadStatus("uploading")
    setUploadMessage(`Uploaded 0 of ${files.length}…`)
    // Initialize per-file statuses to "uploading"
    setFileStatuses(files.map(() => "uploading" as FileUploadStatus))
    let completed = 0
    try {
      const results = await Promise.allSettled(
        files.map(async (file, idx) => {
          const domain = options.domain ?? activeDomain ?? undefined
          const categorize_mode = options.categorize_mode
          try {
            const result = await uploadFile(file, { domain, categorizeMode: categorize_mode })
            setFileStatuses((prev) => {
              const next = [...prev]
              next[idx] = "success"
              return next
            })
            return result
          } catch (err) {
            setFileStatuses((prev) => {
              const next = [...prev]
              next[idx] = "error"
              return next
            })
            throw err
          } finally {
            completed++
            if (completed < files.length) {
              setUploadMessage(`Uploaded ${completed} of ${files.length}…`)
            }
          }
        }),
      )
      const succeeded = results.filter((r) => r.status === "fulfilled").length
      const failed = results.filter((r) => r.status === "rejected").length
      // Log each file result
      results.forEach((r, i) => {
        addToIngestionLog(files[i]?.name ?? "unknown", r.status === "fulfilled" ? "success" : "error")
      })
      if (failed === 0) {
        setUploadStatus("success")
        setUploadMessage(`${succeeded} file${succeeded !== 1 ? "s" : ""} ingested successfully`)
      } else {
        setUploadStatus(succeeded > 0 ? "success" : "error")
        setUploadMessage(`${succeeded} succeeded, ${failed} failed`)
      }
      invalidateKnowledgeCounts(queryClient)
      // Keep dialog visible briefly so user sees final statuses, then dismiss
      setTimeout(() => {
        setPendingFiles([])
        setFileStatuses([])
        setUploadingFiles(false)
        setUploadStatus("idle")
      }, UPLOAD_STATUS_RESET_MS)
    } catch (err) {
      setUploadStatus("error")
      setUploadMessage(err instanceof Error ? err.message : "Upload failed")
      setTimeout(() => {
        setPendingFiles([])
        setFileStatuses([])
        setUploadingFiles(false)
        setUploadStatus("idle")
      }, UPLOAD_STATUS_RESET_MS)
    }
  }, [pendingFiles, activeDomain, queryClient, addToIngestionLog])

  const {
    data: artifactsResult,
    isLoading: browsing,
    isError: browseError,
    error: browseErrorDetail,
    refetch: refetchArtifacts,
  } = useQuery({
    queryKey: [...ARTIFACTS_QUERY_KEY, activeDomain ?? "all", taxonomyFilter.subCategory ?? "all", activeTag ?? "all"],
    // WB-24: page through the backend via offset instead of a single
    // hardcoded limit=200 fetch, which silently capped the Library pane and
    // made "Showing 200 of 200" a lie whenever more than 200 existed.
    // WB-27: forward the active tag to the server-side `tag` filter
    // (artifacts.py) instead of filtering the fetched page client-side —
    // the client-side filter matched against each artifact's own `tags`
    // field, which is empty for artifacts whose only display tags are
    // derived keyword fallbacks, and silently dropped them from the result.
    queryFn: () =>
      fetchAllArtifacts(activeDomain ?? undefined, taxonomyFilter.subCategory ?? undefined, 200, 5000, activeTag ?? undefined),
    enabled: !activeSearch,
    staleTime: 30_000,
    retry: 1,
  })
  const artifacts = artifactsResult?.artifacts

  const {
    data: searchResults,
    isLoading: searching,
    isError: searchError,
    error: searchErrorDetail,
    refetch: refetchSearch,
  } = useQuery({
    // WB-25: topK tracks displayLimit so the existing "Load more" affordance
    // can widen the rerank window instead of being silently stuck at the
    // default topK=10 — which made the reported count read as if it were
    // the true match count rather than a fixed 10-item window.
    queryKey: ["kb-search", activeSearch, activeDomain ?? "all", displayLimit],
    queryFn: () =>
      queryKB(activeSearch, activeDomain ? [activeDomain] : undefined, displayLimit),
    enabled: !!activeSearch && activeSearch.length > 2,
    staleTime: 60_000,
    retry: 1,
  })

  const isLoading = activeSearch ? searching : browsing
  const isError = activeSearch ? searchError : browseError
  const errorDetail = activeSearch ? searchErrorDetail : browseErrorDetail
  const refetch = activeSearch ? refetchSearch : refetchArtifacts

  // E1 R3 / CR-010 tail: post-rerank relevance is an ordinal cross-encoder
  // sigmoid — an absolute floor (was 0.35) emptied the Library-tab pane on the
  // same class of hits CR-010 removed elsewhere. Keep ranking order; no floor.
  const allResults: KBQueryResult[] = activeSearch
    ? deduplicateByArtifact(searchResults?.results ?? [])
    : (artifacts ?? [])
        .filter((a) => !activeDomain || a.domain === activeDomain)
        .filter((a) => !taxonomyFilter.subCategory || a.sub_category === taxonomyFilter.subCategory)
        .map(artifactToResult)

  // Apply client source filter (browsing mode only — search results come pre-filtered)
  const sourceFiltered = useMemo(() => {
    if (activeSearch || clientSource === "all") return allResults
    if (clientSource === "external") {
      return allResults.filter((r) => (r as ReturnType<typeof artifactToResult>).source_type === "external")
    }
    // For named client sources (e.g. "gui", "trading-agent"), match client_source field;
    // results without a client_source and without external source_type are treated as "gui" (Personal).
    return allResults.filter((r) => {
      const cs = (r as ReturnType<typeof artifactToResult>).client_source
      if (cs) return cs === clientSource
      // No explicit client_source and not external → treat as "gui"
      return clientSource === "gui" && (r as ReturnType<typeof artifactToResult>).source_type !== "external"
    })
  }, [allResults, clientSource, activeSearch])

  // Apply date filter
  const dateFiltered = useMemo(() => {
    if (dateFilter === "all") return sourceFiltered
    const cutoff = daysAgoISO(Number(dateFilter))
    return sourceFiltered.filter((r) => {
      if (!r.ingested_at) return true
      return r.ingested_at >= cutoff
    })
  }, [sourceFiltered, dateFilter])

  // Compute artifact counts per domain for the taxonomy tree
  const domainCounts = useMemo(() => {
    if (activeSearch || !artifacts) return new Map<string, number>()
    const counts = new Map<string, number>()
    for (const a of artifacts) {
      counts.set(a.domain, (counts.get(a.domain) ?? 0) + 1)
    }
    return counts
  }, [artifacts, activeSearch])

  const domainList = useMemo(() => [...domainCounts.keys()].sort(), [domainCounts])

  const handleRecategorize = useCallback(async (artifactId: string, newDomain: string) => {
    try {
      await recategorizeArtifact(artifactId, newDomain)
      queryClient.invalidateQueries({ queryKey: ["artifacts"] })
      queryClient.invalidateQueries({ queryKey: ["taxonomy"] })
    } catch (err) {
      notifyError(err, { op: "artifact.recategorize", artifactId })
    }
  }, [queryClient])

  const selection = useForgetSelection()
  const { setActive: setSelecting, clear: clearSelection } = selection
  useEffect(() => { clearSelection() }, [activeSearch, clearSelection])
  const forgetFlow = useForgetItemsFlow(useCallback(() => setSelecting(false), [setSelecting]))
  const { start: startForget } = forgetFlow

  const handleDelete = useCallback((artifactId: string) => {
    startForget([{ kind: "artifact", id: artifactId }])
  }, [startForget])

  const handleUpdateTags = useCallback(async (artifactId: string, tags: string[]) => {
    try {
      await updateArtifactTags(artifactId, tags)
      queryClient.invalidateQueries({ queryKey: ["artifacts"] })
      queryClient.invalidateQueries({ queryKey: ["kb-search"] })
    } catch (err) {
      notifyError(err, { op: "artifact.updateTags", artifactId })
    }
  }, [queryClient])

  const handleReIngest = useCallback(async (artifactId: string) => {
    try {
      await reIngestArtifact(artifactId)
      queryClient.invalidateQueries({ queryKey: ["artifacts"] })
    } catch (err) {
      notifyError(err, { op: "artifact.reIngest", artifactId })
    }
  }, [queryClient])

  // WB-27: tag chips and the "All (N)" count must reflect the KB-wide
  // usage_count from GET /tags, not a count derived from the capped
  // browse/search page — a tag used across hundreds of artifacts should not
  // read "(3)" just because only 3 of its holders landed on the current page.
  // Shares its query key with TagManager's own fetchAllTags query so opening
  // that dialog doesn't duplicate the round trip.
  const { data: allTagsPage } = useQuery({
    queryKey: ["all-tags"],
    queryFn: (): Promise<TagsPage> => fetchAllTags(),
    staleTime: 30_000,
  })

  const availableTags = useMemo<Array<[string, number]>>(
    () => (allTagsPage?.tags ?? []).map((t) => [t.name, t.usage_count]),
    [allTagsPage],
  )

  const displayedTags = tagBrowseMode ? availableTags : availableTags.slice(0, 12)

  // WB-27: browse mode sends `tag` to the server (fetchAllArtifacts above),
  // which already filters the artifact set — re-filtering here on each
  // artifact's own `tags` field would wrongly drop matches whose display
  // tags are derived keyword fallbacks rather than real tags. Search mode's
  // window is small enough that filtering client-side is fine and avoids a
  // second round trip.
  const filteredByTag = activeTag && activeSearch
    ? dateFiltered.filter((r) => r.tags?.includes(activeTag))
    : dateFiltered

  const results = useMemo(() => {
    const sorted = [...filteredByTag]
    switch (sortBy) {
      case "quality":
        sorted.sort((a, b) => (b.quality_score ?? 0) - (a.quality_score ?? 0))
        break
      case "date":
        sorted.sort((a, b) => {
          const da = a.ingested_at ? new Date(a.ingested_at).getTime() : 0
          const db = b.ingested_at ? new Date(b.ingested_at).getTime() : 0
          return db - da
        })
        break
      case "name":
        sorted.sort((a, b) => (a.filename ?? "").localeCompare(b.filename ?? ""))
        break
      case "relevance":
      default:
        // Search results already sorted by relevance; browse mode by name
        if (!activeSearch) sorted.sort((a, b) => (a.filename ?? "").localeCompare(b.filename ?? ""))
        break
    }
    return sorted
  }, [filteredByTag, sortBy, activeSearch])

  // WB-25: the backend has no true-total signal for search (total_results is
  // just len(results), i.e. the window size) — when the raw fetched window
  // comes back exactly as large as what was asked for, more matches may
  // still exist beyond it, so "Load more" must stay offered and the count
  // must not be presented as if it were the total.
  const searchWindowFull = !!activeSearch && (searchResults?.results?.length ?? 0) >= displayLimit

  // Pagination
  const totalCount = results.length
  const paginatedResults = results.slice(0, displayLimit)
  const relevanceScores = results.map((r) => r.relevance)
  const hasMore = activeSearch ? searchWindowFull : displayLimit < totalCount

  // Selection mode lists every passage search returned for the documents on
  // screen (the cards show only each document's best one), in card order.
  const rawSearchResults = searchResults?.results
  const selectableResults = useMemo(() => {
    if (!activeSearch) return paginatedResults
    const order = new Map(paginatedResults.map((r, i) => [r.artifact_id, i]))
    return (rawSearchResults ?? [])
      .filter((r) => order.has(r.artifact_id))
      .sort((a, b) => (order.get(a.artifact_id) ?? 0) - (order.get(b.artifact_id) ?? 0))
  }, [activeSearch, paginatedResults, rawSearchResults])
  const selectableDocuments = useMemo(
    () => documentSubjects(groupByDocument(selectableResults)), [selectableResults],
  )
  // UX-28: name the scope the count describes. An unlabeled "Showing 50 of
  // 94 artifacts" beside a corpus-wide hero count ("744 artifacts") read as
  // a contradiction; the 94 was a filtered subset all along.
  //
  // F375: the taxonomy scope alone was not the whole scope. The source
  // dropdown defaults to "Personal" and the date dropdown to "All time", so
  // the pane opens with a filter already narrowing the list and nothing in
  // the label saying so -- which is how "Showing 50 of 220 artifacts" came to
  // sit under a hero reading "1,006 ARTIFACTS" with, apparently, no filter.
  const scopeParts = [
    activeDomain,
    taxonomyFilter.subCategory,
    activeTag ? `#${activeTag}` : null,
  ].filter((p): p is string => !!p)
  const sourceLabel =
    clientSource === "all"
      ? null
      : CLIENT_SOURCE_OPTIONS.find((o) => o.value === clientSource)?.label ?? clientSource
  const dateLabel =
    dateFilter === "all"
      ? null
      : DATE_FILTER_OPTIONS.find((o) => o.value === dateFilter)?.label ?? `last ${dateFilter} days`
  const scopeClauses = [
    scopeParts.length > 0 ? `in ${scopeParts.join(" › ")}` : null,
    sourceLabel ? `from ${sourceLabel}` : null,
    dateLabel ? `within ${dateLabel}` : null,
  ].filter((p): p is string => !!p)
  const scopeLabel = scopeClauses.length > 0 ? ` ${scopeClauses.join(", ")}` : ""
  // The backend's own total for the browse query was fetched and thrown away,
  // leaving the count derived from the post-filter array. Name it when it
  // disagrees, so the difference between what is shown and what the library
  // holds has a stated reason instead of looking like loss.
  //
  // libraryTotal is GET /artifacts X-Total-Count for the current domain,
  // subcategory, and tag (human-named rows that belong to a domain, excluding
  // forgotten ones). totalCount is that page after the source and date
  // filters. The header's artifact-node count is a third population.
  const libraryTotal = artifactsResult?.total ?? 0
  const libraryNote =
    !activeSearch && libraryTotal > totalCount
      ? ` · ${libraryTotal} in the library (backend total for this domain, subcategory, and tag)`
      : ""
  const countTitle = activeSearch
    ? "Matches in the current search window. Not the count of every artifact node."
    : "On screen: rows after the source and date filters, of the rows loaded for this view. The library total is the backend count for this domain, subcategory, and tag, excluding machine-named and forgotten artifacts. The header counts every artifact node."
  const showingLabel = activeSearch
    ? `Showing ${totalCount}${searchWindowFull ? "+" : ""} results${scopeLabel}`
    : `Showing ${paginatedResults.length} of ${totalCount} artifacts${scopeLabel}${libraryNote}`

  const executeSearch = useCallback(() => {
    if (searchInput.trim().length > 2) {
      setActiveSearch(searchInput.trim())
    }
  }, [searchInput])

  const clearSearch = useCallback(() => {
    setSearchInput("")
    setActiveSearch("")
  }, [])

  return (
    <div
      className="relative flex h-full min-h-0 min-w-0 flex-col overflow-hidden"
      {...dragHandlers}
    >
      {/* Drag overlay */}
      {isDragOver && (
        <div className="pointer-events-none absolute inset-0 z-50 flex items-center justify-center rounded-lg border-2 border-dashed border-primary bg-primary/10">
          <div className="flex flex-col items-center gap-2 text-primary">
            <Upload className="h-8 w-8" />
            <span className="text-sm font-medium">Drop files to ingest</span>
          </div>
        </div>
      )}
      {/* Header */}
      <div className="border-b px-4 py-3">
        <div className="flex items-center justify-between">
          <h2 className="text-lg font-semibold">Knowledge Base</h2>
          <input
            ref={fileInputRef}
            type="file"
            multiple
            className="sr-only"
            aria-label="Upload files"
            onChange={(e) => {
              const files = e.target.files
              if (files && files.length > 0) {
                if (files.length === 1) {
                  handleFileUpload(files[0])
                } else {
                  setPendingFiles([...files])
                }
              }
              e.target.value = ""
            }}
          />
        </div>
        <p className="text-xs text-muted-foreground" title={countTitle}>
          {activeSearch
            ? `${results.length}${searchWindowFull ? "+" : ""} results for "${activeSearch}"`
            : showingLabel}
          {taxonomyFilter.subCategory && (
            <span className="ml-1 text-primary">
              in {taxonomyFilter.subCategory}
            </span>
          )}
        </p>
        {uploadStatus !== "idle" && (
          <div className={`mt-1 flex items-center gap-1 text-xs ${uploadStatus === "error" ? "text-destructive" : uploadStatus === "success" ? "text-green-500" : "text-muted-foreground"}`}>
            {uploadStatus === "success" && <CheckCircle className="h-3 w-3" />}
            {uploadStatus === "error" && <AlertCircle className="h-3 w-3" />}
            {uploadStatus === "uploading" && <Loader2 className="h-3 w-3 animate-spin" />}
            {uploadMessage}
          </div>
        )}
      </div>

      {/* Import Folder Dialog */}
      {showImportDialog && (
        <ImportDialog onClose={() => { setShowImportDialog(false); refetch() }} />
      )}

      {/* Knowledge Library — optional baseline packs */}
      <KnowledgeLibraryDialog
        open={showKnowledgeLibrary}
        onOpenChange={(next) => {
          setShowKnowledgeLibrary(next)
          if (!next) refetch()
        }}
        onPackInstalled={() => {
          // F-05-01: pack artifacts land outside the default "Personal"
          // namespace, so a user who just installed one sees no new content
          // until they manually flip the source dropdown. Broaden the filter
          // automatically and clear any taxonomy / search / tag narrowing
          // that would still hide the just-arrived rows.
          setClientSource("all")
          setTaxonomyFilter({ domain: null, subCategory: null })
          setActiveTag(null)
          setActiveSearch("")
          setSearchInput("")
        }}
      />

      {/* Add to Knowledge — prominent drop zone + actions (SR4) */}
      <div className="space-y-2 border-b px-4 py-3">
        <div
          className="group flex flex-col items-center justify-center gap-2 rounded-lg border-2 border-dashed border-muted-foreground/30 bg-muted/20 px-4 py-5 text-center transition-colors hover:border-primary/50 hover:bg-primary/5 cursor-pointer"
          onClick={() => fileInputRef.current?.click()}
          role="button"
          tabIndex={0}
          aria-label="Add files to your knowledge base"
          onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileInputRef.current?.click() } }}
        >
          <FileUp className="h-6 w-6 text-muted-foreground transition-colors group-hover:text-primary" />
          <div>
            <p className="text-sm font-medium text-foreground">Drop files to add to your knowledge base</p>
            <p className="text-xs text-muted-foreground">or use the actions below</p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            disabled={uploadStatus === "uploading"}
            onClick={() => fileInputRef.current?.click()}
          >
            {uploadStatus === "uploading" ? (
              <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
            ) : (
              <Upload className="mr-1 h-3.5 w-3.5" />
            )}
            Upload
          </Button>
          <Button size="sm" variant="secondary" onClick={() => setShowImportDialog((v) => !v)}>
            <FolderOpen className="mr-1 h-3.5 w-3.5" />
            Import folder
          </Button>
          <Button
            size="sm"
            variant="ghost"
            onClick={() => setShowKnowledgeLibrary(true)}
            title="Browse and install optional baseline knowledge packs"
          >
            <Library className="mr-1 h-3.5 w-3.5" />
            Library
          </Button>
          <Button
            size="sm"
            variant="ghost"
            onClick={() => setShowDuplicates(true)}
            title="Find duplicate artifacts"
          >
            <Copy className="mr-1 h-3.5 w-3.5" />
            Duplicates
          </Button>
        </div>
        {ingestionLog.length > 0 && (
          <RecentUploads entries={ingestionLog} />
        )}
      </div>

      {/* Search + filters */}
      <div className="space-y-2 border-b px-4 py-3">
        <div className="flex min-w-0 gap-1.5">
          <Input
            placeholder="Search artifacts..."
            aria-label="Search artifacts"
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") executeSearch()
              if (e.key === "Escape") clearSearch()
            }}
            className="h-9"
          />
          {activeSearch ? (
            <Button variant="ghost" size="icon" className="h-9 w-9 shrink-0" onClick={clearSearch} aria-label="Clear search">
              <X className="h-4 w-4" />
            </Button>
          ) : (
            <Button variant="ghost" size="icon" className="h-9 w-9 shrink-0" onClick={executeSearch} aria-label="Search">
              <Search className="h-4 w-4" />
            </Button>
          )}
          <TooltipProvider delayDuration={0}>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button variant="ghost" size="icon" className="h-9 w-9 shrink-0 text-muted-foreground" aria-label="Search help">
                  <CircleHelp className="h-4 w-4" />
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom" className="max-w-[220px] text-xs"> {/* drift-allowed: TooltipContent max-width cap keeps search-help text from sprawling */}
                Search your knowledge base. Results are ranked by semantic relevance.
              </TooltipContent>
            </Tooltip>
          </TooltipProvider>
        </div>

        {/* Client source + date filter row */}
        <div className="flex items-center gap-2">
          <Select value={clientSource} onValueChange={setClientSource}>
            <SelectTrigger className="h-7 w-[130px] text-xs" aria-label="Filter by source"> {/* drift-allowed: SelectTrigger pinned width aligns with the sibling date-filter dropdown */}
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {CLIENT_SOURCE_OPTIONS.map((opt) => (
                <SelectItem key={opt.value} value={opt.value} className="text-xs">
                  {opt.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Select value={dateFilter} onValueChange={setDateFilter}>
            <SelectTrigger className="h-7 w-[120px] text-xs" aria-label="Filter by date"> {/* drift-allowed: SelectTrigger pinned width aligns with the sibling source-filter dropdown */}
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {DATE_FILTER_OPTIONS.map((opt) => (
                <SelectItem key={opt.value} value={opt.value} className="text-xs">
                  {opt.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>

        {/* Tag section */}
        {TAGS_TRUSTED && availableTags.length > 0 && (
          <div className="space-y-1.5">
            {/* Active tag highlight */}
            {activeTag && (
              <div className="flex items-center gap-1.5">
                <Badge variant="default" className="gap-1 text-label-xs">
                  <Tag className="h-2.5 w-2.5" />
                  {activeTag}
                  <span className="ml-0.5 opacity-70">
                    ({availableTags.find(([t]) => t === activeTag)?.[1] ?? 0})
                  </span>
                </Badge>
                <Button variant="ghost" size="xs" className="h-5 text-label-xs" onClick={() => setActiveTag(null)}>
                  <X className="mr-0.5 h-2.5 w-2.5" />
                  Clear
                </Button>
              </div>
            )}
            <div className="flex flex-wrap items-center gap-1">
              <Tag className="h-3 w-3 shrink-0 text-muted-foreground" />
              {displayedTags.map(([tag, count]) => (
                <Badge
                  key={tag}
                  variant={activeTag === tag ? "default" : "secondary"}
                  className="cursor-pointer text-label-xs"
                  role="button"
                  tabIndex={0}
                  aria-pressed={activeTag === tag}
                  onClick={() => setActiveTag(activeTag === tag ? null : tag)}
                  onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setActiveTag(activeTag === tag ? null : tag) } }}
                >
                  {tag} ({count})
                </Badge>
              ))}
              {!tagBrowseMode && availableTags.length > 12 && (
                <Button
                  variant="ghost"
                  size="xs"
                  className="h-5 text-label-xs gap-0.5"
                  onClick={() => setTagBrowseMode(true)}
                >
                  <LayoutGrid className="h-2.5 w-2.5" />
                  All ({availableTags.length})
                </Button>
              )}
              {tagBrowseMode && (
                <Button
                  variant="ghost"
                  size="xs"
                  className="h-5 text-label-xs"
                  onClick={() => setTagBrowseMode(false)}
                >
                  Less
                </Button>
              )}
              <Button
                variant="ghost"
                size="xs"
                className="ml-auto h-5 text-label-xs"
                onClick={() => setTagManagerOpen(true)}
                title="Manage tags"
              >
                <Settings2 className="mr-0.5 h-3 w-3" />
                Manage
              </Button>
            </div>
          </div>
        )}
      </div>

      {/* Sort and selection controls */}
      {(dateFiltered.length > 1 || (dateFiltered.length > 0 && !!activeSearch)) && (
        <div className="flex items-center gap-1 border-b px-4 py-1.5">
          <ArrowUpDown className="h-3 w-3 text-muted-foreground shrink-0" />
          <span className="text-label-xs text-muted-foreground mr-1">Sort:</span>
          {activeSearch && (
            <Button
              variant={sortBy === "relevance" ? "secondary" : "ghost"}
              size="xs"
              className="h-5 text-label-xs gap-0.5"
              onClick={() => setSortBy("relevance")}
            >
              <Star className="h-2.5 w-2.5" />
              Relevance
            </Button>
          )}
          <Button
            variant={sortBy === "quality" ? "secondary" : "ghost"}
            size="xs"
            className="h-5 text-label-xs gap-0.5"
            onClick={() => setSortBy("quality")}
          >
            <Star className="h-2.5 w-2.5" />
            Quality
          </Button>
          <Button
            variant={sortBy === "date" ? "secondary" : "ghost"}
            size="xs"
            className="h-5 text-label-xs gap-0.5"
            onClick={() => setSortBy("date")}
          >
            <CalendarArrowDown className="h-2.5 w-2.5" />
            Date
          </Button>
          <Button
            variant={sortBy === "name" ? "secondary" : "ghost"}
            size="xs"
            className="h-5 text-label-xs gap-0.5"
            onClick={() => setSortBy("name")}
          >
            <ArrowDownAZ className="h-2.5 w-2.5" />
            Name
          </Button>
          <div className="ml-auto flex items-center gap-1">
            <ForgetSelectionBar selection={selection} all={selectableDocuments} onForget={startForget} />
            <button
              onClick={() => toggleView("grid")}
              className={cn("rounded p-1", viewMode === "grid" ? "bg-muted" : "hover:bg-muted/50")}
              aria-label="Grid view"
            >
              <LayoutGrid className="h-3.5 w-3.5" />
            </button>
            <button
              onClick={() => toggleView("list")}
              className={cn("rounded p-1", viewMode === "list" ? "bg-muted" : "hover:bg-muted/50")}
              aria-label="List view"
            >
              <List className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      )}

      {/* Main content: taxonomy sidebar + cards */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {/* Taxonomy sidebar — hidden on narrow viewports */}
        <div className="hidden w-48 shrink-0 border-r overflow-y-auto lg:block">
          <div className="p-2">
            <TaxonomyTree
              filter={taxonomyFilter}
              onFilterChange={setTaxonomyFilter}
              artifactCounts={domainCounts}
              onRecategorize={async (artifactId, newDomain) => {
                await recategorizeArtifact(artifactId, newDomain)
                queryClient.invalidateQueries({ queryKey: ["artifacts"] })
                queryClient.invalidateQueries({ queryKey: ["taxonomy"] })
              }}
            />
          </div>
          <Separator />
          <div className="p-2">
            <ActivityFeed maxHeight="260px" />
          </div>
        </div>

        {/* Cards/list area */}
        <div className="flex-1 min-w-0 overflow-hidden">
          <ScrollArea className="h-full">
            <div className="min-w-0 max-w-full overflow-hidden">
              {/* D.2: loading state — shadcn Skeleton */}
              {isLoading && (
                <div className="grid grid-cols-2 gap-2 p-3 lg:grid-cols-3" aria-label={activeSearch ? "Searching…" : "Loading artifacts"} role="status">
                  {[0, 1, 2, 3, 4, 5].map((i) => (
                    <Skeleton key={i} className="h-32 w-full rounded-lg" />
                  ))}
                </div>
              )}

              {/* D.2: error state — shared PaneError primitive */}
              {!isLoading && isError && (
                <div className="flex items-center justify-center py-12 px-4">
                  <div className="w-full max-w-md">
                    <PaneError
                      title="Failed to load artifacts"
                      description={
                        errorDetail instanceof Error
                          ? errorDetail.message
                          : "Connection error — check backend services."
                      }
                      onRetry={() => void refetch()}
                    />
                  </div>
                </div>
              )}

              {!isLoading && !isError && results.length === 0 && (
                <div className="py-12 text-center">
                  {activeSearch ? (
                    <p className="text-sm text-muted-foreground">
                      No artifacts match &ldquo;{activeSearch}&rdquo;
                    </p>
                  ) : (
                    <>
                      <p className="text-sm font-medium text-muted-foreground">
                        No artifacts yet
                      </p>
                      <p className="mt-1 text-xs text-muted-foreground/80">
                        Drop files into the upload zone above, or click Upload to browse.
                      </p>
                    </>
                  )}
                </div>
              )}

              {!isLoading && !isError && results.length > 0 && (
                selection.active ? (
                  <PassageSelectList results={selectableResults} selection={selection} />
                ) : viewMode === "grid" ? (
                  <div className="grid grid-cols-2 gap-2 p-3 lg:grid-cols-3">
                    {paginatedResults.map((result) => (
                      <ArtifactCard
                        key={`${result.artifact_id}-${result.chunk_index}`}
                        result={result}
                        relevanceAmong={relevanceScores}
                        compact
                        isSelected={selectedArtifactId === result.artifact_id}
                        onSelect={() =>
                          setSelectedArtifactId(
                            selectedArtifactId === result.artifact_id ? null : result.artifact_id,
                          )
                        }
                        onInject={() => injectResult(result)}
                        domains={domainList}
                        onRecategorize={handleRecategorize}
                        onPreview={setPreviewArtifactId}
                        onDelete={handleDelete}
                        onUpdateTags={handleUpdateTags}
                        onReIngest={handleReIngest}
                        showSource={clientSource === "all"}
                      />
                    ))}
                  </div>
                ) : (
                  <div className="divide-y">
                    {paginatedResults.map((result) => (
                      <KBListItem
                        key={`${result.artifact_id}-${result.chunk_index}`}
                        result={result}
                        isSelected={selectedArtifactId === result.artifact_id}
                        onSelect={() =>
                          setSelectedArtifactId(
                            selectedArtifactId === result.artifact_id ? null : result.artifact_id,
                          )
                        }
                        onPreview={() => setPreviewArtifactId(result.artifact_id)}
                        onDelete={() => handleDelete(result.artifact_id)}
                        onRecategorize={() => {
                          setSelectedArtifactId(result.artifact_id)
                        }}
                      />
                    ))}
                  </div>
                )
              )}

              {/* Load more */}
              {hasMore && !isLoading && (
                <div className="flex flex-col items-center gap-1 pt-2 pb-4">
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-8 text-xs"
                    onClick={() => setDisplayLimit((prev) => prev + PAGE_SIZE)}
                  >
                    Load more
                  </Button>
                  <span className="text-label-xs text-muted-foreground" title={countTitle}>
                    {showingLabel}
                  </span>
                </div>
              )}
            </div>

            {/* Graph preview for selected artifact */}
            {selectedArtifactId && (
              <>
                <Separator />
                <GraphPreview artifactId={selectedArtifactId} />
              </>
            )}
          </ScrollArea>
        </div>
      </div>

      {injectedContext.length > 0 && (
        <div className="border-t px-4 py-1.5 text-xs text-muted-foreground">
          {injectedContext.length} source{injectedContext.length !== 1 ? "s" : ""} ready — switch to Chat to use
        </div>
      )}

      {previewArtifactId && (
        <Suspense fallback={null}>
          <ArtifactPreview
            artifactId={previewArtifactId}
            open={!!previewArtifactId}
            onClose={() => {
              setPreviewArtifactId(null)
              clearArtifactParam()
            }}
          />
        </Suspense>
      )}

      <UploadDialog
        files={pendingFiles}
        defaultDomain={activeDomain}
        onConfirm={handleUploadConfirm}
        onCancel={() => { if (!uploadingFiles) setPendingFiles([]) }}
        fileStatuses={fileStatuses}
        uploading={uploadingFiles}
      />

      {forgetFlow.dialog}
      <TagManager open={tagManagerOpen} onOpenChange={setTagManagerOpen} localTags={availableTags} />
      <DuplicateDetector open={showDuplicates} onClose={() => setShowDuplicates(false)} />
    </div>
  )
}

/** Returns a human-readable relative time string like "3d ago". */
function timeAgo(date: string): string {
  const now = Date.now()
  const then = new Date(date).getTime()
  if (isNaN(then)) return ""
  const diffMs = now - then
  const seconds = Math.floor(diffMs / 1000)
  if (seconds < 60) return "just now"
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m ago`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours}h ago`
  const days = Math.floor(hours / 24)
  if (days < 30) return `${days}d ago`
  const months = Math.floor(days / 30)
  if (months < 12) return `${months}mo ago`
  const years = Math.floor(months / 12)
  return `${years}y ago`
}

/** Strip directory path prefixes from filenames — handles both unix and windows separators. */
function normalizeFilename(raw: string): string {
  const parts = raw.replace(/\\/g, "/").split("/")
  return parts[parts.length - 1] || raw
}

function KBListItem({ result, isSelected, onSelect, onPreview, onDelete, onRecategorize }: {
  result: KBQueryResult
  isSelected: boolean
  onSelect: () => void
  onPreview?: () => void
  onDelete?: () => void
  onRecategorize?: () => void
}) {
  const preview = (result.content || "").replace(/[#*_[\]|]/g, "").replace(/\s+/g, " ").trim().slice(0, 120)
  return (
    <div
      role="button"
      tabIndex={0}
      className={cn(
        "group flex items-center gap-3 px-4 py-2 cursor-pointer hover:bg-muted/50 transition-colors",
        isSelected && "bg-muted",
      )}
      onClick={onSelect}
      onKeyDown={(e) => { if (e.key === "Enter") onSelect() }}
      draggable
      onDragStart={(e) => {
        e.dataTransfer.setData("application/cerid-artifact", JSON.stringify({
          artifact_id: result.artifact_id,
          filename: result.filename,
          domain: result.domain,
        }))
        e.dataTransfer.effectAllowed = "copy"
      }}
    >
      <DomainBadge domain={result.domain} />
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm font-medium" title={result.filename}>{normalizeFilename(result.filename)}</p>
        <p className="truncate text-xs text-muted-foreground">{preview || "No preview"}</p>
      </div>
      <div className="flex shrink-0 items-center gap-1 opacity-0 group-hover:opacity-100 transition-opacity">
        {onPreview && <button title="Preview" onClick={(e) => { e.stopPropagation(); onPreview() }} className="rounded p-1 hover:bg-muted"><Eye className="h-3.5 w-3.5 text-muted-foreground" /></button>}
        {onRecategorize && <button title="Recategorize" onClick={(e) => { e.stopPropagation(); onRecategorize() }} className="rounded p-1 hover:bg-muted"><ArrowRightLeft className="h-3.5 w-3.5 text-muted-foreground" /></button>}
        {onDelete && <button title="Delete" onClick={(e) => { e.stopPropagation(); onDelete() }} className="rounded p-1 hover:bg-muted"><Trash2 className="h-3.5 w-3.5 text-muted-foreground" /></button>}
      </div>
      {result.ingested_at && (
        <span className="shrink-0 text-label-xs text-muted-foreground">{timeAgo(result.ingested_at)}</span>
      )}
    </div>
  )
}

export default KnowledgePane

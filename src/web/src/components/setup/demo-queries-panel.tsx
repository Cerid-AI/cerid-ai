// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

/**
 * DemoQueriesPanel — shown after a sample pack installs successfully.
 *
 * Renders 3 canned queries for the installed pack. Clicking a query runs it
 * against /agent/query (via queryKB) scoped to the just-installed pack via
 * ``metadata_filter: { pack_id }`` so retrieval can't bleed into the rest of
 * the KB. That route retrieves passages; it does not synthesize an answer
 * unless the envelope actually carries one. A non-blank ``answer`` is shown
 * under "Answer". Otherwise the top passage is shown as a "Source excerpt"
 * and is never labelled an answer. The top result's filename + relevance
 * score stays in a separate source row. "Continue to chat" calls the
 * completion callback so the wizard can advance.
 *
 * Design constraints:
 * - shadcn/ui + lucide icons only; no hex literals; no inline style={{}}
 * - markdown via ReactMarkdown + remark-gfm, the same renderer chat and wiki use
 * - aria-live on loading state; keyboard-reachable buttons
 * - React 19 + tanstack-react-query (mutation per click)
 */

import { useState, useCallback } from "react"
import ReactMarkdown from "react-markdown"
import remarkGfm from "remark-gfm"
import { Button } from "@/components/ui/button"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Loader2, ChevronRight, MessagesSquare, Check, AlertCircle, FileText } from "lucide-react"
import { cn } from "@/lib/utils"
import { RelevanceBar } from "@/components/ui/relevance-bar"
import { queryKB } from "@/lib/api/kb"
import type { KnowledgePackSummary } from "@/lib/api/knowledge-packs"
import type { AgentQueryResponse, KBQueryResult } from "@/lib/types"

/** Non-blank envelope answer. Retrieval text is never substituted for one. */
function generatedAnswer(response: AgentQueryResponse): string | undefined {
  const answer = typeof response.answer === "string" ? response.answer.trim() : ""
  return answer.length > 0 ? answer : undefined
}

/** Top retrieved passage, else the assembled context. Not an answer. */
function sourceExcerpt(response: AgentQueryResponse): string | undefined {
  const top = response.results?.[0]?.content?.trim()
  if (top) return top
  const context = response.context?.trim()
  return context || undefined
}

// ---------------------------------------------------------------------------
// Per-pack canned demo queries
// ---------------------------------------------------------------------------

/** Query set per pack id. Falls back to GENERIC_QUERIES when the pack is not listed. */
const DEMO_QUERIES: Record<string, readonly [string, string, string]> = {
  "python-stdlib-docs": [
    "How do I read a file with Python's pathlib?",
    "What is the difference between a list and a tuple in Python?",
    "How does the itertools module work?",
  ],
  "irs-publications-curated": [
    "What is the standard deduction for a single filer?",
    "How do I report freelance income on my taxes?",
    "What is a W-2 form used for?",
  ],
  "18f-methods-guides": [
    "What is a design sprint and how do you run one?",
    "How should I write a research plan for user interviews?",
    "What is card sorting and when is it useful?",
  ],
  "cfpb-ask": [
    "What is an APR and how does it affect my credit card balance?",
    "What rights do I have if a debt collector contacts me?",
    "How can I dispute an error on my credit report?",
  ],
  "mdn-web-docs": [
    "How do I use the Fetch API in the browser?",
    "What is the CSS box model?",
    "How do JavaScript Promises work?",
  ],
  "rust-book": [
    "What is Rust's ownership model?",
    "How does borrowing work in Rust?",
    "What are Rust traits?",
  ],
  "typescript-handbook": [
    "What is the difference between an interface and a type alias in TypeScript?",
    "How do generics work in TypeScript?",
    "What is TypeScript's strict mode?",
  ],
}

/** Fallback when the installed pack has no curated queries. */
const GENERIC_QUERIES: readonly [string, string, string] = [
  // TODO: fetch demo queries from pack metadata once the registry schema includes them
  "What are the main topics covered in this pack?",
  "Give me a summary of the key concepts.",
  "What would be a good first thing to learn from this pack?",
]

function queriesForPack(packId: string): readonly [string, string, string] {
  return DEMO_QUERIES[packId] ?? GENERIC_QUERIES
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

interface DemoQueriesPanelProps {
  /** The pack that was just installed. */
  pack: KnowledgePackSummary
  /** Called when the user clicks "Continue to chat". */
  onComplete: () => void
}

interface QueryResult {
  query: string
  /** Set only when the envelope carried a generated answer. */
  answer?: string
  /** Top passage, shown when ``answer`` is absent. */
  excerpt?: string
  /** Top KB hit — filename + relevance, separate from the answer or excerpt. */
  topSource?: KBQueryResult
}

export function DemoQueriesPanel({ pack, onComplete }: DemoQueriesPanelProps) {
  const queries = queriesForPack(pack.id)
  const [activeQuery, setActiveQuery] = useState<string | null>(null)
  const [loadingQuery, setLoadingQuery] = useState<string | null>(null)
  const [result, setResult] = useState<QueryResult | null>(null)
  const [queryError, setQueryError] = useState<string | null>(null)

  const handleRunQuery = useCallback(async (query: string) => {
    if (loadingQuery) return
    setLoadingQuery(query)
    setActiveQuery(query)
    setResult(null)
    setQueryError(null)

    try {
      const response = await queryKB(
        query,
        [pack.domain],
        3,
        undefined,
        {
          useReranking: false,
          skipCache: true,
          // Pin retrieval to the just-installed pack so the demo can't bleed
          // into pre-seeded eval corpora or other namespaces. ``pack_id`` is
          // stamped onto every chunk's chromadb metadata by
          // ``app.services.knowledge_packs._install_one``.
          metadataFilter: { pack_id: pack.id },
        },
      )
      const topResult = response.results?.[0]
      const answer = generatedAnswer(response)
      // A blank or missing answer is retrieval only. Do not present the chunk,
      // the assembled context, or a "found N results" line as an answer.
      setResult({
        query,
        answer,
        excerpt: answer ? undefined : sourceExcerpt(response),
        topSource: topResult,
      })
    } catch {
      setQueryError("Query failed — the knowledge base may still be indexing. Try another question.")
    } finally {
      setLoadingQuery(null)
    }
  }, [loadingQuery, pack.domain, pack.id])

  return (
    <div className="space-y-4">
      {/* Header */}
      <div className="flex items-center gap-2 rounded-lg border border-green-500/30 bg-green-500/5 p-2.5">
        <Check className="h-3.5 w-3.5 shrink-0 text-green-600 dark:text-green-400" aria-hidden="true" />
        <p className="text-xs text-green-600 dark:text-green-400">
          <span className="font-medium">{pack.name}</span> installed successfully
          {" "}({pack.artifact_count} articles)
        </p>
      </div>

      {/* Query cards */}
      <div>
        <p className="mb-2 text-center text-xs text-muted-foreground">
          Try a demo query to see your knowledge base in action:
        </p>

        <div
          className="space-y-2"
          aria-label="Demo queries"
          role="list"
        >
          {queries.map((query) => {
            const isActive = activeQuery === query
            const isLoading = loadingQuery === query
            return (
              <div key={query} role="listitem">
                <button
                  type="button"
                  className={cn(
                    "w-full rounded-lg border px-3 py-2.5 text-left text-xs transition-colors",
                    isActive
                      ? "border-brand/40 bg-brand/5 text-foreground"
                      : "border-muted-foreground/20 bg-card text-muted-foreground hover:border-muted-foreground/40 hover:text-foreground",
                  )}
                  onClick={() => handleRunQuery(query)}
                  disabled={!!loadingQuery}
                  aria-pressed={isActive}
                  aria-busy={isLoading}
                >
                  <span className="flex items-center gap-2">
                    {isLoading ? (
                      <Loader2
                        className="h-3 w-3 shrink-0 animate-spin text-brand"
                        aria-hidden="true"
                      />
                    ) : (
                      <MessagesSquare
                        className="h-3 w-3 shrink-0 text-brand/60"
                        aria-hidden="true"
                      />
                    )}
                    {query}
                  </span>
                </button>
              </div>
            )
          })}
        </div>
      </div>

      {/* Loading state */}
      {loadingQuery && (
        <div
          className="flex items-center justify-center gap-2 py-1 text-muted-foreground"
          role="status"
          aria-live="polite"
          aria-label="Querying knowledge base"
        >
          <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
          <span className="text-xs">Querying knowledge base...</span>
        </div>
      )}

      {/* Answer, or an honestly labelled source excerpt when none was generated. */}
      {result && !loadingQuery && (result.answer || result.excerpt) && (
        <div
          className="rounded-lg border bg-card p-3"
          role="region"
          aria-label={result.answer ? "Answer" : "Source excerpt"}
          aria-live="polite"
        >
          <p className="mb-1 text-label-xs font-medium uppercase tracking-wide text-muted-foreground/70">
            {result.answer ? "Answer" : "Source excerpt"}
          </p>
          <div className="prose prose-sm dark:prose-invert max-w-none text-xs leading-relaxed line-clamp-6 text-foreground [&_p]:my-1">
            <ReactMarkdown remarkPlugins={[remarkGfm]}>
              {result.answer ?? result.excerpt ?? ""}
            </ReactMarkdown>
          </div>

          {/* Source attribution — filename + relevance bar.
              Mirrors the main chat's ``SourceAttribution`` (card variant) at
              a compact one-line scale so the wizard step stays under fold.
              Kept apart from the answer or excerpt body. */}
          {result.topSource && (
            <div
              className="mt-2 flex items-center gap-1.5 border-t pt-2 text-xs text-muted-foreground"
              aria-label={result.answer ? "Source for this answer" : "Source"}
            >
              <FileText className="h-3 w-3 shrink-0" aria-hidden="true" />
              <span className="min-w-0 truncate font-medium text-foreground">
                {result.topSource.filename}
              </span>
              {result.topSource.relevance > 0 && (
                <RelevanceBar relevance={result.topSource.relevance} className="ml-auto" />
              )}
            </div>
          )}
        </div>
      )}

      {result && !loadingQuery && !result.answer && !result.excerpt && (
        <p className="text-center text-xs text-muted-foreground" role="status">
          No matching passage in this pack.
        </p>
      )}

      {/* Error */}
      {queryError && (
        <Alert variant="destructive" role="alert" aria-live="assertive">
          <AlertCircle className="h-4 w-4" aria-hidden="true" />
          <AlertDescription className="text-xs">{queryError}</AlertDescription>
        </Alert>
      )}

      {/* Continue button */}
      <Button
        className="w-full"
        onClick={onComplete}
        aria-label="Continue to chat with your knowledge base"
      >
        Continue to chat
        <ChevronRight className="ml-1 h-3.5 w-3.5" aria-hidden="true" />
      </Button>
    </div>
  )
}

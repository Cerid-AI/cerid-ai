// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import type { QueryClient } from "@tanstack/react-query"

/**
 * Browse query for the Library list.
 *
 * `data.total` on this query is the pane's "in the library" count: the
 * GET /artifacts X-Total-Count for the current domain, subcategory, and tag.
 * That count excludes machine-named and forgotten artifacts. It is not a
 * second request, so the library-total key and the artifacts key are the
 * same prefix.
 */
export const ARTIFACTS_QUERY_KEY = ["artifacts"] as const

/** Alias of {@link ARTIFACTS_QUERY_KEY}. Invalidated explicitly so a later
 *  split of the library total onto its own key still gets refreshed. */
export const LIBRARY_TOTAL_QUERY_KEY = ARTIFACTS_QUERY_KEY

/** Hero and ticker snapshot from /observability/knowledge-stats. */
export const KNOWLEDGE_STATS_QUERY_KEY = ["knowledge-stats"] as const

/** Sparkline history. The prefix matches every 7d / 30d window. */
export const KNOWLEDGE_STATS_HISTORY_QUERY_KEY = ["knowledge-stats-history"] as const

/**
 * Refresh every count an ingest can change: the library list, its backend
 * total, the hero snapshot, and sparkline history.
 */
export function invalidateKnowledgeCounts(queryClient: QueryClient): void {
  void queryClient.invalidateQueries({ queryKey: ARTIFACTS_QUERY_KEY })
  void queryClient.invalidateQueries({ queryKey: LIBRARY_TOTAL_QUERY_KEY })
  void queryClient.invalidateQueries({ queryKey: KNOWLEDGE_STATS_QUERY_KEY })
  void queryClient.invalidateQueries({ queryKey: KNOWLEDGE_STATS_HISTORY_QUERY_KEY })
}

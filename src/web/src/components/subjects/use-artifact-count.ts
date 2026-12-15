// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { useQuery } from "@tanstack/react-query"
import { fetchKnowledgeStats } from "@/lib/api/knowledge-stats"
import { KNOWLEDGE_STATS_QUERY_KEY } from "@/lib/invalidate-knowledge-counts"

/**
 * Corpus artifact total from the knowledge-stats snapshot the Sources
 * hero already reads (`nodes.artifacts` on /observability/knowledge-stats).
 * Null while that snapshot is missing or failed — callers must not treat
 * null as zero.
 */
export function useArtifactCount(): number | null {
  const { data } = useQuery({
    queryKey: KNOWLEDGE_STATS_QUERY_KEY,
    queryFn: fetchKnowledgeStats,
    staleTime: 25_000,
  })
  const count = data?.nodes?.artifacts
  if (typeof count !== "number" || !Number.isFinite(count)) return null
  return count
}

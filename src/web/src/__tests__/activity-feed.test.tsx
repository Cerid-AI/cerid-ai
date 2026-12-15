// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2
//
// The Knowledge pane's activity feed read /admin/ingest-history, a stream
// nothing wrote to, so it said "No ingestion activity yet." on every
// deployment. It reads the audit log behind /ingest_log.

import { describe, it, expect, vi, beforeEach } from "vitest"
import { render, screen } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import type { ReactElement } from "react"

vi.mock("@/lib/api/kb", () => ({
  fetchIngestLog: vi.fn(),
}))

vi.mock("@/lib/api/knowledge-stats", () => ({
  fetchKnowledgeStats: vi.fn(),
  fetchKnowledgeStatsHistory: vi.fn(),
}))

import { fetchIngestLog } from "@/lib/api/kb"
import { fetchKnowledgeStats, fetchKnowledgeStatsHistory } from "@/lib/api/knowledge-stats"
import { ActivityFeed } from "@/components/kb/ActivityFeed"
import { KnowledgeStatsHero } from "@/components/sources/knowledge-stats-hero"

const mockLog = fetchIngestLog as ReturnType<typeof vi.fn>
const mockStats = fetchKnowledgeStats as ReturnType<typeof vi.fn>
const mockHistory = fetchKnowledgeStatsHistory as ReturnType<typeof vi.fn>

function zeroStats(artifacts24h = 0) {
  return {
    nodes: { artifacts: artifacts24h === 0 ? 0 : 9, entities: 0, memories: 0, sources: 0 },
    edges: { mentions: 0, relates_to: 0, wikilinks: 0, from_source: 0, has_contradiction: 0 },
    chunks: 0,
    diversity: { source_kinds: artifacts24h === 0 ? 0 : 3, domains: 1 },
    growth: {
      artifacts_24h: artifacts24h,
      artifacts_7d: 0,
      first_artifact_at: null,
      corpus_age_days: 1,
    },
    captured_at: "2026-06-01T00:00:00Z",
  }
}

function renderWithClient(ui: ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>)
}

const logEntry = (over: Record<string, unknown> = {}) => ({
  event: "ingest",
  artifact_id: "a1b2c3d4",
  domain: "projects",
  filename: "quarterly-notes.md",
  timestamp: new Date().toISOString(),
  ...over,
})

beforeEach(() => {
  vi.clearAllMocks()
  mockStats.mockResolvedValue(zeroStats(0))
  mockHistory.mockResolvedValue({ days: 7, snapshots: [] })
})

describe("ActivityFeed", () => {
  it("lists what the ingest log holds", async () => {
    mockLog.mockResolvedValue([logEntry(), logEntry({ event: "duplicate", filename: "again.md" })])

    renderWithClient(<ActivityFeed />)

    expect(await screen.findByText("quarterly-notes.md")).toBeInTheDocument()
    expect(screen.getByText("again.md")).toBeInTheDocument()
  })

  it("keeps events that are not ingests out of the feed", async () => {
    mockLog.mockResolvedValue([
      logEntry({ event: "scheduled_job", filename: "nightly" }),
      logEntry({ filename: "kept.md" }),
    ])

    renderWithClient(<ActivityFeed />)

    expect(await screen.findByText("kept.md")).toBeInTheDocument()
    expect(screen.queryByText("nightly")).not.toBeInTheDocument()
  })

  it("says so when the log cannot be read", async () => {
    mockLog.mockRejectedValue(new Error("backend down"))

    renderWithClient(<ActivityFeed />)

    expect(await screen.findByText(/Couldn't load ingestion activity/)).toBeInTheDocument()
    expect(screen.queryByText(/No ingestion activity yet/)).not.toBeInTheDocument()
  })

  it("does not claim the corpus is empty when the 24h artifact count is non-zero", async () => {
    mockLog.mockResolvedValue([])
    mockStats.mockResolvedValue(zeroStats(4))

    renderWithClient(
      <div>
        <KnowledgeStatsHero />
        <ActivityFeed />
      </div>,
    )

    expect(await screen.findByText(/4 artifact nodes were ingested in the last 24 hours/)).toBeInTheDocument()
    expect(screen.getByText(/No ingest or duplicate events in the newest 100 ingest-log rows/)).toBeInTheDocument()
    expect(screen.queryByText(/No ingestion activity yet/)).not.toBeInTheDocument()
    expect(screen.getByText("All artifact nodes")).toBeInTheDocument()
    expect(screen.getByText(/↑ 4 in 24h/)).toBeInTheDocument()
    expect(screen.getByText(/3 of 22 catalog kinds/)).toBeInTheDocument()
  })
})

// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { describe, it, expect, vi, beforeEach } from "vitest"
import type { ComponentProps } from "react"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import {
  SubjectsNotComputed,
  SUBJECT_COMPUTE_JOBS,
  SUBJECT_PANES,
  SUBJECTS_NOT_COMPUTED_INSTRUCTION,
} from "@/components/subjects/subjects-not-computed"

vi.mock("@/lib/api/kb", () => ({
  triggerSchedulerJob: vi.fn(),
}))
vi.mock("sonner", () => ({
  toast: { success: vi.fn(), info: vi.fn(), error: vi.fn() },
}))

import { triggerSchedulerJob } from "@/lib/api/kb"
import { toast } from "sonner"

const mockTrigger = vi.mocked(triggerSchedulerJob)

const PANES = [
  { pane: SUBJECT_PANES.graphMap, jobId: SUBJECT_COMPUTE_JOBS.graphMap },
  { pane: SUBJECT_PANES.communities, jobId: SUBJECT_COMPUTE_JOBS.communities },
  { pane: SUBJECT_PANES.backbone, jobId: SUBJECT_COMPUTE_JOBS.backbone },
  { pane: SUBJECT_PANES.timeline, jobId: SUBJECT_COMPUTE_JOBS.timeline },
] as const

function renderNotice(props: ComponentProps<typeof SubjectsNotComputed>) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <SubjectsNotComputed {...props} />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe.each(PANES)("$pane", ({ pane, jobId }) => {
  it("zero artifacts shows the ingestion copy and no compute button", () => {
    renderNotice({ artifactCount: 0, pane, jobId, canRun: true })
    const text = screen.getByTestId("subjects-not-computed").textContent ?? ""
    expect(screen.getByText("Nothing ingested yet")).toBeInTheDocument()
    expect(text).toContain("after your first")
    expect(text).toContain("ingestion")
    expect(screen.queryByRole("button", { name: "Compute now" })).toBeNull()
    expect(screen.queryByTestId("subjects-not-computed-instruction")).toBeNull()
  })

  it("artifacts with no derived view share one instruction and start the pane job when permitted", async () => {
    mockTrigger.mockResolvedValue({
      status: "started",
      id: jobId ?? "unused",
      name: pane,
      invalidates: [],
    })
    const user = userEvent.setup()
    renderNotice({ artifactCount: 4, pane, jobId, canRun: true })
    expect(screen.getByText(`${pane} has not been computed yet`)).toBeInTheDocument()
    expect(screen.getByTestId("subjects-not-computed-instruction")).toHaveTextContent(
      SUBJECTS_NOT_COMPUTED_INSTRUCTION,
    )
    if (jobId == null) {
      // Stratigraph is a live mention query. No scheduler job backs it.
      expect(screen.queryByRole("button", { name: "Compute now" })).toBeNull()
      expect(mockTrigger).not.toHaveBeenCalled()
      return
    }
    await user.click(screen.getByRole("button", { name: "Compute now" }))
    expect(mockTrigger).toHaveBeenCalledTimes(1)
    expect(mockTrigger).toHaveBeenCalledWith(jobId)
  })

  it("hides Compute now when the viewer is not allowed to run jobs", () => {
    renderNotice({ artifactCount: 4, pane, jobId, canRun: false })
    expect(screen.getByText(`${pane} has not been computed yet`)).toBeInTheDocument()
    expect(screen.getByTestId("subjects-not-computed-instruction")).toHaveTextContent(
      SUBJECTS_NOT_COMPUTED_INSTRUCTION,
    )
    expect(screen.queryByRole("button", { name: "Compute now" })).toBeNull()
  })
})

describe("SubjectsNotComputed — shared instruction", () => {
  it("uses the same instruction sentence in every pane", () => {
    const seen = PANES.map(({ pane, jobId }) => {
      const view = renderNotice({ artifactCount: 2, pane, jobId, canRun: true })
      const text = screen.getByTestId("subjects-not-computed-instruction").textContent
      view.unmount()
      return text
    })
    expect(new Set(seen)).toEqual(new Set([SUBJECTS_NOT_COMPUTED_INSTRUCTION]))
  })
})

describe("SubjectsNotComputed — unknown artifact count", () => {
  it("does not claim an empty corpus or offer compute while the count is unknown", () => {
    renderNotice({
      artifactCount: null,
      pane: SUBJECT_PANES.graphMap,
      jobId: SUBJECT_COMPUTE_JOBS.graphMap,
      canRun: true,
    })
    const text = screen.getByTestId("subjects-not-computed").textContent ?? ""
    expect(screen.getByRole("status")).toBeInTheDocument()
    expect(text).not.toContain("Nothing ingested yet")
    expect(text).not.toContain("not been computed yet")
    expect(screen.queryByRole("button", { name: "Compute now" })).toBeNull()
  })
})

describe("SubjectsNotComputed — job-run errors", () => {
  it("toasts a permission error when the server rejects the run", async () => {
    mockTrigger.mockRejectedValue(new Error("Run job failed: 403"))
    const user = userEvent.setup()
    renderNotice({
      artifactCount: 3,
      pane: SUBJECT_PANES.graphMap,
      jobId: SUBJECT_COMPUTE_JOBS.graphMap,
      canRun: true,
    })
    await user.click(screen.getByRole("button", { name: "Compute now" }))
    expect(toast.error).toHaveBeenCalledWith(
      "You do not have permission to run scheduled jobs",
      { description: SUBJECTS_NOT_COMPUTED_INSTRUCTION },
    )
  })
})

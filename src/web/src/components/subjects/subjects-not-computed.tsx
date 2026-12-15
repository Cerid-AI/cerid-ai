// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { useMutation, useQueryClient } from "@tanstack/react-query"
import { Loader2 } from "lucide-react"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
import { triggerSchedulerJob } from "@/lib/api/kb"

/**
 * Scheduler ids behind the Subjects empty states.
 * Timeline strata are a live mention query — no compute job writes them.
 * Clusters (decomposition A3) are Leiden, same job as the Communities pane.
 */
export const SUBJECT_COMPUTE_JOBS = {
  graphMap: "compute_umap_3d",
  communities: "community_refresh",
  backbone: "derive_domains",
  timeline: null,
} as const

export const SUBJECT_PANES = {
  graphMap: "The graph map",
  communities: "Communities",
  backbone: "The knowledge backbone",
  timeline: "The stratigraph",
  clusters: "Clusters",
} as const

/** Identical in every pane. Names who can run the job and where. */
export const SUBJECTS_NOT_COMPUTED_INSTRUCTION =
  "An administrator can start it from Settings → Diagnostics → Scheduled Jobs."

const JOB_AFFECTED_QUERIES: Record<string, string[]> = {
  compute_umap_3d: ["graph-map", "constellation-embeddings-3d"],
  community_refresh: ["communities", "graph-decomposition", "constellation-embeddings-3d"],
  derive_domains: ["graph-decomposition", "graph-domains", "graph-map"],
}

function isPermissionError(err: unknown): boolean {
  const message = err instanceof Error ? err.message : String(err)
  return /\b(401|403)\b/.test(message) || /unauthori[sz]ed|forbidden|admin access|not permitted/i.test(message)
}

export interface SubjectsNotComputedProps {
  /** Null while the artifact total is loading or failed. Never treat null as zero. */
  artifactCount: number | null
  /** Null when this pane has no scheduler job to start. */
  jobId: string | null
  pane: string
  /**
   * The Scheduled Jobs panel shows Run to every viewer, and the job-run
   * route exposes no client-side role flag. Default true: show Compute now
   * and surface a 401/403 from the server as an error toast. Pass false
   * when a caller already knows the viewer may not start jobs.
   */
  canRun?: boolean
}

export function SubjectsNotComputed({
  artifactCount,
  jobId,
  pane,
  canRun = true,
}: SubjectsNotComputedProps) {
  const queryClient = useQueryClient()
  const runJob = useMutation({
    mutationFn: (id: string) => triggerSchedulerJob(id),
    onSuccess: (result) => {
      if (result.status === "collapsed_into_pending") {
        toast.info(`“${result.name}” is already queued`, {
          description: "An equivalent run is pending or running — no new run was started.",
        })
        return
      }
      toast.success(`Running “${result.name}”`, {
        description: "Refreshing in the background — surfaces update when it finishes.",
      })
      queryClient.invalidateQueries({ queryKey: ["scheduler"] })
      for (const key of JOB_AFFECTED_QUERIES[result.id] ?? []) {
        queryClient.invalidateQueries({ queryKey: [key] })
      }
    },
    onError: (err: unknown) => {
      if (isPermissionError(err)) {
        toast.error("You do not have permission to run scheduled jobs", {
          description: SUBJECTS_NOT_COMPUTED_INSTRUCTION,
        })
        return
      }
      toast.error("Couldn’t run job", {
        description: err instanceof Error ? err.message : String(err),
      })
    },
  })

  if (artifactCount == null) {
    return (
      <div
        className="mx-auto max-w-md rounded-xl border border-dashed border-border bg-card/40 p-6 text-center"
        role="status"
        data-testid="subjects-not-computed"
      >
        <p className="text-sm text-muted-foreground">
          Waiting to see whether anything has been ingested.
        </p>
      </div>
    )
  }

  if (artifactCount === 0) {
    return (
      <div
        className="mx-auto max-w-md rounded-xl border border-dashed border-border bg-card/40 p-6 text-center"
        data-testid="subjects-not-computed"
      >
        <p className="text-sm font-medium text-foreground">Nothing ingested yet</p>
        <p className="mt-1 text-xs text-muted-foreground">
          This view fills in after your first ingestion.
        </p>
      </div>
    )
  }

  return (
    <div
      className="mx-auto max-w-md rounded-xl border border-dashed border-border bg-card/40 p-6 text-center"
      data-testid="subjects-not-computed"
    >
      <p className="text-sm font-medium text-foreground">{pane} has not been computed yet</p>
      <p
        className="mt-1 text-xs text-muted-foreground"
        data-testid="subjects-not-computed-instruction"
      >
        {SUBJECTS_NOT_COMPUTED_INSTRUCTION}
      </p>
      {canRun && jobId != null && (
        <Button
          type="button"
          size="sm"
          className="mt-3"
          disabled={runJob.isPending}
          onClick={() => runJob.mutate(jobId)}
        >
          {runJob.isPending && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
          Compute now
        </Button>
      )}
    </div>
  )
}

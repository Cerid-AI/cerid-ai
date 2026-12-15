// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { Component, type ErrorInfo, type ReactNode } from "react"
import type { QueryClient } from "@tanstack/react-query"
import { addBreadcrumb, captureException } from "@/lib/sentry"
import { AlertTriangle, RefreshCw } from "lucide-react"
import { Card, CardContent } from "@/components/ui/card"
import { Button } from "@/components/ui/button"

interface Props {
  children: ReactNode
  label?: string
  /** When provided, Retry invalidates the entire React Query cache before re-rendering. */
  queryClient?: QueryClient
}

interface State {
  hasError: boolean
  error: Error | null
  retryKey: number
}

export class PaneErrorBoundary extends Component<Props, State> {
  state: State = { hasError: false, error: null, retryKey: 0 }

  static getDerivedStateFromError(error: Error): Partial<State> {
    return { hasError: true, error }
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    const label = this.props.label ?? "unknown"
    console.error(`[PaneErrorBoundary: ${label}]`, error, info)
    addBreadcrumb(
      "pane-error-boundary",
      `${label} caught render error`,
      { pane: label, componentStack: info.componentStack?.slice(0, 500) },
      "error",
    )
    // extra stays on the Sentry path. The no-DSN log keeps message, name,
    // stack, path, release, and timestamp, and drops this object.
    captureException(error, { pane: label, error_class: "render_crash" })
  }

  handleRetry = () => {
    this.props.queryClient?.invalidateQueries()
    this.setState((prev) => ({
      hasError: false,
      error: null,
      retryKey: prev.retryKey + 1,
    }))
  }

  render() {
    if (this.state.hasError) {
      const label = this.props.label
      const msg = this.state.error?.message ?? "Unknown error"
      const isMapError = msg.includes("map") || msg.includes("iterable")
      return (
        <Card className="border-destructive/30">
          <CardContent className="flex flex-col items-center justify-center py-8 text-center">
            <AlertTriangle className="mb-2 h-6 w-6 text-destructive" />
            <p className="text-sm font-medium">
              {label ? `${label} failed to render` : "Something went wrong"}
            </p>
            <p className="mt-1 text-xs text-muted-foreground">
              {isMapError
                ? "Data loaded in an unexpected shape. Retrying will re-fetch from the server."
                : msg}
            </p>
            <Button variant="outline" size="sm" className="mt-3" onClick={this.handleRetry}>
              <RefreshCw className="mr-1.5 h-3 w-3" />
              Retry
            </Button>
          </CardContent>
        </Card>
      )
    }
    // h-full propagates the app-shell's bounded height (the <main> in
    // app-layout is overflow-hidden) down to each pane, so panes that rely
    // on `h-full` + an inner scroll container (e.g. SettingsPane's ScrollArea)
    // are constrained to the viewport and scroll instead of overflowing.
    // Without it this wrapper grows to content height and breaks scrolling
    // on any pane taller than the viewport.
    return (
      <div key={this.state.retryKey} className="h-full min-h-0">
        {this.props.children}
      </div>
    )
  }
}

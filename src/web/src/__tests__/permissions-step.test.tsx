// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest"
import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { axe } from "jest-axe"
import { PermissionsStep } from "@/components/setup/permissions-step"

interface PermissionState {
  category: string
  status: string
  required: boolean
  description: string
  error?: string
}

const sampleAll = (
  overrides: Partial<Record<string, string>> = {},
  errors: Partial<Record<string, string>> = {},
): PermissionState[] => [
  { category: "microphone", status: overrides.microphone ?? "not-determined", required: false, description: "Mic", error: errors.microphone },
  { category: "calendar", status: overrides.calendar ?? "not-determined", required: false, description: "Cal", error: errors.calendar },
  { category: "reminders", status: overrides.reminders ?? "not-determined", required: false, description: "Rem", error: errors.reminders },
  { category: "contacts", status: overrides.contacts ?? "not-determined", required: false, description: "Con", error: errors.contacts },
  { category: "photos", status: overrides.photos ?? "not-determined", required: false, description: "Photo", error: errors.photos },
  { category: "full-disk-access", status: overrides["full-disk-access"] ?? "denied", required: false, description: "FDA", error: errors["full-disk-access"] },
]

const mockGetAll = vi.fn()
const mockRequest = vi.fn()
const mockOpenExternal = vi.fn()

beforeEach(() => {
  mockGetAll.mockReset()
  mockRequest.mockReset()
  mockOpenExternal.mockReset()
  mockGetAll.mockResolvedValue(sampleAll())
  mockOpenExternal.mockResolvedValue({ success: true })
  ;(window as unknown as { cerid: object }).cerid = {
    permissions: {
      getAll: mockGetAll,
      request: mockRequest,
    },
    app: { openExternal: mockOpenExternal },
  }
})

afterEach(() => {
  delete (window as unknown as { cerid?: object }).cerid
})

describe("PermissionsStep", () => {
  it("renders web-only fallback when window.cerid is absent", async () => {
    delete (window as unknown as { cerid?: object }).cerid
    render(<PermissionsStep />)
    expect(await screen.findByText(/desktop app/i)).toBeInTheDocument()
  })

  it("renders the error alert (not the loading spinner) when getAll rejects on mount", async () => {
    // GUI spec MUST 2: a failed bridge read used to leave `states` null,
    // which early-returned into "Reading permission state…" forever.
    mockGetAll.mockRejectedValue(new Error("bridge exploded"))
    render(<PermissionsStep />)
    const alert = await screen.findByRole("alert")
    expect(alert).toHaveTextContent("bridge exploded")
    expect(screen.queryByText(/reading permission state/i)).not.toBeInTheDocument()
  })

  it("lists all six permission categories", async () => {
    render(<PermissionsStep />)
    expect(await screen.findByTestId("permission-row-microphone")).toBeInTheDocument()
    expect(screen.getByTestId("permission-row-calendar")).toBeInTheDocument()
    expect(screen.getByTestId("permission-row-reminders")).toBeInTheDocument()
    expect(screen.getByTestId("permission-row-contacts")).toBeInTheDocument()
    expect(screen.getByTestId("permission-row-photos")).toBeInTheDocument()
    expect(screen.getByTestId("permission-row-full-disk-access")).toBeInTheDocument()
  })

  it("renders exactly one row per category returned by getAll, photos included", async () => {
    const cats = ["microphone", "calendar", "reminders", "contacts", "photos", "full-disk-access"]
    render(<PermissionsStep />)
    await screen.findByTestId("permission-row-photos")
    const rows = document.querySelectorAll('[data-testid^="permission-row-"]')
    expect(rows).toHaveLength(6)
    expect(Array.from(rows).map((r) => r.getAttribute("data-testid"))).toEqual(
      cats.map((c) => `permission-row-${c}`),
    )
  })

  it("renders a row for an unknown category instead of blanking the list", async () => {
    mockGetAll.mockResolvedValue([
      ...sampleAll(),
      { category: "screen-recording", status: "denied", required: false, description: "Screen" },
    ])
    render(<PermissionsStep />)
    const row = await screen.findByTestId("permission-row-screen-recording")
    expect(row).toHaveTextContent("screen-recording")
    expect(document.querySelectorAll('[data-testid^="permission-row-"]')).toHaveLength(7)
    const user = userEvent.setup()
    await user.click(screen.getByTestId("permission-grant-screen-recording"))
    await waitFor(() => {
      expect(mockOpenExternal).toHaveBeenCalledWith(
        "x-apple.systempreferences:com.apple.preference.security",
      )
    })
  })

  it("clicking Grant on not-determined microphone calls request()", async () => {
    mockRequest.mockResolvedValue({ category: "microphone", status: "granted", required: false, description: "Mic" })
    mockGetAll
      .mockResolvedValueOnce(sampleAll())
      .mockResolvedValueOnce(sampleAll({ microphone: "granted" }))
    const user = userEvent.setup()
    render(<PermissionsStep />)
    await user.click(await screen.findByTestId("permission-grant-microphone"))
    await waitFor(() => {
      expect(mockRequest).toHaveBeenCalledWith("microphone")
    })
  })

  it("clicking Grant on denied permission opens System Settings instead of requesting", async () => {
    mockGetAll.mockResolvedValue(sampleAll({ calendar: "denied" }))
    const user = userEvent.setup()
    render(<PermissionsStep />)
    const btn = await screen.findByTestId("permission-grant-calendar")
    await user.click(btn)
    await waitFor(() => {
      expect(mockOpenExternal).toHaveBeenCalled()
      expect(mockOpenExternal.mock.calls[0][0]).toContain("Privacy_Calendars")
    })
    expect(mockRequest).not.toHaveBeenCalled()
  })

  it("Full Disk Access always opens System Settings (no programmatic prompt)", async () => {
    mockGetAll.mockResolvedValue(sampleAll())
    const user = userEvent.setup()
    render(<PermissionsStep />)
    await user.click(await screen.findByTestId("permission-grant-full-disk-access"))
    await waitFor(() => {
      expect(mockOpenExternal).toHaveBeenCalled()
      expect(mockOpenExternal.mock.calls[0][0]).toContain("Privacy_AllFiles")
    })
  })

  it("FDA denied state shows relaunch warning", async () => {
    mockGetAll.mockResolvedValue(sampleAll({ "full-disk-access": "denied" }))
    render(<PermissionsStep />)
    expect(await screen.findByText(/relaunch Cerid after granting Full Disk Access/i)).toBeInTheDocument()
  })

  it("granted permission shows green check + no button", async () => {
    mockGetAll.mockResolvedValue(sampleAll({ microphone: "granted" }))
    render(<PermissionsStep />)
    await screen.findByTestId("permission-row-microphone")
    expect(screen.queryByTestId("permission-grant-microphone")).toBeNull()
    const row = screen.getByTestId("permission-row-microphone")
    expect(row.textContent).toMatch(/granted/)
  })

  it("unknown status shows 'Status unavailable' per-row without failing the whole list", async () => {
    mockGetAll.mockResolvedValue(
      sampleAll({ photos: "unknown" }, { photos: "photos-read-write is not a valid type" }),
    )
    render(<PermissionsStep />)
    const row = await screen.findByTestId("permission-row-photos")
    expect(row).toHaveTextContent("Status unavailable")
    const badge = screen.getByTitle("photos-read-write is not a valid type")
    expect(badge).toBeInTheDocument()
    // The other rows still render normally.
    expect(screen.getByTestId("permission-row-calendar")).toBeInTheDocument()
  })

  it("Skip and Continue buttons fire callbacks", async () => {
    const onSkip = vi.fn()
    const onContinue = vi.fn()
    const user = userEvent.setup()
    render(<PermissionsStep onSkip={onSkip} onContinue={onContinue} />)
    await screen.findByTestId("permission-row-microphone")
    await user.click(screen.getByRole("button", { name: /^skip$/i }))
    expect(onSkip).toHaveBeenCalled()
    await user.click(screen.getByRole("button", { name: /^continue$/i }))
    expect(onContinue).toHaveBeenCalled()
  })
})

describe("PermissionsStep — axe-clean", () => {
  it("is axe-clean in the web-only fallback (no window.cerid)", async () => {
    delete (window as unknown as { cerid?: object }).cerid
    const { container } = render(<PermissionsStep />)
    await screen.findByText(/desktop app/i)
    expect(await axe(container)).toHaveNoViolations()
  })

  it("is axe-clean with a mix of granted/denied/not-determined rows", async () => {
    mockGetAll.mockResolvedValue(
      sampleAll({ microphone: "granted", calendar: "denied", "full-disk-access": "denied" }),
    )
    const { container } = render(<PermissionsStep />)
    await screen.findByTestId("permission-row-microphone")
    expect(await axe(container)).toHaveNoViolations()
  })
})

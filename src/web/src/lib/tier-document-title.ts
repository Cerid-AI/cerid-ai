// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

/**
 * Browser-tab title for each product tier.
 *
 * index.html carries TIER_TITLE_PLACEHOLDER plus a synchronous head script.
 * The Vite plugin (tierDocumentTitlePlugin) fills the title from
 * VITE_FEATURE_TIER and fills the script's tier map from DOCUMENT_TITLES
 * below — the head script cannot import this module. App.tsx sets
 * document.title through documentTitleForTier and persists the tier it
 * learns under LAST_KNOWN_FEATURE_TIER_KEY. The head script reads that
 * same key before React mounts.
 *
 * Preference for the first paint and for App's initial state: the stored
 * tier, then the build-time env, then community. A first visit with
 * nothing stored still uses the build env (community, when unset) until
 * settings return.
 */

export const FEATURE_TIER_ENV = "VITE_FEATURE_TIER"

export const SUPPORTED_FEATURE_TIERS = ["community", "pro", "enterprise"] as const

export type FeatureTierId = (typeof SUPPORTED_FEATURE_TIERS)[number]

export const DEFAULT_FEATURE_TIER: FeatureTierId = "community"

/**
 * Last tier the server reported, or the last override App applied.
 * The head script and App's initial state both read this key.
 */
export const LAST_KNOWN_FEATURE_TIER_KEY = "cerid-feature-tier"

const DOCUMENT_TITLES: Record<FeatureTierId, string> = {
  community: "Cerid AI",
  pro: "Cerid Pro",
  enterprise: "Cerid Vault",
}

const TIER_ICON_HREFS: Record<FeatureTierId, string> = {
  community: "/cerid-core.svg",
  pro: "/cerid-pro.svg",
  enterprise: "/cerid-vault.svg",
}

/** Token in src/web/index.html. Replaced before the document is served. */
export const TIER_TITLE_PLACEHOLDER = "%CERID_TIER_TITLE%"

/** Head-script tokens. The plugin replaces them from this module. */
export const TIER_STORAGE_KEY_PLACEHOLDER = "%CERID_TIER_STORAGE_KEY%"
export const TIER_TITLE_MAP_PLACEHOLDER = "%CERID_TIER_TITLE_MAP%"
export const TIER_ICON_MAP_PLACEHOLDER = "%CERID_TIER_ICON_MAP%"

export function isFeatureTierId(value: string | null | undefined): value is FeatureTierId {
  return value === "community" || value === "pro" || value === "enterprise"
}

/** Known tier id, or the community default when the value is missing or unknown. */
export function normalizeFeatureTier(value: string | null | undefined): FeatureTierId {
  return isFeatureTierId(value) ? value : DEFAULT_FEATURE_TIER
}

/** Tab title for a tier. Unknown tiers use the community name. */
export function documentTitleForTier(tier: string | null | undefined): string {
  return DOCUMENT_TITLES[normalizeFeatureTier(tier)]
}

/** Favicon href for a tier. Unknown tiers use the community icon. */
export function tierIconHref(tier: string | null | undefined): string {
  return TIER_ICON_HREFS[normalizeFeatureTier(tier)]
}

type WebStorage = {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
}

function webStorage(): WebStorage | null {
  try {
    const storage = (globalThis as { localStorage?: WebStorage }).localStorage
    return storage ?? null
  } catch {
    return null
  }
}

/** Stored tier, or null when missing, unknown, or storage is blocked. */
export function readLastKnownFeatureTier(): FeatureTierId | null {
  try {
    const raw = webStorage()?.getItem(LAST_KNOWN_FEATURE_TIER_KEY)
    return isFeatureTierId(raw) ? raw : null
  } catch {
    return null
  }
}

/** Remember a tier App learned from settings or an override. */
export function writeLastKnownFeatureTier(tier: string | null | undefined): void {
  try {
    webStorage()?.setItem(LAST_KNOWN_FEATURE_TIER_KEY, normalizeFeatureTier(tier))
  } catch {
    // localStorage throws when it is disabled or full. The tab title still
    // updates in memory for this visit.
  }
}

/** Stored tier, then the build env, then community. */
export function initialFeatureTier(envValue: string | null | undefined): FeatureTierId {
  return readLastKnownFeatureTier() ?? normalizeFeatureTier(envValue)
}

/** JSON for an inline script. Escapes `<` so a value cannot close the script tag. */
function scriptJson(value: unknown): string {
  return JSON.stringify(value).replace(/</g, "\\u003c")
}

/** First-paint HTML: title placeholder, storage key, and the tier maps. */
export function applyTierTitleToIndexHtml(html: string, tier: string | null | undefined): string {
  return html
    .replaceAll(TIER_TITLE_PLACEHOLDER, documentTitleForTier(tier))
    .replaceAll(TIER_STORAGE_KEY_PLACEHOLDER, scriptJson(LAST_KNOWN_FEATURE_TIER_KEY))
    .replaceAll(TIER_TITLE_MAP_PLACEHOLDER, scriptJson(DOCUMENT_TITLES))
    .replaceAll(TIER_ICON_MAP_PLACEHOLDER, scriptJson(TIER_ICON_HREFS))
}

/** Vite plugin. `tier` is the build-time VITE_FEATURE_TIER value (may be unset). */
export function tierDocumentTitlePlugin(tier: string | null | undefined): {
  name: string
  transformIndexHtml: (html: string) => string
} {
  return {
    name: "cerid-tier-document-title",
    transformIndexHtml(html: string) {
      return applyTierTitleToIndexHtml(html, tier)
    },
  }
}

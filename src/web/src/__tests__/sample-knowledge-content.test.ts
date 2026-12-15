// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

// Guards the onboarding sample document (ingested by the setup wizard's
// "try sample content" button) against drifting back to retired services,
// wrong ports, or the old "ingested automatically" claim (fnd-b03a711d).

import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { describe, expect, it } from "vitest"

// vitest runs from src/web, as the other tests in this folder assume.
const doc = readFileSync(resolve(process.cwd(), "public/sample-knowledge.md"), "utf8")

// Retired names/ports. Bifrost (the LLM gateway on 8080) was removed from every
// compose file; model routing now lives in the MCP server's smart router.
const RETIRED = ["Bifrost", "bifrost", "port 8080", ":8080"]

// Host ports that ship by default, with the compose file each comes from.
const ALLOWED_PORTS = new Set([
  8888, // MCP server: src/mcp/docker-compose.yml and root docker-compose.yml (CERID_PORT_MCP)
  8001, // ChromaDB: root docker-compose.yml and stacks/infrastructure/docker-compose.yml (CERID_PORT_CHROMA)
  7474, // Neo4j browser/HTTP: root docker-compose.yml and stacks/infrastructure/docker-compose.yml
  7687, // Neo4j Bolt: same files (CERID_PORT_NEO4J_BOLT)
  6379, // Redis: root docker-compose.yml and stacks/infrastructure/docker-compose.yml (CERID_PORT_REDIS)
  3000, // Web GUI: root docker-compose.yml (CERID_PORT_GUI)
])

describe("public/sample-knowledge.md", () => {
  it.each(RETIRED)("does not mention retired %s", (term) => {
    expect(doc).not.toContain(term)
  })

  it("does not claim documents are ingested automatically without qualification", () => {
    const sentences = doc.split(/(?<=[.!?])\s+|\n/)
    const offenders = sentences.filter(
      (s) => /ingested automatically/i.test(s) && !/enable|turn(ing)? on|settings/i.test(s),
    )
    expect(offenders).toEqual([])
  })

  it("only mentions ports that ship in the compose files", () => {
    const mentioned = [...doc.matchAll(/\bport\s+(\d{2,5})\b|:(\d{4,5})\b/gi)].map((m) =>
      Number(m[1] ?? m[2]),
    )
    expect(mentioned.length).toBeGreaterThan(0)
    for (const port of mentioned) expect(ALLOWED_PORTS.has(port), `port ${port}`).toBe(true)
  })
})

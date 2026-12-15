// node --test tests/beta/desktop/first-run.test.mjs
//
// Drives first-run.cdp.mjs's logic against a stub page and a stub fetch, with
// CERID_MCP_BASE=http://localhost:8898 (the isolated stack). No app, no
// Playwright, no network: every request the script makes is recorded, and the
// live stack's port must never appear in one.

import test from "node:test"
import assert from "node:assert/strict"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import { execFileSync } from "node:child_process"
import { fileURLToPath } from "node:url"
import { createSmoke, normalizeBase, TEST_QUESTION } from "./first-run.cdp.mjs"

const BASE = "http://localhost:8898"

// The live origin comes from tests/beta/lib/target.sh, the one place that
// knows a port. A minimal env so an exported override cannot move "live".
const TARGET_SH = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "lib", "target.sh")
const LIVE_URL = execFileSync("bash", ["-c", 'source "$0" && printf "%s" "$BETA_MCP_URL"', TARGET_SH], {
  env: { PATH: process.env.PATH, BETA_TARGET: "live" },
  encoding: "utf8",
}).trim()
const LIVE_PORT = `:${new URL(LIVE_URL).port}`

function makeHarness({ envUrl = "http://127.0.0.1:8898/", origin = "app://bundle", screen = "main-empty", listFails = false, failAfterEnter = false, existing = null, createsNew = true, appShows = "new-1" } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "first-run-test-"))
  const requests = []
  const actions = []
  let conversations = existing || [{ id: "old-1", messages: [{ role: "user", content: "pre-existing" }] }]
  let listCalls = 0

  const fakeFetch = async (url, opts = {}) => {
    requests.push(`${opts.method || "GET"} ${url}`)
    const u = new URL(url)
    if (u.pathname === "/user-state/conversations" && !opts.method) {
      listCalls++
      if (listFails && listCalls === 1) return { ok: false, json: async () => ({}) }
      return { ok: true, json: async () => ({ conversations }) }
    }
    const m = u.pathname.match(/^\/user-state\/conversations\/([^/]+)$/)
    if (m && opts.method === "DELETE") {
      conversations = conversations.filter((c) => c.id !== m[1])
      return { ok: true, json: async () => ({}) }
    }
    if (m) {
      const c = conversations.find((x) => x.id === m[1])
      return { ok: !!c, json: async () => c }
    }
    return { ok: false, json: async () => ({}) }
  }

  const locator = (kind) => ({
    first: () => locator(kind),
    count: async () => {
      if (kind === "setup-text") return screen === "setup" ? 1 : 0
      if (kind === "new-conv") return screen === "main-empty" ? 1 : 0
      if (kind === "chat-input") return screen !== "setup" ? 1 : 0
      return 0
    },
    waitFor: async () => {},
    isVisible: async () => false,
    click: async () => actions.push(`click:${kind}`),
    fill: async () => actions.push(`fill:${kind}`),
    press: async () => {
      actions.push(`press:${kind}`)
      if (createsNew) conversations.push({ id: "new-1", messages: [{ role: "user", content: TEST_QUESTION }] })
    },
    innerText: async () => {
      if (failAfterEnter) throw new Error("injected failure after the message was sent")
      return "a token bucket limits request rate"
    },
  })

  const page = {
    getByText: (t) => locator(String(t) === "Set up this Mac" ? "setup-text" : "text"),
    getByRole: (_r, o) => locator(/New Conversation/i.test(String(o?.name)) ? "new-conv" : "role"),
    getByLabel: () => locator("chat-input"),
    getByPlaceholder: () => locator("placeholder"),
    getByTestId: (id) => locator(id),
    locator: () => ({ ...locator("body"), count: async () => 0 }),
    evaluate: async (fn) => {
      if (String(fn).includes("localStorage")) return `http://page/#/chat/${appShows}`
      return { envUrl, origin }
    },
  }

  const stateFile = path.join(dir, "state.json")
  const lines = []
  let cdpUp = true
  const smoke = createSmoke({
    mcpBase: BASE,
    apiKey: "test-key", // pragma: allowlist secret
    userDataDir: path.join(dir, "userdata"),
    stateFile,
    fetch: fakeFetch,
    sleep: async () => {},
    waitForCdpReady: async () => cdpUp,
    connectPage: async () => page,
    log: (l) => lines.push(l),
  })
  return {
    smoke, requests, actions, lines, stateFile,
    state: () => JSON.parse(fs.readFileSync(stateFile, "utf8")),
    conversations: () => conversations,
    setCdp: (v) => { cdpUp = v },
    dispose: () => fs.rmSync(dir, { recursive: true }),
  }
}

test("normalizeBase: trailing slash, 127.0.0.1 vs localhost, path", () => {
  assert.equal(normalizeBase("http://127.0.0.1:8898/"), "http://localhost:8898")
  assert.equal(normalizeBase("HTTP://LocalHost:8898/x/y"), "http://localhost:8898")
  assert.notEqual(normalizeBase(LIVE_URL), normalizeBase(BASE))
  assert.equal(normalizeBase("file:///x"), null)
  assert.equal(normalizeBase(""), null)
})

test(`full flow against ${BASE} sends no request containing ${LIVE_PORT} and cleans up`, async () => {
  const h = makeHarness()
  try {
    assert.equal(await h.smoke.runStage("initial"), 0, h.lines.join("\n"))
    assert.equal(h.state().newConvId, "new-1")
    assert.ok(h.actions.includes("press:chat-input"), "chat was sent")
    assert.equal(await h.smoke.runStage("post-relaunch"), 0, h.lines.join("\n"))
    assert.ok(h.lines.some((l) => l.startsWith("PASS cleanup")))
    assert.deepEqual(h.conversations().map((c) => c.id), ["old-1"], "only the test conversation was deleted")
    assert.ok(h.requests.length > 0)
    assert.equal(h.requests.filter((r) => r.includes(LIVE_PORT)).length, 0, h.requests.join("\n"))
    assert.ok(h.requests.every((r) => r.split(" ")[1].startsWith(BASE)))
  } finally {
    h.dispose()
  }
})

test("a mismatched effective URL aborts before chat, naming both URLs", async () => {
  const h = makeHarness({ envUrl: LIVE_URL })
  try {
    assert.equal(await h.smoke.runStage("initial"), 1)
    const fail = h.lines.find((l) => l.startsWith("FAIL target-mismatch"))
    assert.ok(fail, h.lines.join("\n"))
    assert.ok(fail.includes(LIVE_URL) && fail.includes(BASE))
    assert.deepEqual(h.actions, [], "nothing was clicked, filled or sent")
    assert.deepEqual(h.requests, [], "no API request was made")
    assert.ok(!h.lines.some((l) => l.startsWith("PASS chat")))
  } finally {
    h.dispose()
  }
})

test("an unreadable effective URL also aborts", async () => {
  const h = makeHarness({ envUrl: null, origin: "file://" })
  try {
    assert.equal(await h.smoke.runStage("initial"), 1)
    assert.ok(h.lines.some((l) => l.startsWith("FAIL target-mismatch")))
    assert.deepEqual(h.actions, [])
  } finally {
    h.dispose()
  }
})

test("localhost vs 127.0.0.1 and a trailing slash are not a mismatch", async () => {
  const h = makeHarness({ envUrl: "http://127.0.0.1:8898/" })
  try {
    await h.smoke.runStage("initial")
    assert.ok(!h.lines.some((l) => l.includes("target-mismatch")))
  } finally {
    h.dispose()
  }
})

test("cleanup runs after an injected failure in the chat step", async () => {
  const h = makeHarness({ failAfterEnter: true })
  try {
    assert.equal(await h.smoke.runStage("initial"), 1)
    assert.ok(h.lines.some((l) => l.startsWith("FAIL chat")))
    assert.ok(h.requests.some((r) => r.startsWith("DELETE ") && r.includes("/new-1")), h.requests.join("\n"))
    assert.ok(!h.conversations().some((c) => c.id === "new-1"))
    assert.equal(h.requests.filter((r) => r.includes(LIVE_PORT)).length, 0)
  } finally {
    h.dispose()
  }
})

test("post-relaunch cleanup still runs when CDP never comes back", async () => {
  const h = makeHarness()
  try {
    await h.smoke.runStage("initial")
    h.setCdp(false)
    assert.equal(await h.smoke.runStage("post-relaunch"), 1)
    assert.ok(h.lines.some((l) => l.startsWith("FAIL relaunch")))
    assert.ok(h.requests.some((r) => r.startsWith("DELETE ") && r.includes("/new-1")))
  } finally {
    h.dispose()
  }
})

test("conversation id falls back to the TEST_QUESTION match when the baseline fetch fails", async () => {
  const h = makeHarness({ listFails: true })
  try {
    await h.smoke.runStage("initial")
    assert.equal(h.state().newConvId, "new-1")
  } finally {
    h.dispose()
  }
})

const oldMatch = (id) => ({ id, messages: [{ role: "user", content: TEST_QUESTION }] })
const deletes = (h) => h.requests.filter((r) => r.startsWith("DELETE "))

test("baseline present, no new conversation, old TEST_QUESTION conversation: nothing is deleted", async () => {
  const h = makeHarness({ existing: [oldMatch("old-q")], createsNew: false })
  try {
    await h.smoke.runStage("initial")
    await h.smoke.runStage("post-relaunch")
    assert.deepEqual(deletes(h), [], h.requests.join("\n"))
    assert.equal(h.state().newConvId, null)
    assert.deepEqual(h.conversations().map((c) => c.id), ["old-q"])
  } finally {
    h.dispose()
  }
})

test("baseline present, one new plus an old TEST_QUESTION conversation: only the new id is deleted", async () => {
  const h = makeHarness({ existing: [oldMatch("old-q")] })
  try {
    await h.smoke.runStage("initial")
    await h.smoke.runStage("post-relaunch")
    const d = deletes(h)
    assert.equal(d.length, 1, h.requests.join("\n"))
    assert.ok(d[0].includes("/new-1?"), d[0])
    assert.deepEqual(h.conversations().map((c) => c.id), ["old-q"])
  } finally {
    h.dispose()
  }
})

test("no baseline, app shows an existing conversation id: no DELETE, SKIP names the id", async () => {
  const h = makeHarness({ listFails: true, createsNew: false, appShows: "old-1" })
  try {
    await h.smoke.runStage("initial")
    assert.equal(h.state().newConvId, "old-1", "candidate recorded for information")
    assert.equal(h.state().newConvUnverified, true)
    await h.smoke.runStage("post-relaunch")
    assert.deepEqual(deletes(h), [], h.requests.join("\n"))
    const skip = h.lines.find((l) => l.startsWith("SKIP cleanup"))
    assert.ok(skip && skip.includes("old-1") && skip.includes("not proven"), h.lines.join("\n"))
    assert.ok(h.conversations().some((c) => c.id === "old-1"))
  } finally {
    h.dispose()
  }
})

test("no baseline, first-message match: recorded unverified, no DELETE, SKIP names the id", async () => {
  const h = makeHarness({ listFails: true, appShows: "nothing-listed" })
  try {
    await h.smoke.runStage("initial")
    assert.equal(h.state().newConvId, "new-1")
    assert.equal(h.state().newConvUnverified, true)
    await h.smoke.runStage("post-relaunch")
    assert.deepEqual(deletes(h), [], h.requests.join("\n"))
    const skip = h.lines.find((l) => l.startsWith("SKIP cleanup"))
    assert.ok(skip && skip.includes("new-1") && skip.includes("not proven"), h.lines.join("\n"))
    assert.ok(h.conversations().some((c) => c.id === "new-1"))
  } finally {
    h.dispose()
  }
})

test("state recorded against another base: cleanup skips, names both URLs, deletes nothing", async () => {
  const h = makeHarness()
  try {
    await h.smoke.runStage("initial")
    const st = h.state()
    assert.equal(st.newConvBase, BASE)
    fs.writeFileSync(h.stateFile, JSON.stringify({ ...st, newConvBase: LIVE_URL, cleaned: false }))
    const before = deletes(h).length
    await h.smoke.runStage("cleanup")
    assert.equal(deletes(h).length, before, h.requests.join("\n"))
    const skip = h.lines.filter((l) => l.startsWith("SKIP cleanup")).pop()
    assert.ok(skip && skip.includes(LIVE_URL) && skip.includes(BASE), h.lines.join("\n"))
    assert.ok(h.conversations().some((c) => c.id === "new-1"))
  } finally {
    h.dispose()
  }
})

test("cleanup stage is idempotent", async () => {
  const h = makeHarness()
  try {
    await h.smoke.runStage("initial")
    await h.smoke.runStage("post-relaunch")
    const before = h.requests.length
    await h.smoke.runStage("cleanup")
    assert.equal(h.requests.length, before, "second cleanup made no request")
  } finally {
    h.dispose()
  }
})

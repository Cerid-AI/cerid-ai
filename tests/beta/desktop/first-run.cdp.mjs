// Packaged-app first-run smoke — driven over the Chrome DevTools Protocol
// against a real installed Cerid AI.app, not a dev server.
//
// Invoked by tests/beta/desktop-smoke.sh, which owns the app's process
// lifecycle (launch, quit, relaunch) and launches the app with
//   CERID_DESKTOP_USER_DATA_DIR=<mktemp dir>   (app's userData, never the real one)
//   CERID_DESKTOP_SERVER_URL=$CERID_MCP_BASE   (the stack BETA_TARGET names)
// This script only talks to whatever is listening on 127.0.0.1:9222 and to
// $CERID_MCP_BASE, and prints one `PASS|FAIL|SKIP <name>` line per check.
//
// Safety: before ANY interaction it reads the app's effective server URL from
// the running renderer and, if that is not $CERID_MCP_BASE (an app build that
// lacks the override talks to the live stack), records FAIL target-mismatch
// and stops. Nothing is sent to a stack the harness did not name.
//
// Stages (a quit/relaunch drops the CDP connection this process holds):
//   --stage=initial       checks 1-5, writes the state file as ids become known
//   --stage=post-relaunch check 6, then cleanup (cleanup also runs on failure)
//   --stage=cleanup       cleanup only; needs the API, not the app. Idempotent.
//
// The logic is importable (createSmoke) so tests/beta/desktop/first-run.test.mjs
// can drive it against a stub page and stub fetch; the CLI runs only when this
// file is the entry point.

import { createRequire } from "node:module"
import { fileURLToPath, pathToFileURL } from "node:url"
import path from "node:path"
import fs from "node:fs"

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const E2E_DIR = process.env.CERID_SMOKE_E2E_DIR || path.resolve(__dirname, "..", "e2e")
const DEFAULT_REPORTS_DIR = process.env.CERID_SMOKE_REPORTS_DIR || path.resolve(__dirname, "..", "reports")

export const TEST_QUESTION = "In one sentence, what is a token bucket rate limiter?"

const realSleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

/** Canonical form for comparing two server URLs: lowercase origin, no path or
 *  trailing slash, 127.0.0.1 / ::1 treated as localhost. null when unparseable. */
export function normalizeBase(raw) {
  if (typeof raw !== "string" || !raw.trim()) return null
  let u
  try {
    u = new URL(raw.trim())
  } catch {
    return null
  }
  if (u.protocol !== "http:" && u.protocol !== "https:") return null
  let host = u.hostname.toLowerCase()
  if (host === "127.0.0.1" || host === "[::1]" || host === "::1") host = "localhost"
  const defPort = u.protocol === "http:" ? "80" : "443"
  const port = u.port && u.port !== defPort ? `:${u.port}` : ""
  return `${u.protocol}//${host}${port}`
}

/** Runs in the renderer (serialised by Playwright). Not used in Node. */
function readRendererTarget() {
  return {
    envUrl: (window.cerid && window.cerid.env && window.cerid.env.VITE_MCP_URL) || null,
    origin: window.location.origin,
  }
}

function requirePlaywrightFromE2e() {
  // createRequire's base only needs to exist so Node can walk up to
  // tests/beta/e2e/node_modules (a symlink to the real install) — NODE_PATH
  // alone isn't reliable for an ESM import.
  const require = createRequire(path.join(E2E_DIR, "package.json"))
  return require("playwright")
}

function textOfContent(content) {
  if (typeof content === "string") return content
  if (Array.isArray(content)) {
    return content.map((p) => (typeof p === "string" ? p : (p && p.text) || "")).join("")
  }
  return ""
}

function firstUserText(conv) {
  const msgs = Array.isArray(conv?.messages) ? conv.messages : []
  const m = msgs.find((x) => x && (x.role === "user" || x.sender === "user"))
  return m ? textOfContent(m.content ?? m.text).trim() : null
}

export function createSmoke(cfg) {
  const mcpBase = cfg.mcpBase
  const apiKey = cfg.apiKey || ""
  const userDataDir = cfg.userDataDir
  const stateFile = cfg.stateFile || path.join(DEFAULT_REPORTS_DIR, "desktop-smoke-state.json")
  const cdpUrl = cfg.cdpUrl || "http://127.0.0.1:9222"
  const doFetch = cfg.fetch || globalThis.fetch
  const sleep = cfg.sleep || realSleep
  const requirePlaywright = cfg.requirePlaywright || requirePlaywrightFromE2e
  const log = cfg.log || ((line) => console.log(line))

  const results = []
  function record(status, name, detail) {
    results.push({ status, name, detail })
    log(`${status} ${name}${detail ? ` — ${detail}` : ""}`)
  }

  function apiHeaders(extra = {}) {
    const headers = { ...extra }
    if (apiKey) headers["X-API-Key"] = apiKey
    return headers
  }

  // ── API (the only network the script itself does besides CDP on localhost) ──
  async function listConversations() {
    const res = await doFetch(`${mcpBase}/user-state/conversations`, { headers: apiHeaders() })
    if (!res.ok) return null
    const data = await res.json()
    return Array.isArray(data) ? data : (data.conversations ?? [])
  }

  async function fetchConversationIds() {
    const list = await listConversations()
    return list ? new Set(list.map((c) => c.id)) : null
  }

  async function deleteConversation(id) {
    const res = await doFetch(`${mcpBase}/user-state/conversations/${id}?permanent=true`, {
      method: "DELETE",
      headers: apiHeaders(),
    })
    return res.ok
  }

  async function conversationFirstUserText(c) {
    const inline = firstUserText(c)
    if (inline !== null) return inline
    try {
      const res = await doFetch(`${mcpBase}/user-state/conversations/${c.id}`, { headers: apiHeaders() })
      if (!res.ok) return null
      return firstUserText(await res.json())
    } catch {
      return null
    }
  }

  // ── state file ──
  function writeState(patch) {
    const next = { ...(readState() || {}), ...patch }
    fs.mkdirSync(path.dirname(stateFile), { recursive: true })
    fs.writeFileSync(stateFile, JSON.stringify(next, null, 2))
    return next
  }

  function readState() {
    try {
      return JSON.parse(fs.readFileSync(stateFile, "utf8"))
    } catch {
      return null
    }
  }

  // ── CDP ──
  async function waitForCdpReady(timeoutMs) {
    if (cfg.waitForCdpReady) return cfg.waitForCdpReady(timeoutMs)
    const deadline = Date.now() + timeoutMs
    while (Date.now() < deadline) {
      try {
        // A port that accepts the connection and never answers (the main
        // thread parked in a Keychain prompt, say) must not hold this loop past
        // its deadline: each probe gets five seconds of its own.
        const res = await fetch(`${cdpUrl}/json/version`, { signal: AbortSignal.timeout(5000) })
        if (res.ok) return true
      } catch {
        // not up yet, or this probe timed out
      }
      await sleep(500)
    }
    return false
  }

  async function connectPage() {
    if (cfg.connectPage) return cfg.connectPage()
    const { chromium } = requirePlaywright()
    const browser = await chromium.connectOverCDP(cdpUrl)
    const context = browser.contexts()[0]
    let page = context.pages()[0]
    if (!page) page = await context.waitForEvent("page", { timeout: 15000 })
    await page.bringToFront().catch(() => {})
    return page
  }

  /** The server the running app will actually send API calls to: the preload's
   *  window.cerid.env.VITE_MCP_URL in local mode (what the bundled UI reads at
   *  load), or the page origin when a remote SPA is loaded. */
  async function effectiveServerUrl(page) {
    try {
      const t = await page.evaluate(readRendererTarget)
      if (t?.envUrl) return t.envUrl
      if (t?.origin && /^https?:/.test(t.origin)) return t.origin
    } catch {
      // unreadable → treated as a mismatch by the caller
    }
    return null
  }

  /** true when the app targets the stack CERID_MCP_BASE names. Records
   *  FAIL target-mismatch (naming both URLs) otherwise. */
  async function targetMatches(page) {
    const eff = await effectiveServerUrl(page)
    const want = normalizeBase(mcpBase)
    if (eff && want && normalizeBase(eff) === want) return true
    record(
      "FAIL",
      "target-mismatch",
      `app targets ${eff ?? "an unreadable server URL"} but CERID_MCP_BASE is ${mcpBase}; ` +
        "refusing to interact (this app build may lack CERID_DESKTOP_SERVER_URL support)",
    )
    return false
  }

  // ── UI steps ──
  async function detectInitialScreen(page, timeoutMs) {
    // Polls (rather than a single long waitFor) so a fresh install and an
    // already-configured Mac are told apart quickly.
    const deadline = Date.now() + timeoutMs
    while (Date.now() < deadline) {
      if ((await page.getByText("Set up this Mac").first().count()) > 0) return "setup"
      if ((await page.getByRole("button", { name: /New Conversation/i }).count()) > 0) return "main-empty"
      if ((await page.getByLabel("Chat message input").count()) > 0) return "main-active"
      await sleep(400)
    }
    return "unknown"
  }

  async function runFirstRunAndPersisted(page) {
    try {
      const keyInput = page.getByPlaceholder(/CERID_API_KEY/i)
      await keyInput.waitFor({ state: "visible", timeout: 15000 })
      if (!apiKey) throw new Error("CERID_API_KEY is not set in the environment")
      await keyInput.fill(apiKey)

      await page.getByTestId("connection-test").click()

      // Broad match on purpose: the exact wording differs before/after Task
      // A1 — both are a successful probe.
      const connected = await page
        .getByText(/Connected/i)
        .first()
        .waitFor({ state: "visible", timeout: 15000 })
        .then(() => true)
        .catch(() => false)
      if (!connected) throw new Error("no connection confirmation appeared within 15s of Test connection")

      const saveBtn = page.getByTestId("connection-save")
      const saveVisible = await saveBtn.isVisible().catch(() => false)
      if (!saveVisible) {
        throw new Error(
          "Save & reconnect not visible after a successful test connection (Task A1 not in this build)",
        )
      }
      await saveBtn.click()

      // bridge.set() reloads the renderer; the reload lands back on wizard
      // step 0 with the now-stored key, which should collapse to the
      // connected view.
      const reconnected = await page
        .getByTestId("connection-ok")
        .first()
        .waitFor({ state: "visible", timeout: 20000 })
        .then(() => true)
        .catch(() => false)
      if (!reconnected) throw new Error("did not return to a connected state after Save & reconnect reloaded")

      record("PASS", "first-run", "")
    } catch (e) {
      record("FAIL", "first-run", e.message)
    }

    const connFile = path.join(userDataDir, "connection.json")
    const secretsDir = path.join(userDataDir, "secrets")
    for (let i = 0; i < 10 && !fs.existsSync(connFile); i++) await sleep(500)
    const connExists = fs.existsSync(connFile)
    let secretsCount = 0
    try {
      secretsCount = fs.readdirSync(secretsDir).length
    } catch {
      // secrets dir absent — count stays 0
    }
    if (connExists && secretsCount >= 1) {
      record("PASS", "persisted", `connection.json present, ${secretsCount} secret file(s)`)
    } else {
      record(
        "FAIL",
        "persisted",
        `connection.json ${connExists ? "present" : "missing"}, secrets dir has ${secretsCount} file(s)`,
      )
    }
  }

  async function runPermissions(page) {
    try {
      const nextBtn = page.getByTestId("desktop-setup-next")
      await nextBtn.waitFor({ state: "visible", timeout: 5000 })
      await nextBtn.click()

      const permStep = page.getByTestId("desktop-setup-permissions")
      await permStep.waitFor({ state: "visible", timeout: 10000 })

      const bodyText = await page.locator("body").innerText()
      const rowCount = await page.locator('[data-testid^="permission-row-"]').count()

      if (bodyText.includes("Error invoking remote method")) {
        record("FAIL", "permissions", 'renderer showed "Error invoking remote method"')
      } else if (rowCount < 4) {
        record("FAIL", "permissions", `only ${rowCount} permission categories listed (need at least 4)`)
      } else {
        record("PASS", "permissions", `${rowCount} categories listed`)
      }
    } catch (e) {
      record("FAIL", "permissions", e.message)
    }
  }

  /** Best-effort: click through whatever wizard step is currently showing
   *  until neither a "Next — …" button nor "I'll do this later" remain. */
  async function advanceToMainScreen(page) {
    for (let i = 0; i < 4; i++) {
      const nextBtn = page.getByTestId("desktop-setup-next")
      if (await nextBtn.isVisible().catch(() => false)) {
        await nextBtn.click()
        await sleep(400)
        continue
      }
      const laterBtn = page.getByRole("button", { name: /I.ll do this later/i })
      if (await laterBtn.isVisible().catch(() => false)) {
        await laterBtn.click()
        await sleep(400)
        continue
      }
      break
    }
  }

  /** Ids in the page that are conversation ids the API also lists: the URL and
   *  localStorage values (the app itself is the best witness of which
   *  conversation it just created). */
  async function idsFromApp(page, knownIds) {
    try {
      const blob = await page.evaluate(() => {
        const parts = [window.location.href]
        try {
          for (let i = 0; i < window.localStorage.length; i++) {
            parts.push(String(window.localStorage.getItem(window.localStorage.key(i)) || ""))
          }
        } catch {
          // storage unavailable
        }
        return parts.join("\n")
      })
      if (typeof blob !== "string") return []
      return [...knownIds].filter((id) => id && blob.includes(id))
    } catch {
      return []
    }
  }

  /** Which conversation did this run create? Tried in order: the app's own
   *  state, the API diff against the baseline, then the conversation whose
   *  first user message is TEST_QUESTION, among conversations new since the
   *  baseline. A pre-existing conversation is never returned while a baseline
   *  exists. With no baseline, a candidate (the app's id, or the sole
   *  TEST_QUESTION match in the whole list) may be returned for the operator's
   *  information but is always flagged unverified (unverifiedMatch).
   *
   *  Rule: a DELETE happens only for an id that is new relative to a fetched
   *  baseline, on the same normalised base. An unverified id is never deleted;
   *  cleanup() records a SKIP naming it. */
  let unverifiedMatch = false
  async function identifyConversation(page, baselineIds) {
    unverifiedMatch = !baselineIds
    let list
    try {
      list = await listConversations()
    } catch {
      return null
    }
    if (!list) return null
    const afterIds = new Set(list.map((c) => c.id))
    const added = baselineIds ? [...afterIds].filter((id) => !baselineIds.has(id)) : null

    const fromApp = (await idsFromApp(page, afterIds)).filter((id) => !baselineIds || !baselineIds.has(id))
    if (fromApp.length === 1) return fromApp[0]

    if (added && added.length === 1) return added[0]

    // With a baseline, only conversations new relative to it are candidates; an
    // old one whose first message is TEST_QUESTION is never taken. Without a
    // baseline the whole list is searched and the match is unverified.
    const pool = added ? list.filter((c) => added.includes(c.id)) : list
    const matches = []
    for (const c of pool) {
      if ((await conversationFirstUserText(c)) === TEST_QUESTION) matches.push(c.id)
    }
    if (matches.length !== 1) return null
    return matches[0]
  }

  async function runChat(page) {
    let baselineIds = null
    try {
      baselineIds = await fetchConversationIds()
    } catch {
      // identifyConversation falls back to matching TEST_QUESTION
    }
    writeState({ baselineIds: baselineIds ? [...baselineIds] : null })

    let chatFailed = false
    try {
      // .first(): the sidebar also carries an icon-only "New conversation"
      // button alongside the big empty-state one; an unscoped locator matches
      // both and Playwright throws on the ambiguity.
      const newConvBtn = page.getByRole("button", { name: /New Conversation/i }).first()
      const hasNewConvBtn = await newConvBtn
        .waitFor({ state: "visible", timeout: 8000 })
        .then(() => true)
        .catch(() => false)
      if (hasNewConvBtn) await newConvBtn.click()

      const input = page.getByLabel("Chat message input")
      await input.waitFor({ state: "visible", timeout: 10000 })
      await input.fill(TEST_QUESTION)
      await input.press("Enter")

      const stopBtn = page.getByRole("button", { name: "Stop generation" })
      await stopBtn.waitFor({ state: "visible", timeout: 10000 }).catch(() => {})
      await stopBtn.waitFor({ state: "hidden", timeout: 60000 }).catch(() => {})

      const bodyText = await page.locator("body").innerText()
      if (bodyText.includes("Error:")) {
        chatFailed = true
        record("FAIL", "chat", 'assistant reply contained "Error:"')
      } else {
        record("PASS", "chat", "")
      }
    } catch (e) {
      chatFailed = true
      record("FAIL", "chat", e.message)
    }

    // Capture even when the chat step failed: a message may have been sent.
    try {
      const id = await identifyConversation(page, baselineIds)
      if (id) writeState({ newConvId: id, newConvBase: mcpBase, newConvUnverified: unverifiedMatch })
    } catch {
      // cleanup reports the missing id
    }
    return chatFailed
  }

  /** Delete the conversation this run created. Idempotent via state.cleaned;
   *  needs only the API, so it runs whether or not the app is up.
   *  Rule: a DELETE happens only for an id that is new relative to a fetched
   *  baseline, on the same normalised base. An id recorded unverified (no
   *  baseline) is never deleted; it is reported for manual removal. */
  async function cleanup({ quietWhenNothingToDo = false } = {}) {
    const state = readState()
    if (state?.cleaned) return
    if (!state?.newConvId) {
      if (!quietWhenNothingToDo) {
        record("SKIP", "cleanup", "no new conversation id was captured, so nothing was deleted")
      }
      return
    }
    if (state.newConvUnverified) {
      record(
        "SKIP",
        "cleanup",
        `conversation ${state.newConvId} was not proven to be created by this run (no baseline conversation list), ` +
          `so it is left for manual removal; nothing was deleted`,
      )
      return
    }
    const recorded = normalizeBase(state.newConvBase)
    const current = normalizeBase(mcpBase)
    if (!recorded || !current || recorded !== current) {
      record(
        "SKIP",
        "cleanup",
        `conversation ${state.newConvId} was recorded against ${state.newConvBase ?? "an unknown server"} ` +
          `but CERID_MCP_BASE is ${mcpBase}; nothing was deleted`,
      )
      return
    }
    try {
      const ok = await deleteConversation(state.newConvId)
      if (ok) writeState({ cleaned: true })
      record(
        ok ? "PASS" : "FAIL",
        "cleanup",
        ok
          ? ""
          : `DELETE /user-state/conversations/${state.newConvId} failed`,
      )
    } catch (e) {
      record("FAIL", "cleanup", e.message)
    }
  }

  // ── stages ──
  async function runInitialStage() {
    // Fresh run: drop any leftover id/cleaned flag from a previous one.
    writeState({
      alreadySetUp: null,
      newConvId: null,
      newConvBase: null,
      newConvUnverified: false,
      baselineIds: null,
      cleaned: false,
      testQuestion: TEST_QUESTION,
    })
    let failed = false
    try {
      const cdpUp = await waitForCdpReady(30000)
      record(cdpUp ? "PASS" : "FAIL", "launch", cdpUp ? "" : "/json/version did not answer within 30s")
      if (!cdpUp) {
        for (const n of ["first-run", "persisted", "permissions", "chat"]) record("SKIP", n, "app never came up")
        return
      }

      const page = await connectPage()

      if (!(await targetMatches(page))) {
        for (const n of ["first-run", "persisted", "permissions", "chat"]) {
          record("SKIP", n, "skipped — target-mismatch")
        }
        return
      }

      const screen = await detectInitialScreen(page, 20000)
      const alreadySetUp = screen === "main-empty" || screen === "main-active"
      writeState({ alreadySetUp })

      if (alreadySetUp) {
        record(
          "SKIP",
          "first-run",
          'app already set up — "Set up this Mac" not shown; pass --reset to exercise the first-run flow',
        )
        record("SKIP", "persisted", "skipped — app already set up (see first-run)")
        record("SKIP", "permissions", "skipped — desktop setup wizard not shown because the app is already set up")
      } else if (screen === "setup") {
        await runFirstRunAndPersisted(page)
        await runPermissions(page)
        await advanceToMainScreen(page)
      } else {
        record("FAIL", "first-run", 'neither "Set up this Mac" nor the main chat screen appeared within 20s')
        record("SKIP", "persisted", "skipped — could not determine app state")
        record("SKIP", "permissions", "skipped — could not determine app state")
      }

      // Re-check right before sending anything: the first-run flow reloads the renderer.
      if (!(await targetMatches(page))) {
        record("SKIP", "chat", "skipped — target-mismatch")
        return
      }
      if (await runChat(page)) failed = true
    } catch (e) {
      failed = true
      record("FAIL", "initial-stage", e.message)
    } finally {
      // The post-relaunch stage normally deletes the conversation; when this
      // stage failed there may be no relaunch worth waiting for, so do it now.
      if (failed || results.some((r) => r.status === "FAIL")) await cleanup({ quietWhenNothingToDo: true })
    }
  }

  async function runPostRelaunchStage() {
    try {
      const cdpUp = await waitForCdpReady(30000)
      if (!cdpUp) {
        record("FAIL", "relaunch", "CDP endpoint did not answer within 30s after relaunch")
        return
      }
      const page = await connectPage()
      const screen = await detectInitialScreen(page, 15000)
      if (screen === "setup") {
        record("FAIL", "relaunch", 'the "Set up this Mac" screen was shown again after relaunch')
      } else if (screen === "unknown") {
        record("FAIL", "relaunch", "neither the setup screen nor the main chat screen appeared within 15s")
      } else {
        record("PASS", "relaunch", "")
      }
    } catch (e) {
      record("FAIL", "relaunch", e.message)
    } finally {
      await cleanup()
    }
  }

  async function runCleanupStage() {
    await cleanup({ quietWhenNothingToDo: true })
  }

  async function runStage(stage) {
    if (stage === "initial") await runInitialStage()
    else if (stage === "post-relaunch") await runPostRelaunchStage()
    else if (stage === "cleanup") await runCleanupStage()
    else throw new Error(`unknown --stage=${stage}`)
    return results.some((r) => r.status === "FAIL") ? 1 : 0
  }

  return { runStage, results, record, normalizeBase }
}

async function main() {
  const mcpBase = process.env.CERID_MCP_BASE
  // desktop-smoke.sh exports this from tests/beta/lib/target.sh, the one place
  // the harness keeps a port. No fallback: a stale default would point the
  // smoke at a stack other than the one BETA_TARGET names.
  if (!mcpBase) {
    console.error("first-run.cdp.mjs: CERID_MCP_BASE is not set — run via tests/beta/desktop-smoke.sh")
    process.exit(2)
  }
  const userDataDir = process.env.CERID_DESKTOP_USER_DATA_DIR
  if (!userDataDir) {
    console.error(
      "first-run.cdp.mjs: CERID_DESKTOP_USER_DATA_DIR is not set — refusing to guess the app's real userData; run via tests/beta/desktop-smoke.sh",
    )
    process.exit(2)
  }
  const stage = process.argv.find((a) => a.startsWith("--stage="))?.slice("--stage=".length) || "initial"
  const smoke = createSmoke({
    mcpBase,
    apiKey: process.env.CERID_API_KEY || "",
    userDataDir,
    stateFile: path.join(DEFAULT_REPORTS_DIR, "desktop-smoke-state.json"),
  })
  process.exit(await smoke.runStage(stage))
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  main().catch((e) => {
    console.error(`FAIL script-error — ${e.stack || e.message}`)
    process.exit(1)
  })
}

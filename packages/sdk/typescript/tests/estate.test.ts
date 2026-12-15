// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it, vi } from "vitest";

import { CeridClient } from "../src/index.js";
import type { QuerySource } from "../src/index.js";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

function client(fetchMock: typeof globalThis.fetch, extra: Record<string, string> = {}) {
  return new CeridClient({
    baseUrl: "http://localhost:8888",
    clientId: "cerid-clara",
    apiKey: "k", // pragma: allowlist secret
    clientKey: "client-key", // pragma: allowlist secret
    fetch: fetchMock,
    ...extra,
  });
}

function call(mock: ReturnType<typeof vi.fn>, i = 0): { url: string; init: RequestInit; headers: Record<string, string> } {
  const [url, init] = mock.mock.calls[i] as [string, RequestInit];
  return { url, init, headers: init.headers as Record<string, string> };
}

describe("spans", () => {
  it("sends the client key on every request and the operator key only on unmask", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({ store_ready: true, definite: { by_kind: {} }, candidate: { by_kind: {} }, enrichment_pending: 0 }))
      .mockResolvedValueOnce(jsonResponse({ values: { s_1: "123-45-6789" }, vault: [], missing: [] }));
    const c = client(fetchMock, { operatorKey: "operator-key" }); // pragma: allowlist secret
    await c.spans.stats();
    const unmasked = await c.spans.unmask(["s_1"], "operator deck");
    const stats = call(fetchMock, 0);
    expect(stats.url).toBe("http://localhost:8888/sdk/v1/spans/stats");
    expect(stats.headers["X-Client-Key"]).toBe("client-key");
    expect(stats.headers["X-Operator-Key"]).toBeUndefined();
    const unmask = call(fetchMock, 1);
    expect(unmask.url).toBe("http://localhost:8888/sdk/v1/spans/unmask");
    expect(unmask.init.method).toBe("POST");
    expect(unmask.headers["X-Operator-Key"]).toBe("operator-key");
    expect(JSON.parse(unmask.init.body as string)).toEqual({ span_ids: ["s_1"], reason: "operator deck" });
    expect(unmasked.values.s_1).toBe("123-45-6789");
  });

  it("adds, removes and lists registry entries with the operator key", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({ ok: true, kind: "ssn", last4: "7890", already_registered: false }))
      .mockResolvedValueOnce(jsonResponse({ ok: true, kind: "pin", removed: true }))
      .mockResolvedValueOnce(jsonResponse({ counts: [{ kind: "ssn", source: "operator", count: 1 }],
        operator_entries: [{ kind: "ssn", last4: "7890", source: "operator", added_at: "2026-12-08T10:00:00Z" }] }));
    const c = client(fetchMock, { operatorKey: "operator-key" }); // pragma: allowlist secret
    const added = await c.spans.registryAdd("ssn", "234-56-7890");
    const removed = await c.spans.registryRemove("pin", "4829");
    const listed = await c.spans.registryList();
    const add = call(fetchMock, 0);
    expect(add.url).toBe("http://localhost:8888/sdk/v1/spans/registry");
    expect(add.init.method).toBe("POST");
    expect(add.headers["X-Operator-Key"]).toBe("operator-key");
    expect(JSON.parse(add.init.body as string)).toEqual({ kind: "ssn", value: "234-56-7890", action: "add" });
    expect(added).toEqual({ ok: true, kind: "ssn", last4: "7890", already_registered: false });
    expect(JSON.parse(call(fetchMock, 1).init.body as string).action).toBe("remove");
    expect(removed.removed).toBe(true);
    const list = call(fetchMock, 2);
    expect(list.init.method).toBe("GET");
    expect(list.headers["X-Operator-Key"]).toBe("operator-key");
    expect(listed.operator_entries[0].last4).toBe("7890");
  });

  it("lists candidates and settles one", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse([{ candidate_id: "c_1", artifact_id: "a", owner_kind: "artifact",
        domain: "general", kind: "address", value: "12 Oak Street", context_masked: "[candidate address]" }]))
      .mockResolvedValueOnce(jsonResponse({ candidate_id: "c_1", state: "ordinary", chunks_rewritten: 0 }));
    const c = client(fetchMock);
    const [cand] = await c.spans.candidates({ limit: 5 });
    await c.spans.settle({ candidate_id: cand.candidate_id, verdict: "ordinary", by: "script", reason: "undecided" });
    expect(call(fetchMock, 0).url).toBe("http://localhost:8888/sdk/v1/spans/candidates?limit=5");
    expect(JSON.parse(call(fetchMock, 1).init.body as string).verdict).toBe("ordinary");
  });
});

describe("spans.mask", () => {
  it("posts the texts and returns the masked texts only", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ texts: ["SSN [ssn ••••6789]"] }));
    const out = await client(fetchMock).spans.mask(["SSN 123-45-6789"]);
    expect(call(fetchMock).url).toBe("http://localhost:8888/sdk/v1/spans/mask");
    expect(JSON.parse(call(fetchMock).init.body as string)).toEqual({ texts: ["SSN 123-45-6789"] });
    expect(call(fetchMock).headers["X-Operator-Key"]).toBeUndefined();
    expect(out.texts).toEqual(["SSN [ssn ••••6789]"]);
  });
});

describe("hub", () => {
  it("reads every hub surface under /sdk/v1", async () => {
    const fetchMock = vi.fn().mockImplementation(async () => jsonResponse([]));
    const c = client(fetchMock);
    await c.hub.artifacts({ domain: "anneal_runs", limit: 50 });
    await c.hub.briefs("weekly");
    await c.hub.automations();
    await c.hub.customAgents({ limit: 200 });
    await c.hub.workflows();
    const urls = fetchMock.mock.calls.map((args) => args[0]);
    expect(urls).toEqual([
      "http://localhost:8888/sdk/v1/artifacts?domain=anneal_runs&limit=50",
      "http://localhost:8888/sdk/v1/briefs?kind=weekly&limit=1",
      "http://localhost:8888/sdk/v1/automations",
      "http://localhost:8888/sdk/v1/custom-agents?limit=200",
      "http://localhost:8888/sdk/v1/workflows",
    ]);
  });

  it("returns the activity stream as a raw response", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response("event: heartbeat\ndata: {}\n\n", { status: 200 }));
    const response = await client(fetchMock).hub.activityStream();
    expect(call(fetchMock).url).toBe("http://localhost:8888/sdk/v1/agents/activity/stream");
    expect(call(fetchMock).headers.Accept).toBe("text/event-stream");
    expect(await response.text()).toContain("heartbeat");
  });
});

describe("conversations", () => {
  it("writes turns and reads them back", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({ saved: "c1", spans: { masked: 0 } }))
      .mockResolvedValueOnce(jsonResponse({ id: "c1", messages: [], sources: [], sources_dropped: 0 }));
    const c = client(fetchMock);
    const saved = await c.conversations.write({ id: "c1", messages: [{ role: "user", content: "hi" }] });
    await c.conversations.get("c1/../x");
    expect(saved.saved).toBe("c1");
    expect(call(fetchMock, 0).url).toBe("http://localhost:8888/sdk/v1/conversations");
    expect(call(fetchMock, 0).headers["Idempotency-Key"]).toBeTruthy();
    expect(call(fetchMock, 1).url).toBe("http://localhost:8888/sdk/v1/conversations/c1%2F..%2Fx");
  });
});

describe("query with metadata", () => {
  it("sends a metadata filter and types ranking and web fields on sources", async () => {
    const source: QuerySource = { content: "x", source_type: "external", source_url: "https://example.org",
      fetched_at: "2026-12-07T10:00:00Z", repo_sig: "cerid", importance: 0.8, ts: "2026-12-01" };
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ context: "", sources: [source], confidence: 0,
      domains_searched: [], total_results: 1, token_budget_used: 0, graph_results: 0, results: [] }));
    const out = await client(fetchMock).kb.query({ query: "q", metadata_filter: { repo_sig: "cerid" } });
    expect(JSON.parse(call(fetchMock).init.body as string).metadata_filter).toEqual({ repo_sig: "cerid" });
    expect(out.sources[0].source_type).toBe("external");
    expect(out.sources[0].repo_sig).toBe("cerid");
  });
});

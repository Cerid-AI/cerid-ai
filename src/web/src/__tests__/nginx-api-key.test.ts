// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

// The web port adds X-API-Key only after cerid-sso has accepted the caller.
// This reads nginx.conf as text. It does not prove nginx accepts the file.

import { readFileSync } from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const CONF = readFileSync(path.resolve(__dirname, '..', '..', 'nginx.conf'), 'utf8')
const KEY_INCLUDE = 'include /etc/nginx/conf.d/cerid-api-key.inc;'

const FORWARDED = [
  'proxy_set_header Host $http_host;',
  'proxy_set_header Origin $http_origin;',
  'proxy_set_header Sec-Fetch-Site $http_sec_fetch_site;',
  'proxy_set_header X-Cerid-Edge "local";',
]

function locations(src: string): Record<string, string> {
  const stripped = src.replace(/#[^\n]*/g, '')
  const found: Record<string, string> = {}
  const re = /location\s+([^{]+?)\s*\{/g
  let match: RegExpExecArray | null
  while ((match = re.exec(stripped))) {
    let depth = 1
    let i = match.index + match[0].length
    while (depth > 0 && i < stripped.length) {
      if (stripped[i] === '{') depth += 1
      else if (stripped[i] === '}') depth -= 1
      i += 1
    }
    found[match[1]] = stripped.slice(match.index + match[0].length, i - 1)
  }
  return found
}

describe('nginx API key injection', () => {
  const locs = locations(CONF)

  it('adds the key only on /api/mcp/, and only after the session check', () => {
    const holders = Object.entries(locs)
      .filter(([, body]) => body.includes(KEY_INCLUDE))
      .map(([name]) => name)

    expect(holders).toEqual(['/api/mcp/'])

    const api = locs['/api/mcp/']
    expect(api).toContain('auth_request /__auth_check;')
    expect(api).toContain('error_page 401 = @sign_in_required;')
  })

  it('forwards the headers the session issuer reads on both auth hops', () => {
    for (const name of ['= /__auth_check', '/__auth/']) {
      const body = locs[name]
      expect(body, name).toBeDefined()
      for (const line of FORWARDED) {
        expect(body, `${name} missing ${line}`).toContain(line)
      }
    }
  })

  it('forwards the client request URI from the auth subrequest', () => {
    // auth_request copies the parent's unparsed URI, so $request_uri in
    // /__auth_check is the browser's request. $uri would be /__auth_check.
    expect(locs['= /__auth_check']).toContain('proxy_set_header X-Original-URI $request_uri;')
    expect(CONF).not.toContain('$cerid_original_uri')
  })

  it('reaches the API only from the authenticated prefix and two exact health probes', () => {
    const reaching = Object.entries(locs)
      .filter(([, body]) => body.includes('cerid_mcp'))
      .map(([name]) => name)
      .sort()

    expect(reaching).toEqual([
      '/api/mcp/',
      '= /api/mcp/health/live',
      '= /api/mcp/health/ping',
    ])
    expect(locs['/api/mcp/']).toContain('auth_request /__auth_check;')
    expect(locs['= /api/mcp/health/ping']).not.toContain('auth_request')
    expect(locs['= /api/mcp/health/live']).not.toContain('auth_request')
  })
})

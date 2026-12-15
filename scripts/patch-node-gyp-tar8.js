#!/usr/bin/env node
// Copyright (c) 2026 Cerid AI. All rights reserved.
// SPDX-License-Identifier: FSL-1.1-ALv2

// node-gyp 12.4.0 streams the Node headers tarball into tar.extract().
// tar 8 dropped Node streams; extract() needs a file or an input, and the
// desktop and hub locks override tar to 8.0.5. Write the download to a file
// first, then extract that file. The same call works on tar 7.
//
// Run from packages/desktop or stacks/gateway/hub/desktop. npm ci --ignore-scripts
// skips postinstall, so the package scripts call this again before electron-builder.

'use strict'

const fs = require('fs')
const path = require('path')

const installJs = path.join(process.cwd(), 'node_modules', 'node-gyp', 'lib', 'install.js')

const streamed = `            await pipeline(
              res.body,
              // content checksum
              new ShaSum((_, checksum) => {
                const filename = path.basename(release.tarballUrl).trim()
                contentShasums[filename] = checksum
                log.verbose('content checksum', filename, checksum)
              }),
              tar.extract({
                strip: 1,
                cwd: tarExtractDir,
                filter: isValid,
                onwarn
              })
            )`

const filed = `            // tar 8 extract() reads a file or an input. It is not a Node stream.
            const tarFile = path.join(tarExtractDir, path.basename(release.tarballUrl))
            await pipeline(
              res.body,
              // content checksum
              new ShaSum((_, checksum) => {
                const filename = path.basename(release.tarballUrl).trim()
                contentShasums[filename] = checksum
                log.verbose('content checksum', filename, checksum)
              }),
              createWriteStream(tarFile)
            )
            await tar.extract({
              file: tarFile,
              strip: 1,
              cwd: tarExtractDir,
              filter: isValid,
              onwarn
            })`

if (!fs.existsSync(installJs)) {
  console.error(`patch-node-gyp-tar8: ${installJs} is not installed`)
  process.exit(1)
}

const source = fs.readFileSync(installJs, 'utf8')
if (source.includes(filed)) {
  process.exit(0)
}
if (!source.includes(streamed)) {
  console.error(`patch-node-gyp-tar8: ${installJs} has neither the tar 7 stream call nor the file extract`)
  process.exit(1)
}

fs.writeFileSync(installJs, source.replace(streamed, filed))

#!/usr/bin/env node
// Render the gallery for the password-protected local server from the store's materialised data.
import {join} from 'node:path'
import {renderGallery} from './render.mjs'

const workspace = process.argv[2]
if (!workspace) throw new Error('Usage: render-cli.mjs <workspace>')
console.log(JSON.stringify(await renderGallery(workspace,join(workspace,'experiences'),false)))

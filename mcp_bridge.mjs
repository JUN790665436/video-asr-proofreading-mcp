// Bridge the already-tested Host-plugin tool implementations to MCP server wrappers.
// Usage: node mcp_bridge.mjs <module-relative-path> <tool-name> < args.json
import { pathToFileURL } from 'node:url'
import { readFileSync } from 'node:fs'
import path from 'node:path'
const here = path.dirname(new URL(import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1'))
const [rel, toolName] = process.argv.slice(2)
const mod = await import(pathToFileURL(path.join(here, rel)).href)
const tools = new Map()
const ctx = {
  tools: { register(t) { tools.set(t.name, t); return () => tools.delete(t.name) } },
  attachments: { async saveImage({ data, mediaType, name }) { return { name, mediaType, bytes: data?.length ?? 0 } } },
}
const cleanup = mod.apply(ctx)
try {
  const args = JSON.parse(readFileSync(0, 'utf8') || '{}')
  const tool = tools.get(toolName)
  if (!tool) throw new Error('unknown tool ' + toolName)
  const out = await tool.execute(args)
  process.stdout.write(JSON.stringify(out))
} finally { try { cleanup() } catch {} }

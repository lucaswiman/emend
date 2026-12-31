// Pi's tool implementations run in an offline workspace. The Pi connected
// to the model gets the same definitions, forwarding execution over a socket.
import { readFileSync, writeSync } from "node:fs"
import { createConnection } from "node:net"
import { createInterface } from "node:readline"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import {
  createReadTool, createBashTool, createEditTool, createWriteTool,
} from "@earendil-works/pi-coding-agent"

const tools = [createReadTool, createBashTool, createEditTool, createWriteTool]
  .map(make => make("/project"))

async function worker() {
  const requests = createInterface({ input: process.stdin, crlfDelay: Infinity })
  for await (const line of requests) {
    const { name, id, params } = JSON.parse(line)
    let reply
    try {
      const tool = tools.find(t => t.name === name)
      if (!tool) throw new Error("Unexpected tool")
      reply = { id, value: await tool.execute(id, params) }
    } catch (error) {
      reply = { id, error: error.message || String(error) }
    }
    // In RPC mode Pi redirects extension logging to stderr. This is the worker's
    // actual transport, not a log message.
    const message = Buffer.from(JSON.stringify(reply) + "\n")
    for (let n = 0; n < message.length; ) n += writeSync(1, message, n, message.length - n)
  }
  process.exit(0)
}

export default async function (pi) {
  if (process.env.EMEND_PI_WORKER === "1") return worker()
  const root = dirname(fileURLToPath(import.meta.url))
  const socket = createConnection(join(root, "socket"))
  const answers = createInterface({ input: socket, crlfDelay: Infinity })[Symbol.asyncIterator]()
  let pending = Promise.resolve()
  for (const tool of tools) {
    pi.registerTool({
      ...tool,
      execute(id, params) {
        const call = pending.then(async () => {
          socket.write(JSON.stringify({ name: tool.name, id, params }) + "\n")
          const line = await answers.next()
          if (line.done) throw new Error("Pi workspace disconnected")
          const reply = JSON.parse(line.value)
          if (reply.id !== id) throw new Error("Out of order Pi workspace reply")
          if (reply.error) throw new Error(reply.error)
          return reply.value
        })
        pending = call.catch(() => {})
        return call
      },
    })
  }
  // Enforce the observer's cutoffs inside Pi too, before an over-budget
  // call can modify the file. Invalid requests still count as calls.
  const { max_calls, max_output } = JSON.parse(readFileSync(join(root, "limits.json"), "utf8"))
  let calls = 0, output = 0
  const allowed = new Set()
  pi.on("message_end", ({ message }) => {
    if (message.role === "assistant") output += message.usage?.output ?? 0
  })
  pi.on("tool_execution_start", ({ toolCallId }) => {
    if (++calls <= max_calls && output <= max_output) allowed.add(toolCallId)
  })
  pi.on("tool_call", ({ toolCallId }) => {
    if (!allowed.delete(toolCallId)) return { block: true, reason: "Session budget exhausted" }
  })
  let previous
  pi.on("before_provider_request", () => {
    const names = pi.getActiveTools()
    const current = JSON.stringify(names)
    if (current !== previous) console.error("EMEND_PI_TOOLS=" + current)
    previous = current
  })
  pi.on("agent_settled", () => { socket.end() })
}

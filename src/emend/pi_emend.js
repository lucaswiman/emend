// Single-session extension for emend-pi. Register only the requested server's
// tools, with the same names and schemas that a native Pi extension would use.
import { spawn } from "node:child_process"
import { createConnection } from "node:net"
import { createInterface } from "node:readline"

// Pi normally logs extension errors and continues. This launcher requires the
// exact tool set, so terminate the session before making a provider request.
function fail(error) {
  console.error("emend-pi: " + (error.message ?? error))
  process.exit(2)
}

async function registerServer(pi, server) {
  let input, output
  if (typeof server === "string") {
    input = output = createConnection(server)
  } else {
    const [command, ...args] = server
    const child = spawn(command, args, { stdio: ["pipe", "pipe", "inherit"] })
    child.on("error", fail)
    input = child.stdout
    output = child.stdin
  }
  output.on("error", fail)
  const close = () => { if (!output.writableEnded) output.end() }
  pi.on("agent_settled", close)
  pi.on("session_shutdown", close)
  const lines = createInterface({ input, crlfDelay: Infinity })[Symbol.asyncIterator]()
  let next = 0
  function send(message) {
    output.write(JSON.stringify({jsonrpc: "2.0", ...message}) + "\n")
  }
  async function request(method, params) {
    const id = ++next
    send({ id, method, params })
    for (;;) {
      const line = await lines.next()
      if (line.done) fail("emend disconnected")
      const reply = JSON.parse(line.value)
      if (reply.method && reply.id === undefined) continue  // notification
      if (reply.id !== id || reply.method) fail("Unexpected response from emend")
      if (reply.error) throw new Error(reply.error.message)
      return reply.result
    }
  }

  await request("initialize", {
    protocolVersion: "2025-06-18", capabilities: {},
    clientInfo: {name: "emend-pi", version: "1"},
  })
  send({ method: "notifications/initialized" })
  const { tools, nextCursor } = await request("tools/list", {})
  if (nextCursor) fail("Incomplete emend tool list")
  const taken = new Set(pi.getAllTools().map(tool => tool.name))
  for (const {name, description, inputSchema} of tools) {
    if (taken.has(name)) fail("Tool name already in use: " + name)
    taken.add(name)
    pi.registerTool({
      name, label: name, description, parameters: inputSchema,
      executionMode: "sequential",
      async execute(_id, params) {
        const result = await request("tools/call", {name, arguments: params})
        if (result.isError) throw new Error(result.content.map(c => c.text).join("\n"))
        return {content: result.content, details: result.structuredContent}
      },
    })
  }
}

export default function (pi) {
  pi.registerFlag("emend-config", { type: "string", description: "Session settings from emend-pi" })
  let config, reported = false
  pi.on("session_start", async () => {
    try {
      config = JSON.parse(pi.getFlag("emend-config"))
      if (config.server) await registerServer(pi, config.server)
    } catch (error) {
      fail(error)
    }
  })
  pi.on("before_provider_request", () => {
    const names = pi.getActiveTools()
    if (names.length !== config.tools.length || config.tools.some(name => !names.includes(name))) {
      fail("Unexpected active tools: " + names.join(", "))
    }
    if (!reported) console.error("EMEND_PI_TOOLS=" + JSON.stringify(names))
    reported = true
  })

  // Enforce limits inside Pi before an over-budget call could modify a file.
  // Invalid requests also produce tool_execution_start and count as calls.
  let calls = 0, output = 0
  const allowed = new Set()
  pi.on("message_end", ({ message }) => {
    if (message.role === "assistant") output += message.usage?.output ?? 0
  })
  pi.on("tool_execution_start", ({ toolCallId }) => {
    if (++calls <= config.max_calls && output <= config.max_output) allowed.add(toolCallId)
  })
  pi.on("tool_call", ({ toolCallId }) => {
    if (!allowed.delete(toolCallId)) return { block: true, reason: "Session budget exhausted" }
  })
}

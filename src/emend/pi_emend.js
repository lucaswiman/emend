// Expose emend's MCP tools under their original names in Pi. Only connect to
// the stdio command supplied by emend-pi. There is no server discovery.
import { spawn } from "node:child_process"
import { createInterface } from "node:readline"

export default function (pi) {
  pi.registerFlag("emend-stdio", { type: "string", description: "emend MCP command as a JSON array" })
  pi.on("session_start", async () => {
    const [command, ...args] = JSON.parse(pi.getFlag("emend-stdio"))
    const server = spawn(command, args, { stdio: ["pipe", "pipe", "inherit"] })
    const lines = createInterface({input: server.stdout, crlfDelay: Infinity})[Symbol.asyncIterator]()
    let next = 0
    function send(message) {
      server.stdin.write(JSON.stringify({jsonrpc: "2.0", ...message}) + "\n")
    }
    async function request(method, params) {
      const id = ++next
      send({ id, method, params })
      for (;;) {
        const line = await lines.next()
        if (line.done) throw new Error("emend disconnected")
        const reply = JSON.parse(line.value)
        if (reply.method && reply.id === undefined) continue  // notification
        if (reply.id !== id || reply.method) throw new Error("Unexpected response from emend")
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
    if (nextCursor) throw new Error("Incomplete emend tool list")
    const taken = new Set(pi.getAllTools().map(tool => tool.name))
    for (const {name} of tools) {
      if (taken.has(name)) throw new Error("Tool name already in use: " + name)
      taken.add(name)
    }

    // Apply edits in request order even when Pi issues several calls in a turn.
    let pending = Promise.resolve()
    for (const {name, description, inputSchema} of tools) {
      pi.registerTool({
        name, label: name, description, parameters: inputSchema,
        execute(_id, params) {
          const call = pending.then(() => request("tools/call", {name, arguments: params}))
          pending = call.catch(() => {})
          return call.then(result => {
            if (result.isError) throw new Error(result.content.map(c => c.text).join("\n"))
            return {content: result.content, details: result.structuredContent}
          })
        },
      })
    }
    pi.on("agent_settled", () => server.stdin.end())
  })
}

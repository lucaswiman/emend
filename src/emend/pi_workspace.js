// Pi's tool implementations run in an offline workspace. The Pi connected
// to the model gets the same definitions, forwarding execution over a socket.
import { writeSync } from "node:fs"
import { createConnection } from "node:net"
import { createInterface } from "node:readline"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import {
  createReadTool, createBashTool, createEditTool, createWriteTool,
} from "@earendil-works/pi-coding-agent"

const project = "/project"
const tools = [createReadTool, createBashTool, createEditTool, createWriteTool]
  .map(make => make(project))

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
    for (let n = 0; n < message.length; ) {
      try {
        n += writeSync(1, message, n, message.length - n)
      } catch (error) {
        // Pi opens stdout in nonblocking mode. A long result can fill the
        // socket while the reader is busy with other events.
        if (error.code !== "EAGAIN") throw error
        await new Promise(resolve => setTimeout(resolve, 1))
      }
    }
  }
  process.exit(0)
}

export default async function (pi) {
  if (process.env.EMEND_PI_WORKER === "1") return worker()
  const root = dirname(fileURLToPath(import.meta.url))
  // Pi advertises the inference process's cwd in the system prompt. Here
  // that's the random socket directory. Both tool workers run in /project.
  pi.on("before_agent_start", ({ systemPrompt }) => ({
    systemPrompt: systemPrompt.replaceAll(root, project),
  }))
  const socket = createConnection(join(root, "socket"))
  const answers = createInterface({ input: socket, crlfDelay: Infinity })[Symbol.asyncIterator]()
  pi.on("agent_settled", () => socket.end())
  for (const tool of tools) {
    pi.registerTool({
      ...tool,
      executionMode: "sequential",
      async execute(id, params) {
        socket.write(JSON.stringify({ name: tool.name, id, params }) + "\n")
        const line = await answers.next()
        if (line.done) throw new Error("Pi workspace disconnected")
        const reply = JSON.parse(line.value)
        if (reply.id !== id) throw new Error("Out of order Pi workspace reply")
        if (reply.error) throw new Error(reply.error)
        return reply.value
      },
    })
  }
}

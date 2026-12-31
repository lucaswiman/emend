"""A one-time, same-session reminder for the proof experiment only."""
from pathlib import Path

HOOK = '''export default function (pi) {
  let rejected = false
  let done = false
  pi.on("turn_end", event => {
    if (done || event.outcome !== "completed") return
    for (const result of event.toolResults) {
      if (result.toolName !== "mcp__emend__prove" || result.isError) continue
      const text = result.content.find(c => c.type === "text")?.text
      if (text === "VERIFIED" || text?.startsWith("Rejected. 0 attempts left.")) {
        done = true
        return
      }
      if (text?.startsWith("Rejected.")) rejected = true
    }
    if (!rejected || event.toolResults.length || event.message.stopReason !== "stop" || event.continue) return
    done = true
    return {
      entries: [...event.entries, {
        type: "custom_message",
        customType: "emend-proof-reminder",
        content: "Lean has not verified a proof yet. You can still use the remaining budget. If you see another approach, keep the steps that worked, isolate the first open goal and submit a complete proof with prove. You may stop if you are stuck.",
        display: true,
      }],
      continue: true,
    }
  })
}
'''


def attach(observe):
    """Install in the private directory already mounted for the proof stop hook."""
    def run(args, **limits):
        pos = args.index("--extension") + 1
        path = Path(args[pos])
        if path.name != "proof-stop.js":
            raise ValueError("Expected the proof stop extension")
        hook = path.with_name("proof-reminder.js")
        with hook.open("x") as out:
            out.write(HOOK)
        return observe([*args[:pos + 1], "--extension", str(hook), *args[pos + 1:]], **limits)
    return run

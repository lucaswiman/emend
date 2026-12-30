/- Print public theorem signatures from compiled modules, without proof terms.
   Use Lean's elaborated type so section variables and instance arguments survive. -/
import Lean

open Lean Meta

private def headName (e : Expr) : String :=
  match e.getAppFn with
  | .const (.str _ s) _ => s
  | _ => ""

private def signature (c : ConstantInfo) : MetaM Json := do
  let type ← ppExpr c.type
  forallTelescope c.type fun xs result => do
    let mut needs := #[]
    let mut explicit := 0
    for x in xs do
      let ty ← inferType x
      if (← x.fvarId!.getDecl).binderInfo == .default then
        explicit := explicit + 1
      if ← isProp ty then
        let n ← forallTelescope ty fun _ conclusion => pure (headName conclusion)
        unless n.isEmpty do needs := needs.push n
    return Json.mkObj [
      ("name", toJson c.name.toString),
      ("type", toJson type.pretty),
      ("explicit", toJson explicit),
      ("needs", toJson needs),
      ("head", toJson (headName result))]

def main (args : List String) : IO Unit := do
  initSearchPath (← findSysroot)
  let modules ← if args == ["--stdin"] then do
    let source ← (← IO.getStdin).readToEnd
    let (header, _, messages) ← Parser.parseHeader (Parser.mkInputContext source "<task>")
    if messages.hasErrors then throw <| IO.userError "Invalid Lean import header"
    pure ((Elab.headerToImports header false).map Import.module |>.toList.eraseDups.toArray)
  else pure (args.toArray.map String.toName)
  if modules.isEmpty then return
  let env ← importModules (modules.map fun m => { module := m }) {}
  let run : MetaM Unit := do
    for m in modules do
      let some idx := env.getModuleIdx? m | throwError "missing {m}"
      for name in env.header.moduleData[idx.toNat]!.constNames do
        if name.isInternal || name.isInternalDetail || isPrivateName name then continue
        let some c := env.find? name | continue
        unless c.isTheorem do continue
        IO.println (← signature c).compress
  let _ ← run.run'.toIO { fileName := "<premises>", fileMap := default } { env }

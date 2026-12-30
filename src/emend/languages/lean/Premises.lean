/- Print public theorem signatures from compiled modules, without proof terms.
   Use Lean's elaborated type so section variables and instance arguments survive. -/
import Lean

open Lean Meta

private def headName (e : Expr) : String :=
  match e.getAppFn with
  | .const (.str _ s) _ => s
  | _ => ""

-- Restrict chaining to propositions on a single type variable. For example
-- a result about X × Y or a concrete example must not become a rule for X.
-- Instances such as a topology can occur as implicit arguments.
private def onCarrier (e carrier : Expr) (instances : Array Expr) : Bool :=
  let args := e.getAppArgs
  e.getAppFn.isConst && args[0]? == some carrier &&
    (args.extract 1 args.size).all (instances.contains ·)

private def signature (c : ConstantInfo) : MetaM Json := do
  let type ← ppExpr c.type
  forallTelescope c.type fun xs result => do
    let mut needs := #[]
    let mut explicit := 0
    let mut instances := #[]
    let carrier := xs[0]?.getD (mkSort .zero)
    let mut unary := !xs.isEmpty
    for x in xs, i in [:xs.size] do
      let ty ← inferType x
      if (← x.fvarId!.getDecl).binderInfo == .default then
        explicit := explicit + 1
      if i == 0 then
        unary := ty.isSort
      else if ← isProp ty then
        unary := unary && onCarrier ty carrier instances
        let n ← forallTelescope ty fun _ conclusion => pure (headName conclusion)
        unless n.isEmpty do needs := needs.push n
      else
        unary := unary && onCarrier ty carrier instances &&
          (← x.fvarId!.getDecl).binderInfo == .instImplicit
        instances := instances.push x
    return Json.mkObj [
      ("name", toJson c.name.toString),
      ("type", toJson type.pretty),
      ("explicit", toJson explicit),
      ("unary", toJson (unary && onCarrier result carrier instances)),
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

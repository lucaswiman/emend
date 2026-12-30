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

-- Describe the arguments of a transfer theorem in terms of one arrow.
-- Slots 0, 1 are the source and target types, 2 is the map and 3 an
-- optional map back. Keep their order in relations such as LeftInverse.
private def transfer? (xs : Array Expr) (result : Expr) : MetaM (Option Json) := do
  let mut types := #[]
  let mut maps := #[]
  let mut instances := #[]
  let mut props := #[]
  let mut ends := #[]
  for x in xs do
    let ty ← inferType x
    let info := (← x.fvarId!.getDecl).binderInfo
    if ty.isSort then types := types.push x
    else if ← isProp ty then props := props.push ty
    else if ty.isArrow && types.contains ty.bindingDomain! && types.contains ty.bindingBody! then
      if info == .default then return none
      let pair := #[ty.bindingDomain!, ty.bindingBody!]
      if maps.isEmpty then ends := pair
      else if pair != ends.reverse then return none
      maps := maps.push x
    else if info == .instImplicit && types.any (onCarrier ty · instances) then
      instances := instances.push x
    else return none
  if types.size != 2 || maps.isEmpty || maps.size > 2 || ends[0]! == ends[1]! then return none
  let some target := ends.findIdx? (onCarrier result · instances) | return none
  let mut requirements : Array (Array Nat) := #[]
  for prop in props do
    if !prop.getAppFn.isConst then return none
    if let some idx := ends.findIdx? (onCarrier prop · instances) then
      requirements := requirements.push #[idx]
    else
      let mut slots : Array Nat := #[]
      for arg in prop.getAppArgs do
        if let some idx := maps.idxOf? arg then slots := slots.push (idx + 2)
        else if !instances.contains arg && !types.contains arg then return none
      if slots.isEmpty then return none
      requirements := requirements.push slots
  if !requirements.any (fun slots => slots.contains 2) then return none
  return some <| Json.mkObj [("target", toJson target), ("needs", toJson requirements)]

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
    let mut fields := [
      ("name", toJson c.name.toString),
      ("type", toJson type.pretty),
      ("explicit", toJson explicit),
      ("unary", toJson (unary && onCarrier result carrier instances)),
      ("needs", toJson needs),
      ("head", toJson (headName result))]
    if let some descriptor ← transfer? xs result then
      fields := ("transfer", descriptor) :: fields
    return Json.mkObj fields

def main (args : List String) : IO Unit := do
  initSearchPath (← findSysroot)
  let library := args == ["--library"]
  let modules ← if library || args == ["--stdin"] then do
    let source ← (← IO.getStdin).readToEnd
    let (header, _, messages) ← Parser.parseHeader (Parser.mkInputContext source "<task>")
    if messages.hasErrors then throw <| IO.userError "Invalid Lean import header"
    -- The full library includes implicit Init (unless the file says prelude).
    -- The small catalog built with --stdin covers explicit imports only.
    pure ((Elab.headerToImports header library).map Import.module |>.toList.eraseDups.toArray)
  else pure (args.toArray.map String.toName)
  if modules.isEmpty then return
  let env ← importModules (modules.map fun m => { module := m }) {}
  let run : MetaM Unit := do
    for m in (if library then env.allImportedModuleNames else modules) do
      let some idx := env.getModuleIdx? m | throwError "missing {m}"
      for name in env.header.moduleData[idx.toNat]!.constNames do
        if name.isInternal || name.isInternalDetail || isPrivateName name then continue
        let some c := env.find? name | continue
        unless c.isTheorem do continue
        if library then
          -- Search the entire import closure by the constants in the type.
          -- Inspect no proof terms. Only the shortlisted types need printing.
          IO.println (toJson (name.toString, c.type.getUsedConstants.map Name.toString)).compress
        else
          IO.println (← signature c).compress
  let _ ← run.run'.toIO { fileName := "<premises>", fileMap := default } { env }

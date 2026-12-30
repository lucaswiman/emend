/- Run with the project's own Lean. The complete candidate arrives on stdin.
   Keep the helper's imports separate from the module being checked. -/
import Lean.Elab.Frontend
import Lean.Modifiers
import Lean.Util.CollectAxioms
import Lean.Elab.InfoTree.Util
import Lean.Widget.InteractiveGoal
import Lean.Meta.ForEachExpr

open Lean Elab

-- A predicate's type alone often just says "Prop". Give one layer of its
-- definition, or its structure fields. Never inspect theorem proof terms.
private def predicateInfo? (name : Name) : MetaM (Option (String × Array Name)) := do
  let env ← getEnv
  let some c := env.find? name | return none
  if c.isTheorem || name == ``And || name == ``Iff || name == ``Not then return none
  Meta.withLCtx {} #[] <| Meta.forallTelescope c.type fun xs result => do
    unless result.isProp do return none
    if isStructure env name then
      let fields := (getStructureFields env name).toList.map Name.toString
      if fields.isEmpty then return none
      return some (s!"{name} fields: {String.intercalate ", " fields}", #[])
    let .defnInfo d := c | return none
    for x in xs do
      let binder ← x.fvarId!.getDecl
      if binder.binderInfo == .default && binder.userName.isAnonymous then return none
    let body := d.value.beta xs
    -- Predicate definitions can contain inline proofs, including atomic
    -- ones that pp.proofs would still print. Omit the whole definition.
    let safe ← (Meta.forEachExpr body fun e => do
      guard !(← Meta.isProof e) : OptionT MetaM Unit).run
    if safe.isNone then return none
    let lhs ← Meta.ppExpr (mkAppN (mkConst name (c.levelParams.map Level.param)) xs)
    let rhs ← Meta.ppExpr body
    let text := s!"{lhs} := {rhs}"
    return if text.length ≤ 260 then some (text, body.getUsedConstants) else none

private def goalFocus (id : MVarId) (type : Expr) : MetaM Json := id.withContext do
  let env ← getEnv
  -- Sharing a carrier (e.g. Real) is insufficient evidence for a hint.
  -- Keep predicates and operations on the carrier for premise retrieval.
  let visible := fun (n : Name) =>
    !n.isInternal && !n.isInternalDetail && !isPrivateName n && !Meta.isInstanceCore env n &&
      !(env.getProjectionFnInfo? n).any (·.fromClass) &&
      (env.find? n).any (fun c => let r := c.type.getForallBody; !r.isSort || r.isProp)
  let publicNames := fun (e : Expr) => e.getUsedConstants.filter visible
  let target := publicNames type
  let mut names := #[]
  for decl in ← getLCtx do
    if !decl.isImplementationDetail && (← Meta.isProp decl.type) then
      names := names ++ publicNames decl.type
  -- A proof of a stronger structure can use lemmas about its parents.
  for n in names.toList.eraseDups do
    if isStructure env n then
      names := names ++ (← getAllParentStructures n).filter visible
  let context := names.toList.eraseDups
  let mut targetKeys := target.toList
  let mut contextKeys := context
  let mut definitions := #[]
  for n in (target.toList ++ context).eraseDups do
    if definitions.size ≥ 5 then break
    if let some (text, used) ← predicateInfo? n then
      definitions := definitions.push text
      -- Only expand the original keys, and only through definitions safe
      -- to display. This also bounds work for recursive predicates.
      let extra := used.toList.filter visible
      if target.contains n then targetKeys := targetKeys ++ extra
      if context.contains n then contextKeys := contextKeys ++ extra
  return Json.mkObj [("target", toJson (targetKeys.eraseDups.map Name.toString)),
                     ("context", toJson (contextKeys.eraseDups.map Name.toString)),
                     ("definitions", toJson definitions)]

-- Use Lean's own name sanitization and pretty printer. This keeps shadowed
-- locals distinct and handles notation, instances and multiline types.
private def goalJson (id : MVarId) (explain : Bool) : MetaM Json := do
  let g ← Widget.goalToInteractive id
  -- Arrays preserve binder order across Lean's key-sorted JSON objects.
  let locals := g.hyps.toList.flatMap fun h =>
    h.names.toList.map fun name =>
      Json.arr #[toJson name, toJson h.type.stripTags, toJson (h.val?.map (·.stripTags))]
  let mut fields := [("goal", toJson g.type.stripTags), ("locals", toJson locals),
                     ("case", toJson g.userName?)]
  -- Preview only a top-level And. Let Lean print each side with the same
  -- sanitized binders as the original goal, without recompiling the file.
  let type := (← instantiateMVars (← id.getType)).consumeMData
  if explain then
    -- Context hints must not turn a recoverable elaboration error into a
    -- failed compiler request (e.g. an unresolved local metavariable).
    try
      fields := ("focus", ← goalFocus id type) :: fields
    catch _ => pure ()
  if type.isAppOfArity ``And 2 then
    let parts ← id.withContext do
      type.getAppArgs.mapM fun arg => do
        let sub ← Meta.mkFreshExprMVar (some arg)
        return (← Widget.goalToInteractive sub.mvarId!).type.stripTags
    fields := ("conjuncts", toJson parts) :: fields
  return Json.mkObj fields

private def stateJson (phase : String) (pos : Position) (goals : List Json) : Json :=
  Json.mkObj [("phase", toJson phase), ("line", toJson pos.line),
              ("column", toJson pos.column), ("goals", toJson goals)]

-- Prefer an actionable error over an unsolved-goals summary for its block.
private def proofError? (tree : Language.SnapshotTree) (fm : FileMap)
    (start stop : String.Pos.Raw) : Option Message := Id.run do
  let mut fallback := none
  for snap in tree.getAll do
    for msg in snap.diagnostics.msgLog.unreported do
      if msg.isSilent || msg.severity != .error then continue
      let pos := fm.ofPosition msg.pos
      -- A promoted sorry warning still permits inspecting the hole. Other
      -- errors in the statement can leave synthetic goals, so keep them.
      if msg.kind == `hasSorry then continue
      if start ≤ pos && pos < stop then
        if msg.kind != `Tactic.unsolvedGoals then return some msg
        fallback := some msg
      else if fallback.isNone then fallback := some msg
  return fallback

-- If a partial proof contains an explicit hole, show the context at the
-- first hole. A bare sorry, a lone "by sorry", or an admitted dependency
-- keeps the initial state of the declaration.
private def admissionPos? (tree : InfoTree) (fm : FileMap)
    (start stop : String.Pos.Raw) : Option String.Pos.Raw := Id.run do
  let some hole := tree.foldInfo (init := none) fun _ info found =>
    found.orElse fun _ => do
      let kind := info.stx.getKind
      guard (kind == `Lean.Parser.Tactic.tacticSorry || kind == `Lean.Parser.Tactic.tacticAdmit ||
             kind == `Lean.Parser.Term.sorry)
      let r ← info.range?
      guard (start ≤ r.start && r.stop ≤ stop)
      return r.start
    | return none
  for g in tree.goalsAt? fm start do
    let stx := g.tacticInfo.stx
    if stx.isToken "by" && stx.getTrailingTailPos? == some hole then return some start
  return some hole

-- Command-line snapshots release the parser state after each command, but
-- retain the elaboration tree and diagnostics needed for the selected proof.
private def containsPos (pos : String.Pos.Raw) : InfoTree → Bool
  | .context _ t => containsPos pos t
  | .node info _ => info.contains pos
  | .hole _ => false

private abbrev SelectedCommand := Language.Lean.CommandParsedSnapshot × InfoTree

private def commandAt? (snap : Language.Lean.InitialSnapshot) (start : String.Pos.Raw) :
    Option SelectedCommand :=
  (Language.Lean.foldCmdSnaps? snap none fun found cmd =>
    found.orElse fun _ => do
      let tree ← cmd.elabSnap.infoTreeSnap.get.infoTree?
      guard (containsPos start tree)
      return (cmd, tree)).join

-- A declaration range can include auxiliary declarations introduced by
-- `where`. The proof ends at the term child of `:= term` in Lean's syntax.
private def proofEnd? (tree : InfoTree) (start : String.Pos.Raw) : Option Nat :=
  tree.foldInfo (init := none) fun _ info found =>
    found.orElse fun _ => do
      let .ofCommandInfo cmd := info | none
      let val ← cmd.stx.find? (·.isOfKind ``Lean.Parser.Command.declValSimple)
      let r ← val[1].getRange?
      guard (r.start == start)
      return r.stop.byteIdx

-- A replacement may end in comments, which are not part of the term. Each
-- must close within the replacement, or it would hide the source after it.
private def isTrivia (input : String) (start stop : String.Pos.Raw) (env : Environment) : Bool :=
  let next := ((input.pos! stop).skipWhile fun c => c == ' ' || c == '\t').get?
  let newline := if next.getD '\n' == '\n' then "\n" else ""
  let text := String.Pos.Raw.extract input start stop ++ newline
  let ctx := Parser.mkInputContext (text ++ "x") "<proof>"
  let state := Parser.whitespace.run ctx { env, options := {} } {} (Parser.mkParserState ctx.inputString)
  !state.hasError && state.pos == text.rawEndPos

private def proofState? (cmd : SelectedCommand) (fm : FileMap)
    (start stop : String.Pos.Raw) (dependsOnSorry explain : Bool) : IO (Option Json) := do
  let (parsed, tree) := cmd
  let (atPos, phase) ← do
    if let some err := proofError? (Language.toSnapshotTree parsed.elabSnap) fm start stop then
      let pos := fm.ofPosition err.pos
      unless start ≤ pos && pos < stop do return none
      pure (pos, if err.kind == `Tactic.unsolvedGoals then "after" else "before")
    else
      -- Another command may have failed. Only expose this command's own
      -- hole, or the initial state for a known transitive sorry dependency.
      let hole := admissionPos? tree fm start stop
      unless dependsOnSorry || hole.isSome do return none
      let pos := hole.getD start
      pure (pos, if pos == start then "initial" else "before")
  for g in tree.goalsAt? fm atPos do
    let ti := g.tacticInfo
    let some r := ti.stx.getRange? (canonicalOnly := true) | continue
    if r.start < start || r.stop > stop then continue
    let after := phase == "after"
    let gs := if after then ti.goalsAfter else ti.goalsBefore
    if gs.isEmpty then continue
    let ci := { g.ctxInfo with mctx := if after then ti.mctxAfter else ti.mctxBefore }
    let goals ← ci.runMetaM {} (gs.mapIdxM fun i goal => goalJson goal (explain && i == 0))
    return some (stateJson phase (fm.toPosition r.start) goals)
  -- A term proof need not have a tactic block. Expose its expected type.
  let some (ci, .ofTermInfo ti) := tree.smallestInfo? (fun i =>
    i.contains atPos && i.range?.any (fun r => start ≤ r.start && r.stop ≤ stop) &&
      match i with | .ofTermInfo t => t.expectedType?.isSome | _ => false)
    | return none
  let some expected := ti.expectedType? | return none
  let goal ← ci.runMetaM ti.lctx do
    goalJson (← Meta.mkFreshExprMVar expected).mvarId! explain
  return some (stateJson phase (fm.toPosition atPos) [goal])


private def report (status : String) (fields : List (String × Json) := []) : IO Unit :=
  IO.println <| (Json.mkObj <|
    [("emendVerification", toJson 1), ("version", toJson versionString),
     ("status", toJson status)] ++ fields).compress

unsafe def main (args : List String) : IO UInt32 := do
  let explain := args.head? == some "--explain"
  let args := if explain then args.drop 1 else args
  let startArg :: stopArg :: filename :: path := args | return 2
  let some start := startArg.toNat? | return 2
  let some stop := stopArg.toNat? | return 2
  let moduleName ← moduleNameOfFileName filename none
  let input ← (← IO.getStdin).readToEnd
  enableInitializersExecution
  let ctx := Parser.mkInputContext input filename
  let opts := Elab.async.set (Lean.internal.cmdlineSnapshots.set {} true) true
  let snap ← Language.Lean.process (fun h => pure <| .ok {
    imports := h.imports, isModule := h.isModule, mainModuleName := moduleName, opts
  }) none { ctx with }
  let hasErrors ← (Language.toSnapshotTree snap).runAndReport opts true
  if snap.processedResult.get.isNone then
    report "importFailed"
    return 1
  let selected := commandAt? snap ⟨start⟩
  let stateFields (dependsOnSorry : Bool) : IO (List (String × Json)) := do
    let some cmd := selected | return []
    let some state ← proofState? cmd ctx.fileMap ⟨start⟩ ⟨stop⟩ dependsOnSorry explain | return []
    return [("proof_state", state)]
  if hasErrors then
    report "rejected" (← stateFields false)
    return 1
  let some termEnd := selected.bind (fun (_, tree) => proofEnd? tree ⟨start⟩)
    | report "noRange"
      return 1
  let some cmd := Language.Lean.waitForFinalCmdState? snap | return 2
  let env := cmd.env.setExporting false
  let key := path.foldl Name.mkStr Name.anonymous
  let name := if env.contains key && (env.getModuleIdxFor? key).isNone then key
              else mkPrivateName env key
  let some (.thmInfo _) := env.find? name
    | report "notFound"
      return 1
  if (env.getModuleIdxFor? name).isSome then
    report "notFound"
    return 1
  let fileMap := ctx.fileMap
  let query : CoreM _ := do
    return (← findDeclarationRanges? name, ← collectAxioms name)
  let ((some ranges, axioms), _) ← query.toIO {fileName := filename, fileMap} {env}
    | report "noRange"
      return 1
  let declEnd := min termEnd (fileMap.ofPosition ranges.range.endPos).byteIdx
  let proofEnd := if declEnd < stop && isTrivia input ⟨declEnd⟩ ⟨stop⟩ env then stop else declEnd
  let fields ← if axioms.contains `sorryAx then stateFields true else pure []
  report "checked" <| fields ++ [
    ("theorem", toJson name.toString),
    ("nameEnd", toJson (fileMap.ofPosition ranges.selectionRange.endPos).byteIdx),
    ("end", toJson proofEnd),
    ("axioms", toJson ((axioms.qsort Name.lt).map Name.toString))]
  return 0

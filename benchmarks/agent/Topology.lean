/-
A workbook of short implications and transfers for Topology by Example.
Reference arguments and Lean proofs written by Codex for the emend benchmark.
Compiled against the library at de360b1492. The benchmark exposes only the
informal arguments and statements, one at a time.
-/
import TopologyByExample.Theorems.Connectedness
import TopologyByExample.Theorems.ConnectednessExtremes
import TopologyByExample.Theorems.Separation
import TopologyByExample.Theorems.SeparationVariants
import TopologyByExample.Theorems.CountableChainCondition
import TopologyByExample.Theorems.Compactness
import TopologyByExample.Theorems.CompactnessVariants
import TopologyByExample.Theorems.Paracompactness
import TopologyByExample.Theorems.UniqueSequentialLimits
import TopologyByExample.Theorems.SmallClasses
import TopologyByExample.Theorems.ArcConnectedness
import TopologyByExample.Theorems.CofiniteTopology

open Set Topology TopologicalSpace TopologyByExample
set_option autoImplicit false
universe u v

namespace EmendExamples

/-- Countability upgrades preconnectedness to strong connectedness. Use normality on disjoint
closed sets. -/
theorem ultra_countable (X : Type u) [TopologicalSpace X] [PreconnectedSpace X] [Countable X]
    [NormalSpace X] : UltraconnectedSpace X := by
  have : StronglyConnectedSpace X := stronglyConnectedSpace_of_preconnectedSpace_of_countable
  exact ultraconnectedSpace_of_normalSpace_of_stronglyConnectedSpace

/-- Normality makes the space ultraconnected. Now compactness gives a point to which every
sequence converges. -/
theorem ultra_compact (X : Type u) [TopologicalSpace X] [StronglyConnectedSpace X] [NormalSpace X]
    [CompactSpace X] : SeqCompactSpace X := by
  have : UltraconnectedSpace X := ultraconnectedSpace_of_normalSpace_of_stronglyConnectedSpace
  exact seqCompactSpace_of_compactSpace_of_ultraconnectedSpace

/-- A countable connected real image cannot contain two points. Use the strong connectedness
criterion. -/
theorem rigidity_functional (X : Type u) [TopologicalSpace X] [Countable X] [PreconnectedSpace X]
    [FunctionallyHausdorffSpace X] : Subsingleton X := by
  have : StronglyConnectedSpace X := stronglyConnectedSpace_of_preconnectedSpace_of_countable
  exact subsingleton_of_stronglyConnectedSpace_of_functionallyHausdorffSpace

/-- An extremally disconnected preconnected space is hyperconnected, incompatible with two
Hausdorff-separated points. -/
theorem rigidity_closed (X : Type u) [TopologicalSpace X] [PreconnectedSpace X]
    [ExtremallyDisconnected X] [T2Space X] : Subsingleton X := by
  have : PreirreducibleSpace X :=
    preirreducibleSpace_of_extremallyDisconnected_of_preconnectedSpace
  exact subsingleton_of_preirreducibleSpace_of_t2Space

/-- Perfect normality gives complete regularity. Strong connectedness rules out every nonconstant
real function. -/
theorem indiscrete_normal (X : Type u) [TopologicalSpace X] [StronglyConnectedSpace X]
    [PerfectlyNormalSpace X] : IndiscreteTopology X := by
  have : CompletelyRegularSpace X := completelyRegularSpace_of_perfectlyNormalSpace
  exact indiscreteTopology_of_stronglyConnectedSpace_of_completelyRegularSpace

/-- First force ultraconnectedness, then use the R₀ axiom to rule out distinct point closures. -/
theorem indiscrete_disjoint (X : Type u) [TopologicalSpace X] [NormalSpace X]
    [StronglyConnectedSpace X] [R0Space X] : IndiscreteTopology X := by
  have : UltraconnectedSpace X := ultraconnectedSpace_of_normalSpace_of_stronglyConnectedSpace
  exact indiscreteTopology_of_ultraconnectedSpace_of_r0Space

/-- Every locally finite family of nonempty opens is finite. Pass through countable compactness
and then use paracompactness. -/
theorem irreducible_refinement (X : Type u) [TopologicalSpace X] [PreirreducibleSpace X]
    [ParacompactSpace X] : CompactSpace X := by
  have : CountablyCompactSpace X :=
    countablyCompactSpace_of_countablyParacompactSpace_of_preirreducibleSpace
  exact compactSpace_of_paracompactSpace_of_countablyCompactSpace

/-- Use R₁ to get neighborhoods with compact closure. In a hyperconnected space such a closure is
the whole space. -/
theorem irreducible_local (X : Type u) [TopologicalSpace X] [PreirreducibleSpace X]
    [WeaklyLocallyCompactSpace X] [R1Space X] : CompactSpace X := by
  have : LocallyRelativelyCompactSpace X :=
    LocallyRelativelyCompactSpace.of_weaklyLocallyCompactSpace_of_r1Space
  exact compactSpace_of_preirreducibleSpace_of_locallyRelativelyCompactSpace

/-- Regularity and hereditary Lindelöfness give perfect normality. Use the countably compact
neighborhood criterion. -/
theorem perfect_first (X : Type u) [TopologicalSpace X] [CountablyCompactSpace X] [RegularSpace X]
    [HereditarilyLindelofSpace X] : FirstCountableTopology X := by
  have : PerfectlyNormalSpace X :=
    perfectlyNormalSpace_of_regularSpace_of_hereditarilyLindelofSpace
  exact firstCountableTopology_of_countablyCompactSpace_of_perfectlyNormalSpace

/-- Countability makes each closed set a countable intersection of opens. Apply the hereditary
conclusion for a perfectly normal Lindelöf space. -/
theorem perfect_hereditary (X : Type u) [TopologicalSpace X] [Countable X] [T1Space X]
    [NormalSpace X] [LindelofSpace X] : HereditarilyLindelofSpace X := by
  have : PerfectlyNormalSpace X := perfectlyNormalSpace_of_countable
  exact hereditarilyLindelofSpace_of_lindelofSpace_of_perfectlyNormalSpace

/-- First get a countable local base from weak local compactness and perfect normality. Apply the
almost discrete metrization criterion. -/
theorem almost_complete (X : Type u) [TopologicalSpace X] [AlmostDiscreteSpace X]
    [WeaklyLocallyCompactSpace X] [PerfectlyNormalSpace X] [T1Space X] :
    IsCompletelyMetrizableSpace X := by
  have : FirstCountableTopology X :=
    firstCountableTopology_of_weaklyLocallyCompactSpace_of_perfectlyNormalSpace
  exact isCompletelyMetrizableSpace_of_almostDiscreteSpace

/-- Constant sequences force points to be closed. Combine with first countability at the unique
nonisolated point. -/
theorem almost_unique (X : Type u) [TopologicalSpace X] [AlmostDiscreteSpace X]
    [UniqueSequentialLimitsSpace X] [FirstCountableTopology X] : IsCompletelyMetrizableSpace X :=
    by
  have : T1Space X := t1Space_of_uniqueSequentialLimitsSpace
  exact isCompletelyMetrizableSpace_of_almostDiscreteSpace

/-- Take the closure of a countable dense set, then use anticompactness on the resulting compact
space. -/
theorem anti_finite (X : Type u) [TopologicalSpace X] [AnticompactSpace X] [SeparableSpace X] (h :
    ∀ s : Set X, s.Countable → IsCompact (closure s)) : Finite X := by
  have : CompactSpace X := compactSpace_of_separableSpace_of_omegaBounded h
  exact AnticompactSpace.finite

/-- Use uniqueness to separate points at the T₁ level. A convergent sequence with its limit is
compact and thus finite. -/
theorem anti_sequence (X : Type u) [TopologicalSpace X] [AnticompactSpace X]
    [UniqueSequentialLimitsSpace X] : SequentiallyDiscreteSpace X := by
  have : T1Space X := t1Space_of_uniqueSequentialLimitsSpace
  exact AnticompactSpace.sequentiallyDiscreteSpace

/-- Pass from Hausdorffness to closed compact sets and then to uniqueness of sequential limits.
Apply the biconnected obstruction to paths. -/
theorem paths_biconnected (X : Type u) [TopologicalSpace X] [BiconnectedSpace X] [T2Space X] :
    TotallyPathDisconnectedSpace X := by
  have : KCSpace X := kcSpace_of_t2Space
  have : UniqueSequentialLimitsSpace X := uniqueSequentialLimitsSpace_of_kcSpace
  exact totallyPathDisconnectedSpace_of_biconnectedSpace_of_uniqueSequentialLimitsSpace

/-- The isolated point lies in every nonempty open set. Join any two points through it, then use
nonemptiness. -/
theorem paths_isolated (X : Type u) [TopologicalSpace X] [PreirreducibleSpace X] [HasIsolatedPoint
    X] [Nonempty X] : PathConnectedSpace X := by
  have : PathPreconnectedSpace X :=
    pathPreconnectedSpace_of_preirreducibleSpace_of_hasIsolatedPoint
  exact PathPreconnectedSpace.pathConnectedSpace

/-- Normal pseudocompact spaces have limit point compactness. Use T₁, then paracompactness. -/
theorem pseudocompact_global (X : Type u) [TopologicalSpace X] [PseudocompactSpace X] [NormalSpace
    X] [T1Space X] [ParacompactSpace X] : CompactSpace X := by
  have : CountablyCompactSpace X := countablyCompactSpace_of_limitPointCompact
    limitPointCompact_of_normalSpace_of_pseudocompactSpace
  exact compactSpace_of_paracompactSpace_of_countablyCompactSpace

/-- Push pseudocompactness forward. Normality on the target gives limit points of infinite sets,
and T₁ suffices to finish. -/
theorem pseudocompact_image (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [PseudocompactSpace X] [NormalSpace Y] [T1Space Y] {f : X → Y} (hf : Continuous f) (hs :
    Function.Surjective f) : CountablyCompactSpace Y := by
  have : PseudocompactSpace Y := PseudocompactSpace.of_surjective hf hs
  exact countablyCompactSpace_of_limitPointCompact
    limitPointCompact_of_normalSpace_of_pseudocompactSpace

/-- Pull back the clopen basis along the inducing map. Components in the domain are open and are
least neighborhoods. -/
theorem embedding_alexandrov (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [LocallyConnectedSpace X] [ZeroDimensionalSpace Y] {f : X → Y} (hf : IsInducing f) :
    AlexandrovDiscrete X := by
  have : ZeroDimensionalSpace X := zeroDimensionalSpace_of_isInducing hf
  exact alexandrovDiscrete_of_locallyConnectedSpace

/-- Transfer zero-dimensionality to the domain and then use local connectedness there. -/
theorem embedding_localpaths (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [LocallyConnectedSpace X] [ZeroDimensionalSpace Y] {f : X → Y} (hf : IsInducing f) :
    LocallyPathConnectedSpace X := by
  have : ZeroDimensionalSpace X := zeroDimensionalSpace_of_isInducing hf
  exact locallyPathConnectedSpace_of_locallyConnectedSpace_of_zeroDimensionalSpace

/-- Pull back total disconnectedness along the continuous injection. Now local connectedness makes
each singleton open. -/
theorem injection_discrete (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [LocallyConnectedSpace X] [TotallyDisconnectedSpace Y] {f : X → Y} (hf : Continuous f) (hi :
    Function.Injective f) : DiscreteTopology X := by
  have : TotallyDisconnectedSpace X := totallyDisconnectedSpace_of_injective hf hi
  exact discreteTopology_of_locallyConnectedSpace

/-- Pull back real separating functions along the injection, then use separation by neighborhoods
with disjoint closures. -/
theorem injection_separation (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [FunctionallyHausdorffSpace Y] {f : X → Y} (hf : Continuous f) (hi : Function.Injective f) :
    T25Space X := by
  have : FunctionallyHausdorffSpace X := FunctionallyHausdorffSpace.of_injective_continuous hi hf
  exact t25Space_of_functionallyHausdorffSpace

/-- Strong connectedness descends to the image. Separating two image points by a real function is
impossible. -/
theorem quotient_strong (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [StronglyConnectedSpace X] [FunctionallyHausdorffSpace Y] {f : X → Y} (hf : Continuous f) (hs
    : Function.Surjective f) : Subsingleton Y := by
  have : StronglyConnectedSpace Y := stronglyConnectedSpace_of_surjective hs hf
  exact subsingleton_of_stronglyConnectedSpace_of_functionallyHausdorffSpace

/-- The image is ultraconnected. Apply the R₀ obstruction to distinguishable points in the image. -/
theorem quotient_ultra (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [UltraconnectedSpace X] [R0Space Y] {f : X → Y} (hf : Continuous f) (hs : Function.Surjective
    f) : IndiscreteTopology Y := by
  have : UltraconnectedSpace Y := ultraconnectedSpace_of_surjective hs hf
  exact indiscreteTopology_of_ultraconnectedSpace_of_r0Space

/-- Use the image of a countable compact cover. Anticompactness makes each member finite. -/
theorem sigma_countable (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [SigmaCompactSpace X] [AnticompactSpace Y] {f : X → Y} (hf : Continuous f) (hs :
    Function.Surjective f) : Countable Y := by
  have : SigmaCompactSpace Y := sigmaCompactSpace_of_surjective hf hs
  exact AnticompactSpace.countable

/-- Project a countable compact cover onto the second factor and then apply anticompactness. -/
theorem sigma_product (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [Nonempty X] [Nonempty Y] [SigmaCompactSpace (X × Y)] [AnticompactSpace Y] : Countable Y := by
  have : SigmaCompactSpace Y := (sigmaCompactSpace_prod_iff.mp ‹SigmaCompactSpace (X × Y)›).2
  exact AnticompactSpace.countable

/-- Separability gives the countable chain condition. Transfer it to an open subspace and use its
disjoint open singletons. -/
theorem ccc_subspace (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [DiscreteTopology X] [SeparableSpace Y] {f : X → Y} (hf : IsOpenEmbedding f) : Countable X :=
    by
  exact countable_of_ccc_of_discreteTopology (ccc_of_isOpenEmbedding hf
    countableChainCondition_of_separableSpace)

/-- Hereditary Lindelöfness gives the countable chain condition. Transfer it through the
surjection and apply paracompactness. -/
theorem ccc_image (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [HereditarilyLindelofSpace X] [ParacompactSpace Y] {f : X → Y} (hf : Continuous f) (hs :
    Function.Surjective f) : LindelofSpace Y := by
  exact lindelofSpace_of_paracompactSpace_of_ccc (ccc_of_continuous_surjective hf hs
    countableChainCondition_of_hereditarilyLindelofSpace)

/-- The target is sequentially discrete by compactness of convergent sequences with their limits.
Use countable local bases in the domain. -/
theorem maps_local (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [AnticompactSpace Y] [T1Space Y] [FirstCountableTopology X] {f : X → Y} (hf : Continuous f) :
    IsLocallyConstant f := by
  have : SequentiallyDiscreteSpace Y := AnticompactSpace.sequentiallyDiscreteSpace
  exact SequentiallyDiscreteSpace.isLocallyConstant hf

/-- The isolated point supplies paths in the domain. Push those paths to the image, and use its
nonemptiness. -/
theorem maps_paths (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [PreirreducibleSpace X] [HasIsolatedPoint X] [Nonempty Y] {f : X → Y} (hf : Continuous f) (hs
    : Function.Surjective f) : PathConnectedSpace Y := by
  have : PathPreconnectedSpace X :=
    pathPreconnectedSpace_of_preirreducibleSpace_of_hasIsolatedPoint
  have : PathPreconnectedSpace Y := pathPreconnectedSpace_of_surjective hs hf
  exact PathPreconnectedSpace.pathConnectedSpace

end EmendExamples

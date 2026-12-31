/-
New exercises in deriving topological consequences from local hypotheses.
These comments and proofs are only for readers and reference checking.
Only the statements (anonymized) are supplied to the agent.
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
import TopologyByExample.Theorems.CollectionwiseNormal
import TopologyByExample.Theorems.Disconnectedness
import TopologyByExample.Theorems.CompactParacompactTransfers
import TopologyByExample.Theorems.FullNormality
import TopologyByExample.Theorems.FullNormalityTransfers
import TopologyByExample.Theorems.HasClosedPoint
import TopologyByExample.Theorems.Indiscrete
import TopologyByExample.Theorems.Metacompactness
import TopologyByExample.Theorems.NormalParacompactScattered
import TopologyByExample.Theorems.ParacompactScattered
import TopologyByExample.Theorems.Submetrizable
import TopologyByExample.Theorems.UltraconnectedMetacompact
import TopologyByExample.Theorems.ZeroSetCompactness
import TopologyByExample.Theorems.NormalCountablyMetacompact
import TopologyByExample.Theorems.SelectionImages
import TopologyByExample.Theorems.SigmaDiscreteBase

open Set Topology TopologicalSpace TopologyByExample
set_option autoImplicit false
universe u v

namespace EmendExamples

/-- A separable metacompact space is Lindelöf. Combine normality and T₁ for regularity. -/
theorem dev_covers (X : Type u) [TopologicalSpace X] [NormalSpace X] [T1Space X]
    [SeparableSpace X] [MetacompactSpace X] : FullyT4Space X := by
  have : LindelofSpace X := lindelofSpace_of_separableSpace_of_metacompactSpace
  have : RegularSpace X := regularSpace_of_t1Space_of_normalSpace
  have : ParacompactSpace X := paracompactSpace_of_regularSpace_of_lindelofSpace
  exact fullyT4Space_of_normalSpace_of_paracompactSpace

/-- Normality and countability force ultraconnectedness. A point-finite refinement gives compactness. -/
theorem dev_focal (X : Type u) [TopologicalSpace X] [PreconnectedSpace X] [Countable X]
    [NormalSpace X] [MetacompactSpace X] : SeqCompactSpace X := by
  have : StronglyConnectedSpace X := stronglyConnectedSpace_of_preconnectedSpace_of_countable
  have : UltraconnectedSpace X := ultraconnectedSpace_of_normalSpace_of_stronglyConnectedSpace
  have : CompactSpace X := compactSpace_of_ultraconnectedSpace_of_metacompactSpace
  exact seqCompactSpace_of_compactSpace_of_ultraconnectedSpace

/-- A locally connected scattered T₁ space would be discrete. -/
theorem dev_scattered (X : Type u) [TopologicalSpace X] [LocallyConnectedSpace X] [T1Space X]
    (h : ¬ ExtremallyDisconnected X) : ¬ ScatteredSpace X := by
  intro hs
  have : TotallyDisconnectedSpace X := ScatteredSpace.totallyDisconnectedSpace
  have : DiscreteTopology X := discreteTopology_of_locallyConnectedSpace
  exact h DiscreteTopology.extremallyDisconnected

/-- Normality upgrades countable metacompactness. The preirreducible hypothesis forces compactness. -/
theorem dev_refinement (X : Type u) [TopologicalSpace X] [CountablyMetacompactSpace X]
    [PreirreducibleSpace X] [LindelofSpace X] (h : ¬ CompactSpace X) : ¬ NormalSpace X := by
  intro hn
  have : CountablyParacompactSpace X := countablyParacompactSpace_of_normal_countablyMetacompact
  have : CountablyCompactSpace X :=
    countablyCompactSpace_of_countablyParacompactSpace_of_preirreducibleSpace
  have : MetacompactSpace X := metacompactSpace_of_lindelofSpace_of_countablyMetacompactSpace
  exact h compactSpace_of_metacompactSpace_of_countablyCompactSpace

/-- Regular Lindelöf spaces satisfy the countable point-finite refinement condition. -/
theorem cover_countable (X : Type u) [TopologicalSpace X] [RegularSpace X] [LindelofSpace X]
    : CountablyMetacompactSpace X := by
  have : ParacompactSpace X := ParacompactSpace.of_regularSpace_of_lindelofSpace
  have : MetacompactSpace X := metacompactSpace_of_paracompactSpace
  exact countablyMetacompactSpace_of_metacompactSpace

/-- Normal, separable examples without locally finite refinements cannot admit point-finite ones.
-/
theorem cover_separable (X : Type u) [TopologicalSpace X] [NormalSpace X] [SeparableSpace X]
    (h : ¬ ParacompactSpace X) : ¬ MetacompactSpace X := by
  intro hx
  have : LindelofSpace X := lindelofSpace_of_separableSpace_of_metacompactSpace
  have : CountablyMetacompactSpace X := countablyMetacompactSpace_of_metacompactSpace
  have : CountablyParacompactSpace X := countablyParacompactSpace_of_normal_countablyMetacompact
  exact h paracompactSpace_of_lindelofSpace_of_countablyParacompactSpace

/-- A regular compact Kolmogorov space satisfies full normality. -/
theorem star_compact (X : Type u) [TopologicalSpace X] [CompactSpace X] [RegularSpace X]
    [T0Space X] : FullyNormalSpace X := by
  have : T1Space X := t1Space_of_t0Space_of_regularSpace
  have : ParacompactSpace X := paracompactSpace_of_compactSpace
  have : NormalSpace X := normalSpace_of_paracompactSpace_of_regularSpace
  have : FullyT4Space X := fullyT4Space_of_normalSpace_of_paracompactSpace
  exact fullyNormalSpace_of_fullyT4Space_of_t1Space

/-- For countably compact Hausdorff spaces failure of star refinement rules out Lindelöfness. -/
theorem star_lindelof (X : Type u) [TopologicalSpace X] [T2Space X] [CountablyCompactSpace X]
    (h : ¬ FullyT4Space X) : ¬ LindelofSpace X := by
  intro hx
  have : CountablyParacompactSpace X := CountablyParacompactSpace.of_countablyCompactSpace
  have : ParacompactSpace X := paracompactSpace_of_lindelofSpace_of_countablyParacompactSpace
  have : NormalSpace X := normalSpace_of_paracompactSpace_of_t2Space
  exact h fullyT4Space_of_normalSpace_of_paracompactSpace

/-- Anticompactness upgrades a locally compact separable metacompact space to a countable one. -/
theorem finiteness_local (X : Type u) [TopologicalSpace X] [AnticompactSpace X]
    [LocallyCompactSpace X] [SeparableSpace X] [MetacompactSpace X] : Countable X := by
  have : WeaklyLocallyCompactSpace X := weaklyLocallyCompactSpace_of_locallyCompactSpace
  have : LindelofSpace X := lindelofSpace_of_separableSpace_of_metacompactSpace
  have : SigmaCompactSpace X := sigmaCompactSpace_of_lindelofSpace_of_weaklyLocallyCompactSpace
  exact AnticompactSpace.countable

/-- An infinite extremally disconnected Hausdorff compact space cannot be countable. -/
theorem finiteness_extreme (X : Type u) [TopologicalSpace X] [ExtremallyDisconnected X] [T2Space X]
    [CompactSpace X] (h : ¬ Finite X) : ¬ Countable X := by
  intro hx
  have : SequentiallyDiscreteSpace X := SequentiallyDiscreteSpace.of_extremallyDisconnected
  have : SeqCompactSpace X := seqCompactSpace_of_compactSpace_of_countable
  exact h SequentiallyDiscreteSpace.finite

/-- Normal metacompact hyperconnected spaces are countably compact. -/
theorem refinement_limit (X : Type u) [TopologicalSpace X] [NormalSpace X] [MetacompactSpace X]
    [PreirreducibleSpace X] : CountablyCompactSpace X := by
  have : CountablyMetacompactSpace X := countablyMetacompactSpace_of_metacompactSpace
  have : CountablyParacompactSpace X := countablyParacompactSpace_of_normal_countablyMetacompact
  exact countablyCompactSpace_of_countablyParacompactSpace_of_preirreducibleSpace

/-- A noncompact hyperconnected Lindelöf space cannot be countably paracompact. -/
theorem refinement_obstruction (X : Type u) [TopologicalSpace X] [PreirreducibleSpace X]
    [LindelofSpace X] (h : ¬ CompactSpace X) : ¬ CountablyParacompactSpace X := by
  intro hx
  have : CountablyCompactSpace X :=
    countablyCompactSpace_of_countablyParacompactSpace_of_preirreducibleSpace
  have : ParacompactSpace X := paracompactSpace_of_lindelofSpace_of_countablyParacompactSpace
  exact h compactSpace_of_paracompactSpace_of_countablyCompactSpace

/-- A hereditarily Lindelöf almost discrete space is σ-compact. -/
theorem isolated_countable (X : Type u) [TopologicalSpace X] [HereditarilyLindelofSpace X]
    [AlmostDiscreteSpace X] : SigmaCompactSpace X := by
  have : ScatteredSpace X := AlmostDiscreteSpace.scatteredSpace
  have : Countable X := ScatteredSpace.countable
  exact sigmaCompactSpace_of_countable

/-- An almost discrete space with unique sequential limits has no nonconstant paths. -/
theorem isolated_separation (X : Type u) [TopologicalSpace X] [AlmostDiscreteSpace X]
    [UniqueSequentialLimitsSpace X] : TotallyPathDisconnectedSpace X := by
  have : ScatteredSpace X := AlmostDiscreteSpace.scatteredSpace
  have : T1Space X := t1Space_of_uniqueSequentialLimitsSpace
  have : TotallyDisconnectedSpace X := ScatteredSpace.totallyDisconnectedSpace
  exact TotallyPathDisconnectedSpace.of_totallyDisconnectedSpace

/-- A locally connected scattered T₁ space is locally arc-connected. -/
theorem base_discrete (X : Type u) [TopologicalSpace X] [LocallyConnectedSpace X]
    [ScatteredSpace X] [T1Space X] : LocallyArcConnectedSpace X := by
  have : TotallyDisconnectedSpace X := ScatteredSpace.totallyDisconnectedSpace
  have : DiscreteTopology X := discreteTopology_of_locallyConnectedSpace
  exact LocallyArcConnectedSpace.of_discreteTopology

/-- In a locally connected regular space, failure of Alexandrov discreteness precludes extremal
disconnectedness. -/
theorem base_local (X : Type u) [TopologicalSpace X] [LocallyConnectedSpace X] [RegularSpace X]
    (h : ¬ AlexandrovDiscrete X) : ¬ ExtremallyDisconnected X := by
  intro hx
  have : SemiregularSpace X := semiregularSpace_of_regularSpace
  have : ZeroDimensionalSpace X :=
    zeroDimensionalSpace_of_extremallyDisconnected_of_semiregularSpace
  exact h alexandrovDiscrete_of_locallyConnectedSpace

/-- A countable functionally Hausdorff arc-connected space has at most one point. -/
theorem rigid_arc (X : Type u) [TopologicalSpace X] [Countable X] [FunctionallyHausdorffSpace X]
    [ArcConnectedSpace X] : Subsingleton X := by
  have : PathPreconnectedSpace X := ArcConnectedSpace.pathPreconnectedSpace
  have : PreconnectedSpace X := PathPreconnectedSpace.preconnectedSpace
  have : StronglyConnectedSpace X := stronglyConnectedSpace_of_preconnectedSpace_of_countable
  exact subsingleton_of_stronglyConnectedSpace_of_functionallyHausdorffSpace

/-- A nontrivial biconnected Hausdorff space cannot be path-preconnected. -/
theorem rigid_path (X : Type u) [TopologicalSpace X] [BiconnectedSpace X] [T2Space X]
    (h : ¬ Subsingleton X) : ¬ PathPreconnectedSpace X := by
  intro hx
  have : KCSpace X := kcSpace_of_t2Space
  have : UniqueSequentialLimitsSpace X := uniqueSequentialLimitsSpace_of_kcSpace
  have : TotallyPathDisconnectedSpace X :=
    totallyPathDisconnectedSpace_of_biconnectedSpace_of_uniqueSequentialLimitsSpace
  exact h TotallyPathDisconnectedSpace.subsingleton

/-- A regular, hereditarily Lindelöf, locally compact, almost discrete T₁ space is completely
metrizable. -/
theorem metric_complete (X : Type u) [TopologicalSpace X] [RegularSpace X]
    [HereditarilyLindelofSpace X] [LocallyCompactSpace X] [AlmostDiscreteSpace X] [T1Space X]
    : IsCompletelyMetrizableSpace X := by
  have : PerfectlyNormalSpace X :=
    perfectlyNormalSpace_of_regularSpace_of_hereditarilyLindelofSpace
  have : WeaklyLocallyCompactSpace X := weaklyLocallyCompactSpace_of_locallyCompactSpace
  have : FirstCountableTopology X :=
    firstCountableTopology_of_weaklyLocallyCompactSpace_of_perfectlyNormalSpace
  exact isCompletelyMetrizableSpace_of_almostDiscreteSpace

/-- A nontrivial countable preconnected space cannot admit any coarser metric topology. -/
theorem metric_subspace (X : Type u) [TopologicalSpace X] [Countable X] [PreconnectedSpace X]
    (h : ¬ Subsingleton X) : ¬ SubmetrizableSpace X := by
  intro hx
  have : StronglyConnectedSpace X := stronglyConnectedSpace_of_preconnectedSpace_of_countable
  have : FunctionallyHausdorffSpace X := SubmetrizableSpace.functionallyHausdorffSpace
  exact h subsingleton_of_stronglyConnectedSpace_of_functionallyHausdorffSpace

/-- A hereditarily connected, countably metacompact Lindelöf space is sequentially compact. -/
theorem universal_compact (X : Type u) [TopologicalSpace X] [HereditarilyConnectedSpace X]
    [CountablyMetacompactSpace X] [LindelofSpace X] : SeqCompactSpace X := by
  have : UltraconnectedSpace X := HereditarilyConnectedSpace.ultraconnectedSpace
  have : MetacompactSpace X := metacompactSpace_of_lindelofSpace_of_countablyMetacompactSpace
  have : CompactSpace X := compactSpace_of_ultraconnectedSpace_of_metacompactSpace
  exact seqCompactSpace_of_compactSpace_of_ultraconnectedSpace

/-- A hereditarily connected R₀ space is second countable. -/
theorem universal_second (X : Type u) [TopologicalSpace X] [HereditarilyConnectedSpace X]
    [R0Space X] : SecondCountableTopology X := by
  have : UltraconnectedSpace X := HereditarilyConnectedSpace.ultraconnectedSpace
  have : IndiscreteTopology X := indiscreteTopology_of_ultraconnectedSpace_of_r0Space
  exact IndiscreteTopology.secondCountableTopology

/-- Weak local compactness implies compactness with R₁, preconnectedness and extremal
disconnectedness. -/
theorem weak_extreme (X : Type u) [TopologicalSpace X] [PreconnectedSpace X]
    [ExtremallyDisconnected X] [WeaklyLocallyCompactSpace X] [R1Space X] : CompactSpace X := by
  have : PreirreducibleSpace X :=
    preirreducibleSpace_of_extremallyDisconnected_of_preconnectedSpace
  have : LocallyRelativelyCompactSpace X :=
    LocallyRelativelyCompactSpace.of_weaklyLocallyCompactSpace_of_r1Space
  exact compactSpace_of_preirreducibleSpace_of_locallyRelativelyCompactSpace

/-- Normality and uniqueness of limits upgrade weak local compactness to local compactness. -/
theorem weak_regular (X : Type u) [TopologicalSpace X] [NormalSpace X]
    [UniqueSequentialLimitsSpace X] [WeaklyLocallyCompactSpace X] : LocallyCompactSpace X := by
  have : T1Space X := t1Space_of_uniqueSequentialLimitsSpace
  have : RegularSpace X := regularSpace_of_t1Space_of_normalSpace
  exact locallyCompactSpace_of_regularSpace_of_weaklyLocallyCompactSpace

/-- A regular hereditarily Lindelöf T₀ space is functionally Hausdorff. -/
theorem separation_functional (X : Type u) [TopologicalSpace X] [RegularSpace X]
    [HereditarilyLindelofSpace X] [T0Space X] : FunctionallyHausdorffSpace X := by
  have : PerfectlyNormalSpace X :=
    perfectlyNormalSpace_of_regularSpace_of_hereditarilyLindelofSpace
  have : CompletelyRegularSpace X := completelyRegularSpace_of_perfectlyNormalSpace
  exact functionallyHausdorffSpace_of_completelyRegularSpace_of_t0Space

/-- Lack of functional Hausdorff separation in a normal T₀ space rules out the KC property. -/
theorem separation_obstruction (X : Type u) [TopologicalSpace X] [NormalSpace X] [T0Space X]
    (h : ¬ FunctionallyHausdorffSpace X) : ¬ KCSpace X := by
  intro hx
  have : UniqueSequentialLimitsSpace X := uniqueSequentialLimitsSpace_of_kcSpace
  have : T1Space X := t1Space_of_uniqueSequentialLimitsSpace
  have : CompletelyRegularSpace X := completelyRegularSpace_of_t1Space_of_normalSpace
  exact h functionallyHausdorffSpace_of_completelyRegularSpace_of_t0Space

/-- A nonempty metacompact ultraconnected scattered space has a closed point. -/
theorem point_compact (X : Type u) [TopologicalSpace X] [Nonempty X] [MetacompactSpace X]
    [UltraconnectedSpace X] [ScatteredSpace X] : HasClosedPoint X := by
  have : CompactSpace X := compactSpace_of_ultraconnectedSpace_of_metacompactSpace
  have : T0Space X := ScatteredSpace.t0Space
  exact hasClosedPoint_of_compactSpace_t0Space

/-- A hyperconnected space with a closed and an isolated point is path-connected. -/
theorem point_path (X : Type u) [TopologicalSpace X] [PreirreducibleSpace X] [HasClosedPoint X]
    [HasIsolatedPoint X] : PathConnectedSpace X := by
  have : Nonempty X := nonempty_of_hasClosedPoint
  have : PathPreconnectedSpace X :=
    pathPreconnectedSpace_of_preirreducibleSpace_of_hasIsolatedPoint
  exact PathPreconnectedSpace.pathConnectedSpace

/-- A countable preconnected regular space with compact neighborhoods is hyperconnected. -/
theorem collapse_regular (X : Type u) [TopologicalSpace X] [PreconnectedSpace X] [Countable X]
    [WeaklyLocallyCompactSpace X] [RegularSpace X] : PreirreducibleSpace X := by
  have : StronglyConnectedSpace X := stronglyConnectedSpace_of_preconnectedSpace_of_countable
  have : CompletelyRegularSpace X :=
    completelyRegularSpace_of_regularSpace_of_weaklyLocallyCompactSpace
  have : IndiscreteTopology X :=
    indiscreteTopology_of_stronglyConnectedSpace_of_completelyRegularSpace
  exact preirreducibleSpace_of_indiscreteTopology

/-- Without an indiscrete topology a semiregular, extremally disconnected space fails to be
path-connected. -/
theorem collapse_extreme (X : Type u) [TopologicalSpace X] [ExtremallyDisconnected X]
    [SemiregularSpace X] (h : ¬ IndiscreteTopology X) : ¬ PathConnectedSpace X := by
  intro hx
  have : PathPreconnectedSpace X := PathPreconnectedSpace.of_pathConnectedSpace
  have : PreconnectedSpace X := PathPreconnectedSpace.preconnectedSpace
  have : ZeroDimensionalSpace X :=
    zeroDimensionalSpace_of_extremallyDisconnected_of_semiregularSpace
  exact h indiscreteTopology_of_preconnectedSpace

/-- A scattered, separable, metacompact, regular Hausdorff space has a clopen base. -/
theorem zero_refine (X : Type u) [TopologicalSpace X] [ScatteredSpace X] [SeparableSpace X]
    [MetacompactSpace X] [RegularSpace X] [T2Space X] : ZeroDimensionalSpace X := by
  have : LindelofSpace X := lindelofSpace_of_separableSpace_of_metacompactSpace
  have : ParacompactSpace X := ParacompactSpace.of_regularSpace_of_lindelofSpace
  exact zeroDimensionalSpace_of_paracompactSpace_of_t2Space_of_scatteredSpace

/-- A locally connected countable T₁ space with a clopen base is discrete. -/
theorem zero_arc (X : Type u) [TopologicalSpace X] [LocallyConnectedSpace X] [Countable X]
    [T1Space X] [ZeroDimensionalSpace X] : DiscreteTopology X := by
  have : LocallyPathConnectedSpace X :=
    locallyPathConnectedSpace_of_locallyConnectedSpace_of_zeroDimensionalSpace
  have : TotallyPathDisconnectedSpace X := TotallyPathDisconnectedSpace.of_countable
  exact TotallyPathDisconnectedSpace.discreteTopology

/-- A countably compact normal countable space with unique sequential limits is first countable.
-/
theorem perfect_bounded (X : Type u) [TopologicalSpace X] [CountablyCompactSpace X] [NormalSpace X]
    [Countable X] [UniqueSequentialLimitsSpace X] : FirstCountableTopology X := by
  have : T1Space X := t1Space_of_uniqueSequentialLimitsSpace
  have : PerfectlyNormalSpace X := perfectlyNormalSpace_of_countable
  exact firstCountableTopology_of_countablyCompactSpace_of_perfectlyNormalSpace

/-- A regular Lindelöf T₁ space which is not hereditarily Lindelöf is uncountable. -/
theorem perfect_lindelof (X : Type u) [TopologicalSpace X] [RegularSpace X] [LindelofSpace X]
    [T1Space X] (h : ¬ HereditarilyLindelofSpace X) : ¬ Countable X := by
  intro hx
  have : ParacompactSpace X := ParacompactSpace.of_regularSpace_of_lindelofSpace
  have : NormalSpace X := normalSpace_of_paracompactSpace_of_regularSpace
  have : PerfectlyNormalSpace X := perfectlyNormalSpace_of_countable
  exact h hereditarilyLindelofSpace_of_lindelofSpace_of_perfectlyNormalSpace

/-- Normal, Lindelöf and countably metacompact implies collectionwise normal. -/
theorem collection_positive (X : Type u) [TopologicalSpace X] [NormalSpace X] [LindelofSpace X]
    [CountablyMetacompactSpace X] : CollectionwiseNormalSpace X := by
  have : CountablyParacompactSpace X := countablyParacompactSpace_of_normal_countablyMetacompact
  have : ParacompactSpace X := paracompactSpace_of_lindelofSpace_of_countablyParacompactSpace
  have : FullyT4Space X := fullyT4Space_of_normalSpace_of_paracompactSpace
  exact FullyT4Space.collectionwiseNormalSpace

/-- In a regular separable Hausdorff space, failure of collectionwise normality precludes
metacompactness. -/
theorem collection_obstruction (X : Type u) [TopologicalSpace X] [RegularSpace X]
    [SeparableSpace X] [T2Space X] (h : ¬ CollectionwiseNormalSpace X) : ¬ MetacompactSpace X := by
  intro hx
  have : LindelofSpace X := lindelofSpace_of_separableSpace_of_metacompactSpace
  have : ParacompactSpace X := ParacompactSpace.of_regularSpace_of_lindelofSpace
  exact h collectionwiseNormalSpace_of_paracompactSpace

/-- A Fréchet–Urysohn anticompact KC space is discrete. -/
theorem limits_closure (X : Type u) [TopologicalSpace X] [FrechetUrysohnSpace X]
    [AnticompactSpace X] [KCSpace X] : DiscreteTopology X := by
  have : UniqueSequentialLimitsSpace X := uniqueSequentialLimitsSpace_of_kcSpace
  have : T1Space X := t1Space_of_uniqueSequentialLimitsSpace
  have : SequentiallyDiscreteSpace X := AnticompactSpace.sequentiallyDiscreteSpace
  exact SequentiallyDiscreteSpace.discreteTopology

/-- A nondiscrete locally arc-connected biconnected space cannot have all compact sets closed. -/
theorem limits_arcs (X : Type u) [TopologicalSpace X] [LocallyArcConnectedSpace X]
    [BiconnectedSpace X] (h : ¬ DiscreteTopology X) : ¬ KCSpace X := by
  intro hx
  have : UniqueSequentialLimitsSpace X := uniqueSequentialLimitsSpace_of_kcSpace
  have : TotallyPathDisconnectedSpace X :=
    totallyPathDisconnectedSpace_of_biconnectedSpace_of_uniqueSequentialLimitsSpace
  have : LocallyPathConnectedSpace X := LocallyArcConnectedSpace.locallyPathConnectedSpace
  exact h TotallyPathDisconnectedSpace.discreteTopology

/-- A fully normal space with compact neighborhoods is locally compact. -/
theorem regularity_local (X : Type u) [TopologicalSpace X] [WeaklyLocallyCompactSpace X]
    (hx : FullyNormalSpace X) : LocallyCompactSpace X := by
  have : NormalSpace X := normalSpace_of_fullyNormalSpace hx
  have : T1Space X := t1Space_of_fullyNormalSpace hx
  have : RegularSpace X := regularSpace_of_t1Space_of_normalSpace
  exact locallyCompactSpace_of_regularSpace_of_weaklyLocallyCompactSpace

/-- Countable spaces failing perfect normality cannot be fully normal. -/
theorem regularity_countable (X : Type u) [TopologicalSpace X] [Countable X]
    (h : ¬ PerfectlyNormalSpace X) : ¬ FullyNormalSpace X := by
  intro hx
  have : NormalSpace X := normalSpace_of_fullyNormalSpace hx
  have : T1Space X := t1Space_of_fullyNormalSpace hx
  exact h perfectlyNormalSpace_of_countable

/-- A countable path-connected space is pseudocompact. -/
theorem connections_bounded (X : Type u) [TopologicalSpace X] [PathConnectedSpace X] [Countable X]
    : PseudocompactSpace X := by
  have : PathPreconnectedSpace X := PathPreconnectedSpace.of_pathConnectedSpace
  have : PreconnectedSpace X := PathPreconnectedSpace.preconnectedSpace
  have : StronglyConnectedSpace X := stronglyConnectedSpace_of_preconnectedSpace_of_countable
  exact StronglyConnectedSpace.pseudocompactSpace

/-- A normal arc-connected space with disjoint nonempty closed sets must be uncountable. -/
theorem connections_uncountable (X : Type u) [TopologicalSpace X] [NormalSpace X]
    [ArcConnectedSpace X] (h : ¬ UltraconnectedSpace X) : ¬ Countable X := by
  intro hx
  have : PathPreconnectedSpace X := ArcConnectedSpace.pathPreconnectedSpace
  have : PreconnectedSpace X := PathPreconnectedSpace.preconnectedSpace
  have : StronglyConnectedSpace X := stronglyConnectedSpace_of_preconnectedSpace_of_countable
  exact h ultraconnectedSpace_of_normalSpace_of_stronglyConnectedSpace

/-- Scattered hereditarily Lindelöf countably compact metacompact spaces are sequentially
compact. -/
theorem sequence_scattered (X : Type u) [TopologicalSpace X] [HereditarilyLindelofSpace X]
    [ScatteredSpace X] [CountablyCompactSpace X] [MetacompactSpace X] : SeqCompactSpace X := by
  have : Countable X := ScatteredSpace.countable
  have : CompactSpace X := compactSpace_of_metacompactSpace_of_countablyCompactSpace
  exact seqCompactSpace_of_compactSpace_of_countable

/-- Infinite anticompact Lindelöf spaces fail countable compactness. -/
theorem sequence_obstruction (X : Type u) [TopologicalSpace X] [AnticompactSpace X]
    [LindelofSpace X] (h : ¬ Finite X) : ¬ CountablyCompactSpace X := by
  intro hx
  have : CountablyParacompactSpace X := CountablyParacompactSpace.of_countablyCompactSpace
  have : ParacompactSpace X := paracompactSpace_of_lindelofSpace_of_countablyParacompactSpace
  have : CompactSpace X := compactSpace_of_paracompactSpace_of_countablyCompactSpace
  exact h AnticompactSpace.finite

end EmendExamples

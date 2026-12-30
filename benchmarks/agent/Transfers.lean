/- New exercises over the public Topology by Example API. Only the statements reach the agent. -/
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
import TopologyByExample.Theorems.ArcTransfers
import TopologyByExample.Theorems.CardinalityTransfers
import TopologyByExample.Theorems.ClosedCoverTransfers
import TopologyByExample.Theorems.CompactBiconnectedAndIndiscreteTransfers
import TopologyByExample.Theorems.CompactCountablyCompact
import TopologyByExample.Theorems.CompactHausdorffHereditarilyParacompactTheorems
import TopologyByExample.Theorems.ClosedImageNormality
import TopologyByExample.Theorems.SelectionTransfers
import TopologyByExample.Theorems.SeparationQuotient
import TopologyByExample.Theorems.PseudocompactCovers
import TopologyByExample.Theorems.RetractMetacompactness
import TopologyByExample.Theorems.ProductTransfersExtra
import TopologyByExample.Theorems.NormalityObstructions
import TopologyByExample.Theorems.CompactHausdorffOperatorTransfers
import TopologyByExample.Theorems.ArcExampleCoverage
import TopologyByExample.Theorems.CompactBiconnectedObstructions
import TopologyByExample.Theorems.NormalArcObstruction
import TopologyByExample.Theorems.MetricSigmaBasis
import TopologyByExample.Theorems.SeparatedSets
import TopologyByExample.Theorems.CompactCharacter
import TopologyByExample.Theorems.CompactAvoidance
import TopologyByExample.Theorems.MonotoneImages
import TopologyByExample.Theorems.CompactHausdorffCore
import TopologyByExample.Theorems.CompactHausdorffClassicalTheorems

open Set Topology TopologicalSpace TopologyByExample
set_option autoImplicit false
universe u v

namespace EmendExamples

/-- Preservation of PreconnectedSpace and two consequences. -/
theorem dev_preconnected (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [UltraconnectedSpace X] [ZeroDimensionalSpace Y] (f : X → Y) (hs : Function.Surjective f)
    (hc : Continuous f) :
    IndiscreteTopology Y ∧ SecondCountableTopology Y := by
  have : StronglyConnectedSpace X := UltraconnectedSpace.stronglyConnectedSpace
  have : PreconnectedSpace X := StronglyConnectedSpace.preconnectedSpace
  have : PreconnectedSpace Y := preconnectedSpace_of_surjective hs hc
  have : IndiscreteTopology Y := indiscreteTopology_of_preconnectedSpace
  have : SecondCountableTopology Y := IndiscreteTopology.secondCountableTopology
  exact ⟨by assumption, this⟩

/-- Reflection of FunctionallyHausdorffSpace and two consequences. -/
theorem dev_functions (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [SubmetrizableSpace Y] [StronglyConnectedSpace X] (f : X → Y) (hi : Function.Injective f)
    (hc : Continuous f) :
    Subsingleton X ∧ ArcConnectedSpace X := by
  have : FunctionallyHausdorffSpace Y := SubmetrizableSpace.functionallyHausdorffSpace
  have : FunctionallyHausdorffSpace X := FunctionallyHausdorffSpace.of_injective_continuous hi hc
  have : Subsingleton X := subsingleton_of_stronglyConnectedSpace_of_functionallyHausdorffSpace
  have : ArcConnectedSpace X := ArcConnectedSpace.of_subsingleton
  exact ⟨by assumption, this⟩

/-- Reflection of SeqCompactSpace and two consequences. -/
theorem dev_sequences (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [CompactSpace Y] [Countable Y] [SequentiallyDiscreteSpace X] [T0Space X] (f : X → Y)
    (he : Topology.IsClosedEmbedding f) :
    Finite X ∧ ScatteredSpace X := by
  have : SeqCompactSpace Y := seqCompactSpace_of_compactSpace_of_countable
  have : SeqCompactSpace X := Topology.IsClosedEmbedding.seqCompactSpace he
  have : Finite X := SequentiallyDiscreteSpace.finite
  have : ScatteredSpace X := ScatteredSpace.of_finite
  exact ⟨by assumption, this⟩

/-- Reflection of CountablyMetacompactSpace and two consequences. -/
theorem dev_refine (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [MetacompactSpace Y] [LindelofSpace X] [CountablyCompactSpace X] (f : X → Y)
    (he : Topology.IsClosedEmbedding f) :
    MetacompactSpace X ∧ CompactSpace X := by
  have : CountablyMetacompactSpace Y := countablyMetacompactSpace_of_metacompactSpace
  have : CountablyMetacompactSpace X := Topology.IsClosedEmbedding.countablyMetacompactSpace he
  have : MetacompactSpace X := metacompactSpace_of_lindelofSpace_of_countablyMetacompactSpace
  have : CompactSpace X := compactSpace_of_metacompactSpace_of_countablyCompactSpace
  exact ⟨by assumption, this⟩

/-- Reflection of TotallySeparatedSpace and two consequences. -/
theorem separated_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [ExtremallyDisconnected Y] [T2Space Y] (f : X → Y) (hc : Continuous f)
    (hi : Function.Injective f) :
    FunctionallyHausdorffSpace X ∧ T25Space X := by
  have : TotallySeparatedSpace Y := ExtremallyDisconnected.totallySeparatedSpace
  have : TotallySeparatedSpace X := totallySeparatedSpace_of_injective hc hi
  have : FunctionallyHausdorffSpace X := functionallyHausdorffSpace_of_totallySeparatedSpace
  have : T25Space X := t25Space_of_functionallyHausdorffSpace
  exact ⟨by assumption, this⟩

/-- Reflection of TotallySeparatedSpace and an obstruction. -/
theorem separated_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X]
    [TopologicalSpace Y] [T2Space Y] [StronglyConnectedSpace X] (f : X → Y)
    (hc : Continuous f) (hi : Function.Injective f) (h : ¬ Subsingleton X) :
    ¬ ExtremallyDisconnected Y := by
  intro assumptionIn
  have : TotallySeparatedSpace Y := ExtremallyDisconnected.totallySeparatedSpace
  have : TotallySeparatedSpace X := totallySeparatedSpace_of_injective hc hi
  have : FunctionallyHausdorffSpace X := functionallyHausdorffSpace_of_totallySeparatedSpace
  have : Subsingleton X := subsingleton_of_stronglyConnectedSpace_of_functionallyHausdorffSpace
  exact h this

/-- Reflection of ZeroDimensionalSpace and two consequences. -/
theorem inducing_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [ParacompactSpace Y] [T2Space Y] [ScatteredSpace Y] [LocallyConnectedSpace X] (f : X → Y)
    (he : Topology.IsInducing f) :
    AlexandrovDiscrete X ∧ ParacompactSpace X := by
  have : ZeroDimensionalSpace Y :=
    zeroDimensionalSpace_of_paracompactSpace_of_t2Space_of_scatteredSpace
  have : ZeroDimensionalSpace X := zeroDimensionalSpace_of_isInducing he
  have : AlexandrovDiscrete X := alexandrovDiscrete_of_locallyConnectedSpace
  have : ParacompactSpace X := paracompactSpace_of_locallyConnectedSpace_of_zeroDimensionalSpace
  exact ⟨by assumption, this⟩

/-- Reflection of ZeroDimensionalSpace and an obstruction. -/
theorem inducing_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X]
    [TopologicalSpace Y] [ExtremallyDisconnected Y] [PreconnectedSpace X] (f : X → Y)
    (he : Topology.IsInducing f) (h : ¬ CountablyTightSpace X) :
    ¬ RegularSpace Y := by
  intro assumptionIn
  have : SemiregularSpace Y := semiregularSpace_of_regularSpace
  have : ZeroDimensionalSpace Y :=
    zeroDimensionalSpace_of_extremallyDisconnected_of_semiregularSpace
  have : ZeroDimensionalSpace X := zeroDimensionalSpace_of_isInducing he
  have : IndiscreteTopology X := indiscreteTopology_of_preconnectedSpace
  have : SecondCountableTopology X := IndiscreteTopology.secondCountableTopology
  have : HereditarilySeparableSpace X := CompactHausdorff.secondCountable_hereditarilySeparable
  have : CountablyTightSpace X := CompactHausdorff.hereditarilySeparable_countablyTight
  exact h this

/-- Reflection of TotallyDisconnectedSpace and two consequences. -/
theorem components_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [ScatteredSpace Y] [T1Space Y] [LocallyConnectedSpace X] (f : X → Y) (hc : Continuous f)
    (hi : Function.Injective f) :
    DiscreteTopology X ∧ LocallyArcConnectedSpace X := by
  have : TotallyDisconnectedSpace Y := ScatteredSpace.totallyDisconnectedSpace
  have : TotallyDisconnectedSpace X := totallyDisconnectedSpace_of_injective hc hi
  have : DiscreteTopology X := discreteTopology_of_locallyConnectedSpace
  have : LocallyArcConnectedSpace X := LocallyArcConnectedSpace.of_discreteTopology
  exact ⟨by assumption, this⟩

/-- Reflection of TotallyDisconnectedSpace and an obstruction. -/
theorem components_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X]
    [TopologicalSpace Y] [T0Space Y] [T1Space Y] [PathPreconnectedSpace X] (f : X → Y)
    (hc : Continuous f) (hi : Function.Injective f) (h : ¬ HereditarilyConnectedSpace X) :
    ¬ Finite Y := by
  intro assumptionIn
  have : ScatteredSpace Y := ScatteredSpace.of_finite
  have : TotallyDisconnectedSpace Y := ScatteredSpace.totallyDisconnectedSpace
  have : TotallyDisconnectedSpace X := totallyDisconnectedSpace_of_injective hc hi
  have : TotallyPathDisconnectedSpace X := TotallyPathDisconnectedSpace.of_totallyDisconnectedSpace
  have : Subsingleton X := TotallyPathDisconnectedSpace.subsingleton
  have : HereditarilyConnectedSpace X := HereditarilyConnectedSpace.of_subsingleton
  exact h this

/-- Preservation of PathPreconnectedSpace and two consequences. -/
theorem paths_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [ArcConnectedSpace X] [Countable Y] (f : X → Y) (hs : Function.Surjective f)
    (hc : Continuous f) :
    PreconnectedSpace Y ∧ StronglyConnectedSpace Y := by
  have : PathPreconnectedSpace X := ArcConnectedSpace.pathPreconnectedSpace
  have : PathPreconnectedSpace Y := pathPreconnectedSpace_of_surjective hs hc
  have : PreconnectedSpace Y := PathPreconnectedSpace.preconnectedSpace
  have : StronglyConnectedSpace Y := stronglyConnectedSpace_of_preconnectedSpace_of_countable
  exact ⟨by assumption, this⟩

/-- Preservation of PathPreconnectedSpace and an obstruction. -/
theorem paths_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [HasIsolatedPoint X] [ZeroDimensionalSpace Y] (f : X → Y) (hs : Function.Surjective f)
    (hc : Continuous f) (h : ¬ PerfectlyNormalSpace Y) :
    ¬ PreirreducibleSpace X := by
  intro assumptionIn
  have : PathPreconnectedSpace X := pathPreconnectedSpace_of_preirreducibleSpace_of_hasIsolatedPoint
  have : PathPreconnectedSpace Y := pathPreconnectedSpace_of_surjective hs hc
  have : PreconnectedSpace Y := PathPreconnectedSpace.preconnectedSpace
  have : IndiscreteTopology Y := indiscreteTopology_of_preconnectedSpace
  have : PerfectlyNormalSpace Y := IndiscreteTopology.perfectlyNormalSpace
  exact h this

/-- Preservation of StronglyConnectedSpace and two consequences. -/
theorem strong_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [PreirreducibleSpace X] (f : X → Y) (hs : Function.Surjective f) (hc : Continuous f) :
    PreconnectedSpace Y ∧ PseudocompactSpace Y := by
  have : StronglyConnectedSpace X := PreirreducibleSpace.stronglyConnectedSpace
  have : StronglyConnectedSpace Y := stronglyConnectedSpace_of_surjective hs hc
  have : PreconnectedSpace Y := StronglyConnectedSpace.preconnectedSpace
  have : PseudocompactSpace Y := StronglyConnectedSpace.pseudocompactSpace
  exact ⟨by assumption, this⟩

/-- Preservation of StronglyConnectedSpace and an obstruction. -/
theorem strong_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [Countable X] [NormalSpace Y] [MetacompactSpace Y] (f : X → Y)
    (hs : Function.Surjective f) (hc : Continuous f) (h : ¬ SeqCompactSpace Y) :
    ¬ PreconnectedSpace X := by
  intro assumptionIn
  have : StronglyConnectedSpace X := stronglyConnectedSpace_of_preconnectedSpace_of_countable
  have : StronglyConnectedSpace Y := stronglyConnectedSpace_of_surjective hs hc
  have : UltraconnectedSpace Y := ultraconnectedSpace_of_normalSpace_of_stronglyConnectedSpace
  have : CompactSpace Y := compactSpace_of_ultraconnectedSpace_of_metacompactSpace
  have : SeqCompactSpace Y := seqCompactSpace_of_compactSpace_of_ultraconnectedSpace
  exact h this

/-- Preservation of UltraconnectedSpace and two consequences. -/
theorem ultra_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [PreconnectedSpace X] [Countable X] [NormalSpace X] (f : X → Y)
    (hs : Function.Surjective f) (hc : Continuous f) :
    NormalSpace Y ∧ StronglyConnectedSpace Y := by
  have : StronglyConnectedSpace X := stronglyConnectedSpace_of_preconnectedSpace_of_countable
  have : UltraconnectedSpace X := ultraconnectedSpace_of_normalSpace_of_stronglyConnectedSpace
  have : UltraconnectedSpace Y := ultraconnectedSpace_of_surjective hs hc
  have : NormalSpace Y := UltraconnectedSpace.normalSpace
  have : StronglyConnectedSpace Y := UltraconnectedSpace.stronglyConnectedSpace
  exact ⟨by assumption, this⟩

/-- Preservation of UltraconnectedSpace and an obstruction. -/
theorem ultra_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [R0Space Y] (f : X → Y) (hs : Function.Surjective f) (hc : Continuous f)
    (h : ¬ WeightAtMostContinuum Y) :
    ¬ HereditarilyConnectedSpace X := by
  intro assumptionIn
  have : UltraconnectedSpace X := HereditarilyConnectedSpace.ultraconnectedSpace
  have : UltraconnectedSpace Y := ultraconnectedSpace_of_surjective hs hc
  have : IndiscreteTopology Y := indiscreteTopology_of_ultraconnectedSpace_of_r0Space
  have : SecondCountableTopology Y := IndiscreteTopology.secondCountableTopology
  have : WeightAtMostContinuum Y := CompactHausdorff.secondCountable_weightAtMostContinuum
  exact h this

/-- Reflection of NormalSpace and two consequences. -/
theorem normal_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [PseudoMetrizableSpace Y] [T2Space Y] [T1Space X] [T0Space X] (f : X → Y) (g : Y → X)
    (hc : Continuous f) (hg : Continuous g) (hinv : Function.LeftInverse g f) :
    RegularSpace X ∧ T25Space X := by
  have : ParacompactSpace Y := paracompactSpace_of_pseudoMetrizableSpace
  have : NormalSpace Y := normalSpace_of_paracompactSpace_of_t2Space
  have : NormalSpace X := normalSpace_of_leftInverse hc hg hinv
  have : RegularSpace X := regularSpace_of_t1Space_of_normalSpace
  have : T25Space X := t25Space_of_t0Space_of_regularSpace
  exact ⟨by assumption, this⟩

/-- Reflection of NormalSpace and an obstruction. -/
theorem normal_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [Countable X] [T1Space X] [LindelofSpace X] (f : X → Y) (g : Y → X) (hc : Continuous f)
    (hg : Continuous g) (hinv : Function.LeftInverse g f) (h : ¬ HereditarilyLindelofSpace X) :
    ¬ FullyT4Space Y := by
  intro assumptionIn
  have : CollectionwiseNormalSpace Y := FullyT4Space.collectionwiseNormalSpace
  have : NormalSpace Y := CollectionwiseNormalSpace.normalSpace
  have : NormalSpace X := normalSpace_of_leftInverse hc hg hinv
  have : PerfectlyNormalSpace X := perfectlyNormalSpace_of_countable
  have : HereditarilyLindelofSpace X :=
    hereditarilyLindelofSpace_of_lindelofSpace_of_perfectlyNormalSpace
  exact h this

/-- Reflection of SemiregularSpace and two consequences. -/
theorem open_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [T1Space Y] [NormalSpace Y] [ExtremallyDisconnected X] [LocallyConnectedSpace X]
    (f : X → Y) (he : Topology.IsOpenEmbedding f) :
    ZeroDimensionalSpace X ∧ LocallyPathConnectedSpace X := by
  have : RegularSpace Y := regularSpace_of_t1Space_of_normalSpace
  have : SemiregularSpace Y := semiregularSpace_of_regularSpace
  have : SemiregularSpace X := SemiregularSpace.of_isOpenEmbedding he
  have : ZeroDimensionalSpace X :=
    zeroDimensionalSpace_of_extremallyDisconnected_of_semiregularSpace
  have : LocallyPathConnectedSpace X :=
    locallyPathConnectedSpace_of_locallyConnectedSpace_of_zeroDimensionalSpace
  exact ⟨by assumption, this⟩

/-- Reflection of SemiregularSpace and an obstruction. -/
theorem open_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [PreirreducibleSpace X] (f : X → Y) (he : Topology.IsOpenEmbedding f)
    (h : ¬ HereditarilySeparableSpace X) :
    ¬ RegularSpace Y := by
  intro assumptionIn
  have : SemiregularSpace Y := semiregularSpace_of_regularSpace
  have : SemiregularSpace X := SemiregularSpace.of_isOpenEmbedding he
  have : IndiscreteTopology X := indiscreteTopology_of_preirreducibleSpace_of_semiregularSpace
  have : SecondCountableTopology X := IndiscreteTopology.secondCountableTopology
  have : HereditarilySeparableSpace X := CompactHausdorff.secondCountable_hereditarilySeparable
  exact h this

/-- Preservation of SigmaCompactSpace and two consequences. -/
theorem sigma_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [SeparableSpace X] [MetacompactSpace X] [WeaklyLocallyCompactSpace X] [AnticompactSpace Y]
    (f : X → Y) (hc : Continuous f) (hs : Function.Surjective f) :
    Countable Y ∧ HereditarilySeparableSpace Y := by
  have : LindelofSpace X := lindelofSpace_of_separableSpace_of_metacompactSpace
  have : SigmaCompactSpace X := sigmaCompactSpace_of_lindelofSpace_of_weaklyLocallyCompactSpace
  have : SigmaCompactSpace Y := sigmaCompactSpace_of_surjective hc hs
  have : Countable Y := AnticompactSpace.countable
  have : HereditarilySeparableSpace Y := CompactHausdorff.countable_hereditarilySeparable
  exact ⟨by assumption, this⟩

/-- Preservation of SigmaCompactSpace and an obstruction. -/
theorem sigma_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [AnticompactSpace Y] [T1Space Y] (f : X → Y) (hc : Continuous f)
    (hs : Function.Surjective f) (h : ¬ TotallyPathDisconnectedSpace Y) :
    ¬ Countable X := by
  intro assumptionIn
  have : SigmaCompactSpace X := sigmaCompactSpace_of_countable
  have : SigmaCompactSpace Y := sigmaCompactSpace_of_surjective hc hs
  have : Countable Y := AnticompactSpace.countable
  have : TotallyPathDisconnectedSpace Y := TotallyPathDisconnectedSpace.of_countable
  exact h this

/-- Reflection of CountablyCompactSpace and two consequences. -/
theorem compact_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [ParacompactSpace Y] [PreirreducibleSpace Y] (f : X → Y)
    (he : Topology.IsClosedEmbedding f) :
    CountablyParacompactSpace X ∧ PseudocompactSpace X := by
  have : CountablyParacompactSpace Y := CountablyParacompactSpace.of_paracompactSpace
  have : CountablyCompactSpace Y :=
    countablyCompactSpace_of_countablyParacompactSpace_of_preirreducibleSpace
  have : CountablyCompactSpace X := Topology.IsClosedEmbedding.countablyCompactSpace he
  have : CountablyParacompactSpace X := CountablyParacompactSpace.of_countablyCompactSpace
  have : PseudocompactSpace X := PseudocompactSpace.of_countablyCompactSpace
  exact ⟨by assumption, this⟩

/-- Reflection of CountablyCompactSpace and an obstruction. -/
theorem compact_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X]
    [TopologicalSpace Y] [PseudocompactSpace Y] [CountablyParacompactSpace Y]
    [MetacompactSpace X] [T2Space X] (f : X → Y) (he : Topology.IsClosedEmbedding f)
    (h : ¬ CollectionwiseNormalSpace X) :
    ¬ CompletelyRegularSpace Y := by
  intro assumptionIn
  have : CountablyCompactSpace Y := countablyCompactSpace_of_pseudocompact_of_countablyParacompact
  have : CountablyCompactSpace X := Topology.IsClosedEmbedding.countablyCompactSpace he
  have : CompactSpace X := compactSpace_of_metacompactSpace_of_countablyCompactSpace
  have : ParacompactSpace X := paracompactSpace_of_compactSpace
  have : CollectionwiseNormalSpace X := collectionwiseNormalSpace_of_paracompactSpace
  exact h this

/-- Preservation of PseudocompactSpace and two consequences. -/
theorem pseudo_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [PreirreducibleSpace X] [CompletelyRegularSpace Y] [CountablyParacompactSpace Y]
    [MetacompactSpace Y] (f : X → Y) (hc : Continuous f) (hs : Function.Surjective f) :
    CountablyCompactSpace Y ∧ CompactSpace Y := by
  have : StronglyConnectedSpace X := PreirreducibleSpace.stronglyConnectedSpace
  have : PseudocompactSpace X := StronglyConnectedSpace.pseudocompactSpace
  have : PseudocompactSpace Y := PseudocompactSpace.of_surjective hc hs
  have : CountablyCompactSpace Y := countablyCompactSpace_of_pseudocompact_of_countablyParacompact
  have : CompactSpace Y := compactSpace_of_metacompactSpace_of_countablyCompactSpace
  exact ⟨by assumption, this⟩

/-- Preservation of PseudocompactSpace and an obstruction. -/
theorem pseudo_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [CompletelyRegularSpace Y] [CountablyParacompactSpace Y] [ParacompactSpace Y]
    [Countable Y] (f : X → Y) (hc : Continuous f) (hs : Function.Surjective f)
    (h : ¬ SeqCompactSpace Y) :
    ¬ CountablyCompactSpace X := by
  intro assumptionIn
  have : PseudocompactSpace X := PseudocompactSpace.of_countablyCompactSpace
  have : PseudocompactSpace Y := PseudocompactSpace.of_surjective hc hs
  have : CountablyCompactSpace Y := countablyCompactSpace_of_pseudocompact_of_countablyParacompact
  have : CompactSpace Y := compactSpace_of_paracompactSpace_of_countablyCompactSpace
  have : SeqCompactSpace Y := seqCompactSpace_of_compactSpace_of_countable
  exact h this

/-- Reflection of LocallyRelativelyCompactSpace and two consequences. -/
theorem relative_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [MetacompactSpace Y] [CountablyCompactSpace Y] [RegularSpace X] (f : X → Y)
    (he : Topology.IsClosedEmbedding f) :
    WeaklyLocallyCompactSpace X ∧ LocallyCompactSpace X := by
  have : CompactSpace Y := compactSpace_of_metacompactSpace_of_countablyCompactSpace
  have : LocallyRelativelyCompactSpace Y := LocallyRelativelyCompactSpace.of_compactSpace
  have : LocallyRelativelyCompactSpace X :=
    Topology.IsClosedEmbedding.locallyRelativelyCompactSpace he
  have : WeaklyLocallyCompactSpace X := LocallyRelativelyCompactSpace.weaklyLocallyCompactSpace
  have : LocallyCompactSpace X := locallyCompactSpace_of_regularSpace_of_weaklyLocallyCompactSpace
  exact ⟨by assumption, this⟩

/-- Reflection of LocallyRelativelyCompactSpace and an obstruction. -/
theorem relative_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X]
    [TopologicalSpace Y] [RegularSpace Y] [LindelofSpace X] [AnticompactSpace X] (f : X → Y)
    (he : Topology.IsClosedEmbedding f) (h : ¬ Countable X) :
    ¬ WeaklyLocallyCompactSpace Y := by
  intro assumptionIn
  have : LocallyRelativelyCompactSpace Y :=
    LocallyRelativelyCompactSpace.of_weaklyLocallyCompactSpace_of_regularSpace
  have : LocallyRelativelyCompactSpace X :=
    Topology.IsClosedEmbedding.locallyRelativelyCompactSpace he
  have : WeaklyLocallyCompactSpace X := LocallyRelativelyCompactSpace.weaklyLocallyCompactSpace
  have : SigmaCompactSpace X := sigmaCompactSpace_of_lindelofSpace_of_weaklyLocallyCompactSpace
  have : Countable X := AnticompactSpace.countable
  exact h this

/-- Reflection of CountablyParacompactSpace and two consequences. -/
theorem paracompact_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [CompactSpace Y] [LindelofSpace X] (f : X → Y) (he : Topology.IsClosedEmbedding f) :
    CountablyMetacompactSpace X ∧ ParacompactSpace X := by
  have : ParacompactSpace Y := paracompactSpace_of_compactSpace
  have : CountablyParacompactSpace Y := CountablyParacompactSpace.of_paracompactSpace
  have : CountablyParacompactSpace X := Topology.IsClosedEmbedding.countablyParacompactSpace he
  have : CountablyMetacompactSpace X := countablyMetacompactSpace_of_countablyParacompactSpace
  have : ParacompactSpace X := paracompactSpace_of_lindelofSpace_of_countablyParacompactSpace
  exact ⟨by assumption, this⟩

/-- Reflection of CountablyParacompactSpace and an obstruction. -/
theorem paracompact_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X]
    [TopologicalSpace Y] [PreirreducibleSpace X] (f : X → Y)
    (he : Topology.IsClosedEmbedding f) (h : ¬ PseudocompactSpace X) :
    ¬ PseudoMetrizableSpace Y := by
  intro assumptionIn
  have : ParacompactSpace Y := paracompactSpace_of_pseudoMetrizableSpace
  have : CountablyParacompactSpace Y := CountablyParacompactSpace.of_paracompactSpace
  have : CountablyParacompactSpace X := Topology.IsClosedEmbedding.countablyParacompactSpace he
  have : CountablyCompactSpace X :=
    countablyCompactSpace_of_countablyParacompactSpace_of_preirreducibleSpace
  have : PseudocompactSpace X := PseudocompactSpace.of_countablyCompactSpace
  exact h this

/-- Reflection of ScatteredSpace and two consequences. -/
theorem scattered_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [DiscreteTopology Y] [HereditarilyLindelofSpace X] (f : X → Y) (hi : Function.Injective f)
    (hc : Continuous f) :
    T0Space X ∧ Countable X := by
  have : ScatteredSpace Y := DiscreteTopology.scatteredSpace
  have : ScatteredSpace X := ScatteredSpace.of_injective hi hc
  have : T0Space X := ScatteredSpace.t0Space
  have : Countable X := ScatteredSpace.countable
  exact ⟨by assumption, this⟩

/-- Reflection of ScatteredSpace and an obstruction. -/
theorem scattered_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X]
    [TopologicalSpace Y] [T0Space Y] [T1Space X] [LocallyPathConnectedSpace X] (f : X → Y)
    (hi : Function.Injective f) (hc : Continuous f) (h : ¬ DiscreteTopology X) :
    ¬ Finite Y := by
  intro assumptionIn
  have : ScatteredSpace Y := ScatteredSpace.of_finite
  have : ScatteredSpace X := ScatteredSpace.of_injective hi hc
  have : TotallyDisconnectedSpace X := ScatteredSpace.totallyDisconnectedSpace
  have : TotallyPathDisconnectedSpace X := TotallyPathDisconnectedSpace.of_totallyDisconnectedSpace
  have : DiscreteTopology X := TotallyPathDisconnectedSpace.discreteTopology
  exact h this

/-- Reflection of TotallyPathDisconnectedSpace and two consequences. -/
theorem pathless_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [ScatteredSpace Y] [T1Space Y] (f : X → Y) (hi : Function.Injective f) (hc : Continuous f) :
    T1Space X ∧ R0Space X := by
  have : TotallyDisconnectedSpace Y := ScatteredSpace.totallyDisconnectedSpace
  have : TotallyPathDisconnectedSpace Y := TotallyPathDisconnectedSpace.of_totallyDisconnectedSpace
  have : TotallyPathDisconnectedSpace X := TotallyPathDisconnectedSpace.of_injective hi hc
  have : T1Space X := TotallyPathDisconnectedSpace.t1Space
  have : R0Space X := r0Space_of_t1Space
  exact ⟨by assumption, this⟩

/-- Reflection of TotallyPathDisconnectedSpace and an obstruction. -/
theorem pathless_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X]
    [TopologicalSpace Y] [PathPreconnectedSpace X] (f : X → Y) (hi : Function.Injective f)
    (hc : Continuous f) (h : ¬ ArcConnectedSpace X) :
    ¬ SequentiallyDiscreteSpace Y := by
  intro assumptionIn
  have : TotallyPathDisconnectedSpace Y := SequentiallyDiscreteSpace.totallyPathDisconnectedSpace
  have : TotallyPathDisconnectedSpace X := TotallyPathDisconnectedSpace.of_injective hi hc
  have : Subsingleton X := TotallyPathDisconnectedSpace.subsingleton
  have : ArcConnectedSpace X := ArcConnectedSpace.of_subsingleton
  exact h this

/-- Reflection of ExtremallyDisconnected and two consequences. -/
theorem extreme_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [PreirreducibleSpace Y] [T2Space X] (f : X → Y) (he : Topology.IsOpenEmbedding f) :
    SequentiallyDiscreteSpace X ∧ TotallySeparatedSpace X := by
  have : ExtremallyDisconnected Y := extremallyDisconnected_of_preirreducibleSpace
  have : ExtremallyDisconnected X := ExtremallyDisconnected.of_isOpenEmbedding he
  have : SequentiallyDiscreteSpace X := SequentiallyDiscreteSpace.of_extremallyDisconnected
  have : TotallySeparatedSpace X := ExtremallyDisconnected.totallySeparatedSpace
  exact ⟨by assumption, this⟩

/-- Reflection of ExtremallyDisconnected and an obstruction. -/
theorem extreme_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X]
    [TopologicalSpace Y] [TotallyDisconnectedSpace Y] [SemiregularSpace X]
    [LocallyConnectedSpace X] (f : X → Y) (he : Topology.IsOpenEmbedding f)
    (h : ¬ MetacompactSpace X) :
    ¬ LocallyConnectedSpace Y := by
  intro assumptionIn
  have : DiscreteTopology Y := discreteTopology_of_locallyConnectedSpace
  have : ExtremallyDisconnected Y := DiscreteTopology.extremallyDisconnected
  have : ExtremallyDisconnected X := ExtremallyDisconnected.of_isOpenEmbedding he
  have : ZeroDimensionalSpace X :=
    zeroDimensionalSpace_of_extremallyDisconnected_of_semiregularSpace
  have : ParacompactSpace X := paracompactSpace_of_locallyConnectedSpace_of_zeroDimensionalSpace
  have : MetacompactSpace X := metacompactSpace_of_paracompactSpace
  exact h this

/-- Reflection of FullyT4Space and two consequences. -/
theorem closed_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [ParacompactSpace Y] [T2Space Y] (f : X → Y) (he : Topology.IsClosedEmbedding f) :
    CollectionwiseNormalSpace X ∧ NormalSpace X := by
  have : NormalSpace Y := normalSpace_of_paracompactSpace_of_t2Space
  have : FullyT4Space Y := fullyT4Space_of_normalSpace_of_paracompactSpace
  have : FullyT4Space X := fullyT4Space_of_isClosedEmbedding he
  have : CollectionwiseNormalSpace X := FullyT4Space.collectionwiseNormalSpace
  have : NormalSpace X := FullyT4Space.normalSpace
  exact ⟨by assumption, this⟩

/-- Reflection of FullyT4Space and an obstruction. -/
theorem closed_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [T1Space X] (f : X → Y) (he : Topology.IsClosedEmbedding f) (h : ¬ SemiregularSpace X) :
    ¬ DiscreteTopology Y := by
  intro assumptionIn
  have : FullyT4Space Y := FullyT4Space.of_discreteTopology
  have : FullyT4Space X := fullyT4Space_of_isClosedEmbedding he
  have : NormalSpace X := FullyT4Space.normalSpace
  have : RegularSpace X := regularSpace_of_t1Space_of_normalSpace
  have : SemiregularSpace X := semiregularSpace_of_regularSpace
  exact h this

/-- Reflection of FullyT4Space and two consequences. -/
theorem full_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [ParacompactSpace Y] [RegularSpace Y] [T1Space X] (f : X → Y) (g : Y → X)
    (hc : Continuous f) (hg : Continuous g) (hinv : Function.LeftInverse g f) :
    NormalSpace X ∧ FullyNormalSpace X := by
  have : NormalSpace Y := normalSpace_of_paracompactSpace_of_regularSpace
  have : FullyT4Space Y := fullyT4Space_of_normalSpace_of_paracompactSpace
  have : FullyT4Space X := fullyT4Space_of_retract hc hg hinv
  have : NormalSpace X := FullyT4Space.normalSpace
  have : FullyNormalSpace X := fullyNormalSpace_of_fullyT4Space_of_t1Space
  exact ⟨by assumption, this⟩

/-- Reflection of FullyT4Space and an obstruction. -/
theorem full_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [RegularSpace X] (f : X → Y) (g : Y → X) (hc : Continuous f) (hg : Continuous g)
    (hinv : Function.LeftInverse g f) (h : ¬ CompletelyRegularSpace X) :
    ¬ DiscreteTopology Y := by
  intro assumptionIn
  have : FullyT4Space Y := FullyT4Space.of_discreteTopology
  have : FullyT4Space X := fullyT4Space_of_retract hc hg hinv
  have : CollectionwiseNormalSpace X := FullyT4Space.collectionwiseNormalSpace
  have : NormalSpace X := CollectionwiseNormalSpace.normalSpace
  have : CompletelyRegularSpace X := completelyRegularSpace_of_regularSpace_of_normalSpace
  exact h this

/-- Reflection of MetacompactSpace and two consequences. -/
theorem meta_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [CompactSpace Y] [SeparableSpace X] (f : X → Y) (he : Topology.IsClosedEmbedding f) :
    CountablyMetacompactSpace X ∧ LindelofSpace X := by
  have : ParacompactSpace Y := paracompactSpace_of_compactSpace
  have : MetacompactSpace Y := metacompactSpace_of_paracompactSpace
  have : MetacompactSpace X := Topology.IsClosedEmbedding.metacompactSpace he
  have : CountablyMetacompactSpace X := countablyMetacompactSpace_of_metacompactSpace
  have : LindelofSpace X := lindelofSpace_of_separableSpace_of_metacompactSpace
  exact ⟨by assumption, this⟩

/-- Reflection of MetacompactSpace and an obstruction. -/
theorem meta_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [CountablyCompactSpace X] [AnticompactSpace X] (f : X → Y)
    (he : Topology.IsClosedEmbedding f) (h : ¬ Finite X) :
    ¬ PseudoMetrizableSpace Y := by
  intro assumptionIn
  have : ParacompactSpace Y := paracompactSpace_of_pseudoMetrizableSpace
  have : MetacompactSpace Y := metacompactSpace_of_paracompactSpace
  have : MetacompactSpace X := Topology.IsClosedEmbedding.metacompactSpace he
  have : CompactSpace X := compactSpace_of_metacompactSpace_of_countablyCompactSpace
  have : Finite X := AnticompactSpace.finite
  exact h this

/-- Preservation of NormalSpace and two consequences. -/
theorem quotient_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [ParacompactSpace X] [T2Space X] [T1Space Y] (f : X → Y) (hc : Continuous f)
    (hcl : IsClosedMap f) (hs : Function.Surjective f) :
    CompletelyRegularSpace Y ∧ RegularSpace Y := by
  have : CollectionwiseNormalSpace X := collectionwiseNormalSpace_of_paracompactSpace
  have : NormalSpace X := CollectionwiseNormalSpace.normalSpace
  have : NormalSpace Y := normalSpace_of_closed_continuous_surjective hc hcl hs
  have : CompletelyRegularSpace Y := completelyRegularSpace_of_t1Space_of_normalSpace
  have : RegularSpace Y := regularSpace_of_t1Space_of_normalSpace
  exact ⟨by assumption, this⟩

/-- Preservation of NormalSpace and an obstruction. -/
theorem quotient_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X]
    [TopologicalSpace Y] [StronglyConnectedSpace Y] [CountablyMetacompactSpace Y] (f : X → Y)
    (hc : Continuous f) (hcl : IsClosedMap f) (hs : Function.Surjective f)
    (h : ¬ PseudocompactSpace Y) :
    ¬ UltraconnectedSpace X := by
  intro assumptionIn
  have : NormalSpace X := UltraconnectedSpace.normalSpace
  have : NormalSpace Y := normalSpace_of_closed_continuous_surjective hc hcl hs
  have : UltraconnectedSpace Y := ultraconnectedSpace_of_normalSpace_of_stronglyConnectedSpace
  have : CountablyCompactSpace Y :=
    countablyCompactSpace_of_ultraconnectedSpace_of_countablyMetacompactSpace
  have : PseudocompactSpace Y := PseudocompactSpace.of_countablyCompactSpace
  exact h this

/-- Reflection of MetacompactSpace and two consequences. -/
theorem retract_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [RegularSpace Y] [LindelofSpace Y] [SeparableSpace X] (f : X → Y) (g : Y → X)
    (hc : Continuous f) (hg : Continuous g) (hinv : Function.LeftInverse g f) :
    LindelofSpace X ∧ CountablyMetacompactSpace X := by
  have : ParacompactSpace Y := ParacompactSpace.of_regularSpace_of_lindelofSpace
  have : MetacompactSpace Y := metacompactSpace_of_paracompactSpace
  have : MetacompactSpace X := metacompactSpace_of_retract hc hg hinv
  have : LindelofSpace X := lindelofSpace_of_separableSpace_of_metacompactSpace
  have : CountablyMetacompactSpace X := countablyMetacompactSpace_of_metacompactSpace
  exact ⟨by assumption, this⟩

/-- Reflection of MetacompactSpace and an obstruction. -/
theorem retract_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X]
    [TopologicalSpace Y] [UltraconnectedSpace X] (f : X → Y) (g : Y → X) (hc : Continuous f)
    (hg : Continuous g) (hinv : Function.LeftInverse g f) (h : ¬ SeqCompactSpace X) :
    ¬ ParacompactSpace Y := by
  intro assumptionIn
  have : MetacompactSpace Y := metacompactSpace_of_paracompactSpace
  have : MetacompactSpace X := metacompactSpace_of_retract hc hg hinv
  have : CompactSpace X := compactSpace_of_ultraconnectedSpace_of_metacompactSpace
  have : SeqCompactSpace X := seqCompactSpace_of_compactSpace_of_ultraconnectedSpace
  exact h this

/-- Reflection of CountablyMetacompactSpace and two consequences. -/
theorem pointfinite_pair (X : Type u) (Y : Type v) [TopologicalSpace X] [TopologicalSpace Y]
    [ParacompactSpace Y] [LindelofSpace X] [NormalSpace X] (f : X → Y) (g : Y → X)
    (hc : Continuous f) (hg : Continuous g) (hinv : Function.LeftInverse g f) :
    MetacompactSpace X ∧ CountablyParacompactSpace X := by
  have : CountablyParacompactSpace Y := CountablyParacompactSpace.of_paracompactSpace
  have : CountablyMetacompactSpace Y := countablyMetacompactSpace_of_countablyParacompactSpace
  have : CountablyMetacompactSpace X := countablyMetacompactSpace_of_retract hc hg hinv
  have : MetacompactSpace X := metacompactSpace_of_lindelofSpace_of_countablyMetacompactSpace
  have : CountablyParacompactSpace X := countablyParacompactSpace_of_normal_countablyMetacompact
  exact ⟨by assumption, this⟩

/-- Reflection of CountablyMetacompactSpace and an obstruction. -/
theorem pointfinite_obstruction (X : Type u) (Y : Type v) [TopologicalSpace X]
    [TopologicalSpace Y] [NormalSpace X] [PreirreducibleSpace X] (f : X → Y) (g : Y → X)
    (hc : Continuous f) (hg : Continuous g) (hinv : Function.LeftInverse g f)
    (h : ¬ PseudocompactSpace X) :
    ¬ ParacompactSpace Y := by
  intro assumptionIn
  have : MetacompactSpace Y := metacompactSpace_of_paracompactSpace
  have : CountablyMetacompactSpace Y := countablyMetacompactSpace_of_metacompactSpace
  have : CountablyMetacompactSpace X := countablyMetacompactSpace_of_retract hc hg hinv
  have : CountablyParacompactSpace X := countablyParacompactSpace_of_normal_countablyMetacompact
  have : CountablyCompactSpace X :=
    countablyCompactSpace_of_countablyParacompactSpace_of_preirreducibleSpace
  have : PseudocompactSpace X := PseudocompactSpace.of_countablyCompactSpace
  exact h this

end EmendExamples

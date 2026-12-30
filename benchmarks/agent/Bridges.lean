/- Twenty Mathlib-only training problems leading up to topology checkpoints. -/
import Mathlib.Topology.Basic
import Mathlib.Topology.Closure
import Mathlib.Topology.Continuous
import Mathlib.Topology.Constructions
import Mathlib.Topology.Compactness.Compact
import Mathlib.Topology.Maps.Basic
import Mathlib.Topology.Separation.Hausdorff

open Set Topology
set_option autoImplicit false
variable {X Y : Type*} [TopologicalSpace X] [TopologicalSpace Y]
  {f : X → Y} {s t : Set X} {u v : Set Y}

namespace EmendExamples

/-- Start with two open sets. -/
theorem open_1 (hs : IsOpen s) (ht : IsOpen t) : IsOpen (s ∩ t) := by
  exact hs.inter ht

/-- Work with the complement of a closed set. -/
theorem closed_1 (hs : IsClosed s) : IsOpen sᶜ := by
  exact hs.isOpen_compl

/-- Identify a closure. -/
theorem closure_1 (hs : IsClosed s) : closure s = s := by
  exact hs.closure_eq

/-- Use a continuous preimage. -/
theorem map_1 (hf : Continuous f) (hu : IsOpen u) : IsOpen (f ⁻¹' u) := by
  exact hu.preimage hf

/-- Use the closed set to cut away part of the open set. -/
theorem open_2 (hs : IsOpen s) (ht : IsClosed t) : IsOpen (s \ t) := by
  exact hs.sdiff ht

/-- Combine two closed preimages. -/
theorem closed_2 (hf : Continuous f) (hu : IsClosed u) (hv : IsClosed v) :
    IsClosed ((f ⁻¹' u) ∪ (f ⁻¹' v)) := by
  exact (hu.preimage hf).union (hv.preimage hf)

/-- Use the least closed superset. -/
theorem closure_2 (ht : IsClosed t) (hst : s ⊆ t) : closure s ⊆ t := by
  exact closure_minimal hst ht

/-- Map a compact set to a Hausdorff space. -/
theorem map_2 [T2Space Y] (hf : Continuous f) (hs : IsCompact s) : IsClosed (f '' s) := by
  exact (hs.image hf).isClosed

/-- Separate a compact image from a preimage. -/
theorem open_3 [T2Space Y] (hf : Continuous f) (hs : IsCompact s) (ht : IsOpen t) :
    IsOpen (t \ f ⁻¹' (f '' s)) := by
  exact ht.sdiff ((hs.image hf).isClosed.preimage hf)

/-- Replace the complement by a preimage of a closed set. -/
theorem closed_3 (hf : Continuous f) (hu : IsOpen u) (hs : IsClosed s) :
    IsClosed (s ∩ (f ⁻¹' u)ᶜ) := by
  exact hs.inter (hu.preimage hf).isClosed_compl

/-- Use continuity to bound a closure. -/
theorem closure_3 (hf : Continuous f) (hu : IsClosed u) (h : MapsTo f s u) :
    closure s ⊆ f ⁻¹' u := by
  exact closure_minimal h (hu.preimage hf)

/-- Cut a compact set with a closed constraint. -/
theorem map_3 (hf : Continuous f) (hs : IsCompact s) (hu : IsClosed u) :
    IsCompact (f '' (s ∩ f ⁻¹' u)) := by
  exact (hs.inter_right (hu.preimage hf)).image hf

/-- Pull back an interior and use maximality. -/
theorem open_4 (hf : Continuous f) : f ⁻¹' interior u ⊆ interior (f ⁻¹' u) := by
  exact interior_maximal (preimage_mono interior_subset) (isOpen_interior.preimage hf)

/-- A compact graph image is closed. -/
theorem closed_4 [T2Space X] [T2Space Y] (hf : Continuous f) (hs : IsCompact s) :
    IsClosed ((fun x ↦ (x, f x)) '' s) := by
  exact (hs.image (continuous_id.prodMk hf)).isClosed

/-- Extend a map into a closed target from an arbitrary set. -/
theorem closure_4 (hf : Continuous f) : f '' closure s ⊆ closure (f '' s) := by
  exact image_subset_iff.mpr (closure_minimal
    (fun x hx ↦ subset_closure (mem_image_of_mem f hx)) (isClosed_closure.preimage hf))

/-- Use compactness of a product to control a projection. -/
theorem map_4 [T2Space X] (hs : IsCompact s) (hu : IsCompact u)
    {w : Set (X × Y)} (hw : IsClosed w) : IsClosed (Prod.fst '' ((s ×ˢ u) ∩ w)) := by
  exact (((hs.prod hu).inter_right hw).image continuous_fst).isClosed

/-- Separate a point outside a closed compact image. -/
theorem open_5 [T2Space Y] (hf : Continuous f) (hs : IsCompact s)
    {y : Y} (hy : y ∉ f '' s) : ∃ v : Set Y, IsOpen v ∧ y ∈ v ∧ Disjoint v (f '' s) := by
  exact ⟨(f '' s)ᶜ, (hs.image hf).isClosed.isOpen_compl, hy, disjoint_compl_left⟩

/-- The projected portion of a closed set bounded by a compact box is closed. -/
theorem closed_5 [T2Space X] (hs : IsCompact s) (hu : IsCompact u)
    {w : Set (X × Y)} (hw : IsClosed w) (hb : w ⊆ s ×ˢ u) :
    IsClosed (Prod.fst '' w) := by
  have hc : IsCompact w := (hs.prod hu).of_isClosed_subset hw hb
  exact (hc.image continuous_fst).isClosed

/-- Identify the closure of an image whenever the original set lies in a compact set. -/
theorem closure_5 [T2Space X] [T2Space Y] (hf : Continuous f)
    (ht : IsCompact t) (hst : s ⊆ t) : closure (f '' s) = f '' closure s := by
  have hc : IsCompact (closure s) :=
    ht.of_isClosed_subset isClosed_closure (closure_minimal hst ht.isClosed)
  refine Subset.antisymm (closure_minimal (image_mono subset_closure) (hc.image hf).isClosed) ?_
  exact image_subset_iff.mpr (closure_minimal
    (fun x hx ↦ subset_closure (mem_image_of_mem f hx)) (isClosed_closure.preimage hf))

/-- Intersecting an image with a closed set preserves compactness. -/
theorem map_5 (hf : Continuous f) (hs : IsCompact s) (hu : IsClosed u) :
    IsCompact ((f '' s) ∩ u) ∧ (f '' s) ∩ u = f '' (s ∩ f ⁻¹' u) := by
  refine ⟨(hs.image hf).inter_right hu, ?_⟩
  ext y
  constructor
  · rintro ⟨⟨x, hx, rfl⟩, hy⟩
    exact ⟨x, ⟨hx, hy⟩, rfl⟩
  · rintro ⟨x, ⟨hx, hy⟩, rfl⟩
    exact ⟨⟨x, hx, rfl⟩, hy⟩

end EmendExamples

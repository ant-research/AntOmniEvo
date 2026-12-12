"""MAP-Elites selection / elimination / constraint-gate behavior."""

from antomnievo.evolution_algorithm.features import FeatureSpec, default_feature_specs
from antomnievo.evolution_algorithm.map_elites import MapElitesEvolutionAlgorithm
from antomnievo.model.antomnievo_data import CandidateAcceptanceContext, CandidateDecision
from antomnievo.model.evaluation_result import EvaluationResult
from antomnievo.store.candidate_store import LocalCandidateStore

def _features() -> list[FeatureSpec]:
    """Fixed ranges keep cell coordinates deterministic in tests."""
    return [
        FeatureSpec(name="score", bins=5, value_range=(0.0, 1.0), scale="linear"),
        FeatureSpec(name="system.tokens", bins=3, value_range=(0.0, 12_000.0), scale="linear"),
        FeatureSpec(name="system.latency", bins=3, value_range=(0.0, 10.0), scale="linear"),
    ]

def _make_candidate(store: LocalCandidateStore, score: float, tokens: float, latency: float = 1.0) -> str:
    meta = store.create_root(state="pending")
    store.update_summary_scores(
        meta.candidate_id,
        [EvaluationResult(data_id="d1", metric_name="m", score=score, reason="test")],
    )
    store.update_summary_metrics(
        meta.candidate_id,
        {"system.tokens": tokens, "system.latency": latency},
    )
    return meta.candidate_id

def _context(
    parent_id: str,
    child_id: str,
    parent_tokens: float,
    child_tokens: float,
    parent_scores: list[float],
    child_scores: list[float],
    latency: float = 1.0,
) -> CandidateAcceptanceContext:
    return CandidateAcceptanceContext(
        parent_id=parent_id,
        child_id=child_id,
        parent_batch_scores=parent_scores,
        child_batch_scores=child_scores,
        improvement=sum(child_scores) - sum(parent_scores),
        threshold=0.0,
        parent_metrics={"system.tokens": parent_tokens, "system.latency": latency},
        child_metrics={"system.tokens": child_tokens, "system.latency": latency},
        batch_size=1,
    )

def test_default_grid_is_accuracy_x_latency_3x3():
    specs = default_feature_specs()
    assert [spec.name for spec in specs] == ["eval.accuracy", "system.latency"]
    assert [spec.bins for spec in specs] == [3, 3]

def test_select_without_scores_falls_back_to_uniform(tmp_path):
    store = LocalCandidateStore(str(tmp_path))
    ids = {store.create_root(state="pending").candidate_id for _ in range(3)}
    algorithm = MapElitesEvolutionAlgorithm(store, features=_features(), seed=1)

    selected = algorithm.select(num=2)

    assert len(selected) == len(set(selected)) == 2
    assert set(selected) <= ids

def test_select_returns_unique_candidates(tmp_path):
    """select() draws distinct archive elites — one per occupied cell."""
    store = LocalCandidateStore(str(tmp_path))
    ids = [
        _make_candidate(store, 0.9, 100),
        _make_candidate(store, 0.5, 5_000),
        _make_candidate(store, 0.4, 11_000),
    ]
    # Different cost bands -> different cells -> all three are archive elites.
    # Pareto filtering off so the cheap candidates stay selectable despite
    # losing on score+latency to the 0.9 candidate.
    algorithm = MapElitesEvolutionAlgorithm(
        store, features=_features(), pareto_filter_elites=False, seed=1
    )

    selected = algorithm.select(num=3)

    assert len(selected) == len(set(selected)) == 3
    assert set(selected) == set(ids)


def test_select_waits_when_all_elites_evolving(tmp_path):
    """Archive purity: no pending elite -> select() returns [] and the slot
    waits, rather than falling back to non-elite candidates."""
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    winner = _make_candidate(store, 0.5, 5_000)
    loser = _make_candidate(store, 0.45, 5_000)  # same cell, dominated rank
    elite = _make_candidate(store, 0.9, 100)
    # elite_per_cell=1 so the loser is a plain non-elite (with the default 2
    # it would be archived as the cell's runner-up and thus selectable).
    algorithm = MapElitesEvolutionAlgorithm(
        store, features=_features(), elite_per_cell=1, seed=1
    )

    # Freeze both elites; only the same-cell loser stays pending.
    store.set_state(winner, "evolving")
    store.set_state(elite, "evolving")

    selected = algorithm.select(num=1)

    assert selected == []
    assert store.get_meta(loser).state == "pending"  # not chosen, not retired


def test_elite_per_cell_keeps_top_k(tmp_path):
    """elite_per_cell=2 archives both members of a cell instead of pruning
    the runner-up — the archive-native mutation-diversity mechanism."""
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    first = _make_candidate(store, 0.5, 5_000)
    second = _make_candidate(store, 0.45, 5_000)
    third = _make_candidate(store, 0.40, 5_000)  # beyond elite_per_cell=2
    # Pareto filtering off: with it on, the dominated #2/#3 would be dropped
    # as elites regardless of per-cell rank.
    algorithm = MapElitesEvolutionAlgorithm(
        store, features=_features(), pareto_filter_elites=False, seed=1
    )

    eliminated = algorithm.eliminate()

    assert eliminated == [(third, f"non-elite in cell 2-1-0 (elite={first})")]
    assert store.get_meta(first).state == "pending"
    assert store.get_meta(second).state == "pending"
    assert store.get_meta(third).state == "unavailable"


def test_range_cache_converges_to_live_population(tmp_path):
    """Adaptive bounds follow the undominated survivors only: a DOMINATED
    outlier (lower score, higher latency) never stretches the range at all —
    it is Pareto-dropped before range resolution, so one infra-wipeout run
    cannot collapse the whole binning (the 2026-12-12 ¥40/case incident)."""
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    fast = _make_candidate(store, 0.9, 100, latency=100.0)
    slow = _make_candidate(store, 0.5, 5_000, latency=400.0)  # dominated by fast
    features = [
        FeatureSpec(name="score", bins=3, value_range=(0.0, 1.0), scale="linear"),
        FeatureSpec(name="system.tokens", bins=3, value_range=(0.0, 12_000.0), scale="linear"),
        # adaptive range (no value_range) so the cache governs
        FeatureSpec(name="system.latency", bins=3, scale="linear"),
    ]
    algorithm = MapElitesEvolutionAlgorithm(store, features=features, seed=1)

    eliminated = algorithm.eliminate()
    # The dominated outlier is retired at the door...
    assert [cid for cid, _ in eliminated] == [slow]
    assert "dominated (pre-binning Pareto)" in eliminated[0][1]
    # ...therefore the live bound NEVER saw its 400s: survivors span 100s only
    # (resolve_range pads a single-point observation to a value-based margin).
    cached_lo, cached_hi = algorithm._range_cache["system.latency"]
    assert cached_lo == 100.0   # single survivor: min == max == 100
    assert cached_hi == 110.0  # value + 10% margin, NOT 400/430

    # A high-scorer that is NOT dominated still widens the bound normally.
    second = _make_candidate(store, 0.95, 200, latency=110.0)
    algorithm.eliminate()
    cached_lo, cached_hi = algorithm._range_cache["system.latency"]
    assert cached_lo == 99.0   # 100 - 10% margin (10 span * 0.1)
    assert cached_hi == 111.0  # 110 + 10% margin
    assert store.get_meta(fast).state == "pending"
    assert store.get_meta(second).state == "pending"


def test_eliminate_keeps_one_elite_per_cell(tmp_path):
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    winner = _make_candidate(store, 0.5, 5_000)
    loser = _make_candidate(store, 0.45, 5_000)  # same score/cost cell as winner
    algorithm = MapElitesEvolutionAlgorithm(
        store, features=_features(), elite_per_cell=1
    )

    eliminated = algorithm.eliminate()

    assert [cid for cid, _ in eliminated] == [loser]
    assert store.get_meta(winner).state == "pending"
    assert store.get_meta(loser).state == "unavailable"

def test_eliminate_keeps_candidates_from_different_cost_bands(tmp_path):
    store = LocalCandidateStore(str(tmp_path))
    cheap = _make_candidate(store, 0.9, 100)
    mid = _make_candidate(store, 0.5, 5_000)
    expensive = _make_candidate(store, 0.4, 11_000)
    algorithm = MapElitesEvolutionAlgorithm(
        store,
        features=_features(),
        pareto_filter_elites=False,  # pure per-cell elitism, no dominance pruning
    )

    eliminated = algorithm.eliminate()

    assert eliminated == []
    for cid in (cheap, mid, expensive):
        assert store.get_meta(cid).state == "pending"

def test_pareto_filter_drops_dominated_cell_elite(tmp_path):
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    high_score_high_latency = _make_candidate(store, 0.9, 100, latency=9.0)
    low_score_low_latency = _make_candidate(store, 0.5, 100, latency=1.0)
    dominated = _make_candidate(store, 0.2, 100, latency=9.5)  # high latency + low score
    algorithm = MapElitesEvolutionAlgorithm(
        store,
        features=_features(),
        pareto_filter_elites=True,
    )

    eliminated = algorithm.eliminate()

    assert [cid for cid, _ in eliminated] == [dominated]
    assert "dominated (pre-binning Pareto)" in eliminated[0][1]
    assert store.get_meta(high_score_high_latency).state == "pending"
    assert store.get_meta(low_score_low_latency).state == "pending"
    assert store.get_meta(dominated).state == "unavailable"

def test_pareto_filter_can_be_disabled(tmp_path):
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    _make_candidate(store, 0.9, 100, latency=9.0)
    _make_candidate(store, 0.5, 100, latency=1.0)
    dominated = _make_candidate(store, 0.2, 100, latency=9.5)
    algorithm = MapElitesEvolutionAlgorithm(
        store,
        features=_features(),
        pareto_filter_elites=False,
    )

    eliminated = algorithm.eliminate()

    assert dominated not in [cid for cid, _ in eliminated]
    assert store.get_meta(dominated).state == "pending"

def test_constraint_rejects_over_budget_child(tmp_path):
    store = LocalCandidateStore(str(tmp_path))
    parent = _make_candidate(store, 0.8, 100)
    algorithm = MapElitesEvolutionAlgorithm(
        store,
        features=_features(),
        constraints={"system.tokens": ("<=", 5_000)},
        seed=1,
    )

    decision = algorithm.accept_candidate(
        _context(parent, "child", parent_tokens=100, child_tokens=11_000,
                 parent_scores=[0.8], child_scores=[0.8])
    )

    assert decision == CandidateDecision.REJECT

def test_constraint_does_not_deadlock_when_parent_also_violates(tmp_path):
    store = LocalCandidateStore(str(tmp_path))
    parent = _make_candidate(store, 0.8, 11_000)
    algorithm = MapElitesEvolutionAlgorithm(
        store,
        features=_features(),
        constraints={"system.tokens": ("<=", 5_000)},
        seed=1,
    )

    decision = algorithm.accept_candidate(
        _context(parent, "child", parent_tokens=11_000, child_tokens=9_000,
                 parent_scores=[0.8], child_scores=[0.8])
    )

    # Both violate: no hard reject. Without QD acceptance, the default score
    # gate decides.
    assert decision == CandidateDecision.DEFAULT

# ── eval.accuracy × latency grid (the default descriptor pair) ───────────

def _accuracy_features() -> list[FeatureSpec]:
    """The default raw-descriptor grid with fixed, deterministic ranges."""
    return [
        FeatureSpec(name="eval.accuracy", bins=3, value_range=(0.0, 1.0), scale="linear"),
        FeatureSpec(name="system.latency", bins=3, value_range=(0.0, 90.0), scale="linear"),
    ]

def _make_accuracy_candidate(
    store: LocalCandidateStore, score: float, accuracy: float, latency: float
) -> str:
    meta = store.create_root(state="pending")
    store.update_summary_scores(
        meta.candidate_id,
        [EvaluationResult(data_id="d1", metric_name="m", score=score, reason="test")],
    )
    store.update_summary_metrics(
        meta.candidate_id,
        {"eval.accuracy": accuracy, "system.latency": latency},
    )
    return meta.candidate_id

def test_eliminate_bins_by_eval_accuracy_not_avg_score(tmp_path):
    """The accuracy descriptor — not the (possibly fused) avg_score — decides
    the cell; same accuracy + latency lands in one cell and only the higher
    avg_score survives."""
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    winner = _make_accuracy_candidate(store, score=0.8, accuracy=0.5, latency=30.0)
    loser = _make_accuracy_candidate(store, score=0.5, accuracy=0.5, latency=30.0)
    algorithm = MapElitesEvolutionAlgorithm(
        store, features=_accuracy_features(), elite_per_cell=1
    )

    eliminated = algorithm.eliminate()

    assert [cid for cid, _ in eliminated] == [loser]
    assert store.get_meta(winner).state == "pending"

def test_eliminate_keeps_different_accuracy_latency_niches(tmp_path):
    """Same avg_score, different (accuracy, latency) niches — per-cell
    elitism keeps both even though avg_score is identical."""
    store = LocalCandidateStore(str(tmp_path))
    fast_accurate = _make_accuracy_candidate(store, score=0.5, accuracy=0.9, latency=10.0)
    slow_sloppy = _make_accuracy_candidate(store, score=0.5, accuracy=0.1, latency=80.0)
    algorithm = MapElitesEvolutionAlgorithm(
        store,
        features=_accuracy_features(),
        pareto_filter_elites=False,  # pure per-cell elitism
    )

    eliminated = algorithm.eliminate()

    assert eliminated == []
    assert store.get_meta(fast_accurate).state == "pending"
    assert store.get_meta(slow_sloppy).state == "pending"

def test_missing_eval_accuracy_is_unbinned_and_eliminated(tmp_path):
    """A candidate without the accuracy metric cannot be placed on the grid;
    it is eliminated once a binned candidate exists."""
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    binned = _make_accuracy_candidate(store, score=0.5, accuracy=0.5, latency=30.0)
    meta = store.create_root(state="pending")
    # Score below the binned candidate's: an unbinned global best is protected
    # by eliminate(), so we isolate the unbinned-elimination path here.
    store.update_summary_scores(
        meta.candidate_id,
        [EvaluationResult(data_id="d1", metric_name="m", score=0.4, reason="test")],
    )
    store.update_summary_metrics(meta.candidate_id, {"system.latency": 30.0})
    unbinned = meta.candidate_id
    algorithm = MapElitesEvolutionAlgorithm(
        store, features=_accuracy_features(), elite_per_cell=1
    )

    eliminated = algorithm.eliminate()

    assert [cid for cid, _ in eliminated] == [unbinned]
    assert "unbinned" in eliminated[0][1]
    assert store.get_meta(binned).state == "pending"


def _make_cost_candidate(store, score, cost_yuan, tokens=100.0, latency=1.0):
    meta = store.create_root(state="pending")
    store.update_summary_scores(
        meta.candidate_id,
        [EvaluationResult(data_id="d1", metric_name="m", score=score, reason="test")],
    )
    store.update_summary_metrics(
        meta.candidate_id,
        {"system.tokens": tokens, "system.latency": latency, "eval.cost_yuan": cost_yuan},
    )
    return meta.candidate_id


def _anchor_global_best(store):
    """A strictly better candidate in its own cell so the dominated elite
    below is NOT also the global best (eliminate() never retires that)."""
    meta = store.create_root(state="pending")
    store.update_summary_scores(
        meta.candidate_id,
        [EvaluationResult(data_id="d1", metric_name="m", score=1.0, reason="test")],
    )
    store.update_summary_metrics(
        meta.candidate_id, {"system.tokens": 6_000.0, "system.latency": 5.0},
    )
    return meta.candidate_id


def test_pareto_filter_uses_declared_descriptor_direction(tmp_path):
    """higher_is_better=False on the descriptor: same score, more spend
    -> dominated. With the direction missing (or wrong) the filter would
    keep the expensive elite and invert the accuracy-vs-cost trade-off."""
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    _anchor_global_best(store)
    cheap = _make_cost_candidate(store, 0.9, 1.0)
    dominated = _make_cost_candidate(store, 0.9, 5.0)
    features = _features() + [
        FeatureSpec(name="eval.cost_yuan", bins=3, scale="log", higher_is_better=False),
    ]
    algorithm = MapElitesEvolutionAlgorithm(
        store, features=features, pareto_filter_elites=True,
    )

    eliminated = algorithm.eliminate()

    assert [cid for cid, _ in eliminated] == [dominated]
    assert "dominated (pre-binning Pareto)" in eliminated[0][1]
    assert store.get_meta(cheap).state == "pending"


def test_undeclared_direction_keeps_expensive_elite_dominated_by_default(tmp_path):
    """Without a declared direction an unknown metric name defaults to
    higher-is-better, so with equal scores the EXPENSIVE elite dominates
    and the cheap one is retired — the exact failure the declared
    direction exists to prevent."""
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    _anchor_global_best(store)
    cheap = _make_cost_candidate(store, 0.9, 1.0)
    expensive = _make_cost_candidate(store, 0.9, 5.0)
    features = _features() + [
        FeatureSpec(name="eval.cost_yuan", bins=3, scale="log"),
    ]
    algorithm = MapElitesEvolutionAlgorithm(
        store, features=features, pareto_filter_elites=True,
    )

    eliminated = algorithm.eliminate()

    assert [cid for cid, _ in eliminated] == [cheap]
    assert store.get_meta(expensive).state == "pending"


def test_nongrid_spec_joins_pareto_filter_but_not_grid(tmp_path):
    """grid=False: the spec still enters the Pareto comparison (here
    accuracy higher-is-better retires the less accurate same-cost elite)
    but the grid stays cost-only — both elites share one cell and
    feature_dimensions lists no accuracy axis."""
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    _anchor_global_best(store)
    accurate = _make_cost_candidate(store, 0.51, 1.0)
    inaccurate = _make_cost_candidate(store, 0.50, 1.0)  # same spend cell
    features = [
        FeatureSpec(name="eval.cost_yuan", bins=3, scale="log", higher_is_better=False),
        FeatureSpec(name="eval.accuracy", higher_is_better=True, grid=False),
    ]
    store.update_summary_metrics(accurate, {"eval.accuracy": 1.0, "eval.cost_yuan": 1.0})
    store.update_summary_metrics(inaccurate, {"eval.accuracy": 0.0, "eval.cost_yuan": 1.0})
    algorithm = MapElitesEvolutionAlgorithm(store, features=features, pareto_filter_elites=True)

    # Same cost value -> same cell, regardless of the accuracy difference.
    eliminated = algorithm.eliminate()

    assert [cid for cid, _ in eliminated] == [inaccurate]
    assert algorithm.feature_dimensions == ["eval.cost_yuan"]
    assert store.get_meta(accurate).state == "pending"


def test_quality_gate_retires_zero_measurements_before_pareto(tmp_path):
    """A broken measurement (zero cost or zero accuracy across a full set)
    is retired BEFORE Pareto/binning — a ¥0 phantom is unbeatable on the
    cost axis, so waiting for Pareto would never remove it."""
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    # A strictly better real candidate keeps the zero measurements off the
    # global-best protection (eliminate() never retires the global best).
    healthy = _make_cost_candidate(store, 1.0, 2.0)
    phantom = _make_cost_candidate(store, 0.9, 0.0)  # "cheapest ever", all zero
    zero_acc = _make_cost_candidate(store, 0.5, 3.0)  # real cost...
    store.update_summary_metrics(  # ...but measured accuracy of zero
        zero_acc, {"eval.accuracy": 0.0},
    )
    features = _features() + [
        FeatureSpec(name="eval.cost_yuan", bins=3, scale="linear", higher_is_better=False),
        FeatureSpec(name="eval.accuracy", bins=3, scale="linear"),
    ]
    algorithm = MapElitesEvolutionAlgorithm(store, features=features, seed=1)

    eliminated = algorithm.eliminate()

    ids = [cid for cid, _ in eliminated]
    reasons = {cid: reason for cid, reason in eliminated}
    assert sorted(ids) == sorted([phantom, zero_acc])
    assert "quality gate (zero measurement)" in reasons[phantom]
    assert "quality gate (zero measurement)" in reasons[zero_acc]
    assert store.get_meta(healthy).state == "pending"
    assert store.get_meta(phantom).state == "unavailable"

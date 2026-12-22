from techpulse.pipeline import scoring as sc


def signals(**kw):
    base = dict(base_relevance=5.0, novelty_score=0.5, source_quality=0.5, topic_match=0.5, priority_boost=0.0)
    base.update(kw)
    return sc.RankSignals(**base)


def test_score_range_and_blocking():
    top = sc.compute_final_score(signals(base_relevance=10, novelty_score=1, source_quality=1, topic_match=1,
                                         priority_boost=1, semantic_interest_score=1))
    assert top == 10.0
    assert sc.compute_final_score(signals(semantic_interest_score=-1, base_relevance=0, novelty_score=0,
                                          source_quality=0, topic_match=0)) == 0.0
    assert sc.compute_final_score(signals(is_blocked=True)) == 0.0


def test_llm_score_changes_the_final_score():
    assert sc.compute_final_score(signals(base_relevance=9)) > sc.compute_final_score(signals(base_relevance=2))


def test_topic_match():
    assert sc.topic_match([], ["AI"]) == 0.5
    assert sc.topic_match(["AI", "Rust"], ["ai"]) == 0.5
    assert sc.topic_match(["Go"], ["AI"]) == 0.0


def test_source_quality_is_smoothed():
    assert sc.source_quality(0, 0) == 0.5
    assert sc.source_quality(100, 0) == 0.1
    assert sc.source_quality(8, 8) == 0.9


def test_cosine():
    assert sc.cosine([1, 0], [1, 0]) == 1.0
    assert sc.cosine([1, 0], [0, 1]) == 0.0
    assert sc.cosine(None, [1]) == 0.0
    assert sc.cosine([1, 2], [1]) == 0.0


def test_contains_any():
    assert sc.contains_any("rust is great", ["Rust"])
    assert not sc.contains_any("python", ["", "go"])

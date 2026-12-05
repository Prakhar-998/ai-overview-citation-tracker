from tracker.config import ROOT, assign_cluster, load_blogs, load_clusters, load_gsc, load_settings


def test_load_config_files():
    clusters = load_clusters()
    assert {c.key for c in clusters} == {"fde", "genai", "aiops", "quantum", "aimarketing", "aipm"}
    assert load_settings()["max_serp_calls"] > 0


def test_assign_cluster():
    clusters = load_clusters()
    assert assign_cluster("Best GenAI course", clusters) == "genai"
    assert assign_cluster("forward deployed engineer salary", clusters) == "fde"
    assert assign_cluster("python tutorial", clusters) is None


def test_load_sample_inputs():
    clusters = load_clusters()
    blogs = load_blogs(ROOT / "data/sample/blogs.csv", clusters)
    assert [b.cluster for b in blogs] == ["fde", "genai"]
    gsc = load_gsc(ROOT / "data/sample/gsc.csv", clusters)
    assert gsc[0].impressions == 4200 and gsc[0].cluster == "fde"


def test_raw_gsc_export_headers(tmp_path):
    p = tmp_path / "Queries.csv"
    p.write_text('Top queries,Clicks,Impressions,CTR,Position\n"GenAI Course Fees",3,"1,200",0.2%,8.1\nzero,0,0,0%,1\n')
    rows = load_gsc(p, load_clusters())
    assert len(rows) == 1 and rows[0].query == "genai course fees" and rows[0].impressions == 1200


def test_gsc_query_whitespace_collapsed(tmp_path):
    p = tmp_path / "gsc.csv"
    p.write_text('query,impressions\n"which genai program best prepares you for an engineering \nrole?",40\n')
    rows = load_gsc(p, load_clusters())
    assert rows[0].query == "which genai program best prepares you for an engineering role?"


def test_blog_cluster_comes_from_the_cluster_column(caplog):
    from tracker.config import blogs_from_rows
    clusters = load_clusters(active_only=False)
    rows = [{"title": "GenAI course fees", "cluster": "FDE"},  # the column wins over keywords
            {"title": "Quantum computing jobs", "cluster": "Quantum Computing"},
            {"title": "AI PM roles", "cluster": "ai product mgmt"},  # a label, any case
            {"title": "Best GenAI course", "cluster": ""},  # empty: keyword matching
            {"title": "Something", "cluster": "Robotics"}]  # not in programs.yaml
    assert [b.cluster for b in blogs_from_rows(rows, clusters)] == ["fde", "quantum", "aipm", "genai", None]
    assert "cluster 'Robotics' isn't in programs.yaml" in caplog.text
    # an inactive cluster's blogs have no cluster in an active-only run, and no warning
    caplog.clear()
    active = blogs_from_rows(rows[:2], [c for c in clusters if c.key == "fde"])
    assert [b.cluster for b in active] == ["fde", None] and "isn't in" not in caplog.text
    assert active[1].cluster_label == "Quantum Computing"

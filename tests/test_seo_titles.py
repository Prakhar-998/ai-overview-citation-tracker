import csv

from tracker.config import blogs_from_rows, load_blogs
from tracker.config.seo_titles import page_title, update_blogs_csv


def test_page_title_prefers_title_then_og_title():
    assert page_title("<head><title>FDE Fees: 2026 Guide &amp; More</title></head>") == "FDE Fees: 2026 Guide & More"
    assert page_title('<meta property="og:title" content="OG Only">') == "OG Only"
    assert page_title("<p>no head</p>") == ""


def test_update_fills_seo_title_for_acme_blogs_only_and_keeps_columns(tmp_path):
    path = tmp_path / "blogs.csv"
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["title", "primary_keyword", "url", "cluster"])
        w.writerow(["FDE Fees", "fde fees", "https://www.acmehub.example/acme/blog/fde-fees/", "FDE"])
        w.writerow(["Courses", "courses", "https://www.acmehub.example/courses/", "FDE"])
    fetched = []
    counts = update_blogs_csv(path, fetch=lambda url: fetched.append(url) or "FDE Fees: 2026 Guide", delay=0)
    assert fetched == ["https://www.acmehub.example/acme/blog/fde-fees/"]  # only Acme blog pages
    assert counts == {"fetched": 1, "missing": 0, "kept": 0, "skipped": 1}
    rows = list(csv.DictReader(open(path)))
    assert list(rows[0]) == ["title", "primary_keyword", "url", "cluster", "seo_title"]
    assert rows[0]["seo_title"] == "FDE Fees: 2026 Guide" and rows[0]["cluster"] == "FDE" and rows[1]["seo_title"] == ""
    # already set: not fetched again unless refresh
    assert update_blogs_csv(path, fetch=lambda url: 1 / 0, delay=0)["kept"] == 1
    assert load_blogs(path, [])[0].seo_title == "FDE Fees: 2026 Guide"
    assert blogs_from_rows([{"title": "T", "url": "u", "seo_title": "S"}], [])[0].seo_title == "S"

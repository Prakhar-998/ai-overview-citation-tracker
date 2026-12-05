import pytest

from tracker.site import load_site


def _write(tmp_path, text):
    p = tmp_path / "site.yaml"
    p.write_text(text, encoding="utf-8")
    return p


def test_site_config_drives_domains_labels_and_title_pattern(tmp_path):
    site = load_site(_write(tmp_path, """
blog_prefix: Example.org/blog
blog_name: Example
brand_sites:
  - {label: ExampleOrg, domain: example.org}
  - {label: ExampleShop, domain: shop.example.net}
"""))
    assert site.blog_prefix == "example.org/blog/"
    assert site.blog_domain == "example.org"
    assert site.blog_label == "ExampleOrg"
    assert site.domains == ("example.org", "shop.example.net")
    assert site.labels["shop.example.net"] == "ExampleShop"
    import re
    assert re.fullmatch(site.label_pattern(), "exampleshop.com")


def test_blog_domain_must_be_a_brand_site(tmp_path):
    with pytest.raises(ValueError, match="blog's domain"):
        load_site(_write(tmp_path, "blog_prefix: a.example/blog/\nbrand_sites:\n  - {label: B, domain: b.example}\n"))


def test_brand_sites_required(tmp_path):
    with pytest.raises(ValueError, match="brand_sites is empty"):
        load_site(_write(tmp_path, "blog_prefix: a.example/blog/\nbrand_sites: []\n"))

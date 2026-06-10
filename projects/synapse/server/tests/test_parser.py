from synapse.graph.parser import parse_markdown


def test_title_precedence():
    assert parse_markdown("---\ntitle: FM\n---\n# H1\n").title == "FM"
    assert parse_markdown("# Heading\n\nbody").title == "Heading"
    assert parse_markdown("plain", fallback_title="fb").title == "fb"


def test_tags_and_links():
    text = (
        "---\ntags: [alpha, beta]\n---\n"
        "Body with #gamma and a [[Other Note]] and [md](path/to.md).\n"
        "```\n#notatag\n```\n"
    )
    p = parse_markdown(text)
    assert set(p.tags) == {"alpha", "beta", "gamma"}
    assert "notatag" not in p.tags
    assert "Other Note" in p.links
    assert "path/to.md" in p.links

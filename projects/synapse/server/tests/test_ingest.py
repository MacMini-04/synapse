from synapse.ingest.extract import extract
from synapse.ingest.ingestor import Ingestor
from synapse.ingest.pipeline import ingest_upload

from .conftest import FakeAnthropic


def test_extract_text(tmp_path):
    p = tmp_path / "n.md"
    p.write_text("# hello\nsome text", encoding="utf-8")
    e = extract(p)
    assert e.kind == "text"
    assert "hello" in e.blocks[0]["text"]


def test_extract_unknown_binary(tmp_path):
    p = tmp_path / "blob.bin"
    p.write_bytes(b"\x00\x01\x02\x03")
    e = extract(p)
    assert e.kind in ("unknown", "text")


def test_pipeline_creates_linked_notes(vault, indexer, repos, tmp_path):
    ingestor = Ingestor(FakeAnthropic(), "fake-model")
    summary = ingest_upload(
        data=b"raw source text about ideas",
        filename="source.txt",
        indexer=indexer,
        ingestor=ingestor,
        repos=repos,
        vault_root=vault,
        refs_dir=tmp_path / "refs",
    )
    # reference node + two concept notes created
    assert summary.reference_path.startswith("refs/")
    assert len(summary.created) == 2
    paths = {n.rel_path for n in repos.notes.list()}
    assert summary.reference_path in paths
    assert "concepts/imported-idea.md" in paths

    # link edges were wired (notes link to reference and to each other)
    link_edges = [e for e in repos.edges.all() if e.edge_type == "link"]
    assert link_edges, "expected link synapses from ingestion"

    # original file persisted under refs_dir
    stored = list((tmp_path / "refs").glob(f"{summary.reference_id}__*"))
    assert stored, "original reference file should be stored"


def test_pipeline_backlink_present(vault, indexer, repos, tmp_path):
    ingestor = Ingestor(FakeAnthropic(), "fake-model")
    summary = ingest_upload(
        data=b"text",
        filename="s.txt",
        indexer=indexer,
        ingestor=ingestor,
        repos=repos,
        vault_root=vault,
        refs_dir=tmp_path / "refs",
    )
    ref_wikilink = summary.reference_path[:-3]
    note = repos.notes.get_by_path("concepts/imported-idea.md")
    assert f"[[{ref_wikilink}]]" in note.content


def test_store_reference_writes_original_and_reference_note(indexer, vault, tmp_path):
    from synapse.ingest.pipeline import store_reference

    refs_dir = tmp_path / "refs-unit"
    stored = store_reference(
        data=b"hello bytes", filename="My Doc.txt",
        indexer=indexer, vault_root=vault, refs_dir=refs_dir,
    )
    assert stored.stored_path.read_bytes() == b"hello bytes"
    assert stored.stored_name == f"{stored.ref_id}__My-Doc.txt"
    assert stored.reference_path == f"refs/{stored.ref_id}.md"
    assert stored.reference_wikilink == f"refs/{stored.ref_id}"
    text = (vault / stored.reference_path).read_text(encoding="utf-8")
    assert "kind: reference" in text
    assert f"/files/{stored.stored_name}" in text

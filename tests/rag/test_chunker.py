from __future__ import annotations

import pytest

from gws_ssm.rag.chunker import Chunk, chunk_ocr_result


def _page(n: int, *paras: tuple[str, float]) -> dict:
    return {
        "page_number": n,
        "paragraphs": [{"text": t, "confidence": c} for t, c in paras],
    }


def test_empty_inputs_produce_no_chunks():
    assert chunk_ocr_result("d", {}) == []
    assert chunk_ocr_result("d", {"pages": []}) == []
    assert chunk_ocr_result("d", {"pages": [_page(1)]}) == []


def test_blank_paragraphs_are_skipped():
    ocr = {"pages": [_page(1, ("", 1.0), ("   \n", 1.0), ("hello", 1.0))]}
    chunks = chunk_ocr_result("d", ocr)
    assert [c.text for c in chunks] == ["hello"]


def test_small_page_is_a_single_chunk_with_metadata():
    ocr = {"pages": [_page(3, ("alpha", 0.9), ("beta", 0.7))]}
    (chunk,) = chunk_ocr_result("doc.pdf", ocr)
    assert isinstance(chunk, Chunk)
    assert chunk.doc_id == "doc.pdf"
    assert chunk.page_number == 3
    assert chunk.text == "alpha\nbeta"
    assert chunk.min_confidence == pytest.approx(0.7)


def test_chunks_never_cross_page_boundaries():
    ocr = {"pages": [_page(1, ("page one text", 1.0)), _page(2, ("page two text", 1.0))]}
    chunks = chunk_ocr_result("d", ocr)
    assert [(c.page_number, c.text) for c in chunks] == [
        (1, "page one text"),
        (2, "page two text"),
    ]


def test_chunk_size_is_respected():
    paras = [(f"para{i} " + "x" * 90, 1.0) for i in range(30)]
    chunks = chunk_ocr_result("d", {"pages": [_page(1, *paras)]}, max_chars=500, overlap_chars=50)
    assert len(chunks) > 1
    # The buffer may hold carried-over overlap plus one paragraph, never more than max_chars.
    assert all(len(c.text) <= 500 for c in chunks)


def test_overlap_is_carried_into_next_chunk():
    paras = [("A" * 90, 1.0), ("B" * 90, 1.0), ("C" * 90, 1.0)]
    chunks = chunk_ocr_result("d", {"pages": [_page(1, *paras)]}, max_chars=200, overlap_chars=40)
    assert len(chunks) >= 2
    tail = chunks[0].text[-40:]
    assert chunks[1].text.startswith(tail)


def test_zero_overlap_means_disjoint_chunks():
    paras = [("A" * 90, 1.0), ("B" * 90, 1.0), ("C" * 90, 1.0)]
    chunks = chunk_ocr_result("d", {"pages": [_page(1, *paras)]}, max_chars=200, overlap_chars=0)
    assert [c.text for c in chunks] == ["A" * 90 + "\n" + "B" * 90, "C" * 90]


def test_oversized_paragraph_is_split_without_losing_text():
    tokens = [f"<{i:04d}>" for i in range(600)]  # 6 chars each, 3600 total
    big = "".join(tokens)
    chunks = chunk_ocr_result(
        "d", {"pages": [_page(1, (big, 0.95))]}, max_chars=1000, overlap_chars=100
    )
    assert len(chunks) >= 4
    assert all(len(c.text) <= 1000 for c in chunks)
    joined = "\n".join(c.text for c in chunks)
    missing = [t for t in tokens if t not in joined]
    assert not missing, f"lost text for tokens: {missing[:5]}"


def test_no_overlap_only_chunk_is_emitted():
    # After a full chunk the buffer holds only carried-over overlap; a following oversized
    # paragraph must not flush that overlap as a chunk of its own.
    ocr = {"pages": [_page(1, ("A" * 700, 0.9), ("B" * 700, 0.9), ("C" * 3000, 0.9))]}
    chunks = chunk_ocr_result("d", ocr, max_chars=1500, overlap_chars=200)
    assert all(len(c.text) > 200 for c in chunks)


def test_min_confidence_is_per_chunk_and_not_sticky():
    ocr = {"pages": [_page(1, ("A" * 700, 0.9), ("B" * 700, 0.5), ("C" * 3000, 0.95))]}
    chunks = chunk_ocr_result("d", ocr, max_chars=1500, overlap_chars=200)
    assert chunks[0].min_confidence == pytest.approx(0.5)  # contains the 0.5 paragraph
    assert all(c.min_confidence == pytest.approx(0.95) for c in chunks[1:])


def test_missing_confidence_defaults_to_one():
    ocr = {"pages": [{"page_number": 1, "paragraphs": [{"text": "hi"}]}]}
    (chunk,) = chunk_ocr_result("d", ocr)
    assert chunk.min_confidence == 1.0


def test_chunk_ids_are_unique_and_deterministic():
    paras = [(f"p{i} " + "x" * 90, 1.0) for i in range(30)]
    ocr = {"pages": [_page(1, *paras), _page(2, *paras)]}
    first = chunk_ocr_result("d", ocr, max_chars=400, overlap_chars=40)
    second = chunk_ocr_result("d", ocr, max_chars=400, overlap_chars=40)
    ids = [c.chunk_id for c in first]
    assert len(ids) == len(set(ids))
    assert ids == [c.chunk_id for c in second]


def test_chunk_ids_differ_between_documents():
    ocr = {"pages": [_page(1, ("same text", 1.0))]}
    (a,) = chunk_ocr_result("doc-a", ocr)
    (b,) = chunk_ocr_result("doc-b", ocr)
    assert a.chunk_id != b.chunk_id

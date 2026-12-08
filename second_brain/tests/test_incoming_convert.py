from __future__ import annotations

from pathlib import Path
from unittest.mock import patch


def test_extract_docx_text_paragraphs_and_tables(tmp_path: Path) -> None:
    from docx import Document

    from second_brain.pipelines.incoming_convert import extract_docx_text

    path = tmp_path / "sample.docx"
    doc = Document()
    doc.add_paragraph("Hello world")
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "A"
    table.rows[0].cells[1].text = "B"
    doc.save(str(path))

    text = extract_docx_text(path)
    assert "Hello world" in text
    assert "A | B" in text


def test_convert_incoming_docx_roundtrip(tmp_path: Path) -> None:
    from docx import Document

    from second_brain.pipelines.incoming_convert import convert_incoming, incoming_dir, incoming_processed_dir

    vault = Path(tmp_path)
    src_dir = incoming_dir(vault)
    src_dir.mkdir(parents=True)
    (vault / "Raw").mkdir(parents=True, exist_ok=True)

    src = src_dir / "Meeting Notes.docx"
    doc = Document()
    doc.add_paragraph("Decision: ship incoming-convert")
    doc.save(str(src))

    stats = convert_incoming(vault)
    assert stats["converted"] == 1
    assert stats["ok"] is True
    assert len(stats["outputs"]) == 1
    out = vault / stats["outputs"][0]
    assert out.exists()
    body = out.read_text(encoding="utf-8")
    assert "Decision: ship incoming-convert" in body
    assert "converted_by: incoming-convert" in body
    assert not src.exists()
    processed = list(incoming_processed_dir(vault).glob("*.docx"))
    assert len(processed) == 1


def test_convert_incoming_pdf_mocked(tmp_path: Path) -> None:
    from second_brain.pipelines.incoming_convert import convert_incoming

    vault = Path(tmp_path)
    incoming = vault / "Raw" / "incoming"
    incoming.mkdir(parents=True)
    pdf = incoming / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 mock")

    with patch(
        "second_brain.pipelines.incoming_convert.extract_pdf_text",
        return_value="## Page 1\n\nOCR text",
    ):
        stats = convert_incoming(vault)

    assert stats["converted"] == 1
    out = vault / stats["outputs"][0]
    assert "OCR text" in out.read_text(encoding="utf-8")
    assert not pdf.exists()


def test_maybe_convert_incoming_respects_flag(tmp_path: Path, monkeypatch) -> None:
    from second_brain.pipelines import incoming_convert as ic

    monkeypatch.delenv("SECOND_BRAIN_INCOMING_CONVERT", raising=False)
    assert ic.maybe_convert_incoming(Path(tmp_path)) is None

    monkeypatch.setenv("SECOND_BRAIN_INCOMING_CONVERT", "1")
    with patch.object(ic, "convert_incoming", return_value={"ok": True, "converted": 0}) as mocked:
        out = ic.maybe_convert_incoming(Path(tmp_path))
    assert out == {"ok": True, "converted": 0}
    mocked.assert_called_once()

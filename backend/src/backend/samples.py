"""Sample evidence a space can add in one step, without Document Extraction (demo aid, not real research).

Each sample is a text file in `samples/`. Adding one stores it as a DOCX source with its parsed.json written
directly, one non-blank line per `para N` locator, exactly as a DOCX comes out of extraction
(agent/src/agent/tools/document_parse.py). The file is `ready` at once, so a run can be tried before extraction is enabled.
"""

import io
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from docx import Document

from agent.behavior_gap.schemas import FileLabel
from agent.common import FileType
from agent.five_whys.schemas import EvidenceType
from agent.tools.document_parse import ExtractionProvenance, ParsedDocument, ParsedPage
from backend.ingest import CONTENT_TYPES, FileRecord, FileStatus
from backend.store import Store

SAMPLES_DIR = Path(__file__).resolve().parents[3] / "samples"
NOTE = "Sample text added by the PSD Engine, not extracted and not real research"


@dataclass(frozen=True)
class Sample:
    sample_id: str
    title: str
    description: str
    text_file: str
    filename: str
    label: FileLabel | None = None  # SoG
    evidence_type: EvidenceType | None = None  # PMR
    study_id: str | None = None

    @property
    def kind(self) -> str:
        return "pmr" if self.evidence_type else "sog"

    def lines(self) -> list[str]:
        text = (SAMPLES_DIR / self.text_file).read_text(encoding="utf-8")
        return [line for line in text.split("\n") if line.strip()]

    def describe(self) -> dict:
        return {"sample_id": self.sample_id, "title": self.title, "description": self.description, "kind": self.kind,
                "filename": self.filename, "label": self.label, "evidence_type": self.evidence_type,
                "study_id": self.study_id}


SAMPLES = {
    s.sample_id: s
    for s in (
        Sample("sog_opportunities", "Sources of Growth summary", "Two clusters with size, today's behavior and the "
               "opportunity, for Behavior gaps.", "sog_opportunities.txt", "sample_sog_opportunities.docx",
               label=FileLabel.SOG_TABLE),
        Sample("market_map", "Market map", "Patients, first-line shares, patient flow and access by setting, for "
               "Behavior gaps.", "market_map.txt", "sample_market_map.docx", label=FileLabel.MARKET_MAP),
        Sample("hcp_interviews", "HCP interviews", "Community cardiologists on first-line therapy at diagnosis, "
               "as research for Behavior gaps.", "hcp_interviews.txt", "sample_hcp_interviews.docx",
               label=FileLabel.RESEARCH),
        Sample("pmr_interviews", "PMR interview transcript", "Timestamped respondent quotes, study S2, for 5 Whys.",
               "pmr_interviews.txt", "sample_pmr_interviews.docx", evidence_type=EvidenceType.TRANSCRIPT,
               study_id="S2"),
    )
}


@dataclass(frozen=True)
class TextSample:
    """Sample text for a written step, which its owner can put in the editor; it is saved and released only
    by them."""

    sample_id: str
    step: str
    title: str
    description: str
    text_file: str

    def describe(self) -> dict:
        text = (SAMPLES_DIR / self.text_file).read_text(encoding="utf-8").strip()
        return {"sample_id": self.sample_id, "step": self.step, "title": self.title,
                "description": self.description, "text": text}


TEXT_SAMPLES = (
    TextSample("sog_full", "sog", "Sources and waves of growth", "Two sized clusters and three waves, as the "
               "Behavior Gap agent expects.", "sog_text_full.txt"),
    TextSample("sog_no_sizing", "sog", "Sources and waves, no sizing", "The same clusters without patient counts "
               "or timing, to see what Red Team flags.", "sog_text_no_sizing.txt"),
)


def add_sample(store: Store, folder_key: str, file_id: str, sample: Sample, uploaded_by: str) -> FileRecord:
    """Store the sample as a DOCX with its parsed.json and a `ready` meta.json. Blocking; call from a thread."""
    lines = sample.lines()
    document = Document()
    for line in lines:
        document.add_paragraph(line)
    buffer = io.BytesIO()
    document.save(buffer)
    data = buffer.getvalue()

    source_key = f"{folder_key}/source/{sample.filename}"
    store.put_bytes(source_key, data, CONTENT_TYPES[FileType.DOCX])
    source_uri = store.uri(source_key)
    parsed = ParsedDocument(
        file_id=file_id, s3_uri=source_uri, file_type=FileType.DOCX, status="ready",
        pages=[ParsedPage(locator=f"para {n}", text=line) for n, line in enumerate(lines, start=1)],
        tables=[], warnings=[],
        extraction=ExtractionProvenance(component="psd-engine-samples", record_id="samples",
                                        record_version="1", result_s3_uris=[], engines=["sample"]),
    )
    store.put_json(f"{folder_key}/parsed.json", parsed)
    now = datetime.now(UTC)
    meta = ({"evidence_type": sample.evidence_type, "study_id": sample.study_id} if sample.evidence_type
            else {"label": sample.label})
    record = FileRecord(file_id=file_id, filename=sample.filename, file_type=FileType.DOCX, size_bytes=len(data),
                        s3_uri=source_uri, uploaded_at=now, uploaded_by=uploaded_by, status=FileStatus.READY,
                        page_count=len(lines), warnings=[NOTE], extracted_at=now, **meta)
    store.put_json(f"{folder_key}/meta.json", record)
    return record

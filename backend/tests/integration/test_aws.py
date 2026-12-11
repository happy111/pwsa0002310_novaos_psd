"""Opt-in tests against the real account: `cd backend && uv run pytest -m aws`.

They write under s3://novos-agents/psd-engine/test/ and call the shared Document Extraction gateway.
"""

import asyncio
import uuid

import boto3
import pytest

from agent.scripts.make_test_docs import DOCS_DIR, PDF_PAGES
from agent.tools.citation_verify import normalize, verify_quote
from agent.tools.doc_extraction import REQUIRED_TOOLS, DocumentExtraction
from agent.tools.document_parse import ParsedDocument
from agent.tools.registry import resolve_mcp_component
from backend.config import Settings
from backend.ingest import FileStatus, Ingest
from backend.store import AlreadyExists, Store

pytestmark = pytest.mark.aws

SETTINGS = Settings()


@pytest.fixture(scope="module")
def s3():
    return boto3.client("s3", region_name=SETTINGS.region)


@pytest.fixture(scope="module")
def store(s3):
    return Store(s3, SETTINGS.bucket, SETTINGS.prefix)


@pytest.fixture(scope="module")
def component():
    control = boto3.client("bedrock-agentcore-control", region_name=SETTINGS.region)
    return resolve_mcp_component(control, SETTINGS.registry_name, SETTINGS.extraction_record, REQUIRED_TOOLS)


def test_registry_component_is_approved(component):
    assert component.status == "APPROVED"
    assert set(REQUIRED_TOOLS) <= set(component.tool_names)


def test_pdf_round_trip_with_page_locators(store, s3, component):
    extraction = DocumentExtraction.for_gateway(SETTINGS.extraction_gateway_id, SETTINGS.region, s3_client=s3)
    asyncio.run(extraction.check_tools())
    ingest = Ingest(store, extraction, component)
    folder = store.key("test", "integration", uuid.uuid4().hex)

    with open(DOCS_DIR / "transcript.pdf", "rb") as f:
        record = ingest.save_upload(folder, "it-pdf", "transcript.pdf", f, 0, "integration-test")
    record = asyncio.run(ingest.extract(folder, record))

    assert record.status is FileStatus.READY, record.error
    doc = ParsedDocument.model_validate(store.get_json(f"{folder}/parsed.json"))
    assert [p.locator for p in doc.pages] == ["page 1", "page 2", "page 3"]
    assert [normalize(p.text) for p in doc.pages] == [normalize(t) for t in PDF_PAGES]
    assert verify_quote("nobody wants to be the odd one out", doc.page_texts(), "page 3").verified


def _latest(store, s3, slot):
    from agent.tools.document_parse import load_parsed

    versions = sorted(store.list_dirs(store.key("reference", slot)), reverse=True)
    assert versions, f"nothing uploaded to the {slot} slot of the Reference Library"
    return versions[0], load_parsed(store.uri(store.key("reference", slot, versions[0], "parsed.json")), s3)


@pytest.mark.parametrize("agent_module, first, after", [
    ("agent.behavior_gap.agent", "Behavior Gap Agent:", "5 Whys Agent:"),
    ("agent.five_whys.agent", "5 Whys Agent:", "Human Insights Agent:"),
])
def test_prompt_matches_the_latest_instructions(store, s3, agent_module, first, after):
    """Part 1 of each system.md must be its agent's section of the newest uploaded instructions file. A new
    upload by the SME fails this until the prompt is re-derived and signed off again (spec §2)."""
    import importlib

    from agent.tools.reference_library import INSTRUCTIONS_SLOT

    version, doc = _latest(store, s3, INSTRUCTIONS_SLOT)
    start = next(i for i, p in enumerate(doc.pages) if p.text.startswith(first))
    end = next(i for i, p in enumerate(doc.pages) if p.text.startswith(after))
    section = "\n".join(p.text for p in doc.pages[start:end]) + "\n"

    prompt = importlib.import_module(agent_module).PROMPT_PATH.read_text(encoding="utf-8")
    part_1 = prompt.split("(verbatim)\n\n", 1)[1].split("\n---\n\n# Part 2", 1)[0]
    assert version in prompt, f"system.md was derived from an older version than {version}"
    assert part_1 == section


def test_reference_taxonomy_matches_the_closed_set(store, s3):
    """The SME's taxonomy spreadsheet lists exactly the 16 approved biases, in the spec's order (§6.5)."""
    from agent.tools.bias_taxonomy import APPROVED_BIASES, ZERO_WIDTH

    _, doc = _latest(store, s3, "biases_heuristics")
    names = [row[0].translate(ZERO_WIDTH).strip() for row in doc.tables[0].rows[1:]]
    assert names == list(APPROVED_BIASES)


def test_write_once_holds_on_real_s3(store):
    key = store.key("test", "integration", uuid.uuid4().hex, "decision.json")
    store.put_json(key, {"decision": "approve"}, create_only=True)
    with pytest.raises(AlreadyExists):
        store.put_json(key, {"decision": "request_changes"}, create_only=True)
    assert store.get_json(key) == {"decision": "approve"}

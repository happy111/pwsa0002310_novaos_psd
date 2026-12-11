"""The draft as a reviewer sees it: the output and its sources, never the conversation that produced it
(strategy flow spec §6 and §10 rule 6).

A revision record holds the agent's input, which carries the owner's messages (`user_request`,
`iteration_instruction`). Those are the conversation, so `draft_view` leaves the input out and keeps
only what the draft is: the output, its sources numbered S1, S2 ..., the basis of every claim, the
run's trace ("How this was drafted") and its Red Team review.

Every claim gets a basis (strategy flow spec §10 rule 2, AC-18):
- `sourced`: it cites at least one file, and for a 5 Whys level the quote was verified in that file;
- `unverified`: a 5 Whys quote that was not found in the cited file (spec AC-6);
- `ai_inferred`: nothing in the evidence supports it (a gap with no source, or a level with no PMR quote).
"""

from typing import Any

from backend.agent_runs import RevisionRecord
from backend.flow.definitions import STEP_FOR_AGENT
from backend.flow.records import Review
from backend.ingest import FileRecord


def _sources(uris: list[str], files_by_uri: dict[str, FileRecord]) -> tuple[list[dict], dict[str, str]]:
    ids: dict[str, str] = {}
    sources = []
    for uri in uris:
        if uri in ids:
            continue
        ids[uri] = f"S{len(ids) + 1}"
        f = files_by_uri.get(uri)
        sources.append({"id": ids[uri], "s3_uri": uri, "file_id": f.file_id if f else None,
                        "filename": f.filename if f else uri.rsplit("/", 1)[-1],
                        "evidence_type": f.evidence_type if f else None, "label": f.label if f else None})
    return sources, ids


def gap_claims(output: dict, files_by_uri: dict[str, FileRecord]) -> tuple[list[dict], list[dict]]:
    uris = [ref["s3_uri"] for gap in output["gaps"] for ref in gap["source_refs"]]
    sources, ids = _sources(uris, files_by_uri)
    claims = []
    for n, gap in enumerate(output["gaps"], start=1):
        refs = [{"source": ids[r["s3_uri"]], "locator": r["locator"]} for r in gap["source_refs"]]
        claims.append({"id": f"G{n}", "gap_id": gap["gap_id"], "text": gap["gap_statement"],
                       "basis": "sourced" if refs else "ai_inferred", "refs": refs})
    return sources, claims


def tree_claims(output: dict, files_by_uri: dict[str, FileRecord]) -> tuple[list[dict], list[dict]]:
    uris = [lvl["observation"]["s3_uri"] for b in output["branches"] for lvl in b["levels"] if lvl["observation"]]
    sources, ids = _sources(uris, files_by_uri)
    claims = []
    for branch in output["branches"]:
        for level in branch["levels"]:
            obs = level["observation"]
            if obs is None:
                basis, refs = "ai_inferred", []
            else:
                basis = "sourced" if level["citation_verified"] else "unverified"
                refs = [{"source": ids[obs["s3_uri"]], "locator": obs["locator"]}]
            claims.append({"id": f"{branch['branch_id']}.L{level['level']}", "text": level["statement"],
                           "basis": basis, "refs": refs, "confidence": level["confidence"],
                           "evidence_origin": level["evidence_origin"]})
    return sources, claims


def trace(record: RevisionRecord) -> dict[str, Any]:
    """'How this was drafted': what the run used and cost, without the conversation."""
    m = record.metadata
    return {
        "agent": m.agent, "agent_version": m.agent_version, "model_id": m.model_id, "model_calls": m.model_calls,
        "latency_ms": m.latency_ms, "tokens_in": m.input_tokens + m.cache_read_tokens + m.cache_write_tokens,
        "tokens_out": m.output_tokens, "knowledge": [{"title": k.title, "version": k.version} for k in m.knowledge],
        "postchecks": [c.model_dump() for c in m.postchecks],
    }


def draft_view(record: RevisionRecord, files: list[FileRecord], review: Review | None, released: bool) -> dict[str, Any]:
    files_by_uri = {f.s3_uri: f for f in files}
    output = record.output
    sources, claims = (gap_claims if record.revision.agent == "behavior_gap" else tree_claims)(output, files_by_uri)
    evidence = (record.input["input"].get("files") or record.input["input"].get("pmr_files") or [])
    return {
        "revision_id": str(record.revision.revision_id),
        "step": STEP_FOR_AGENT[record.revision.agent],
        "agent": record.revision.agent,
        "created_at": record.revision.created_at,
        # "Draft, not reviewed" until released (strategy flow spec §7.3).
        "released": released,
        "output": output,
        "sources": sources,
        "claims": claims,
        # Which ticked files the agent was given, by name only: the files, not the conversation.
        "evidence": [{"filename": files_by_uri[e["s3_uri"]].filename if e["s3_uri"] in files_by_uri
                      else e["s3_uri"].rsplit("/", 1)[-1], "file_id": files_by_uri[e["s3_uri"]].file_id
                      if e["s3_uri"] in files_by_uri else None} for e in evidence],
        "trace": trace(record),
        "review": review.model_dump(mode="json") if review else None,
    }

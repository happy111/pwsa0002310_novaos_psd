"""Our Workflow API's shapes as their UI's shapes (docs/wf1-frontend-adapter.md §3 and §4). Pure functions: no
I/O, so each mapping is tested on its own."""

import copy
import re
from typing import Any

AGENT_STEPS = {"behavior_gap": "gaps", "five_whys": "whys"}
STEP_AGENTS = {v: k for k, v in AGENT_STEPS.items()}
CONFIDENCE = {"H": "High", "M": "Medium", "L": "Low"}
# Our pilot treats these as satisfied (spec D16); their UI shows them as released by the seed.
SEEDED = ("lsa", "amb")
SEED_RELEASE = {"released": True, "role": "seed", "rationale": "Endorsed before the POC", "at": ""}
DECISION_WORDS = {"request_changes": "reject"}
BRANCH_RANGE = {"min": 3, "max": 5}


def uri_index(files: list[dict], draft: dict | None = None) -> dict[str, str]:
    """s3 uri to file id, from the space's files and a draft's own source list."""
    index = {f["s3_uri"]: f["file_id"] for f in files if f.get("s3_uri")}
    for s in (draft or {}).get("sources", []):
        if s.get("s3_uri") and s.get("file_id"):
            index[s["s3_uri"]] = s["file_id"]
    return index


def file_of(uri: str | None, index: dict[str, str]) -> str | None:
    if not uri:
        return None
    if uri in index:
        return index[uri]
    # Citations may point at a file's extracted text, under the file's folder.
    return next((fid for u, fid in index.items() if uri.startswith(u.rsplit("/", 1)[0] + "/")), None)


# --- sources -------------------------------------------------------------------------------------


def is_pmr(f: dict) -> bool:
    return bool(f.get("evidence_type"))


EVIDENCE_WORDS = {"transcript": "Transcript", "main_findings": "Main findings", "analyst_recommendation": "Analyst recommendation"}
LABEL_WORDS = {"market_map": "Market map", "sog_table": "SoG table", "opportunity_slides": "Opportunity slides",
               "research": "Research"}
# PMR_<type>_<study>_<rest>: the uploader names the tags, since their UI cannot ask for them.
PMR_NAME = re.compile(r"^pmr[ _-]+(transcript|main[ _-]?findings|findings|analyst(?:[ _-]?recommendation)?)[ _-]+([^ _-]+)[ _-]",
                      re.IGNORECASE)
# SoG material's label, from whole words of the name, first match wins. A hint for the Behavior Gap agent only
# (it reads the label beside the file); no match stays "other".
LABEL_HINTS = (
    ("market_map", re.compile(r"\bmarket ?map\b")),
    ("opportunity_slides", re.compile(r"\b(slides?|deck)\b")),
    ("sog_table", re.compile(r"\bsog\b|\bsources? of growth\b")),
    ("research", re.compile(r"\b(interviews?|research|surveys?|qual|qualitative|ethnography)\b")),
)


def tags_from_name(name: str) -> dict[str, str]:
    """Our upload form for a file from their UI: PMR tags from a `PMR_<type>_<study>_` prefix, otherwise the SoG
    label the name suggests."""
    m = PMR_NAME.match(name)
    if m:
        kind = re.sub(r"[ _-]", "", m.group(1).lower())
        evidence = "transcript" if kind == "transcript" else "analyst_recommendation" if kind.startswith("analyst") else "main_findings"
        return {"evidence_type": evidence, "study_id": m.group(2)}
    words = " ".join(re.split(r"[^a-z0-9]+", re.sub(r"\.[a-z0-9]+$", "", name.lower())))
    return {"label": next((label for label, hint in LABEL_HINTS if hint.search(words)), "other")}


def tags_chosen(tags: object) -> dict[str, str] | None:
    """Tags the uploader chose in pilot.js's tag dialog (doc §4.6), in our upload form; our API checks them.
    None when nothing was chosen, so the file name decides."""
    if not isinstance(tags, dict):
        return None
    if tags.get("evidence_type"):
        return {"evidence_type": str(tags["evidence_type"]), "study_id": str(tags.get("study_id") or "").strip()}
    if tags.get("label"):
        return {"label": str(tags["label"])}
    return None


def study_from_name(name: str) -> str:
    """The study id for a PMR file tagged without one: its file name, so it is its own study and never joins
    another file's. Re-uploading the same file gives the same id."""
    stem = re.sub(r"\.[A-Za-z0-9]+$", "", name.rsplit("/", 1)[-1])
    return re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_-")[:40] or "study"


def tag_words(f: dict) -> str:
    """What 5 Whys makes of the file: their UI has no notion of PMR, so the title says it."""
    if not is_pmr(f):
        label = LABEL_WORDS.get(f.get("label") or "")
        return f"SoG material, {label}" if label else "SoG material"
    return f"PMR, {EVIDENCE_WORDS.get(f['evidence_type'], f['evidence_type'])}, study {f.get('study_id')}"


def sources(files: list[dict]) -> list[dict]:
    """Their `sources`, numbered in upload order, all in the space's scope. The title carries the PMR tags."""
    out = []
    for n, f in enumerate(sorted(files, key=lambda f: f.get("uploaded_at") or ""), start=1):
        kind = f.get("evidence_type") or f.get("label") or "other"
        role = (f.get("uploaded_by") or "").removesuffix(" (demo)") or None
        out.append({
            "id": f["file_id"], "n": n, "title": f"{f['filename']} ({tag_words(f)})", "filename": f["filename"],
            "kind": kind, "type": f.get("file_type"), "as_of_days": None, "evidence": [], "scope": "space",
            "uploader_role": role, "created_at": f.get("uploaded_at"), "added_on": f.get("uploaded_at"),
            "status": f.get("status"), "study_id": f.get("study_id"), "pmr": is_pmr(f),
            # Explicit: unset, their UI lets reset_role remove anything, and our backend removes nothing.
            "can_remove": False,
        })
    return out


def library(files: list[dict]) -> dict:
    """GET /api/library: the space's files as library entries. Nothing can be removed or screened here."""
    return {"files": [{"id": s["id"], "n": s["n"], "filename": s["filename"], "type": s["type"], "flags": [],
                       "used_by": None, "can_remove": False, "uploader_role": None, "chars": 0,
                       "status": s["status"]} for s in sources(files)],
            "max_mb": 50}


# --- runs ----------------------------------------------------------------------------------------


def bg_gap(n: int, gap: dict, index: dict[str, str], statement: str | None = None) -> dict:
    violations = gap.get("rule_violations_detected") or []
    checks = gap.get("readiness_checks") or {}
    ids = [file_of(r.get("s3_uri"), index) for r in gap.get("source_refs") or []]
    return {
        "n": n, "gap_id": gap["gap_id"], "statement": statement or gap["gap_statement"],
        "current_behavior": gap.get("current_behavior"), "desired_behavior": gap.get("desired_behavior"),
        "observable": checks.get("observable_current"),
        "challenge": {"issue": violations[0]["message"], "rewrite": None} if violations else None,
        "confidence": None, "source_ids": list(dict.fromkeys(i for i in ids if i)),
        "alternatives": list(gap.get("alternatives") or []), "changes": None, "edited": False, "origin": "agent",
        "hcp_segment": gap.get("hcp_segment"), "readiness_checks": checks, "rule_violations_detected": violations,
    }


def bg_output(output: dict, index: dict[str, str], chosen: dict[str, str] | None = None) -> dict:
    gaps = output.get("gaps") or []
    first = gaps[0] if gaps else {}
    chosen = chosen or {}
    return {
        "segment": first.get("hcp_segment"), "patient_situation": first.get("patient_situation"),
        "source_of_growth": first.get("sog_label"),
        "gaps": [bg_gap(n, g, index, chosen.get(g["gap_id"])) for n, g in enumerate(gaps, start=1)],
        "questions": list(output.get("clarifying_questions") or []), "guardrail_notes": [],
        "confidence_uniform": False, "narrative": output.get("narrative"),
    }


def why(level: dict, index: dict[str, str]) -> dict:
    obs = level.get("observation") or {}
    if level.get("evidence_origin") == "team_hypothesis":
        basis = "hypothesis"
    elif obs.get("quote"):
        basis = "cited" if level.get("citation_verified") else "unverified"
    else:
        basis = "inferred"
    return {
        "level": level.get("level"), "text": level.get("statement"), "basis": basis,
        "source_id": file_of(obs.get("s3_uri"), index), "quote": obs.get("quote"), "page": obs.get("locator"),
        "confidence": CONFIDENCE.get(level.get("confidence") or "", level.get("confidence")),
        "confidence_rationale": level.get("confidence_rationale"),
        "interpretation": level.get("interpretation"), "verified": bool(level.get("citation_verified")),
    }


def fw_output(output: dict, index: dict[str, str], gap: dict | None, evidence_ids: list[str]) -> dict:
    branches = []
    for b in output.get("branches") or []:
        levels = b.get("levels") or []
        whys = [why(lv, index) for lv in levels]
        bias = b.get("terminal_bias")
        branches.append({
            "id": b["branch_id"], "name": levels[0]["statement"] if levels else b["branch_id"], "whys": whys,
            "suggested_bias": None if bias in (None, "NON_MAPPING") else bias,
            "no_approved_bias": bias == "NON_MAPPING", "bias_fit_rationale": b.get("bias_fit_rationale"),
            "confidence": None, "evidence": None,
            "source_ids": list(dict.fromkeys(w["source_id"] for w in whys if w["source_id"])),
            "data_quality_notes": list(b.get("data_quality_notes") or []),
        })
    notes = [n for b in branches for n in b["data_quality_notes"]]
    notes += [str(f) for f in output.get("limited_evidence_flags") or []]
    notes += [f"Not in the approved taxonomy: {t.get('term')} ({t.get('location')})" for t in output.get("taxonomy_flags") or []]
    have = len(branches)
    return {
        "gap": gap["statement"] if gap else None, "gap_n": gap["n"] if gap else None, "gap_id": gap["gap_id"] if gap else None,
        "why_question": output.get("why_question"), "source_ids": evidence_ids, "branches": branches,
        "branch_count": BRANCH_RANGE | {"have": have}, "branches_short": have < BRANCH_RANGE["min"],
        "guardrail_notes": notes, "narrative": output.get("narrative"),
    }


def trace(draft: dict) -> dict:
    t = draft.get("trace") or {}
    steps = [{"key": f"check_{i}", "label": str(c.get("name") or c.get("check") or c) if isinstance(c, dict) else str(c),
              "detail": c.get("detail") if isinstance(c, dict) else None, "ms": None,
              "state": ("done" if c.get("passed", True) else "warn") if isinstance(c, dict) else "done"}
             for i, c in enumerate(t.get("postchecks") or [])]
    return {"steps": steps, "total_ms": t.get("latency_ms")}


def run_view(draft: dict, output: dict, gate: dict | None, inputs: dict | None = None) -> dict:
    t = draft.get("trace") or {}
    return {
        "id": draft["revision_id"], "session_id": None, "agent": draft.get("agent"),
        "prompt_version": t.get("agent_version"), "provider": "bedrock", "model": t.get("model_id"),
        "latency_ms": t.get("latency_ms"), "created_at": draft.get("created_at"), "request_id": None,
        "input": inputs or {}, "output": output, "trace": trace(draft), "reasoning": [], "gate": gate,
        "validations": [], "feedback": None, "can_rate": False, "released": draft.get("released", False),
        "review": draft.get("review"),
    }


def decision_of(decisions: list[dict], step: str, revision_id: str | None) -> dict | None:
    return next((d for d in decisions if d["step"] == step and d.get("revision_id") == revision_id), None)


def bg_gate(draft_id: str, gaps_step: dict, decisions: list[dict]) -> dict:
    release = gaps_step.get("release") or {}
    content = release.get("content") or {}
    decided = decision_of(decisions, "gaps", draft_id)
    # At its gate first: a re-check (stale --> at_gate) sends an approved draft back to it.
    if gaps_step["status"] == "at_gate" and gaps_step.get("latest_draft_id") == draft_id:
        status, decided = "pending", None
    elif content.get("revision_id") == draft_id:
        status = "approved"
    elif decided and decided["decision"] == "request_changes":
        status = "rejected"
    else:
        status, decided = "superseded", None
    gate_id = gaps_step.get("gate_id") if status == "pending" else (decided or {}).get("gate_id") or draft_id
    return {
        "id": gate_id, "run_id": draft_id, "session_id": None, "kind": "sme_review", "status": status,
        "decided_at": decided["at"] if decided else None, "options": ["approve", "reject"],
        "decision": {"action": DECISION_WORDS.get(decided["decision"], decided["decision"]),
                     "approver_role": decided["role"], "rationale": decided["rationale"], "apply_rewrites": None,
                     "edits": [], "readiness_checks": None, "red_team": None} if decided else None,
    }


def fw_gate(draft_id: str, whys_step: dict, branch_step: dict, branches: list[str]) -> dict:
    """Their branch gate. It opens once the Insights lead releases the 5 Whys draft (§5, item 2; R-FL-5). Until
    then it waits, with no id: their d2 reads the gate of any run with branches, and pilot.js keeps it closed."""
    if ((whys_step.get("release") or {}).get("content") or {}).get("revision_id") != draft_id:
        return {"id": None, "run_id": draft_id, "session_id": None, "kind": "branch_selection", "status": "waiting",
                "decided_at": None, "options": branches, "decision": None}
    release = branch_step.get("release") or {}
    content = release.get("content") or {}
    if content.get("whys_revision_id") == draft_id and branch_step["status"] != "at_gate":  # re-checked: open again
        bias = content.get("bias")
        return {"id": release.get("release_id"), "run_id": draft_id, "session_id": None, "kind": "branch_selection",
                "status": "selected", "decided_at": release.get("at"), "options": branches,
                "decision": {"action": "select", "approver_role": (release.get("by") or {}).get("role"),
                             "selection": content.get("branch_id"), "biases": [bias] if bias else [], "bias": bias,
                             "rationale": content.get("rationale"), "red_team": None}}
    status = "pending" if branch_step["status"] in ("at_gate", "ready", "in_progress") else "waiting"
    return {"id": branch_step.get("gate_id"), "run_id": draft_id, "session_id": None, "kind": "branch_selection",
            "status": status, "decided_at": None, "options": branches, "decision": None}


def released_gaps(gaps_step: dict, gaps_draft: dict | None, index: dict[str, str]) -> list[dict]:
    """The released gaps in their shape, with the wording the gate chose."""
    content = (gaps_step.get("release") or {}).get("content") or {}
    if not content.get("revision_id"):
        return []
    chosen = {g["gap_id"]: g["statement"] for g in content.get("gaps") or []}
    if gaps_draft and gaps_draft["revision_id"] == content["revision_id"]:
        drafted = [g for g in gaps_draft["output"].get("gaps") or [] if g["gap_id"] in chosen]
        return [bg_gap(n, g, index, chosen[g["gap_id"]]) for n, g in enumerate(drafted, start=1)]
    return [{"n": n, "gap_id": gid, "statement": text, "source_ids": [], "alternatives": [], "challenge": None}
            for n, (gid, text) in enumerate(chosen.items(), start=1)]


# --- state ---------------------------------------------------------------------------------------


def taxonomy(template: dict, biases: list[str]) -> dict:
    theirs = {i["name"]: i for i in (template.get("taxonomy") or {}).get("items", [])}
    items = [theirs.get(b) or {"id": f"B{n:02d}", "name": b, "definition": "", "usage_note": ""}
             for n, b in enumerate(biases, start=1)]
    return (template.get("taxonomy") or {}) | {"items": items}


def _labels(waits: list, labels: dict[str, str]) -> list[str]:
    return [labels.get(w["key"], w.get("name", w["key"])) if isinstance(w, dict) else labels.get(w, w) for w in waits]


def _release(step: dict) -> dict | None:
    r = step.get("release")
    if not r:
        return None
    return {"released": True, "role": (r.get("by") or {}).get("role"), "rationale": "", "at": r.get("at"),
            "by": (r.get("by") or {}).get("user_name")}


# --- red team ------------------------------------------------------------------------------------

# Our Red Team reviews each draft (spec §6A); their g1 lists handoff checks. A step's review sits on the handoff
# out of it, and its flags open the screen the step is fixed on (tasks.md B1, user's call 2026-11-25).
RT_SCOPE = {"gaps": "sog_di", "whys": "di_bt"}
RT_NAME = {"gaps": "Behavior gaps review", "whys": "5 Whys review"}
RT_GO = {"gaps": "c4", "whys": "d1"}
RT_CHECK_WORDS = {"unsupported_claim": "Unsupported claim", "stale_input": "Stale input", "open_gate": "Open gate",
                  "rule_risk": "Rule risk"}
# Only the model's critique is rule_risk; the other checks are code (agent/src/agent/red_team/checks.py). Some code checks
# are rule_risk too, and show as AI judgment: the review does not record which made a flag.
RT_ENGINE = ("unsupported_claim", "stale_input", "open_gate")


def rt_flag(f: dict, step: str) -> dict:
    """Every flag as their "To fix", never "Critical": the review is advisory and blocks nothing (RT-1). Our
    severity stays in the fix line, with the basis. No key, so their UI offers no set-aside (B2 deferred)."""
    return {"severity": "fix", "type": RT_CHECK_WORDS.get(f["check"], f["check"]),
            "message": f"{f['location']}: {f['message']}", "checkpoint": RT_SCOPE[step], "go": RT_GO[step],
            "fix": f"{f['severity'].capitalize()} · {f['suggested_fix']} Basis: {f['basis']}",
            "source": "engine" if f["check"] in RT_ENGINE else "model", "carried_from": ""}


def rt_run(step: str, draft: dict | None) -> dict | None:
    """Their red team run for a draft's finished review; None while it runs, failed, or there is no draft."""
    review = (draft or {}).get("review") or {}
    result = review.get("result")
    if review.get("status") != "done" or not result:
        return None
    scope = RT_SCOPE[step]
    flags = [rt_flag(f, step) for f in result.get("flags") or []]
    ready = result.get("readiness") or {}
    verdict = f"{ready.get('passed', 0)} of {ready.get('total', 0)} checks pass. {result.get('summary') or ''}".strip()
    return {"id": f"RT-{draft['revision_id']}", "session_id": None, "agent": "red_team", "prompt_version": None,
            "provider": "bedrock", "latency_ms": None, "created_at": review.get("finished_at") or review.get("started_at"),
            "request_id": None, "input": {"scope": scope},
            "output": {"scope": scope, "verdict": verdict, "flags": flags, "set_aside": [], "questions": [],
                       "checkpoints": [{"key": scope, "label": RT_NAME[step], "status": "flag" if flags else "ok"}]},
            "trace": None, "gate": None}


def history_row(r: dict) -> dict:
    """One row of the Runs panel, from our run list: who, when, how it ended, and its Red Team review."""
    review = r.get("review") or {}
    ready = review.get("readiness") or {}
    return {"run_id": r.get("revision_id"), "agent": r.get("agent"), "status": r["status"],
            "created_at": r.get("created_at"), "finished_at": r.get("finished_at"),
            "duration_seconds": r.get("duration_seconds"), "started_by": r.get("started_by"),
            "model": r.get("model_id"), "latest": r.get("latest", False), "released": r.get("released", False),
            "decision": r.get("decision"), "error": r.get("error"), "message": r.get("message"),
            "red_team": {"status": review.get("status"), "passed": ready.get("passed"), "total": ready.get("total"),
                         "flags": review.get("flags") or 0, "error": review.get("error")} if review else None}


def carried_on(step: str, revision_id: str, steps: dict[str, dict]) -> list[str]:
    """When the reviewed draft was passed on unchanged: released (approved) as is, or, for 5 Whys, a branch
    chosen from it."""
    out = []
    release = steps.get(step, {}).get("release") or {}
    if (release.get("content") or {}).get("revision_id") == revision_id:
        out.append(release.get("at"))
    if step == "whys":
        branch = steps.get("branch", {}).get("release") or {}
        if (branch.get("content") or {}).get("whys_revision_id") == revision_id:
            out.append(branch.get("at"))
    return [t for t in out if t]


def red_team(st: dict, drafts: dict[str, dict | None], steps: dict[str, dict] | None = None) -> None:
    """Our reviews into their red team checks, runs and thread edges. Readiness and the final check stay unrun:
    we have no whole-thread check.

    Their page calls a review outdated, and hides its flags, once anything in the component is newer than the
    review, approving the reviewed draft included. A review stays current until another draft replaces the
    one it read, so its time is moved up to the latest release that passed that same draft on."""
    names = {RT_SCOPE[s]: s for s in RT_SCOPE}
    for check in st.get("red_team_checks") or []:
        step = names.get(check["key"])
        if step:
            review = (drafts.get(step) or {}).get("review") or {}
            failed = " · the review failed; run the step again" if review.get("status") == "failed" else ""
            check["name"] = RT_NAME[step] + failed
    by_scope = st["runs"].setdefault("red_team_by_scope", {})
    for step, scope in RT_SCOPE.items():
        run = rt_run(step, drafts.get(step))
        by_scope[scope] = run
        if run and steps and run["created_at"]:
            run["created_at"] = max([run["created_at"], *carried_on(step, drafts[step]["revision_id"], steps)])
        if run:
            for edge in st["thread"].get("edges") or []:
                if edge.get("checkpoint") == scope:
                    edge["status"] = run["output"]["checkpoints"][0]["status"]


def state(template: dict, ours: dict, files: list[dict], decisions: list[dict], drafts: dict[str, dict | None],
          whys_inputs: dict | None = None) -> dict:
    """Their GET /api/state: their own empty state, filled in with ours."""
    st = copy.deepcopy(template)
    steps = {s["key"]: s for s in ours["steps"]}
    comps = {c["id"]: c for c in ours["components"]}
    thread = st["thread"]
    labels = {k: v["label"] for k, v in thread["steps"].items()}
    gaps_draft, whys_draft = drafts.get("gaps"), drafts.get("whys")
    index = uri_index(files)
    for d in drafts.values():
        index |= uri_index([], d)

    for key, theirs in thread["steps"].items():
        s = steps.get(key)
        if s is None:
            continue
        status = "released" if key in SEEDED else s["status"]
        theirs.update({
            "status": status, "waiting_on": [] if key in SEEDED else _labels(s.get("waiting_on") or [], labels),
            "stale_because": _labels(s.get("stale_because") or [], labels), "released_at": s.get("released_at"),
            "running": bool(s.get("running")), "requires": [r["key"] if isinstance(r, dict) else r for r in s.get("requires") or []],
        })
        if "gate" in theirs:
            theirs["gate"] = ({"id": s["gate_id"], "run_id": s.get("latest_draft_id"), "session_id": None,
                               "status": "pending"} if s["status"] == "at_gate" else None)
    for block in thread["blocks"]:
        if block["id"] in comps:
            block["status"] = "released" if block["id"] in SEEDED else comps[block["id"]]["status"]
        block["steps"] = [thread["steps"].get(x["key"], x) for x in block["steps"]]
        if block["id"] in SEEDED:
            block["release"] = dict(SEED_RELEASE)
        elif block["id"] in steps:
            s = steps[block["id"]]
            block["text"] = (s.get("text") or {}).get("text", "")
            block["release"] = _release(s)
    for key, human in st["workspace"]["human"].items():
        if key in SEEDED:
            human["released"] = True
        elif key in steps:
            human["text"] = (steps[key].get("text") or {}).get("text", "")
            human["released"] = steps[key]["status"] == "released"

    where = {t["step"]: t for t in template["thread"]["tasks"]}
    blocks = {b["id"]: b for b in thread["blocks"]}
    thread["tasks"] = []
    for t in ours.get("tasks") or []:
        if t["step"] in SEEDED:
            continue
        step = thread["steps"].get(t["step"], {})
        block = blocks.get(step.get("block") or t.get("component") or "", {})
        thread["tasks"].append({"step": t["step"], "block": block.get("id"), "screen": where.get(t["step"], {}).get("screen") or block.get("screen"),
                                "owner": t["role"], "agent": step.get("agent", ""), "kind": t["kind"], "title": t["title"]})

    ws = st["workspace"]
    gaps_step, whys_step, branch_step = steps["gaps"], steps["whys"], steps["branch"]
    runs = st["runs"]
    if gaps_draft:
        gate = bg_gate(gaps_draft["revision_id"], gaps_step, decisions)
        runs["behavior_gap"] = run_view(gaps_draft, bg_output(gaps_draft["output"], index), gate)
    approved = released_gaps(gaps_step, drafts.get("gaps_released") or gaps_draft, index)
    if approved:
        ws["gaps"] = {"status": "approved", "gaps": approved,
                      "run_id": gaps_step["release"]["content"]["revision_id"], "revision_pending": False}
    elif runs["behavior_gap"] and runs["behavior_gap"]["gate"]["status"] == "pending":
        ws["gaps"] = {"status": "pending", "gaps": runs["behavior_gap"]["output"]["gaps"],
                      "run_id": gaps_draft["revision_id"], "revision_pending": False}

    if whys_draft:
        branches = [b["branch_id"] for b in whys_draft["output"].get("branches") or []]
        gap = whys_gap(approved, whys_inputs)
        out = fw_output(whys_draft["output"], index, gap, (whys_inputs or {}).get("evidence_ids", []))
        runs["five_whys"] = run_view(whys_draft, out, fw_gate(whys_draft["revision_id"], whys_step, branch_step, branches),
                                     {"behavior_gap_run_id": ws["gaps"]["run_id"]})
    content = (branch_step.get("release") or {}).get("content") or {}
    if content.get("branch_id"):
        ws["branch"] = {"status": "selected", "branch": content["branch_id"], "bias": content.get("bias"),
                        "biases": [content["bias"]] if content.get("bias") else [],
                        "source_ids": (whys_inputs or {}).get("evidence_ids", []), "run_id": content.get("whys_revision_id")}
    red_team(st, {"gaps": gaps_draft, "whys": whys_draft}, steps)

    st["sources"] = ws["sources"] = sources(files)
    # Null files: their UI then lists `sources` (scope "space") as the library.
    st["library"] = {"count": len(files), "connected": 0, "files": None}
    st["taxonomy"] = taxonomy(template, ours.get("biases") or [])
    st["decisions"] = [decision(d) for d in decisions]
    st["automation"] = False
    # Their "Clear workspace" starts a new space (app.py reset); only the Strategy owner may create one.
    st["reset_role"] = "ipst"
    st["provider"] = "bedrock"
    st["pilot"] = {"space": ours["space"], "next": ours.get("next"), "me": ours.get("me")}
    return st


def whys_gap(approved: list[dict], inputs: dict | None) -> dict | None:
    gap_id = (inputs or {}).get("gap_id")
    return next((g for g in approved if g["gap_id"] == gap_id), None)


# Their decision log shows `gate` and `decision` as written (live.js decGate, decWord): our gate names with
# their " · " separator, and the decision in words. Their log colours "Approved" green and "Changes" amber.
LOG_WORDS = {"approve": "Approved", "request_changes": "Changes requested", "select": "Chosen"}


def decision(d: dict) -> dict:
    gate = str(d.get("gate") or d["step"]).replace(", ", " · ")
    return {"gate": gate, "block": d.get("component"), "step": d["step"],
            "decision": LOG_WORDS.get(d["decision"], d["decision"]), "role": d["role"],
            "rationale": d.get("rationale"), "decided_at": d["at"], "red_team": None, "by": d.get("user_name"),
            "details": d.get("details") or {}}


# --- conversations and progress ------------------------------------------------------------------


def progress(ours: dict) -> dict:
    job = ours.get("job") or {}
    status = job.get("status")
    failed = status in ("failed", "refused")
    done = bool(ours.get("done")) and not failed
    state_word = "failed" if failed else "done" if done else "running"
    secs = ours.get("elapsed_seconds")
    return {"state": state_word, "reasoning": [],
            "steps": [{"key": "phase", "label": ours.get("phase"), "detail": job.get("error") or job.get("message"),
                       "ms": secs * 1000 if secs is not None else None,
                       "state": "failed" if failed else "done" if done else "running"}]}


def reply(job: dict | None, run: dict | None) -> str:
    job = job or {}
    if job.get("status") == "refused":
        return job.get("message") or "The agent declined the request."
    if job.get("status") == "failed":
        return f"The run failed: {job.get('error') or 'no reason given'}. Try again, or check the agent is running."
    if run:
        return run["output"].get("narrative") or "Draft ready."
    return ""


def session(agent: str, role: str, ours: dict, runs: dict[str, dict], attachments: list[dict], local_id: str | None = None) -> dict:
    """Their session from ours: per turn, the person's message and the agent's answer once the job ends."""
    s = ours["session"]
    messages = []
    for t in ours["turns"]:
        messages.append({"id": f"{t['turn_id']}-u", "session_id": s["session_id"], "role": "user",
                         "text": t.get("message") or (t.get("params") or {}).get("why_question") or "",
                         "run_id": None, "created_at": t["at"], "attachment_ids": t.get("evidence_ids") or []})
        job = t.get("job") or {}
        if job.get("status") in ("succeeded", "failed", "refused"):
            run = runs.get(str(t["revision_id"])) if job.get("status") == "succeeded" else None
            messages.append({"id": f"{t['turn_id']}-a", "session_id": s["session_id"], "role": "assistant",
                             "text": reply(job, run), "run_id": run["id"] if run else None,
                             "created_at": job.get("finished_at") or t["at"], "attachment_ids": [], "run": run})
    first = next((m["text"] for m in messages if m["role"] == "user" and m["text"]), "")
    return {"id": local_id or s["session_id"], "backend_id": s["session_id"], "agent": agent,
            "title": (first[:60] + "…") if len(first) > 60 else first or "New conversation", "owner": role,
            "team": None, "shared": False, "created_at": s["created_at"],
            "updated_at": messages[-1]["created_at"] if messages else s["created_at"],
            "messages": messages, "attachments": attachments}


def local_session(local_id: str, agent: str, role: str, created_at: str, attachments: list[dict]) -> dict:
    return {"id": local_id, "backend_id": None, "agent": agent, "title": "New conversation", "owner": role,
            "team": None, "shared": False, "created_at": created_at, "updated_at": created_at, "messages": [],
            "attachments": attachments}

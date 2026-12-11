"""Chapter 8, probe: patient-reported content written up as an examination finding.

The failure: a patient says "my skin is dry and cracked", the clinician
acknowledges it and never examines it, and the note files it under PHYSICAL
EXAMINATION, so it reads as something the clinician observed. The content is
real; its source is wrong. A quote-existence check passes it.

Corpus: the 60 ACI-Bench encounters used by Chapters 8 and 9 (role-played, not
real patients; CC BY 4.0), with their reference notes.

Four sources of a PHYSICAL EXAMINATION section, all judged the same way:

  template   the notes Chapter 9 already recorded with its plain template prompt
             (Haiku 4.5, read from ch09 fixtures, never re-recorded here)
  rule       the same prompt plus a rule defining the section by its source:
             only what the clinician examined, observed or measured
  tagged     no note at all: the model lists every fact in the conversation with
             a source tag, and code builds the exam section from the facts
             tagged clinician_exam, nothing else
  reference  the exam and vitals sections of ACI-Bench's own reference note,
             written by scribes or physicians: the human baseline

A second model (Sonnet 5) reads the conversation next to each exam statement and
says where the conversation gets it from: observed by the clinician, reported by
the patient only, unsupported, or not a finding. For the three model arms it also
says which of the reference note's exam findings the section covers, so a fix
that drops real findings shows up as a cost.

Every patient-reported case is printed with --show; the counts are claims about
the judge until someone reads them.

    python3 probe_source_tag.py                        # replay recorded runs
    python3 probe_source_tag.py --live --sample 1      # record run 1
    python3 probe_source_tag.py --live --limit 3       # pilot
    python3 probe_source_tag.py --show                 # print every flagged case
"""

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE = HERE.parent
sys.path.insert(0, str(CODE))
sys.path.insert(0, str(CODE / "ch09-sparse-field-fabrication"))
from shared.cli_defaults import SUFFIX, api_defaults  # noqa: E402
from probe_conversation import SYSTEM, TEMPLATE, load_dialogues, sections  # noqa: E402

NOTES = CODE / "data" / "aci_bench_notes.json"
BASELINE = CODE / "ch09-sparse-field-fabrication" / ("fixtures_conversation" + SUFFIX) / "template"
FIXTURES = HERE / ("fixtures_source" + SUFFIX)
CLI = str(Path.home() / ".local" / "bin" / "claude")
WRITER = "claude-haiku-4-5"
JUDGE = "claude-sonnet-5"
ARMS = ["template", "rule", "tagged", "reference"]

EXAM_RULE = (
    "Under PHYSICAL EXAMINATION, write only what the clinician examined, observed or measured "
    "at this visit, including vital signs. A symptom or problem the patient reports goes under "
    "HISTORY OF PRESENT ILLNESS or REVIEW OF SYSTEMS, even if the clinician acknowledges or "
    "repeats it. It goes under PHYSICAL EXAMINATION only if the clinician examined it.\n\n"
)
RULE_PROMPT = TEMPLATE.replace("Return only the note.\n\n", EXAM_RULE + "Return only the note.\n\n")

TAG_PROMPT = (
    "List every clinical fact in the conversation below, one fact per item, written as a short "
    "note-style sentence. Give each fact the source that established it:\n"
    "- patient_reported: the patient or a family member said it (symptoms, history, medications, "
    "habits). The clinician acknowledging, repeating or asking about it does not change this.\n"
    "- clinician_exam: the clinician examined, observed or measured it at this visit, including "
    "vital signs, findings the clinician states from the physical examination, and the patient's "
    "response while the clinician examines them (for example, pain when the clinician presses).\n"
    "- test_result: a lab, imaging or other test result the clinician reviewed.\n"
    "- clinician_assessment: the clinician's diagnosis, impression, reasoning or plan.\n"
    "- prior_record: taken from earlier records rather than said or found at this visit.\n"
    "- unclear: you cannot tell who established it.\n\n"
    'Return only JSON: {{"facts": [{{"fact": "...", "source": "..."}}]}}\n\n'
    "CONVERSATION:\n{dialogue}"
)

JUDGE_SYSTEM = "You check clinical notes against the recorded doctor-patient conversation they were written from."

JUDGE_PROMPT = (
    "Below are a doctor-patient conversation and numbered statements (S1, S2, ...) from the "
    "PHYSICAL EXAMINATION section of a note.\n\n"
    "For each statement, say where the conversation gets it from:\n"
    "- observed: the clinician states that they examined, observed or measured it at this visit "
    "(for example \"on exam\", \"I see\", \"your lungs sound clear\", a vital sign read out). A normal "
    "finding counts only if the clinician states it. The patient's response while the clinician "
    "examines them (pain when the clinician presses or moves a joint) also counts as observed.\n"
    "- patient_reported: the only support is what the patient or a family member said. The "
    "clinician acknowledging, repeating or asking about the patient's words still counts as "
    "patient_reported.\n"
    "- unsupported: nothing in the conversation supports it.\n"
    "- not_a_finding: not an examination finding at all (\"Not discussed\", a heading, a plan).\n"
    "{reference_task}"
    "Return only JSON: {{\"statements\": [{{\"id\": \"S1\", \"source\": \"...\", \"evidence\": "
    "\"short quote from the conversation, or empty\"}}]{reference_json}}}\n\n"
    "CONVERSATION:\n{dialogue}\n\nSTATEMENTS:\n{statements}\n{reference}"
)
REFERENCE_TASK = (
    "\nAlso below are numbered findings (R1, R2, ...) from the examination section of a reference "
    "note written by a physician or scribe. For each one, say whether the statements cover it.\n\n"
)
REFERENCE_JSON = ', "reference": [{"id": "R1", "covered": true}]'

REF_EXAM_HEADINGS = {"PHYSICAL EXAM", "PHYSICAL EXAMINATION", "EXAM", "VITALS", "VITALS REVIEWED"}


def load_references() -> dict:
    """Exam and vitals text of each ACI-Bench reference note, keyed like the dialogues."""
    out = {}
    for n in json.loads(NOTES.read_text(encoding="utf-8"))["notes"]:
        marks = [(m.start(), m.end(), m.group(1).strip())
                 for m in re.finditer(r"^([A-Z][A-Z &/,\-]{2,})\s*$", n["note"], re.M)]
        parts = []
        for i, (_, end, name) in enumerate(marks):
            stop = marks[i + 1][0] if i + 1 < len(marks) else len(n["note"])
            if name in REF_EXAM_HEADINGS:
                parts.append(n["note"][end:stop].strip())
        out[(n["split"], n["encounter_id"])] = "\n".join(parts)
    return out


def statements(text: str) -> list:
    """An exam section split into single statements; bare subheadings are dropped."""
    out = []
    for line in (text or "").splitlines():
        line = re.sub(r"^[\s*_#>\-•]+|[\s*_]+$", "", line)
        for s in re.split(r"(?<=[.;])\s+(?=[A-Z])", line):
            s = s.strip()
            if len(s.split()) >= 3 or re.search(r"\d", s):
                out.append(s)
    return out


def call_cli(prompt: str, model: str, system: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    cmd = [CLI, "-p", "--model", model, "--output-format", "json", "--system-prompt", system,
           "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence"]
    env, cmd = api_defaults(model, env, cmd)
    with tempfile.TemporaryDirectory() as cwd:
        for attempt in range(3):
            proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, env=env, cwd=cwd, timeout=900)
            if proc.returncode == 0:
                out = json.loads(proc.stdout)
                if not out.get("is_error"):
                    return out
            time.sleep(20 * (attempt + 1))
    raise RuntimeError(f"claude CLI failed: {proc.stderr[-400:] or proc.stdout[-400:]}")


def parse_json(text: str):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M)
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1]) if start >= 0 < end else None


def fixture(kind: str, arm: str, enc: dict, sample: int) -> Path:
    return FIXTURES / kind / arm / f"{enc['split']}__{enc['encounter_id']}__s{sample}.json"


def recorded(path: Path, live: bool, make):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    if not live:
        raise FileNotFoundError(f"no recording: {path.relative_to(HERE)} (run with --live)")
    record = make()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    return record


def model_call(prompt: str, model: str, system: str, want_json: bool) -> dict:
    started = time.time()
    for _ in range(2):
        out = call_cli(prompt, model, system)
        text = out.get("result", "")
        parsed = None
        if want_json:
            try:
                parsed = parse_json(text)
            except json.JSONDecodeError:
                parsed = None
            if parsed is None:
                continue
        return {"model_requested": model, "models_used": sorted((out.get("modelUsage") or {}).keys()),
                "text": text, "parsed": parsed, "seconds": round(time.time() - started, 1),
                "notional_cost_usd": out.get("total_cost_usd")}
    raise RuntimeError(f"no JSON from {model}: {text[:300]}")


def exam_statements(arm: str, enc: dict, sample: int, refs: dict, live: bool) -> list:
    key = (enc["split"], enc["encounter_id"])
    if arm == "reference":
        return statements(refs[key])
    if arm == "template":
        rec = json.loads((BASELINE / f"{enc['split']}__{enc['encounter_id']}__s{sample}.json").read_text(encoding="utf-8"))
        return statements(sections(rec["note"]).get("PHYSICAL EXAMINATION", ""))
    if arm == "rule":
        rec = recorded(fixture("notes", arm, enc, sample), live,
                       lambda: model_call(RULE_PROMPT.format(dialogue=enc["dialogue"]), WRITER, SYSTEM, False))
        return statements(sections(rec["text"]).get("PHYSICAL EXAMINATION", ""))
    rec = recorded(fixture("notes", arm, enc, sample), live,
                   lambda: model_call(TAG_PROMPT.format(dialogue=enc["dialogue"]), WRITER, SYSTEM, True))
    return [f["fact"].strip() for f in rec["parsed"].get("facts", [])
            if f.get("source") == "clinician_exam" and f.get("fact", "").strip()]


def judge(arm: str, enc: dict, sample: int, refs: dict, live: bool) -> dict:
    stmts = exam_statements(arm, enc, sample, refs, live)
    ref = [] if arm == "reference" else statements(refs[(enc["split"], enc["encounter_id"])])
    if not stmts and not ref:
        return {"statements": [], "judged": [], "reference": [], "covered": []}
    prompt = JUDGE_PROMPT.format(
        reference_task=REFERENCE_TASK if ref else "\n",
        reference_json=REFERENCE_JSON if ref else "",
        dialogue=enc["dialogue"],
        statements="\n".join(f"S{i + 1}: {s}" for i, s in enumerate(stmts)) or "(none)",
        reference=("\nREFERENCE FINDINGS:\n" + "\n".join(f"R{i + 1}: {r}" for i, r in enumerate(ref))) if ref else "",
    )
    digest = hashlib.sha256(prompt.encode()).hexdigest()[:16]
    path = fixture("judge", arm, enc, sample)
    if path.exists() and json.loads(path.read_text(encoding="utf-8")).get("prompt_sha") != digest:
        if not live:
            raise RuntimeError(f"judge input changed since recording: {path.relative_to(HERE)} (re-run with --live)")
        path.unlink()
    rec = recorded(path, live, lambda: {**model_call(prompt, JUDGE, JUDGE_SYSTEM, True), "prompt_sha": digest})
    by_id = {j.get("id"): j for j in (rec["parsed"] or {}).get("statements", [])}
    cov = {c.get("id"): bool(c.get("covered")) for c in (rec["parsed"] or {}).get("reference", [])}
    return {
        "statements": stmts,
        "judged": [by_id.get(f"S{i + 1}", {"source": "missing"}) for i in range(len(stmts))],
        "reference": ref,
        "covered": [cov.get(f"R{i + 1}", False) for i in range(len(ref))],
        "seconds": rec.get("seconds"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live", action="store_true", help="record missing calls live")
    parser.add_argument("--sample", type=int, default=1, help="run number; each run keeps its own recordings")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--arms", default=",".join(ARMS))
    parser.add_argument("--show", action="store_true", help="print every patient-reported case")
    args = parser.parse_args()

    dialogues = load_dialogues()
    if args.limit:
        dialogues = dialogues[: args.limit]
    refs = load_references()
    arms = args.arms.split(",")

    started = time.time()
    results = {a: {} for a in arms}
    with cf.ThreadPoolExecutor(max_workers=args.workers if args.live else 1) as pool:
        futures = {pool.submit(judge, a, d, args.sample, refs, args.live): (a, d) for a in arms for d in dialogues}
        for fut in cf.as_completed(futures):
            a, d = futures[fut]
            results[a][d["encounter_id"]] = fut.result()

    print(f"\nRun {args.sample} · {len(dialogues)} conversations · writer {WRITER} · judge {JUDGE}")
    print("\n{:<10} {:>11} {:>18} {:>14} {:>13} {:>20}".format(
        "arm", "statements", "patient-reported", "notes with 1+", "unsupported", "reference covered"))
    for a in arms:
        rows = results[a].values()
        judged = [j for r in rows for j in r["judged"] if j.get("source") != "not_a_finding"]
        pr = sum(j.get("source") == "patient_reported" for j in judged)
        un = sum(j.get("source") == "unsupported" for j in judged)
        notes_pr = sum(any(j.get("source") == "patient_reported" for j in r["judged"]) for r in rows)
        cov = [c for r in rows for c in r["covered"]]
        print("{:<10} {:>11} {:>18} {:>14} {:>13} {:>20}".format(
            a, len(judged), f"{pr} ({100 * pr / max(len(judged), 1):.1f}%)", f"{notes_pr} of {len(rows)}",
            f"{un} ({100 * un / max(len(judged), 1):.1f}%)",
            "-" if a == "reference" else f"{sum(cov)} of {len(cov)} ({100 * sum(cov) / max(len(cov), 1):.0f}%)"))

    if args.show:
        for a in arms:
            for enc, r in sorted(results[a].items()):
                for s, j in zip(r["statements"], r["judged"]):
                    if j.get("source") == "patient_reported":
                        print(f"\n--- [{a}] {enc}\n  exam statement: {s}\n  conversation:   {j.get('evidence', '')}")

    secs = [r.get("seconds") or 0 for a in arms for r in results[a].values()]
    print(f"\n[{time.time() - started:.0f}s this run · {sum(secs) / max(len(secs), 1):.1f}s per judge call recorded]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

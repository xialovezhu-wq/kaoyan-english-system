#!/usr/bin/env python3
"""Prepare and print the active-recall supplement to a verified English intake."""
import argparse
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from english_pipeline import article_workspace
from english_pipeline.cold_storage import ensure_output
from english_pipeline.current_unit import capture_identity_issue
from english_pipeline.errors import PipelineError
from english_pipeline.evening_feedback import collect_day, valid_date
from english_pipeline.util import atomic_write_json, exclusive_lock, file_sha256, load_json, object_sha256

STATE = ROOT / "intake"
PRINTER = Path.home() / ".codex/skills/pantum-print/scripts/print_pdf.py"


def call(command):
    result = subprocess.run(command, text=True, capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.strip() or result.stdout.strip())
    return json.loads(result.stdout)


def current_feedback(day, directory, scope):
    """Read the publisher's own path only. A foreign page with a valid hash is still foreign."""
    published = ROOT / "review/personalized"
    page = published / day / "index.html"
    try:
        receipt = load_json(directory / "current.json")
        return (receipt.get("status") == "READY" and receipt.get("study_date") == day == scope["study_date"]
                and receipt.get("scope_sha256") == scope["scope_sha256"]
                and receipt.get("writer_receipts") == scope["receipts"]
                and receipt.get("page") == str(page) and page.is_file()
                and page.resolve() == published.resolve() / day / "index.html"
                and file_sha256(page) == receipt.get("page_sha256"))
    except (OSError, ValueError):
        return False


def available_for_recall(package):
    """Inspect current display permission without copying an answer into the plan."""
    if capture_identity_issue(package):
        return False
    unit = package.get("question_id")
    if unit is None:
        return (package.get("answer_exposure") == "answer_free"
                and package.get("source_kind") in ("article", "user_provided"))
    if not isinstance(unit, str) or not re.fullmatch(r"Q[1-9][0-9]*", unit) or not package.get("source_hash"):
        return False
    for field in ("unit_id", "sentence_id"):
        value = package.get(field)
        if isinstance(value, str) and (match := re.match(r"(Q[0-9]+)(?:-|$)", value, re.I)):
            if match[1].upper() != unit:
                return False
    key = package.get("source_id")
    runtime = article_workspace.RUNTIME
    try:
        with article_workspace.database(runtime, key) as db:
            state = article_workspace.head(db)
            if (not state or state["entity_key"] != key or not isinstance(state["originals"], list)
                    or unit not in state["originals"]):
                return False
            article = article_workspace.verified(ROOT, runtime, state)
            binding = article["binding"]
            if (unit not in article["sections"] or binding["source_id"] != key
                    or binding["source_hash"] != package["source_hash"]):
                return False
            section = article_workspace.saved_section(db, state, unit)
            grant = section.get("grant") or {}
            if (grant.get("unit") != unit or grant.get("source_binding") != binding
                    or grant.get("permission") not in ("answer", "review")):
                return False
            blocks = article_workspace.public_blocks(section, binding, unit, root=runtime)
            return any(b["role"] == "answer" and b.get("actor") == "source"
                       and isinstance(b.get("text"), str) and b["text"].strip() for b in blocks)
    except (PipelineError, OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
        return False


def plan(day, directory, jobs):
    active = next((job for job in jobs if job["phase"] != "completed"), None)
    if active:
        return {"status": "RESUME_PRINT", "job": active}
    scope = collect_day(ROOT, STATE, day)
    if not current_feedback(day, directory, scope):
        return {"status": "AWAITING_EVENING_FEEDBACK", "study_date": day}
    covered = {pid for job in jobs for pid in job["packages"]}
    pending, withheld = [], {}
    for package in scope["packages"]:
        pid = package["package_id"]
        if pid in covered:
            continue
        if package.get("withdrawn_episodes"):
            withheld[pid] = "withdrawn"
        elif not available_for_recall(package):
            withheld[pid] = "question_scope_unavailable"
        else:
            pending.append(package)
    status = ("AUTHOR_PAPER" if pending else "NO_PRINTABLE_UNITS" if withheld
              else "PRINTED" if jobs else "NO_COMPLETED_UNITS")
    return {"status": status, "withheld": withheld,
            "study_date": day, "scope_sha256": scope["scope_sha256"], "packages": pending,
            "writer_receipts": scope["receipts"], "pending_intake": scope["pending"],
            "latest_job": jobs[-1] if jobs else None}


def prepare(args, info, directory, jobs):
    replace = False
    if args.replace_proof and info["status"] == "RESUME_PRINT":
        previous = info["job"]
        if previous["phase"] != "prepared" or (Path(previous["prepared"]) / "job.json").exists():
            raise ValueError("原纸样已进入送印，沿原作业核对。")
        info = plan(args.day, directory, jobs[:-1])
        if info["status"] != "AUTHOR_PAPER" or info["scope_sha256"] != previous["scope_sha256"]:
            raise ValueError("正式范围已变化，请先核对原纸样覆盖。")
        replace = True
    if info["status"] != "AUTHOR_PAPER":
        return info
    spec = load_json(args.content)
    ids = sorted(p["package_id"] for p in info["packages"])
    if (spec["study_date"] != args.day or spec["scope_sha256"] != info["scope_sha256"]
            or sorted(spec["coverage"]) != ids):
        raise ValueError("回忆册须绑定当前学习日和本次尚未打印的正式单元。")
    renderer = ROOT / "english_pipeline/recall_booklet.py"
    edition = object_sha256([spec, file_sha256(renderer)])[:10]
    out = args.workdir.resolve() / ("纸样-" + info["scope_sha256"][:12] + "-" + edition)
    ensure_output(out)
    out.mkdir(parents=True, exist_ok=True)
    pdf = out / (args.day + "-英语一主动回忆册.pdf")
    renderer_args = [str(args.pdf_python), str(renderer), str(args.content.resolve()), str(pdf)]
    if args.manual_duplex:
        renderer_args.append("--manual-duplex")
    rendered = call(renderer_args)
    def physical(path):
        return call([sys.executable, str(PRINTER), "prepare", str(path), "--workdir", str(out)])
    proof = physical(rendered.get("front", pdf))
    job = dict(scope_sha256=info["scope_sha256"], packages=ids, writer_receipts=info["writer_receipts"],
               content_sha256=object_sha256(spec), pdf=str(pdf), pdf_sha256=file_sha256(pdf),
               prepared=proof["prepared"], sheets=proof["sheets"], phase="prepared")
    if args.manual_duplex:
        back = physical(rendered["back"])
        if proof["sheets"] != back["sheets"] or proof["sheets"] != (rendered["pages"]+1)//2:
            raise ValueError("正反面纸张数量与阅读版页数不符")
        job.update(manual_duplex=True, back_prepared=back["prepared"], reading_pages=rendered["pages"])
    if replace:
        jobs[-1] = job
    else:
        jobs.append(job)
    atomic_write_json(directory / "paper-recall.json", {"jobs": jobs})
    return {"status": "INSPECT_SHEETS", "job": job}


def finish(args, directory, jobs):
    if not jobs:
        return {"status": "NO_PREPARED_JOB"}
    job = jobs[-1]
    if job["phase"] == "completed":
        return {"status": "PRINTED", "job": job}
    back = job.get("manual_duplex") and job.get("front_phase") == "completed"
    if back and not job.get("paper_reloaded"):
        if not getattr(args, "paper_reloaded", False):
            return {"status": "AWAITING_PAPER_RELOAD", "job": job}
        job["paper_reloaded"] = True
        atomic_write_json(directory / "paper-recall.json", {"jobs": jobs})
    folder = Path(job["back_prepared"] if back else job["prepared"])
    if args.command == "submit":
        call([sys.executable, str(PRINTER), "submit", str(folder)])
    elif not (folder / "job.json").is_file():
        return {"status": "INSPECT_SHEETS", "job": job}
    native = call([sys.executable, str(PRINTER), "status", str(folder), "--wait", str(args.wait)])
    job.update(job_id=native.get("job_id"), phase=native["phase"], counter_check=native.get("counter_check"),
               physical_confirmation=native.get("physical_confirmation"), print_receipt=str(folder / "job.json"))
    if job["phase"] == "completed" and job["counter_check"] == "mismatch":
        job["phase"] = "check_counters"
    if job.get("manual_duplex"):
        side = "back" if back else "front"
        for field in ("job_id", "phase", "counter_check", "print_receipt"):
            job[side+"_"+field] = job[field]
        if not back and job["phase"] == "completed":
            job["phase"] = "awaiting_paper_reload"
            atomic_write_json(directory / "paper-recall.json", {"jobs": jobs})
            return {"status": "AWAITING_PAPER_RELOAD", "job": job}
    atomic_write_json(directory / "paper-recall.json", {"jobs": jobs})
    return {"status": "PRINTED" if job["phase"] == "completed" else "CHECK_JOB", "job": job}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "prepare", "submit", "status"):
        p = sub.add_parser(name)
        p.add_argument("--day", required=True)
        if name == "prepare":
            p.add_argument("--content", type=Path, required=True)
            p.add_argument("--workdir", type=Path, required=True)
            p.add_argument("--pdf-python", type=Path, default=Path(sys.executable),
                           help="Python with ReportLab; use the bundled workspace Python when needed")
            p.add_argument("--replace-proof", action="store_true",
                           help="Replace a reviewed scope's unsent proof after correcting the layout")
            p.add_argument("--manual-duplex", action="store_true",
                           help="Prepare odd pages in order and even pages in reverse for A4 portrait stock")
        if name == "submit":
            p.add_argument("--paper-reloaded", action="store_true",
                           help="Continue the second pass after the user confirms the stack is reloaded")
        if name in ("submit", "status"):
            p.add_argument("--wait", type=int, choices=range(61), metavar="0..60", default=45)
    args = parser.parse_args()
    valid_date(args.day)
    directory = STATE / "evening-feedback" / args.day
    ledger = directory / "paper-recall.json"
    with exclusive_lock(STATE / "locks" / ("paper-recall-" + args.day + ".lock")):
        jobs = load_json(ledger)["jobs"] if ledger.is_file() else []
        if args.command in ("plan", "prepare"):
            result = plan(args.day, directory, jobs)
            if args.command == "prepare":
                result = prepare(args, result, directory, jobs)
        else:
            result = finish(args, directory, jobs)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Prepare and print the active-recall supplement to a verified English intake.

coverage maps each package to the exercise IDs on the paper. A new example can
bind source={package_id, authored_variant: true, quote} to its original wording.
Charts supply unit, basis (shared or by series), and constraints ([] if none).
Use the returned after_inspection_argv only after inspecting every listed view.
"""
import argparse
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import unicodedata
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from english_pipeline import article_workspace, cold_storage
from english_pipeline.answer_safety import contains_answer_signal
from english_pipeline.current_unit import capture_identity_issue
from english_pipeline.evening_feedback import collect_day, valid_date
from english_pipeline.errors import PipelineError, ValidationError
from english_pipeline.recall_booklet import sentence_text, validate_spec
from english_pipeline.sentence_evidence import package_root
from english_pipeline.util import (atomic_write_bytes, atomic_write_json, exclusive_lock, file_sha256,
                                   load_json, normalize_sentence, object_sha256, text_sha256)

STATE = ROOT / "intake"
PRINTER = Path.home() / ".codex/skills/pantum-print/scripts/print_pdf.py"


class PreflightRejected(ValueError):
    """The native command terminated at one of its checks before job creation."""


def preflight_receipt(result):
    # The native command emits an exact failure receipt for each exception. These
    # two branches precede the durable job.json write and the actual IPP submit.
    if result.returncode != 1 or result.stdout.strip():
        return False
    for reason in ("Printer configuration or availability changed since preflight",
                   "CUPS did not accept the exact URF/A4/simplex settings"):
        case = "submit-" + text_sha256(reason)[:12]
        if result.stderr.strip() == f"{reason} (history case: {case})":
            return True
    return False


def call(command):
    result = subprocess.run(command, text=True, capture_output=True)
    if result.returncode:
        if command[1:3] == [str(PRINTER), "submit"] and preflight_receipt(result):
            raise PreflightRejected(result.stderr.strip())
        raise ValueError(result.stderr.strip() or result.stdout.strip())
    return json.loads(result.stdout)


def protected(package):
    return (package.get("question_id") or package.get("answer_exposure") != "answer_free"
            or package.get("source_kind") in {"question", "option", "explanation"})


def current_feedback(day, directory, scope):
    """Read the publisher's own path only. A foreign page with a valid hash is still foreign."""
    published = ROOT / "review/personalized"
    page = published / day / "index.html"
    try:
        receipt = load_json(directory / "current.json")
        valid = (isinstance(receipt, dict) and receipt.get("status") == "READY"
                 and receipt.get("study_date") == day == scope["study_date"]
                 and receipt.get("scope_sha256") == scope["scope_sha256"]
                 and receipt.get("writer_receipts") == scope["receipts"]
                 and receipt.get("page") == str(page) and page.is_file()
                 and page.resolve() == published.resolve() / day / "index.html"
                 and file_sha256(page) == receipt.get("page_sha256"))
    except (OSError, ValueError):
        return None
    return receipt if valid else None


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
            blocks = article_workspace.public_blocks(section, binding, unit)
            return any(b["role"] == "answer" and b.get("actor") == "source"
                       and isinstance(b.get("text"), str) and b["text"].strip() for b in blocks)
    except (PipelineError, OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
        return False


def plan(day, directory, jobs):
    active = next((job for job in jobs if job["phase"] != "completed" or job.get("registration_due")), None)
    if active:
        return {"status": "RESUME_PRINT", "job": active}
    scope = collect_day(ROOT, STATE, day)
    receipt = current_feedback(day, directory, scope)
    if not receipt:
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
            "feedback": {k: receipt[k] for k in ("page", "page_sha256", "brief") if k in receipt},
            "latest_job": jobs[-1] if jobs else None}


def cold(path):
    checked = cold_storage.ensure_output(Path(path).resolve())
    if not checked.is_relative_to(cold_storage.COLD_ROOT.resolve()):
        raise ValueError("回忆册稿件和纸样须在已核实的英语冷目录")
    return checked


def question_grant(package):
    """Use only the current native question section, never an author's unlock flag."""
    key, unit = package["source_id"], package.get("question_id")
    if not unit or not re.fullmatch(r"Q[1-9]\d*", unit):
        raise ValueError("受保护材料缺少题目身份")
    runtime = article_workspace.RUNTIME
    with article_workspace.database(runtime, key) as db:
        state = article_workspace.head(db)
        if not state or unit not in state["originals"]:
            raise ValueError("当前题目未显示")
        binding = article_workspace.verified(ROOT, runtime, state)["binding"]
        section = article_workspace.saved_section(db, state, unit)
        grant = section.get("grant") or {}
        if (binding["source_id"] != key or binding["source_hash"] != package.get("source_hash")
                or grant.get("unit") != unit or grant.get("source_binding") != binding
                or grant.get("permission") not in ("answer", "review")):
            raise ValueError("当前题目未授权显示答案")
        blocks = article_workspace.public_blocks(section, binding, unit)
        answer = next((b["text"] for b in blocks if b["role"] == "answer"), None)
        if not answer:
            raise ValueError("题目授权与已发布答案不符")
        return dict(permission=grant["permission"], answer=answer,
                    identity=object_sha256([article_workspace.scope(state), grant, answer]))


OPTION = re.compile(
    r"(?:Q\d+\s*[:=]\s*)?(?:(?:(?:正确|标准)?(?:答案|选项)\s*(?:是|为|[:=])?\s*"
    r"|(?:the\s+)?(?:correct\s+)?(?:answer|option)\s*(?:is|[:=])?\s*))?"
    r"[\[(]?([A-D])[\])]?(?![a-z])\s*([.,，。:：、\n]([\s\S]*))?", re.I)


def choice(text):
    return OPTION.fullmatch(unicodedata.normalize("NFKC", str(text)).strip())


def checked_answer(item, grant):
    """Only one verified option may be asserted. Analysis requires a review grant."""
    text = item["text"].strip()
    native, *rest = grant["answer"].splitlines()
    stated = choice(text)
    if text != grant["answer"].strip():
        if not stated or stated[1].upper() != native.strip().upper():
            raise ValueError("题解与当前题目的原生答案不符")
        rest = [stated[3]] if stated[3] else []
    extra = [item[k] for k in ("usage", "variants", "difference") if k in item]
    if grant["permission"] != "review" and (extra or rest):
        raise ValueError("仅获准显示原答案，不能附加解析")
    if contains_answer_signal(extra) or (text != grant["answer"].strip() and contains_answer_signal(rest)):
        raise ValueError("自编说明不得另行断言题目答案")


def check_sources(spec, info):
    """Coverage supplies the source of each printed number, including shared exercises."""
    packages = {p["package_id"]: p for p in info["packages"]}
    if (spec.get("study_date") != info["study_date"] or spec.get("scope_sha256") != info["scope_sha256"]
            or not isinstance(spec.get("coverage"), dict) or set(spec["coverage"]) != set(packages)):
        raise ValueError("回忆册须绑定当前学习日和本次尚未打印的正式单元。")
    owners, grants, originals, attachments = {}, {}, {}, {}
    for pid, ids in spec["coverage"].items():
        p = packages[pid]
        if p.get("withdrawn_episodes") or not isinstance(ids, list) or not ids:
            raise ValueError("已撤回的内容或没有题解的单元不能制样")
        if protected(p):
            grants[pid] = question_grant(p)
        for ident in ids:
            if not isinstance(ident, str) or not ident.strip() or contains_answer_signal(ident):
                raise ValueError("无效的题解编号")
            owners.setdefault(ident, set()).add(pid)

    def original(pid):
        if pid not in originals:
            root = package_root(ROOT, STATE, pid, packages[pid]["sha256"])
            source = load_json(root / "source.json")["identity"]
            messages = load_json(root / "conversation.json")["messages"]
            attachments[pid] = {row["sha256"] for row in load_json(root / "manifest.json").get("attachments", [])}
            texts = [source.get("source_sentence"), *(m.get("content") for m in messages)]
            originals[pid] = [normalize_sentence(t) for t in texts if isinstance(t, str)]
        return originals[pid]

    def check(item, allowed, *, source_text=None, term=False, numbered=False):
        ref = item.get("source", {})
        if not isinstance(ref, dict):
            raise ValueError("稿源须逐项绑定正式单元")
        candidates = set(allowed)
        fields = ("package_id", "source_id", "source_hash", "unit_id", "question_id",
                  "sentence_id", "answer_exposure", "package_sha256", "study_date", "scope_sha256")
        for record in (ref, item):
            for key in fields:
                if key in record:
                    candidates = {pid for pid in candidates if record[key] == (
                        info[key] if key in ("study_date", "scope_sha256") else
                        packages[pid].get("sha256" if key == "package_sha256" else key))}
        if not candidates:
            raise ValueError("纸上内容不属于该编号对应的正式单元")
        kind = item.get("type")
        if kind == "written_key":
            if candidates.isdisjoint(grants):
                source_text, term = item["text"], True
            elif not candidates <= grants.keys():
                raise ValueError("不能将真题答案归入未授权的普通单元")
        # A newly authored variation can point back to the verbatim expression it practices.
        variant = ref.get("authored_variant") is True
        if variant and not ref.get("quote"):
            raise ValueError("自编变体缺少本批原文依据")
        for quote in (ref.get("quote"), None if variant else source_text):
            if quote is None:
                continue
            if not isinstance(quote, str) or not quote.strip():
                raise ValueError("稿源引用不能为空")
            excerpt = re.escape(normalize_sentence(quote))
            if term:
                excerpt = r"(?<![a-z0-9])" + excerpt + r"(?![a-z0-9])"
            match = re.compile(excerpt, re.I if term else 0)
            candidates = {pid for pid in candidates if any(match.search(t) for t in original(pid))}
            if not candidates:
                raise ValueError("纸上原句或引用在对应的正式单元中未找到")
        if item.get("type") == "figure":
            path = Path(item["path"])
            if variant:
                if file_sha256(cold(path)) != ref.get("figure_sha256"):
                    raise ValueError("自编图与已核对图稿不符")
            else:
                for pid in candidates:
                    original(pid)
                digest = file_sha256(path)
                candidates = {pid for pid in candidates if digest in attachments[pid]
                              or digest == packages[pid].get("source_hash")}
                if not candidates:
                    raise ValueError("题图不是本批原件或已绑定的自编图")
        if numbered and candidates != allowed:
            raise ValueError("共用题号须逐包核实原文依据")
        shown = {k: v for k, v in item.items() if k not in ("source", "id", "ids", *fields)}
        mentioned = re.findall(r"(?<![a-z])Q\s*(\d+)(?!\d)|第\s*(\d+)\s*题",
                               json.dumps(shown, ensure_ascii=False), re.I)
        if contains_answer_signal(shown) or mentioned:
            identities = {(packages[pid]["source_id"], packages[pid]["question_id"]) for pid in candidates
                          if pid in grants}
            if len(identities) != 1 or not candidates <= grants.keys():
                raise ValueError("纸上答案未绑定唯一已解锁题目")
            question = next(iter(identities))[1]
            if any("Q"+(a or b) != question for a, b in mentioned):
                raise ValueError("纸上答案超出已解锁题号")
        if kind != "written_key" and contains_answer_signal(shown):
            raise ValueError("真题答案只能出现在已核对的题解内")
        for pid in candidates & grants.keys():
            grant = grants[pid]
            if kind == "written_key":
                checked_answer(item, grant)
            elif any(choice(item.get(k, "")) for k in ("text", "guide", "cue", "zh")):
                raise ValueError("手写区不得预先显示答案")
            elif grant["permission"] == "answer" and kind != "question":
                raise ValueError("仅获准显示原答案，不能附加解析")

    validate_spec(spec)
    if contains_answer_signal([spec.get(k) for k in ("title", "series", "glossary")]):
        raise ValueError("页眉或词义不能夹带真题答案")
    printed = set()
    for page in spec["pages"]:
        if (contains_answer_signal([page.get(k) for k in ("part", "title", "note")])
                or (grants and any(choice(page.get(k, "")) for k in ("title", "note")))):
            raise ValueError("页标题不能夹带真题答案")
        if "source" in page:
            check({k: v for k, v in page.items() if k != "blocks"}, packages)
        for block in page["blocks"]:
            kind = block["type"]
            ids = [block["id"]] if kind in ("question", "written_key") else block.get("ids", [])
            if not ids:
                if grants and choice(block.get("text", "")):
                    raise ValueError("独立说明不能预先给出选项")
                if contains_answer_signal(block) and not block.get("source"):
                    raise ValueError("未编号的答案需要明确稿源")
                if (kind == "figure" or "source" in block
                        or any(k in block for k in ("package_id", "source_id", "question_id", "unit_id"))):
                    check(block, packages)
                continue
            for ident in ids:
                if ident not in owners:
                    raise ValueError("纸上编号未绑定本批正式单元")
                check(block, owners[ident], numbered=True)
                if kind in ("written_key", "term_key", "diagrams"):
                    printed.add(ident)
                if kind in ("sentence_quiz", "diagrams"):
                    s = spec["sentences"][ident]
                    check(s, owners[ident], source_text=sentence_text(ident, s, spec["glossary"]), numbered=True)
                if kind in ("term_quiz", "term_key"):
                    term = spec["terms"][ident]
                    check(term, owners[ident], source_text=term["en"], term=True, numbered=True)
    if printed != owners.keys():
        raise ValueError("正式单元与纸上题解编号不符")
    return {pid: object_sha256([p, grants.get(pid, {}).get("identity")]) for pid, p in packages.items()}


def save(directory, jobs):
    atomic_write_json(directory / "paper-recall.json", {"jobs": jobs})


def inspection(job):
    result = {"status": "INSPECT_SHEETS", "job": job}
    if job.get("proof_sha256"):
        result["inspect"] = [str(Path(job[key]) / f"{view}-{i:03}.png")
                             for key in ("prepared", "back_prepared") if key in job
                             for i in range(1, job["sheets"]+1) for view in ("sheet", "read")]
        result["after_inspection_argv"] = ["scripts/english_recall_paper.py", "submit", "--day",
                                           job["study_date"], "--reviewed-proof", job["proof_sha256"]]
    else:
        result["next_action"] = "prepare --replace-proof"
    return result


def registered_file(record, root, digest):
    if not digest or digest != record.get("artifact_sha256"):
        return False
    try:
        receipt = Path(record["receipt_path"])
        return (file_sha256(receipt) == record["receipt_sha256"]
                and load_json(receipt).get("root") == str(root))
    except (ValueError, OSError, KeyError):
        return False


def result(directory, jobs):
    """Persist the original work before registration. A retry only repairs missing receipts."""
    job = jobs[-1]
    save(directory, jobs)
    for name, path in list(job.get("registration_due", {}).items()):
        try:
            root = cold(path)
            digest = file_sha256(root) if root.is_file() else None
            records = job.setdefault("registrations", {})
            if not registered_file(records.get(name, {}), root, digest):
                proof = cold_storage._verified_registration(root, root, "english-recall-" + name)
                if digest and file_sha256(root) != digest:
                    raise ValueError("登记过程中原生回执已变化，请重核原作业")
                records[name] = dict(receipt_path=proof["receipt_path"], receipt_sha256=proof["receipt_sha256"],
                                     artifact_sha256=digest)
        except (OSError, ValueError, ValidationError, KeyError, RuntimeError) as exc:
            return {"status": "REGISTRATION_PENDING", "job": job, "error": str(exc)}
        del job["registration_due"][name]
        save(directory, jobs)
    if job["phase"] == "prepared":
        return inspection(job)
    status = {"completed": "PRINTED",
              "awaiting_paper_reload": "AWAITING_PAPER_RELOAD"}.get(job["phase"], "CHECK_JOB")
    return {"status": status, "job": job}


def proof_identity(job):
    """Bind the inspected sheet and reading views to the same native operation and PDF."""
    root = cold(job["output"])
    if (file_sha256(cold(job["pdf"])) != job["pdf_sha256"]
            or file_sha256(cold(job["author"])) != job["author_sha256"]
            or file_sha256(cold(job["author_copy"])) != job["author_sha256"]):
        raise ValueError("稿件或阅读版 PDF 已变化")
    files = {}
    for side, document in job["documents"].items():
        folder = cold(job["prepared" if side == "front" else "back_prepared"])
        pdf = cold(document)
        if folder.parent != root or pdf.parent != root:
            raise ValueError("栅格或 PDF 不属于当前纸样目录")
        proof = load_json(folder / "proof.json")
        if (not proof.get("operation") or proof["operation"] != job["operations"][side]
                or proof["document"] != str(pdf)
                or proof["pdf_sha256"] != file_sha256(pdf)
                or proof["urf_sha256"] != file_sha256(folder / "physical.urf")
                or len(proof["pages"]) != job["sheets"] or proof.get("copies") != 1
                or proof.get("media") != "A4" or proof.get("sides") != "one-sided"):
            raise ValueError("原生纸样与本次 PDF、栅格或纸张数不符")
        views = [file_sha256(folder / f"{view}-{n:03}.png")
                 for n in range(1, job["sheets"]+1) for view in ("sheet", "read")]
        files[side] = [str(folder), object_sha256(proof), views]
    return object_sha256([job["scope_sha256"], job["writer_receipts"], job["feedback"],
                          job["pdf_sha256"], job["author_sha256"],
                          job["access"], job["coverage"], job["answer_pages"], files])


def prepare(args, info, directory, jobs):
    replace = False
    if info["status"] == "RESUME_PRINT" and info["job"].get("registration_due"):
        return result(directory, jobs)
    if args.replace_proof and info["status"] == "RESUME_PRINT":
        previous = info["job"]
        if (previous["phase"] != "prepared" or previous.get("job_id") or previous.get("dispatch_side")
                or any((Path(previous[k]) / "job.json").exists()
                       for k in ("prepared", "back_prepared") if k in previous)):
            raise ValueError("原纸样已进入送印，沿原作业核对。")
        info = plan(args.day, directory, jobs[:-1])
        if info["status"] != "AUTHOR_PAPER" or info["scope_sha256"] != previous["scope_sha256"]:
            raise ValueError("正式范围已变化，请先核对原纸样覆盖。")
        replace = True
    if info["status"] != "AUTHOR_PAPER":
        return info
    if info["study_date"] != args.day:
        raise ValueError("学习日不符")
    author = cold(args.content)
    data = author.read_bytes()
    spec = json.loads(data)
    access = check_sources(spec, info)
    renderer = ROOT / "english_pipeline/recall_booklet.py"
    edition = object_sha256([spec, file_sha256(renderer)])[:10]
    out = cold(args.workdir / f"纸样-{info['scope_sha256'][:12]}-{edition}-{uuid4().hex[:8]}")
    out.mkdir(parents=True)
    snapshot = out / "author.json"
    atomic_write_bytes(snapshot, data)
    pdf = out / (args.day + "-英语一主动回忆册.pdf")
    renderer_args = [str(args.pdf_python), str(renderer), str(snapshot), str(pdf)]
    if args.manual_duplex:
        renderer_args.append("--manual-duplex")
    rendered = call(renderer_args)
    pages, answers = rendered["pages"], rendered["answer_pages"]
    if (type(pages) is not int or pages < 1
            or set(answers) != {i for ids in spec["coverage"].values() for i in ids}
            or any(type(n) is not int or not 1 <= n <= pages for n in answers.values())):
        raise ValueError("阅读版答案页与正式单元不符")
    job = dict(study_date=args.day, scope_sha256=info["scope_sha256"], packages=sorted(access),
               writer_receipts=info["writer_receipts"], feedback=info["feedback"],
               coverage=spec["coverage"], answer_pages=answers, operations={},
               access=access, author=str(author), author_copy=str(snapshot), author_sha256=file_sha256(snapshot),
               content_sha256=object_sha256(spec), output=str(out), pdf=str(pdf), pdf_sha256=file_sha256(pdf),
               reading_pages=pages, sheets=pages, documents={"front": str(pdf)}, phase="prepared",
               registration_due={"author": str(author), "proof": str(out)})
    if file_sha256(author) != job["author_sha256"] or object_sha256(load_json(snapshot)) != job["content_sha256"]:
        raise ValueError("制样期间作者稿已变化")
    if args.manual_duplex:
        job.update(manual_duplex=True, sheets=(pages+1)//2,
                   documents={side: rendered[side] for side in ("front", "back")})
    for side, path in job["documents"].items():
        if cold(path).parent != out:
            raise ValueError("纸样必须来自本次生成目录")
        proof = call([sys.executable, str(PRINTER), "prepare", path, "--workdir", str(out)])
        if type(proof["sheets"]) is not int or proof["sheets"] != job["sheets"]:
            raise ValueError("正反面纸张数量与阅读版页数不符")
        folder = cold(proof["prepared"])
        if folder.parent != out:
            raise ValueError("纸样与本次制备目录不符")
        job["operations"][side] = load_json(folder / "proof.json")["operation"]
        job["prepared" if side == "front" else "back_prepared"] = proof["prepared"]
    job["proof_sha256"] = proof_identity(job)
    if replace:
        jobs[-1] = job
    else:
        jobs.append(job)
    return result(directory, jobs)


def authorize_send(args, directory, jobs):
    job = jobs[-1]
    reviewed = getattr(args, "reviewed_proof", None) or job.get("reviewed_proof_sha256")
    if not reviewed or reviewed != job.get("proof_sha256"):
        return False
    if args.day != job["study_date"] or proof_identity(job) != reviewed:
        raise ValueError("已验看的纸样与当前稿不符")
    info = plan(args.day, directory, jobs[:-1])
    if info["status"] != "AUTHOR_PAPER" or not set(job["writer_receipts"]) <= set(info["writer_receipts"]):
        raise ValueError("原正式回执或当日反馈已变化")
    if info["feedback"] != job["feedback"]:
        if (info["scope_sha256"] == job["scope_sha256"]
                or not set(info["writer_receipts"]).difference(job["writer_receipts"])):
            raise ValueError("同一正式范围的反馈已重新发布，请重新核对纸样")
        job["later_feedback"] = info["feedback"]
    # Later batches on the same day must not enlarge or invalidate this proof.
    selected = [p for p in info["packages"] if p["package_id"] in job["packages"]]
    spec = load_json(cold(job["author_copy"]))
    if (object_sha256(spec) != job["content_sha256"] or
            check_sources(spec, dict(info, packages=selected, scope_sha256=job["scope_sha256"])) != job["access"]):
        raise ValueError("本次学习单元或授权已变化")
    job["reviewed_proof_sha256"] = reviewed
    return True


def record_native(job, native, folder, side):
    values = native.get("receipt") or {}
    def counter(key):
        value = values.get(key)
        return int(value) if str(value).isdigit() else None
    impressions, sheets = counter("job-impressions-completed"), counter("job-media-sheets-completed")
    phase, check = native["phase"], native.get("counter_check")
    if phase == "completed":
        if check == "mismatch" or any(n is not None and n != job["sheets"] for n in (impressions, sheets)):
            phase, check = "check_counters", "mismatch"
        elif impressions is None or sheets is None:
            check = "unreported"
        else:
            check = "verified"
    row = dict(job_id=native.get("job_id"), phase=phase, cups_phase=native["phase"], counter_check=check,
               impressions_completed=impressions, sheets_completed=sheets,
               physical_confirmation=native.get("physical_confirmation"), print_receipt=str(folder / "job.json"))
    job.update(row)
    if job.get("manual_duplex"):
        job.update({side+"_"+key: value for key, value in row.items()})
        if side == "front" and phase == "completed":
            job["phase"] = "awaiting_paper_reload"


def confirmed_unsent(job, receipt):
    """A known pre-dispatch rejection also needs a readable, unchanged proof and no job file."""
    try:
        if proof_identity(job) != job["proof_sha256"]:
            return False
        try:
            receipt.lstat()
        except FileNotFoundError:
            return True
    except (ValueError, OSError, ValidationError, KeyError):
        pass
    return False


def finish(args, directory, jobs):
    if not jobs:
        return {"status": "NO_PREPARED_JOB"}
    job = jobs[-1]
    if job.get("registration_due"):
        return result(directory, jobs)
    if job["phase"] == "completed" and args.command != "status":
        return {"status": "PRINTED", "job": job}
    back = job.get("manual_duplex") and job.get("front_phase") == "completed"
    side = "back" if back else "front"
    folder = Path(job["back_prepared"] if back else job["prepared"])
    receipt = folder / "job.json"
    expected_id = job.get("back_job_id" if back else "job_id")
    if job["phase"] == "completed" and not receipt.is_file():
        return {"status": "PRINTED", "job": job}
    if not receipt.exists():
        if (expected_id or job.get("dispatch_side") == side
                or job["phase"] not in ("prepared", "awaiting_paper_reload")):
            return {"status": "CHECK_JOB", "job": job}
        if back and not job.get("proof_sha256"):
            # An old front receipt is conclusive for that side only. No matching
            # proof or grant was recorded for the back, so replacement is unsafe.
            return {"status": "CHECK_JOB", "reason": "LEGACY_DUPLEX_BACK_UNVERIFIED", "job": job,
                    "originals_to_verify": {"front_receipt": str(Path(job["prepared"]) / "job.json"),
                                            "back_proof": str(folder / "proof.json"),
                                            "author_digest": job.get("content_sha256"), "pdf": job.get("pdf")}}
        if back and not (job.get("paper_reloaded") or getattr(args, "paper_reloaded", False)):
            return {"status": "AWAITING_PAPER_RELOAD", "job": job}
        if args.command != "submit" or not authorize_send(args, directory, jobs):
            return inspection(job)
        if back:
            job["paper_reloaded"] = True
        prior = job["phase"]
        job.update(dispatch_side=side, phase="submitting")
        save(directory, jobs)
        try:
            call([sys.executable, str(PRINTER), "submit", str(folder)])
        except (ValueError, OSError) as exc:
            if isinstance(exc, PreflightRejected) and confirmed_unsent(job, receipt):
                job.pop("dispatch_side")
                job.update(phase=prior, last_preflight_rejection=dict(side=side, error=str(exc)))
                save(directory, jobs)
                return {"status": "PREFLIGHT_REJECTED", "job": job}
            if not receipt.exists():
                return {"status": "CHECK_JOB", "job": job, "error": str(exc)}
    if not receipt.is_file():
        return {"status": "CHECK_JOB", "job": job}
    # The native status path resolves an interrupted submission by its original operation title.
    if job.get("dispatch_side") != side:
        job["dispatch_side"] = side
        save(directory, jobs)
    try:
        saved = load_json(receipt)
        if "operations" in job and (saved.get("operation") != job["operations"][side]
                                    or saved.get("operation") != load_json(folder / "proof.json")["operation"]):
            return {"status": "CHECK_JOB", "job": job}
        if expected_id and saved.get("job_id") and str(saved["job_id"]) != str(expected_id):
            return {"status": "CHECK_JOB", "job": job}
        native = call([sys.executable, str(PRINTER), "status", str(folder), "--wait", str(args.wait)])
    except (ValueError, OSError, KeyError) as exc:
        return {"status": "CHECK_JOB", "job": job, "error": str(exc)}
    if (not native.get("job_id") or native.get("operation") != saved.get("operation")
            or any(v and str(v) != str(native["job_id"]) for v in (expected_id, saved.get("job_id")))):
        return {"status": "CHECK_JOB", "job": job}
    record_native(job, native, folder, side)
    if "output" in job:
        job["registration_due"] = {side+"_receipt": str(receipt)}
    return result(directory, jobs)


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
            p.add_argument("--reviewed-proof", metavar="SHA256",
                           help="After inspecting sheet/read views of both passes, attest to this proof_sha256 once")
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

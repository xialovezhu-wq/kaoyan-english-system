"""Compare the serial, four-worker and workflow commands on one fixed public tree."""
import hashlib
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time
from verify import PINS, git, prepare
import contextlib
import io
import textwrap

ORACLES = {"combined": (PINS["union"], "4785746518d1942e11d31d1ef09c574f100ebaff51372ba92186840168ef4b84", 398, 20)}


def evidence(output, scope):
    _, expected, py, node = ORACLES[scope]
    parts = re.split(r"(?m)^--- (\w+) ---\n", output)
    cases, titles, prompt = [], [], None
    for suite, block in zip(parts[1::2], parts[2::2], strict=True):
        if suite in ("pipeline", "reader", "intake"):
            rows = re.findall(r"(?m)^(?:test|runTest)\w* \(([^\n]+?)\) \.\.\. (ok|FAIL|ERROR|skipped[^\n]*)$", block)
            assert [str(len(rows))] == re.findall(r"(?m)^Ran (\d+) tests? in [0-9.]+s$", block)
            cases.extend([suite, name, status] for name, status in rows)
        elif suite == "node":
            counts = {k: int(v) for k, v in re.findall(r"(?m)^(?:#|ℹ) (tests|pass|fail|skipped|todo|cancelled) (\d+)$", block)}
            assert counts == {"tests":node,"pass":node,"fail":0,"skipped":0,"todo":0,"cancelled":0}
            titles = re.findall(r"(?m)^ok \d+ - (.+)$", block) or re.findall(r"(?m)^✔ (.+) \([\d.]+ms\)$", block)
        elif suite == "instructions":
            prompt = json.JSONDecoder().raw_decode(block.lstrip())[0]
            assert prompt["status"] == "PASS" and not prompt["failures"]
            assert prompt["formal_write_count"] == prompt["model_call_count"] == 0
        else:
            raise ValueError("Unexpected group")
    assert len(cases)==py and len(titles)==node and prompt
    assert len({c[1] for c in cases})==py and len(set(titles))==node
    payload = dict(python=sorted(cases),node=sorted(titles),instructions=prompt)
    actual=hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
    assert actual==expected, (scope, actual)
    return actual


def one_run(root, mode, pair, platform):
    with tempfile.TemporaryDirectory(prefix="arm-",dir=root) as tmp:
        src=Path(tmp)/"src"
        src.mkdir()
        git("checkout-index","--all","--prefix="+str(src)+os.sep)
        env=dict(PATH=os.environ["PATH"],HOME=tmp,TMPDIR=tmp,LANG="C.UTF-8",
                 PYTHONNOUSERSITE="1",PYTHONDONTWRITEBYTECODE="1",**platform)
        def local(*items):
            return subprocess.run(["git",*items],cwd=src,env=env,check=True,
                                  text=True,capture_output=True).stdout.strip()
        local("init","--quiet")
        local("add","--force","--",".")
        assert local("write-tree")==PINS["union"]
        local("-c","user.name=Synthetic","-c","user.email=synthetic@example.invalid",
              "commit","-q","-m","Isolated benchmark input")
        def pristine():
            assert not local("--no-optional-locks","status","--porcelain","--ignored","--untracked-files=all")
            assert local("rev-parse","HEAD^{tree}")==PINS["union"]
        pristine()
        cfg=(src/".github/workflows/public-tests.yml").read_text()
        assert cfg.count("        run: |\n")==1
        select=textwrap.dedent(cfg.split("        run: |\n")[1]).strip()
        assert select.endswith('exec python3 -B tests/run_public.py "\x24{args[@]}"')
        cmd=["python3","-B","tests/run_public.py","--workers","1" if mode=="serial" else "4"]
        if mode=="workflow":
            cmd=["bash","-x","-c",select]
        began=time.monotonic()
        result=subprocess.run(cmd,cwd=src,env=env,text=True,capture_output=True,timeout=180)
        elapsed=round(time.monotonic()-began,6)
        if result.returncode:
            print(result.stdout[-1000:],result.stderr[-800:])
        result.check_returncode()
        if mode=="workflow":
            command=[s for s in result.stderr.splitlines() if s.startswith("+ exec ")]
            assert command==["+ exec python3 -B tests/run_public.py --workers 4 --checked-cache"],command
        proof=evidence(result.stdout,"combined")
        pristine()
        print("RACE_ROW", pair, mode, elapsed, proof, flush=True)
        return elapsed


def run(blocks, platform):
    assert platform=={"RUNNER_ENVIRONMENT":"github-hosted","RUNNER_OS":"Linux"}
    with tempfile.TemporaryDirectory(prefix="public-phases-") as tmp:
        root=Path(tmp).resolve()
        os.environ["GIT_INDEX_FILE"]=str(root/"staging.index")
        with contextlib.redirect_stdout(io.StringIO()):
            assert prepare("combined")==PINS["union"]
        arms=["serial","regular","workflow"]
        samples={key:[] for key in arms}
        for i in range(blocks):
            for mode in arms[i:]+arms[:i]:
                samples[mode].append(one_run(root,mode,i+1,platform))
        print("RACE_COMPLETE", PINS["union"], json.dumps(samples,sort_keys=True),flush=True)


if __name__=="__main__":
    run(3,{key:os.environ[key] for key in ("RUNNER_ENVIRONMENT","RUNNER_OS")})

"""Run reader tests against the public code and a disposable, empty bank."""
import os
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


SKILL = Path(__file__).resolve().parents[1]
CHECKOUT = SKILL.parents[1]


def install_reader_fixture(test):
    temporary = Path(test.enterContext(TemporaryDirectory())).resolve()
    home = temporary / "home"
    home.mkdir()
    repo = temporary / "repo"
    test.enterContext(patch.dict(os.environ, {
        "HOME": str(home),
        "CODEX_HOME": str(home / ".codex"),
        "KAOYAN_ENGLISH_PROJECT_ROOT": str(repo),
        "KAOYAN_ENGLISH_ROOT": str(repo),
    }))
    # The renderer prepends paths during discovery. Keep those changes local to this test.
    test.enterContext(patch.object(sys, "path", [str(CHECKOUT), str(SKILL / "scripts"), *sys.path]))
    from english_pipeline.constants import MASTER_HEADER

    for marker in ("scripts/english_learning_pipeline.py", "english_pipeline/constants.py"):
        (repo / marker).parent.mkdir(parents=True)
        shutil.copyfile(CHECKOUT / marker, repo / marker)
    (repo / "bank").mkdir()
    (repo / "bank/master_bank.csv").write_text(",".join(MASTER_HEADER) + "\n", encoding="utf-8")
    return repo

"""Open the installed study dictionary and pronounce the exact clicked word."""

import json
import re
import subprocess


STUDY_WORD = re.compile(r"[A-Za-z][A-Za-z'-]{0,79}")
WORD_TOKEN = re.compile(r"[A-Za-z]+(?:['-][A-Za-z]+)*")


def words_in(text):
    return WORD_TOKEN.findall(text.replace("’", "'"))


def open_study_word(word):
    if not isinstance(word, str) or not STUDY_WORD.fullmatch(word):
        return False
    command = "print((selectionTranslator.studyWord(" + json.dumps(word) + ")))"
    try:
        result = subprocess.run(["/opt/homebrew/bin/hs", "-c", command], capture_output=True, text=True, timeout=4)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"

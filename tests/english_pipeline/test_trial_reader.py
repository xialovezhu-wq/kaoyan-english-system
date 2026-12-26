from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.agent_trial_reader import BYTES, PAGE, pages, read_page


class TrialReader(unittest.TestCase):
    def test_oversized_reads_preserve_every_requested_line_in_sequence(self):
        lines = [f"第{i}行 " + "a" * (i % 190) + "\n" for i in range(2300)]
        source = "".join(lines)
        for n in (1, 249, 250, 251, 300, 400, 2200, 10**16):
            with self.subTest(n=n):
                chunks = list(pages(source, 7, n))
                self.assertEqual("".join(chunk for _, _, chunk in chunks), "".join(lines[6:6+n]))
                self.assertTrue(all(len(chunk.encode()) <= BYTES and 1 <= hi - lo + 1 <= PAGE
                                    for lo, hi, chunk in chunks))
                self.assertEqual([lo for lo, _, _ in chunks[1:]], [hi+1 for _, hi, _ in chunks[:-1]])
        for value in (False, True, 0, -1, None):
            with self.assertRaises(ValueError):
                next(pages(source, 1, value))
        with self.assertRaises(ValueError):
            next(pages("a" * (BYTES + 1), 1, 1))

    def test_readback_is_indexed_and_cursors_continue_at_the_unread_suffix(self):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            f = root / "sample.py"
            f.write_bytes(b"test\n" * 300)
            metadata = {"bytes": f.stat().st_size, "sha256": sha256(f.read_bytes()).hexdigest()}
            index = {f.name: metadata}
            args = {"path": f.name, "lines": 400}
            a = read_page(root, index, args)
            b = read_page(root, index, {**args, "start": a["next"]})
            self.assertEqual(a["next"], 251)
            self.assertEqual(a["text"] + b["text"], f.read_text())
            self.assertIsNone(b["next"])
            for bad in ("other.py", "/outside", "../sample.py", ".git/index"):
                with self.assertRaises(ValueError):
                    read_page(root, index, {"path": bad})
            alias = root / "alias"
            alias.symlink_to(f)
            with self.assertRaises(ValueError):
                read_page(root, {"alias": metadata}, {"path": "alias"})
            f.write_bytes(b"test\n" * 301)
            with self.assertRaises(ValueError):
                read_page(root, index, args)

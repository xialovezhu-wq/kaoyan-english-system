"""Exercise both readers of the graph output inventory in a temporary repository."""
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import build_writing_vocabulary_relationship_graph as graph
from scripts import select_bbdc_foundation as selector


class GraphOutputTests(unittest.TestCase):
    def test_exact_output_inventory_and_records(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            summary = {"node_count": 1, "syllabus_verified_count": 0}
            files = {
                "NODES_PATH": '{"node_id":"A"}\n',
                "EDGES_PATH": "",
                "LOOKUP_PATH": '{"schema":"writing_vocab_relation_lookup_v1"}',
                "SUMMARY_PATH": json.dumps(summary),
                "WIKI_PATH": "Graph\n",
            }
            paths = {name: root / getattr(graph, name).relative_to(graph.ROOT)
                     for name in (*files, "MANIFEST_PATH")}
            outputs = {}
            for name, content in files.items():
                path = paths[name]
                path.parent.mkdir(parents=True, exist_ok=True)
                data = content.encode()
                path.write_bytes(data)
                outputs[path.relative_to(root).as_posix()] = {"sha256": sha256(data).hexdigest(), "bytes": len(data)}

            # Isolate the two inventory checks from corpus totals and the selector's final CLI call.
            with (
                patch.multiple(graph, ROOT=root, GRAPH_INPUTS=(), GRAPH_OPTIONAL_INPUTS=(),
                               FORMAL_ZERO_WRITE_GUARD=(), **paths),
                patch.object(graph, "validate_graph"),
                patch.object(graph, "verify_syllabus_nodes", create=True),
                patch("english_pipeline.writing_publication.verify_graph"),
            ):
                def check(records, valid=False):
                    manifest = {"inputs": [], "formal_zero_write_guard": {}, "counts": summary, "outputs": records}
                    paths["MANIFEST_PATH"].write_text(json.dumps(manifest), encoding="utf-8")
                    if valid:
                        self.assertEqual(graph.verify_only()["status"], "PASS")
                        self.assertEqual(selector.load_graph_runtime(root)[0]["status"], "loaded")
                    else:
                        with self.assertRaises(graph.GraphError):
                            graph.verify_only()
                        status, nodes, lookup = selector.load_graph_runtime(root)
                        self.assertEqual((status["status"], nodes, lookup), ("stale_or_invalid", {}, {}))

                for mask in product((False, True), repeat=len(outputs)):
                    with self.subTest(mask=mask):
                        check({k: outputs[k] for k, keep in zip(outputs, mask) if keep}, all(mask))
                for key, record in outputs.items():
                    for bad in (None, {**record, "sha256": "0" * 64},
                                {**record, "bytes": record["bytes"] + 1}, {**record, "bytes": False}):
                        with self.subTest(key=key, record=bad):
                            check({**outputs, key: bad})
                (root / "extra").write_bytes(b"")
                with self.subTest(extra=True):
                    check({**outputs, "extra": {"sha256": sha256(b"").hexdigest(), "bytes": 0}})
                for malformed in (None, [], "outputs"):
                    with self.subTest(malformed=malformed):
                        check(malformed)

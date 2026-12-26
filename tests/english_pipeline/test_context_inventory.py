"""Application examples and compiled interfaces stay available without project instructions."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from scripts.context_paths import LICENSE_FILE, inventory, is_instruction


class ContextInventory(unittest.TestCase):
    def test_nested_rule_files_are_distinct_from_data_fixtures(self):
        channels = {
            "AGENTS.md", "src/Agents.Override.MD", "dev/.cursor/rules/private/allow",
            ".cursor/rules/NOTICE.md", ".clinerules", ".github/prompts/scope.prompt.md",
            "reviewer/.claude/commands/demo.md", "reviewer/.agents/skills/demo/SKILL.md",
            "docs/design/review.rst", "lib/specs/contract.md", "component/README.md",
            ".github/agents/reader.agent.md", ".github/instructions/paths.instructions.md",
            "prompts/role.json", "prompts/hidden.yaml", "codex-skill-sources/test/evals/evals.json",
            "codex-skill-sources/test/agents/openai.yaml", "schema/reading.md", "tools/.cursorrules",
            "nested/.roo/rules/assistant", "nested/.clinerules/assistant", "scripts/role.prompt",
            "library/architecture.md", "tests/fixtures/AGENTS.md", "tests/fixtures/reader/Skill.md",
            "generic/evals/evals.json", "codex-skill-sources/demo/references/LICENSE-example.txt",
        }
        excluded = {
            "raw/articles/text.md", "tests/fixtures/input.md", "tests/english_pipeline/golden/text.md",
            "requirements/test.txt", "schema/payload.schema.json", ".github/workflows/agent.yml",
            "learning/note.md",
            "codex-skill-sources/reader/scripts/build.py", "codex-skill-sources/reader/assets/index.html",
        }
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for name in channels | excluded:
                item = root / name
                item.parent.mkdir(parents=True, exist_ok=True)
                item.write_text("x")
            self.assertEqual(set(dict(inventory(root))), channels)

    def test_linked_config_roots_and_subdirectories_are_reported_without_traversal(self):
        with TemporaryDirectory() as folder, TemporaryDirectory() as outside:
            root = Path(folder)
            Path(outside, "AGENTS.md").write_text("external")
            links = {"codex-skill-sources", "nested/.cursor/rules", ".agents/skills",
                     "a/.github/agents", "schema/agent.md", "nested/docs"}
            for name in links:
                link = root / name
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(Path(outside, "AGENTS.md") if name.endswith(".md") else outside)
            self.assertEqual(set(dict(inventory(root))), links)

    def test_public_index_blocks_ignored_data_even_when_force_added(self):
        from scripts.verify_gpt56_prompt_stack import tracked_violations
        with TemporaryDirectory() as folder:
            root = Path(folder)
            subprocess.run(["git", "init", "-q", "--template="], cwd=root, check=True)
            (root / ".gitignore").write_bytes((Path(__file__).resolve().parents[2] / ".gitignore").read_bytes())
            subprocess.run(["git", "add", ".gitignore"], cwd=root, check=True)
            self.assertEqual(tracked_violations(root), [])
            for name in ("raw/sample.json", "examples/nested/bank/input.csv", "scripts/nested/fixture.db",
                         "examples/nested/.env", "assets/english/personal-data.txt"):
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("synthetic")
            (root / "scripts/link.py").symlink_to(root / ".gitignore")
            subprocess.run(["git", "add", "-f", "."], cwd=root, check=True)
            problems = tracked_violations(root)
            self.assertEqual(len(problems), 6)
            self.assertEqual(sum("non-regular" in item for item in problems), 1)

    def test_only_the_exact_shipped_license_is_exempt(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            file = root / LICENSE_FILE
            file.parent.mkdir(parents=True)
            file.write_bytes((Path(__file__).resolve().parents[2] / LICENSE_FILE).read_bytes())
            self.assertEqual(list(inventory(root)), [])
            file.write_bytes(file.read_bytes() + b"\nNew instruction")
            self.assertEqual(set(dict(inventory(root))), {LICENSE_FILE})

    def test_discovery_distinguishes_layout_from_consumable_source(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "empty.md").touch()
            self.assertEqual(list(inventory(root)), [])
            (root / "empty.md").write_text("read me")
            self.assertEqual(set(dict(inventory(root))), {"empty.md"})
            self.assertTrue(is_instruction(Path("engine/CLAUDE.local.md")))
            self.assertFalse(is_instruction(Path("schema/v1.schema.json")))

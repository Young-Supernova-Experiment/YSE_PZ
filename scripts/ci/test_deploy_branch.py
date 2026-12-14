"""Exercise the inline deployment guard in disposable Git checkouts with synthetic data."""

import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest


class DeployBranchTests(unittest.TestCase):
    def test_guard_precedes_fetch_and_reset(self):
        workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/deploy.yml").read_text()
        start = workflow.index("active_ref=")
        fetch = workflow.index("git fetch origin")
        self.assertLess(start, fetch)
        self.assertLess(fetch, workflow.index('git reset --hard "origin/$DEPLOY_BRANCH"'))
        self.assertIn("DEPLOY_BRANCH: ${{ steps.target.outputs.branch }}", workflow[:start])
        guard = textwrap.dedent(workflow[workflow.rfind("\n", 0, start):fetch])
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                subprocess.run(["git", *args], cwd=directory, check=True, capture_output=True)

            git("init")
            git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit", "--allow-empty", "-m", "test")
            for target in ("develop", "experimental"):
                for current in ("develop", "experimental", "master", None):
                    with self.subTest(target=target, current=current):
                        if current:
                            git("checkout", "-B", current)
                        else:
                            git("checkout", "--detach")
                        result = subprocess.run(
                            ["bash", "-e", "-c", guard], cwd=directory,
                            env=dict(os.environ, DEPLOY_BRANCH=target), capture_output=True, text=True,
                        )
                        self.assertEqual(result.returncode, 0 if current == target else 1)
                        if current != target:
                            self.assertIn(current or "detached HEAD", result.stdout)
                            self.assertIn("ziggy-runbook.md", result.stdout)

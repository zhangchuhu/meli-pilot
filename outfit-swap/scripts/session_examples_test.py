"""Execute published offline examples through the real protocol validators."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class SessionExamplesTest(unittest.TestCase):
    def test_published_examples_validate_and_preserve_reference_order(self):
        # A stale/missing field, wrong ranking, bad digest, or invented capability
        # in a published fixture must fail at the same runtime boundary as a run.
        result = subprocess.run(
            [sys.executable, str(ROOT / 'references/examples/validate.py')],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary, {
            'selection_order': ['attachment-source-2', 'attachment-source-1'],
            'inventory_reads': 2, 'inventory_adjudications': 1,
            'ordinary_early_accept': True, 'infographic_early_accept': True,
            'comparison_selected': 'candidate_1',
            'unknown_capacity_total10': 'allowed',
            'unknown_capacity_total11': 'rejected',
            'openclaw_unavailable': 'capability_missing',
            'external_calls': 0,
        })

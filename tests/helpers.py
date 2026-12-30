"""Shared test helpers."""

from __future__ import annotations

import shutil
import tempfile
import textwrap
import unittest
from pathlib import Path
from typing import Dict

from mvgen import yamlio
from mvgen.core import Project

FIXTURES = Path(__file__).parent / "fixtures" / "healthcare"


class TempProjectCase(unittest.TestCase):
    """Builds small throwaway spec trees under a temp dir."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mvgen-test-")).resolve()
        self.root = self.tmp / "models"
        self.out = self.tmp / "out"
        self.root.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, files: Dict[str, str]) -> None:
        for rel, text in files.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(textwrap.dedent(text).lstrip())

    def view(self, rel: str) -> dict:
        """Build one metric view spec and return its body."""
        return Project(self.root).build_view(self.root / rel).body

    @staticmethod
    def measures(body: dict) -> Dict[str, dict]:
        return {m["name"]: m for m in body.get("measures", [])}

    @staticmethod
    def dimensions(body: dict) -> Dict[str, dict]:
        return {d["name"]: d for d in body.get("dimensions", [])}

    @staticmethod
    def load_generated(path: Path) -> dict:
        return yamlio.load(path.read_text())


# Small common library reused by many tests.
COMMON = {
    "common/stats.yml": """
        measures:
          - name: total
            expr: SUM(VAR)
            comment: Sum of the column
          - name: average
            expr: AVG(VAR)
          - name: flag_rate
            expr: AVG(CASE WHEN VAR THEN 1.0 ELSE 0.0 END)
          - name: row_count
            expr: COUNT(1)
          - name: ratio
            expr: SUM(VAR_NUM) / NULLIF(SUM(VAR_DEN), 0)
    """,
    "common/time.yml": """
        dimensions:
          - name: event_date
            expr: DATE(VAR)
          - name: event_month
            expr: DATE_TRUNC('MONTH', VAR)
    """,
    "common/patients.yml": """
        measures:
          - name: patient_count
            expr: COUNT(DISTINCT VAR)
            defaults: {VAR: patient_id}
    """,
}

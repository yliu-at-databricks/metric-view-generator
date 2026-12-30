"""Rendering, output sync (--check / --clean) and the CLI."""

import contextlib
import io
import unittest

from mvgen.cli import main
from mvgen.generate import GENERATED_MARKER, generate

from .helpers import COMMON, TempProjectCase

VIEWS = {
    "er/flow.yml": """
        version: 1.1
        source: hls.er.visits
        joins: [{name: p, source: hls.ref.patients, "on": source.pid = p.pid}]
        imports:
          - {from: common/stats.yml, measures: [{name: total, as: charges, column: charge_amt}]}
    """,
    "lab/tat.yml": """
        version: 1.1
        name: lab_turnaround
        source: hls.lab.orders
        imports: [{from: common/stats.yml, measures: [row_count]}]
    """,
}


class GenerateTest(TempProjectCase):
    def setUp(self):
        super().setUp()
        self.write({**COMMON, **VIEWS})

    def run_cli(self, *args):
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = main(["--root", str(self.root), "--out", str(self.out), *map(str, args)])
        return code, out.getvalue(), err.getvalue()

    def test_writes_one_file_per_metric_view_mirroring_folders(self):
        result = generate(self.root, self.out)
        self.assertTrue(result.ok, result.errors)
        files = sorted(p.relative_to(self.out).as_posix() for p in self.out.rglob("*.yaml"))
        # definitions files produce no output; `name:` sets the file name
        self.assertEqual(files, ["er/flow.yaml", "lab/lab_turnaround.yaml"])

    def test_every_file_starts_with_do_not_edit_header(self):
        generate(self.root, self.out)
        for p in self.out.rglob("*.yaml"):
            lines = p.read_text().splitlines()
            self.assertTrue(lines[0].startswith("# ===="), p)
            self.assertEqual(lines[1], f"# {GENERATED_MARKER}")
            self.assertEqual(GENERATED_MARKER, "Generated content, please do not edit.")
            self.assertIn("# Source spec: er/flow.yml" if p.stem == "flow" else "lab/tat.yml", lines[2])

    def test_output_is_valid_metric_view_yaml(self):
        generate(self.root, self.out)
        body = self.load_generated(self.out / "er/flow.yaml")
        self.assertEqual(body["version"], 1.1)
        self.assertEqual(body["source"], "hls.er.visits")
        self.assertEqual(body["joins"][0]["on"], "source.pid = p.pid")
        self.assertEqual(body["measures"][0]["expr"], "SUM(charge_amt)")
        self.assertIn(
            '\njoins: [{name: p, source: hls.ref.patients, "on": source.pid = p.pid}]\n',
            (self.out / "er/flow.yaml").read_text(),
        )

    def test_multiline_expressions_use_block_style(self):
        self.write({"m.yml": """
            version: 1.1
            source: t
            measures:
              - name: tiered
                expr: |
                  SUM(CASE
                    WHEN amt > 100 THEN 1
                    ELSE 0
                  END)
        """})
        generate(self.root, self.out)
        self.assertIn("expr: |\n      SUM(CASE\n        WHEN", (self.out / "m.yaml").read_text())

    def test_output_is_deterministic(self):
        generate(self.root, self.out)
        first = {p: p.read_text() for p in self.out.rglob("*.yaml")}
        result = generate(self.root, self.out)
        self.assertEqual(result.written, [])
        self.assertEqual(len(result.unchanged), 2)
        self.assertEqual(first, {p: p.read_text() for p in self.out.rglob("*.yaml")})

    def test_check_passes_when_up_to_date_and_fails_on_drift(self):
        generate(self.root, self.out)
        self.assertTrue(generate(self.root, self.out, check=True).ok)

        target = self.out / "er/flow.yaml"
        target.write_text(target.read_text().replace("charge_amt", "hand_edit"))
        result = generate(self.root, self.out, check=True)
        self.assertFalse(result.ok)
        self.assertEqual(result.out_of_date, [target])
        self.assertIn("hand_edit", target.read_text(), "check mode must not write")

    def test_check_fails_when_spec_changes_but_output_was_not_regenerated(self):
        generate(self.root, self.out)
        self.write({"er/flow.yml": VIEWS["er/flow.yml"].replace("charge_amt", "net_amt")})
        self.assertFalse(generate(self.root, self.out, check=True).ok)

    def test_stale_generated_files_are_reported_and_cleaned(self):
        generate(self.root, self.out)
        (self.root / "lab/tat.yml").unlink()
        stale = self.out / "lab/lab_turnaround.yaml"

        self.assertEqual(generate(self.root, self.out).stale, [stale])
        self.assertTrue(stale.exists(), "stale files are kept unless --clean")
        self.assertFalse(generate(self.root, self.out, check=True).ok)

        result = generate(self.root, self.out, clean=True)
        self.assertEqual(result.removed, [stale])
        self.assertFalse(stale.exists())

    def test_clean_never_deletes_hand_written_files(self):
        generate(self.root, self.out)
        manual = self.out / "manual.yaml"
        manual.write_text("version: 1.1\n")
        generate(self.root, self.out, clean=True)
        self.assertTrue(manual.exists())

    def test_refuses_to_overwrite_hand_written_file(self):
        (self.out / "er").mkdir(parents=True)
        (self.out / "er/flow.yaml").write_text("version: 1.1\n")
        result = generate(self.root, self.out)
        self.assertTrue(any("hand-written" in e for e in result.errors))

    def test_nothing_is_written_when_any_spec_fails(self):
        self.write({"bad.yml": "kind: metric_view\nsource: t\nimports: [{from: common/stats.yml, measures: [total]}]\n"})
        result = generate(self.root, self.out)
        self.assertEqual(len(result.errors), 1)
        self.assertFalse(self.out.exists())

    def test_broken_unused_definitions_file_fails_the_build(self):
        self.write({"common/broken.yml": "kind: definitions\nmeasures: [{name: x}]\n"})
        result = generate(self.root, self.out)
        self.assertTrue(any("'expr' is required" in e for e in result.errors))

    def test_duplicate_output_paths_are_rejected(self):
        self.write({"lab/other.yml": "kind: metric_view\nname: lab_turnaround\nsource: t\nmeasures: [{name: c, expr: COUNT(1)}]\n"})
        result = generate(self.root, self.out)
        self.assertTrue(any("is also produced by" in e for e in result.errors))

    def test_single_spec_to_target_file(self):
        target = self.tmp / "artifacts" / "flow.yaml"
        result = generate(self.root, target, specs=[self.root / "er/flow.yml"])
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.written, [target.resolve()])
        self.assertIn(GENERATED_MARKER, target.read_text())

    def test_output_dir_inside_root_is_not_read_as_specs(self):
        out = self.root / "generated"
        generate(self.root, out)
        result = generate(self.root, out)
        self.assertTrue(result.ok, result.errors)

    # -- CLI ---------------------------------------------------------------- #
    def test_cli_generate_and_check(self):
        code, out, _ = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("2 written", out)
        self.assertEqual(self.run_cli("--check")[0], 0)

        (self.out / "er/flow.yaml").write_text(f"# {GENERATED_MARKER}\nchanged\n")
        code, _, err = self.run_cli("--check")
        self.assertEqual(code, 1)
        self.assertIn("out of date", err)

    def test_cli_reports_errors_with_exit_code_1(self):
        self.write({"bad.yml": "kind: metric_view\nsource: t\nimports: [{from: missing.yml, measures: [x]}]\n"})
        code, _, err = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("imported file not found: missing.yml", err)


if __name__ == "__main__":
    unittest.main()

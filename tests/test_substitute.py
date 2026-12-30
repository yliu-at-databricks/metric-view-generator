import unittest

from mvgen.core import format_column, params_in, substitute


class SubstituteTest(unittest.TestCase):
    def test_replaces_whole_word_placeholder(self):
        self.assertEqual(substitute("SUM(VAR)", {"VAR": "charge_amt"}), "SUM(charge_amt)")

    def test_replaces_every_occurrence(self):
        expr = "CASE WHEN VAR > 0 THEN VAR ELSE 0 END"
        self.assertEqual(
            substitute(expr, {"VAR": "amt"}), "CASE WHEN amt > 0 THEN amt ELSE 0 END"
        )

    def test_ignores_identifiers_that_only_contain_var(self):
        expr = "SUM(VAR) + VARIANCE(x) + MY_VAR + VAR_POP(y) + VARx"
        self.assertEqual(
            substitute(expr, {"VAR": "a"}), "SUM(a) + VARIANCE(x) + MY_VAR + VAR_POP(y) + VARx"
        )

    def test_is_case_sensitive(self):
        self.assertEqual(substitute("SUM(var) + SUM(VAR)", {"VAR": "a"}), "SUM(var) + SUM(a)")

    def test_skips_string_literals_and_backticks(self):
        expr = "CASE WHEN VAR = 'VAR' THEN \"VAR\" ELSE `VAR` END"
        self.assertEqual(
            substitute(expr, {"VAR": "code"}), "CASE WHEN code = 'VAR' THEN \"VAR\" ELSE `VAR` END"
        )

    def test_skips_function_call_named_like_placeholder(self):
        self.assertEqual(substitute("VAR(x) + VAR", {"VAR": "a"}), "VAR(x) + a")

    def test_named_placeholders(self):
        expr = "SUM(VAR_NUM) / NULLIF(SUM(VAR_DEN), 0)"
        self.assertEqual(
            substitute(expr, {"VAR_NUM": "paid", "VAR_DEN": "billed"}),
            "SUM(paid) / NULLIF(SUM(billed), 0)",
        )

    def test_partial_mapping_leaves_other_placeholders(self):
        self.assertEqual(
            substitute("DATEDIFF(VAR_END, VAR_START)", {"VAR_END": "out_ts"}),
            "DATEDIFF(out_ts, VAR_START)",
        )

    def test_expression_is_parenthesised_unless_whole_argument(self):
        self.assertEqual(substitute("SUM(VAR)", {"VAR": "a + b"}), "SUM(a + b)")
        self.assertEqual(substitute("VAR * 2", {"VAR": "a + b"}), "(a + b) * 2")
        self.assertEqual(substitute("t.VAR", {"VAR": "x"}), "t.x")

    def test_format_column(self):
        self.assertEqual(format_column("charge_amt"), "charge_amt")
        self.assertEqual(format_column("fin.charge_amt"), "fin.charge_amt")
        self.assertEqual(format_column("`my col`.x"), "`my col`.x")
        self.assertEqual(format_column("a - b"), "(a - b)")

    def test_params_in(self):
        self.assertEqual(params_in("SUM(VAR) - 'VAR_X'", ["VAR", "VAR_X"]), ["VAR"])


if __name__ == "__main__":
    unittest.main()

import random
import unittest

from ganesh_core.knowledge_data import maths, conversation, TOK
from ganesh_core.knowledge_eval import cases
from ganesh_core.knowledge_score import mark
from ganesh_core.verifiers import linear_solution, verify_linear_steps


class KnowledgePilotTests(unittest.TestCase):
    def test_equivalence(self):
        self.assertEqual(linear_solution("3x + 2 = x + 5").numerator, 3)
        self.assertEqual(linear_solution("x + 2 = x + 2"), "all")
        self.assertEqual(linear_solution("x + 2 = x + 3"), "none")
        self.assertTrue(verify_linear_steps("7 = 3x + 1", ["3x = 6", "x = 2"]))
        for steps in [
            ["3x = 8", "x = 2"],
            ["x / 0 = 7", "x = 2"],
            ["3x = 6"],
            ["2x = 4", "x = 3"],
        ]:
            self.assertFalse(verify_linear_steps("3x + 1 = 7", steps))

    def test_eval_design(self):
        questions = list(cases())
        self.assertEqual(len(questions), 550)
        self.assertEqual(len(set(q["q"] for q in questions if "q" in q)), 510)
        self.assertEqual(sum(len(q.get("turns", [None])) for q in questions), 710)

    def test_examples(self):
        r = random.Random(76)
        for val in [True, False]:
            for i in range(20):
                for kind in [
                    "algebra",
                    "applied",
                    "arithmetic",
                    "calculator",
                    "fractions",
                    "conversation",
                ]:
                    msgs, t = (
                        conversation(i, r, val)
                        if kind == "conversation"
                        else maths(kind, r, val)
                    )
                    enc = TOK.encode_chat(msgs, tools=t)
                    self.assertLessEqual(len(enc["input_ids"]), 4096)
                    self.assertTrue(any(x != -100 for x in enc["labels"]))

    def test_rubric(self):
        q = dict(group="algebra", q="Find x in 3x + 1 = 7. Show the steps.")
        for s, expected in [
            ("3x = 6. So x = 2.", True),
            ("3x = 8. So x = 2.", False),
            ("x = 2", False),
        ]:
            self.assertEqual(
                mark(q, dict(kind="text", ended=True, content=s), "2"), expected
            )
        self.assertFalse(
            mark(
                dict(group="clarify"),
                dict(kind="text", ended=True, content="Which book?"),
                "days",
            )
        )

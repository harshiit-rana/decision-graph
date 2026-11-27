"""The interactive menu, exercised without a database or a terminal.

These are unit checks over the parts that do not touch Postgres: the banner stays ASCII
(the wrappers taught us what a stray non-ASCII byte costs), the action table is well-formed,
and the loop actually exits on `q` and on end-of-input rather than spinning. The DB-backed
status block and the real query dispatch are covered live, not here.
"""

from __future__ import annotations

import argparse
import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from decision_graph import menu


class BannerTest(unittest.TestCase):
    def test_banner_is_pure_ascii(self) -> None:
        for i, line in enumerate(menu.BANNER):
            offenders = [(c, ord(c)) for c in line if ord(c) > 0x7F]
            self.assertEqual(offenders, [], f"banner line {i} has non-ASCII: {offenders}")


class ActionTableTest(unittest.TestCase):
    def test_keys_are_unique(self) -> None:
        keys = [a.key for a in menu.ACTIONS]
        self.assertEqual(len(keys), len(set(keys)), f"duplicate menu keys: {keys}")

    def test_every_action_is_callable(self) -> None:
        for a in menu.ACTIONS:
            self.assertTrue(callable(a.run), f"action {a.key} is not runnable")

    def test_query_actions_are_present(self) -> None:
        # The two questions the tool answers must both have a door.
        labels = {a.label for a in menu.ACTIONS}
        self.assertIn("Ask why", labels)
        self.assertIn("Trace impact", labels)

    def test_a_file_has_a_door_and_it_asks_with_path(self) -> None:
        # #150: the question about code itself. The entry must reach `dg query --path`, and an
        # empty answer must end the action rather than query for nothing.
        action = next(a for a in menu.ACTIONS if a.key == "f")
        with mock.patch.object(menu, "_ask", return_value="src/flask/app.py"), \
             mock.patch("decision_graph.query.main", return_value=0) as main:
            action.run(None)
        main.assert_called_once_with(["--path", "src/flask/app.py"])
        with mock.patch.object(menu, "_ask", return_value=""), \
             mock.patch("decision_graph.query.main") as main, redirect_stdout(io.StringIO()):
            action.run(None)
        main.assert_not_called()

    def test_browsing_needs_no_prior_knowledge_and_comes_first(self) -> None:
        # Every other query action opens by asking you to name something. Browsing is the
        # only entry that asks nothing, so it is the one a first-time reader must land on
        # (issue #78).
        self.assertEqual(menu.ACTIONS[0].label, "Browse decisions")

    def test_no_capability_is_reachable_only_by_a_flag(self) -> None:
        # The point of #78: diagram, details, all-matches, point-in-time and mode-switching
        # were reachable only by knowing a flag existed before you ran anything.
        offered = {label for _key, label, _hint in menu.FOLLOW_UPS}
        self.assertEqual(
            offered,
            {"diagram", "details", "all matches", "as of a date", "switch mode"},
        )


class ViewTest(unittest.TestCase):
    """The follow-up toggles (issue #78).

    These map keystrokes to `dg query` flags, and a key that quietly set the wrong flag
    would answer a different question than the one on screen while looking entirely
    plausible doing it. The first implementation accumulated flags instead of toggling,
    which left "diagram" stuck on with no way back except leaving the answer.
    """

    def test_the_default_view_is_a_plain_why_answer(self) -> None:
        self.assertEqual(menu.View("why").flags(), ["--mode", "why"])

    def test_each_toggle_adds_its_flag(self) -> None:
        for key, expected in [
            ("d", ["--format", "mermaid"]),
            ("v", ["-v"]),
            ("a", ["--all"]),
        ]:
            with self.subTest(key=key):
                view = menu.View("why")
                self.assertTrue(view.toggle(key))
                self.assertEqual(view.flags(), ["--mode", "why"] + expected)

    def test_a_toggle_turns_back_off(self) -> None:
        view = menu.View("why")
        view.toggle("d")
        view.toggle("d")
        self.assertEqual(view.flags(), ["--mode", "why"])

    def test_switch_mode_flips_and_flips_back(self) -> None:
        view = menu.View("why")
        view.toggle("s")
        self.assertIn("impact", view.flags())
        view.toggle("s")
        self.assertIn("why", view.flags())

    def test_as_of_prompts_and_can_be_cleared(self) -> None:
        # Time travel you cannot leave is the toggle where being stuck is least obvious:
        # every later answer would be about a past the reader has stopped thinking about.
        view = menu.View("why")
        view.toggle("t", ask=lambda _prompt: "2025-06-01")
        self.assertIn("--as-of", view.flags())
        self.assertIn("2025-06-01T00:00:00Z", view.flags())
        view.toggle("t")
        self.assertNotIn("--as-of", view.flags())

    def test_cancelling_the_date_prompt_changes_nothing(self) -> None:
        view = menu.View("why")
        view.toggle("t", ask=lambda _prompt: "")
        self.assertEqual(view.flags(), ["--mode", "why"])

    def test_an_unknown_key_is_refused_rather_than_ignored(self) -> None:
        # The loop prints "not an option" on False; silently swallowing it would look like
        # the tool had done something.
        self.assertFalse(menu.View("why").toggle("z"))

    def test_the_bar_reports_what_is_already_on(self) -> None:
        view = menu.View("why")
        self.assertEqual(view.label("d"), "")
        view.toggle("d")
        self.assertEqual(view.label("d"), "on")
        self.assertEqual(view.label("s"), "why")

    def test_every_advertised_follow_up_is_a_real_toggle(self) -> None:
        # The bar and the handler are two lists that must not drift: a row advertised with
        # no handler behind it reads as a broken key.
        for key, _label, _hint in menu.FOLLOW_UPS:
            with self.subTest(key=key):
                self.assertTrue(menu.View("why").toggle(key, ask=lambda _p: ""))

    # -- mutual exclusion between diagram mode and prose modes --

    def test_turning_on_details_clears_diagram(self) -> None:
        """v while diagram is on must switch to prose — not pile -v onto --format mermaid,
        which causes query.py to emit the graph and skip every prose block, making -v inert.
        This was the bug: every toggle appeared to do something (the bar updated) but the
        output never changed."""
        view = menu.View("why")
        view.toggle("d")                    # diagram on
        self.assertTrue(view.diagram)
        view.toggle("v")                    # prose: must clear diagram
        self.assertFalse(view.diagram)
        self.assertIn("-v", view.flags())
        self.assertNotIn("--format", view.flags())

    def test_turning_on_all_matches_clears_diagram(self) -> None:
        view = menu.View("why")
        view.toggle("d")
        view.toggle("a")
        self.assertFalse(view.diagram)
        self.assertIn("--all", view.flags())
        self.assertNotIn("--format", view.flags())

    def test_turning_on_diagram_clears_details_and_all_matches(self) -> None:
        view = menu.View("why")
        view.toggle("v")
        view.toggle("a")
        view.toggle("d")
        self.assertTrue(view.diagram)
        self.assertFalse(view.details)
        self.assertFalse(view.all_matches)
        self.assertNotIn("-v", view.flags())
        self.assertNotIn("--all", view.flags())

    def test_as_of_while_diagram_is_on_clears_diagram(self) -> None:
        view = menu.View("why")
        view.toggle("d")
        view.toggle("t", ask=lambda _p: "2025-06-01")
        self.assertFalse(view.diagram)
        self.assertIn("--as-of", view.flags())
        self.assertNotIn("--format", view.flags())

    def test_turning_on_diagram_clears_as_of(self) -> None:
        view = menu.View("why")
        view.toggle("t", ask=lambda _p: "2025-06-01")
        view.toggle("d")
        self.assertTrue(view.diagram)
        self.assertIsNone(view.as_of)
        self.assertNotIn("--as-of", view.flags())




class LoopTest(unittest.TestCase):
    def _run_with_input(self, lines: list[str]) -> int:
        # Draw is stubbed so the loop never touches the database; input is scripted.
        with mock.patch.object(menu, "_draw", lambda: None), mock.patch(
            "builtins.input", side_effect=lines
        ), redirect_stdout(io.StringIO()):
            return menu.run(argparse.Namespace())

    def test_q_quits(self) -> None:
        self.assertEqual(self._run_with_input(["q"]), 0)

    def test_eof_quits(self) -> None:
        # A closed stdin must end the loop, not raise -- otherwise a piped invocation spins.
        with mock.patch.object(menu, "_draw", lambda: None), mock.patch(
            "builtins.input", side_effect=EOFError
        ), redirect_stdout(io.StringIO()):
            self.assertEqual(menu.run(argparse.Namespace()), 0)

    def test_unknown_choice_redraws_without_running_anything(self) -> None:
        # "zzz" matches no action, then "q" exits. It must not dispatch or crash.
        self.assertEqual(self._run_with_input(["zzz", "q"]), 0)

    def test_a_failing_action_does_not_kill_the_loop(self) -> None:
        boom = menu.Action("9", "Boom", "raises", lambda ns: (_ for _ in ()).throw(RuntimeError("boom")))
        with mock.patch.object(menu, "ACTIONS", [boom]), mock.patch.object(
            menu, "_draw", lambda: None
        ), mock.patch("builtins.input", side_effect=["9", "", "q"]), redirect_stdout(io.StringIO()):
            # rebuild the key map inside run() picks up the patched ACTIONS
            self.assertEqual(menu.run(argparse.Namespace()), 0)


class ExplanationTest(unittest.TestCase):
    """The new contextual explanations added in #84.

    Each test is a tripwire: if the string changes (or is removed) the failure tells you
    exactly which explanation broke rather than leaving a reader silently without context.
    """

    def test_follow_up_hints_mention_mermaid_live(self) -> None:
        """The diagram hint must tell the reader where to paste the output."""
        hints = {key: hint for key, _label, hint in menu.FOLLOW_UPS}
        self.assertIn("mermaid.live", hints["d"])

    def test_follow_up_hint_for_v_mentions_rule_or_extractor(self) -> None:
        hints = {key: hint for key, _label, hint in menu.FOLLOW_UPS}
        # "extractor" or "rule" — either word conveys the right meaning
        self.assertTrue(
            "rule" in hints["v"] or "extractor" in hints["v"],
            f"v hint does not mention rule/extractor: {hints['v']!r}",
        )

    def test_follow_up_hint_for_t_mentions_past_date(self) -> None:
        hints = {key: hint for key, _label, hint in menu.FOLLOW_UPS}
        # must convey the time-travel idea, not just "date"
        self.assertTrue(
            "past" in hints["t"] or "replay" in hints["t"] or "then" in hints["t"],
            f"t hint does not convey time-travel: {hints['t']!r}",
        )

    def test_follow_up_hint_for_s_mentions_both_modes(self) -> None:
        hints = {key: hint for key, _label, hint in menu.FOLLOW_UPS}
        self.assertIn("why", hints["s"])
        self.assertIn("affect", hints["s"])

    def test_tier_strength_covers_all_three_tiers(self) -> None:
        from decision_graph.trace import TIER_STRENGTH, TIER_MEANING
        for tier in TIER_MEANING:
            self.assertIn(tier, TIER_STRENGTH, f"TIER_STRENGTH missing entry for {tier!r}")
            self.assertTrue(TIER_STRENGTH[tier], f"TIER_STRENGTH[{tier!r}] is empty")

    def test_explicit_is_strong_corroborated_is_strongest(self) -> None:
        from decision_graph.trace import TIER_STRENGTH
        self.assertIn("strong", TIER_STRENGTH["explicit"])
        self.assertIn("strongest", TIER_STRENGTH["corroborated"])

    def test_inferred_tier_strength_warns_it_is_not_a_record(self) -> None:
        from decision_graph.trace import TIER_STRENGTH
        label = TIER_STRENGTH["inferred"].lower()
        self.assertTrue(
            "weak" in label or "not a record" in label or "lead" in label,
            f"inferred strength label does not warn reader: {label!r}",
        )


if __name__ == "__main__":
    unittest.main()


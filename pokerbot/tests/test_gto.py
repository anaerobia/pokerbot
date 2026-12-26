"""Tests for the solver, the blueprint file and GTOBot."""

import dataclasses
import itertools
import random
import tempfile
import unittest
from pathlib import Path

from pokerbot.bots import GTOBot, RandomBot
from pokerbot.cards import parse_cards
from pokerbot.engine import CallAction, FoldAction, RaiseAction, play_hand, run_match
from pokerbot.gto import blueprint
from pokerbot.gto.abstraction import (ALL_IN, BIG_BLIND, BUTTON, CALL, FOLD, HALF_POT, POT,
                                      BettingNode, CardAbstraction, Deal, RawDeal, build_tree,
                                      decision_nodes, find_cutoffs, translate_raise)
from pokerbot.gto.mccfr import Solver, best_response_value, play_out


def kuhn_tree() -> BettingNode:
    """Kuhn poker (docs chapter 5.2) with the solver's own node type."""
    def terminal(value, showdown):
        node = BettingNode(0, BUTTON, (1, 1))
        node.value, node.showdown = value, showdown
        return node

    def decision(player, *children):
        node = BettingNode(0, player, (1, 1))
        node.children = children
        node.actions = ("pass", "bet")
        return node

    facing_bet = decision(BIG_BLIND, terminal(1, False), terminal(2, True))
    bet_after_pass = decision(BUTTON, terminal(-1, False), terminal(2, True))
    return decision(BUTTON, decision(BIG_BLIND, terminal(1, True), bet_after_pass), facing_bet)


KUHN_DEALS = [Deal(((a,), (b,)), 1 if a > b else -1) for a, b in itertools.permutations(range(3), 2)]


class SolverTests(unittest.TestCase):
    def test_solves_kuhn_poker(self):
        root = kuhn_tree()
        solver = Solver(root, buckets=3, seed=1)
        solver.train(KUHN_DEALS, 60_000)
        strategy = solver.average_strategy()
        results = play_out(root, strategy, strategy, KUHN_DEALS * 20_000, random.Random(2))
        self.assertAlmostEqual(sum(results) / len(results), -1 / 18, delta=0.02)
        first, after_pass, _, facing_bet = strategy
        self.assertAlmostEqual(first[1][1], 0, delta=0.05)             # never bets the Q
        self.assertAlmostEqual(first[2][1], 3 * first[0][1], delta=0.1)
        self.assertAlmostEqual(after_pass[0][1], 1 / 3, delta=0.06)    # bluffs the J
        self.assertAlmostEqual(facing_bet[1][1], 1 / 3, delta=0.06)    # calls with the Q

    def test_best_response_finds_leaks(self):
        root = kuhn_tree()
        always_pass = [[[1.0, 0.0]] * 3 for _ in decision_nodes(root)]
        gain = best_response_value(root, always_pass, 3, BUTTON, KUHN_DEALS,
                                   KUHN_DEALS * 100, 5000)
        self.assertEqual(sum(gain) / len(gain), 1)      # bet everything, win every ante

        solver = Solver(root, buckets=3, seed=1)
        solver.train(KUHN_DEALS, 60_000)
        solution = solver.average_strategy()
        total = 0.0
        for seat in (BUTTON, BIG_BLIND):
            gain = best_response_value(kuhn_tree(), solution, 3, seat, KUHN_DEALS,
                                       KUHN_DEALS * 20_000, 20_000)
            total += sum(gain) / len(gain)
        self.assertAlmostEqual(total, 0, delta=0.04)    # nothing left to exploit


class AbstractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = build_tree()

    def test_betting_tree(self):
        self.assertEqual(self.root.actions, (FOLD, CALL, HALF_POT, POT, ALL_IN))
        self.assertEqual([c.committed for c in self.root.children[2:]], [(4, 2), (6, 2), (200, 2)])
        self.assertEqual(self.root.children[0].value, -1)
        limped = self.root.children[1]
        self.assertEqual((limped.player, limped.street), (BIG_BLIND, 0))  # the big blind may raise
        flop = limped.children[0]
        self.assertEqual((flop.player, flop.street, flop.committed), (BIG_BLIND, 1, (2, 2)))
        shoved = self.root.children[-1]
        self.assertEqual(shoved.actions, (FOLD, CALL))
        self.assertTrue(shoved.children[1].showdown)
        self.assertEqual(shoved.children[1].value, 200)

    def test_bucket_shares(self):
        raw = [RawDeal(((i / 1000,) * 4, (i / 1000,) * 4), 0) for i in range(1000)]
        cards = CardAbstraction({}, find_cutoffs(raw))
        counts = [0] * 5
        for i in range(1000):
            counts[cards.bucket_of(2, i / 1000)] += 1
        self.assertEqual(counts, [350, 300, 200, 100, 50])
        self.assertAlmostEqual(cards.rank_in_bucket(2, 0.8), 0.75, delta=0.02)  # 0.65 to 0.85
        few = CardAbstraction({"AA": 0.85, "KK": 0.82, "AKs": 0.67, "72o": 0.35}, ((0.5,),) * 4)
        self.assertEqual(few.rank_in_bucket(0, 0.85), (4 + 6 + 3) / 16)

    def test_translate_raise(self):
        rng = random.Random(0)
        half, pot, all_in = 2, 3, 4         # indices in root.actions
        self.assertEqual(translate_raise(self.root, 0.1, rng), half)
        self.assertEqual(translate_raise(self.root, 0.5, rng), half)
        self.assertEqual(translate_raise(self.root, 1.0, rng), pot)
        self.assertEqual(translate_raise(self.root, 1000, rng), all_in)
        picks = [translate_raise(self.root, 0.75, rng) for _ in range(4000)]
        self.assertAlmostEqual(picks.count(half) / 4000, 0.25 * 1.5 / (0.5 * 1.75), delta=0.03)
        self.assertIsNone(translate_raise(self.root.children[-1], 1.0, rng))


class BlueprintTests(unittest.TestCase):
    def test_save_and_load(self):
        root = build_tree(stack=20)
        strategy = [[[1.0] + [0.0] * (len(n.actions) - 1)] * 2 for n in decision_nodes(root)]
        cards = CardAbstraction({"AA": 0.85}, ((0.5,),) * 4)
        settings = dict(stack=20, small_blind=1, big_blind=2, buckets=2)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "small.gz"
            blueprint.save(path, cards, strategy, settings)
            loaded = blueprint.load(path)
            self.assertEqual((loaded.cards, loaded.strategy, loaded.settings),
                             (cards, strategy, settings))
            blueprint.save(path, cards, strategy[:-1], settings)
            with self.assertRaises(ValueError):
                blueprint.load(path)


class GTOBotTests(unittest.TestCase):
    def test_self_play_stays_in_step_with_the_engine(self):
        """When both sides use the solver's sizes, its tree matches the real chips."""
        test = self

        class Checked(GTOBot):
            decisions = 0

            def _catch_up(self, view):
                super()._catch_up(view)
                test.assertIsNotNone(self.node)
                mine, theirs = 200 - view.my_stack, 200 - view.opp_stack
                expected = (mine, theirs) if view.is_button else (theirs, mine)
                test.assertEqual(self.node.committed, expected)
                self.decisions += 1

        errors = []
        a, b = Checked(seed=1), Checked(seed=2)
        run_match(a, b, hands=300, seed=3, log=lambda m: errors.append(m) if " ! " in m else None)
        self.assertEqual(errors, [])        # the engine logs a bot's exceptions
        self.assertGreater(a.decisions, 300)

    def test_survives_any_bet_size_and_stack(self):
        for stack in (7, 60, 200, 1000):
            errors = []
            run_match(GTOBot(seed=1), RandomBot(seed=2), hands=150, seed=4, starting_stack=stack,
                      log=lambda m: errors.append(m) if " ! " in m else None)
            self.assertEqual(errors, [], stack)

    def test_reproducible(self):
        a, b = (run_match(GTOBot(seed=1), RandomBot(seed=2), hands=50, seed=4) for _ in range(2))
        self.assertEqual(a.per_hand, b.per_hand)

    def test_sensible_against_a_shove(self):
        """Facing 100 big blinds: always call with aces, always fold 72o."""
        class Shover(RandomBot):
            def get_action(self, view):
                return RaiseAction(view.max_raise)

        class Rigged(GTOBot):
            hand = ()

            def get_action(self, view):
                self.last = super().get_action(dataclasses.replace(view, hole_cards=self.hand))
                return self.last

        bot = Rigged(seed=1)
        for text, expected in (("As Ah", CallAction), ("7c 2d", FoldAction)):
            bot.hand = tuple(parse_cards(text))
            answers = []
            for n in range(40):
                play_hand([Shover(), bot], button=0, hand_number=n, rng=random.Random(n))
                answers.append(isinstance(bot.last, expected))
            self.assertEqual(sum(answers), 40, text)

    def test_beats_random(self):
        result = run_match(GTOBot(seed=0), RandomBot(seed=0), hands=1500, seed=5)
        self.assertGreater(result.bankrolls[0], 0)


if __name__ == "__main__":
    unittest.main()

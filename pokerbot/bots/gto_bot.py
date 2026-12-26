"""
GTOBot - plays a precomputed approximate Nash equilibrium.

The thinking happened beforehand (`python -m pokerbot.gto.solve`). At the table
the bot only has to find its place in the solution:

1. Follow the betting through the solver's tree. Real bets of any size are
   translated to one of the sizes the solver knows.
2. Look up which equity bucket our hand is in on this street.
3. Read the probabilities for that spot and pick an action at random. (Facing
   an all-in, the best hands of the bucket call and the rest fold.)

It has no opponent model and never adjusts: it aims to be hard to beat, not to
win the most from weak players. See chapter 5 of the guide.
"""

import random
from pathlib import Path
from typing import Optional, Union

from ..engine import Action, Bot, CallAction, GameView, RaiseAction
from ..gto import blueprint
from ..gto.abstraction import (ALL_IN, BIG_BLIND, BUTTON, CALL, FOLD, POT_FRACTIONS,
                               SIZE_LABELS, STREET_NAMES, BettingNode, decision_nodes,
                               translate_raise)
from ..gto.mccfr import pick
from ._sizing import call_or_check, passive, raise_to


class GTOBot(Bot):
    """blueprint_path: a file written by the solver (default: the shipped one).

    The shipped blueprint is solved for 100 big blinds. With other stack sizes
    the bot still plays, but solve a new one with --stack for good results.
    """

    name = "gto"

    def __init__(self, seed: Optional[int] = None,
                 blueprint_path: Union[str, Path] = blueprint.DEFAULT_PATH):
        self.rng = random.Random(seed)
        self.root, self.cards, strategy, self.settings = blueprint.load(blueprint_path)
        self.strategy = {id(n): table for n, table in zip(decision_nodes(self.root), strategy)}
        self._start_hand(None)

    # -- following the hand --------------------------------------------------
    def _start_hand(self, hand_number: Optional[int]) -> None:
        self.hand_number = hand_number
        self.node: Optional[BettingNode] = self.root   # None = left the solver's tree
        self.seen = 0               # history entries already processed
        self.street = "preflop"
        self.earlier = 0            # chips each player put in on earlier streets
        self.level = 0              # highest bet on this street
        self.equity_on = {}         # street -> our equity

    def handle_new_hand(self, view: GameView) -> None:
        self._start_hand(view.hand_number)

    def _step(self, action: str) -> None:
        """Move to the child reached by `action`."""
        if self.node and action in self.node.actions:
            self.node = self.node.children[self.node.actions.index(action)]
        else:
            self.node = None

    def _catch_up(self, view: GameView) -> None:
        """Process what happened since our last decision."""
        for i, entry in enumerate(view.history[self.seen:], self.seen):
            if entry.street != self.street:
                self.street, self.earlier, self.level = entry.street, self.earlier + self.level, 0
            if entry.seat != view.seat and entry.action in ("check", "call"):
                self._step(CALL)
            elif entry.seat != view.seat and entry.action == "raise":
                self._opponent_raised(entry.amount, view, latest=i == len(view.history) - 1)
            self.level = max(self.level, entry.amount)
        self.seen = len(view.history)

        # The two can disagree, e.g. when we read a big bet as all-in and called
        # but chips are left. Then the solution has nothing to say.
        me = BUTTON if view.is_button else BIG_BLIND
        if self.node and not (self.node.children and self.node.player == me
                              and STREET_NAMES[self.node.street] == view.street):
            self.node = None

    def _opponent_raised(self, amount: int, view: GameView, latest: bool) -> None:
        if not self.node:
            return
        if latest and view.opp_stack == 0:
            self._step(ALL_IN)
            return
        fraction = (amount - self.level) / (2 * (self.earlier + self.level))
        index = translate_raise(self.node, fraction, self.rng)
        self.node = None if index is None else self.node.children[index]

    # -- acting ----------------------------------------------------------------
    def _equity(self, view: GameView) -> float:
        if view.street not in self.equity_on:
            self.equity_on[view.street] = self.cards.equity(view.hole_cards, view.board, self.rng)
        return self.equity_on[view.street]

    def get_action(self, view: GameView) -> Action:
        if view.hand_number != self.hand_number or len(view.history) < self.seen:
            self._start_hand(view.hand_number)
        self._catch_up(view)
        equity = self._equity(view)
        if self.node is None:
            return self._off_tree(view, equity)

        node = self.node
        bucket = self.cards.bucket_of(node.street, equity)
        probabilities = self.strategy[id(node)][bucket]
        if node.actions == (FOLD, CALL):
            # Facing an all-in. If this bucket should fold 1/3 of the time, fold
            # its weakest third instead of a random third (which includes aces).
            rank = self.cards.rank_in_bucket(node.street, equity)
            action = CALL if rank >= probabilities[0] else FOLD
        else:
            action = node.actions[pick(probabilities, self.rng)]
        if action not in (FOLD, CALL) and not view.can(RaiseAction):
            action = CALL               # the opponent is all-in already
        self._step(action)

        if action == FOLD:
            return passive(view)
        if action == CALL:
            return call_or_check(view)
        if action == ALL_IN:
            return RaiseAction(view.max_raise)
        return raise_to(view, POT_FRACTIONS[SIZE_LABELS.index(action)])

    @staticmethod
    def _off_tree(view: GameView, equity: float) -> Action:
        """Simple pot-odds play for the rare spots the solution does not cover.

        `equity` is against a random hand, but someone who put in this much
        money holds better than that, hence the safety margin.
        """
        if view.to_call:
            return CallAction() if equity >= view.pot_odds + 0.15 else passive(view)
        return RaiseAction(view.max_raise) if equity > 0.75 else passive(view)

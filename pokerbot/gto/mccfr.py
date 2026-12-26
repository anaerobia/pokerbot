"""
Monte Carlo CFR (external sampling) for the simplified hold'em game.

`examples/kuhn_cfr.py` walks the whole game tree every iteration. Here that
would be far too slow, so each iteration samples: one deal of the cards, and
one action at each of the opponent's decisions. Only the *traverser's* own
actions are all tried, because those are the ones whose regret we update. The
estimate is noisy but right on average, and an iteration takes milliseconds.

Two details differ from the Kuhn solver:

* Iteration t counts t times as much ("Linear CFR"), so the poor strategies of
  the first iterations fade out of the average quickly.
* A player remembers the betting but only the *current* bucket, not the buckets
  of earlier streets. That keeps the game small, at the price of the formal
  convergence proof. `best_response_value` checks the outcome instead.
"""

import random
from typing import List, Sequence

from .abstraction import BIG_BLIND, BUTTON, BettingNode, Deal, decision_nodes

Strategy = List[List[List[float]]]      # [node][bucket][action] -> probability


def normalise(weights: Sequence[float]) -> List[float]:
    total = sum(weights)
    return [w / total for w in weights] if total > 0 else [1 / len(weights)] * len(weights)


def pick(weights: Sequence[float], rng: random.Random) -> int:
    """Random index, with probability proportional to its (non-negative) weight."""
    r = rng.random() * sum(weights)
    for i, w in enumerate(weights):
        r -= w
        if r < 0:
            return i
    return max(range(len(weights)), key=weights.__getitem__)


class Solver:
    """Learns by self-play, or against a fixed opponent if one is given."""

    def __init__(self, root: BettingNode, buckets: int, seed: int = 0):
        self.root = root
        self.nodes = decision_nodes(root)
        self.rng = random.Random(seed)
        for node in self.nodes:
            n = len(node.actions)
            node.regrets = [[0.0] * n for _ in range(buckets)]
            node.strategy_sum = [[0.0] * n for _ in range(buckets)]

    def train(self, deals: Sequence[Deal], iterations: int) -> None:
        for t in range(1, iterations + 1):
            deal = deals[int(self.rng.random() * len(deals))]
            for player in (BUTTON, BIG_BLIND):
                self._walk(self.root, player, deal, t)

    def train_against(self, deals: Sequence[Deal], iterations: int, player: int) -> None:
        """Best response: only `player` learns. The other seat keeps playing the
        strategy that `fix_strategy` stored."""
        for t in range(1, iterations + 1):
            deal = deals[int(self.rng.random() * len(deals))]
            self._walk(self.root, player, deal, t, fixed=True)

    def fix_strategy(self, strategy: Strategy) -> None:
        for node, table in zip(self.nodes, strategy):
            node.strategy_sum = [list(row) for row in table]

    def _walk(self, node: BettingNode, me: int, deal: Deal, t: int, fixed: bool = False) -> float:
        """Chips `me` wins from here on this deal, updating my regrets on the way."""
        children = node.children
        if not children:
            value = node.value * deal.result if node.showdown else node.value
            return value if me == BUTTON else -value

        player = node.player
        bucket = deal.buckets[player][node.street]
        if fixed and player != me:
            i = pick(node.strategy_sum[bucket], self.rng)
            return self._walk(children[i], me, deal, t, fixed)

        # Regret matching. This function is where all the time goes, so it is
        # written with plain loops rather than calls to the helpers above.
        regrets = node.regrets[bucket]
        total = 0.0
        for r in regrets:
            if r > 0:
                total += r
        if total > 0:
            strategy = [r / total if r > 0 else 0.0 for r in regrets]
        else:
            strategy = [1 / len(regrets)] * len(regrets)

        if player != me:
            average = node.strategy_sum[bucket]
            r = self.rng.random()
            chosen = -1
            for a, p in enumerate(strategy):
                if p:
                    average[a] += t * p
                    if r >= 0:
                        chosen = a
                        r -= p
            return self._walk(children[chosen], me, deal, t)

        values = []
        node_value = 0.0
        for p, child in zip(strategy, children):
            value = self._walk(child, me, deal, t, fixed)
            values.append(value)
            node_value += p * value
        for a, value in enumerate(values):
            regrets[a] += t * (value - node_value)
        return node_value

    def average_strategy(self) -> Strategy:
        """The solution. (The *current* strategy keeps cycling; its average settles.)"""
        return [[normalise(row) for row in node.strategy_sum] for node in self.nodes]

    def greedy_strategy(self) -> Strategy:
        """The action with the most regret everywhere: the learned best response."""
        result = []
        for node in self.nodes:
            table = []
            for row in node.regrets:
                best = max(range(len(row)), key=row.__getitem__)
                table.append([1.0 if a == best else 0.0 for a in range(len(row))])
            result.append(table)
        return result


def play_out(root: BettingNode, button: Strategy, big_blind: Strategy, deals: Sequence[Deal],
             rng: random.Random) -> List[int]:
    """Chips the button wins on each deal when two solved strategies play it once."""
    index = {id(n): i for i, n in enumerate(decision_nodes(root))}
    results = []
    for deal in deals:
        node = root
        while node.children:
            strategy = button if node.player == BUTTON else big_blind
            row = strategy[index[id(node)]][deal.buckets[node.player][node.street]]
            node = node.children[pick(row, rng)]
        results.append(node.value * deal.result if node.showdown else node.value)
    return results


def best_response_value(root: BettingNode, strategy: Strategy, buckets: int, seat: int,
                        train_deals: Sequence[Deal], test_deals: Sequence[Deal],
                        iterations: int, seed: int = 0) -> List[int]:
    """Results of an opponent who trains against `strategy` and nothing else.

    Returns the chips won per test deal by that opponent, sitting in `seat`.
    At a perfect equilibrium the average over both seats is zero; the further
    above zero, the more exploitable the strategy. The opponent sees the same
    buckets and bet sizes, so this says nothing about leaks that come from the
    simplifications themselves. It is a lower bound, as training is finite.
    """
    solver = Solver(root, buckets, seed)
    solver.fix_strategy(strategy)
    solver.train_against(train_deals, iterations, seat)
    response = solver.greedy_strategy()
    rng = random.Random(seed + 1)
    if seat == BUTTON:
        return play_out(root, response, strategy, test_deals, rng)
    return [-x for x in play_out(root, strategy, response, test_deals, rng)]

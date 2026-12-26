"""
Two simplifications that make no-limit hold'em small enough to solve.

Card abstraction
    A hand is replaced by one of five *buckets*, by its equity against a random
    hand on this street. The solver never sees cards, only bucket numbers from
    0 (worst) to 4. The buckets get smaller towards the top (`BUCKET_SHARES`),
    because big pots are decided between strong hands.

Action abstraction
    A bet or raise is 1/2 pot, pot, or all-in. The betting tree then has about
    48 000 nodes at 200-chip stacks instead of an astronomical number.
"""

import random
from bisect import bisect_right
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

from ..cards import FULL_DECK, Card
from ..equity import hand_class, monte_carlo_equity
from ..evaluator import evaluate

STREET_NAMES = ("preflop", "flop", "turn", "river")
BOARD_CARDS = (0, 3, 4, 5)
POT_FRACTIONS = (0.5, 1.0)          # plus all-in, which is always available
FOLD, CALL, HALF_POT, POT, ALL_IN = "f", "c", "h", "p", "a"   # CALL is also "check"
SIZE_LABELS = (HALF_POT, POT)
BUCKET_SHARES = (35, 30, 20, 10, 5)  # percent of all hands, worst bucket first

BUTTON, BIG_BLIND = 0, 1            # players inside the solver

# Simulations per postflop equity estimate. Solving and playing must use the
# same number, so that a hand is as likely to land in a neighbouring bucket in
# one as in the other.
EQUITY_SAMPLES = 150


# ------------------------------------------------------------- betting tree
class BettingNode:
    """A public betting state. Terminal nodes have no children."""

    __slots__ = ("street", "player", "committed", "actions", "children",
                 "showdown", "value", "regrets", "strategy_sum")

    def __init__(self, street: int, player: int, committed: Tuple[int, int]):
        self.street = street
        self.player = player
        self.committed = committed      # chips each player has put in this hand
        self.actions: Tuple[str, ...] = ()
        self.children: Tuple["BettingNode", ...] = ()
        self.showdown = False
        self.value = 0                  # chips the button wins (fold), or the stake (showdown)
        self.regrets: List[List[float]] = []        # filled in by the solver
        self.strategy_sum: List[List[float]] = []

    def raise_fraction(self, index: int) -> float:
        """Size of raise `index` as a fraction of the pot after calling."""
        opp = self.committed[1 - self.player]
        return (self.children[index].committed[self.player] - opp) / (2 * opp)


def build_tree(stack: int = 200, small_blind: int = 1, big_blind: int = 2) -> BettingNode:
    """Every betting sequence of one hand, using the engine's rules."""

    def decision(street, player, committed, first_to_act, last_raise):
        node = BettingNode(street, player, committed)
        mine, theirs = committed[player], committed[1 - player]
        actions, children = [], []

        if theirs > mine:
            fold = BettingNode(street, player, committed)
            fold.value = -mine if player == BUTTON else mine
            actions.append(FOLD)
            children.append(fold)

        level = (theirs, theirs)
        actions.append(CALL)
        if first_to_act:
            children.append(decision(street, 1 - player, level, False, last_raise))
        elif street == 3 or theirs == stack:
            showdown = BettingNode(street, player, level)
            showdown.showdown, showdown.value = True, theirs
            children.append(showdown)
        else:
            children.append(decision(street + 1, BIG_BLIND, level, True, big_blind))

        if theirs < stack:
            sizes = []
            for label, fraction in zip(SIZE_LABELS, POT_FRACTIONS):
                total = theirs + max(round(fraction * 2 * theirs), last_raise)
                if total < stack and total not in [t for _, t in sizes]:
                    sizes.append((label, total))
            sizes.append((ALL_IN, stack))
            for label, total in sizes:
                after = (total, theirs) if player == BUTTON else (theirs, total)
                actions.append(label)
                children.append(decision(street, 1 - player, after, False,
                                         max(last_raise, total - theirs)))
        node.actions, node.children = tuple(actions), tuple(children)
        return node

    return decision(0, BUTTON, (small_blind, big_blind), True, big_blind)


def decision_nodes(root: BettingNode) -> List[BettingNode]:
    """All non-terminal nodes in a fixed order (used to save and load strategies)."""
    found, todo = [], [root]
    while todo:
        node = todo.pop()
        if node.children:
            found.append(node)
            todo.extend(reversed(node.children))
    return found


# ------------------------------------------------------------- card buckets
def equity_vs_random(hole: Sequence[Card], board: Sequence[Card], rng: random.Random) -> float:
    """Noisy postflop equity against a random hand."""
    if len(board) < 5:
        return monte_carlo_equity(hole, board, EQUITY_SAMPLES, rng)
    used = set(hole) | set(board)
    stub = [c for c in FULL_DECK if c not in used]
    board = list(board)
    mine, score = evaluate(list(hole) + board), 0.0
    for _ in range(EQUITY_SAMPLES):     # our own hand is final: evaluate it once
        theirs = evaluate(rng.sample(stub, 2) + board)
        score += 1.0 if mine > theirs else 0.5 if mine == theirs else 0.0
    return score / EQUITY_SAMPLES


def preflop_equities(rng: random.Random, iterations: int = 4000) -> Dict[str, float]:
    """Equity against a random hand for each of the 169 starting hands."""
    table: Dict[str, float] = {}
    for i, a in enumerate(FULL_DECK):
        for b in FULL_DECK[i + 1:]:
            name = hand_class((a, b))
            if name not in table:
                table[name] = monte_carlo_equity((a, b), (), iterations, rng)
    return table


class CardAbstraction(NamedTuple):
    """Maps (hole cards, board) to a bucket number."""
    preflop: Dict[str, float]           # starting hand -> equity
    cutoffs: Tuple[Tuple[float, ...], ...]  # per street, ascending bucket boundaries

    def equity(self, hole, board, rng: random.Random) -> float:
        return equity_vs_random(hole, board, rng) if board else self.preflop[hand_class(hole)]

    def bucket_of(self, street: int, equity: float) -> int:
        return bisect_right(self.cutoffs[street], equity)

    def rank_in_bucket(self, street: int, equity: float) -> float:
        """Share of the bucket's hands that are weaker, from 0 to 1.

        Preflop this is counted exactly. Later streets assume that hands are
        spread evenly between the bucket's two boundaries.
        """
        bucket = self.bucket_of(street, equity)
        if street == 0:
            weaker = total = 0.0
            for name, other in self.preflop.items():
                if self.bucket_of(0, other) == bucket:
                    combos = 6 if len(name) == 2 else 4 if name[2] == "s" else 12
                    total += combos
                    weaker += combos if other < equity else combos / 2 if other == equity else 0
            return weaker / total
        low, high = (0.0, *self.cutoffs[street], 1.0)[bucket:bucket + 2]
        return (equity - low) / (high - low) if high > low else 0.5


class RawDeal(NamedTuple):
    equities: Tuple[Tuple[float, ...], Tuple[float, ...]]  # [player][street]
    result: int                                            # +1 button wins, 0 tie, -1 loses


class Deal(NamedTuple):
    """All the solver needs to know about one deal of the cards."""
    buckets: Tuple[Tuple[int, ...], Tuple[int, ...]]       # [player][street]
    result: int


def sample_raw_deal(preflop: Dict[str, float], rng: random.Random) -> RawDeal:
    cards = rng.sample(FULL_DECK, 9)
    holes, board = (cards[:2], cards[2:4]), cards[4:]
    equities = tuple(
        (preflop[hand_class(hole)],
         *(equity_vs_random(hole, board[:n], rng) for n in BOARD_CARDS[1:]))
        for hole in holes)
    a, b = (evaluate(hole + board) for hole in holes)
    return RawDeal(equities, (a > b) - (a < b))


def find_cutoffs(raw: Sequence[RawDeal],
                 shares: Sequence[float] = BUCKET_SHARES) -> Tuple[Tuple[float, ...], ...]:
    """Equity boundaries that give each bucket its share of hands, per street."""
    cutoffs = []
    for street in range(4):
        values = sorted(d.equities[p][street] for d in raw for p in (0, 1))
        cutoffs.append(tuple(values[int(len(values) * sum(shares[:i]) / sum(shares))]
                             for i in range(1, len(shares))))
    return tuple(cutoffs)


def to_deal(raw: RawDeal, cards: CardAbstraction) -> Deal:
    return Deal(tuple(tuple(cards.bucket_of(s, e) for s, e in enumerate(eqs))
                      for eqs in raw.equities), raw.result)


# -------------------------------------------------------- reading real bets
def translate_raise(node: BettingNode, fraction: float, rng: random.Random) -> Optional[int]:
    """Index of the action in `node` that stands for a real raise of `fraction` pot.

    Always picking the nearest size would be exploitable: an opponent could bet
    just under the halfway point every time. The *pseudo-harmonic mapping*
    (Ganzfried & Sandholm, 2013) instead picks between the two neighbouring
    sizes A < x < B at random, A with probability (B-x)(1+A) / ((B-A)(1+x)).
    Returns None if the tree has no raise here.
    """
    raises = [(node.raise_fraction(i), i) for i, a in enumerate(node.actions)
              if a not in (FOLD, CALL)]
    if not raises:
        return None
    if fraction <= raises[0][0]:
        return raises[0][1]
    for (low, i), (high, j) in zip(raises, raises[1:]):
        if fraction <= high:
            p_low = (high - fraction) * (1 + low) / ((high - low) * (1 + fraction))
            return i if rng.random() < p_low else j
    return raises[-1][1]

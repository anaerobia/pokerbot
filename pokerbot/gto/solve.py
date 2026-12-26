"""
Solve the simplified game and save the blueprint that `gto` plays.

    python -m pokerbot.gto.solve                         # the settings of the shipped file
    python -m pokerbot.gto.solve --deals 4000 --iterations 20000 --out /tmp/quick.gz

The result depends only on the settings, including --seed and --workers.
"""

import argparse
import gc
import random
import time
from concurrent.futures import ProcessPoolExecutor
from itertools import repeat

from . import blueprint
from .abstraction import (BIG_BLIND, BUCKET_SHARES, BUTTON, CardAbstraction, build_tree,
                          find_cutoffs, preflop_equities, sample_raw_deal, to_deal)
from .mccfr import Solver, best_response_value, normalise


def _raw_deals(preflop, count, seed):
    rng = random.Random(seed)
    return [sample_raw_deal(preflop, rng) for _ in range(count)]


def _train(blinds_and_stack, buckets, deals, iterations, seed):
    gc.disable()        # nothing here makes reference cycles, and scanning the tree is slow
    solver = Solver(build_tree(*blinds_and_stack), buckets, seed)
    solver.train(deals, iterations)
    return [node.strategy_sum for node in solver.nodes]


def _exploit(blinds_and_stack, strategy, buckets, seat, train_deals, test_deals, iterations, seed):
    return best_response_value(build_tree(*blinds_and_stack), strategy, buckets, seat,
                               train_deals, test_deals, iterations, seed)


def mean_and_error(values):
    """Mean and 95% confidence half-width."""
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / (len(values) - 1)
    return mean, 1.96 * (variance / len(values)) ** 0.5


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="python -m pokerbot.gto.solve", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--stack", type=int, default=200)
    p.add_argument("--buckets", type=float, nargs="+", default=BUCKET_SHARES, metavar="SHARE",
                   help="relative size of each equity bucket, worst hands first (default: 35 30 20 10 5)")
    p.add_argument("--deals", type=int, default=60_000, help="card deals to learn from")
    p.add_argument("--iterations", type=int, default=6_000_000, help="total over all workers")
    p.add_argument("--check", type=int, default=600_000,
                   help="iterations for the best-response check (0 = skip it)")
    p.add_argument("--workers", type=int, default=4, help="processes")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--out", default=str(blueprint.DEFAULT_PATH))
    args = p.parse_args(argv)

    start = time.time()

    def report(message):
        print(f"[{time.time() - start:6.0f}s] {message}", flush=True)

    game = (args.stack, 1, 2)
    workers, buckets = args.workers, len(args.buckets)
    preflop = preflop_equities(random.Random(args.seed))
    with ProcessPoolExecutor(workers) as pool:
        # Worker seeds are spread out so that no two random streams coincide.
        def seeds(stage):
            return [args.seed * 1_000_000 + stage * 1000 + w for w in range(workers)]

        raw = [d for part in pool.map(_raw_deals, repeat(preflop),
                                      [args.deals // workers] * workers, seeds(1)) for d in part]
        cards = CardAbstraction(preflop, find_cutoffs(raw, args.buckets))
        deals = [to_deal(d, cards) for d in raw]
        report(f"{len(deals)} deals sorted into {buckets} buckets per street")

        # Independent runs are combined by adding up their strategy sums.
        parts = list(pool.map(_train, repeat(game), repeat(buckets), repeat(deals),
                              [args.iterations // workers] * workers, seeds(2)))
        strategy = [[normalise([sum(values) for values in zip(*rows)]) for rows in zip(*tables)]
                    for tables in zip(*parts)]
        settings = dict(stack=args.stack, small_blind=1, big_blind=2, buckets=buckets,
                        deals=args.deals, iterations=args.iterations, workers=workers,
                        seed=args.seed)
        blueprint.save(args.out, cards, strategy, settings)
        report(f"saved {args.out}")

        if args.check:
            # Train the exploiter on one half of some fresh deals, score it on the other.
            fresh = [to_deal(d, cards) for part in
                     pool.map(_raw_deals, repeat(preflop), [args.deals // workers] * workers,
                              seeds(3)) for d in part]
            half = len(fresh) // 2
            tests = fresh[half:] * 10      # replay each deal: the actions are random too
            strategy = blueprint.load(args.out).strategy
            by_seat = list(pool.map(_exploit, repeat(game), repeat(strategy),
                                    repeat(buckets), (BUTTON, BIG_BLIND),
                                    repeat(fresh[:half]), repeat(tests), repeat(args.check),
                                    seeds(4)[:1] * 2))
            # Pair the seats and average the replays, so each deal counts once.
            size = len(fresh) - half
            per_deal = [sum(by_seat[s][i + size * k] for s in (0, 1) for k in range(10)) / 20
                        for i in range(size)]
            mean, error = mean_and_error(per_deal)
            report(f"a trained exploiter wins {mean * 50:.1f} ± {error * 50:.1f} bb/100 "
                   "inside the simplified game (0 = perfect equilibrium)")


if __name__ == "__main__":
    main()

"""
A *blueprint*: a solved strategy, saved so the bot does not have to solve it again.

File format (gzip): one line of JSON with the settings and the card abstraction,
then one byte per probability (0-255) in the order of `decision_nodes`. The
betting tree itself is not stored, as it is rebuilt from the settings.
"""

import gzip
import json
from pathlib import Path
from typing import List, NamedTuple, Union

from .abstraction import BettingNode, CardAbstraction, build_tree, decision_nodes
from .mccfr import Strategy, normalise

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "blueprint.gz"


class Blueprint(NamedTuple):
    root: BettingNode
    cards: CardAbstraction
    strategy: Strategy
    settings: dict          # stack, small_blind, big_blind, buckets, ...


def save(path: Union[str, Path], cards: CardAbstraction, strategy: Strategy, settings: dict) -> None:
    header = dict(settings, preflop=cards.preflop, cutoffs=cards.cutoffs)
    body = bytearray()
    for table in strategy:
        for row in table:
            body.extend(round(255 * p) for p in row)
    data = json.dumps(header).encode() + b"\n" + bytes(body)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    # mtime=0: the same solution always gives the same file.
    Path(path).write_bytes(gzip.compress(data, mtime=0))


def load(path: Union[str, Path] = DEFAULT_PATH) -> Blueprint:
    header_line, body = gzip.decompress(Path(path).read_bytes()).split(b"\n", 1)
    settings = json.loads(header_line)
    cards = CardAbstraction(settings.pop("preflop"),
                            tuple(tuple(c) for c in settings.pop("cutoffs")))
    root = build_tree(settings["stack"], settings["small_blind"], settings["big_blind"])
    nodes = decision_nodes(root)
    if len(body) != settings["buckets"] * sum(len(n.actions) for n in nodes):
        raise ValueError(f"{path} does not fit the betting tree in abstraction.py; "
                         "solve it again with: python -m pokerbot.gto.solve")
    strategy: Strategy = []
    position = 0
    for node in nodes:
        table: List[List[float]] = []
        for _ in range(settings["buckets"]):
            end = position + len(node.actions)
            table.append(normalise(body[position:end]))
            position = end
        strategy.append(table)
    return Blueprint(root, cards, strategy, settings)

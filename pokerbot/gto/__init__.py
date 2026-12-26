"""Game-theoretic play: solve a small version of hold'em, then play it.

    abstraction.py - shrinks the game: equity buckets for cards, three bet sizes
    mccfr.py       - solves the small game with Monte Carlo CFR
    blueprint.py   - the solution on disk
    solve.py       - command line: python -m pokerbot.gto.solve

`pokerbot/bots/gto_bot.py` plays the result. Chapter 5 of the guide explains it.
"""

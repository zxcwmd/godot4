#!/usr/bin/env python3
"""Unit tests for the pure blackjack logic in server.py. Run: python3 -m unittest -v"""
import random
import unittest

import server


def card(rank, suit="♠", gold=False):
    return {"id": f"{rank}{suit}", "rank": rank, "suit": suit, "gold": gold}


class TestHandValue(unittest.TestCase):
    def test_values(self):
        self.assertEqual(server.hand_value([card("A")]), (11, True))
        self.assertEqual(server.hand_value([card("A"), card("6")]), (17, True))
        self.assertEqual(server.hand_value([card("A"), card("6"), card("9")]), (16, False))
        self.assertEqual(server.hand_value([card("K"), card("Q")]), (20, False))
        self.assertEqual(server.hand_value([card("A"), card("K")]), (21, True))

    def test_blackjack(self):
        self.assertTrue(server.is_blackjack([card("A"), card("K")]))
        self.assertFalse(server.is_blackjack([card("9"), card("7"), card("5")]))


class TestDeck(unittest.TestCase):
    def test_deck(self):
        deck = server.build_deck(random.Random(42))
        self.assertEqual(len(deck), 52)
        self.assertEqual(len({c["id"] for c in deck}), 52)
        self.assertEqual(sum(1 for c in deck if c["gold"]), server.GOLD_CARDS_PER_DECK)


class TestSettle(unittest.TestCase):
    def test_normal_win_blackjack_push_bust(self):
        win = server.settle([card("K"), card("9")], [card("K"), card("7")], 100, False, 0)
        self.assertEqual((win["outcome"], win["returning"]), ("win", 200))

        bj = server.settle([card("A"), card("K")], [card("K"), card("7")], 100, False, 0)
        self.assertEqual((bj["outcome"], bj["returning"]), ("player_blackjack", 250))

        push = server.settle([card("K"), card("8")], [card("Q"), card("8")], 100, False, 0)
        self.assertEqual(push["returning"], 100)

        bust = server.settle([card("K"), card("9"), card("8")], [card("K"), card("7")], 100, False, 0)
        self.assertEqual((bust["outcome"], bust["returning"]), ("player_bust", 0))

    def test_blood_moon_multipliers(self):
        win = server.settle([card("K"), card("9")], [card("K"), card("7")], 200, True, 0)
        self.assertEqual(win["returning"], 600)  # stake back + 2x profit on 200

        bj = server.settle([card("A"), card("K")], [card("K"), card("7")], 200, True, 0)
        self.assertEqual(bj["returning"], 800)  # stake back + 3x profit on 200

    def test_streak_and_gold_bonuses(self):
        # streak 5 -> profit x1.5 ; gold card -> +50% of profit after streak
        res = server.settle([card("K", gold=True), card("9")], [card("K"), card("7")], 100, False, 5)
        # profit 100 -> streak +50 -> 150 ; gold +75 -> returning 100+225
        self.assertEqual(res["returning"], 325)
        self.assertEqual(res["gold_bonus"], 75)

    def test_gold_no_bonus_on_loss(self):
        res = server.settle([card("K", gold=True), card("7")], [card("K"), card("9")], 100, False, 5)
        self.assertEqual(res["returning"], 0)
        self.assertEqual(res["gold_bonus"], 0)


if __name__ == "__main__":
    unittest.main()

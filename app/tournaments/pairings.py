from typing import NamedTuple


class Pairing(NamedTuple):
    """One scheduled game. `opening` indexes the tournament's shuffled book.

    Each line is played once from each side, which cancels the line's bias
    (Perfect 2021 favours White by design).
    """

    white: int
    black: int
    opening: int


def round_robin_order(n: int, games_per_pairing: int) -> list[Pairing]:
    """Interleaved by round, so standings stay meaningful mid-tournament."""
    order: list[Pairing] = []
    for k in range(games_per_pairing):
        for i in range(n):
            for j in range(i + 1, n):
                white, black = (i, j) if k % 2 == 0 else (j, i)
                order.append(Pairing(white, black, k // 2))
    return order


def gauntlet_order(n: int, head: int, games_per_pairing: int) -> list[Pairing]:
    order: list[Pairing] = []
    for k in range(games_per_pairing):
        for j in range(n):
            if j == head:
                continue
            white, black = (head, j) if k % 2 == 0 else (j, head)
            order.append(Pairing(white, black, k // 2))
    return order

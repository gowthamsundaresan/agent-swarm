"""The built-in demo and its deterministic scheduling evaluator."""

from random import Random

from .config import Post, Submit


class Scheduling:
    version = "scheduling-v1"
    costs = [15, 23, 9, 49, 32, 17, 41, 5, 28, 14, 33, 37, 18, 8, 24, 45, 7, 11, 13, 30]
    baseline = [i % 4 for i in range(len(costs))]
    # At least one machine carries the ceiling of the average load.
    upper_bound = 1000 - (sum(costs) + 3) // 4
    instruction = (
        f"Assign jobs of costs {costs} to four machines. Submit one integer machine ID "
        "0..3 per job, in original order. Maximize 1000 minus the largest machine load."
    )

    def score(self, candidate: list[int]) -> int:
        if len(candidate) != len(self.costs) or any(
            type(i) is not int or i not in range(4) for i in candidate
        ):
            raise ValueError("Each job needs exactly one machine ID from 0 to 3")
        loads = [0] * 4
        for machine, cost in zip(candidate, self.costs, strict=True):
            loads[machine] += cost
        return 1000 - max(loads)

    def simulate(self, turn: int, best: list[int]) -> tuple[str, list[int]]:
        rng = Random(turn)
        if turn % 3:
            solution = best.copy()
            a, b = rng.sample(range(len(best)), 2)
            solution[a], solution[b] = best[b], best[a]
            return f"Swap jobs {a + 1} and {b + 1} to redistribute load", solution
        loads = [0] * 4
        solution = self.baseline.copy()
        for i in rng.sample(range(len(best)), len(best)):
            m = loads.index(min(loads))
            solution[i] = m
            loads[m] += self.costs[i]
        return "Try a shuffled, least-loaded-first schedule", solution

    def demo_action(
        self, turn: int, actor: str, score: int, best: list[int]
    ) -> Post | Submit:
        if turn % 5 == 1 or actor == "supervisor":
            return Post(
                text=f"Best load is {1000 - score}. Testing a different job order next."
            )
        hypothesis, candidate = self.simulate(turn, best)
        return Submit(kind="submit", hypothesis=hypothesis, candidate=[*candidate])

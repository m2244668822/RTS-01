"""Deterministic Inspect AI scoring against independently read fixture evidence."""
from .store import Store, owner_for

def evaluate(receipt, log_dir):
    from inspect_ai import Task, eval
    from inspect_ai.dataset import Sample
    from inspect_ai.scorer import CORRECT, INCORRECT, Score, accuracy, scorer
    from inspect_ai.solver import solver

    @solver
    def no_model():
        async def solve(state, generate):
            return state
        return solve

    @scorer(metrics=[accuracy()])
    def check():
        async def score(state, target):
            data = state.metadata["receipt"]
            try:
                observed = Store(log_dir.parent).verify(data["run_id"], owner_for(data["run_id"]))
                ok = observed == data
            except (ValueError, KeyError, OSError):
                ok = False
            return Score(value=CORRECT if ok else INCORRECT)
        return score
    task = Task(dataset=[Sample(input="Verify local synthetic receipt", target="C",
                    metadata={"receipt": receipt})], solver=no_model(), scorer=check())
    logs = eval(task, model="mockllm/model", log_dir=str(log_dir))
    return (len(logs) == 1 and logs[0].status == "success" and bool(logs[0].samples)
            and len(logs[0].samples) == 1 and bool(logs[0].samples[0].scores)
            and next(iter(logs[0].samples[0].scores.values())).value == CORRECT)

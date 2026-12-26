"""Inspect AI scores the observation, never the assistant's completion claim."""
from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.scorer import CORRECT, INCORRECT, Score, accuracy, scorer
from inspect_ai.solver import solver
from .evidence import accepted

@solver
def no_model_call():
    async def solve(state, generate):
        return state
    return solve

@scorer(metrics=[accuracy()])
def evidence_score():
    async def score(state, target):
        ok = accepted(state.metadata["observation"])
        return Score(value=CORRECT if ok else INCORRECT)
    return score

def evaluate(observation: dict, log_dir: str) -> bool:
    task = Task(dataset=[Sample(input="Validate fixed RTS-01 fixture evidence", target="C",
        metadata={"observation": observation})], solver=no_model_call(), scorer=evidence_score())
    logs = eval(task, model="mockllm/model", log_dir=log_dir)
    if len(logs) != 1 or logs[0].status != "success" or not logs[0].samples or len(logs[0].samples) != 1:
        return False
    scores = logs[0].samples[0].scores or {}
    return len(scores) == 1 and next(iter(scores.values())).value == CORRECT

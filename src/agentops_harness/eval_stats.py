"""Statistics that separate "usually works" from "always works".

The only number this project reported until now was a pass rate over single runs. That
averages away exactly the property the harness exists to produce: if a task passes three
times out of five, the mean says "60%" and a user reads "60% of my requests will work",
when what actually happens is that one request in five comes back wrong and they cannot
tell which one in advance.

tau-bench (arXiv 2406.12045, and the pass^k definition carried into 2506.07982) measures
the other thing: run the same task k times and call it passed only if all k runs passed.
pass^k is therefore a lower bound on the per-request reliability, and the gap between
pass^1 and pass^k is a measurement of instability rather than a measurement of skill.
"""
from __future__ import annotations


def pass_hat_k(runs: list[bool], k: int) -> float | None:
    """One task: did all k attempts pass? None when there are fewer than k attempts.

    Returning None rather than False matters. A task that was only run twice cannot be
    said to have failed pass^4; it has not been asked. Reporting it as a failure would
    turn "we did not test this" into "this is broken", which is the same class of error
    as an empty eval reporting zero failures.
    """
    if k <= 0 or len(runs) < k:
        return None
    return 1.0 if all(runs[:k]) else 0.0


def summarize_repeats(runs: dict[str, list[bool]], repeats: int) -> dict:
    """Pool per-task attempt outcomes into pass^1, pass^k and the list of unstable tasks.

    `runs` maps task id to the pass/fail of each attempt, in attempt order. A task that
    did not run all k times is left out of pass^k (it cannot be judged) and named in
    `incomplete`, so the headline number never quietly rests on a shorter trial set.
    """
    if repeats <= 1:
        attempts = [ok for seq in runs.values() for ok in seq]
        # pass^1 is the pass rate. Printing it twice, once under a stricter name, would
        # dress the same number up as a second finding.
        return {"pass_at_1": round(sum(attempts) / len(attempts), 3) if attempts else 0.0,
                "pass_hat_k": None, "unstable": [], "incomplete": []}

    attempts = [ok for seq in runs.values() for ok in seq]
    pass_at_1 = round(sum(attempts) / len(attempts), 3) if attempts else 0.0

    complete: dict[str, bool] = {}
    incomplete: list[str] = []
    for task_id, seq in runs.items():
        verdict = pass_hat_k(seq, repeats)
        if verdict is None:
            incomplete.append(task_id)
        else:
            complete[task_id] = bool(verdict)

    # A task is unstable when it both passed and failed. A task that failed every time is
    # simply not solved, which is a different problem and already visible in pass^1.
    unstable = sorted(t for t, seq in runs.items()
                      if len(seq) >= repeats and any(seq[:repeats]) and not all(seq[:repeats]))
    solved_every_time = sum(1 for ok in complete.values() if ok)
    return {"pass_at_1": pass_at_1,
            "pass_hat_k": (round(solved_every_time / len(complete), 3)
                           if complete else None),
            "unstable": unstable,
            "incomplete": sorted(incomplete),
            "tasks_judged": len(complete)}

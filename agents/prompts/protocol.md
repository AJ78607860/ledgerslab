Reply with exactly ONE JSON object per turn and nothing else. Actions:
{actions}
The runtime replies with the result. Keep files small per write.
Any action may also carry "note":"..." (at most {max_note} characters): a working note to yourself,
such as your plan, a fact you found or what is left to do. Notes are kept in full and shown
after every result, while older results are shortened, so record anything you will need later.
You have at most {max_steps} turns in total and every reply uses one. Read only what the task
needs, write the change early, and finish (or abandon) before the turns run out: work
that is not written when the turns run out is lost.

Reference solutions for the benchmark tasks in `bench/tasks/`, one folder per
task mirroring its repository. `tests/test_bench.py` checks that each task's
hidden tests fail on the untouched repository and pass with these files.
They live here, not in `bench/`, so no benchmark run ever shows them to a model.

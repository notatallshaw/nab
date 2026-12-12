# Benchmarks

`range_scenarios.py` measures the resolver's default `Range` with integer versions. The
[project benchmarks](../project/README.md) use packaging's `VersionRange`.

```bash
python -m benchmarks.resolver.range_scenarios
python -m benchmarks.resolver.range_scenarios --scenario conflict-free-fanout
python -m benchmarks.resolver.range_scenarios --repeats 9 --json out.json
```

| Scenario                     | Graph                                                                                       | Main work                                                                                         |
| ---------------------------- | ------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| `wrong-package-backtracking` | Roots disagree on a shared package across 64 releases.                                      | Backtracking fragments ranges through differences and intersections.                              |
| `conflict-free-fanout`       | One root depends on 120 leaves with 50 releases each.                                       | Membership tests during prioritization, with ranges that keep a single interval.                  |
| `satisfied-ceiling-fanin`    | One root depends on 1,000 packages that cap the same hub. The tightest cap is chosen first. | Subset tests against the hub range, which has six intervals after accounting for yanked releases. |

Compare all three scenarios for changes to `Range`.

Each scenario starts with a warm-up. The next solve records the selected versions, search counters
and range calls together. The timed solves run with the original range methods. The benchmark
rejects a run if any solve differs in its pins, rounds, decisions or conflicts. To compare CPU
times, run one benchmark process at a time.

The report includes process CPU time and a digest of the selected versions. It also lists range
calls, the mean and maximum interval counts, and `hash_misses` for hashes computed on demand. Search
counters and interval counts distinguish workloads that produce the same solution.

Membership counts reflect `GraphProvider` scanning its release lists. A provider that indexes or
caches candidates can have a different mix of operations.

# Project lockfiles

The resolver supplies a set of target results. The lockfile package turns those results into a
document, or checks whether an existing document can be used for the current project.

| Work                                                                       | Modules                             |
| -------------------------------------------------------------------------- | ----------------------------------- |
| Assemble selected pins and artifact records from each target               | `builder.py` and `model.py`         |
| Project packages across targets and selections                             | [`_emission/`](_emission/)          |
| Emit PEP 751 or pip requirements                                           | `pylock.py` and `requirements.py`   |
| Check that package rows cover resolved install contexts and do not overlap | `coverage.py` and `disjointness.py` |
| Write or read uv, PDM and Poetry lockfiles                                 | `native/`                           |
| Capture project inputs and calculate validation fingerprints               | `evidence.py`                       |
| Check saved selections and local artifacts against current inputs          | `check.py`                          |
| Check a committed PEP 751 lock before attempting to reproduce it           | `validate.py`                       |
| Choose when to reuse a lock or prefer its pins                             | `policy.py` and `preferences.py`    |

Import records from `nab_project.lockfile.model` and procedures from the module that defines them.
The record model does not load build, rendering or replay code.

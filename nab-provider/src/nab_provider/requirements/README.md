# Dependency requirements

This package reads dependency strings and applies the rules that turn project declarations into
resolver inputs. The caller supplies the parsed project tables and the target environment.

| Module            | Responsibility                                                                                        |
| ----------------- | ----------------------------------------------------------------------------------------------------- |
| `pep508.py`       | Parse requirement strings and report invalid syntax.                                                  |
| `project.py`      | Validate requirement and extra fields from project metadata.                                          |
| `expand.py`       | Follow extra and dependency group references and carry their markers to the resulting requirements.   |
| `inputs.py`       | Evaluate root markers, check declared sources and combine the resulting requirements and constraints. |
| `declarations.py` | Describe the dependency declarations active in a resolved environment.                                |

# Vendored from the sim repo

Byte-for-byte copies, unmodified. Source: `relational-fluency/tools/sim/` (branch `fix/cs2-cs3-framework-and-okay-loop`, git sha `dcee492`).
Copied on 2026-12-17.

| file | sha256 | last commit touching it | state |
| --- | --- | --- | --- |
| `driver.py` | `4bb58e4c59b6dce3c1c33db95afab0b172b5796cd6cb7881fba38348c07f1e1e` | eca1c36 | same as HEAD |
| `stim.py` | `e8e253338827a94abd6e9f82069b8e7857783e404afc23dd0d230777777c8bd4` | dd5bb15 | same as HEAD |
| `sequences.py` | `1cd9a3ea27645344290278eaa20aa61d566f4d9d0e7004f754f802c3122bad8d` | ed9f6be | same as HEAD |

Do not edit these files. `tests/test_vendor.py` fails if one changes.
Refresh with `bin/sync-vendor`; see whether the repo has moved on with `bin/sync-vendor --check`.
`tools/sim/stim.py` is vendored because `driver.py` imports it; the harness replaces its
`load` and `text` hooks at run time (`harness/linebank.py`) rather than editing it.

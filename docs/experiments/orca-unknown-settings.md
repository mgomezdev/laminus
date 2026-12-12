# What the OrcaSlicer CLI does with unknown keys and values in `project_settings.config`

**Date:** 2026-12-03 · **OrcaSlicer:** 2.5.3 (Linux AppImage, `--slice 1`, headless via `xvfb-run`) · **For:** BIZ-385, the
Bambu → Orca setting translation map in Themis' Laminus plugin.

## Question

Themis carries the process settings an uploaded 3MF changed onto whichever printer's Orca preset slices the job. Many uploads
come from Bambu Studio. What does the OrcaSlicer CLI do when `Metadata/project_settings.config` holds:

1. a key OrcaSlicer does not know,
2. an enum value it does not know,
3. a number outside the setting's allowed range?

The answer decides the default for keys the translation map does not mention.

## Method

Input: `tests/fixtures/bambu_3plate_multicolor.3mf` (Bambu Studio, Bambu Lab A1). The `Application` metadata was rewritten to
`OrcaSlicer-2.5.3`. Without that, the CLI refuses the file outright: return code -24, "Unsupported 3MF version".
`raft_first_layer_expansion` and `tree_support_wall_count` were set to `0` (the file has Bambu's `-1`). That made the control
case. Each variant then changed one value in `project_settings.config`:

| Case | Change | Result | Output |
|---|---|---|---|
| control | none | rc 0, "Success." | sliced |
| unknown key | `zz_not_an_orca_key = "7"` | rc 0, "Success." | sliced. The key is ignored, with no warning, and does not appear in the G-code config block |
| unknown enum value | `sparse_infill_pattern = "not_a_pattern"` | rc 0, "Success." | sliced **with a different value**. Log: `value "not_a_pattern" for sparse_infill_pattern is not valid, using "crosshatch" instead`. The G-code says `; sparse_infill_pattern = crosshatch` |
| out-of-range number | `wall_loops = "-3"` | rc 238, result -18 | **slice fails**: "Invalid parameter value(s) included in the 3mf file." Log: `wall_loops: invalid value -3` |
| Bambu `-1` (auto) | `raft_first_layer_expansion = "-1"` | rc 238, result -18 | **slice fails**. Log: `raft_first_layer_expansion: -1 not in range [0, 3.40282e+38]` |

The same file also showed a real Bambu/Orca enum mismatch. In every run the log said
`value "enabled" for ensure_vertical_shell_thickness is not valid, using "ensure_all" instead`. Bambu writes `enabled`, while
Orca's values are `none` / `ensure_critical_only` / `ensure_moderate` / `ensure_all`.

## Conclusions

- **Unknown keys are harmless.** The CLI ignores them, so a key the map does not mention can pass through. Dropping a key is
  only worth a rule when its *meaning* must not reach the slicer.
- **Unknown enum values change the print without telling anyone.** OrcaSlicer substitutes its own value and still reports
  success. A `map` rule makes the substitution deliberate, and Themis then shows it in the New Job check.
- **Out-of-range numbers fail the slice.** This affects every printer, so the job blocks. A `clamp` rule prevents it. The
  sidecar's own `-1 → 0` floor (`subset_3mf._ORCA_MIN_CLAMP`, BIZ-352) stays as a safety net for the two keys known to need
  it. Themis now also ships those two keys as default clamp rules, so the change is visible before slicing.

## Reproduce

```bash
./OrcaSlicer_Linux_AppImage_Ubuntu2404_V2.5.3.AppImage --appimage-extract
# edit Metadata/project_settings.config in a copy of the 3MF (and the Application metadata in 3D/3dmodel.model)
xvfb-run -a squashfs-root/AppRun --datadir /tmp/orca-dd --slice 1 --outputdir out case.3mf; cat out/result.json
```

Host libraries: those in this repo's `Dockerfile`, plus `libopengl0`.

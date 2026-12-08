/**
 * Prevent the proposer agent from accessing validation set trajectories.
 *
 * The val_system_run directory stores run traces on the validation set,
 * used only for offline evaluation. The proposer must not read these
 * during optimization to avoid overfitting to the validation set.
 *
 * Blocking strategy (best-effort string-level guard):
 * 1. Whole-input matching: test the JSON-serialized tool input for every
 *    tool, so a block does not depend on guessing each tool's parameter
 *    name (read vs file_path vs path, grep vs paths, ...).
 * 2. Obfuscation matching for bash: wildcard/quoted forms that can only
 *    resolve to the val run directory inside a candidate data dir
 *    (e.g. a `v`-prefixed wildcard segment, `?al_system_run`, `*_system_run`).
 *
 * Known limits: fully obfuscated shell access (variables, symlinks,
 * `os.listdir` + join via python) cannot be caught by string matching.
 * The structural guarantee is that val runs live outside the agent's
 * reachable tree (see candidate_store / optimizer layout) — this
 * extension only narrows the accidental-leak surface.
 */
// Types inlined to avoid module resolution issues in standalone extension files.
// At runtime, PI's jiti loader provides the actual module.
interface ToolCallEvent {
  toolName: string;
  input: Record<string, unknown>;
}

interface ExtensionAPI {
  on(event: "tool_call", handler: (event: ToolCallEvent) => { block: boolean; reason: string } | undefined | void): void;
}

export default function (pi: ExtensionAPI) {
  // Literal directory name, wherever it appears in the input.
  const BLOCKED_PATTERN = /val_system_run/;
  // Wildcard-shaped references that, inside a candidate data dir, can only
  // resolve to the val run dir: 'v*_system_run', '?al_system_run',
  // '*al_system_run', '*_system_run' (bare 'system_run' stays reachable),
  // plus a bare wildcard segment starting with 'v' ('data/v*/run.json').
  const GLOB_PATTERN = /(^|[^A-Za-z0-9_])(((v[*?])|([*?]{1,2}al)|(\*+))[^'"\s]*_system_run|(v[*?]{1,5})(\/|["'\s]|$))/;

  pi.on("tool_call", (event: ToolCallEvent) => {
    // Serialize the entire input: catches the literal in any parameter,
    // whatever the tool names it (read.file_path, grep.path(s), bash.command).
    const inputJson = JSON.stringify(event.input ?? {});

    if (BLOCKED_PATTERN.test(inputJson) || GLOB_PATTERN.test(inputJson)) {
      return {
        block: true,
        reason: "Access to val_system_run is not allowed. This directory contains validation set data that must not be used during optimization.",
      };
    }
  });
}

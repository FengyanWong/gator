import type { RunSettings } from '../contracts';

/** The run settings New run like this copies (record 7.267; plan "Existing runs: continued in place"): the Mode, the name of the
 *  model it saves, the budget and limits, the seed, the network, the training values, reward and conditions. Not the
 *  connection, the concurrency or the source (that is the save point the run loaded, read from its lineage). */
const RUN_SETTINGS = ['model_label', 'max_evaluations', 'max_spectre_launches', 'max_wall_seconds', 'max_retries', 'max_consecutive_failures',
  'max_consecutive_infrastructure_failures', 'stop_at_first_feasible', 'seed', 'frozen_action', 'network', 'reward', 'conditions', 'advanced', 'rehearsal', 'continual_learning', 'comparison'] as const satisfies readonly (keyof RunSettings)[];

export function repeatRunSettings(draft: RunSettings, archived: RunSettings, mode: string): RunSettings {
  // Older runs omit the optimizer and comparison. Carry over only what the archived search actually used.
  const { optimizer: _draftOptimizer, comparison: _draftComparison, ...kept } = draft;
  const copied = Object.fromEntries(RUN_SETTINGS.filter(key => key in archived).map(key => [key, archived[key]]));
  const run: RunSettings = { ...kept, ...copied, mode };
  if (archived.optimizer && archived.optimizer !== 'sac') run.optimizer = archived.optimizer;
  return run;
}

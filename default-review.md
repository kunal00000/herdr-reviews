Review the PR #{number} holistically and adversarially, assuming I’m coming in cold. First explain the intent in plain language. What problem are we solving, how did it work before, and what changes for the user or caller? For a stack, explain where this PR fits. Flag missing context or uncertain intent.

Check correctness against that intent first. Trace the full diff through affected callers and tests. Look for concrete regressions, especially around existing data, backward compatibility, partial failures and rollout where relevant. Try to disprove each suspected issue against the code before raising it.

Then ask what’s minimally required to achieve the same outcome. Look for duplicated behavior, unnecessary abstractions, over-defensive checks and hard-to-follow logic. Suggest a simpler approach when it preserves the required behavior and materially improves readability or maintenance.

Give me concise inline review comments, most important first. For each, describe the triggering scenario, impact and smallest fix. Distinguish blockers from optional simplifications. Skip speculation, style nits and padding. Say what you verified and what remains uncertain.

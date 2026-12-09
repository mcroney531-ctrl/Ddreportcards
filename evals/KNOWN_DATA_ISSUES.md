# Known data issues in the legacy tools (found in eval r1-1)

These are recorded as separate correctness issues. They are deliberately **not** fixed during the
R1′/R2/R3 experiment, so every rung reads the same tools. Both arms of each comparison see them.

## get_player_stats
1. **`games_missed` counts games not in the player's own ESPN log, not games he was unavailable for.**
   - A backup who simply didn't play shows "missed" games: Mendoza in r1-1 showed `games_played: 6`, `games_missed: 6`. One answer turned that into a benching that never happened.
   - A player on IR whose log stops shows almost none: Harvey, on IR since week 7, showed `games_missed: 1`.
   - The tool has no notion of starts, depth role or inactive status, so models read `games_played` as starts.
   - `get_player_profile` replaces this with per-game status from the team schedule (`played` / `no_stats` / `no_record`, plus `involved`).
2. **`ESPNQBRating` isn't a rating.** Its values run into the hundreds and thousands (Nix's season value: 2754) and it sits next to the real `QBRating` and `QBR`. No r1-1 answer quoted it, but it is a trap.
3. **`totalOffensivePlays` counts plays credited to the player, not snaps or game length.** In r1-2 the baseline read Rudolph's 16 plays in a 15-attempt start as "a very short outing… rotation or a short leash". No legacy tool returns snaps.
4. **Season totals carry no draft capital.** Draft round and pick appear in no legacy tool's output, so a model can only get them from memory. The profile returns `identity.draft`.

## get_team_roster
5. **Stale Sleeper entries listed as "Active" without a depth order.** The Pittsburgh QB list in r1-1 included long-retired players. Only entries with a `depth_chart_order` reflect the current depth chart. The profile's position group uses the depth chart only.

## App news block (production behaviour, not a tool defect)
6. **Every turn's news block carries `[your roster]` headlines,** and models sometimes volunteer them off-topic. In r1-1, an unrelated injury update was added to a Nix/Mendoza follow-up. This is grounded, so it isn't a fabrication. It is a relevance issue for the follow-up behaviour work.

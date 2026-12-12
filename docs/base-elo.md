# Base Elo

Base Elo measures layout difficulty within a district. Conceding fewer stars than expected raises
the estimated difficulty. A player and a base both rated 1200 can have different expected results
in different districts. Matchmaking still selects tiers from the two players’ ladder ratings.
Base Elo never changes a player’s rating, a layout’s tier or the match selection rules.

## Attacker adjustment

Fit the whole public catalog together. Estimate a district baseline D, a career effect C for each
attacker, a season effect F for each attacker and season, and a layout effect L. Each effect is
estimated from the stars left over after accounting for the others. Pull both attacker effects
toward zero with three observations of weight each and the layout effect with five. This lets a
returning attacker carry skill into a new season while allowing their current form to change.

The forecast weights come from 6,858 weekly predictions across seasons 12–14. The evaluator bounds
predicted stars to the interval from zero to three. Only the calibrated layout contribution enters
Base Elo, so the district and attacker adjustments are applied once.

```text
Expected stars = 0.08153 + 0.95678 × D + 0.70607 × (C + F) + 0.90072 × L
Internal rating = 1000 − 400 × 0.90072 × L
```

In the 11 December 2026 replay, the model reduced star prediction RMSE from 0.5865 to 0.5730 on
2,931 later season 15 attacks. The corresponding order accuracy was 62.23% and 62.39% for same-player,
same-district, same-week pairs with different star outcomes. Treat the ordering as essentially tied.
The replay uses dated first encounters with earlier layout evidence. It does not validate new-base
starting estimates, historical undated rows or automatic tier moves.

## Starting Elo

When a layout enters the public bank, freeze the mean unrounded internal rating of ranked bases in
its approved tier across districts. Use the fit before starting adjustments so estimates cannot feed
back into the next generation. If a tier has no ranked peers, use its reference value below.

The fit already includes five observations of neutral weight. Replace that neutral contribution
with the frozen start S. Its influence fades to one third after ten observations and one seventh
after thirty. Here n counts eligible attacker-season observations.

```text
Adjusted internal rating = Internal rating + (S − 1000) × 5 / (n + 5)
```

## Display scale

The four reference points are the rounded unseeded tier means from 890 ranked bases on 11 December
2026, refitted with the career and seasonal model. Keep the scale fixed across deployments and seasons.

| Reference tier | Internal rating | Displayed Base Elo |
|---|---:|---:|
| Average | 866 | 950 |
| Good | 967 | 1050 |
| Great | 1011 | 1150 |
| Excellent | 1054 | 1250 |

Use the same straight-line interpolation for every layout. Extend the nearest segment outside the
table and round only the displayed result. An internal 989 is halfway between 967 and 1011, so the
display reads 1100. The reference tier names do not constrain the resulting number. Moving a base
alone never changes its rating. Current peer means for new admissions can drift over time.

At zero observations show the frozen estimate as provisional. Existing layouts without an estimate
have no score until their first valid defense. Renewals, tier changes and season boundaries preserve
the original estimate. Version 1 estimates remain in their original internal units. New admissions
write version 2. Both pass through the same display conversion without rewriting the database.

The public rating uses valid catalog history across seasons, including undated defenses. Each attacker
counts once per layout and season, with one average per attacker and layout in the unknown period.
Conflicting scores at the same earliest dated encounter do not qualify. The count shown on the board
is the number of different attackers across all periods. A new layout needs six for an official rank.
Hitrate retains the original six-defense requirement and lower-is-better ordering.
Both leaderboard views use the same [compact row format](bot-ui.md#ranked-rows).
For example, 🥇 **Ember** `41` → `2134` shows 41 distinct attackers and a Base Elo of 2134.
Use plain digits for the rating on the leaderboard and in `/base view`. Omit commas and the Elo suffix.

## Tier changes and review

Each change in quality appends a transition to `tier_history` in the same write as the quality.
Its length identifies the placement. A normal Helper draw saves that revision with the assignment.
Recording and correcting a result preserve the original revision and assigned quality. Good → Great
→ Good therefore creates three separate placements, even when a match finishes after both moves.

After a move, both review categories need eight distinct attackers from the latest placement.
Only defenses linked to a matching result, assigned quality and revision can qualify. Older verified
defenses still help estimate opponent skill and district difficulty through a separate layout offset.
They never fill the new placement's count or contribute directly to its adjusted hitrate.
The historical fallback uses older evidence from that placement only. Review retains its separate
seasonal fit and supply checks. It never uses the starting estimate or the displayed Elo.
Lifetime ratings, hitrate, the defense log and rotation history continue to include earlier placements.

## What persists

New public layouts store `elo_seed` with the original quality, rating and calibration version.
Missing tier histories are empty and missing revisions read as zero. Existing layouts keep their
legacy history until their first tracked move. No earlier move dates or starting tiers are inferred.

Normal pairing and challenge acceptance capture both participants’ `matched_elo` and
`highest_elo_at_match`. Permanent player results retain these optional snapshots. Existing missing
values stay unknown. Neither field influences official Base Elo or automatic selection.

The result operation freezes the layout identities by defending side and slot. The attacker's
district result retains `layout_id`, `defense_key` and `defended_at` alongside the assigned quality.
The base log stores `[attacker, stars, destruction, timestamp, defense_key]`. A resubmission preserves
the original time and assignment and replaces the keyed observation. An admin score edit updates the
linked defense in the edit transaction. Cancellation and archived deletion remove it. Only keyed rows
support exact correction after the original match disappears. Legacy rows remain readable, with no
invented snapshot or link. No backfill or new collection is required.

## Comparing future results

Run the evaluation as a separate process with a read-only MongoDB connection in `MONGO_DB_URL`.
The script does not read `.env`. Use the same deployment for both commands. The first command needs
completed, linked defenses collected after this version starts. Choose the end of the future test window
before freezing. Use a new local filename for every window.

```sh
python -m scripts.evaluate_base_elo --database elo_beta --freeze temp/base-elo-beta.json
python -m scripts.evaluate_base_elo --database elo_beta --score temp/base-elo-beta.json
```

The first command fits and freezes eight models. Six compare seasonal results alone and with career
performance, each with no rating input, match-time Elo or peak Elo at pairing. The seventh,
`carry_history_5`, tests combined career and seasonal performance with five observations of layout
shrinkage and no player Elo. The eighth, `calibrated_history`, applies the live forecast weights to
that fit. Older comparison files keep their original models. The local file includes
player and layout IDs and fitted coefficients. Keep it private and out of version control. The second
command evaluates later, first-time encounters with both real snapshots, on previously ranked layouts.
The evaluation uses only linked, tier-tagged public layouts with valid scores. It cannot evaluate
legacy Elo, private submissions, manual results without layout identities or Finals. It does not update
ratings, commands, recommendations or database records.

Compare `rmse` in stars (lower is better) and `accuracy` for pairs from the same attacker, season,
district and assigned tier (higher is better). Equal outcomes are excluded and tied predictions get
half credit. The script weights pairs by the reciprocal of the number of other layouts in the group.
Null metrics mean insufficient data. These models are experimental comparisons on a common linked
sample. The history control is restricted to that sample too, so its score can differ from the live
board with older records.

Keep the existing model unless the improvement over the best history-only control is useful and
replicates in a second independent future window. Check uncertainty by resampling whole attackers,
coverage by district and results for established players before deciding. Improved early-season
forecasts alone are insufficient to change the ranking. A separate review of subsequent defenses is
required before changing any tier recommendation policy.

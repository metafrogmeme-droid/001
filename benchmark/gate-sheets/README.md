# Gate sheets

One file per strategy agent, `<slug>.json`, where `<slug>` is the agent's
slug as in `/agents/<slug>`. The strategy lab writes a sheet when it has put
that agent's strategy through the gates, and the operator commits it as it was
written, then runs

    node app/scripts/sync_content.js

and commits the copy too. The agent's page on the website (`/agents/<slug>`)
shows the sheet in its Gate Passport, and the MCP tool `get_gate_sheet`
answers it (both read the copy in the `gate-sheets` folder under
`app/content`, through `app/lib/gate_sheets.js`).

Until a file exists for an agent, its page says **No gate sheet published
yet**. Nothing is shown in its place: no sheet is not a result.

## Format

```json
{
  "schema": "runeclaw.gate-sheet/1",
  "slug": "<the file name without .json>",
  "published_at": "<YYYY-MM-DD>",
  "gates": [
    { "id": "<gate id>", "status": "<pass | fail | info>",
      "date": "<YYYY-MM-DD>", "lab_commit": "<7 to 40 hex>",
      "note": "<optional, plain text, at most 280 characters>" }
  ]
}
```

| field | rule |
|---|---|
| `schema` | exactly `runeclaw.gate-sheet/1` |
| `slug` | equals the file name |
| `published_at` | a calendar date, not after the day the website reads it |
| `gates` | a non-empty list, one entry per gate reported, each gate at most once |
| `gates[].id` | one of the ids below |
| `gates[].status` | `pass` or `fail` for a blocking gate, `info` for an information-only gate |
| `gates[].date` | the day the check ran, not after `published_at` |
| `gates[].lab_commit` | the strategy lab's commit the check ran at, lowercase hex |
| `gates[].note` | optional; the lab's own words on the result, shown as written |

No other field is accepted. A sheet that breaks any rule is shown as **could
not be read**, with the rules it broke, and none of its results are shown:
part of a sheet is not the sheet.

A gate the sheet leaves out is shown as **not reported**, never as a fail or
a pass. The verdict line counts the blocking gates: **rejected** if any
reported `fail`, **passed every blocking gate** only if all of them reported
`pass`, and otherwise **incomplete**.

## The gates

The list is `app/public/js/strategy-gates.js`, which the homepage's "How we
test a strategy" section is held to.

| id | gate | blocking |
|---|---|---|
| `g1_in_sample` | G1 in-sample | yes |
| `g2_permutation` | G2 permutation test | yes |
| `g3_walk_forward` | G3 walk-forward | yes |
| `g4_walk_forward_permutation` | G4 walk-forward permutation | yes |
| `parameter_plateau` | Parameter plateau | yes |
| `cost_2x` | 2x-cost net check | yes |
| `delay_1bar` | +1-bar delay check | yes |
| `best_trade_removed` | Best-trade-removed check | yes |
| `random_entry_baseline` | Random-entry baseline | no, information only |
| `regime_split` | Regime split | no, information only |
| `survivorship` | Survivorship | no, information only |

`app/test/gate_sheets.test.js` checks every committed sheet against this
format, and checks that this table is the list in `strategy-gates.js`.

A result is changed only by running the check again. The re-run replaces the
file, and its rows carry the new date and lab commit; git keeps the earlier
sheet, so a result that changed shows in the file's history.

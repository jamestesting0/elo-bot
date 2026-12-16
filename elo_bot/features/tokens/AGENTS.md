# Tokens, Betting, Items & Match Stakes (`elo_bot/features/tokens`)

Owns token wallets, history, Final betting panels, shop/inventory, queued item activations, and `/match stake`.

## Wallets & betting UI

- `/tokens balance` and `/tokens inventory` default to the caller (`user` views another player; embed title uses their Discord handle).
- Settled bets format as ``**Won:** `x/y` → `%` `` and ``**Profit:** +1,250 🪙 · `+41.67%` `` (per Final on Final profile, overall on `/tokens balance` and Betting leaderboard). Token history labels use inline code (`` `Bet switched` ``). Locked match stakes appear separately from spectator bets.
- On your own `/tokens balance`: **History** / **Back** toggle in place preserving visibility (owner-bound); while betting is open, `"⚔️ Choose a match to bet on"` sits above History (lists open Final matches excluding your own, opens private betting panel).
- `/tokens add` and `/tokens remove` (LVL1) adjust Available tokens and record a `Manager adjustment` in History. Remove never takes more than Available balance.
- **Bet chooser & review:** List pools with whole-percent share (`Name · 26,501 🎟 (57%)`; omit share before first bet), current bet, Available Tokens, and Debt only when present. Review shows player, stake, Estimated Profit, and Debt when present (omit gross return and repeated wallet stats). Cancel review shows proposed refund.
- Final and token state-mutating buttons use `ignore_repeated_clicks` to silently ignore double clicks and clicks on superseded views.

## Shop, inventory & queued item activations (`items.py`, `item_management.py`)

- `/tokens shop` and `/tokens inventory` default public (`hidden:True` for private). Purchases require owner-only confirmation (`/tokens shop` with `item` + `amount` opens confirmation directly). Item emojis come from shared config when registered.
- Other players' inventories expose pagination only. Your own inventory includes a usable-item select → **Use** modal (Amount + District for District Choice) that redraws with the outcome, plus **Active Items** to inspect/disable unused activations and **Back**. Non-activatable items (`Retry Card`) appear in the shop and inventory counts only — never in the inventory use select or Active Items; they are consumed on demand by `/match retry` (auto-buying when 0 owned and tokens suffice).
- **Persistence invariants:**
  - Persist one record per activated copy; `activation_order` follows the wallet's version counter.
  - For queued activations, one item per category may be ready or reserved; finishing or disabling a copy promotes the oldest waiting copy in the same transaction.
  - Rank Protection allows one use per season.
  - Challenge Override issues one immediately redeemable code per copy (`active=False` armed state — never occupies an activation slot) and shows expiry privately. Legacy queued copies continue advancing through their original slot.
  - Bulk activation commits inventory deduction and all unit records in one transaction; each record stores `batch_size` (legacy default `1`) to reject retries with a changed amount.
  - Startup (`register_final_indexes`) creates `token_item_head` **before** dropping legacy `token_active_item_slot`. Downgrading requires returning waiting copies to inventory first.

## Match stakes (`stakes.py`, `stake_publication.py`)

- Available via `/match stake` from match thread creation until start. Replies privately and posts a thread offer pinging only the opponent.
- **Match Stake** accepts the displayed amount, appends `*Stake matched.*`, and removes buttons; **Pass** closes without moving tokens.
- Announcement **Notes** lists one line per player (`put 500 {TOKEN_EMOJI} at stake`, `matches the stake with 500 {TOKEN_EMOJI}`, or `went all in (500 {TOKEN_EMOJI})`), edited in place and reflecting actual held amount on short all-ins.
- Stake records store Discord message ID and `offer_revision`; publication recovers an already-sent message by its button IDs before resending. Accept/close verifies that binding inside the same transaction.

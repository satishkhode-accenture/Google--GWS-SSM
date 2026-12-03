# Live demo: analyst review screens

**Before the call (2 minutes)**

1. `python demo/selftest.py` must end with `Demo self-test passed.` It walks every step below through the API.
2. `python demo/run_demo.py`, then open <http://localhost:8765/review> in a browser (full screen, zoom 100%).
3. Press **Reset demo** (top right) so you start from the same place every time.

**What to tell the client first (30 seconds)**

- This is the analyst's side of the renewal automation: the system does the research and drafting, and
  stops at each point where a person has to decide. Each stop is one screen.
- It runs on **sample data**. Vector, Skyvine, Gemini, Chat and the database are stand-ins, so nothing
  leaves this laptop. The screens, the decision rules and the logic that moves a case along are the real ones.
- The blue banner says so on every screen. "What would have been sent" shows the calls a live system would make.

## Driving the demo from the chat panel

The review page has a **Demo assistant** chat docked at the bottom right (minimise it with the − button). It
fills in each screen for you using the values in the tables below, and the page switches to the next screen.

- `run` (or the **Run step** button): do the current step. `auto` / **Run all**: do every remaining step for the current account.
- `status`, `explain`, `outbox` (what a live system would have sent), `reset`.
- `contoso`, `adventure`, `fabrikam`: switch to the Part 2 cases.

The chat is scripted (no AI call). It sends the same decisions as the clicks below, through the same API.

## Part 1: one renewal from start to finish (Northwind Traders, ~8 minutes)

The queue lists the longest-waiting case first. Click **Northwind Traders**. After each step the next screen
appears by itself (the page refreshes); press **Refresh** if you are quick.

| # | Screen | What to point out | Do this |
|---|---|---|---|
| 1 | **Confirm the renewal baseline** | Three systems disagree on the contract end date and partner margin. The conflicts are listed with one-click choices. Nothing is built on a baseline you haven't confirmed. | Click **Use 2026-12-31 (Admin)** and **Use 10% (Oreo)**, then **Confirm baseline** |
| 2 | **Confirm pricing with the sales specialist** | Year-by-year discounts, agreed with sales; who, how and when is recorded. | Enter a discount for each of the 2 years on both rows, enter `maria.sales@example.com` under *Confirmed with*, method **chat**, then **Confirm pricing** |
| 3 | **Choose the legal entity and contact** | The agent found two past entities and will not guess. It shows why it is ambiguous. | Pick **Northwind Traders Inc**, then **Use this entity** |
| 4 | **Skyvine-approved pricing** | Rows are pre-filled from the order form and the pricing you just confirmed. Term length decides how many yearly discounts are needed. | Enter list prices **14.40** (BS) and **21.60** (BP), discounts as confirmed, approval ref `SV-3391`, then **Save approved pricing** |
| 5 | **Review the quote** | The quote built from that pricing, with a validation finding (a SKU with no entitlement) and its explanation. You cannot approve with an unacknowledged issue or a `[MISSING]` placeholder in the reason. | Tick the acknowledgement, then **Approve (shadow)** |
| 6 | **Who is the agreement with?** | Nothing is drafted with empty parties. | Bill-to `LE-100` / `BA-9`, ship-to `LE-100`, signer `C-1`, then **Draft the agreement** |
| 7 | **Review the agreement draft** | Cover note for the sales specialist; confirm it was agreed with the customer, or send it back for a re-draft. | Enter `maria.sales@example.com`, method **email**, then **Confirm the draft** (the other button, *Something's wrong: re-draft*, sends it back) |
| 8 | **Close out** | Draft update message; the case is only closed when you say Vector is closed. | Choose **I've posted it myself**, tick **I've closed the case in Vector**, then **Close the case** |

The case leaves the queue. Open **what would have been sent**: it is empty, because this case is in shadow mode
(the safe trial mode where nothing is sent anywhere).

## Part 2: the other accounts, each run end to end (~4 minutes each, or use the chat's `auto`)

Every account now has its own full run in the chat (`contoso`, `adventure`, `fabrikam`, then `auto`).

| Account | Steps | What is different |
|---|---|---|
| **Northwind Traders** | 8 | Shadow mode: nothing is submitted or sent. 2-year term |
| **Contoso Ltd** | 9 | Starts with a document the reader was unsure about: correct seats to 1250, confirm the end date. Then the same 8 steps; pricing uses the corrected seats |
| **Adventure Works** | 10 | Live case, 12-month term. The same 8 screens, plus two outside-system steps: the deal-room approval and booking and provisioning (the chat simulates them). Approving the quote **submits it to Vector**: open **what would have been sent** |
| **Fabrikam Inc** | 10 | Live case, 24-month term, has a Chat space. Same 10 steps as Adventure Works, but the close-out is **Post & close the case**: the post appears in the outbox, not in a real space |

## If they ask

| Question | Answer |
|---|---|
| Is this connected to our systems? | Not yet. The connectors are written but have not been run against real Vector, Skyvine, Firestore or BigQuery; that is the next step and needs access. |
| What stops two people overwriting each other? | A case can't be saved from an out-of-date copy: the second person is told to reload. Calls to Vector/Chat are recorded so a retry never repeats them. |
| Who did what? | Every decision is recorded with the signed-in analyst's email (verified through Google sign-in in a real deployment; fixed to a demo user here) and an audit trail. |
| What if the AI gets it wrong? | It only proposes. Entities and contacts must exist in past deals, numbers are validated, and the analyst confirms before anything is created or sent. |
| Can it send things by mistake in trial? | Shadow mode creates and sends nothing. A live deployment refuses to start without sign-in configured. |

## Troubleshooting

- Page shows an old state or you want to start again: **Reset demo**.
- Port in use: `set DEMO_PORT=8800` (Windows) or `DEMO_PORT=8800 python demo/run_demo.py`.
- Steps feel instant and you want a pause: `DEMO_DELAY=1.5`. Default is 0.8 seconds.

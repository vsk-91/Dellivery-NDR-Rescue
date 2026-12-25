# Walkthrough prep

## 1. Role-play: explaining a wrong reschedule to the ops head (Ritu)
*Say what happened, what it cost, what's fixed, what's different now. No excuses.*

"Ritu, on shipment AWB-X we booked Wednesday evening; the customer meant Thursday. That's my system's miss, and the courier made a wasted trip. I've already corrected it: the timeline shows the customer's exact words, what the agent understood, the confirmation message they replied YES to, and the single write we sent, so you can see where it went wrong. Here the customer's message was ambiguous ('parso' read as day-after-tomorrow while they'd said 'kal' earlier) and we confirmed in a message that showed the date, but they said YES to the wrong date. Three changes: confirmations already spell the weekday and date (I'd make the customer re-type the day for anything ambiguous), I'm changing any message that names two different days to go to the desk instead of guessing, and I'm adding wrong-write rate (desk reversals) as the first metric on your dashboard, with a hard stop at 1% for expanding brands. The idempotency key means this can't create a second booking, so the courier gets one corrected run, not two. Today the desk can see and reverse it in the console; I'll keep a list of every agent write this week for your team to spot-check."

## 2. Scoping trade-offs (the ones I'd defend)
1. Web chat instead of WhatsApp Business API: onboarding takes weeks; the logic and message contract are the risk, and the channel is an adapter.
2. Rules + templates, LLM only as masked fallback: safe (no invented promises), cheap, auditable; costs flexibility on unseen phrasings. LLM expands coverage later with the same safety shell.
3. Confirm-before-write on every outcome: one extra turn, far fewer wrong reschedules.
4. Never argue a "not ordered" claim: ops policy; one confirmation then RTO.
5. Per-conversation single write + idempotency key + verify-before-retry: couriers are penalised for duplicates, so I over-invest here.
6. Deferred: voice, auth, Postgres/multi-worker, real BSP integration.

## 3. What to measure in week 1
Contact within 30 minutes; response rate by language; outcome mix; **wrong-write rate**; re-attempt success of rescued shipments vs a held-out control (every 10th NDR stays with the desk); handoff reasons; opt-outs; ₹ per rescued vs the ₹10 ceiling; unrecognised-message log (feeds new rules).

# Discovery note: Dellivery NDR Rescue

*Sources: client brief, kick-off call (Ritu, Karan, Fatima), 2,000 NDR events, 300 sample conversations.*

## Problem in one line
About 18% of COD shipments fail on the first attempt. The 40-person desk in Gurugram reaches ~35% of those customers, usually after the courier has already marked the shipment for return. Each RTO costs the brand ₹150–200 and brands are leaving over RTO rates (31% on pilot brands).

## Users
| User | What they need |
|---|---|
| **NDR desk agent / Fatima** | See every conversation, jump in, trust that what the agent wrote to the TMS is right. |
| **Head of ops / Ritu** | One screen: how many contacted, rescued, how fast, what it costs per rescued shipment. |
| **Customer** (Hindi/Hinglish/Tamil/English, often angry) | A short, polite chat in their language that fixes the problem in 2–3 messages. |
| **Courier** | Never receives the same shipment twice in a run. |
| **Brand** | No promises it didn't authorise (refunds, discounts, free delivery). |
| **TMS team / Karan** | A well-behaved client: no hammering, no duplicate writes. |

## Today's process
NDR lands in the TMS → desk works a spreadsheet and calls → reaches ~35% → often too late (RTO already flagged) → outcome typed into the TMS by hand. No timeline, no language matching, no measurement of what works.

## Success metrics
Pilot targets (4 weeks, from the brief): **RTO rate 31% → <24%**, **re-attempt success >70%**, **median time to resolve <2h**, **cost per rescued shipment ≤ ₹10**.
Operational metrics we track from day one:
- *Contact within 30 min* of the failed attempt (brief's SLA), % of NDRs.
- *Response rate* by language and reason.
- *Rescued %* = (re-attempt booked + address fixed + prepaid switch) / contacted. *Re-attempt success* is measured one step later: delivered on the booked attempt.
- *Wrong-write rate* (desk reversals of agent write-backs) and *duplicate re-attempts* (target: zero).
- *Handoff rate* (no reply after reminder, abuse, unclear), *opt-out rate*.
- *Cost per rescued* = LLM + messaging cost / rescued; *₹ avoided* = rescued × ₹175.

## Scope (pilot)
1. Poll the TMS NDR feed (webhook accepted too, but it drops events, so polling is the source of truth).
2. Open a WhatsApp-style chat per NDR, chosen by failure reason; reply in the customer's language and script.
3. Collect one structured outcome: new slot, corrected address (house no., landmark, 6-digit pincode checked against the TMS pincode endpoint), prepaid switch, or RTO on firm refusal / "never ordered".
4. Confirm back, then write to the TMS with idempotency; keep a per-shipment timeline.
5. One reminder, then hand to the desk. STOP opts out through the TMS endpoint and is never messaged again.
6. Ops console: live list + filters, conversation view, human takeover, metrics. Per-brand config (tone, allowed actions, languages).

## Non-scope (and why)
- **Real WhatsApp Business API onboarding**: template approval is weeks of paperwork; the pilot proves the logic on a web chat with the same message contract. Channel is an adapter.
- **Refunds, discounts, free delivery, COD amount changes**: brand-owned; the agent states it cannot change prices and offers re-attempt or return.
- **Voice calls, courier re-routing, inventory**: later phases.
- **Disputing a "not ordered" claim**: ops said "don't fight"; one confirmation, then RTO.
- **Auth/SSO on the console** for the pilot; behind the client's network.

## Key trade-offs
- **Rules first, LLM second.** Day/slot/address/intent extraction is deterministic; an LLM is only called on masked text when nothing is recognised. Replies are templates, so the agent *cannot* generate a promise. Trade-off: new phrasings need template/rule work; gain: auditable, ~₹0 per conversation, safe by construction.
- **Confirm before write.** One extra message turn buys a large reduction in wrong reschedules (couriers are penalised for bad ones).
- **Idempotency over speed.** Every write carries an Idempotency-Key derived from AWB + action + parameters, and we read the shipment before retrying a write whose response was lost.

## Risks and mitigations
| Risk | Mitigation |
|---|---|
| Wrong or duplicate reschedule | Confirm-back; idempotent key; verify-before-retry; one write per conversation; Sunday/3-day window validated before write. |
| PII to third-party AI / logs (legal) | Masking before any LLM call; LLM disabled by default; timeline and logs store masked text only; phone masked in console. |
| Brand promise (discount) | Template-only replies + output filter that blocks promise words; "can't change prices" reply. |
| Spam / opt-out breach | Deterministic STOP check before NLU; opt-out stored per customer and sent to TMS; suppression at conversation start. |
| TMS flakiness / 30 rpm limit | Token-bucket per key, backoff with jitter, Retry-After honoured, pagination; minimal calls per conversation. |
| Abusive or off-topic customers | Close politely, no argument, no write-back; 3 off-topic turns → desk. |
| Language misread (Hinglish vs Hindi script, Tamil) | Script detection + marker words; reply in the customer's script; handoff on repeated confusion. |
| Customer says "never ordered" but brother ordered | One confirmation, then RTO per ops policy; visible in timeline for review. |

## Week-1 rollout: what we measure first
Contact-within-30-min rate, response rate per language, outcome mix, **wrong-write rate from desk reversals**, re-attempt success on rescued shipments vs a held-out control (every 10th NDR left to the desk), handoff reasons, opt-out rate, cost per rescued. Decision at end of week 1: widen to more brands only if wrong-write <1% and zero duplicate bookings.

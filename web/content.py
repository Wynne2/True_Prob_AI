"""
Site copy that is data rather than layout: FAQ, regions and the legal pages.

The legal pages are DRAFTS written by the product team, not by a lawyer. They carry a
"draft" notice on the site until an admin sets the ``legal_reviewed`` flag after a
qualified review. Replace the bracketed placeholders before launch.
"""

from __future__ import annotations

import os

from web.db import COSTS

REGIONS = (
    "Alabama,Alaska,Arizona,Arkansas,California,Colorado,Connecticut,Delaware,District of Columbia,Florida,Georgia,Hawaii,"
    "Idaho,Illinois,Indiana,Iowa,Kansas,Kentucky,Louisiana,Maine,Maryland,Massachusetts,Michigan,Minnesota,Mississippi,"
    "Missouri,Montana,Nebraska,Nevada,New Hampshire,New Jersey,New Mexico,New York,North Carolina,North Dakota,Ohio,"
    "Oklahoma,Oregon,Pennsylvania,Rhode Island,South Carolina,South Dakota,Tennessee,Texas,Utah,Vermont,Virginia,"
    "Washington,West Virginia,Wisconsin,Wyoming"
).split(",")
REGIONS.append("Outside the United States")


def blocked_regions() -> set[str]:
    """Regions where sign-up is refused (BLOCKED_REGIONS, comma-separated). Set after legal review."""
    return {r.strip() for r in (os.environ.get("BLOCKED_REGIONS") or "").split(",") if r.strip()}


FAQ = [
    ("What does True Prob AI do?",
     "It collects prices for the same event from several venues, removes the bookmaker's margin, and shows the "
     "resulting consensus probability next to each offered price. Where our statistical model has earned a weight "
     "in testing, it is blended in and labelled. You see where a price differs from the consensus and by how much."),
    ("Does it beat the market?",
     "We do not claim that, and our published results do not show it. On the lines we have graded so far, the "
     "no-vig market consensus has been at least as accurate as our own model, so the model's fitted weight is "
     "currently zero for most markets and the probability you see is the market consensus. The Performance page "
     "shows every graded date, including the losing ones, and each date opens a full line-by-line recap. You can "
     "narrow a day's table by win, loss or void for research; the day's totals and CSV still include every line."),
    ("Is this betting or investment advice?",
     "No. True Prob AI is a research and information tool: we do the math, you make the call. It does not take "
     "bets, hold funds, place trades or tell you what to do with your money. Any decision you make is yours."),
    ("What are credits?",
     f"Credits are usage units for this service. Opening one line's analysis costs {COSTS['prop']} credit, the full "
     f"board for a day costs {COSTS['board']}, an AI Advisor analysis costs {COSTS['advisor']} and the arbitrage "
     f"terminal costs {COSTS['arbitrage']} a day. Opening something you already unlocked is free. If today's slate "
     "has no lines posted yet, opening the board is not offered and nothing is charged; the AI Advisor is also "
     "refused without charge while the slate is empty, and a failed or empty Advisor analysis is refunded "
     "automatically. Credits reset each billing period, do not roll over, and have no cash value."),
    ("What happens when I run out of credits?",
     "Nothing is charged automatically and there are no overage fees. Actions that need credits stop and tell you "
     "so, and everything you already opened stays open for its day. You get a fresh allowance when your period "
     "resets, or straight away if you subscribe to a paid plan."),
    ("Can I cancel?",
     "Yes, any time, in the app: Account > Cancel or change plan opens the billing portal. No support email is "
     "required to cancel. You keep your plan until the end of the period you paid for, you are not charged again, "
     "and we email a cancellation confirmation."),
    ("When does my plan renew?",
     "Paid plans renew monthly on the renewal date shown in Account until you cancel. Account names the dollar "
     "amount of the next charge. Cancel any time in Account > Cancel or change plan (no support email required); "
     "you keep the plan until the end of the period you paid for, and we email a cancellation confirmation. "
     "Credits reset each period, do not roll over, and have no cash value."),
    ("What if I was charged after I cancelled?",
     "Cancel in Account > Cancel or change plan before the renewal date shown there. We email a cancellation "
     "confirmation when cancel is scheduled, and that period is the last one we bill. Credits have no cash value "
     "and are not refunded for cash. If a renewal still charged after a confirmed cancel, see the Refunds policy "
     "or Contact page and we will put it right."),
    ("What if my payment fails?",
     "Stripe retries the charge. Update your card in Account > Cancel or change plan (same portal as cancel). "
     "Paid access pauses while the invoice is unpaid; when payment succeeds you keep the plan. Credits have no "
     "cash value."),
    ("What is your refund policy?",
     "Your first payment can be refunded in full within 7 days if you used at most 25 of that period's credits. "
     "Renewal payments are generally not refunded, because you can cancel any time before the renewal date in "
     "Account > Cancel or change plan (no support email required). Credits spent on a failed or empty Advisor "
     "analysis are returned automatically. Credits have no cash value and unused credits are not refunded for "
     "cash. The Refunds page has the full policy."),
    ("How do I delete my account?",
     "In Account > Privacy, download your data if you want a copy, then enter your password and delete. That "
     "cancels any subscription immediately with no refund for the current period, erases your email, watchlist, "
     "preferences and analyses, and cannot be undone. An anonymous credit and billing ledger is kept where "
     "required."),
    ("Is arbitrage risk-free?",
     "No. Two venues can settle the same-looking question differently, prices move between the two orders, and "
     "an order may fill only partly. The terminal separates pairs whose both sides can be bought now from "
     "conditional ones, and it never places orders."),
    ("Who can use it?",
     "Adults aged 21 or over, in places where using sports and event-market analysis is lawful. You are "
     "responsible for following the law where you live and the rules of any venue you use."),
]

_COMPANY = "[LEGAL ENTITY NAME]"
_ADDRESS = "[BUSINESS ADDRESS]"
_UPDATED = "November 15, 2026"


def _page(title: str, body: str) -> dict:
    return {"title": title, "updated": _UPDATED, "body": body.strip()}


LEGAL = {
    "terms": _page("Terms of Service", f"""
These terms are an agreement between you and {_COMPANY} ("True Prob AI", "we"). By creating an account or using the
service you accept them.

## 1. What the service is

True Prob AI is an analytics and information service. It shows prices from third-party venues, probabilities
derived from those prices, statistical estimates, and written analysis generated by software.

It is **not** a sportsbook, exchange, broker, investment adviser or commodity trading adviser. We do not accept
wagers, hold customer funds, execute trades, or give advice tailored to your personal situation.

## 2. Who may use it

You must be at least 21 years old and able to form a contract. You may use the service only where doing so is
lawful. You are responsible for knowing and following the laws of the place you are in and the terms of any
third-party venue you use. We may refuse or end service in any region.

## 3. Your account

Keep your password private. You are responsible for activity on your account. One person per account; do not share
or resell access.

## 4. Plans, credits and billing

Paid plans renew automatically each month until cancelled. Prices and credit allowances are shown on the pricing
page before you pay. Credits are usage units for this service only. They have no cash value, cannot be transferred,
withdrawn or redeemed, expire at the end of each billing period and do not roll over. See the Subscription and
Refund policies, which are part of these terms.

## 5. No guarantee of results

Probabilities and analyses are estimates. They can be wrong, late or based on incomplete data. Past results do not
predict future results. We do not promise that using the service will make money, and our published results show
periods of losses. You alone decide what to do, and you bear all risk of loss. Read the Risk Disclosure.

## 6. Acceptable use

Follow the Acceptable Use Policy. In short: no scraping or bulk export, no reselling our output, no attempts to
break or overload the service, no use by or for minors.

## 7. Third-party data

Prices and statistics come from third parties and belong to them. They may be delayed or wrong. We do not control
those venues and are not responsible for them.

## 8. Intellectual property

We own the service and its content apart from third-party data. We grant you a personal, non-transferable licence
to use it for your own research while your account is in good standing.

## 9. Ending service

You may delete your account at any time in Account. We may suspend or end an account that breaks these terms or
the law, or to protect the service.

## 10. Disclaimers and limit of liability

The service is provided "as is" without warranties of any kind, to the extent the law allows. To the extent the
law allows, {_COMPANY} is not liable for lost profits, trading or wagering losses, or indirect damages, and our
total liability is limited to the amount you paid us in the three months before the claim.

## 11. Changes

We may change these terms. We will post the new version here and, for material changes, notify you by email at
least 14 days before they take effect.

## 12. Governing law and contact

These terms are governed by the laws of [GOVERNING STATE], excluding its conflict-of-law rules. Contact:
see the Contact page. {_COMPANY}, {_ADDRESS}.
"""),
    "privacy": _page("Privacy Policy", f"""
This policy explains what {_COMPANY} collects when you use True Prob AI and what we do with it.

## What we collect

- **Account data:** your email address, a salted hash of your password (never the password itself), the state or
  region you select, and whether you confirmed your email.
- **Usage data:** which features you used and when (for example "opened a board"), your credit ledger, your
  watchlist and your AI Advisor analyses.
- **Billing data:** our payment processor, Stripe, collects and stores your payment details. We receive only a
  customer reference, your plan, its status and renewal date. We never see or store card numbers.
- **Technical data:** a session cookie that keeps you signed in, and short-lived request counts by IP address
  used to block abuse. We do not use advertising cookies or third-party trackers.

## How we use it

To provide the service, charge for it, prevent abuse, answer support requests, measure which features are used,
and meet legal obligations. We do not sell personal data and do not use it for advertising.

## Who we share it with

Service providers that process data for us: Stripe (payments), our hosting provider, our email provider, and
OpenAI, which generates AI Advisor text from market data (we do not send it your identity). We may disclose data
when the law requires it.

## Fonts

Pages load typefaces from Google Fonts, which means your browser contacts Google when loading them.

## Retention

We keep account data while your account exists. When you delete your account we erase your email, password hash,
watchlist and analyses immediately, and keep an anonymous record of past credit and billing entries where we must
for accounting.

## Your choices and rights

You can change your password and delete your account in Account. Depending on where you live you may have rights
to access, correct, delete or port your data, and to appeal a refusal. Email us to use them; we answer within
30 days.

## Security

Passwords are hashed with scrypt, traffic is encrypted in transit, payment webhooks are signature-verified, and
access to administrative functions is restricted and logged. No system is perfectly secure.

## Children

The service is for adults 21 and over. We do not knowingly collect data from anyone younger.

## Contact

See the Contact page. {_COMPANY}, {_ADDRESS}.
"""),
    "risk": _page("Risk Disclosure", """
Read this before relying on anything in True Prob AI.

## The numbers are estimates

Every probability on this site is an estimate. Most are derived from market prices with the bookmaker's margin
removed. Where a statistical model contributes, the page says so and shows how much. Estimates can be wrong.

## We have not shown that the model beats the market

On the lines we have graded, the no-vig market consensus has been at least as accurate as our own model. Where
the model's tested weight is zero, the probability shown **is** the market consensus, and an "edge" against one
venue's price only means that venue is priced differently from the others. That is not independent evidence that
the price is wrong. Our Performance page reports every graded date, including dates on which flagged edges lost
money.

## You can lose money

Sports wagering and event contracts carry a high risk of loss. Most people who bet lose over time. Never risk
money you cannot afford to lose. Past results do not predict future results.

## Arbitrage is not risk-free

A cross-venue pair can lose when the two venues settle the question differently, when a price moves between your
two orders, when an order fills only partly, when a venue voids a market, or when fees and limits change. Displayed
order-book depth can disappear before you act. "Conditional" opportunities depend on an order that may never fill.

## Data can be late or wrong

Prices, injuries and statistics come from third parties and may be delayed, missing or incorrect. Each page shows
when its data was read. Check the venue itself before acting.

## AI-written analysis

AI Advisor text is generated by a language model from the numbers on the board. It can misread or overstate. It
is not personal advice and no human reviews it before you see it.

## No advice, no execution

True Prob AI does not provide betting, investment, legal or tax advice, and never places bets or trades.

## If gambling is a problem

Help is free and confidential: call or text **1-800-GAMBLER** (US), or visit ncpgambling.org. You must be 21 or
older to use this service.
"""),
    "subscription": _page("Subscription and Cancellation Policy", """
## Plans

Free includes 20 credits every 30 days. Pro ($29 per month) includes 200 credits per billing period and Power
($79 per month) includes 1,000. Taxes may be added where they apply.

## Automatic renewal

Paid plans renew automatically every month and your payment method is charged the plan price at each renewal
until you cancel. The price and renewal terms are shown at checkout before you pay.

## How to cancel

Go to Account, choose Cancel or change plan, then cancel in the billing portal. It takes under a minute in the
app and you do not need to email support. You can also email support and we will cancel for you.

## What happens when you cancel

Your plan and remaining credits stay available until the end of the period you already paid for. You are not
charged again. After that the account returns to the Free plan.

## Credits

Credits are usage units, not money. They reset at the start of each billing period, unused credits do not roll
over, and they cannot be transferred, refunded for cash or withdrawn. If an analysis fails on our side, its
credits are returned automatically.

## Changing plans

Upgrades and downgrades are made under Cancel or change plan (the billing portal). An upgrade takes effect
straight away and the price difference is prorated. A downgrade applies from the next renewal.

## Failed payments

If a renewal payment fails we email you and the payment is retried. Paid features pause until payment succeeds;
if it does not, the subscription ends and the account returns to Free.

## Price changes

We will email you at least 30 days before any price increase takes effect, and you can cancel before it does.
"""),
    "refunds": _page("Refund Policy", """
## First payment

If you are not satisfied, email support within 7 days of your **first** payment and we will refund it in full,
provided no more than 25 of that period's credits were used.

## Renewals

Renewal payments are generally not refunded, because you can cancel at any time before the renewal date. If you
were charged for a renewal you tried to cancel, or because of our error, contact support and we will put it right.

## Service problems

If the service was unavailable for a substantial part of a billing period, contact support for a prorated refund
or account credit. Credits spent on an analysis that failed are returned automatically.

## How refunds are paid

Refunds go back to the original payment method through our payment processor, usually within 5 to 10 business
days. Refunding a period ends the paid plan for that period.

## Your legal rights

Nothing here limits refund or cancellation rights you have under the law where you live.
"""),
    "acceptable-use": _page("Acceptable Use Policy", """
You may use True Prob AI for your own research. You may not:

- use it if you are under 21, or on behalf of someone who is;
- use it where sports or event-market analysis services are unlawful, or to break any law or any venue's rules;
- copy, scrape, crawl or bulk-export data, or use automated tools to access the service;
- resell, republish or redistribute our data, probabilities or analyses, or pass them off as your own service;
- share your account, or create multiple accounts to obtain extra free credits;
- probe, attack, overload or reverse-engineer the service, or try to access other customers' data;
- interfere with billing, credits or usage limits;
- upload or submit unlawful, abusive or infringing material.

We may suspend or close accounts that break this policy, without refund where the law allows. Report abuse
through the Contact page.
"""),
    "contact": _page("Contact and Support", f"""
## Support

Email **{{support_email}}**. We aim to answer within two business days. Include the email address on your
account; never send your password or card details.

## Billing questions

Receipts, invoices, payment methods and cancellation are in Account > Cancel or change plan. For refunds, see the
Refund Policy and email support.

## Privacy requests

To access, correct or delete your data, email support from the address on your account. You can delete your
account yourself in Account.

## Responsible gambling

If gambling is causing harm, call or text **1-800-GAMBLER** (US). Help is free and confidential.

## Company

{_COMPANY}, {_ADDRESS}.
"""),
}

# Daily Brief market times

The worker adds a weekday 09:15 IST source poll to the normal five-minute
cadence. A pre-open fetch that finishes after 09:15 is followed immediately by
another serial fetch. This polling boundary does not assert that a holiday is
a trading day, and it cannot eliminate provider delays. Existing workers adopt
the scheduler change on restart/successor; each data fetch already loads the
latest source-selection code. Yesterday's stock fields visibly say PREVIOUS
SESSION (or AWAITING TODAY'S QUOTE when the checked market state is OPEN).
Pre-open observations are not relabelled as regular-session opening quotes.

Older last-trade quotes are distinguished from failed refreshes. If fresh,
matching Google and Yahoo observations agree on the same old regular-session
trade in today's open session, field labels show `OLDER LAST-TRADE QUOTE`, the
actual quote age, and the source-check time. This is source agreement, not proof
of independent feeds or of a newer exchange trade. The quote's original time,
STALE validation and age limit remain unchanged. The evidence expires after ten
minutes without another matching source check; disagreement, a failed check or
a prior-session quote keeps the ordinary stale label.

## Refresh and company status safeguards

Company sync times retain each successful source retrieval even when the quote
value is unchanged. Quote timestamps remain the provider's actual observation
time. If the last retrieval is more than ten minutes old, the company line marks
market status stale and labels the last reported state; invalid, missing or
future retrieval timestamps cannot assert a current open/closed state.

Frontend tests use a fixed clock so refresh checks cannot fail just because they
run during India's pre-open window. The explicit opening-session and daylight
saving conversion fixtures still exercise their own dates.

## Index and currency reference

Google futures pages with different prices or displayed daily percentages at the
same quote timestamp are rejected as conflicting snapshots. Saved observations
retain their original timestamps and stale status until a usable quote arrives.
Futures daily changes use the provider's reported percentage when available,
avoiding rounding discrepancies from the displayed benchmark price.

Futures rows show the recent source-check time separately from the quote time.
Labels distinguish an old provider quote, conflicting snapshots, failed requests,
and an older response rejected by the existing regression guard. Source-check
evidence expires after ten minutes; neither a successful request nor a delay
changes the quote's original timestamp or thirty-minute freshness threshold.

Index, FX and commodity futures fetches compare both Google page formats and keep the newest actual
quote timestamp. Google beta index headers may omit currency because the value
is in index points; missing denominations are resolved only for the five exact
canonical index identifiers configured in the parser. Explicit conflicting
currencies and missing equity currencies still fail validation.

Currency pairs prefer Google's complete observation when it is within eight
minutes, including its own previous close for daily change. If Google is missing
or older, a Yahoo fallback is labelled on the dashboard with its actual source
time and same-source daily-change baseline. Never mix one provider's rate with
another provider's previous close. The existing anti-regression guard preserves
a saved newer observation during the transition until Google catches up. A Google
FX quote older than the saved observation cannot skip a newer Yahoo candidate,
even if Google is within the eight-minute age limit. Such a Yahoo fallback is
explicitly labelled as a quote-time regression fallback. Commodity futures keep
their exact Google continuous-series identity; no different Yahoo contract is
substituted. A genuinely old source quote remains stale.

## Current stock reference: Google Finance

Anthropic is tracked as ANT on Nasdaq in the United States tab. The configured
addition is seeded idempotently before normal source validation; no cap or daily
change is assumed before a valid source observation arrives.

For a US pre-market quote only, a reset Google zero header can use Yahoo's
regular-session previous close when symbol, issuer, listing, USD currency,
closing price and exact quote timestamp all match and the Yahoo check is current.
These fields explicitly identify Yahoo as their source. The exception preserves
Google's market cap and regular-session timestamp and never uses pre-market
percentage changes. Genuine zero and nonzero Google changes are unchanged.

The displayed market cap and daily gain/loss for all US, Asia and India stocks
use the matching Google Finance listing. Its regular-session header percentage
is preferred to recalculation from rounded prices; extended-hours changes are
not used. Legacy pages without that header retain same-source arithmetic.
Both Google page routes are checked and the newer quote snapshot is selected.
Yahoo/Nasdaq totals and Samsung share-count estimates are no longer substituted
into these displayed fields. They remain secondary diagnostic adapters in the
code described below. Google's cap remains indicative because share-class scope
and a cap-specific timestamp are not independently established.

Identity, listing, currency and freshness checks still apply. Older Google
observations retain newer Google fields as stale; missing fields retain only a
prior Google value as stale, otherwise show unavailable. Native HKD/KRW caps
appear with the USD conversion so readers can compare directly with Google.
The policy is recorded as `stock_reference_policy: GOOGLE_FINANCE_V1`.
The secondary-provider selection descriptions below document the adapters;
the final stock display selection above takes precedence over those adapters.

Indian company caps use Google Finance only, refreshed on the five-minute cycle.
The refresh validates issuer, NSE symbol, INR currency, positive finite values,
and quote/retrieval freshness. Caps remain INDICATIVE because share-class scope
and cap-specific timestamps are not independently confirmed. BSE data is not
requested, used as a reference, retained on failures, or published by this path.
A failed request retains only an earlier Google cap as STALE; otherwise the cap
is unavailable. Yahoo market caps are never substituted for Indian caps.
Google quote fallbacks can use fresh, matching-symbol Yahoo session metadata
while preserving Google prices and timestamps. Unknown sessions stay conservative.
Nasdaq can supply a direct INDICATIVE cap when Yahoo corroboration fails, only
with a matching issuer, exchange, regular-session date and price within 0.5%.
It provides only a date; metadata explicitly identifies the price-row timestamp
as the date-matching anchor, never as a Nasdaq cap-specific timestamp. Retained
Nasdaq caps keep their original provenance between rotating source checks.
USD/INR remains an indicative rupees-per-US-dollar quote; commodity conversion
multiplies USD benchmark values by this rate and marks FX older than 8 minutes
stale. Unsupported exchange-session states remain UNKNOWN rather than guessed.

Stock analysis uses these regional display zones:

| Tab | IANA zone | Display |
| --- | --- | --- |
| India | Asia/Kolkata | IST (UTC+05:30) |
| United States | America/New_York | EDT or EST, automatically for the quote date |
| Asia / Global Chips | Asia/Singapore | GMT+8 (UTC+08:00) |

The backend adds `display_timezone` and an offset-aware `source_timestamp_local`
to each regional stock. Original UTC source timestamps and exchange time zones
remain unchanged for validation and trading-session calculations. GMT+8 is a
common display zone for the Asia tab: Samsung trades in Korea (UTC+9), while
the BABA and TSM symbols are US-listed ADRs; their sessions retain their actual
exchange zones. Failed fetches retain their original quote time and stale status.

The production Actions worker refreshes and commits sources every 300 seconds
for five hours, then dispatches a successor. Scheduled runs at :02, :07, ... :57
UTC are a recovery trigger. Production workers cannot overlap; PR checks use a
separate concurrency group. To stop the automation, disable the workflow and
cancel its running/pending runs in Actions.

The hosted dashboard checks the public GitHub raw data every 60 seconds and
when a hidden tab becomes visible. It does not wait for a Pages build for each
data commit. Pages still publishes changes to the dashboard code. Local copies
read their local data files.

Market-cap and daily gain/loss cells now each show their own source-reported
trading-session date in the listing exchange's time zone, quote time in the
tab's display zone, and field-specific freshness/quality. A refresh or provider
observation time is never presented as proof of a new trading session. For
closed-market observations outside regular hours, a validated Google quote
establishes the session only when both price and previous close match exactly;
otherwise the session remains unconfirmed. Session dates are source evidence,
not inferred holiday calendars. Original provider/retrieval timestamps remain
unchanged. Market caps explicitly identify the lack of cap-specific timestamps;
converted caps also expose FX freshness. A cap from the matching closed session
is not rejected solely because a price provider reports a next-morning timestamp.

The header shows the actual completed source-check time and warns after ten
minutes without a refresh. Every tab displays quote timestamps and stale status;
individual indicative/stale fields remain labelled; stock market-cap and daily
change cells expose their session provenance visibly as well as in tooltips.
Daily gain/loss percentages round half up to two decimals while
the underlying source values remain unchanged. Equity tables identify BABA/TSM
as US-listed ADRs.
Source delays, market closures,
GitHub runner handoffs and outages can still delay quotes; five minutes is a
refresh target, not a real-time market-data guarantee. The worker uses standard
GitHub-hosted runners in this public repository. Review Actions billing before
making the repository private.

Refreshes retain a newer saved observation when a provider returns an older
quote, label the retained snapshot stale, and record the rejected source time.
The browser also retains its newer market snapshot if both endpoints lag.
Daily changes on corroborated rows are calculated from the same Google price
and previous close, with calculation inputs and timestamps in field metadata.
Market-cap cells show formatted values and GAIN/LOSS% cells show signed
percentage values, each accompanied by session/freshness labels. Missing data remains explicitly unavailable. Verification, source-time and FX
metadata remain in the data, and row-level quote status remains visible.
If an edit advances main during publication, the worker discards only its own
unpushed generated snapshot and fetches the latest branch before regenerating
data. It retries up to three times, then leaves the checkout clean and resumes
at the next refresh slot. It never force-pushes or rebases old market snapshots.
Other worker failures exit nonzero and save `work/refresh-failure.json`; successor
dispatch still runs after a worker failure, except when the run was cancelled.

Checks: `python -m unittest discover -s tests -v` and `node tests/frontend.cjs`.

Tech & AI News also shows the 20 newest open-licence text-generation models
from selected official Hugging Face publishers. Every market/news cycle checks
the model API; dashboard polling remains every minute. The list is independent
of news time windows and the 15 AI / 5 other-tech news quota. Dates are Hub
repository creation dates, not edit dates or independently verified release
dates. Only publisher-declared Apache-2.0, MIT, BSD-2/3, ISC and CC0 weight
licences qualify; restricted/unknown licences, gated models, adapters and
GGUF/GGML uploads are excluded. Open training data and training code are not
certified by this list. Provider failures retain saved models with stale labels;
checks older than ten minutes show a stale warning.

Free-source additions: Shenzhen Component (399001.SZ) uses Eastmoney when its
identity/scale-validated quote is newer and under 30 minutes old. It is labelled
indicative. TSM remains the US-listed ADR: its Yahoo market cap is corroborated
against Nasdaq with matching regular-session date/price and 0.01% cap tolerance.
Other US-listed equities (including BABA) request Nasdaq's public quote and
summary when Yahoo/Google caps disagree beyond Google's rounding interval or
Google has no cap. Symbol, issuer, exchange, currency, date and quote age must
match. Two concurrent tasks bound the extra provider load. Each refresh checks
TSM plus up to four other candidates, rotating larger conflict sets across runs.
Metadata distinguishes an unrequested Nasdaq check from a successful request.
Near matches up to 0.1% in cap and price, and 0.05% in implied shares (cap/price),
may select Yahoo's figure but remain INDICATIVE, with no verification claim.
These thresholds are fallback policy, not an accuracy guarantee. Implied shares
are a diagnostic, not independently confirmed shares outstanding. Older cap
observations cannot replace newer verified or stale caps. A corroborated cap may
replace a later indicative Google quote snapshot only within the same New York
date and the existing 20-minute source-skew limit: neither provider supplies a
cap-specific timestamp. The replaced indicative snapshot time is retained in
metadata. Neither agreement nor near agreement
proves that providers use independent underlying data.
Raw Yahoo/Google cap comparisons and Nasdaq failures are retained in field
metadata. USD ADR rows discard obsolete native-cap/FX fields. Samsung's company
cap is an explicit estimate: common price times reported common shares plus
preferred price times reported preferred shares, then KRW-to-USD conversion.
Each refresh reads Samsung IR's latest dated share-count table and chooses the
freshest valid Google or Yahoo regular-session price pair for 005930 and 005935,
independently of the row's price provider. The counts must total correctly and be no older than 180
days; both regular-session quotes must have the same Korean date and be within
20 minutes of each other, subject to the existing quote-age policy. The row
visibly labels common + preferred, estimate/stale status, and the share-report
date. Quarterly counts are not claimed to be live counts, so the cap remains
INDICATIVE even when prices agree. Failures retain only an existing company
estimate as STALE; an ambiguous provider cap is not a substitute. Class prices,
counts, report date, native cap and FX provenance are retained in metadata.
TSM records its NYSE ADS basis (one ADS represents five ordinary shares).
Official share-class references: [TSMC 20-F](https://investor.tsmc.com/sites/ir/sec-filings/2024%2020-F.pdf)
and [Samsung IR](https://www.samsung.com/global/ir/stock-information/listing-Info/).
HKEX/KRX/TWSE official live-cap feeds and paid APIs are not integrated.
Nasdaq supplies no separate cap timestamp. Failures preserve existing fallbacks;
per-run artifacts record free-source errors. Public endpoint availability is not
a guarantee of real-time data. Market-cap cells retain their numeric formatting.

Samsung class-price fallback: when the common quote uses Yahoo Finance, both explicitly identified KRX classes use Yahoo regular-session prices with the same freshness and timing checks. Market cap records its own class input timestamps; retained display prices are not substituted into the calculation.




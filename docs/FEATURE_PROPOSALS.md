# Feature Proposals

Use this file to capture new features, improvements, and possible replacements. The index gives each idea a one-line summary. The linked proposal records the reasoning, evidence, and decision.

## Proposal index

| ID | Proposal | Area | Status | Open decision |
| --- | --- | --- | --- | --- |
| FP-001 | [DeepSeek Search for Discovery](#fp-001-deepseek-search-for-discovery) | Discovery | Proposed | Can it lower cost without losing useful jobs from Brave or SerpApi? |
| FP-002 | [Brave-based job search](#fp-002-brave-based-job-search) | Discovery | Proposed | Do per-site morning searches find more fresh, verified jobs within the request budget? |

## How to add a proposal

1. Give the idea the next unused ID and a title that describes the change.
2. Add one row to the index. Use **Idea** for an early note, **Proposed** once there is a defined change, **Testing** during evaluation, and **Adopted** or **Deferred** once there is a decision.
3. Start with the problem, current behavior, proposed change, and expected benefit. Fill in the other sections as questions are answered. Use **To be checked** for unknown facts and **Decision pending** when the evidence is still open.

## FP-001 DeepSeek Search for Discovery

### Feature and status

**Proposed.** Evaluate DeepSeek Search as a paid web-search provider alongside Brave and SerpApi. Decide whether it should replace Brave web search, SerpApi web search, or neither. Evaluate SerpApi’s Google Jobs coverage separately.

### Why it’s needed

Lower the cost of finding relevant jobs with verified employer application destinations. The question is whether a lower-priced request yields enough usable jobs to reduce the cost per verified opportunity. Searches that mostly bring back duplicate, stale, or unverifiable listings can cost more per usable job even at a lower rate per request.

### Current behavior and limitations

Brave runs compiled X-ray web queries with a freshness setting. SerpApi supports both web X-ray queries and structured Google Jobs searches. The same posting can arrive from multiple providers. Discovery merges sightings and checks recency, eligibility, and destination proof before import. DeepSeek is currently connected as a chat model. Discovery has no DeepSeek Search provider. [Provider registry](../CODE/src/etl/discovery/registry.py) · [Discovery runner](../CODE/src/etl/discovery/runner.py)

### Proposed change

Add an opt-in DeepSeek Search adapter with a separate toggle and monthly request cap. Start with manual testing. Use the direct Search API and the private runtime credential `GCE_NEXT_DEEPSEEK_API_KEY`. Convert results into the existing `DiscoveryHit` format and run them through the shared filters, deduplication and destination verification. Show DeepSeek’s request usage, results and failures alongside the other providers. Use the existing JD extractor in the first version. Consider DeepSeek Fetch separately if it can recover usable descriptions from public postings the extractor misses. [DeepSeek Search API](https://api-docs.deepseek.com/guides/search/) · [Existing JD extractor](../CODE/src/etl/jd_extraction.py)

### Expected benefits

- Potentially lower web-discovery cost per verified opportunity if coverage holds up.
- Additional coverage if DeepSeek finds relevant employer postings the existing providers miss.
- A measured basis for deciding which paid search paths to keep.

### Trade-offs and limitations

- DeepSeek limits a search query to 128 Unicode characters and offers date operators. Use a provider-specific query builder that keeps the title, location and needed domain filters intact. Apply detailed criteria locally. Treat web-result dates as unverified posting age until the employer source confirms them. [DeepSeek query fields](https://api-docs.deepseek.com/guides/search/#search-api) · [Brave freshness](https://api-dashboard.search.brave.com/api-reference/web/search/get)
- A web result can help find a posting. It cannot establish an official employer destination or guarantee the job is still open. Google Jobs coverage and structured location data need a separate comparison before replacing that path.
- DeepSeek lists **$0.75 per 1,000 successful, non-empty direct Search requests** as of December 3, 2026. Fetch is billed separately at the same listed rate. Compare against the actual Brave and SerpApi plan cost used during the trial, including request limits and any minimum spend. [DeepSeek billing](https://api-docs.deepseek.com/guides/search/#billing)
- Send saved-search criteria to the provider. Keep Passport data, résumés and credentials out of queries and logs. Use the existing budget mechanism to bound spend, and track reserved or uncertain calls separately from confirmed billable results.

### How we’ll test it

1. Use synthetic responses to test valid and empty results, invalid authentication, rate limits, exhausted budget, duplicates across providers, and listings with missing dates or unverified destinations.
2. In a bounded manual trial, run the same saved searches against DeepSeek, Brave and the relevant SerpApi paths in a comparable time window. Record the query each provider received and use the same downstream filters. Include representative US and NL profiles and distinguish Google Jobs from SerpApi web results.
3. Compare billable requests, unique relevant jobs with verified employer destinations, posting ages, duplicate and skip rates, and latency. Use **total cost per unique relevant job with a verified destination** as the primary measure. When a provider yields zero qualifying jobs, report that outcome without calculating a cost per job.

### Rollout and rollback

Keep DeepSeek opt-in and out of scheduled runs during evaluation. If the trial shows lower effective cost and acceptable coverage, consider making DeepSeek the default web-search option and retaining Brave as a fallback. Decide separately whether to keep SerpApi’s Google Jobs path. Roll back by disabling DeepSeek and restoring the prior provider selection.

### Evidence and decision

**Decision pending.** Record the trial dates, provider settings, pricing used, and side-by-side results here before deciding whether to replace a provider. Promote DeepSeek only if it reduces effective cost and the review finds no material loss in relevant jobs, posting-age coverage, or destination verification. Keep any provider that contributes distinct, useful coverage at an acceptable cost.

## FP-002 Brave-based job search

### Feature and status

**Proposed.** Find fresh US data engineering postings from Ashby, Lever, and Workday each morning using Brave Search. Set a 900-request monthly app cap to leave room under the equivalent of 1,000 Search requests in Brave’s published monthly credits. [Brave plan and credit terms](https://api-dashboard.search.brave.com/documentation/resources/help-feedback)

### Why it’s needed

A combined query can return many links from one site and leave little visibility into coverage elsewhere. Searching each site independently makes it possible to see which sites return new opportunities and how many requests that coverage takes.

### Current behavior and limitations

The Brave adapter sends one compiled X-ray query with `count=10` and maps the search profile’s time window to Brave’s freshness parameter. Discovery already has a 900-request default monthly Brave budget, request accounting, and a SQLite sightings ledger. The proposed enhancement adds per-site queries, controlled pagination, a budget warning, and provider-specific handling of rate limits and credit exhaustion. [Brave adapter](../CODE/src/etl/discovery/providers/brave_p.py) · [Discovery settings](../CODE/src/workflow/discovery_settings.py) · [Recency logic](../CODE/src/etl/discovery/recency.py)

### Proposed change

1. Use the existing Discovery scheduler for the morning run in the owner’s configured time zone. Start with one query per configured domain, tag each result with its query domain, and keep the final destination evidence separate. Initial query pattern:

   ```text
   site:<domain> "data engineer" ("Python" OR "SQL" OR "Spark" OR "AWS") "usa"
   ```

2. Send `freshness=pd` for the past day or `freshness=pw` for the past week. Check actual posting age and closed status downstream where employer evidence is available. [Brave Web Search reference](https://api-dashboard.search.brave.com/api-reference/web/search/get)
3. Request `count=20` at `offset=0` by default. If the configured maximum allows it, fetch `offset=1` only when the first page returned 20 results, every URL was valid and unseen after normalization, Brave indicates more results are available, and the budget permits it. Cap the initial configuration at two pages per site, with one page enabled by default. Brave documents `count` from 1 to 20 and a zero-based page `offset` from 0 to 9. Pages may overlap. [Brave pagination reference](https://api-dashboard.search.brave.com/api-reference/web/search/get)
4. Reuse the SQLite sightings ledger to keep normalized URLs and their first-seen dates. Skip repeat URLs before repeated downstream processing, including duplicates within a page or across sites and pages. Preserve the existing opportunity identity rules for distinguishing a genuine repost from a duplicate. Confirm which Brave result data the account terms permit storing before persisting anything beyond the identifiers and operational metadata needed for deduplication. [Discovery ledger](../CODE/src/etl/discovery/ledger.py) · [Brave storage FAQ](https://brave.com/search/api/)
5. Reuse the shared request budget and reserve capacity before each page or retry. Warn once at 800 requests, which is 80% of the 1,000-request credit equivalent. Stop at 900. Record confirmed usage and uncertain requests separately, and reconcile the app counter with account-level usage when other clients share the plan. [Budget accounting](../CODE/src/etl/discovery/budget.py) · [Brave usage limits](https://api-dashboard.search.brave.com/documentation/guides/rate-limiting)
6. Handle Brave’s error code as well as its HTTP status. Stop on `402 USAGE_LIMIT_EXCEEDED` or `429 QUOTA_LIMITED` until the monthly reset. Stop on `402 CREDIT_EXHAUSTED` until credits are available. For `429 RATE_LIMITED`, wait for the applicable `X-RateLimit-Reset` window and make one bounded retry if budget remains. [Brave error and retry rules](https://api-dashboard.search.brave.com/documentation/guides/rate-limiting)

Illustrative settings. The implementation should map these to the existing saved-search, scheduler, and budget settings.

```yaml
brave:
  sites: [ashbyhq.com, lever.co, workdayjobs.com]
  keywords: ["data engineer", "senior data engineer"]
  freshness: pd
  count: 20
  max_pages_per_query: 1
  monthly_request_budget: 900
storage:
  seen_urls: existing_discovery_sqlite
```

`data engineer` is the initial search phrase. `senior data engineer` is an optional alternate for a later comparison. Searching both separately on every site would double the baseline request count.

### Expected benefits

- Show which ATS domains yield new, verified postings each morning.
- Avoid repeated JD processing for previously seen URLs.
- Keep typical usage near 93 requests in a 31-day month for three sites and one page each. Two pages on every site would use at most 186 for that schedule before retries, manual runs, or additional profiles.

### Trade-offs and limitations

- Three site-specific searches cost three calls before pagination. Compare their usable coverage and request cost with the current single-query approach.
- Brave freshness filters web pages by signals such as publication or modification date. It can narrow the search but cannot prove an employer posted the job in the last 24 hours or confirm that it remains open. [Brave freshness semantics](https://api-dashboard.search.brave.com/api-reference/web/search/get)
- The three initial domains define the pilot’s scope. A query constrained to one domain can miss postings hosted on another domain or company site. Measure Workday coverage before widening the domain set.
- Brave lists $5 per 1,000 Search requests and $5 in monthly Search credits as of December 3, 2026. The 900-request cap is an app safeguard. Account credits and any other use of the plan still affect the actual bill. [Brave Search pricing](https://brave.com/search/api/)

### How we’ll test it

Use synthetic responses for exact queries and source tags, `pd` and `pw`, full and partial pages, overlapping and previously seen URLs, budget limits and rollover, and each documented 402 and 429 outcome. Verify only eligible full pages dispatch an extra request and the counter stops all dispatch at the cap. Compare per-site and combined queries on the same saved profile in a small manual trial. Record unique relevant jobs with verified destinations, posting ages, and requests used per site before enabling the morning schedule.

### Rollout and rollback

Start with manual searches and one page per site. Enable morning runs through the existing scheduler after review of coverage and spend. Roll back by disabling the per-site option and restoring the combined query while retaining the sightings and usage records.

### Evidence and decision

**Decision pending.** The Brave parameter, billing, and error behavior above are documented. Record whether per-site queries improve verified job coverage enough to justify the extra requests. Use this baseline in the [DeepSeek comparison](#fp-001-deepseek-search-for-discovery).

## Copy-ready proposal template

```markdown
## FP-NNN Short feature title

### Feature and status

**Idea.** Summarize the change in one sentence.

### Why it’s needed

Who runs into the problem, and what are they trying to do?

### Current behavior and limitations

What happens today? Link to an observed example or the relevant code if available.

### Proposed change

What would the user see or do differently? Identify the smallest useful version.

### Expected benefits

What should improve, and how would we tell?

### Trade-offs and limitations

Record relevant costs, gaps, dependencies, or open questions.

### How we’ll test it

Describe one representative case and what result would count as success.

### Rollout and rollback

How would we introduce the change and return to the previous behavior if needed?

### Evidence and decision

**Decision pending.** Add evidence links and the reason for the final decision.
```

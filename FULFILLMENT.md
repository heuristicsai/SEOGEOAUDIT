# Fulfillment integration (SEO & GEO Auditor)

This tool is a **collector target** in the Heuristics subscription-fulfillment pipeline.
The website (`heuristicsaisolutions.com`) owns subscription, scheduling, human review, and
delivery; a **residential collector** invokes this tool to generate each report.

Full system doc and collector contract live in the website repo:
- `heuristics-ai-llc/docs/subscription-fulfillment.md`
- `heuristics-ai-llc/docs/residential-collector.md`

## Role

- **serviceId:** `seo-geo-monitoring`
- Invoked when a subscriber on the SEO & GEO plan is **due** for a run (the website's
  `/api/cron/run-due` reports due subscriptions; the collector pulls the list).

## Input (the subscriber's intake config, passed by the collector)

- `urls` — priority pages to monitor (1–50)
- `keywords` — optional keyword set (up to 50)
- `cadence` — `weekly` | `monthly`

This tool currently produces a **one-shot** audit; the fulfillment layer supplies the
recurring cadence around it (the website schedules; the collector re-runs per cadence).

## Output

- The SEO + GEO report PDF(s). The collector uploads to durable storage and `POST`s the
  result to the website's `/api/fulfillment/record`.
- Marked `pending_review` → a human approves in the website's `/admin` → **only then** is
  the subscriber emailed. **This tool does not email subscribers.**

## Runtime note

Runs on a **residential machine** (see the collector spec). The website's product page
promises weekly/monthly monitoring — this fulfillment layer is what delivers on that
recurring promise around the one-shot auditor.

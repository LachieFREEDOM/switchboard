# Provider terms check

@LachieFREEDOM · CyberFreedom.org

Checked 10 Dec 2026 by reading each provider's own public terms, privacy and docs pages (plain HTTP fetch and
keyword search; no AI read the pages). Three questions per provider, for what Freeway publishes:

- **names**: may we publish model names?
- **scores**: may we publish pass/fail, latency and availability numbers (a benchmark of sorts)?
- **quotes**: may we quote short passages (under 50 words) of their docs in `free_data_policy.json`?

A fourth question matters for running the probe, not for publishing:

- **probe**: does anything restrict a scripted nightly request (one fixed prompt per model) on free capacity?

Verdicts: `ok` = no restriction found, `flag` = wording that may apply, read it before relying on it,
`n/a` = no free models from this provider in the feed. Quotes are verbatim.

| provider | names | scores | quotes | probe |
|---|---|---|---|---|
| OpenCode Zen | ok | ok | ok | **flag** |
| OpenRouter | ok | ok | ok | ok (free endpoints not probed) |
| Groq | ok | ok | ok | ok within rate limits (not probed; not in feed) |
| Venice | ok | ok | ok | n/a: no free API tier |
| Chutes | ok | ok (explicitly allowed) | ok | n/a: no free models in feed |

## OpenCode Zen (OpenCode Console models)

- Terms of Use: https://opencode.ai/legal/terms-of-service (effective 25 Nov 2026). Privacy policy:
  https://opencode.ai/legal/privacy-policy. Model page: https://opencode.ai/docs/console/models/ (the old
  `/docs/zen/` URL redirects here).
- **names, scores**: no clause about benchmarks, performance publication or model names was found. Searched for
  "benchmark", "publish", "evaluat", "trademark".
- **quotes**: the legal pages say "The documents live in OpenCode's public repository, so every change has a
  diff." The restriction "copies or stores any significant portion of the Content" defines Content as your Input
  and the model Output, not the docs. Short quotes of the docs: ok.
- **probe (flag)**: the restrictions list includes "automatically or programmatically extracts data or Output
  (defined below)" and "any processes that run or are activated while you are not logged into the Services, or
  that otherwise interfere with the proper working of the Services (including by placing an unreasonable load on
  the Services' infrastructure)". The list reads as anti-scraping, and one request per model per night through the
  official `opencode` CLI is ordinary use of the product, but the words "programmatically extracts ... Output"
  could be read to cover any scripted request. Freeway v1 ranks only; the probe is a separate step a person
  starts. Decide before scheduling it nightly. The free-model probe also stores no Output, which is the part the
  clause protects.
- Data policy source for the table: the Privacy section of the models page, "Our providers follow a
  zero-retention policy and do not use your data for model training, with the following exceptions:" followed by
  per-model exceptions. Only models with their own stated terms get a tier above `non_private`.

## OpenRouter

- Terms: https://openrouter.ai/terms. Privacy: https://openrouter.ai/privacy. Provider logging docs:
  https://openrouter.ai/docs/guides/privacy/provider-logging.
- **names, scores**: no benchmark or publication clause found. The anti-automation clause is scoped to the site:
  "develop, support or use software, devices, scripts, robots or any other means or processes (such as crawlers,
  browser plugins, add-ons or any other automated technology) to scrape or copy any information on the Site or
  the Services". Freeway reads only the public models and endpoints API, which is the documented way to list
  models.
- **quotes**: no restriction found. Short quotes of the privacy page are used in the table.
- Flow-down: "You are solely responsible for reviewing the Model Terms applicable to each Model before accessing
  or using that Model". Each :free endpoint carries the upstream provider's terms, which is why the table names
  the upstream provider per row.
- Data policy: "Some Model Providers may use your Inputs and Outputs for model training or improvement." and, in
  the docs, "There are separate settings for paid and free models. Wherever possible, OpenRouter works with
  providers to ensure that prompts will not be trained on, but there are exceptions." Every OpenRouter :free row
  in the table is `non_private`.
- Upstream providers behind the :free endpoints in tonight's feed (from the public endpoints API): Google AI
  Studio (gemma, lyria), Liquid (lfm), Nvidia (nemotron), Google Vertex plus Meta (muse-ember). Google's terms:
  "Do not submit sensitive, confidential, or personal information to the Unpaid Services." NVIDIA's API Trial
  Terms (PDF) section 3.3: data collected includes "User Content and Generated Content to improve NVIDIA products
  and services, including AI models."

## Groq

- Services Agreement: https://console.groq.com/docs/legal/services-agreement. Acceptable Use and Responsible AI
  Policy: https://console.groq.com/docs/legal/ai-policy. Your Data: https://console.groq.com/docs/your-data.
  Website Terms of Use: https://groq.com/terms-of-use (covers the websites, not the API).
- **names, scores**: no benchmark or publication clause found in the Services Agreement or the AUP. The website
  terms forbid bots and scraping of "the Websites" only. Groq's own privacy policy says Groq "may disclose
  performance benchmark data" of its own, which is about Groq, not a restriction on users.
- **quotes**: no restriction found.
- **probe**: the AUP forbids use "beyond published parameters, rate limits, or use limitations, including by
  registering multiple accounts". One request per model per night is far inside the free-tier limits. Groq is not
  probed in v1 (it needs a key; the probe reads none).
- Data policy: "Groq is not permitted to use Inputs or Outputs for training or fine-tuning any AI Model Services
  or other models, unless explicitly granted permission or instructed by Customer." and "By default, Groq does not
  retain customer data for inference requests." with logging "for up to 30 days" for reliability or abuse unless
  Zero Data Retention is turned on in Data Controls. Table tier: `no_training` (default settings).

## Venice

- Terms: https://venice.ai/legal/tos. Privacy: https://venice.ai/legal/privacy-policy. API privacy docs:
  https://docs.venice.ai/overview/privacy. Pricing: https://docs.venice.ai/pricing.
- **names, scores, quotes**: no benchmark, publication or quoting clause found. Searched for "benchmark",
  "publish", "evaluat", "compet", "disclos".
- **probe**: n/a. "There is no unmetered API tier, and a paid Venice plan does not include free or unlimited API
  usage." The watcher's `venice_free` list is empty, so no Venice model is ranked. Paid Venice use is outside
  Freeway.
- Data policy, for reference: "Venice does not store or log prompt and response content for normal inference",
  and for models marked Private "we operate a zero data retention policy with our model providers".

## Chutes

- Terms: https://chutes.ai/terms. Privacy: https://chutes.ai/privacy.
- **scores**: explicitly allowed: "You may use Outputs to evaluate, benchmark, test, and monitor Models and your
  own products."
- **names, quotes**: no restriction found.
- **probe**: n/a. The watcher's `chutes_free` list is empty tonight, so no Chutes model is ranked.
- Data policy, for reference: "Chutes does not use your prompts or outputs to train, fine tune, or improve any
  model." and "Chutes does not log, store, or persist the content of your API requests or responses on Chutes
  systems, subject only to the limited exceptions in Section 6.3." Third-party platforms serving a Standard
  Model "may filter, block, or briefly retain content".

## What this does not cover

Terms change. `check_policy.py` catches a changed data-policy quote; nothing here re-reads the terms pages. Re-do
this check before publishing a new shortlist if a provider's terms date has moved. This is a reading of public
pages, not legal advice.

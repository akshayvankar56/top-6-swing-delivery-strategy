# Swing Intelligence — paper-only research foundation

This repository runs an NSE equity swing **research and virtual portfolio** app in a cloud environment. It has no broker order code. Your existing Kotak Neo holdings are never read, transferred, or changed.

## Public web dashboard on Render

The repository includes a Docker image and a Render Blueprint that requests only a `free` web service. [Deploy this repository to Render](https://render.com/deploy?repo=https://github.com/akshayvankar56/top-6-swing-delivery-strategy), sign in, connect GitHub, and review the service before creating it. **Do not accept a paid plan or add a payment method merely to deploy this project.** If Render does not offer a free instance, stop and use another host. Set a strong `SWING_PUBLIC_PASSWORD` in Render's secret environment variable field; the public site refuses requests until it is set. The default username is `owner`. Do not put this password or a Kotak key into GitHub or chat.

Render will assign the actual `https://…onrender.com` address after deployment. This repository cannot know or reserve it in advance. The URL is publicly reachable but the dashboard and APIs require the username and password over HTTPS. The only unauthenticated path is a minimal `/healthz` status check.

This free web service is a **research portal**, not an always-on market scanner. Free instances may sleep when idle, and local files can disappear on restart or redeploy. Supabase holds paper records and scheduled reports. A GitHub Actions workflow requests `/healthz` every 20 minutes to wake the Render service, whose background cycle then works in bounded batches. GitHub schedules can be delayed or skipped and Render can sleep or restart, so this is best-effort automation, not guaranteed 24/7 operation or continuous SFeed monitoring.

The portal can download both a current stock list and a saved stock-by-strategy CSV. The scheduled worker saves a dated comparison in Supabase, including the trade count and win percentage for all six strategies on every loaded stock. A win means a historical simulated trade finished with positive net return after estimated costs; the percentage is not a forecast of future success. The portal displays the last completed time and any worker issue so a missed job is visible. Running the site on `localhost:3000` in Codex Cloud does not guarantee 24/7 availability: the cloud task can stop or be replaced.

Observed in a local Docker smoke test: the idle Python server used about 57 MB process RSS, and the built image was about 299 MB. A planning allowance for this demo site is **1 vCPU, 512 MB RAM minimum, 1 GB preferred**; local disk under 1 GB before importing market data. Personal dashboard bandwidth is expected to be modest but has not been measured. A 1,000-instrument live feed has **not** been benchmarked for network or memory use, so these web-server figures must not be used to size the full scanner.

## Current status

The dashboard, six independent experimental pattern detectors, confirmed swing zones, historical CSV import, Kotak read-only data adapter, daily historical chunking, virtual ledger, single-symbol backtest, chronological research split, research leaderboard, return heatmap, paper entry gate, and SFeed quote worker are implemented. The dashboard starts in **fictional demo mode** and every demo series is labeled. A Supabase-backed Kotak history sync replaces demo data with verified NSE cash EQ symbols. The scheduled worker attempts to fetch the official NIFTY 500 constituents and cross-check them against Kotak's cash master before adding up to 20 missing symbols per cycle. It refreshes stored candles after close, records quote snapshots during trading hours, and saves a dated comparison of all six strategies across every loaded symbol. The UI displays the comparison automatically, without per-stock backtest buttons. Automated entries are disabled because no strategy has been validated with genuine out-of-sample data. The virtual ledger, guarded entry engine, and quote exit handler are testable, but the dashboard has no order-entry endpoint.

The following are **not yet verified or complete**: successful NIFTY 500 download from Render, full 500-symbol coverage, actual 1,000-stock coverage, market-cap ranking, corporate-action adjustment, authoritative holiday schedule, exchange-timestamp fidelity, trading charge rates for your plan, walk-forward strategy validation, multi-symbol portfolio backtesting, actual live paper-entry automation, and two months of paper performance. No positive return or winning probability is claimed.

## Run in this cloud environment

```bash
cd /workspace/top-6-swing-delivery-strategy
python -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/python -m pytest -q
.venv/bin/python -m uvicorn swing.app:app --host 0.0.0.0 --port 3000
```

Open the cloud environment's port 3000 HTTP preview after it is configured. `GET /api/health` and `/api/scan` are smoke checks. SQLite state lives at `data/swing.sqlite3`, which is ignored by Git. The server can be restarted without losing virtual ledger state. The browser is not responsible for running the market feed.

The dashboard's **Connect Kotak** form accepts a consumer key, verifies the official `scrip_master(exchange_segment="nse_cm")` SDK request, and then encrypts the key in the private Supabase schema. Encryption uses AES-GCM with a key derived by scrypt from both the Render portal password and the Supabase database password. An existing short portal password no longer blocks saving. Changing either password requires reconnecting Kotak. The key is never returned by the API, included in GitHub, or logged by this app. **Remove saved Kotak key** under **More details and controls** deletes it. A successful connection loads six starter equities if no history exists, then the unattended worker attempts the official NIFTY 500 universe. Quote snapshots are saved during trading hours and displayed against completed-candle signal strength. This is not a continuous feed or intraday signal validation. The key test does not confirm TOTP/MPIN authentication, SFeed, 1,000 subscriptions, or order permissions. Do not paste the key into chat.

### Leaving demo mode on the public portal

1. In Render → `swing-paper-portal` → Environment, check that the five `SUPABASE_DB_*` values are present, especially the secret database password. The portal's **System health** must show `supabase_postgres (available)` before syncing. If unavailable, its safe reason code helps locate a DNS, password, TLS, or network issue without showing credentials.
2. In **Connect Kotak once**, paste the consumer key and click **Connect Kotak**. Check for **Connected! Your key is saved.** The six starter symbols already loaded do not need to be downloaded again. You can instead set `KOTAK_CONSUMER_KEY` as a secret Render environment variable.
3. After at least 220 candles are stored, the badge changes to **PAPER ONLY · KOTAK HISTORY** and the scanner replaces demo symbols with synced real symbols. The worker then attempts NIFTY 500 expansion and shows target count, saved symbol count, last run, and any issue in **Unattended research status**. The strategy table and saved quote comparison load automatically when you return. The score does not update from each quote.

Historical bars are unadjusted and scheduled comparisons are research only. This workflow does not create a continuous live feed, a proven winning strategy, or automatic paper entries. The two-month paper performance period has not started. The public site stays protected by its separate Basic-auth password. Do not put either secret in GitHub or chat.

### Supabase journal

The paper ledger can use the private `swing_private` schema of a Supabase Postgres database. Set `SUPABASE_DB_HOST`, `SUPABASE_DB_PORT`, `SUPABASE_DB_USER`, `SUPABASE_DB_NAME`, and `SUPABASE_DB_PASSWORD` in secure cloud environment settings, then apply them to this chat. No database password belongs in Git, a command line, or this document. The app now uses Supabase's documented `sslmode=require` default: traffic is encrypted, but server identity is not verified. To enable identity verification, download the project root certificate from **Supabase → Database settings → SSL Configuration**, mount it as a file, and set `SUPABASE_DB_SSLROOTCERT` to that file path; this selects `verify-full`. The earlier public `certifi` bundle caused `tls_failed` with this project's pooler. When all bindings are present, it selects Supabase; if the connection fails, the dashboard remains available but paper trading is paused rather than switching silently to local data. With incomplete bindings, the dashboard stays in clearly labeled local SQLite mode and the live paper worker pauses.

For this project, use the **Session pooler** values supplied from Supabase Connect: host `aws-1-ap-southeast-1.pooler.supabase.com`, port `5432`, user `postgres.ewtbbzjemofldvmmllhy`, and database `postgres`. The direct database host did not resolve from this Codex cloud machine. The pooler host is saved in the environment draft but has not reached the current runtime; its connection remains unverified. The local journal currently has no positions or completed trades to migrate.

For local SQLite mode, export a consistent virtual-journal backup with `.venv/bin/python -m swing.cli backup-journal /workspace/shared/paper-journal-YYYY-MM-DD.db` using a new filename. The backup contains virtual account records and is private; do not commit it to GitHub. This local export is a stopgap until the Supabase connection is tested. Cloud instance replacement may otherwise lose records created after the environment snapshot.

For Windows, run `setup.bat`, then `start.bat` in a terminal. Close it with Ctrl+C. Python 3.11 or newer is required.

## Historical data

Import a vetted CSV with `timestamp,open,high,low,close,volume` columns and increasing timestamps:

```bash
.venv/bin/python -m swing.cli import-csv RELIANCE /path/to/RELIANCE.csv
```

The API key alone permits the SDK's documented `historical_data`, `quotes`, and `scrip_master` reads. After you configure `KOTAK_CONSUMER_KEY` securely in environment settings, the following fetches daily data in documented 180-day chunks:

```bash
.venv/bin/python -m swing.cli master
.venv/bin/python -m swing.cli history RELIANCE 2885 --days 365
```

The token shown is an SDK documentation example; confirm it against the fresh `nse_cm` master before use. A master file supplies instrument mapping, not market capitalization or historical universe membership. Imported data has no automatic split/bonus adjustment. Verify source, corporate actions, and completeness before interpreting results. Do not commit market data or account data to Git.

If you have a permitted market-cap dataset, import a CSV with `symbol,token,market_cap_inr,sector,industry,isin` columns using `.venv/bin/python -m swing.cli import-universe /path/to/universe.csv`. The importer ranks and retains up to 1,000 rows. It cannot verify data licensing, ordinary equity eligibility, historical membership, or correctness of the token mapping; audit those before calling it the NSE top 1,000.

## Optional live market data worker

Create an ignored `data/tokens.csv` with `token,symbol` columns using verified `nse_cm` instrument tokens. Set `KOTAK_CONSUMER_KEY`, `KOTAK_MOBILE_NUMBER`, and `KOTAK_UCC` in the environment. Start the worker in a separate terminal:

```bash
.venv/bin/python -m swing.live --tokens data/tokens.csv
```

It prompts locally for the current TOTP and MPIN. The codes are never saved or sent to the dashboard. The worker subscribes through the official SFeed SDK, stores received quotes, and can close an existing **virtual** position when its stop or target is observed. There is no live order method. A quote is an observed sample, so a stop level is not a guaranteed fill. The SDK documents 3,000 subscriptions, but actual account capacity and 1,000-stock reliability require an authenticated test. Reauthentication after session expiry is manual. Quotes with missing, old, or out-of-order exchange timestamps are discarded; real feed timestamp behavior still needs authenticated validation.

## Research rules and limitations

The six detectors in `swing/core.py` are **testable adaptations**, not exact replications or endorsements. Each is independent; one matching detector can put a stock in the research list. All signals use completed bars and enter the backtest at the next bar's open. A historical entry must be strictly above ₹100. A same-bar stop and target collision takes the stop. Opening gaps use the open. Results deduct configurable illustrative buy/sell percentage costs, a fixed sell fee, and slippage, size positions by cash/allocation/risk, and limit holding to 15 bars. Results are single-symbol and cannot authorize automatic paper entries.

| Detector | Current explicit rule | Public source |
|---|---|---|
| Momentum burst | 20-bar high break, volume >1.5× 20-bar mean, 20-bar return >8% | [Stockbee](https://stockbee.blogspot.com/) |
| VCP | Contracting 15-bar ranges, 50 EMA >200 EMA, high break and volume expansion | [Minervini](https://www.minervini.com/) |
| Price action | Reaction at 10-bar low with bullish close and lower-wick rejection | Public price-action concepts; precise Sunil Gurjar rule not yet sourced |
| Sector momentum | Sector 20-bar return >4%, stock outperformance and volume expansion | Public sector-rotation concepts; precise Vivek Bajaj rule not yet sourced |
| Qullamaggie breakout | 20-bar return >15%, tight 10-bar range, high break and volume expansion | [Qullamaggie](https://qullamaggie.com/) |
| Liquidity sweep | Undercut of prior 10-bar low followed by recovery and above-average volume | General SMC price-action concept |

The sector detector needs aligned sector closes, currently absent from the dashboard. No delivery-volume metric is inferred from ordinary volume. The EMA200 is a score factor for the scanner except the VCP trend rule. Current score weights are experimental and do not estimate profit probability. The demo's candles, prices, signals, and backtests are fictional. No methodology guarantees profit.

## Security and next milestones

Keep all Kotak credentials in the cloud environment's secure settings or enter transient TOTP/MPIN into the local worker prompt. Never paste them into chat or GitHub. The `.env.example` is only a list of names.

Before live-data paper trading, we need a vetted top-1,000 universe with permitted market-cap data, correct NSE calendar and corporate-action treatment, verified brokerage charges, authenticated provider and feed tests, chronological out-of-sample validation with enough trades, and a recorded activation decision. Maintain a minimum two-month virtual journal. **Real-money trading is out of scope until you approve it in a separate future change.**

Official provider references: [SDK](https://github.com/Kotak-Neo/kotak-neo-python), [historical API](https://github.com/Kotak-Neo/kotak-neo-python/blob/main/docs/functions/market_data/historical_data.md), [SFeed](https://github.com/Kotak-Neo/kotak-neo-python/blob/main/docs/functions/websocket/market_feed.md).

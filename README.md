# Amazon.in Review Scraper (logged-in, low-and-slow)

Collects review history for Amazon.in products into Excel (Reviews / Products / Run log).
Runs on **your** machine, in a visible browser, using **your** manual login.

## Setup (once) - use ONE Python everywhere (3.11+ required)
```
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m playwright install chromium
```

## Use: Streamlit UI (recommended)
```
python -m streamlit run app.py
```
1. **Step 1:** click *Open browser to sign in*, sign in yourself, then *I've signed in. Save session* (once).
2. **Step 2:** paste links/ASINs or upload a .txt/.csv/.xlsx list. Set limits and the **date range** in the sidebar.
3. Click *Start scraping*. If Amazon shows a CAPTCHA/OTP, solve it in the browser window; the run continues.
   *Stop* is safe: progress is saved.
4. Download the Excel from the Results section.

## Date range (From / To)
- Sidebar: tick *Only collect reviews within a date range*, pick From (oldest) and To (newest). Both ends are inclusive.
- CLI: `python main.py scrape --input urls.txt --from 2025-01-01 --to 2025-03-31` (either end can be used alone).
- Config: `date_from` / `date_to` in `config.toml`.
- Amazon lists reviews newest-first, so the app pages past everything newer than the To date (not saved), saves reviews
  inside the range, and stops at the first review older than the From date. **Older ranges therefore cost more pages.**
- A range run always starts at page 1, forces newest-first sorting, and never changes the full-history resume checkpoint.
- Reviews whose date cannot be read are kept rather than dropped.

## Use: command line
1. Put product links in `urls.txt` (also accepts .csv / .xlsx).
2. `python main.py scrape --input urls.txt` (add `--from` / `--to` if needed)
3. Excel appears in `output/`. Full-history re-runs add only new reviews.

Other commands: `python main.py export [--asin B0XXXXXXXX]`, `python main.py parse-html saved_page.html`.

## How it avoids trouble
- Your own session and IP, one page at a time, randomised pauses, longer break every N pages.
- Hourly / daily page budgets and a per-session product cap (`config.toml`).
- CAPTCHA / OTP / sign-in: the app **pauses** and waits for you. It never solves them itself.
- Repeated blocks stop the batch. Progress is checkpointed in `output/reviews.db`.

## Risks
Automated access breaks Amazon's terms and can lead to warnings or restrictions on the account you log in with.
Use a suitable account, keep budgets conservative, and do not run it in parallel.

## If it stops finding reviews
Open `debug/<ASIN>_page1.html` (saved automatically) and send it for a selector fix. All selectors are in `amazon_reviews/parser.py`.

## Tests
`python -m unittest discover -s tests -v` (offline; synthetic pages and a fake browser, not live Amazon).

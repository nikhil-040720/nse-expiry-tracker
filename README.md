# NSE Expiry Tracker

Python (on GitHub) downloads the NSE bhavcopy every evening and saves the prices in `data/cycle.json`.
The Apps Script in your Google Sheet reads that file, builds the whole sheet and colours each day
green (close above the clearing price) or red (below). A new cycle starts automatically after every expiry.

## 1. GitHub (one time)
1. Create a new **public** repository, e.g. `nse-expiry-tracker`.
2. **Add file → Upload files** and drag in everything from this folder, including the `.github` folder.
3. Go to **Actions** → "Update NSE data" → **Run workflow**. Wait about a minute until it turns green.
   Then `data/cycle.json` appears in the repo.

The workflow then runs by itself Mon–Fri at 7 PM and 10 PM IST.

## 2. Google Sheet (one time)
1. Open a blank Google Sheet → **Extensions → Apps Script**.
2. Paste in `apps_script/Code.gs`. At the top, set `GITHUB_OWNER` to your GitHub username.
3. Save → choose **build** → **Run** → allow access.

The sheet refreshes itself every evening. Use the **📈 Expiry Tracker** menu to refresh by hand.

## Sectors
Edit `sectors.csv` (symbol,sector) on GitHub. Stocks not listed there still show up, just with an empty sector.

## If the GitHub run fails with "NSE did not answer"
NSE sometimes blocks cloud servers. In that case, run the updater from your own PC:
1. Install Python and Git, then `git clone` your repo and run `pip install requests`.
2. Double-click `run_local.bat`. It downloads the data and pushes it to GitHub.
3. To run it every evening, add `run_local.bat` to Windows **Task Scheduler**, daily at 7:30 PM.

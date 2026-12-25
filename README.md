# NSE Expiry Tracker

Python (on GitHub) downloads the NSE bhavcopies every day and saves the prices, futures OI and volume in `data/`.
The Apps Script in the Google Sheet reads those files and builds the tabs:

| Tab | What it shows |
|---|---|
| Expiry Tracker | The running month: live CMP, clearing price, every day's close in green / red |
| 3-Month Compare | How each stock behaved in each of the last 3 months, with OI, volume and the main reason |
| Nov 2026, Oct 2026 ... | Finished months. A new one is added by itself after every expiry |

## Updating from the old version
1. Copy `update.py`, `splits.csv`, `README.md` and `apps_script\Code.gs` over the old files in the repo folder, then:
   `git pull`, `git add -A`, `git commit -m "Three months + compare"`, `git push`
2. GitHub -> Actions -> Update NSE data -> Run workflow. The first run takes a few minutes, because it also
   downloads October and November.
3. Google Sheet -> Extensions -> Apps Script -> replace all the code with the new `Code.gs` -> Save -> run **build**.

## Columns in 3-Month Compare
- **Behaviour**: always above = every close above clearing; mostly = 85% or more of the days; "Up, then fell below" =
  first days above, last days below; choppy = no clear side.
- **Move from clearing**: last close against the clearing price.
- **Futures OI change**: open interest of all expiries against the clearing day, up to 3 sessions before expiry.
- **Volume on up days**: share of the month's cash volume traded on days the stock rose.
- **Main reason**: the biggest part of the move - whole market, the sector, or the stock itself.

## Your own inputs
- `sectors.csv` (symbol,sector): the stock list, in the order shown in the sheet.
- `clearing_overrides.csv` (clearing_date,symbol,price): your own clearing price always wins.
- `splits.csv` (symbol,ex_date,factor): only needed if a split or bonus is missed. They are normally detected
  from the lot-size change in NSE's F&O file.

## If the GitHub run fails with "NSE did not answer"
Run `run_local.bat` on your own PC (needs Python, Git and `pip install requests`). It downloads the data and pushes it.

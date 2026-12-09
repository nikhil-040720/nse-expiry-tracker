/**
 * NSE Expiry Tracker - Google Sheet builder
 * -----------------------------------------
 * Open a BLANK Google Sheet -> Extensions -> Apps Script -> paste this file
 * -> fill in GITHUB_OWNER / GITHUB_REPO below -> Save -> choose "build" -> Run.
 *
 * build()   : makes the whole sheet (layout, colours, search box), installs the
 *             daily auto-refresh and loads the data from GitHub. Run once.
 * refresh() : re-reads data/cycle.json from GitHub and rewrites the numbers.
 *             Runs by itself every evening; also in the menu "Expiry Tracker".
 */

const CFG = {
  GITHUB_OWNER: 'nikhil-040720',
  GITHUB_REPO: 'nse-expiry-tracker',      // <-- change if you named it differently
  BRANCH: 'main',
  GITHUB_TOKEN: '',                       // only needed for a PRIVATE repo
  SHEET_NAME: 'Expiry Tracker',
  MAX_DAYS: 30,                           // date columns E ... AH
  TZ: 'Asia/Kolkata',
  REFRESH_HOURS: [20, 23],                // auto-refresh ~8 PM and ~11 PM IST
};

const ROW = { TITLE: 1, SEARCH_HDR: 2, SEARCH: 4, HDR: 6, FIRST: 7 };
const COL = { SYM: 1, SECTOR: 2, CMP: 3, CLR: 4, DATE: 5 };
const MIN_ROWS = 600;

const STYLE = {
  GREEN_BG: '#00b050', RED_BG: '#ff3b30', CELL_TXT: '#ffffff',
  RED_TXT: '#cc0000', GREEN_TXT: '#38761d', BLUE_TXT: '#1155cc', GOLD_TXT: '#bf9000',
  INPUT_BG: '#fff2cc', DATA_FONT: 'Lora', HEAD_FONT: 'Arial',
};

const GF_INDEX = { NIFTY: 'INDEXNSE:NIFTY_50', BANKNIFTY: 'INDEXNSE:NIFTY_BANK' };
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/* ================================================================ menu */

function onOpen() {
  SpreadsheetApp.getUi().createMenu('📈 Expiry Tracker')
    .addItem('Refresh now', 'refresh')
    .addItem('Rebuild sheet', 'build')
    .addToUi();
}

/* =============================================================== build */

function build() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  ss.setSpreadsheetTimeZone(CFG.TZ);

  let sh = ss.getSheetByName(CFG.SHEET_NAME);
  if (!sh) {
    const first = ss.getSheets()[0];
    if (ss.getSheets().length === 1 && first.getLastRow() === 0) {
      sh = first.setName(CFG.SHEET_NAME);
    } else {
      sh = ss.insertSheet(CFG.SHEET_NAME, 0);
    }
  }

  layout_(sh);
  installTriggers_();
  refresh();
  ss.setActiveSheet(sh);
  ss.toast('Sheet built and data loaded. It will refresh itself every evening.', 'Expiry Tracker', 6);
}

function layout_(sh) {
  const nCols = COL.DATE + CFG.MAX_DAYS - 1;
  sh.clear();
  sh.setConditionalFormatRules([]);
  sh.setFrozenRows(0);
  sh.setFrozenColumns(0);
  if (sh.getMaxColumns() < nCols) sh.insertColumnsAfter(sh.getMaxColumns(), nCols - sh.getMaxColumns());
  if (sh.getMaxColumns() > nCols) sh.deleteColumns(nCols + 1, sh.getMaxColumns() - nCols);
  if (sh.getMaxRows() < MIN_ROWS) sh.insertRowsAfter(sh.getMaxRows(), MIN_ROWS - sh.getMaxRows());

  const fc = colLetter_(COL.DATE), lc = colLetter_(nCols);
  const F = ROW.FIRST;

  sh.getRange(1, 1, sh.getMaxRows(), nCols)
    .setFontFamily(STYLE.DATA_FONT).setFontSize(10).setVerticalAlignment('middle');

  // ---- row 1: title + status
  sh.getRange(ROW.TITLE, 1).setValue('Search Stocks 👇')
    .setFontFamily(STYLE.HEAD_FONT).setFontWeight('bold').setFontSize(11);
  sh.getRange(ROW.TITLE, COL.DATE).setFontFamily(STYLE.HEAD_FONT).setFontSize(9).setFontColor('#666666');

  // ---- row 2: search box + headers
  sh.getRange(ROW.SEARCH_HDR, COL.SYM).setValue('')
    .setBackground(STYLE.INPUT_BG).setFontColor('#e69138').setFontFamily(STYLE.HEAD_FONT)
    .setFontWeight('bold').setHorizontalAlignment('center')
    .setNote('Type a stock name here (e.g. "lau") - the stock shows in row 4.');
  sh.getRange(ROW.SEARCH_HDR, COL.SECTOR, 1, 2).setValues([['SECTOR', 'CMP']]);
  sh.getRange(ROW.SEARCH_HDR, COL.CLR).setFormula(`=${colLetter_(COL.CLR)}${ROW.HDR}`);
  sh.getRange(ROW.SEARCH_HDR, COL.DATE)
    .setFormula(`=ARRAYFORMULA(IF(${fc}${ROW.HDR}:${lc}${ROW.HDR}="","",${fc}${ROW.HDR}:${lc}${ROW.HDR}))`);
  sh.getRange(ROW.SEARCH_HDR, COL.SECTOR, 1, nCols - 1)
    .setFontFamily(STYLE.HEAD_FONT).setFontWeight('bold').setHorizontalAlignment('center').setWrap(true);
  sh.getRange(ROW.SEARCH_HDR, COL.SECTOR, 1, 3).setFontSize(10);
  sh.getRange(ROW.SEARCH_HDR, COL.DATE, 1, CFG.MAX_DAYS).setFontSize(9).setNumberFormat('d mmm yyyy');
  sh.getRange(ROW.SEARCH_HDR, 1, 1, nCols)
    .setBorder(true, true, true, true, true, false, '#000000', SpreadsheetApp.BorderStyle.SOLID);
  sh.getRange(ROW.SEARCH_HDR, 1, 1, COL.CLR)
    .setBorder(true, true, true, true, true, false, '#000000', SpreadsheetApp.BorderStyle.SOLID_MEDIUM);
  sh.setRowHeight(ROW.SEARCH_HDR, 42);

  // ---- row 4: search result (all formulas, follows the search box)
  const q = `$A$${ROW.SEARCH_HDR}`;
  const list = `$A$${F}:$A`;
  sh.getRange(ROW.SEARCH, COL.SYM).setFormula(
    `=IF(${q}="","",IFERROR(INDEX(FILTER(${list},LEFT(${list},LEN(${q}))=${q}),1),` +
    `IFERROR(INDEX(FILTER(${list},ISNUMBER(SEARCH(${q},${list}))),1),"Not found")))`);
  const match = `MATCH($A$${ROW.SEARCH},${list},0)`;
  [COL.SECTOR, COL.CMP, COL.CLR].forEach(c => {
    const L = colLetter_(c);
    sh.getRange(ROW.SEARCH, c).setFormula(`=IFERROR(INDEX($${L}$${F}:$${L},${match}),"")`);
  });
  const block = `$${fc}$${F}:$${lc}`;
  sh.getRange(ROW.SEARCH, COL.DATE).setFormula(
    `=IFERROR(ARRAYFORMULA(IF(INDEX(${block},${match},0)="","",INDEX(${block},${match},0))),"")`);
  sh.getRange(ROW.SEARCH, COL.SYM).setFontColor(STYLE.GOLD_TXT).setFontWeight('bold').setFontLine('underline');
  sh.getRange(ROW.SEARCH, COL.SECTOR).setFontWeight('bold').setHorizontalAlignment('center');
  sh.getRange(ROW.SEARCH, COL.CMP).setFontColor(STYLE.GREEN_TXT).setNumberFormat('0.00').setHorizontalAlignment('center');
  sh.getRange(ROW.SEARCH, COL.CLR).setFontColor(STYLE.GREEN_TXT).setFontWeight('bold').setHorizontalAlignment('center');
  sh.getRange(ROW.SEARCH, COL.DATE, 1, CFG.MAX_DAYS).setHorizontalAlignment('center');
  sh.setRowHeight(ROW.SEARCH, 24);

  // ---- row 6: table header
  sh.getRange(ROW.HDR, 1, 1, 3).setValues([['STOCKS', 'SECTOR', 'CMP']]);
  sh.getRange(ROW.HDR, 1, 1, nCols)
    .setFontFamily(STYLE.HEAD_FONT).setFontSize(11).setFontWeight('bold').setFontColor(STYLE.RED_TXT)
    .setHorizontalAlignment('center').setWrap(true);
  sh.getRange(ROW.HDR, COL.CLR).setFontColor('#000000');
  sh.getRange(ROW.HDR, COL.DATE, 1, CFG.MAX_DAYS).setFontSize(10).setFontWeight('bold').setNumberFormat('d mmm yyyy');
  sh.setRowHeight(ROW.HDR, 42);

  // ---- column widths, freeze
  sh.setColumnWidth(COL.SYM, 115);
  sh.setColumnWidth(COL.SECTOR, 135);
  sh.setColumnWidth(COL.CMP, 80);
  sh.setColumnWidth(COL.CLR, 95);
  sh.setColumnWidths(COL.DATE, CFG.MAX_DAYS, 92);
  sh.setFrozenRows(ROW.HDR);
  sh.setFrozenColumns(1);

  // ---- green / red: close above / below clearing price
  const rules = [];
  [[ROW.SEARCH, 1], [F, sh.getMaxRows() - F + 1]].forEach(([r, n]) => {
    const range = sh.getRange(r, COL.DATE, n, CFG.MAX_DAYS);
    const c = `${fc}${r}`, d = `$${colLetter_(COL.CLR)}${r}`;
    rules.push(SpreadsheetApp.newConditionalFormatRule()
      .whenFormulaSatisfied(`=AND(ISNUMBER(${c}),ISNUMBER(${d}),${c}>${d})`)
      .setBackground(STYLE.GREEN_BG).setFontColor(STYLE.CELL_TXT).setBold(true).setRanges([range]).build());
    rules.push(SpreadsheetApp.newConditionalFormatRule()
      .whenFormulaSatisfied(`=AND(ISNUMBER(${c}),ISNUMBER(${d}),${c}<${d})`)
      .setBackground(STYLE.RED_BG).setFontColor(STYLE.CELL_TXT).setBold(true).setRanges([range]).build());
  });
  sh.setConditionalFormatRules(rules);
}

function installTriggers_() {
  ScriptApp.getProjectTriggers()
    .filter(t => t.getHandlerFunction() === 'refresh')
    .forEach(t => ScriptApp.deleteTrigger(t));
  CFG.REFRESH_HOURS.forEach(h =>
    ScriptApp.newTrigger('refresh').timeBased().everyDays(1).atHour(h).inTimezone(CFG.TZ).create());
}

/* ============================================================= refresh */

function refresh() {
  const data = fetchData_();
  const sh = SpreadsheetApp.getActiveSpreadsheet().getSheetByName(CFG.SHEET_NAME);
  if (!sh) throw new Error('Tab "' + CFG.SHEET_NAME + '" not found - run build first.');

  const F = ROW.FIRST;
  const stocks = data.stocks || [];
  const n = stocks.length;
  const nd = Math.min((data.dates || []).length, CFG.MAX_DAYS);
  const nCols = COL.DATE + CFG.MAX_DAYS - 1;

  if (sh.getMaxRows() < F + n) sh.insertRowsAfter(sh.getMaxRows(), F + n - sh.getMaxRows());

  // clear the old cycle
  const oldRows = Math.max(sh.getLastRow() - F + 1, 1);
  sh.getRange(F, 1, oldRows, nCols).clearContent();
  sh.getRange(ROW.HDR, COL.DATE, 1, CFG.MAX_DAYS).clearContent();

  // headers
  sh.getRange(ROW.HDR, COL.CLR).setValue('Clearing\n' + pretty_(data.clearing_date));
  if (nd) sh.getRange(ROW.HDR, COL.DATE, 1, nd).setValues([data.dates.slice(0, nd).map(toDate_)]);
  sh.getRange(ROW.TITLE, COL.DATE).setValue(
    `Expiry: ${pretty_(data.expiry_date)}    ·    Data updated: ${data.updated}`);

  if (!n) return;

  // stock rows
  sh.getRange(F, COL.SYM, n, 1).setRichTextValues(stocks.map(s => [
    SpreadsheetApp.newRichTextValue().setText(s.symbol).setLinkUrl(chartUrl_(s.symbol)).build()]));
  sh.getRange(F, COL.SECTOR, n, 1).setValues(stocks.map(s => [s.sector || '']));
  sh.getRange(F, COL.CMP, n, 1).setFormulas(stocks.map((s, i) =>
    [`=IFERROR(GOOGLEFINANCE(${GF_INDEX[s.symbol] ? `"${GF_INDEX[s.symbol]}"` : `"NSE:"&A${F + i}`}),` +
     `${s.last == null ? '""' : s.last})`]));
  sh.getRange(F, COL.CLR, n, 1).setValues(stocks.map(s => [num_(s.clearing)]));
  if (nd) {
    sh.getRange(F, COL.DATE, n, nd).setValues(stocks.map(s =>
      Array.from({ length: nd }, (_, j) => num_((s.closes || [])[j]))));
  }

  // row styles
  sh.getRange(F, COL.SYM, n, 1).setFontColor(STYLE.BLUE_TXT).setFontWeight('bold').setFontLine('underline');
  sh.getRange(F, COL.SECTOR, n, 1).setFontWeight('bold');
  sh.getRange(F, COL.CMP, n, 1).setFontColor(STYLE.GREEN_TXT).setNumberFormat('0.00').setHorizontalAlignment('right');
  sh.getRange(F, COL.CLR, n, 1).setFontWeight('bold').setHorizontalAlignment('right');
  sh.getRange(F, COL.DATE, n, CFG.MAX_DAYS).setHorizontalAlignment('right');
}

/* ============================================================= helpers */

function fetchData_() {
  const path = 'data/cycle.json';
  let url, headers = {};
  if (CFG.GITHUB_TOKEN) {
    url = `https://api.github.com/repos/${CFG.GITHUB_OWNER}/${CFG.GITHUB_REPO}/contents/${path}?ref=${CFG.BRANCH}`;
    headers = { Authorization: 'Bearer ' + CFG.GITHUB_TOKEN, Accept: 'application/vnd.github.raw+json' };
  } else {
    url = `https://raw.githubusercontent.com/${CFG.GITHUB_OWNER}/${CFG.GITHUB_REPO}/${CFG.BRANCH}/${path}?t=${Date.now()}`;
  }
  const res = UrlFetchApp.fetch(url, { headers: headers, muteHttpExceptions: true });
  if (res.getResponseCode() !== 200) {
    throw new Error(`GitHub answered ${res.getResponseCode()} for ${path}. ` +
      'Check GITHUB_OWNER / GITHUB_REPO at the top, and that the GitHub workflow has run at least once.');
  }
  return JSON.parse(res.getContentText());
}

function toDate_(s) { const [y, m, d] = s.split('-').map(Number); return new Date(y, m - 1, d, 12); }
function pretty_(s) { if (!s) return ''; const [y, m, d] = s.split('-').map(Number); return `${d} ${MONTHS[m - 1]} ${y}`; }
function num_(v) { return (v === null || v === undefined || v === '') ? '' : v; }
function chartUrl_(sym) { return 'https://www.tradingview.com/chart/?symbol=NSE:' + sym.replace(/[-&]/g, '_'); }
function colLetter_(c) { let s = ''; while (c > 0) { const m = (c - 1) % 26; s = String.fromCharCode(65 + m) + s; c = (c - m - 1) / 26; } return s; }

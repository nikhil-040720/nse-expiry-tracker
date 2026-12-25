/**
 * NSE Expiry Tracker - Google Sheet builder  (v2: several months + compare)
 * -------------------------------------------------------------------------
 * In your Google Sheet: Extensions -> Apps Script -> replace all code with this
 * file -> Save -> choose "build" -> Run.
 *
 * Tabs it makes and keeps up to date:
 *   Expiry Tracker     the running month, with live CMP and the search box
 *   3-Month Compare    how every stock behaved in each month, with OI and volume
 *   Nov 2026, Oct 2026 the finished months (a new one is added after every expiry)
 *
 * build()   : lays everything out and installs the daily refresh. Run once.
 * refresh() : re-reads the data from GitHub. Runs by itself; also in the menu.
 */

const CFG = {
  GITHUB_OWNER: 'nikhil-040720',
  GITHUB_REPO: 'nse-expiry-tracker',
  BRANCH: 'main',
  GITHUB_TOKEN: '',                       // only needed for a PRIVATE repo
  SHEET_NAME: 'Expiry Tracker',
  COMPARE_NAME: '3-Month Compare',
  MAX_DAYS: 30,                           // date columns E ... AH
  TZ: 'Asia/Kolkata',
  REFRESH_HOURS: [8, 20, 23],             // 8 AM catches GitHub's late-night runs
};

const ROW = { TITLE: 1, SEARCH_HDR: 2, SEARCH: 4, HDR: 6, FIRST: 7 };
const COL = { SYM: 1, SECTOR: 2, CMP: 3, CLR: 4, DATE: 5 };
const MIN_ROWS = 300;
const N_COLS = COL.DATE + CFG.MAX_DAYS - 1;

const STYLE = {
  GREEN_BG: '#00b050', RED_BG: '#ff3b30', CELL_TXT: '#ffffff',
  RED_TXT: '#cc0000', GREEN_TXT: '#38761d', BLUE_TXT: '#1155cc', GOLD_TXT: '#bf9000',
  INPUT_BG: '#fff2cc', DATA_FONT: 'Lora', HEAD_FONT: 'Arial',
};

// colour of each behaviour in the compare tab: [background, text]
const BEHAVIOUR = {
  'Always above': ['#00b050', '#ffffff'],
  'Mostly above': ['#93d6ae', '#0b3d20'],
  'Down, then rose above': ['#cfe8ff', '#0b3a66'],
  'Choppy': ['#e8eaed', '#3c4043'],
  'Up, then fell below': ['#ffd08a', '#5c3300'],
  'Mostly below': ['#ff9d96', '#5c0a05'],
  'Always below': ['#ff3b30', '#ffffff'],
};

// compare tab: columns repeated for every month
const CMP_COLS = [
  { head: 'Behaviour', key: 'behaviour', width: 150 },
  { head: 'Days above', width: 65, format: '0%', get: s => s.days ? s.above / s.days : '' },
  { head: 'Move from clearing', key: 'move', width: 80, format: '+0.0%;-0.0%;0.0%' },
  { head: 'Futures OI change', key: 'oi_change', width: 80, format: '+0%;-0%;0%' },
  { head: 'Volume on up days', key: 'up_volume', width: 75, format: '0%' },
  { head: 'Main reason', key: 'reason', width: 125 },
];
const CMP_ROW = { TITLE: 1, NOTE: 2, MONTH: 3, HDR: 4, FIRST: 5 };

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
  const first = ss.getSheets()[0];
  if (!ss.getSheetByName(CFG.SHEET_NAME) && ss.getSheets().length === 1 && first.getLastRow() === 0) {
    first.setName(CFG.SHEET_NAME);
  }
  installTriggers_();
  update_(true);
  ss.setActiveSheet(ss.getSheetByName(CFG.SHEET_NAME));
  ss.toast('Sheet built. It will refresh itself every day.', 'Expiry Tracker', 6);
}

function refresh() { update_(false); }

function installTriggers_() {
  ScriptApp.getProjectTriggers()
    .filter(t => t.getHandlerFunction() === 'refresh')
    .forEach(t => ScriptApp.deleteTrigger(t));
  CFG.REFRESH_HOURS.forEach(h =>
    ScriptApp.newTrigger('refresh').timeBased().everyDays(1).atHour(h).inTimezone(CFG.TZ).create());
}

function update_(relayout) {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const cycle = fetchData_('data/cycle.json', true);
  const history = fetchData_('data/months.json', false);

  fillMonth_(monthTab_(ss, CFG.SHEET_NAME, 0, relayout), cycle, true);
  if (!history || !history.months || !history.months.length) {
    ss.toast('Older months are not on GitHub yet. Run the workflow once, then refresh.', 'Expiry Tracker', 8);
    return;
  }
  const older = history.months.filter(m => m.expiry_date !== cycle.expiry_date);
  older.slice().reverse().forEach((m, i) =>             // newest finished month first
    fillMonth_(monthTab_(ss, m.label, 1 + i, relayout), m, false));
  fillCompare_(ss, older.concat([cycle]), relayout);
}

/** Tab for one month; laid out when new, or when the sheet is being rebuilt. */
function monthTab_(ss, name, position, relayout) {
  let sh = ss.getSheetByName(name);
  const isNew = !sh;
  if (isNew) sh = ss.insertSheet(name, Math.min(position, ss.getSheets().length));
  if (isNew || relayout) layoutMonth_(sh);
  return sh;
}

function resize_(sh, rows, cols) {
  if (sh.getMaxColumns() < cols) sh.insertColumnsAfter(sh.getMaxColumns(), cols - sh.getMaxColumns());
  if (sh.getMaxColumns() > cols) sh.deleteColumns(cols + 1, sh.getMaxColumns() - cols);
  if (sh.getMaxRows() < rows) sh.insertRowsAfter(sh.getMaxRows(), rows - sh.getMaxRows());
}

/* ========================================================== month tabs */

function layoutMonth_(sh) {
  sh.clear();
  sh.setConditionalFormatRules([]);
  sh.setFrozenRows(0);
  sh.setFrozenColumns(0);
  resize_(sh, MIN_ROWS, N_COLS);

  const fc = colLetter_(COL.DATE), lc = colLetter_(N_COLS), F = ROW.FIRST;
  sh.getRange(1, 1, sh.getMaxRows(), N_COLS)
    .setFontFamily(STYLE.DATA_FONT).setFontSize(10).setVerticalAlignment('middle');

  // ---- row 1: title + status
  sh.getRange(ROW.TITLE, 1).setValue('Search Stocks 👇')
    .setFontFamily(STYLE.HEAD_FONT).setFontWeight('bold').setFontSize(11);
  sh.getRange(ROW.TITLE, COL.DATE).setFontFamily(STYLE.HEAD_FONT).setFontSize(9).setFontColor('#666666');

  // ---- row 2: search box + headers
  sh.getRange(ROW.SEARCH_HDR, COL.SYM)
    .setBackground(STYLE.INPUT_BG).setFontColor('#e69138').setFontFamily(STYLE.HEAD_FONT)
    .setFontWeight('bold').setHorizontalAlignment('center')
    .setNote('Type a stock name here (e.g. "lau") - the stock shows in row 4.');
  sh.getRange(ROW.SEARCH_HDR, COL.SECTOR).setValue('SECTOR');
  sh.getRange(ROW.SEARCH_HDR, COL.CMP).setFormula(`=${colLetter_(COL.CMP)}${ROW.HDR}`);
  sh.getRange(ROW.SEARCH_HDR, COL.CLR).setFormula(`=${colLetter_(COL.CLR)}${ROW.HDR}`);
  sh.getRange(ROW.SEARCH_HDR, COL.DATE)
    .setFormula(`=ARRAYFORMULA(IF(${fc}${ROW.HDR}:${lc}${ROW.HDR}="","",${fc}${ROW.HDR}:${lc}${ROW.HDR}))`);
  sh.getRange(ROW.SEARCH_HDR, COL.SECTOR, 1, N_COLS - 1)
    .setFontFamily(STYLE.HEAD_FONT).setFontWeight('bold').setHorizontalAlignment('center').setWrap(true);
  sh.getRange(ROW.SEARCH_HDR, COL.DATE, 1, CFG.MAX_DAYS).setFontSize(9).setNumberFormat('d mmm yyyy');
  sh.getRange(ROW.SEARCH_HDR, 1, 1, N_COLS)
    .setBorder(true, true, true, true, true, false, '#000000', SpreadsheetApp.BorderStyle.SOLID);
  sh.getRange(ROW.SEARCH_HDR, 1, 1, COL.CLR)
    .setBorder(true, true, true, true, true, false, '#000000', SpreadsheetApp.BorderStyle.SOLID_MEDIUM);
  sh.setRowHeight(ROW.SEARCH_HDR, 42);

  // ---- row 4: search result (all formulas, follows the search box)
  const q = `$A$${ROW.SEARCH_HDR}`, list = `$A$${F}:$A`;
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
  sh.getRange(ROW.SEARCH, COL.DATE, 1, CFG.MAX_DAYS).setNumberFormat('0.00').setHorizontalAlignment('center');
  sh.setRowHeight(ROW.SEARCH, 24);

  // ---- row 6: table header
  sh.getRange(ROW.HDR, 1, 1, 2).setValues([['STOCKS', 'SECTOR']]);
  sh.getRange(ROW.HDR, 1, 1, N_COLS)
    .setFontFamily(STYLE.HEAD_FONT).setFontSize(11).setFontWeight('bold').setFontColor(STYLE.RED_TXT)
    .setHorizontalAlignment('center').setWrap(true);
  sh.getRange(ROW.HDR, COL.CLR).setFontColor('#000000');
  sh.getRange(ROW.HDR, COL.DATE, 1, CFG.MAX_DAYS).setFontSize(10).setNumberFormat('d mmm yyyy');
  sh.setRowHeight(ROW.HDR, 42);

  // ---- data rows
  const n = sh.getMaxRows() - F + 1;
  sh.getRange(F, COL.SECTOR, n, 1).setFontWeight('bold');
  sh.getRange(F, COL.CMP, n, 1).setFontColor(STYLE.GREEN_TXT).setNumberFormat('0.00').setHorizontalAlignment('right');
  sh.getRange(F, COL.CLR, n, 1).setFontWeight('bold').setHorizontalAlignment('right');
  sh.getRange(F, COL.DATE, n, CFG.MAX_DAYS).setNumberFormat('0.00').setHorizontalAlignment('right');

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
  [[ROW.SEARCH, 1], [F, n]].forEach(([r, k]) => {
    const range = sh.getRange(r, COL.DATE, k, CFG.MAX_DAYS);
    const c = `${fc}${r}`, d = `$${colLetter_(COL.CLR)}${r}`;
    rules.push(rule_(`=AND(ISNUMBER(${c}),ISNUMBER(${d}),${c}>${d})`, STYLE.GREEN_BG, STYLE.CELL_TXT, range));
    rules.push(rule_(`=AND(ISNUMBER(${c}),ISNUMBER(${d}),${c}<${d})`, STYLE.RED_BG, STYLE.CELL_TXT, range));
  });
  sh.setConditionalFormatRules(rules);
}

function rule_(formula, bg, fg, range) {
  return SpreadsheetApp.newConditionalFormatRule().whenFormulaSatisfied(formula)
    .setBackground(bg).setFontColor(fg).setBold(true).setRanges([range]).build();
}

function fillMonth_(sh, data, isLive) {
  const F = ROW.FIRST, stocks = data.stocks || [], n = stocks.length;
  const nd = Math.min((data.dates || []).length, CFG.MAX_DAYS);
  if (sh.getMaxRows() < F + n) sh.insertRowsAfter(sh.getMaxRows(), F + n - sh.getMaxRows());

  sh.getRange(F, 1, Math.max(sh.getLastRow() - F + 1, 1), N_COLS).clearContent();
  sh.getRange(ROW.HDR, COL.DATE, 1, CFG.MAX_DAYS).clearContent();

  sh.getRange(ROW.HDR, COL.CMP).setValue(isLive ? 'CMP' : 'Expiry close');
  sh.getRange(ROW.HDR, COL.CLR).setValue('Clearing\n' + pretty_(data.clearing_date));
  if (nd) sh.getRange(ROW.HDR, COL.DATE, 1, nd).setValues([data.dates.slice(0, nd).map(toDate_)]);
  sh.getRange(ROW.TITLE, COL.DATE).setValue(
    `Expiry: ${pretty_(data.expiry_date)}    ·    Data updated: ${data.updated}`);
  if (!n) return;

  sh.getRange(F, COL.SYM, n, 1).setRichTextValues(stocks.map(s => [link_(s.symbol)]));
  sh.getRange(F, COL.SECTOR, n, 1).setValues(stocks.map(s => [s.sector || '']));
  if (isLive) {
    sh.getRange(F, COL.CMP, n, 1).setFormulas(stocks.map((s, i) => {
      const code = GF_INDEX[s.symbol] ? `"${GF_INDEX[s.symbol]}"` : `"NSE:"&A${F + i}`;
      return [`=IFERROR(GOOGLEFINANCE(${code}),${s.last == null ? '""' : s.last})`];
    }));
  } else {
    sh.getRange(F, COL.CMP, n, 1).setValues(stocks.map(s => [num_(s.last)]));
  }
  sh.getRange(F, COL.CLR, n, 1).setValues(stocks.map(s => [num_(s.clearing)]));
  if (nd) {
    sh.getRange(F, COL.DATE, n, nd).setValues(stocks.map(s =>
      Array.from({ length: nd }, (_, j) => num_((s.closes || [])[j]))));
  }
  sh.getRange(F, COL.SYM, n, 1).setFontColor(STYLE.BLUE_TXT).setFontWeight('bold').setFontLine('underline');
}

/* ========================================================= compare tab */

function fillCompare_(ss, months, relayout) {
  let sh = ss.getSheetByName(CFG.COMPARE_NAME);
  const isNew = !sh;
  if (isNew) sh = ss.insertSheet(CFG.COMPARE_NAME, 1);
  const k = CMP_COLS.length, nCols = 2 + k * months.length, F = CMP_ROW.FIRST;

  // running month decides the row order; each month's numbers are looked up by symbol
  const stocks = months[months.length - 1].stocks, n = stocks.length;
  if (isNew || relayout || sh.getMaxColumns() !== nCols) layoutCompare_(sh, months.length, n);
  if (sh.getMaxRows() < F + n) sh.insertRowsAfter(sh.getMaxRows(), F + n - sh.getMaxRows());
  sh.getRange(F, 1, Math.max(sh.getLastRow() - F + 1, 1), nCols).clearContent();

  sh.getRange(CMP_ROW.TITLE, 3).setValue('Data updated: ' + months[months.length - 1].updated);
  sh.getRange(F, 1, n, 1).setRichTextValues(stocks.map(s => [link_(s.symbol)]));
  sh.getRange(F, 1, n, 1).setFontColor(STYLE.BLUE_TXT).setFontWeight('bold');
  sh.getRange(F, 2, n, 1).setValues(stocks.map(s => [s.sector || '']));

  months.forEach((m, i) => {
    const c0 = 3 + i * k, bySym = {};
    m.stocks.forEach(s => { bySym[s.symbol] = s; });
    const real = m.stocks.filter(s => !GF_INDEX[s.symbol] && typeof s.move === 'number');
    const up = real.length ? Math.round(100 * real.filter(s => s.move > 0).length / real.length) : 0;
    sh.getRange(CMP_ROW.MONTH, c0).setValue(
      `${m.label}${m.finished ? '' : ' (running)'}  ·  ${up}% of stocks above clearing`);
    sh.getRange(F, c0, n, k).setValues(stocks.map(s => {
      const r = bySym[s.symbol] || {};
      return CMP_COLS.map(c => num_(c.get ? c.get(r) : r[c.key]));
    }));
  });
  if (!sh.getFilter()) sh.getRange(CMP_ROW.HDR, 1, n + 1, nCols).createFilter();
}

function layoutCompare_(sh, nMonths, n) {
  const k = CMP_COLS.length, nCols = 2 + k * nMonths, F = CMP_ROW.FIRST;
  if (sh.getFilter()) sh.getFilter().remove();
  sh.setFrozenRows(0);
  sh.setFrozenColumns(0);
  sh.getRange(1, 1, sh.getMaxRows(), sh.getMaxColumns()).breakApart();
  sh.clear();
  sh.setConditionalFormatRules([]);
  resize_(sh, Math.max(F + n, 240), nCols);
  const rows = sh.getMaxRows() - F + 1;
  sh.getRange(1, 1, sh.getMaxRows(), nCols)
    .setFontFamily(STYLE.HEAD_FONT).setFontSize(10).setVerticalAlignment('middle');

  sh.getRange(CMP_ROW.TITLE, 1).setValue('3-Month Compare').setFontSize(14).setFontWeight('bold');
  sh.getRange(CMP_ROW.TITLE, 3).setFontSize(9).setFontColor('#666666');
  sh.getRange(CMP_ROW.NOTE, 3).setValue(
    'Main reason = the biggest part of the move: whole market, the sector, or the stock itself.  ' +
    'OI change is up to 3 sessions before expiry.  Use the arrows in row 4 to sort or filter.')
    .setFontSize(9).setFontColor('#666666');

  const heads = ['STOCKS', 'SECTOR'];
  const rules = [];
  for (let i = 0; i < nMonths; i++) {
    const c0 = 3 + i * k;
    CMP_COLS.forEach((c, j) => {
      heads.push(c.head);
      sh.setColumnWidth(c0 + j, c.width);
      const cells = sh.getRange(F, c0 + j, rows, 1).setHorizontalAlignment(c.format ? 'right' : 'left');
      if (c.format) cells.setNumberFormat(c.format);
    });
    sh.getRange(CMP_ROW.MONTH, c0, 1, k).merge().setHorizontalAlignment('center').setFontWeight('bold')
      .setFontSize(11).setBackground(i % 2 ? '#434343' : '#1c4587').setFontColor('#ffffff');
    sh.getRange(CMP_ROW.HDR, c0, rows + 1, k)
      .setBorder(null, true, null, true, null, null, '#666666', SpreadsheetApp.BorderStyle.SOLID_MEDIUM);

    const beh = sh.getRange(F, c0, rows, 1);
    Object.keys(BEHAVIOUR).forEach(b => {
      rules.push(SpreadsheetApp.newConditionalFormatRule().whenTextEqualTo(b)
        .setBackground(BEHAVIOUR[b][0]).setFontColor(BEHAVIOUR[b][1]).setBold(true).setRanges([beh]).build());
    });
    const move = sh.getRange(F, c0 + 2, rows, 1), a = `${colLetter_(c0 + 2)}${F}`;
    [['>', '#0b7a3b'], ['<', '#cc0000']].forEach(([op, color]) => {
      rules.push(SpreadsheetApp.newConditionalFormatRule()
        .whenFormulaSatisfied(`=AND(ISNUMBER(${a}),${a}${op}0)`)
        .setFontColor(color).setBold(true).setRanges([move]).build());
    });
  }
  sh.getRange(CMP_ROW.HDR, 1, 1, nCols).setValues([heads])
    .setFontWeight('bold').setHorizontalAlignment('center').setWrap(true).setBackground('#efefef');
  sh.setRowHeight(CMP_ROW.HDR, 40);
  sh.setColumnWidth(1, 115);
  sh.setColumnWidth(2, 130);
  sh.setFrozenRows(CMP_ROW.HDR);
  sh.setFrozenColumns(2);
  sh.setConditionalFormatRules(rules);
}

/* ============================================================= helpers */

function fetchData_(path, required) {
  let url, headers = {};
  if (CFG.GITHUB_TOKEN) {
    url = `https://api.github.com/repos/${CFG.GITHUB_OWNER}/${CFG.GITHUB_REPO}/contents/${path}?ref=${CFG.BRANCH}`;
    headers = { Authorization: 'Bearer ' + CFG.GITHUB_TOKEN, Accept: 'application/vnd.github.raw+json' };
  } else {
    url = `https://raw.githubusercontent.com/${CFG.GITHUB_OWNER}/${CFG.GITHUB_REPO}/${CFG.BRANCH}/${path}?t=${Date.now()}`;
  }
  const res = UrlFetchApp.fetch(url, { headers: headers, muteHttpExceptions: true });
  if (res.getResponseCode() === 200) return JSON.parse(res.getContentText());
  if (!required) return null;
  throw new Error(`GitHub answered ${res.getResponseCode()} for ${path}. ` +
    'Check GITHUB_OWNER / GITHUB_REPO at the top, and that the GitHub workflow has run at least once.');
}

function link_(sym) {
  return SpreadsheetApp.newRichTextValue().setText(sym)
    .setLinkUrl('https://www.tradingview.com/chart/?symbol=NSE:' + sym.replace(/[-&]/g, '_')).build();
}
function toDate_(s) { const [y, m, d] = s.split('-').map(Number); return new Date(y, m - 1, d, 12); }
function pretty_(s) { if (!s) return ''; const [y, m, d] = s.split('-').map(Number); return `${d} ${MONTHS[m - 1]} ${y}`; }
function num_(v) { return (v === null || v === undefined || v === '') ? '' : v; }
function colLetter_(c) { let s = ''; while (c > 0) { const m = (c - 1) % 26; s = String.fromCharCode(65 + m) + s; c = (c - m - 1) / 26; } return s; }

import crypto from "node:crypto";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const REQUIRED_HEADERS = [
  "RECORD_TYPE",
  "DESCRIPTION",
  "EXTERNAL_REFERENCE",
  "NET_CREDIT_AMOUNT",
  "NET_DEBIT_AMOUNT",
  "GROSS_AMOUNT",
  "MP_FEE_AMOUNT",
  "SHIPPING_FEE_AMOUNT",
  "BALANCE",
];

export class NoDeletionCombinationError extends Error {
  constructor(message, details = {}) {
    super(message);
    this.name = "NoDeletionCombinationError";
    this.details = details;
  }
}

function toCents(value, label) {
  const number = Number(value ?? 0);
  if (!Number.isFinite(number)) throw new Error(`Non-numeric ${label}: ${value}`);
  return Math.round(number * 100);
}

function asNumber(cents) {
  return cents / 100;
}

function seededRandom(seed) {
  let state = Number(seed) >>> 0;
  if (state === 0) state = 0x9e3779b9;
  return () => {
    state ^= state << 13;
    state ^= state >>> 17;
    state ^= state << 5;
    return (state >>> 0) / 4294967296;
  };
}

function schemaFor(rows) {
  if (!Array.isArray(rows) || rows.length < 3) throw new Error("Workbook must contain a header, an initial balance row, and a Total row");
  const header = rows[0].map((value) => String(value ?? "").trim());
  const index = Object.fromEntries(header.map((name, column) => [name, column]));
  const missing = REQUIRED_HEADERS.filter((name) => !(name in index));
  if (missing.length) throw new Error(`Missing required columns: ${missing.join(", ")}`);
  return index;
}

function totalRowIndex(rows, schema) {
  let last = rows.length - 1;
  while (last > 0 && rows[last].every((value) => value === null || value === "")) last -= 1;
  if (String(rows[last][schema.RECORD_TYPE] ?? "").trim() !== "Total") throw new Error("The last populated row must have RECORD_TYPE = Total");
  return last;
}

function assertCurrency(rows, schema, totalIndex) {
  const currencies = new Set();
  const currencyColumn = rows[0].findIndex((value) => String(value ?? "").trim() === "CURRENCY");
  if (currencyColumn < 0) return null;
  for (let i = 1; i < totalIndex; i += 1) {
    const currency = String(rows[i][currencyColumn] ?? "").trim();
    if (currency) currencies.add(currency);
  }
  if (currencies.size > 1) throw new Error(`Multiple currencies are not supported in one run: ${[...currencies].join(", ")}`);
  return [...currencies][0] ?? null;
}

export function parseAmountTarget(text) {
  const value = String(text ?? "").trim();
  const exact = value.match(/^([0-9]+(?:\.[0-9]{1,2})?)$/);
  if (exact) {
    const cents = toCents(exact[1], "delete amount");
    if (cents <= 0) throw new Error("Delete amount must be positive");
    return { kind: "exact", minCents: cents, maxCents: cents };
  }
  const range = value.match(/^([0-9]+(?:\.[0-9]{1,2})?)\s*(?:-|\.\.)\s*([0-9]+(?:\.[0-9]{1,2})?)$/);
  if (!range) throw new Error('Delete amount must be an exact amount such as "225.00" or a range such as "200-250"');
  const minCents = toCents(range[1], "minimum delete amount");
  const maxCents = toCents(range[2], "maximum delete amount");
  if (minCents <= 0 || maxCents < minCents) throw new Error("Delete amount range must be positive and ordered from low to high");
  return { kind: "range", minCents, maxCents };
}

export function selectDeletionRows(rows, target, seed) {
  const schema = schemaFor(rows);
  const totalIndex = totalRowIndex(rows, schema);
  const candidates = [];
  for (let i = 1; i < totalIndex; i += 1) {
    const description = String(rows[i][schema.DESCRIPTION] ?? "").trim();
    const reference = String(rows[i][schema.EXTERNAL_REFERENCE] ?? "").trim();
    const amountCents = toCents(rows[i][schema.NET_CREDIT_AMOUNT], `NET_CREDIT_AMOUNT row ${i + 1}`);
    if (description === "Payment" && !reference.startsWith("WDLI") && amountCents > 1000 && amountCents < 3500) {
      candidates.push({ rowIndex: i, excelRow: i + 1, amountCents });
    }
  }
  if (!candidates.length) throw new NoDeletionCombinationError("No eligible Payment rows satisfy 10 < NET_CREDIT_AMOUNT < 35");

  const random = seededRandom(seed);
  for (let i = candidates.length - 1; i > 0; i -= 1) {
    const j = Math.floor(random() * (i + 1));
    [candidates[i], candidates[j]] = [candidates[j], candidates[i]];
  }

  const largestCandidate = Math.max(...candidates.map((candidate) => candidate.amountCents));
  const searchLimit = target.maxCents + largestCandidate;
  const previousSum = new Int32Array(searchLimit + 1);
  const itemAtSum = new Int32Array(searchLimit + 1);
  previousSum.fill(-2);
  itemAtSum.fill(-1);
  previousSum[0] = -1;
  for (let itemIndex = 0; itemIndex < candidates.length; itemIndex += 1) {
    const amount = candidates[itemIndex].amountCents;
    for (let sum = searchLimit - amount; sum >= 0; sum -= 1) {
      if (previousSum[sum] !== -2 && previousSum[sum + amount] === -2) {
        previousSum[sum + amount] = sum;
        itemAtSum[sum + amount] = itemIndex;
      }
    }
  }

  const reachable = [];
  for (let sum = target.minCents; sum <= target.maxCents; sum += 1) {
    if (previousSum[sum] !== -2) reachable.push(sum);
  }
  if (!reachable.length) {
    let lower = null;
    let higher = null;
    for (let sum = target.minCents - 1; sum >= 0; sum -= 1) {
      if (previousSum[sum] !== -2) { lower = sum; break; }
    }
    for (let sum = target.maxCents + 1; sum <= searchLimit; sum += 1) {
      if (previousSum[sum] !== -2) { higher = sum; break; }
    }
    throw new NoDeletionCombinationError("No eligible subset matches the requested deletion amount", { lowerCents: lower, higherCents: higher, eligibleCount: candidates.length });
  }
  const chosenSum = target.kind === "exact" ? reachable[0] : reachable[Math.floor(random() * reachable.length)];
  const chosen = [];
  let cursor = chosenSum;
  while (cursor > 0) {
    const itemIndex = itemAtSum[cursor];
    if (itemIndex < 0) throw new Error("Internal subset reconstruction error");
    chosen.push(candidates[itemIndex]);
    cursor = previousSum[cursor];
  }
  return {
    rowIndexes: chosen.map((candidate) => candidate.rowIndex).sort((a, b) => a - b),
    rows: chosen.sort((a, b) => a.rowIndex - b.rowIndex),
    totalCents: chosenSum,
    eligibleCount: candidates.length,
  };
}

function findWdliGroups(rows, schema, totalIndex) {
  const groups = [];
  const seen = new Set();
  let i = 2;
  while (i < totalIndex) {
    const reference = String(rows[i][schema.EXTERNAL_REFERENCE] ?? "").trim();
    if (!reference.startsWith("WDLI")) { i += 1; continue; }
    if (seen.has(reference)) throw new Error(`WDLI reference appears in multiple non-contiguous groups: ${reference}`);
    const rowIndexes = [];
    while (i < totalIndex && String(rows[i][schema.EXTERNAL_REFERENCE] ?? "").trim() === reference) {
      rowIndexes.push(i);
      i += 1;
    }
    seen.add(reference);
    if (rowIndexes.length !== 3) throw new Error(`WDLI withdrawal group ${reference} must contain exactly three contiguous rows`);
    const directions = rowIndexes.map((rowIndex) => {
      const credit = toCents(rows[rowIndex][schema.NET_CREDIT_AMOUNT], `WDLI credit row ${rowIndex + 1}`);
      const debit = toCents(rows[rowIndex][schema.NET_DEBIT_AMOUNT], `WDLI debit row ${rowIndex + 1}`);
      if (credit > 0 && debit === 0) return "credit";
      if (debit > 0 && credit === 0) return "debit";
      return "invalid";
    });
    if (directions.join(",") !== "debit,credit,debit") throw new Error(`WDLI withdrawal group ${reference} must use debit, credit, debit directions`);
    groups.push({ reference, rowIndexes });
  }
  return groups;
}

function recalculateTotal(rows, schema, totalIndex) {
  let sumCredit = 0;
  let sumDebit = 0;
  let sumGross = 0;
  let sumMpFee = 0;
  let sumShippingFee = 0;
  for (let i = 1; i < totalIndex; i += 1) {
    sumCredit += toCents(rows[i][schema.NET_CREDIT_AMOUNT], `credit row ${i + 1}`);
    sumDebit += toCents(rows[i][schema.NET_DEBIT_AMOUNT], `debit row ${i + 1}`);
    sumGross += toCents(rows[i][schema.GROSS_AMOUNT], `gross row ${i + 1}`);
    sumMpFee += toCents(rows[i][schema.MP_FEE_AMOUNT], `MP fee row ${i + 1}`);
    sumShippingFee += toCents(rows[i][schema.SHIPPING_FEE_AMOUNT], `shipping fee row ${i + 1}`);
  }
  rows[totalIndex][schema.NET_CREDIT_AMOUNT] = asNumber(sumCredit - sumDebit);
  rows[totalIndex][schema.NET_DEBIT_AMOUNT] = 0;
  rows[totalIndex][schema.GROSS_AMOUNT] = asNumber(sumGross);
  rows[totalIndex][schema.MP_FEE_AMOUNT] = asNumber(sumMpFee);
  rows[totalIndex][schema.SHIPPING_FEE_AMOUNT] = asNumber(sumShippingFee);
  rows[totalIndex][schema.BALANCE] = 0;
  return { netCents: sumCredit - sumDebit, grossCents: sumGross, mpFeeCents: sumMpFee, shippingFeeCents: sumShippingFee };
}

export function validateReconciledRows(rows) {
  const schema = schemaFor(rows);
  const totalIndex = totalRowIndex(rows, schema);
  const groups = findWdliGroups(rows, schema, totalIndex);
  let previousBalance = toCents(rows[1][schema.BALANCE], "initial balance");
  for (let i = 2; i < totalIndex; i += 1) {
    const expected = previousBalance + toCents(rows[i][schema.NET_CREDIT_AMOUNT], `credit row ${i + 1}`) - toCents(rows[i][schema.NET_DEBIT_AMOUNT], `debit row ${i + 1}`);
    const actual = toCents(rows[i][schema.BALANCE], `balance row ${i + 1}`);
    if (actual !== expected) throw new Error(`Balance recurrence failed at row ${i + 1}: expected ${asNumber(expected)}, got ${asNumber(actual)}`);
    previousBalance = actual;
  }
  for (const group of groups) {
    const withdrawal = toCents(rows[group.rowIndexes[0] - 1][schema.BALANCE], `balance before ${group.reference}`);
    for (const rowIndex of group.rowIndexes) {
      const credit = toCents(rows[rowIndex][schema.NET_CREDIT_AMOUNT], `WDLI credit row ${rowIndex + 1}`);
      const debit = toCents(rows[rowIndex][schema.NET_DEBIT_AMOUNT], `WDLI debit row ${rowIndex + 1}`);
      if ((credit > 0 && credit !== withdrawal) || (debit > 0 && debit !== withdrawal)) throw new Error(`WDLI amount does not equal preceding balance for ${group.reference}`);
    }
    if (toCents(rows[group.rowIndexes.at(-1)][schema.BALANCE], `ending WDLI balance ${group.reference}`) !== 0) throw new Error(`WDLI group ${group.reference} must end at zero balance`);
  }
  const expectedRows = rows.map((row) => [...row]);
  const totals = recalculateTotal(expectedRows, schema, totalIndex);
  for (const column of [schema.NET_CREDIT_AMOUNT, schema.NET_DEBIT_AMOUNT, schema.GROSS_AMOUNT, schema.MP_FEE_AMOUNT, schema.SHIPPING_FEE_AMOUNT, schema.BALANCE]) {
    if (toCents(rows[totalIndex][column], `Total row column ${column + 1}`) !== toCents(expectedRows[totalIndex][column], `expected Total row column ${column + 1}`)) throw new Error(`Total row mismatch in column ${column + 1}`);
  }
  return { totalIndex, groups, totals, endingBalanceCents: previousBalance };
}

export function reconcileRows(inputRows, options) {
  const rows = inputRows.map((row) => [...row]);
  const schema = schemaFor(rows);
  const originalTotalIndex = totalRowIndex(rows, schema);
  const currency = assertCurrency(rows, schema, originalTotalIndex);
  const selection = selectDeletionRows(rows, options.target, options.seed);
  const selectedSet = new Set(selection.rowIndexes);
  const deletedRows = selection.rows.map((selected) => ({
    originalExcelRow: selected.excelRow,
    amountCents: selected.amountCents,
    sourceId: rows[selected.rowIndex][rows[0].findIndex((value) => String(value ?? "").trim() === "SOURCE_ID")] ?? null,
    externalReference: rows[selected.rowIndex][schema.EXTERNAL_REFERENCE] ?? null,
  }));
  const outputRows = rows.filter((_, index) => !selectedSet.has(index));
  const totalIndex = totalRowIndex(outputRows, schema);

  let previousBalance = toCents(outputRows[1][schema.BALANCE], "initial balance");
  for (let i = 2; i < totalIndex; i += 1) {
    const reference = String(outputRows[i][schema.EXTERNAL_REFERENCE] ?? "").trim();
    if (reference.startsWith("WDLI")) {
      previousBalance = toCents(outputRows[i][schema.BALANCE], `preserved WDLI balance row ${i + 1}`);
      continue;
    }
    previousBalance += toCents(outputRows[i][schema.NET_CREDIT_AMOUNT], `credit row ${i + 1}`) - toCents(outputRows[i][schema.NET_DEBIT_AMOUNT], `debit row ${i + 1}`);
    outputRows[i][schema.BALANCE] = asNumber(previousBalance);
  }

  const wdliGroups = findWdliGroups(outputRows, schema, totalIndex);
  const wdliSummary = [];
  for (const group of wdliGroups) {
    const withdrawal = toCents(outputRows[group.rowIndexes[0] - 1][schema.BALANCE], `balance before ${group.reference}`);
    let running = withdrawal;
    for (const rowIndex of group.rowIndexes) {
      const oldCredit = toCents(outputRows[rowIndex][schema.NET_CREDIT_AMOUNT], `WDLI credit row ${rowIndex + 1}`);
      const newCredit = oldCredit > 0 ? withdrawal : 0;
      const newDebit = oldCredit > 0 ? 0 : withdrawal;
      const gross = newCredit - newDebit;
      running += gross;
      outputRows[rowIndex][schema.NET_CREDIT_AMOUNT] = asNumber(newCredit);
      outputRows[rowIndex][schema.NET_DEBIT_AMOUNT] = asNumber(newDebit);
      outputRows[rowIndex][schema.GROSS_AMOUNT] = asNumber(gross);
      outputRows[rowIndex][schema.BALANCE] = asNumber(running);
    }
    if (running !== 0) throw new Error(`WDLI group ${group.reference} does not end at zero after adjustment`);
    wdliSummary.push({ reference: group.reference, withdrawalCents: withdrawal, excelRows: group.rowIndexes.map((index) => index + 1) });
  }

  const totals = recalculateTotal(outputRows, schema, totalIndex);
  const validation = validateReconciledRows(outputRows);
  return {
    rows: outputRows,
    deletedRowIndexes: selection.rowIndexes,
    summary: {
      seed: Number(options.seed),
      currency,
      eligibleCount: selection.eligibleCount,
      deletedCount: selection.rowIndexes.length,
      deletedTotalCents: selection.totalCents,
      deletedRows,
      wdliGroups: wdliSummary,
      totals,
      endingBalanceCents: validation.endingBalanceCents,
    },
  };
}

function parseArgs(argv) {
  const args = {};
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (token === "--inspect-only") { args.inspectOnly = true; continue; }
    if (!token.startsWith("--")) throw new Error(`Unexpected argument: ${token}`);
    const key = token.slice(2);
    const value = argv[i + 1];
    if (!value || value.startsWith("--")) throw new Error(`Missing value for ${token}`);
    args[key] = value;
    i += 1;
  }
  if (!args.input) throw new Error("--input is required");
  if (!args["delete-amount"]) throw new Error("--delete-amount is required");
  return args;
}

async function loadWorkbookRows(SpreadsheetFile, FileBlob, inputPath, sheetName) {
  const workbook = await SpreadsheetFile.importXlsx(await FileBlob.load(inputPath));
  const sheet = sheetName ? workbook.worksheets.getItem(sheetName) : workbook.worksheets.getItemAt(0);
  const used = sheet.getUsedRange(true);
  const rows = used.values;
  schemaFor(rows);
  return { workbook, sheet, rows };
}

async function renderInspection(workbook, sheet, rows, targetDir, label) {
  await fs.mkdir(targetDir, { recursive: true });
  const totalIndex = totalRowIndex(rows, schemaFor(rows));
  const previews = [];
  const ranges = [
    { name: `${label}-top.png`, range: `A1:P${Math.min(25, totalIndex + 1)}` },
    { name: `${label}-total.png`, range: `A${Math.max(1, totalIndex - 5)}:P${totalIndex + 1}` },
  ];
  for (const item of ranges) {
    const blob = await workbook.render({ sheetName: sheet.name, range: item.range, scale: 1.5, format: "png" });
    const previewPath = path.join(targetDir, item.name);
    await fs.writeFile(previewPath, new Uint8Array(await blob.arrayBuffer()));
    previews.push(previewPath);
  }
  return previews;
}

function compactDeletedRows(sheet, rowCount, columnCount, deletedIndexes) {
  let sourceStart = 0;
  let destinationStart = 0;
  for (const deletedIndex of deletedIndexes) {
    const blockLength = deletedIndex - sourceStart;
    if (blockLength > 0 && sourceStart !== destinationStart) {
      sheet.getRangeByIndexes(destinationStart, 0, blockLength, columnCount).copyFrom(sheet.getRangeByIndexes(sourceStart, 0, blockLength, columnCount), "all");
    }
    destinationStart += blockLength;
    sourceStart = deletedIndex + 1;
  }
  const finalBlockLength = rowCount - sourceStart;
  if (finalBlockLength > 0 && sourceStart !== destinationStart) {
    sheet.getRangeByIndexes(destinationStart, 0, finalBlockLength, columnCount).copyFrom(sheet.getRangeByIndexes(sourceStart, 0, finalBlockLength, columnCount), "all");
  }
  sheet.getRangeByIndexes(rowCount - deletedIndexes.length, 0, deletedIndexes.length, columnCount).clear({ applyTo: "all" });
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const inputPath = path.resolve(args.input);
  const target = parseAmountTarget(args["delete-amount"]);
  const seed = args.seed === undefined ? crypto.randomInt(1, 0x7fffffff) : Number(args.seed);
  if (!Number.isInteger(seed)) throw new Error("--seed must be an integer");
  const previewDir = args["preview-dir"] ? path.resolve(args["preview-dir"]) : await fs.mkdtemp(path.join(os.tmpdir(), "payment-ledger-reconciler-"));
  const { FileBlob, SpreadsheetFile } = await import("@oai/artifact-tool");
  const { workbook, sheet, rows } = await loadWorkbookRows(SpreadsheetFile, FileBlob, inputPath, args.sheet);
  const selection = selectDeletionRows(rows, target, seed);
  const sourcePreviews = await renderInspection(workbook, sheet, rows, previewDir, "source");
  if (args.inspectOnly) {
    console.log(JSON.stringify({ mode: "inspect", inputPath, sheet: sheet.name, seed, target, eligibleCount: selection.eligibleCount, selectedCount: selection.rowIndexes.length, selectedTotalCents: selection.totalCents, previews: sourcePreviews }, null, 2));
    return;
  }

  const outputPath = path.resolve(args.output ?? path.join(path.dirname(inputPath), `${path.basename(inputPath, path.extname(inputPath))}_reconciled.xlsx`));
  if (outputPath === inputPath) throw new Error("Output path must differ from input path");
  const result = reconcileRows(rows, { target, seed });
  compactDeletedRows(sheet, rows.length, rows[0].length, result.deletedRowIndexes);
  const compactedOriginal = rows.filter((_, index) => !new Set(result.deletedRowIndexes).has(index));
  const schema = schemaFor(result.rows);
  const totalIndex = totalRowIndex(result.rows, schema);
  for (let i = 2; i < totalIndex; i += 1) {
    const reference = String(result.rows[i][schema.EXTERNAL_REFERENCE] ?? "").trim();
    if (reference.startsWith("WDLI")) {
      sheet.getRangeByIndexes(i, schema.NET_CREDIT_AMOUNT, 1, 3).values = [[result.rows[i][schema.NET_CREDIT_AMOUNT], result.rows[i][schema.NET_DEBIT_AMOUNT], result.rows[i][schema.GROSS_AMOUNT]]];
      sheet.getRangeByIndexes(i, schema.BALANCE, 1, 1).values = [[result.rows[i][schema.BALANCE]]];
    } else if (toCents(compactedOriginal[i][schema.BALANCE], `original balance row ${i + 1}`) !== toCents(result.rows[i][schema.BALANCE], `new balance row ${i + 1}`)) {
      sheet.getRangeByIndexes(i, schema.BALANCE, 1, 1).values = [[result.rows[i][schema.BALANCE]]];
    }
  }
  sheet.getRangeByIndexes(totalIndex, schema.NET_CREDIT_AMOUNT, 1, 5).values = [[result.rows[totalIndex][schema.NET_CREDIT_AMOUNT], result.rows[totalIndex][schema.NET_DEBIT_AMOUNT], result.rows[totalIndex][schema.GROSS_AMOUNT], result.rows[totalIndex][schema.MP_FEE_AMOUNT], result.rows[totalIndex][schema.SHIPPING_FEE_AMOUNT]]];
  sheet.getRangeByIndexes(totalIndex, schema.BALANCE, 1, 1).values = [[0]];
  workbook.recalculate();
  const errors = await workbook.inspect({ kind: "match", searchTerm: "#REF!|#DIV/0!|#VALUE!|#NAME\\?|#N/A|#NUM!|#NULL!|#SPILL!|#CALC!", options: { useRegex: true, maxResults: 300 }, summary: "final formula error scan" });
  if (!String(errors.ndjson).includes("matched 0")) throw new Error(`Formula error scan did not pass: ${errors.ndjson}`);
  const outputPreviews = await renderInspection(workbook, sheet, result.rows, previewDir, "output");
  await fs.mkdir(path.dirname(outputPath), { recursive: true });
  const output = await SpreadsheetFile.exportXlsx(workbook);
  await output.save(outputPath);

  const saved = await loadWorkbookRows(SpreadsheetFile, FileBlob, outputPath, sheet.name);
  const savedRows = saved.rows.slice(0, result.rows.length);
  validateReconciledRows(savedRows);
  console.log(JSON.stringify({ mode: "write", inputPath, outputPath, sheet: sheet.name, target, previews: [...sourcePreviews, ...outputPreviews], summary: result.summary }, null, 2));
}

const isDirectRun = process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
if (isDirectRun) {
  main().catch((error) => {
    const details = error instanceof NoDeletionCombinationError ? error.details : undefined;
    console.error(JSON.stringify({ error: error.message, name: error.name, details }, null, 2));
    process.exitCode = 1;
  });
}

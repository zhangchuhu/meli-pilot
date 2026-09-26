import test from "node:test";
import assert from "node:assert/strict";

import {
  NoDeletionCombinationError,
  parseAmountTarget,
  reconcileRows,
  selectDeletionRows,
} from "../scripts/reconcile-ledger.mjs";

const HEADER = [
  "RELEASE_DATE",
  "SOURCE_ID",
  "EXTERNAL_REFERENCE",
  "RECORD_TYPE",
  "DESCRIPTION",
  "CURRENCY",
  "NET_CREDIT_AMOUNT",
  "NET_DEBIT_AMOUNT",
  "GROSS_AMOUNT",
  "MP_FEE_AMOUNT",
  "SHIPPING_FEE_AMOUNT",
  "PRODUCT_IDENTIFIER",
  "SHIPPING_ID",
  "ORDER_ID",
  "PACK_ID",
  "BALANCE",
];

function row({ reference = "", recordType = "Release", description = "", g = 0, h = 0, i = g - h, j = 0, k = 0, p = 0 }) {
  return ["2026-08-01", "source", reference, recordType, description, "USD", g, h, i, j, k, "product", "shipping", "order", "pack", p];
}

test("parses exact and inclusive range targets", () => {
  assert.deepEqual(parseAmountTarget("225.00"), { kind: "exact", minCents: 22500, maxCents: 22500 });
  assert.deepEqual(parseAmountTarget("200-250"), { kind: "range", minCents: 20000, maxCents: 25000 });
});

test("selects an exact eligible Payment subset in cents", () => {
  const rows = [
    HEADER,
    row({ recordType: "Initial available balance", g: 100, i: 100, p: 100 }),
    row({ reference: "A", description: "Payment", g: 12 }),
    row({ reference: "B", description: "Payment", g: 15 }),
    row({ reference: "C", description: "Payment", g: 18 }),
    row({ reference: "D", description: "Refund", g: 30 }),
    row({ recordType: "Total" }),
  ];

  const result = selectDeletionRows(rows, { kind: "exact", minCents: 3000, maxCents: 3000 }, 42);
  assert.equal(result.totalCents, 3000);
  assert.deepEqual(result.rowIndexes.map((index) => rows[index][2]).sort(), ["A", "C"]);
});

test("fails instead of silently changing an impossible exact target", () => {
  const rows = [
    HEADER,
    row({ recordType: "Initial available balance", g: 100, i: 100, p: 100 }),
    row({ reference: "A", description: "Payment", g: 12 }),
    row({ reference: "B", description: "Payment", g: 15 }),
    row({ recordType: "Total" }),
  ];

  assert.throws(
    () => selectDeletionRows(rows, { kind: "exact", minCents: 1300, maxCents: 1300 }, 7),
    NoDeletionCombinationError,
  );
});

test("range selection stays inside the requested inclusive bounds and excludes WDLI", () => {
  const rows = [
    HEADER,
    row({ recordType: "Initial available balance", g: 100, i: 100, p: 100 }),
    row({ reference: "A", description: "Payment", g: 12 }),
    row({ reference: "B", description: "Payment", g: 15 }),
    row({ reference: "WDLI_ignore", description: "Payment", g: 20 }),
    row({ reference: "C", description: "Refund", g: 18 }),
    row({ recordType: "Total" }),
  ];
  const result = selectDeletionRows(rows, { kind: "range", minCents: 1100, maxCents: 1600 }, 12);
  assert.ok(result.totalCents >= 1100 && result.totalCents <= 1600);
  assert.equal(result.rows.some((candidate) => rows[candidate.rowIndex][2].startsWith("WDLI")), false);
});

test("deletes first, recalculates non-WDLI balances, then adjusts WDLI withdrawal and Total", () => {
  const wdli = "WDLI_example";
  const rows = [
    HEADER,
    row({ recordType: "Initial available balance", g: 100, i: 100, p: 100 }),
    row({ reference: "KEEP", description: "Payment", g: 20, i: 30, j: -5, k: -5, p: 999 }),
    row({ reference: "DELETE", description: "Payment", g: 15, i: 20, j: -3, k: -2, p: 999 }),
    row({ reference: wdli, description: "Reserve for payment", h: 140, i: -140, p: 0 }),
    row({ reference: wdli, description: "Reserve for payment", g: 140, i: 140, p: 140 }),
    row({ reference: wdli, description: "Payment", h: 140, i: -140, p: 0 }),
    row({ reference: "AFTER", description: "Refund", g: 5, i: 0, p: 999 }),
    row({ recordType: "Total", g: 999, h: 0, i: 999, j: 999, k: 999, p: 999 }),
  ];

  const result = reconcileRows(rows, { target: { kind: "exact", minCents: 1500, maxCents: 1500 }, seed: 9 });
  const out = result.rows;
  const wdliRows = out.filter((candidate) => candidate[2] === wdli);
  const total = out.at(-1);

  assert.equal(result.summary.deletedTotalCents, 1500);
  assert.equal(out.some((candidate) => candidate[2] === "DELETE"), false);
  assert.equal(out.find((candidate) => candidate[2] === "KEEP")[15], 120);
  assert.deepEqual(wdliRows.map((candidate) => candidate.slice(6, 9)), [
    [0, 120, -120],
    [120, 0, 120],
    [0, 120, -120],
  ]);
  assert.deepEqual(wdliRows.map((candidate) => candidate[15]), [0, 120, 0]);
  assert.equal(out.find((candidate) => candidate[2] === "AFTER")[15], 5);
  assert.deepEqual([total[6], total[7], total[8], total[9], total[10], total[15]], [5, 0, 10, -5, -5, 0]);
  assert.equal(result.summary.wdliGroups[0].withdrawalCents, 12000);
});

test("rejects a WDLI group that is not the expected three-row withdrawal pattern", () => {
  const rows = [
    HEADER,
    row({ recordType: "Initial available balance", g: 100, i: 100, p: 100 }),
    row({ reference: "KEEP", description: "Payment", g: 20, p: 120 }),
    row({ reference: "WDLI_bad", description: "Reserve for payment", h: 120, p: 0 }),
    row({ reference: "WDLI_bad", description: "Payment", g: 120, p: 120 }),
    row({ recordType: "Total" }),
  ];

  assert.throws(
    () => reconcileRows(rows, { target: { kind: "exact", minCents: 2000, maxCents: 2000 }, seed: 3 }),
    /three contiguous rows/,
  );
});

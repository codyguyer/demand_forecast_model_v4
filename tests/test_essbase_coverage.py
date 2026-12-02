from __future__ import annotations

import csv
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

import pandas as pd
from openpyxl import Workbook

from src.demand_forecast import essbase_coverage as cov

AS_OF = date(2026, 9, 8)  # last complete month = Aug 2026
FYS = [2022, 2023, 2024, 2025, 2026]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #


def _rows_for(member: str, bu: str, fys=FYS, value=1.0, months=MONTHS, blank_last_month=False):
    rows = []
    for fy in fys:
        for m in months:
            v = value
            if blank_last_month and fy == 2026 and m == "Aug":
                v = 0.0
            rows.append([member, bu, m, f"FY{fy % 100:02d}", v])
    return rows


def _write_row_grid(path: Path, sheets: dict[str, list[list[object]]], skiprows: int = 5) -> None:
    """Mirror the real grids: POV rows 1..skiprows, a measure header row at
    ``skiprows + 1`` (read but dropped: member is blank), data from ``skiprows + 2``."""
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        for name, rows in sheets.items():
            header = [[None, None, None, None, "Inv Qty"]]
            pd.DataFrame(header + rows).to_excel(writer, sheet_name=name, header=False, index=False, startrow=skiprows)


def _write_catalog(path: Path, rows: list[dict]) -> None:
    pd.DataFrame(rows).to_excel(path, index=False)


CATALOG = [
    {"group_key": "204", "business_unit_code": "D100", "sku_list": "Prod_204", "salesforce_feature_mode": "quantity", "forecast_status": "active", "is_active": True},
    {"group_key": "Synthesis Casework", "business_unit_code": "D200", "sku_list": "Synthesis Casework|Budget Input_Total Casework", "salesforce_feature_mode": "dollars", "forecast_status": "active", "is_active": True},
    {"group_key": "Comfort Stools", "business_unit_code": "D100", "sku_list": "ST-COMFORT", "salesforce_feature_mode": "quantity", "forecast_status": "active", "is_active": True},
    {"group_key": "OldThing", "business_unit_code": "D300", "sku_list": "Prod_999", "salesforce_feature_mode": "quantity", "forecast_status": "archived", "is_active": False},
]


def _target(workbook: Path, sheets, checks, fy_rule=None, layout="row_grid", **kw) -> cov.CoverageTarget:
    return cov.CoverageTarget(
        key="t", layout=layout, workbook=workbook,
        sheets=tuple(cov.SheetSpec(name=n, layout_args=a, measure=m) for n, a, m in sheets),
        checks=tuple(cov.CheckSpec(name=c, severity=s, params=p) for c, s, p in checks),
        fy_rule=fy_rule or cov.FyRule(kind="last_n_fy", n=5), **kw,
    )


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)
        self.catalog = self.dir / "catalog.xlsx"
        _write_catalog(self.catalog, CATALOG)
        self.roster = cov.roster_from_catalog(self.catalog)
        self.resolver = cov.catalog_resolver(cov.build_catalog_maps_compat(self.catalog))
        self.ctx = cov.build_context(AS_OF, cov.FyRule(kind="last_n_fy", n=5))

    def tearDown(self) -> None:
        self._td.cleanup()

    def screen(self, target: cov.CoverageTarget, resolver=None):
        frame, infos = cov.read_target_frame(target)
        frame = cov.resolve_members(frame, resolver or self.resolver)
        return cov.run_workbook_checks(frame, self.roster, target, self.ctx), frame, infos

    def by_name(self, results, name):
        return next(r for r in results if r.check == name)


# --------------------------------------------------------------------------- #
# rosters / FY rules / helpers
# --------------------------------------------------------------------------- #


class TestRosterAndRules(_Base):
    def test_catalog_roster_drops_archived_and_discontinued(self) -> None:
        self.assertEqual(sorted(self.roster.pairs()), [("204", "D100"), ("COMFORT STOOLS", "D100"), ("SYNTHESIS CASEWORK", "D200")])
        self.assertEqual(self.roster.archived_pairs, 1)
        disc = self.dir / "disc.csv"
        disc.write_text("product_code,bu_code,reason\n204,D100,discontinued\n", encoding="utf-8")
        r2 = cov.roster_from_catalog(self.catalog, disc)
        self.assertNotIn(("204", "D100"), r2.pairs())
        self.assertEqual(r2.discontinued_excluded, 1)

    def test_fy_rules(self) -> None:
        self.assertEqual(cov.FyRule(kind="last_n_fy", n=5).required_fys(AS_OF), FYS)
        self.assertEqual(cov.FyRule(kind="current_fy_only").required_fys(AS_OF), [2026])
        self.assertEqual(cov.FyRule(kind="current_fy_only", next_fy_from_month=10).required_fys(date(2026, 9, 30)), [2026])
        self.assertEqual(cov.FyRule(kind="current_fy_only", next_fy_from_month=10).required_fys(date(2026, 10, 1)), [2026, 2027])
        self.assertEqual(cov.last_complete_month(AS_OF), pd.Timestamp("2026-08-01"))
        self.assertEqual(cov.last_complete_month(date(2026, 1, 15)), pd.Timestamp("2025-12-01"))

    def test_token_resolver_is_prefix_insensitive(self) -> None:
        roster = cov.roster_constant(["224", "626_S_WS"], bu="D100")
        res = cov.token_resolver(roster)
        self.assertEqual(res("     Prod_224", "D100"), "224")
        self.assertEqual(res("prod_626_S_WS", "D100"), "626_S_WS")
        self.assertIsNone(res("Prod_999", "D100"))


# --------------------------------------------------------------------------- #
# row_grid checks
# --------------------------------------------------------------------------- #


class TestRowGridChecks(_Base):
    CHECKS = [
        ("member_present", "fail", {}),
        ("fy_complete", "fail", {"fys": "required"}),
        ("value_presence", "fail", {"scope": "last_complete_month", "min_nonzero_rows": 1}),
        ("duplicate_member_rows", "fail", {}),
        ("unmapped_members_with_value", "warn", {}),
    ]

    def _wb(self, qty_rows, dollars_rows=None):
        path = self.dir / "Actuals.xlsx"
        sheets = {"Essbase_raw_data_qty": qty_rows}
        if dollars_rows is not None:
            sheets["Essbase_raw_data_dollars"] = dollars_rows
        _write_row_grid(path, sheets)
        return _target(path, [("Essbase_raw_data_qty", {"skiprows": 5}, "quantity")] + ([("Essbase_raw_data_dollars", {"skiprows": 5}, "dollars")] if dollars_rows is not None else []), self.CHECKS)

    def test_clean_grid_passes_everything(self) -> None:
        target = self._wb(_rows_for("     Prod_204", "D100") + _rows_for("ST-COMFORT", "D100"), _rows_for("Synthesis Casework", "D200"))
        results, frame, infos = self.screen(target)
        self.assertEqual({r.check: r.status for r in results}, {c: "pass" for c, _, _ in self.CHECKS})
        self.assertEqual(infos[0]["members"], 2)
        self.assertEqual(frame["excel_row"].min(), 7)  # data starts at row 7 with skiprows=5

    def test_missing_member_is_reported_with_rows_to_add(self) -> None:
        target = self._wb(_rows_for("Prod_204", "D100"), _rows_for("Synthesis Casework", "D200"))
        results, _, _ = self.screen(target)
        r = self.by_name(results, "member_present")
        self.assertEqual(r.status, "fail")
        self.assertEqual([f.group_key for f in r.findings], ["Comfort Stools"])
        f = r.findings[0]
        self.assertEqual(f.extra["rows_to_add"], 60)
        self.assertEqual(f.extra["sku_tokens"], ["ST-COMFORT"])
        self.assertEqual(f.sheet, "Essbase_raw_data_qty")

    def test_group_covered_by_alternate_token(self) -> None:
        # Budget grids carry "Budget Input_Total Casework" instead of "Synthesis Casework".
        target = self._wb(_rows_for("Prod_204", "D100") + _rows_for("ST-COMFORT", "D100"), _rows_for("Budget Input_Total Casework", "D200"))
        results, _, _ = self.screen(target)
        self.assertEqual(self.by_name(results, "member_present").status, "pass")

    def test_fy_complete_reports_missing_months(self) -> None:
        rows = _rows_for("Prod_204", "D100") + _rows_for("ST-COMFORT", "D100", months=MONTHS[:11])
        target = self._wb(rows, _rows_for("Synthesis Casework", "D200"))
        results, _, _ = self.screen(target)
        r = self.by_name(results, "fy_complete")
        self.assertEqual(r.status, "fail")
        self.assertEqual(len(r.findings), 5)  # Dec missing in each of 5 FYs
        self.assertEqual(r.findings[0].extra["missing_months"], [12])
        self.assertIn("Dec", r.findings[0].detail)

    def test_zero_rows_count_as_present_for_fy_complete(self) -> None:
        target = self._wb(_rows_for("Prod_204", "D100", value=0.0) + _rows_for("ST-COMFORT", "D100"), _rows_for("Synthesis Casework", "D200"))
        results, _, _ = self.screen(target)
        self.assertEqual(self.by_name(results, "fy_complete").status, "pass")
        self.assertEqual(self.by_name(results, "member_present").status, "pass")

    def test_value_presence_flags_empty_last_month(self) -> None:
        rows = _rows_for("Prod_204", "D100", blank_last_month=True) + _rows_for("ST-COMFORT", "D100", blank_last_month=True)
        target = self._wb(rows, _rows_for("Synthesis Casework", "D200", blank_last_month=True))
        results, _, _ = self.screen(target)
        r = self.by_name(results, "value_presence")
        self.assertEqual(r.status, "fail")
        self.assertEqual(sorted(f.sheet for f in r.findings), ["Essbase_raw_data_dollars", "Essbase_raw_data_qty"])
        self.assertIn("Aug FY26", r.findings[0].detail)

    def test_value_presence_current_fy_ignores_zero_past_years(self) -> None:
        # Forecasts grid: rows for FY22..FY26 but values only in FY26.
        rows = []
        for fy in FYS:
            rows += _rows_for("Prod_204", "D100", fys=[fy], value=(5.0 if fy == 2026 else 0.0))
        rows += _rows_for("ST-COMFORT", "D100", value=3.0)
        path = self.dir / "Forecasts.xlsx"
        _write_row_grid(path, {"Essbase_raw_data_qty": rows, "Essbase_raw_data_dollars": _rows_for("Synthesis Casework", "D200")})
        target = _target(path, [("Essbase_raw_data_qty", {"skiprows": 5}, "quantity"), ("Essbase_raw_data_dollars", {"skiprows": 5}, "dollars")],
                         [("value_presence", "fail", {"scope": "current_fy"})], fy_rule=cov.FyRule(kind="current_fy_only"))
        self.ctx = cov.build_context(AS_OF, target.fy_rule)
        results, _, _ = self.screen(target)
        self.assertEqual(results[0].status, "pass")

    def test_month_close_grace_downgrades_stale_last_month(self) -> None:
        rows = _rows_for("Prod_204", "D100", blank_last_month=True) + _rows_for("ST-COMFORT", "D100", blank_last_month=True)
        target = self._wb(rows, _rows_for("Synthesis Casework", "D200", blank_last_month=True))
        self.ctx = cov.build_context(date(2026, 9, 2), target.fy_rule, month_close_grace_days=3)
        results, _, _ = self.screen(target)
        r = self.by_name(results, "value_presence")
        self.assertEqual(r.status, "warn")
        self.assertTrue(r.downgraded)

    def test_duplicate_member_rows_reports_excel_rows(self) -> None:
        rows = _rows_for("Prod_204", "D100") + _rows_for("ST-COMFORT", "D100") + _rows_for("Prod_204", "D100", fys=[2026])
        target = self._wb(rows, _rows_for("Synthesis Casework", "D200"))
        results, _, _ = self.screen(target)
        r = self.by_name(results, "duplicate_member_rows")
        self.assertEqual(r.status, "fail")
        self.assertEqual(len(r.findings), 1)
        f = r.findings[0]
        self.assertEqual((f.member, f.fy, f.extra["row_count"]), ("PROD_204", 2026, 24))
        self.assertEqual(f.excel_rows[0], 7 + 48)  # first FY26 row of the first block
        self.assertEqual(f.excel_rows[-1], 7 + 120 + 12 - 1)  # last row of the duplicated block

    def test_unmapped_members_only_when_they_carry_value(self) -> None:
        rows = _rows_for("Prod_204", "D100") + _rows_for("ST-COMFORT", "D100") + _rows_for("ITEM_M11-040", "D100", value=0.0) + _rows_for("ITEM_M9-040", "D100", value=7.0)
        target = self._wb(rows, _rows_for("Synthesis Casework", "D200"))
        results, _, _ = self.screen(target)
        r = self.by_name(results, "unmapped_members_with_value")
        self.assertEqual(r.status, "warn")
        self.assertEqual([f.member for f in r.findings], ["ITEM_M9-040"])
        self.assertAlmostEqual(r.findings[0].value, 7.0 * 60)

    def test_bu_alias_maps_roster_bu_to_grid_bu(self) -> None:
        cat = self.dir / "cat2.xlsx"
        _write_catalog(cat, [{"group_key": "9A599001", "business_unit_code": "Division", "sku_list": "ITEM_9A599001", "salesforce_feature_mode": "quantity", "forecast_status": "active", "is_active": True}])
        self.roster = cov.roster_from_catalog(cat)
        self.resolver = cov.catalog_resolver(cov.build_catalog_maps_compat(cat))
        path = self.dir / "ship_like.xlsx"
        _write_row_grid(path, {"Essbase_raw_data_qty": _rows_for("ITEM_9A599001", "D200")})
        t_plain = _target(path, [("Essbase_raw_data_qty", {"skiprows": 5}, "quantity")], [("member_present", "fail", {})])
        t_alias = _target(path, [("Essbase_raw_data_qty", {"skiprows": 5}, "quantity")], [("member_present", "fail", {})], bu_alias={"DIVISION": "D200"})
        self.assertEqual(self.screen(t_plain)[0][0].status, "fail")
        self.assertEqual(self.screen(t_alias)[0][0].status, "pass")

    def test_grid_bu_alias_folds_division_grid_rows_to_d200(self) -> None:
        """All-BU Division grid rows satisfy the roster whether the catalog says Division or D200."""
        path = self.dir / "division_like.xlsx"
        _write_row_grid(path, {"Essbase_raw_data_qty (Division)": _rows_for("ITEM_9A599001", "Division")})
        sheets = [("Essbase_raw_data_qty (Division)", {"skiprows": 5}, "quantity")]
        for catalog_bu in ("Division", "D200"):
            with self.subTest(catalog_bu=catalog_bu):
                cat = self.dir / f"cat_{catalog_bu}.xlsx"
                _write_catalog(cat, [{"group_key": "9A599001", "business_unit_code": catalog_bu, "sku_list": "ITEM_9A599001", "salesforce_feature_mode": "quantity", "forecast_status": "active", "is_active": True}])
                self.roster = cov.roster_from_catalog(cat)
                self.resolver = cov.catalog_resolver(cov.build_catalog_maps_compat(cat))
                target = _target(path, sheets, [("member_present", "fail", {})], grid_bu_alias={"DIVISION": "D200"})
                frame, _ = cov.read_target_frame(target)
                self.assertEqual(set(frame["bu_norm"]), {"D200"})
                self.assertEqual(self.screen(target)[0][0].status, "pass")
        # Without the alias a D200 catalog row finds no grid member (the Division rows don't count).
        plain = _target(path, sheets, [("member_present", "fail", {})])
        self.assertEqual(self.screen(plain)[0][0].status, "fail")

    def test_missing_optional_sheet_is_skipped_required_sheet_raises(self) -> None:
        path = self.dir / "one.xlsx"
        _write_row_grid(path, {"Essbase_raw_data_qty": _rows_for("Prod_204", "D100")})
        opt = cov.CoverageTarget(key="t", layout="row_grid", workbook=path, sheets=(cov.SheetSpec("Essbase_raw_data_qty", {"skiprows": 5}, "quantity"), cov.SheetSpec("Nope", {"skiprows": 5}, "dollars", required=False)))
        frame, infos = cov.read_target_frame(opt)
        self.assertIn("skipped", infos[1])
        req = cov.CoverageTarget(key="t", layout="row_grid", workbook=path, sheets=(cov.SheetSpec("Nope", {"skiprows": 5}, "dollars"),))
        with self.assertRaises(ValueError):
            cov.read_target_frame(req)


# --------------------------------------------------------------------------- #
# column_grid adapter (report-side layouts)
# --------------------------------------------------------------------------- #


class TestColumnGrid(_Base):
    def test_members_down_rows_with_fy_month_headers_and_ref_errors(self) -> None:
        wb = Workbook()
        ws = wb.active
        ws.title = "Total Units (bookings)"
        # row 2: FY (forward-filled), row 9: months, data from row 10, member col A
        ws.cell(row=2, column=2, value="FY25")
        ws.cell(row=2, column=14, value="FY26")
        for i, m in enumerate(MONTHS):
            ws.cell(row=9, column=2 + i, value=m)
            ws.cell(row=9, column=14 + i, value=m)
        for r, member in enumerate(["     Prod_224", "Prod_228", "#REF!"], start=10):
            ws.cell(row=r, column=1, value=member)
            for c in range(2, 26):
                ws.cell(row=r, column=c, value=("#REF!" if member == "#REF!" else (0 if member == "Prod_228" else 3)))
        path = self.dir / "bf.xlsx"
        wb.save(path)
        frame = cov.read_column_grid(path, "Total Units (bookings)", fy_row=2, month_row=9, data_row=10, member_col=1, data_col_start=2, bu_default="D100")
        self.assertEqual(sorted(frame["member_norm"].unique()), ["#REF!", "PROD_224", "PROD_228"])
        self.assertEqual(sorted(int(x) for x in frame["fy"].unique()), [2025, 2026])
        self.assertTrue(frame[frame["member_norm"] == "#REF!"]["value"].isna().all())
        roster = cov.roster_constant(["224", "228", "229"], bu="D100")
        frame = cov.resolve_members(frame, cov.token_resolver(roster))
        target = cov.CoverageTarget(key="bf", layout="column_grid", workbook=path, bu_default="D100",
                                    checks=(cov.CheckSpec("member_present", "fail"), cov.CheckSpec("fy_complete", "fail", {"fys": "required"}), cov.CheckSpec("value_presence", "fail", {"scope": "last_complete_month"})),
                                    fy_rule=cov.FyRule(kind="last_n_fy", n=2))
        ctx = cov.build_context(AS_OF, target.fy_rule)
        results = cov.run_workbook_checks(frame, roster, target, ctx)
        by = {r.check: r for r in results}
        self.assertEqual([f.group_key for f in by["member_present"].findings], ["229"])  # 228 all-zero still counts as present
        self.assertEqual(by["fy_complete"].status, "pass")
        self.assertEqual(by["value_presence"].status, "pass")

    def test_members_across_columns_daily(self) -> None:
        wb = Workbook()
        ws = wb.active
        ws.title = "Daily Bookings 1"
        for c, m in enumerate(["Prod_224", "Prod_225"], start=3):
            ws.cell(row=2, column=c, value=m)
        r = 9
        for fy, pm, days in [("FY26", 7, 2), ("FY26", 8, 3)]:
            for d in range(1, days + 1):
                ws.cell(row=r, column=1, value=fy)
                ws.cell(row=r, column=2, value=f"P{pm:02d}-DY{d:02d}")
                ws.cell(row=r, column=3, value=1)
                ws.cell(row=r, column=4, value="#REF!")
                r += 1
        path = self.dir / "daily.xlsx"
        wb.save(path)
        frame = cov.read_column_grid(path, "Daily Bookings 1", data_row=9, member_axis="columns", member_row=2, data_col_start=3, fy_col=1, day_col=2, bu_default="D100")
        self.assertEqual(sorted(frame["member_norm"].unique()), ["PROD_224", "PROD_225"])
        self.assertEqual(sorted(int(x) for x in frame["month"].unique()), [7, 8])
        aug_224 = frame[(frame["member_norm"] == "PROD_224") & (frame["month"] == 8)]
        self.assertEqual(len(aug_224), 3)
        self.assertTrue(frame[frame["member_norm"] == "PROD_225"]["value"].isna().all())


# --------------------------------------------------------------------------- #
# shipments hierarchy adapter
# --------------------------------------------------------------------------- #


class TestShipmentsHierarchy(_Base):
    def test_scheduled_and_unscheduled_sheets(self) -> None:
        def pad(v, w=8):
            return v + [None] * (w - len(v))

        sched = [
            pad([None] * 5 + ["Period", "Order Status"]), pad([None] * 5 + ["Year", "Year"]), pad([None] * 5 + ["Order Type", "Order Type"]),
            pad([None] * 5 + ["Line Category Code", "Line Category Code"]), pad([None] * 5 + ["Actual", "Actual"]),
            pad([None] * 5 + ["SCH_SHP_DT_AUG_2026", "SCH_SHP_DT_2026"]),
            pad(["D100", "Americas", "Location", "     Prod_204", "Quantity_Ordered", 4, 4]),
            pad(["D100", "Americas", "Location", "     Prod_204", "SO_Extended_Amount", 400, 400]),
            pad(["D100", "ROW", "Location", "     Prod_204", "Quantity_Ordered", 9, 9]),
            pad(["D200", "Americas", "Loc1080", "Total Casework", "SO_Extended_Amount", 15, 15]),
        ]
        unsched = [
            pad([None] * 5 + ["Period", "Dates"]), pad([None] * 5 + ["Year", "Year"]), pad([None] * 5 + ["Order Type", "Order Type"]),
            pad([None] * 5 + ["Line Category Code", "Line Category Code"]), pad([None] * 5 + ["BOOKED - NOT SCHEDULED", "ENTERED"]),
            pad(["D100", "Americas", "Location", "     Prod_204", "Quantity_Ordered", 7, 2]),
        ]
        path = self.dir / "ship.xlsx"
        with pd.ExcelWriter(path, engine="openpyxl") as w:
            pd.DataFrame(sched).to_excel(w, sheet_name="Scheduled Shipments", header=False, index=False)
            pd.DataFrame(unsched).to_excel(w, sheet_name="Unscheduled Shipments", header=False, index=False)
        target = cov.CoverageTarget(
            key="ship", layout="shipments_hierarchy", workbook=path,
            sheets=(cov.SheetSpec("Scheduled Shipments", {"header_row": 5, "data_row": 6, "kind": "scheduled", "geography": "Americas"}, "quantity"),
                    cov.SheetSpec("Unscheduled Shipments", {"header_row": 4, "data_row": 5, "kind": "unscheduled", "geography": "Americas"}, "quantity")),
            checks=(cov.CheckSpec("member_present", "warn"), cov.CheckSpec("value_presence", "fail", {"scope": "any"}), cov.CheckSpec("duplicate_member_rows", "warn")),
            fy_rule=cov.FyRule(kind="current_fy_only"),
        )
        frame, infos = cov.read_target_frame(target)
        frame = cov.resolve_members(frame, self.resolver)
        # ROW row filtered out; casework split resolved from the location column
        self.assertEqual(sorted(frame["member_norm"].unique()), ["PROD_204", "SYNTHESIS CASEWORK"])
        sched_frame = frame[frame["sheet"] == "Scheduled Shipments"]
        self.assertEqual(sorted(sched_frame["measure"].unique()), ["dollars", "quantity"])
        self.assertEqual(int(sched_frame["month"].dropna().iloc[0]), 8)
        unsched_frame = frame[frame["sheet"] == "Unscheduled Shipments"]
        self.assertTrue(unsched_frame["month"].isna().all())
        self.assertEqual(sorted(unsched_frame["bucket"].unique()), ["BOOKED_NOT_SCHEDULED", "ENTERED"])
        results = cov.run_workbook_checks(frame, self.roster, target, cov.build_context(AS_OF, target.fy_rule))
        by = {r.check: r for r in results}
        self.assertEqual([f.group_key for f in by["member_present"].findings], ["Comfort Stools"])
        self.assertEqual(by["member_present"].status, "warn")
        self.assertEqual(by["value_presence"].status, "pass")
        self.assertEqual(by["duplicate_member_rows"].status, "pass")  # qty vs dollars rows are not duplicates


# --------------------------------------------------------------------------- #
# allowlist / policy / report / sql roster
# --------------------------------------------------------------------------- #


class TestAllowlistPolicyReport(_Base):
    def _results(self):
        path = self.dir / "a.xlsx"
        _write_row_grid(path, {"Essbase_raw_data_qty": _rows_for("Prod_204", "D100", blank_last_month=True)})
        target = _target(path, [("Essbase_raw_data_qty", {"skiprows": 5}, "quantity")],
                         [("member_present", "fail", {}), ("value_presence", "fail", {"scope": "last_complete_month"})])
        results, _, _ = self.screen(target)
        return results

    def _write_allow(self, rows):
        p = self.dir / "allow.csv"
        with p.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["check", "target", "group_key", "bu", "member", "reason", "expires"])
            w.writerows(rows)
        return p

    def test_allowlist_suppresses_with_wildcards_and_expiry(self) -> None:
        results = self._results()
        mp = self.by_name(results, "member_present")
        self.assertEqual(sorted(f.group_key for f in mp.findings), ["Comfort Stools", "Synthesis Casework"])
        rules = cov.load_allowlist(self._write_allow([
            ["member_present", "*", "Comfort Stools", "D100", "*", "grid rows pending", "2099-01-01"],
            ["member_present", "t", "Synthesis*", "*", "*", "expired rule", "2020-01-01"],
        ]))
        kept, suppressed = cov.apply_allowlist(mp.findings, rules, AS_OF)
        self.assertEqual([f.group_key for f in kept], ["Synthesis Casework"])
        self.assertEqual([f.group_key for f in suppressed], ["Comfort Stools"])
        self.assertIn("grid rows pending", suppressed[0].suppressed_by)
        expired = cov.expired_allowlist_result(rules, AS_OF)
        self.assertIsNotNone(expired)
        self.assertEqual(expired.status, "warn")
        self.assertEqual(len(expired.findings), 1)

    def test_policy_warn_downgrades_and_report_contract(self) -> None:
        results = self._results()
        report = cov.CoverageReport(run_id="R", as_of=AS_OF, policy="fail", last_complete_month=cov.last_complete_month(AS_OF), results=results, targets=[{"key": "t", "rows": 60}], roster_info={"source": "x", "active_pairs": 3})
        self.assertEqual(report.counts(), {"executed": 2, "passed": 0, "warned": 0, "failed": 2, "skipped": 0})
        self.assertEqual(report.total_line(), "==== TOTAL: 0/2 passed; 2 failed ====")
        self.assertEqual(report.exit_code, 1)
        gates = report.gate_lines()
        self.assertTrue(all(g.startswith("[GATE] essbase_coverage t.") for g in gates))
        self.assertEqual(len(gates), 2)
        m = report.metrics()
        self.assertEqual((m["missing_sku_pairs"], m["stale_targets"], m["coverage_failed_checks"], m["sku_pairs_total"]), (2, 1, 2, 3))
        payload = json.loads(report.to_json())
        self.assertEqual(payload["totals"]["failed"], 2)
        self.assertIn("Add member", report.remediation_markdown())
        cov.apply_policy(results, "warn")
        report.policy = "warn"
        self.assertEqual(report.counts()["failed"], 0)
        self.assertEqual(report.counts()["warned"], 2)
        self.assertEqual(report.exit_code, 0)
        self.assertTrue(all(r.downgraded for r in results))
        self.assertEqual(report.total_line(), "==== TOTAL: 0/2 passed; 0 failed ====")

    def test_sql_roster_coverage_with_fake_cursor_and_bu_alias(self) -> None:
        class _Cur:
            def __init__(self, rows):
                self.rows = rows
                self.executed = []

            def execute(self, sql, params=()):
                self.executed.append((sql, params))

            def fetchall(self):
                return self.rows

        class _Conn:
            def __init__(self, rows):
                self.cur = _Cur(rows)

            def cursor(self):
                return self.cur

        roster = cov.Roster(source="dim_product", entries=[
            cov.RosterEntry("204", "204", "D100", ("Prod_204",)),
            cov.RosterEntry("9A599001", "9A599001", "DIVISION", ("ITEM_9A599001",)),
            cov.RosterEntry("Comfort Stools", "COMFORT STOOLS", "D100", ("ST-COMFORT",)),
        ])
        conn = _Conn([("204", "D100"), ("9A599001", "D200")])
        target = cov.CoverageTarget(key="sql", layout="sql", phase="post_load", tables=(
            cov.SqlTableSpec("fact_budget_monthly", "SELECT DISTINCT product_code, bu_code FROM dbo.fact_budget_monthly WHERE snapshot_month = ?", "snapshot_month", {"DIVISION": "D200"}, "fail"),
        ))
        ctx = cov.build_context(AS_OF, cov.FyRule(kind="current_fy_only"), snapshot_month="2026-09-01")
        results = cov.run_sql_roster_coverage(conn, roster, target, ctx)
        self.assertEqual(len(results), 1)
        r = results[0]
        self.assertEqual(r.status, "fail")
        self.assertEqual([f.group_key for f in r.findings], ["Comfort Stools"])
        self.assertEqual(conn.cur.executed[0][1], ("2026-09-01",))
        self.assertEqual(r.summary["expected_pairs"], 3)

    def test_last_12_months_param(self) -> None:
        ctx = cov.build_context(AS_OF, cov.FyRule(kind="current_fy_only"))
        self.assertEqual(cov._sql_params(cov.SqlTableSpec("t", "sql", "last_12_months"), ctx), ("2025-09-01",))


class TestConfigLoading(unittest.TestCase):
    def test_repo_config_parses_and_matches_loader_sheet_specs(self) -> None:
        cfg = cov.load_coverage_config(cov.REPO_ROOT / "config" / "essbase_coverage.yaml")
        keys = {t.key: t for t in cfg.targets}
        self.assertEqual(set(keys), {"actuals", "bookings", "budget", "forecasts", "shipments", "sql_roster"})
        self.assertEqual(cfg.policy_default, "warn")
        from scripts.ingest.build_actuals_bookings_from_raw import ACTUALS_SHEETS, BOOKINGS_SHEETS
        from scripts.sql.load_budget_only_to_sql import SHEET_SPECS as BUDGET_SPECS
        from scripts.sql.load_forecasts_only_to_sql import SHEET_SPECS as FCST_SPECS

        def specs(t):
            return [(s.name, s.layout_args["skiprows"]) for s in t.sheets]

        self.assertEqual(specs(keys["budget"]), [(n, k) for n, k, _ in BUDGET_SPECS])
        self.assertEqual(specs(keys["forecasts"]), [(n, k) for n, k, _ in FCST_SPECS])
        self.assertEqual(specs(keys["actuals"]), list(ACTUALS_SHEETS))
        self.assertEqual(specs(keys["bookings"]), list(BOOKINGS_SHEETS))
        self.assertEqual(keys["sql_roster"].phase, "post_load")
        self.assertEqual(keys["shipments"].bu_alias, {"DIVISION": "D200"})
        for key in ("actuals", "bookings", "budget", "forecasts"):
            self.assertEqual(keys[key].grid_bu_alias, {"DIVISION": "D200"}, key)
        self.assertTrue(cfg.allowlist and cfg.allowlist.exists())


class TestCodexReviewFixes(_Base):
    """Regression tests for the Codex GPT-5.5 Phase A review findings."""

    def test_numpy_integer_cells_are_numeric(self) -> None:
        import numpy as np

        self.assertTrue(cov._is_number(np.int64(5)))
        self.assertTrue(cov._is_number(np.float64(0.0)))
        self.assertTrue(cov._is_number(0))
        self.assertFalse(cov._is_number(True))
        self.assertFalse(cov._is_number("5"))
        self.assertFalse(cov._is_number(float("nan")))
        self.assertFalse(cov._is_number(None))
        # integer-only value column -> pandas int64 -> must not become NaN
        path = self.dir / "ints.xlsx"
        _write_row_grid(path, {"Essbase_raw_data_qty": _rows_for("Prod_204", "D100", value=3)})
        frame = cov.read_row_grid(path, "Essbase_raw_data_qty", skiprows=5)
        self.assertEqual(int(frame["value"].notna().sum()), 60)

    def test_allowlist_rejects_bad_header_and_all_wildcard(self) -> None:
        p = self.dir / "bad_header.csv"
        p.write_text("check,target,groupkey,bu,member,reason,expires\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            cov.load_allowlist(p)
        p = self.dir / "wild.csv"
        p.write_text("check,target,group_key,bu,member,reason,expires\n*,*,*,*,*,oops,\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            cov.load_allowlist(p)
        with self.assertRaises(FileNotFoundError):
            cov.load_allowlist(self.dir / "missing.csv")
        self.assertEqual(cov.load_allowlist(None), [])

    def test_empty_roster_fails_closed(self) -> None:
        path = self.dir / "a.xlsx"
        _write_row_grid(path, {"Essbase_raw_data_qty": _rows_for("Prod_204", "D100")})
        target = _target(path, [("Essbase_raw_data_qty", {"skiprows": 5}, "quantity")], [("member_present", "fail", {})])
        frame, _ = cov.read_target_frame(target)
        frame = cov.resolve_members(frame, self.resolver)
        empty = cov.Roster(source="empty", entries=[])
        r = cov.run_workbook_checks(frame, empty, target, self.ctx)[0]
        self.assertEqual(r.status, "fail")
        self.assertIn("refusing", r.findings[0].detail)
        sql_target = cov.CoverageTarget(key="sql", layout="sql", phase="post_load", tables=(cov.SqlTableSpec("t", "SELECT 1", "none"),))
        res = cov.run_sql_roster_coverage(None, empty, sql_target, self.ctx)
        self.assertEqual([x.status for x in res], ["fail"])

    def test_min_member_rows_catches_vanished_duplicate_label_row(self) -> None:
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.title = "Flow-Project Tables"
        for c, m in enumerate(["Jan 26", "Feb 26"], start=2):
            ws.cell(row=1, column=c, value=m)
        for r, label in [(9, "224 Proj"), (12, "626_S_WS"), (42, "224 Flow"), (45, "626_S_WS")]:
            ws.cell(row=r, column=1, value=label)
            ws.cell(row=r, column=2, value=1)
            ws.cell(row=r, column=3, value=1)
        path = self.dir / "fp.xlsx"
        wb.save(path)
        roster = cov.roster_constant(["224 Proj", "626_S_WS", "224 Flow"], bu="D100")
        spec = cov.SheetSpec("Flow-Project Tables", {"month_row": 1, "data_row": 9, "only_rows": [9, 12, 42, 45], "member_col": 1, "data_col_start": 2, "period_kind": "mon_yy"}, "quantity")

        def run(min_rows):
            t = cov.CoverageTarget(key="fp", layout="column_grid", workbook=path, bu_default="D100", sheets=(spec,),
                                   checks=(cov.CheckSpec("member_present", "fail", {"min_member_rows": min_rows}),), fy_rule=cov.FyRule(kind="current_fy_only"))
            frame, _ = cov.read_target_frame(t)
            frame = cov.resolve_members(frame, cov.token_resolver(roster))
            return cov.run_workbook_checks(frame, roster, t, cov.build_context(AS_OF, t.fy_rule))[0]

        self.assertEqual(run(4).status, "pass")
        ws.cell(row=45, column=1).value = None  # the flow-block 626_S_WS row vanishes; label still present at row 12 (cell(..., value=None) is a no-op in openpyxl)
        wb.save(path)
        r = run(4)
        self.assertEqual(r.status, "fail")
        self.assertIn("member row", r.findings[0].detail)

    def test_missing_sku_pairs_metric_is_distinct(self) -> None:
        f = lambda t: cov.Finding(check="member_present", target=t, group_key="Comfort Stools", bu="D100")  # noqa: E731
        results = [
            cov.CheckResult(target="actuals", check="member_present", severity="fail", status="fail", findings=[f("actuals")]),
            cov.CheckResult(target="bookings", check="member_present", severity="fail", status="fail", findings=[f("bookings")]),
            cov.CheckResult(target="sql", check="sql_roster_coverage:fact_actuals_monthly", severity="fail", status="fail",
                            findings=[cov.Finding(check="sql_roster_coverage", target="sql", group_key="comfort stools", bu="d100")]),
        ]
        report = cov.CoverageReport(run_id="R", as_of=AS_OF, policy="fail", last_complete_month=cov.last_complete_month(AS_OF), results=results)
        m = report.metrics()
        self.assertEqual(m["missing_sku_pairs"], 1)
        self.assertEqual(m["missing_pair_findings"], 3)

    def test_per_table_snapshot_months(self) -> None:
        ctx = cov.build_context(AS_OF, cov.FyRule(kind="current_fy_only"), snapshot_month="2026-09-01", snapshot_months={"budget": "2026-08-01"})
        self.assertEqual(cov._sql_params(cov.SqlTableSpec("b", "sql", "budget_snapshot_month"), ctx), ("2026-08-01",))
        self.assertEqual(cov._sql_params(cov.SqlTableSpec("s", "sql", "shipments_snapshot_month"), ctx), ("2026-09-01",))  # falls back
        self.assertEqual(cov._sql_params(cov.SqlTableSpec("x", "sql", "snapshot_month"), ctx), ("2026-09-01",))
        with self.assertRaises(ValueError):
            cov._sql_params(cov.SqlTableSpec("s", "sql", "shipments_snapshot_month"), cov.build_context(AS_OF, cov.FyRule(kind="current_fy_only")))


# --------------------------------------------------------------------------- #
# hard fail on a near-total roster loss (2026-10-01 Bookings grid shift)
# --------------------------------------------------------------------------- #


class TestHardFailMissingShare(_Base):
    def _target(self, qty_rows, params):
        path = self.dir / "Bookings.xlsx"
        _write_row_grid(path, {"Essbase_raw_data_qty": qty_rows})
        return _target(path, [("Essbase_raw_data_qty", {"skiprows": 5}, "quantity")], [("member_present", "fail", params)])

    def test_most_of_roster_missing_survives_policy_warn(self) -> None:
        # roster = 3 pairs; only Prod_204 present -> 2/3 missing
        results, _, _ = self.screen(self._target(_rows_for("Prod_204", "D100"), {"hard_fail_missing_share": 0.5}))
        r = self.by_name(results, "member_present")
        self.assertTrue(r.policy_exempt)
        self.assertEqual(r.summary["missing_share"], round(2 / 3, 4))
        cov.apply_policy(results, "warn")
        self.assertEqual(r.status, "fail")
        self.assertFalse(r.downgraded)
        self.assertIn("policy=warn and the allowlist do not apply", r.message)
        report = cov.CoverageReport(run_id="R", as_of=AS_OF, policy="warn", last_complete_month=cov.last_complete_month(AS_OF), results=results)
        self.assertEqual(report.exit_code, 1)
        self.assertTrue(r.to_dict()["policy_exempt"])

    def test_small_gap_still_downgrades_under_warn(self) -> None:
        rows = _rows_for("Prod_204", "D100") + _rows_for("ST-COMFORT", "D100")
        results, _, _ = self.screen(self._target(rows, {"hard_fail_missing_share": 0.5}))
        r = self.by_name(results, "member_present")
        self.assertEqual(r.status, "fail")
        self.assertFalse(r.policy_exempt)
        cov.apply_policy(results, "warn")
        self.assertEqual(r.status, "warn")
        self.assertTrue(r.downgraded)

    def test_without_the_param_behaviour_is_unchanged(self) -> None:
        results, _, _ = self.screen(self._target(_rows_for("Prod_204", "D100"), {}))
        r = self.by_name(results, "member_present")
        self.assertFalse(r.policy_exempt)
        cov.apply_policy(results, "warn")
        self.assertEqual(r.status, "warn")

    def test_exact_threshold_is_a_hard_fail(self) -> None:
        rows = _rows_for("Prod_204", "D100") + _rows_for("ST-COMFORT", "D100")
        results, _, _ = self.screen(self._target(rows, {"hard_fail_missing_share": 1 / 3}))
        self.assertTrue(self.by_name(results, "member_present").policy_exempt)

    def test_invalid_threshold_raises(self) -> None:
        for bad in (0, 1.5, float("nan"), -0.1):
            with self.assertRaises(ValueError):
                self.screen(self._target(_rows_for("Prod_204", "D100"), {"hard_fail_missing_share": bad}))

    def test_undersized_roster_stays_fatal_when_threshold_is_set(self) -> None:
        results, _, _ = self.screen(self._target(_rows_for("Prod_204", "D100"), {"hard_fail_missing_share": 0.5, "min_roster_pairs": 99}))
        r = self.by_name(results, "member_present")
        self.assertTrue(r.policy_exempt)
        cov.apply_policy(results, "warn")
        self.assertEqual(r.status, "fail")

    def test_allowlist_cannot_turn_a_hard_fail_into_a_pass(self) -> None:
        results, _, _ = self.screen(self._target(_rows_for("Prod_204", "D100"), {"hard_fail_missing_share": 0.5}))
        r = self.by_name(results, "member_present")
        rules = [cov.AllowRule(check="member_present", target="*", group_key="*", bu="*", reason="test", expires=None)]
        cov.apply_allowlist_to_result(r, rules, AS_OF)
        self.assertFalse(r.findings)
        self.assertEqual(r.status, "fail")

    def test_allowlist_still_passes_an_ordinary_fail(self) -> None:
        rows = _rows_for("Prod_204", "D100") + _rows_for("ST-COMFORT", "D100")
        results, _, _ = self.screen(self._target(rows, {"hard_fail_missing_share": 0.5}))
        r = self.by_name(results, "member_present")
        rules = [cov.AllowRule(check="member_present", target="*", group_key="*", bu="*", reason="test", expires=None)]
        cov.apply_allowlist_to_result(r, rules, AS_OF)
        self.assertEqual(r.status, "pass")

    def test_repo_config_sets_the_share_on_actuals_and_bookings(self) -> None:
        cfg = cov.load_coverage_config(cov.REPO_ROOT / "config" / "essbase_coverage.yaml")
        for key in ("actuals", "bookings"):
            t = next(t for t in cfg.targets if t.key == key)
            mp = next(c for c in t.checks if c.name == "member_present")
            self.assertEqual(float(mp.params["hard_fail_missing_share"]), 0.5, key)

    def test_repo_config_sets_the_share_on_bookings(self) -> None:
        cfg = cov.load_coverage_config(cov.REPO_ROOT / "config" / "essbase_coverage.yaml")
        bookings = next(t for t in cfg.targets if t.key == "bookings")
        mp = next(c for c in bookings.checks if c.name == "member_present")
        self.assertEqual(float(mp.params["hard_fail_missing_share"]), 0.5)


if __name__ == "__main__":
    unittest.main()

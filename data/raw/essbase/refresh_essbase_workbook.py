import argparse
import gc
import os
import subprocess
import time
from pathlib import Path
from typing import Optional

import win32com.client as win32
import win32process
from pywinauto import Application, Desktop


def _pick_workbook(path_arg: Optional[str]) -> Path:
    if path_arg:
        p = Path(path_arg).expanduser().resolve()
        if not p.exists():
            raise FileNotFoundError(f"Workbook not found: {p}")
        return p

    here = Path(__file__).resolve().parent
    candidates = [p for p in here.glob("*.xlsx") if not p.name.startswith("~$")]
    if not candidates:
        raise FileNotFoundError("No .xlsx file found in script directory.")
    return candidates[0]


def _find_excel_window(hwnd: int, timeout_sec: int = 30):
    end = time.time() + timeout_sec
    last_error = None
    while time.time() < end:
        try:
            w = Desktop(backend="uia").window(handle=hwnd)
            if w.exists(timeout=1):
                return w.wrapper_object()
        except Exception as ex:  # noqa: BLE001
            last_error = ex
        time.sleep(0.5)
    if last_error:
        raise RuntimeError(f"Excel window not found: {last_error}")
    raise RuntimeError("Excel window not found.")


def _click_essbase_refresh(hwnd: int) -> None:
    def find_refresh_button(window):
        preferred_button = None
        preferred_split = None
        fallback_button = None
        fallback_split = None
        for ctrl in window.descendants():
            try:
                text = ctrl.window_text()
                ctype = ctrl.element_info.control_type
                if text == "Refresh" and ctype in ("Button", "SplitButton"):
                    if ctrl.is_visible() and ctrl.is_enabled():
                        if ctype == "Button" and preferred_button is None:
                            preferred_button = ctrl
                        elif ctype == "SplitButton" and preferred_split is None:
                            preferred_split = ctrl
                    else:
                        if ctype == "Button" and fallback_button is None:
                            fallback_button = ctrl
                        elif ctype == "SplitButton" and fallback_split is None:
                            fallback_split = ctrl
            except Exception:  # noqa: BLE001
                continue
        return preferred_button or preferred_split or fallback_button or fallback_split

    refresh_btn = None
    tab_deadline = time.time() + 45
    while time.time() < tab_deadline and refresh_btn is None:
        excel_window = _find_excel_window(hwnd, timeout_sec=5)
        tabs = []
        for name in ("Smart View", "Essbase"):
            for candidate in excel_window.descendants(control_type="TabItem"):
                try:
                    if candidate.window_text() == name and candidate.is_visible() and candidate.is_enabled():
                        tabs.append(candidate)
                except Exception:  # noqa: BLE001
                    continue

        for tab in tabs:
            try:
                try:
                    tab.select()
                except Exception:  # noqa: BLE001
                    tab.invoke()
                time.sleep(0.8)
                excel_window = _find_excel_window(hwnd, timeout_sec=5)
                # Skip set_focus(): UIA invoke() works on background windows,
                # and bringing Excel to foreground here is the main source of
                # focus theft / typed-character leakage into cells.
                refresh_btn = find_refresh_button(excel_window)
                if refresh_btn is not None:
                    break
            except Exception:  # noqa: BLE001
                continue

        if refresh_btn is None:
            time.sleep(0.5)

    if refresh_btn is None:
        raise RuntimeError("Could not find 'Refresh' button in ribbon.")

    try:
        refresh_btn.invoke()
    except Exception:  # noqa: BLE001
        refresh_btn.click()


def _try_handle_login_dialog(username: str, password: str) -> bool:
    # First pass: Win32 backend is typically more reliable for this Smart View dialog.
    try:
        app = Application(backend="win32").connect(title_re=".*Connect to Data Source.*")
        dlg = app.window(title_re=".*Connect to Data Source.*")
        if dlg.exists(timeout=0.2):
            dlg.set_focus()
            edits = [e for e in dlg.children() if e.friendly_class_name() == "Edit"]
            if len(edits) >= 2:
                # Username is usually prefilled; still set if blank.
                try:
                    if not edits[0].window_text().strip():
                        edits[0].set_edit_text(username)
                except Exception:  # noqa: BLE001
                    pass
                edits[1].set_edit_text(password)
            elif len(edits) == 1:
                edits[0].set_edit_text(password)

            clicked = False
            for btn in dlg.children():
                if btn.friendly_class_name() == "Button":
                    text = (btn.window_text() or "").strip().lower()
                    if text in ("connect", "ok", "sign in", "log on", "login"):
                        btn.click()
                        clicked = True
                        break
            if not clicked:
                dlg.type_keys("{ENTER}")
            return True
    except Exception:  # noqa: BLE001
        pass

    # Fallback pass: UIA backend for environments where Win32 matching fails.
    try:
        for w in Desktop(backend="uia").windows():
            title = (w.window_text() or "").lower()
            if title.endswith(" - excel"):
                continue

            try:
                dialog = w.wrapper_object()
                edits = dialog.descendants(control_type="Edit")
                if not edits:
                    continue

                labels = " ".join(
                    (x.window_text() or "").lower() for x in dialog.descendants(control_type="Text")
                )
                has_auth_labels = ("user name" in labels and "password" in labels) or ("authentication" in labels)

                connect_btn = None
                for btn in dialog.descendants(control_type="Button"):
                    text = (btn.window_text() or "").strip().lower()
                    if text in ("connect", "ok", "sign in", "log on", "login"):
                        connect_btn = btn
                        break

                if not has_auth_labels and connect_btn is None and "connect to data source" not in title:
                    continue

                dialog.set_focus()
                if len(edits) >= 2:
                    try:
                        if not (edits[0].window_text() or "").strip():
                            edits[0].set_edit_text(username)
                    except Exception:  # noqa: BLE001
                        pass
                    edits[1].set_edit_text(password)
                else:
                    edits[-1].set_edit_text(password)

                if connect_btn is not None:
                    try:
                        connect_btn.invoke()
                    except Exception:  # noqa: BLE001
                        connect_btn.click_input()
                else:
                    dialog.type_keys("{ENTER}")
                return True
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        return False
    return False


def _auth_dialog_present() -> bool:
    try:
        # Win32 check first for exact Smart View login window.
        app = Application(backend="win32").connect(title_re=".*Connect to Data Source.*")
        dlg = app.window(title_re=".*Connect to Data Source.*")
        if dlg.exists(timeout=0.1):
            return True
    except Exception:  # noqa: BLE001
        pass

    try:
        for w in Desktop(backend="uia").windows():
            title = (w.window_text() or "").lower()
            if "connect to data source" in title:
                return True
            if any(k in title for k in ("sign in", "logon", "login")) and not title.endswith(" - excel"):
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _refresh_one_sheet(excel, ws, excel_hwnd: int, args) -> None:
    """Click Smart View Refresh on ``ws`` and wait for Excel to settle.

    Success here means "Excel looks calm" (calc state stable / Ready), which a
    silently no-oped retrieve also satisfies -- pair with ``--verify`` or the
    Essbase coverage screen for a data-level guarantee.
    """
    print(f"Refreshing sheet: {ws.Name}")
    ws.Activate()
    clicked = False
    for _ in range(3):
        try:
            _click_essbase_refresh(excel_hwnd)
            clicked = True
            break
        except RuntimeError:
            time.sleep(1)
    if not clicked:
        raise RuntimeError(f"Failed to click Refresh on sheet: {ws.Name}")

    deadline = time.time() + args.refresh_timeout
    earliest_exit = time.time() + 5
    auth_deadline = time.time() + args.dialog_seconds
    handled_auth = False
    stable_calc_since = None
    while time.time() < deadline:
        if time.time() < auth_deadline:
            if _try_handle_login_dialog(args.username, args.password):
                handled_auth = True
        auth_open = _auth_dialog_present()
        # Swallow transient COM busy errors (RPC_E_SERVERCALL_RETRYLATER /
        # "the message filter indicated that the application is busy")
        # raised mid-Smart-View-callback. Treat as still-busy and keep polling.
        try:
            calc_done = excel.CalculationState == 0
        except Exception:  # noqa: BLE001
            calc_done = False
        try:
            ready = bool(excel.Ready)
        except Exception:  # noqa: BLE001
            ready = False
        now = time.time()
        if (not auth_open) and calc_done:
            if stable_calc_since is None:
                stable_calc_since = now
        else:
            stable_calc_since = None
        if (not auth_open) and calc_done and ready and time.time() >= earliest_exit:
            # If auth prompt was handled, give Smart View extra time to resume and finish.
            if handled_auth:
                time.sleep(2)
            break
        if (
            stable_calc_since is not None
            and now >= earliest_exit
            and (now - stable_calc_since) >= args.ready_grace_seconds
        ):
            # Some Smart View sessions never return Excel.Ready=True despite completed refresh.
            print(
                f"Refresh completed with Excel.Ready=False on sheet {ws.Name}; "
                f"accepted after {args.ready_grace_seconds}s stable calc/auth state."
            )
            if handled_auth:
                time.sleep(2)
            break
        time.sleep(1)
    else:
        raise TimeoutError(f"Refresh timed out on sheet: {ws.Name}")

    # Let Smart View UI settle before next sheet.
    time.sleep(1.0)
    print(f"Finished sheet: {ws.Name}")


def _numeric_count(excel, ws) -> int:
    """NONZERO numeric cells in the sheet's used range (COUNT minus COUNTIF(=0)).
    Smart View renders #Missing as 0, so an entirely-missing retrieve is all
    zeros -- counting zeros would pass it. Text / error values (#REF!) never
    count. Header cells that happen to be numeric are a documented residual;
    the coverage screen's value_presence is the data-region check. Tolerates
    transient COM-busy."""
    last_error = None
    for _ in range(3):
        try:
            rng = ws.UsedRange
            total = int(excel.WorksheetFunction.Count(rng))
            zeros = int(excel.WorksheetFunction.CountIf(rng, 0))
            return max(total - zeros, 0)
        except Exception as ex:  # noqa: BLE001
            last_error = ex
            time.sleep(1.0)
    print(f"Warning: numeric count failed on sheet {ws.Name}: {last_error}")
    return 0


def _wait_numeric_count(count_fn, min_numeric: int, settle_seconds: float, poll_seconds: float,
                        sleep_fn=time.sleep, clock=time.time) -> tuple[bool, int]:
    """Poll ``count_fn`` until it reaches ``min_numeric`` or ``settle_seconds`` elapse.

    COUNT is monotone non-decreasing while a retrieve is still writing cells, so
    passing early is safe; only the failure path waits the full window.
    Pure (injectable sleep/clock) so it is unit-testable without Excel.
    """
    deadline = clock() + settle_seconds
    last = int(count_fn())
    while last < min_numeric and clock() < deadline:
        sleep_fn(poll_seconds)
        last = int(count_fn())
    return last >= min_numeric, last


def _verify_sheet(excel, ws, excel_hwnd: int, args) -> None:
    """Data-level guard behind ``--verify``: settle -> one re-refresh -> raise.

    Residual risk (documented): a no-op refresh that leaves the previous values
    in place still passes COUNT>0. The Essbase coverage screen
    (``scripts/preflight/check_essbase_coverage.py``) is the stale-data detector;
    this guard catches the "grid came back empty / cleared" case.
    """
    count_fn = lambda: _numeric_count(excel, ws)  # noqa: E731
    ok, n = _wait_numeric_count(count_fn, args.verify_min_numeric, args.verify_settle_seconds, args.verify_poll_seconds)
    if ok:
        print(f"Verified sheet {ws.Name}: {n} numeric cells (min {args.verify_min_numeric}).")
        return
    for attempt in range(1, int(args.verify_retries) + 1):
        print(
            f"WARNING: sheet {ws.Name} has {n} numeric cells (< {args.verify_min_numeric}) after "
            f"{args.verify_settle_seconds}s; Smart View refresh may have silently no-oped. "
            f"Re-refreshing (attempt {attempt}/{args.verify_retries})."
        )
        _refresh_one_sheet(excel, ws, excel_hwnd, args)
        ok, n = _wait_numeric_count(count_fn, args.verify_min_numeric, args.verify_settle_seconds, args.verify_poll_seconds)
        if ok:
            print(f"Verified sheet {ws.Name} after re-refresh: {n} numeric cells.")
            return
    raise RuntimeError(
        f"Stale refresh on sheet {ws.Name}: {n} numeric cells < {args.verify_min_numeric}; "
        "Smart View refresh silently no-oped. Workbook NOT saved."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh Essbase/Smart View workbook without manual interaction.")
    parser.add_argument("--workbook", help="Path to workbook. Defaults to first .xlsx in script folder.")
    parser.add_argument("--username", default="cguyer", help="Essbase username.")
    parser.add_argument("--password", default=os.getenv("ESSBASE_PASSWORD"), help="Essbase password.")
    parser.add_argument(
        "--workbook-password",
        default=None,
        help="Password for opening a password-protected workbook (also passed as the "
        "write-reservation password). Optional; harmless if the workbook is unprotected.",
    )
    parser.add_argument("--dialog-seconds", type=int, default=120, help="Seconds to listen for login dialog.")
    parser.add_argument("--refresh-timeout", type=int, default=300, help="Max seconds per sheet refresh.")
    parser.add_argument(
        "--ready-grace-seconds",
        type=int,
        default=15,
        help="Treat refresh as done when calc/auth are stable this many seconds even if Excel.Ready stays false.",
    )
    parser.add_argument(
        "--sheet-prefix",
        default="Essbase_raw_data",
        help="Refresh sheets whose names start with this prefix.",
    )
    parser.add_argument(
        "--exclude-sheets",
        default="",
        help="Comma-separated sheet names to NEVER Smart View-refresh (e.g. "
        "formula-only sheets that carry stale ad-hoc grid metadata — refreshing "
        "those re-renders the stored grid and destroys typed rows/formulas).",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="After each sheet refresh, require at least --verify-min-numeric NONZERO numeric "
        "cells in the used range (#Missing renders as 0 so zeros do not count; text/#REF! do not). On failure: wait, "
        "re-refresh once, then raise WITHOUT saving the workbook. Catches a Smart View "
        "refresh that silently no-oped on an empty/cleared grid.",
    )
    parser.add_argument("--verify-min-numeric", type=int, default=1, help="Minimum NONZERO numeric cells per verified sheet.")
    parser.add_argument("--verify-settle-seconds", type=int, default=30, help="How long to keep polling the count before calling the refresh a no-op.")
    parser.add_argument("--verify-poll-seconds", type=int, default=5, help="Poll interval while waiting for the count.")
    parser.add_argument("--verify-retries", type=int, default=1, help="Re-refresh attempts after a failed verification.")
    args = parser.parse_args()

    if not args.password:
        raise ValueError("Password is required. Pass --password or set ESSBASE_PASSWORD.")

    workbook_path = _pick_workbook(args.workbook)

    excel = None
    wb = None
    excel_pid = None
    saved = False

    try:
        # Use an isolated Excel instance so refresh automation doesn't attach to
        # or depend on any already-open user Excel session.
        excel = win32.DispatchEx("Excel.Application")
        excel.Visible = True
        excel.DisplayAlerts = False
        excel.AskToUpdateLinks = False
        # Interactive=False makes Excel reject most user keyboard/mouse input,
        # and starting minimized prevents the window from slamming over your
        # foreground app. pywinauto's UIA invoke()/select() bypass the
        # Interactive filter, so Smart View ribbon clicks still work.
        excel.Interactive = False
        excel.WindowState = -4140  # minimized

        if args.workbook_password:
            # Password unlocks open-protection; WriteResPassword unlocks a
            # "password to modify" reservation. Both are ignored by Excel when
            # the workbook has no protection, so passing them is always safe.
            # POSITIONAL args on purpose: with pywin32 late-bound dispatch the
            # named Password/WriteResPassword kwargs get mangled and Excel
            # prompts (hanging the refresh) — positional passes reliably under
            # both bindings. Open(FileName, UpdateLinks, ReadOnly, Format,
            # Password, WriteResPassword).
            wb = excel.Workbooks.Open(
                str(workbook_path),
                0,
                False,
                None,
                args.workbook_password,
                args.workbook_password,
            )
        else:
            wb = excel.Workbooks.Open(str(workbook_path), 0, False)
        time.sleep(3)

        target_sheets = [s for s in wb.Worksheets if s.Name.startswith(args.sheet_prefix)]
        if not target_sheets:
            # Some Essbase workbooks, such as the shipments workbook, do not use the
            # canonical Essbase_raw_data* naming. In that case refresh every worksheet
            # instead of silently falling back to only the first tab.
            target_sheets = list(wb.Worksheets)
        excluded = {
            name.strip().lower()
            for name in args.exclude_sheets.split(",")
            if name.strip()
        }
        if excluded:
            skipped = [s.Name for s in target_sheets if s.Name.strip().lower() in excluded]
            target_sheets = [s for s in target_sheets if s.Name.strip().lower() not in excluded]
            for name in skipped:
                print(f"Skipping excluded sheet: {name}")

        excel_hwnd = int(excel.Hwnd)
        try:
            _, excel_pid = win32process.GetWindowThreadProcessId(excel_hwnd)
        except Exception:  # noqa: BLE001
            excel_pid = None
        # Skip the initial set_focus() — keeping Excel in the background
        # avoids foreground-window theft during the per-sheet refresh loop.

        for ws in target_sheets:
            _refresh_one_sheet(excel, ws, excel_hwnd, args)
            if args.verify:
                _verify_sheet(excel, ws, excel_hwnd, args)

        wb.Save()
        saved = True
        print(f"Refresh completed and saved: {workbook_path}")
        return 0
    finally:
        if wb is not None:
            try:
                # Legacy behaviour (no --verify): always persist whatever Smart View
                # left in the grid. With --verify a failed verification must NOT
                # be written back, so the workbook (and its mtime) stays untouched
                # and callers' timestamp guards remain meaningful.
                wb.Close(SaveChanges=(not args.verify) and not saved)
            except Exception as ex:  # noqa: BLE001
                print(f"Warning: workbook close raised error: {ex}")
        if excel is not None:
            try:
                excel.Quit()
            except Exception as ex:  # noqa: BLE001
                print(f"Warning: Excel quit raised error: {ex}")
        if excel_pid:
            # DispatchEx should isolate this PID; force-close only if it lingers.
            for _ in range(10):
                probe = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {excel_pid}"],
                    capture_output=True,
                    text=True,
                )
                if str(excel_pid) not in probe.stdout:
                    break
                time.sleep(0.5)
            else:
                print(f"Warning: Excel PID {excel_pid} still running after Quit(); forcing termination.")
                subprocess.run(
                    ["taskkill", "/PID", str(excel_pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                )
        wb = None
        excel = None
        gc.collect()


if __name__ == "__main__":
    raise SystemExit(main())

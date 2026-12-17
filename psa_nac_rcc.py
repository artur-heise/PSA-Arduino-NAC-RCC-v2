"""PSA-Arduino-NAC/RCC - telecoding and calibration tool for PSA NAC / RCC units.

Python/tkinter port of the C# WinForms application "PSA-Arduino-NAC-RCC".
Talks to an Arduino + MCP2515 diagnostic bridge (arduino-psa-diag sketch).

Python port: Artur Heise
Based on: arduino-psa-diag by Vlud (ludwig-v), PSA-Arduino-NAC-RCC by
Bagou91 / dragouf.  Seed/key algorithm: Wouter Bokslag & Jason F., Ludwig V.
All protocol logic lives in psa_nac_lib.py.
"""
from __future__ import annotations

import locale
import os
import queue
import sys
import tkinter as tk
import traceback
import webbrowser
from tkinter import filedialog, messagebox, ttk

import psa_nac_lib as L

APP_TITLE = "PSA-Arduino-NAC/RCC"
AUTHOR = "Artur Heise"
TUTORIAL_URL = ("https://www.forum-peugeot.com/Forum/threads/tuto-t%C3%A9l%C3%A9codage-"
                "et-calibration-dun-nac-ou-rcc-sans-diagbox-via-arduino.121767/")
NAC_FILETYPES = [("PSA-Arduino-NAC sav (*.nac)", "*.nac"), ("All files", "*.*")]
CAL_FILETYPES = [("Calibration File (.cal)", "*.cal"), ("All files", "*.*")]

if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
JSON_PATH = os.path.join(APP_DIR, "nac.json")
DEFAULT_NAC = os.path.join(APP_DIR, "default.nac")
LOG_PATH = os.path.join(APP_DIR, "psa-arduino-nac.log")


def default_language() -> str:
    code = (locale.getlocale()[0] or "").lower()
    return "fr" if code.startswith("fr") else "en"


def known_zones(db: L.ZoneDb, values: dict) -> dict:
    return {k: v for k, v in values.items() if v and k in db.zones}


# ---------------------------------------------------------------------------
# Parameter editor window
# ---------------------------------------------------------------------------

class ParamsDialog(tk.Toplevel):
    """Modal editor for zone parameters (port of ParamsForm).

    Instead of one tab per zone (51 tabs do not fit a ttk.Notebook) zones are
    listed on the left and the selected zone's parameters are shown on the right.
    `result` is an EditResult, or None when cancelled.
    """

    def __init__(self, parent, db: L.ZoneDb, values: dict, offline: bool):
        super().__init__(parent)
        self.title("Parameters")
        self.geometry("1100x720")
        self.minsize(900, 500)
        self.transient(parent)
        self.result = None
        self.editor = L.ParamEditor(db, values, default_language(), offline)
        self.vars: dict = {}
        self.pages: dict = {}
        self.current = None

        self.vin_var = tk.StringVar(value=self.editor.vin_text)
        self.sn_var = tk.StringVar(value=self.editor.sn_text)
        self.bt_var = tk.StringVar(value=self.editor.bt_text)
        self.lang_var = tk.StringVar(value="Français" if self.editor.lang == "fr" else "English")

        self._build_header()
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=8, pady=4)
        self.zone_list = tk.Listbox(body, width=34, exportselection=False)
        self.zone_list.pack(side="left", fill="y")
        self.zone_list.bind("<<ListboxSelect>>", self._on_zone_selected)
        self.host = ttk.Frame(body)
        self.host.pack(side="left", fill="both", expand=True, padx=(8, 0))

        buttons = ttk.Frame(self)
        buttons.pack(fill="x", padx=8, pady=8)
        ttk.Button(buttons, text="Save", command=self._on_save).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right", padx=8)

        self._populate(keep=None)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.grab_set()
        for message in self.editor.messages:
            messagebox.showwarning("Parameters", message, parent=self)

    # -- construction ------------------------------------------------------

    def _build_header(self) -> None:
        head = ttk.Frame(self)
        head.pack(fill="x", padx=8, pady=8)
        ttk.Label(head, text="VIN:").grid(row=0, column=0, sticky="w")
        ttk.Entry(head, textvariable=self.vin_var, width=24).grid(row=0, column=1, padx=6)
        ttk.Label(head, text="NAC serial number:").grid(row=1, column=0, sticky="w")
        ttk.Entry(head, textvariable=self.sn_var, width=24, state="readonly").grid(
            row=1, column=1, padx=6, pady=2)
        ttk.Label(head, text="UI Language").grid(row=2, column=0, sticky="w")
        combo = ttk.Combobox(head, textvariable=self.lang_var, state="readonly",
                             values=["Français", "English"], width=21)
        combo.grid(row=2, column=1, padx=6)
        combo.bind("<<ComboboxSelected>>", self._on_language)
        if self.editor.has_bt:
            ttk.Label(head, text="Bluetooth Name:").grid(row=0, column=2, padx=(24, 0), sticky="w")
            ttk.Entry(head, textvariable=self.bt_var, width=32).grid(row=0, column=3, padx=6)

    def _populate(self, keep) -> None:
        """(Re)create variables and the zone list; keep = {uid: value} to retain edits."""
        for page in self.pages.values():
            page.destroy()
        self.pages.clear()
        self.vars.clear()
        for uid, value in self.editor.initial_inputs().items():
            param = self.editor.params[uid]
            if param.kind == "combo":
                var = tk.IntVar(value=value)
            elif param.kind == "check":
                var = tk.BooleanVar(value=value)
            else:
                var = tk.StringVar(value=value)
            if keep and uid in keep:
                var.set(keep[uid])
            self.vars[uid] = var
        self.zone_list.delete(0, "end")
        for zone in self.editor.zones:
            self.zone_list.insert("end", f"{zone.code}  {zone.name}")
        if self.editor.zones:
            index = 0
            if self.current is not None:
                codes = [z.code for z in self.editor.zones]
                index = codes.index(self.current) if self.current in codes else 0
            self.zone_list.selection_set(index)
            self._show_zone(self.editor.zones[index])

    def _on_language(self, _event=None) -> None:
        keep = {uid: var.get() for uid, var in self.vars.items()}
        self.editor.build("fr" if self.lang_var.get() == "Français" else "en")
        self._populate(keep)

    # -- zone pages --------------------------------------------------------

    def _on_zone_selected(self, _event=None) -> None:
        selection = self.zone_list.curselection()
        if selection:
            self._show_zone(self.editor.zones[selection[0]])

    def _show_zone(self, zone: L.ZoneView) -> None:
        if self.current in self.pages:
            self.pages[self.current].pack_forget()
        self.current = zone.code
        if zone.code not in self.pages:
            self.pages[zone.code] = self._make_page(zone)
        self.pages[zone.code].pack(fill="both", expand=True)

    def _make_page(self, zone: L.ZoneView) -> ttk.Frame:
        outer = ttk.Frame(self.host)
        canvas = tk.Canvas(outer, highlightthickness=0)
        scroll = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        def wheel(event):
            canvas.yview_scroll(int(-event.delta / 120), "units")
        canvas.bind("<Enter>", lambda _e: canvas.bind_all("<MouseWheel>", wheel))
        canvas.bind("<Leave>", lambda _e: canvas.unbind_all("<MouseWheel>"))

        title = f"{zone.code}: {zone.name}"
        ttk.Label(inner, text=title, font=("TkDefaultFont", 10, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(4, 2))
        if zone.description:
            ttk.Label(inner, text=f"({zone.description})").grid(
                row=1, column=0, columnspan=3, sticky="w")
        row = 2
        for param in zone.params:
            ttk.Label(inner, text=param.label, wraplength=380, justify="left").grid(
                row=row, column=0, sticky="w", padx=(0, 12), pady=3)
            self._make_control(inner, param).grid(row=row, column=1, sticky="w", pady=3)
            ttk.Label(inner, text=param.hex_value, font=("Courier", 9)).grid(
                row=row, column=2, sticky="w", padx=12)
            row += 1
        return outer

    def _make_control(self, parent, param: L.Param):
        var = self.vars.get(param.uid)
        if param.kind == "combo":
            box = ttk.Combobox(parent, state="readonly", width=46, values=param.options)
            box.current(var.get())
            box.bind("<<ComboboxSelected>>", lambda _e, v=var, b=box: v.set(b.current()))
            return box
        if param.kind == "check":
            check = ttk.Checkbutton(parent, variable=var,
                                    text="Enabled" if var.get() else "Disabled")
            var.trace_add("write", lambda *_a, c=check, v=var:
                          c.configure(text="Enabled" if v.get() else "Disabled"))
            return check
        if param.kind in ("number", "bits"):
            frame = ttk.Frame(parent)
            ttk.Entry(frame, textvariable=var, width=8).pack(side="left")
            if param.unit:
                ttk.Label(frame, text=" " + param.unit).pack(side="left")
            return frame
        return ttk.Label(parent, text="Unsupported by your unit")

    # -- save --------------------------------------------------------------

    def _on_save(self) -> None:
        inputs = {uid: var.get() for uid, var in self.vars.items()}
        try:
            result = self.editor.collect(self.vin_var.get(), self.bt_var.get(), inputs)
        except L.EditError as exc:
            messagebox.showerror("Error", str(exc), parent=self)
            return
        for warning in result.warnings:        # offline editing only warns
            messagebox.showerror("Error", warning, parent=self)
        if not result.changed:
            messagebox.showinfo("", "No parameters modified", parent=self)
            return
        text = "Modified parameters:\n" + "\n".join(result.summary) + "\n\nConfirm your change(s) ?"
        if messagebox.askyesno("", text, parent=self):
            self.result = result
            self.destroy()


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class MainWindow(tk.Tk):
    BUTTONS = ("nac", "read", "calibration", "params", "send", "backup", "restore", "cancel")

    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.resizable(False, False)
        self.link = None
        self._file_log_ok = True

        try:
            self.db = L.ZoneDb.load(JSON_PATH)
        except (OSError, ValueError, KeyError) as exc:
            messagebox.showerror("Error", f"Cannot read nac.json:\n{exc}")
            self.destroy()
            raise SystemExit(1)

        self._build()
        self.engine = L.NacEngine(self.db, self._send_line, self._log,
                                  lambda ms, fn: self.after(ms, fn), self._refresh)
        self._log("Opening Application...\n")
        self.refresh_ports()
        if os.path.exists(DEFAULT_NAC):
            try:
                self.engine.load_defaults(known_zones(self.db, L.read_nac_file(DEFAULT_NAC)))
            except OSError:
                pass
        self._refresh()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(20, self._poll)

    # -- UI construction ---------------------------------------------------

    def _build(self) -> None:
        menu = tk.Menu(self)
        help_menu = tk.Menu(menu, tearoff=False)
        help_menu.add_command(label="Tutorial (forum-peugeot.com)",
                              command=lambda: webbrowser.open(TUTORIAL_URL))
        help_menu.add_command(label="About", command=self.on_about)
        menu.add_cascade(label="Help", menu=help_menu)
        self.config(menu=menu)

        top = ttk.Frame(self, padding=10)
        top.pack(fill="both")
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(top, textvariable=self.port_var, width=10)
        self.port_box.grid(row=0, column=0, sticky="w")
        ttk.Button(top, text="\u27f3", width=3, command=self.refresh_ports).grid(
            row=0, column=1, sticky="w", padx=2)
        self.btn = {}
        self.btn["serial"] = ttk.Button(top, text="Arduino Connect", width=22,
                                        command=self.toggle_connect)
        self.btn["serial"].grid(row=0, column=2, padx=4, pady=3, sticky="w")

        def add(key, text, command, row, column, **grid):
            self.btn[key] = ttk.Button(top, text=text, width=22, command=command,
                                       state="disabled")
            self.btn[key].grid(row=row, column=column, padx=4, pady=3, sticky="w", **grid)

        add("nac", "NAC/RCC Access", self.on_access, 1, 2)
        add("calibration", "Calibration Upload", self.on_calibration, 2, 2)
        add("read", "Read Parameters", self.on_read, 3, 2)
        add("params", "Parameters", self.on_params, 0, 4)
        add("cancel", "Cancel", self.on_cancel, 1, 4)
        add("backup", "Backup Parameters", self.on_backup, 2, 4)
        add("restore", "Restore Parameters", self.on_restore, 3, 4)
        self.btn["offline"] = ttk.Button(top, text="Backup file Editor", width=22,
                                         command=self.on_offline_editor)
        self.btn["offline"].grid(row=4, column=4, padx=4, pady=3, sticky="w")

        self.cal_name_var = tk.StringVar()
        self.cal_id_var = tk.StringVar()
        ttk.Label(top, textvariable=self.cal_name_var, width=34).grid(row=2, column=3, sticky="w")
        ttk.Label(top, textvariable=self.cal_id_var, width=34).grid(row=3, column=3, sticky="w")

        self.status_var = tk.StringVar()
        self.counter_var = tk.StringVar()
        ttk.Label(top, textvariable=self.status_var).grid(
            row=5, column=0, columnspan=5, sticky="w", pady=(14, 2))
        self.progress = ttk.Progressbar(top, orient="horizontal", length=560,
                                        mode="determinate", maximum=100)
        self.progress.grid(row=6, column=0, columnspan=4, sticky="we")
        ttk.Label(top, textvariable=self.counter_var, width=10).grid(row=6, column=4, sticky="w")

        link = ttk.Label(top, text=f"Version: {L.APP_VERSION} (Python port by {AUTHOR})",
                         foreground="#1a5fb4", cursor="hand2")
        link.grid(row=7, column=0, columnspan=4, sticky="w", pady=(10, 4))
        link.bind("<Button-1>", lambda _e: webbrowser.open(TUTORIAL_URL))

        self.send_var = tk.StringVar()
        self.send_entry = ttk.Entry(top, textvariable=self.send_var, state="disabled")
        self.send_entry.grid(row=8, column=0, columnspan=4, sticky="we", pady=4)
        self.send_entry.bind("<Return>", lambda _e: self.on_send())
        add("send", "Send", self.on_send, 8, 4)

        frame = ttk.Frame(top)
        frame.grid(row=9, column=0, columnspan=5, sticky="we", pady=(4, 0))
        self.log_text = tk.Text(frame, height=11, width=90, state="disabled", wrap="word")
        bar = ttk.Scrollbar(frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=bar.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")

    # -- engine glue -------------------------------------------------------

    def _refresh(self) -> None:
        view = self.engine.view
        self.status_var.set(view.status)
        self.counter_var.set(view.counter)
        self.cal_id_var.set(view.calibration_id)
        self.cal_name_var.set(view.cal_filename)
        self.progress.configure(maximum=max(1, view.progress_max), value=view.progress_value)
        for key in self.BUTTONS:
            self.btn[key].configure(state="normal" if view.enabled[key] else "disabled")
        self.send_entry.configure(state="normal" if view.enabled["send"] else "disabled")

    def _log(self, text: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        if self._file_log_ok:
            try:
                with open(LOG_PATH, "a", encoding="utf-8") as handle:
                    handle.write(text)
            except OSError:                 # locked or read-only: keep going
                self._file_log_ok = False
                self.log_text.configure(state="normal")
                self.log_text.insert("end", "Log file is not accessible (probably locked "
                                            "by another process)\n")
                self.log_text.configure(state="disabled")

    def _send_line(self, text: str) -> None:
        if self.link is not None:
            try:
                self.link.write_line(text)
            except Exception as exc:        # serial errors surface in the reader too
                self._log(f"Send failed: {exc}\n")

    def _poll(self) -> None:
        if self.link is not None:
            for _ in range(200):
                try:
                    kind, payload = self.link.events.get_nowait()
                except queue.Empty:
                    break
                if kind == "line":
                    self.engine.on_line(payload)
                else:
                    self._log(f"Arduino Connection Failed: {payload}\n")
                    self._disconnect()
                    break
        self.after(20, self._poll)

    def report_callback_exception(self, exc, val, tb) -> None:
        self._log("Internal error:\n" + "".join(traceback.format_exception(exc, val, tb)))
        messagebox.showerror("Error", f"{exc.__name__}: {val}")

    # -- serial ------------------------------------------------------------

    def refresh_ports(self) -> None:
        ports = L.list_serial_ports()
        self.port_box.configure(values=ports)
        if ports and self.port_var.get() not in ports:
            self.port_var.set(ports[-1])        # like the original: last port

    def toggle_connect(self) -> None:
        if self.link is not None:
            self._disconnect()
            return
        port = self.port_var.get().strip()
        if not port:
            messagebox.showerror("Error", "Error: No COM port selected")
            return
        try:
            link = L.SerialLink(port)
            link.open()
        except ImportError:
            messagebox.showerror("Error", "pyserial is not installed (pip install pyserial)")
            return
        except Exception as exc:
            messagebox.showerror("Error", f"Error: COM port {exc}")
            return
        self.link = link
        self.btn["serial"].configure(text="Arduino Disconnect")
        self._log("COM Port opened successfully\n")
        self.engine.connected()

    def _disconnect(self) -> None:
        link, self.link = self.link, None
        if link is not None:
            link.close()
            self._log("COM port close\n")
        self.btn["serial"].configure(text="Arduino Connect")
        self.engine.disconnected()

    # -- button handlers ---------------------------------------------------

    def on_access(self) -> None:
        self.engine.nac_access()

    def on_read(self) -> None:
        self.engine.read_parameters()

    def on_cancel(self) -> None:
        self.engine.cancel()

    def on_send(self) -> None:
        text = self.send_var.get().strip()
        if text:
            self.engine.send(text)

    def on_params(self) -> None:
        dialog = ParamsDialog(self, self.db, self.engine.nac_values, offline=False)
        self.wait_window(dialog)
        if dialog.result is None:
            return
        self._log("\nModified values:\n")
        for key, new in dialog.result.changed.items():
            self._log(f"{key} : {self.engine.nac_values.get(key, '')} => {new}\n")
        self.engine.begin_write(dialog.result.changed)

    def on_backup(self) -> None:
        path = filedialog.asksaveasfilename(defaultextension=".nac", filetypes=NAC_FILETYPES)
        if path:
            L.write_nac_file(path, self.engine.nac_values)

    def on_restore(self) -> None:
        path = filedialog.askopenfilename(defaultextension=".nac", filetypes=NAC_FILETYPES)
        if not path:
            return
        values = L.read_nac_file(path)
        values.pop("F18C", None)                # never restore the serial number
        usable = known_zones(self.db, values)
        skipped = [k for k in values if k not in usable]
        if skipped:
            self._log("Restore: skipping unknown/empty zones " + ", ".join(skipped) + "\n")
        if not usable:
            messagebox.showinfo("", "No restorable zones found in this file.")
            return
        if not messagebox.askyesno("", f"Write {len(usable)} zones from {os.path.basename(path)} "
                                       "to the unit ?"):
            return
        self.engine.begin_write(usable)

    def on_offline_editor(self) -> None:
        path = filedialog.askopenfilename(defaultextension=".nac", filetypes=NAC_FILETYPES)
        if not path:
            return
        values = known_zones(self.db, L.read_nac_file(path))
        dialog = ParamsDialog(self, self.db, values, offline=True)
        self.wait_window(dialog)
        if dialog.result is None:
            return
        values.update(dialog.result.changed)
        target = filedialog.asksaveasfilename(defaultextension=".nac", filetypes=NAC_FILETYPES)
        if target:
            L.write_nac_file(target, values)

    def on_calibration(self) -> None:
        path = filedialog.askopenfilename(defaultextension=".cal", filetypes=CAL_FILETYPES)
        if not path:
            return
        try:
            calibration = L.load_calibration(path, self.engine.ecu_key)
        except (L.CalibrationError, OSError) as exc:
            messagebox.showerror("Error", str(exc))
            return
        if messagebox.askyesno(
                "", f"Are you sure you want to flash the unit with {calibration.name} ?\n\n"
                    "Do not disconnect the Arduino or switch the ignition off until the "
                    "unit has rebooted."):
            self.engine.start_calibration(calibration)

    def on_about(self) -> None:
        messagebox.showinfo(
            "About",
            f"{APP_TITLE}  {L.APP_VERSION}\n\n"
            f"Python port by {AUTHOR}\n\n"
            "Based on PSA-Arduino-NAC-RCC (Bagou91 / dragouf) and arduino-psa-diag "
            "(Vlud / ludwig-v).\nSeed/key algorithm: Wouter Bokslag & Jason F., "
            "Ludwig V. (GPL-3.0).")

    def on_close(self) -> None:
        if self.link is not None:
            self.link.close()
            self.link = None
        self._log("Closing Application...\n")
        self.destroy()


def main() -> None:
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    MainWindow().mainloop()


if __name__ == "__main__":
    main()

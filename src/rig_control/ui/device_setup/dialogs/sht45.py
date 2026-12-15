import tkinter as tk
from tkinter import messagebox, ttk

from rig_control.ui.device_setup.dialogs.base import SetupDialog
from rig_control.ui.device_setup.types import AddSht45Request


class Sht45Dialogs(SetupDialog):
    def _open_add_sht45(self) -> None:
        dialog = tk.Toplevel(self._root)
        dialog.title("Add Sensirion SHT45")
        dialog.transient(self._root)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=14)
        frame.grid(sticky="nsew")
        frame.columnconfigure(1, weight=1)
        entries = {}
        for row, (label, default) in enumerate((("Device ID", "inlet_humidity"),
                 ("Hardware label", "Inlet humidity"), ("Purpose (optional)", ""),
                 ("Timeout (seconds)", "1.0"), ("Measurement interval (seconds)", "1.0"))):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=4)
            entry = ttk.Entry(frame, width=34)
            entry.insert(0, default)
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            entries[label] = entry
        ttk.Label(frame, text="SHT45 serial number").grid(row=5, column=0, sticky="w", pady=4)
        serial = ttk.Combobox(frame, width=31)
        serial.grid(row=5, column=1, sticky="ew", pady=4)

        def scan() -> None:
            try:
                found = self._view_model.scan_sht45()
                values = tuple(item[0] for item in found)
                serial.configure(values=values)
                if values:
                    serial.current(0)
                else:
                    messagebox.showinfo("SHT45 scan", "No SHT45 found on an available MCP2221 USB board.", parent=dialog)
            except Exception as error:
                messagebox.showerror("SHT45 scan failed", str(error), parent=dialog)

        ttk.Button(frame, text="Scan USB bridges", command=scan).grid(row=6, column=1, sticky="w", pady=5)
        ttk.Label(frame, text="Wire the SHT45 to a 3.3 V MCP2221 board first. Scanning reads each sensor's serial number.",
                  wraplength=440).grid(row=7, column=0, columnspan=2, pady=8)

        def save() -> None:
            try:
                request = AddSht45Request(entries["Device ID"].get(), entries["Hardware label"].get(),
                                          entries["Purpose (optional)"].get(), serial.get(),
                                          float(entries["Timeout (seconds)"].get()),
                                          float(entries["Measurement interval (seconds)"].get()))
            except ValueError as error:
                messagebox.showerror("Invalid value", str(error), parent=dialog)
                return
            result = self._view_model.add_sht45_and_check(request)
            self._record_result(result)
            self.refresh()
            if result.succeeded:
                messagebox.showinfo("SHT45 added", result.summary + "\n\n" + result.technical_details, parent=dialog)
                dialog.destroy()
            else:
                messagebox.showerror("SHT45 not added", result.summary + "\n\n" + result.technical_details, parent=dialog)

        buttons = ttk.Frame(frame)
        buttons.grid(row=8, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).grid(row=0, column=0, padx=6)
        ttk.Button(buttons, text="Check and save", command=save).grid(row=0, column=1)

import tkinter as tk
from tkinter import messagebox, ttk

from rig_control.ui.device_setup.dialogs.base import SetupDialog
from rig_control.ui.device_setup.types import AddManometerRequest


class ManometerDialogs(SetupDialog):
    def _open_add_manometer(self) -> None:
        dialog = tk.Toplevel(self._root)
        dialog.title("Add DANOPLUS manometer")
        dialog.transient(self._root); dialog.grab_set()
        form = ttk.Frame(dialog, padding=14); form.grid(row=0, column=0, sticky="nsew")
        form.columnconfigure(1, weight=1)
        fields = (("Device ID", "manometer"), ("Hardware label", "DANOPLUS digital manometer"),
                  ("Purpose (optional)", ""), ("Timeout (seconds)", "1.0"),
                  ("Measurement interval (seconds)", "1.0"))
        entries = {}
        for row, (label, default) in enumerate(fields):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
            entry = ttk.Entry(form, width=36); entry.insert(0, default); entry.grid(row=row, column=1, sticky="ew", pady=4); entries[label] = entry
        keep_awake = tk.BooleanVar(value=True)
        ttk.Checkbutton(form, text="Keep the gauge awake (auto power-off never, internal logging off)",
                        variable=keep_awake).grid(row=len(fields), column=0, columnspan=2, sticky="w", pady=4)
        note = ttk.Label(form, wraplength=480, text=(
            "Connects over USB (no COM port), switch the gauge on first. Readings are recorded in mbar "
            "whatever unit the display shows. Keeping it awake writes those two gauge settings on every "
            "connect; stored readings are never deleted."))
        note.grid(row=len(fields) + 1, column=0, columnspan=2, sticky="w", pady=8)
        buttons = ttk.Frame(form); buttons.grid(row=len(fields) + 2, column=0, columnspan=2, sticky="e")

        def check_and_save():
            try:
                request = AddManometerRequest(
                    entries["Device ID"].get(), entries["Hardware label"].get(), entries["Purpose (optional)"].get(),
                    float(entries["Timeout (seconds)"].get()), float(entries["Measurement interval (seconds)"].get()),
                    keep_awake.get())
            except (TypeError, ValueError) as error:
                messagebox.showerror("Invalid value", str(error), parent=dialog); return
            result = self._view_model.add_manometer_and_check(request)
            self._record_result(result); self.refresh()
            if result.succeeded:
                messagebox.showinfo("Manometer added", result.summary + "\n\n" + result.technical_details, parent=dialog); dialog.destroy()
            else:
                messagebox.showerror("Manometer not added", result.summary + "\n\n" + result.technical_details, parent=dialog)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).grid(row=0, column=0, padx=(0, 8))
        ttk.Button(buttons, text="Check and save", command=check_and_save).grid(row=0, column=1)

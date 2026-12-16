import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from rig_control.ui.device_setup.dialogs.base import SetupDialog
from rig_control.ui.device_setup.types import AddGcRequest


class GcDialogs(SetupDialog):
    def _open_add_gc(self) -> None:
        dialog = tk.Toplevel(self._root)
        dialog.title("Add Agilent 990 Micro GC")
        dialog.transient(self._root); dialog.grab_set()
        form = ttk.Frame(dialog, padding=14); form.grid(row=0, column=0, sticky="nsew")
        form.columnconfigure(1, weight=1)
        fields = (("Device ID", "micro_gc"), ("Hardware label", "Agilent 990 Micro GC"),
                  ("Purpose (optional)", "Outlet gas analysis"), ("GC address", "192.168.100.100"),
                  ("Modbus TCP port", "502"), ("Timeout (seconds)", "3.0"),
                  ("Poll interval (seconds)", "2.0"), ("Register map (.wmod)", ""))
        entries = {}
        for row, (label, default) in enumerate(fields):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
            entry = ttk.Entry(form, width=44); entry.insert(0, default)
            entry.grid(row=row, column=1, sticky="ew", pady=4); entries[label] = entry
        map_row = len(fields) - 1

        def browse() -> None:
            chosen = filedialog.askopenfilename(parent=dialog, title="PROstation Modbus map export",
                                                filetypes=(("Modbus map", "*.wmod"), ("All files", "*.*")))
            if chosen:
                entries["Register map (.wmod)"].delete(0, "end")
                entries["Register map (.wmod)"].insert(0, chosen)
        ttk.Button(form, text="Browse…", command=browse).grid(row=map_row, column=2, padx=(6, 0))
        ttk.Label(form, wraplength=520, justify="left", text=(
            "Read only: the app only reads input registers; start and stop the GC in PROstation. Export the "
            "Modbus map from PROstation (.wmod; map v1 is in use) and keep the file where it is: every "
            "record stores its name and hash. The check reads the whole map once. Name the peaks and set "
            "the transit delay afterwards in Settings > Instruments > Gas chromatograph.")).grid(
            row=len(fields), column=0, columnspan=3, sticky="w", pady=8)
        buttons = ttk.Frame(form); buttons.grid(row=len(fields) + 1, column=0, columnspan=3, sticky="e")

        def check_and_save() -> None:
            try:
                request = AddGcRequest(
                    entries["Device ID"].get(), entries["Hardware label"].get(), entries["Purpose (optional)"].get(),
                    entries["Register map (.wmod)"].get(), entries["GC address"].get(),
                    int(entries["Modbus TCP port"].get()), float(entries["Timeout (seconds)"].get()),
                    float(entries["Poll interval (seconds)"].get()))
            except (TypeError, ValueError) as error:
                messagebox.showerror("Invalid value", str(error), parent=dialog); return
            result = self._view_model.add_gc_and_check(request)
            self._record_result(result); self.refresh()
            if result.succeeded:
                messagebox.showinfo("GC added", result.summary + "\n\n" + result.technical_details, parent=dialog)
                dialog.destroy()
            else:
                messagebox.showerror("GC not added", result.summary + "\n\n" + result.technical_details,
                                     parent=dialog)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).grid(row=0, column=0, padx=(0, 8))
        ttk.Button(buttons, text="Check and save", command=check_and_save).grid(row=0, column=1)

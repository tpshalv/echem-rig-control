"""Manual, per-probe SHT45 heater confirmation."""

import tkinter as tk
from tkinter import ttk


def choose_heating(parent: tk.Misc, device_name: str) -> str | None:
    dialog = tk.Toplevel(parent)
    dialog.withdraw()
    dialog.title("Heat sensor")
    dialog.transient(parent)
    dialog.resizable(False, False)
    panel = ttk.Frame(dialog, padding=18)
    panel.pack()
    ttk.Label(panel, text=f"Heat sensor \u2014 {device_name}", font=("Segoe UI", 11, "bold"),
              wraplength=385).pack(anchor="w", pady=(0, 8))
    mode = tk.StringVar(dialog, "short")
    for value, title, detail in (
        ("short", "Short pulse", "For surface condensation. One pulse and 1 minute of cooling."),
        ("extended", "Extended recovery", "For prolonged high humidity. About 2 minutes of pulses "
         "and 2 minutes of cooling."),
    ):
        ttk.Radiobutton(panel, text=title, variable=mode, value=value).pack(anchor="w", pady=(6, 0))
        ttk.Label(panel, text=detail, wraplength=350).pack(anchor="w", padx=(24, 0))

    ttk.Label(panel, text="Readings from this probe will be flagged as bad during heating and cooling.",
              wraplength=385).pack(anchor="w", pady=(16, 12))
    buttons = ttk.Frame(panel)
    buttons.pack(anchor="e")
    result = None

    def start() -> None:
        nonlocal result
        result = mode.get()
        dialog.destroy()

    cancel = ttk.Button(buttons, text="Cancel", command=dialog.destroy)
    cancel.pack(side="left", padx=(0, 8))
    ttk.Button(buttons, text="Start heating", command=start).pack(side="left")
    dialog.bind("<Escape>", lambda _e: dialog.destroy())
    dialog.update_idletasks()
    x = parent.winfo_rootx() + (parent.winfo_width() - dialog.winfo_reqwidth()) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - dialog.winfo_reqheight()) // 2
    dialog.geometry(f"+{x}+{y}")
    dialog.deiconify()
    dialog.grab_set()
    cancel.focus_set()
    dialog.wait_window()
    return result

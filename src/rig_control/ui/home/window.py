import argparse
import os
import tkinter as tk
from collections.abc import Callable, Sequence
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from rig_control.build_stamp import build_stamp
from rig_control.app_paths import default_selection_path, settings_directory
from rig_control.app_selection import load_app_selection
from rig_control.remembered_values import RememberedValues
from rig_control.ui.common.theme import SECTION_FONT, TITLE_FONT, apply_blueprint_theme
from rig_control.ui.device_setup.model import DeviceSetupViewModel
from rig_control.ui.device_setup.window import DeviceSetupWindow
from rig_control.ui.diagnostics.model import DiagnosticViewModel
from rig_control.ui.diagnostics.window import DiagnosticWindow
from rig_control.ui.home.model import (
    FEATURE_DEVICE_SETUP,
    FEATURE_DIAGNOSTICS,
    FEATURE_OPERATION,
    HomeActionResult,
    HomeViewModel,
)
from rig_control.ui.home.settings_window import SettingsWindow
from rig_control.ui.manual_control.types import PowerSupplyManualSafety
from rig_control.ui.operation.model import OperationViewModel
from rig_control.ui.operation.window import OperationWindow


class HomeWindow:
    """Single launcher and owner-facing view for the rig application."""

    #: The look and the Operation screen; ``HomeWindowV2`` swaps both.
    apply_theme = staticmethod(apply_blueprint_theme)
    operation_window_class = OperationWindow
    layout_switch_text = "Switch to V2"

    def __init__(self, root: tk.Tk, view_model: HomeViewModel, *,
                 switch_layout: Callable[[], None] | None = None) -> None:
        self.apply_theme(root)
        self._root = root
        self._view_model = view_model
        self._operation_child: tk.Toplevel | None = None
        self._diagnostics_child: tk.Toplevel | None = None
        self._device_setup_child: tk.Toplevel | None = None
        self._settings_child: tk.Toplevel | None = None
        self._operation_close: Callable[[], None] | None = None
        self._operation_force_close: Callable[[], None] | None = None
        self._diagnostics_close: Callable[[], None] | None = None
        stamp = build_stamp()
        root.title(
            "Echem Rig Control" + (f"  -  build {stamp}" if stamp else "")
        )
        root.geometry("1100x620")
        root.minsize(900, 520)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        self._create_widgets()
        if switch_layout is not None:
            self._layout_button = ttk.Button(
                self._main, text=self.layout_switch_text, command=switch_layout,
            )
            self._layout_button.grid(row=0, column=0, sticky="e")
        self.refresh()

    def _create_widgets(self) -> None:
        main = ttk.Frame(self._root, padding=16)
        self._main = main
        main.grid(row=0, column=0, sticky="nsew")
        main.columnconfigure(0, weight=1)

        ttk.Label(main, text="Echem rig control", font=TITLE_FONT).grid(
            row=0, column=0, sticky="w", pady=(0, 12)
        )
        files = ttk.LabelFrame(main, text="Active rig", padding=10)
        files.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        files.columnconfigure(1, weight=1)
        ttk.Label(files, text="Rig profile:").grid(row=0, column=0, sticky="w")
        self._profile_label = ttk.Label(files)
        self._profile_label.grid(row=0, column=1, sticky="w", padx=8)
        ttk.Button(files, text="Select…", command=self._select_profile).grid(
            row=0, column=2
        )

        launch = ttk.LabelFrame(main, text="Open feature", padding=10)
        launch.grid(row=2, column=0, sticky="ew")
        self._launch_buttons = {
            FEATURE_DEVICE_SETUP: ttk.Button(
                launch, text="Device Setup", command=self._open_device_setup
            ),
            FEATURE_DIAGNOSTICS: ttk.Button(
                launch, text="Diagnostics", command=self._open_diagnostics
            ),
            FEATURE_OPERATION: ttk.Button(
                launch, text="Operation", command=self._open_operation
            ),
        }
        for column, button in enumerate(self._launch_buttons.values()):
            button.grid(row=0, column=column, padx=(0, 8))
        self._settings_button = ttk.Button(
            launch, text="Settings", command=self._open_settings
        )
        self._settings_button.grid(row=0, column=3)

        self._status = ttk.Label(main, text="", font=SECTION_FONT)
        self._status.grid(row=3, column=0, sticky="w", pady=(12, 0))

    def refresh(self) -> None:
        self._profile_label.configure(
            text=(
                f"{self._view_model.profile.friendly_name} — "
                f"{self._view_model.rig_profile_path}"
            )
        )
        for feature, button in self._launch_buttons.items():
            button.configure(
                state=(
                    "normal"
                    if self._view_model.can_open_feature(feature)
                    else "disabled"
                )
            )
        self._settings_button.configure(
            state="disabled" if self._view_model.feature_active else "normal"
        )
        if hasattr(self, "_layout_button"):
            self._layout_button.configure(
                state="disabled" if self._view_model.feature_active or self._settings_child else "normal"
            )

    def _select_profile(self) -> None:
        selected = filedialog.askopenfilename(
            parent=self._root,
            filetypes=(("TOML files", "*.toml"), ("All files", "*.*")),
        )
        if selected:
            self._show_result(self._view_model.select_rig_profile(selected))
            self.refresh()

    def _open_settings(self) -> None:
        if self._settings_child is not None and self._settings_child.winfo_exists():
            self._settings_child.lift()
            self._settings_child.focus_force()
            return
        if self._view_model.feature_active:
            self._show_result(
                HomeActionResult(False, "Close active feature screens first.")
            )
            return
        self._settings_child = tk.Toplevel(self._root)
        SettingsWindow(
            self._settings_child,
            self._view_model,
            on_change=self.refresh,
        )

        def settings_closed(event: tk.Event) -> None:
            if event.widget is self._settings_child:
                self._settings_child = None
                self.refresh()

        self._settings_child.bind("<Destroy>", settings_closed, add="+")
        self.refresh()

    def _open_diagnostics(self) -> None:
        child = self._begin_child(FEATURE_DIAGNOSTICS)
        if child is None:
            return
        self._diagnostics_child = child
        window = DiagnosticWindow(
            child,
            DiagnosticViewModel(
                self._view_model.session.device_manager,
                self._view_model.session.runtime_diagnostics,
            ),
        )

        def close() -> None:
            window.cancel_updates()
            self._close_diagnostics()

        self._diagnostics_close = close
        child.protocol("WM_DELETE_WINDOW", close)

    def _open_operation(self) -> None:
        child = self._begin_child(FEATURE_OPERATION)
        if child is None:
            return
        self._operation_child = child
        session = self._view_model.session
        model = OperationViewModel(
            session.device_manager,
            session.polling_service,
            session.experiment_recorder,
            session.control_service,
            profile_id=session.profile.profile_id,
            profile=session.profile,
            history_limit=session.settings.trend_history_readings,
            display_units=session.settings.display_units,
            power_supply_safety=PowerSupplyManualSafety(
                high_current_mode=session.settings.power_supply_high_current_mode,
                wiring_current_ceiling_amps=(
                    session.settings.power_supply_wiring_current_ceiling_amps
                ),
                default_current_amps=session.settings.power_supply_default_current_amps,
                default_voltage_volts=session.settings.power_supply_default_voltage_volts,
            ),
            recipe_runner=session.recipe_runner,
            pump_calibration_service=session.calibrated_channels.pumps,
            humidity_calibration_service=session.calibrated_channels.humidity,
            leak_check=session.leak_check,
            excess_flow=session.excess_flow,
            cell_area=session.cell_area,
            recording_policy_path=session.recording_policy_path,
        )
        window = self.operation_window_class(
            child,
            model,
            profile_name=session.profile.friendly_name,
            default_output_directory=session.settings.default_output_directory,
            event_sink=session.technical_log.record,
            remembered=RememberedValues(settings_directory() / "remembered.json"),
        )
        session.runtime_diagnostics.register_metric_provider(
            "operation_ui",
            window.diagnostic_metrics,
        )

        def finish_close(_failures: tuple[str, ...]) -> None:
            session.runtime_diagnostics.unregister_metric_provider("operation_ui")
            self._close_operation()

        def close() -> None:
            window.request_close(finish_close)

        def force_close() -> None:
            window.cancel_updates()
            # Application exit has already asked whether to wait for exports.
            failures = model.shutdown(wait_for_exports=False)
            if failures:
                messagebox.showerror(
                    "Operation shutdown problems", "\n".join(failures), parent=child
                )
            finish_close(failures)

        self._operation_close = close
        self._operation_force_close = force_close
        child.protocol("WM_DELETE_WINDOW", close)

    def _open_device_setup(self) -> None:
        result = self._view_model.suspend_for_device_setup()
        if not result.succeeded:
            self._show_result(result)
            return
        self._device_setup_child = tk.Toplevel(self._root)
        self._device_setup_model = DeviceSetupViewModel(
            self._view_model.profile,
            profile_path=self._view_model.rig_profile_path,
        )
        DeviceSetupWindow(
            self._device_setup_child,
            self._device_setup_model,
        )
        self._device_setup_child.protocol(
            "WM_DELETE_WINDOW", self._close_device_setup
        )
        self.refresh()

    def _begin_child(self, feature: str) -> tk.Toplevel | None:
        result = self._view_model.begin_feature(feature)
        if not result.succeeded:
            self._show_result(result)
            return None
        child = tk.Toplevel(self._root)
        self.refresh()
        return child

    def _close_operation(self) -> None:
        if self._operation_child is not None:
            self._operation_child.destroy()
            self._operation_child = None
        self._operation_close = None
        self._operation_force_close = None
        self._view_model.end_feature(FEATURE_OPERATION)
        self.refresh()

    def _close_diagnostics(self) -> None:
        if self._diagnostics_child is not None:
            self._diagnostics_child.destroy()
            self._diagnostics_child = None
        self._diagnostics_close = None
        self._view_model.end_feature(FEATURE_DIAGNOSTICS)
        self.refresh()

    def close_all_features(self) -> None:
        """Close any open feature screens as part of a full application exit.

        Reuses each screen's own close handling (stop polling/recording,
        cancel scheduled UI updates) rather than duplicating it. Device
        Setup is handled separately: unlike its normal close, this does not
        rebuild/reconnect a session, since the whole application is exiting.
        """

        if self._diagnostics_close is not None:
            self._diagnostics_close()
        force_close = getattr(self, "_operation_force_close", None)
        if force_close is not None:
            force_close()
        elif self._operation_close is not None:
            self._operation_close()
        if self._device_setup_child is not None:
            self._device_setup_child.destroy()
            self._device_setup_child = None
            self._view_model.end_feature(FEATURE_DEVICE_SETUP)
        if self._settings_child is not None:
            self._settings_child.destroy()
            self._settings_child = None

    def _close_device_setup(self) -> None:
        profile_path = getattr(
            getattr(self, "_device_setup_model", None),
            "profile_path",
            None,
        )
        if self._device_setup_child is not None:
            self._device_setup_child.destroy()
            self._device_setup_child = None
        self._show_result(
            self._view_model.resume_after_device_setup(profile_path)
        )
        self._device_setup_model = None
        self.refresh()

    def show_status(self, text: str) -> None:
        self._status.configure(text=text)

    def _show_result(self, result: HomeActionResult) -> None:
        self._status.configure(text=result.summary)
        if not result.succeeded:
            messagebox.showerror("Action failed", result.summary, parent=self._root)


def _preferred_layout(explicit: str | None, remembered: RememberedValues) -> str:
    choice = explicit or os.environ.get("ECHEM_RIG_UI") or remembered.get("ui_layout")
    return "classic" if choice == "classic" else "v2"


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start Echem Rig Control")
    parser.add_argument("--profile")
    parser.add_argument("--settings")
    parser.add_argument("--selection")
    parser.add_argument(
        "--ui", choices=("classic", "v2"),
        help="Override the remembered Home layout (V2 by default) or ECHEM_RIG_UI",
    )
    parsed = parser.parse_args(arguments)
    profile_path = parsed.profile
    settings_path = parsed.settings
    # Defaults to the per-machine data home (see app_paths.py) so a normal
    # launch never reads or writes configuration next to the source code.
    # A selection file there only ever exists once something has actually
    # been saved; a completely fresh checkout with nothing saved yet still
    # falls through to the shipped simulation profile below, unchanged.
    selection_path = parsed.selection or str(default_selection_path())
    if (profile_path is None or settings_path is None) and Path(
        selection_path
    ).exists():
        selection = load_app_selection(selection_path)
        profile_path = profile_path or selection.rig_profile_file
        settings_path = settings_path or selection.settings_file
    profile_path = profile_path or "rig-profile.simulation.toml"
    settings_path = settings_path or "app-settings.default.toml"

    model = HomeViewModel(
        rig_profile_path=profile_path,
        settings_path=settings_path,
        selection_path=selection_path,
    )
    root = tk.Tk()
    from rig_control.ui.home.window_v2 import HomeWindowV2

    remembered = RememberedValues(settings_directory() / "remembered.json")
    native_theme = ttk.Style(root).theme_use()

    def open_home(layout: str) -> HomeWindow:
        window_class = HomeWindowV2 if layout == "v2" else HomeWindow
        return window_class(root, model, switch_layout=switch_layout)

    def switch_layout() -> None:
        nonlocal home_window
        if model.feature_active or home_window._settings_child is not None:
            return
        layout = "classic" if isinstance(home_window, HomeWindowV2) else "v2"
        home_window._main.destroy()
        root.option_clear()
        ttk.Style(root).theme_use(native_theme)
        home_window = open_home(layout)
        remembered.set("ui_layout", layout)

    home_window = open_home(_preferred_layout(parsed.ui, remembered))

    def close() -> None:
        confirmed = messagebox.askyesno(
            "Close Echem Rig Control",
            "Close the application?\n\n"
            "This will attempt to bring every connected device to a safe "
            "state and disconnect it.",
            parent=root,
        )
        if not confirmed:
            return
        finish_close()

    waiting_for_exports = False

    def finish_close(*, check_exports: bool = True) -> None:
        nonlocal waiting_for_exports
        if check_exports and model.recording_exports_pending:
            choice = messagebox.askyesnocancel(
                "Recording exports still being written",
                "The last recording's final CSV/Excel files are still being "
                "written. For a long run this can take a few minutes.\n\n"
                "Yes — wait, then close automatically.\n\n"
                "No — close anyway. Raw readings are already saved in the "
                "experiment's journal files; re-create the CSV/Excel later with "
                "Export Excel and choose that experiment folder.\n\n"
                "Cancel — keep the application open.",
                icon="warning",
                parent=root,
            )
            if choice is None:
                return
            if choice:
                if not waiting_for_exports:
                    waiting_for_exports = True
                    home_window.show_status(
                        "Closing when recording exports finish… "
                        "(close again to force)"
                    )
                    wait_then_close()
                return
        waiting_for_exports = False
        if model.feature_active:
            home_window.close_all_features()
        failures = model.close()
        if failures:
            messagebox.showerror("Shutdown problems", "\n".join(failures), parent=root)
        root.destroy()

    def wait_then_close() -> None:
        if not waiting_for_exports:
            return
        if model.recording_exports_pending:
            root.after(500, wait_then_close)
        else:
            finish_close(check_exports=False)

    def close_requested() -> None:
        # While already waiting, a second close skips the first confirmation
        # and goes straight to the wait / close-anyway choice.
        if waiting_for_exports:
            finish_close()
        else:
            close()

    root.protocol("WM_DELETE_WINDOW", close_requested)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

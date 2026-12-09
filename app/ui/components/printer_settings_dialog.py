from typing import Callable, Optional

import customtkinter as ctk

from app.services.printer_service import (
    list_printers,
    load_printer_settings,
    print_test_receipt,
    resolve_printer_name,
    save_printer_settings,
)
from app.ui.theme import ACCENT, ERROR, FONT_BODY, FONT_HEADING, FONT_SMALL, SUCCESS


class PrinterSettingsDialog(ctk.CTkToplevel):
    """80mm Termal Yazıcı Ayarları ve Test Fişi Penceresi."""

    def __init__(
        self,
        master,
        on_toast: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        super().__init__(master)
        self.on_toast = on_toast
        self.title("🖨️ 80mm Fiş Yazıcı Ayarları")
        self.geometry("460x420")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        self.settings = load_printer_settings()
        self.printers = list_printers()
        self.resolved_printer = resolve_printer_name(self.settings) or ""

        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=20, pady=16)

        ctk.CTkLabel(
            container,
            text="🖨️ 80mm Sipariş Bilgi Fişi Ayarları",
            font=FONT_HEADING,
        ).pack(anchor="w", pady=(0, 12))

        # Auto-print switch
        self.enabled_var = ctk.BooleanVar(value=bool(self.settings.get("enabled", True)))
        self.enabled_switch = ctk.CTkSwitch(
            container,
            text="Satış tamamlanınca otomatik fiş yazdır",
            variable=self.enabled_var,
            font=FONT_BODY,
        )
        self.enabled_switch.pack(anchor="w", pady=(0, 14))

        # Printer selector
        ctk.CTkLabel(
            container,
            text="Yazıcı Seçimi (Boş / Otomatik = POS-80):",
            font=FONT_SMALL,
            text_color=("gray30", "gray70"),
        ).pack(anchor="w", pady=(0, 4))

        auto_label = f"Otomatik ({self.resolved_printer})" if self.resolved_printer else "Otomatik (Yazıcı bulunamadı)"
        self._auto_label = auto_label
        printer_values = [auto_label] + self.printers
        self.printer_combo = ctk.CTkComboBox(
            container,
            values=printer_values,
            font=FONT_BODY,
            height=34,
        )
        configured = str(self.settings.get("printer_name") or "").strip()
        if configured and configured in self.printers:
            self.printer_combo.set(configured)
        else:
            self.printer_combo.set(auto_label)
        self.printer_combo.pack(fill="x", pady=(0, 12))

        # Store / Receipt header title
        ctk.CTkLabel(
            container,
            text="Fiş Başlığı:",
            font=FONT_SMALL,
            text_color=("gray30", "gray70"),
        ).pack(anchor="w", pady=(0, 4))

        self.store_name_entry = ctk.CTkEntry(
            container,
            placeholder_text="Örn: SİPARİŞ BİLGİ FİŞİ",
            font=FONT_BODY,
            height=34,
        )
        self.store_name_entry.insert(0, str(self.settings.get("store_name") or "SİPARİŞ BİLGİ FİŞİ"))
        self.store_name_entry.pack(fill="x", pady=(0, 12))

        # Auto-cut switch
        self.autocut_var = ctk.BooleanVar(value=bool(self.settings.get("auto_cut", True)))
        self.autocut_switch = ctk.CTkSwitch(
            container,
            text="Yazdırma sonrası otomatik kağıt kes (Auto-Cut)",
            variable=self.autocut_var,
            font=FONT_BODY,
        )
        self.autocut_switch.pack(anchor="w", pady=(0, 14))

        # Status feedback label
        self.status_lbl = ctk.CTkLabel(
            container,
            text=f"Aktif hedef yazıcı: {self.resolved_printer or 'Bulunamadı'}",
            font=FONT_SMALL,
            text_color=("gray40", "gray70"),
            anchor="w",
        )
        self.status_lbl.pack(fill="x", pady=(0, 16))

        # Action buttons
        btn_row = ctk.CTkFrame(container, fg_color="transparent")
        btn_row.pack(fill="x", side="bottom")

        self.test_btn = ctk.CTkButton(
            btn_row,
            text="🖨️ Test Fişi Yazdır",
            font=FONT_BODY,
            fg_color=("gray75", "gray30"),
            hover_color=ACCENT,
            height=38,
            command=self._handle_test_print,
        )
        self.test_btn.pack(side="left", expand=True, fill="x", padx=(0, 8))

        self.save_btn = ctk.CTkButton(
            btn_row,
            text="💾 Kaydet",
            font=FONT_BODY,
            fg_color=SUCCESS,
            hover_color="#059669",
            height=38,
            command=self._handle_save,
        )
        self.save_btn.pack(side="right", expand=True, fill="x", padx=(8, 0))

    def _selected_printer_name(self) -> str:
        val = self.printer_combo.get().strip()
        if not val or val == self._auto_label:
            return ""
        return val

    def _handle_test_print(self) -> None:
        self.test_btn.configure(state="disabled", text="⏳ Yazdırılıyor...")
        self.update_idletasks()
        try:
            ok, msg = print_test_receipt(
                printer_name=self._selected_printer_name() or None,
                store_name=self.store_name_entry.get().strip() or None,
                auto_cut=self.autocut_var.get(),
            )
            self.status_lbl.configure(text=msg, text_color=SUCCESS if ok else ERROR)
            if self.on_toast:
                self.on_toast(msg, "success" if ok else "error")
        finally:
            self.test_btn.configure(state="normal", text="🖨️ Test Fişi Yazdır")

    def _handle_save(self) -> None:
        saved = save_printer_settings(
            {
                "enabled": self.enabled_var.get(),
                "printer_name": self._selected_printer_name(),
                "store_name": self.store_name_entry.get().strip() or "SİPARİŞ BİLGİ FİŞİ",
                "auto_cut": self.autocut_var.get(),
            }
        )
        resolved = resolve_printer_name(saved) or "Otomatik"
        status = "Açık" if saved.get("enabled") else "Kapalı"
        if self.on_toast:
            self.on_toast(f"Yazıcı ayarları kaydedildi ({resolved} • Otomatik: {status})", "success")
        self.destroy()

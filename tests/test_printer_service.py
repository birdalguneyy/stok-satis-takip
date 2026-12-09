import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services import printer_service as ps


class TestPrinterService(unittest.TestCase):
    def test_detect_thermal_printer_prefers_non_copy_pos80(self) -> None:
        printers = [
            "Microsoft Print to PDF",
            "POS-80(copy of 2)",
            "POS-80(copy of 1)",
            "POS-80",
            "Canon G3000 series Printer",
        ]
        self.assertEqual(ps.detect_thermal_printer(printers), "POS-80")

    def test_render_receipt_and_escpos_bytes_for_both_channels(self) -> None:
        for channel in ("magaza", "internet"):
            img = ps.render_receipt_image(
                {
                    "sale_id": 77,
                    "sold_at": "2026-12-09 18:10:00",
                    "channel": channel,
                    "customer_name": "Çağlar Şahin",
                    "note": "Trendyol Siparişi" if channel == "internet" else "Hızlı teslim",
                    "total_amount": 325.5,
                    "items": [
                        {
                            "product_name": "Kedi Maması Somonlu 10 kg",
                            "quantity": 1,
                            "unit": "adet",
                            "unit_price": 350.0,
                            "subtotal": 350.0,
                        }
                    ],
                },
                store_name="SİPARİŞ BİLGİ FİŞİ",
                paper_width_mm=80,
            )
            self.assertEqual(img.size[0], 576)
            self.assertGreater(img.size[1], 250)

            raw = ps.image_to_escpos_bytes(img, auto_cut=True)
            self.assertTrue(raw.startswith(b"\x1b\x40"))
            self.assertIn(b"\x1d\x76\x30\x00", raw)
            self.assertTrue(raw.endswith(b"\x1d\x56\x42\x03"))

            raw_no_cut = ps.image_to_escpos_bytes(img, auto_cut=False)
            self.assertFalse(raw_no_cut.endswith(b"\x1d\x56\x42\x03"))

    def test_veresiye_receipt_detection_and_taller_banner(self) -> None:
        base_sale = {
            "sale_id": 88,
            "sold_at": "2026-12-09 18:30:00",
            "channel": "magaza",
            "customer_name": "Ali Demir",
            "note": "Mobil POS Satış",
            "total_amount": 200.0,
            "items": [{"product_name": "Tavuk Yemi 25 kg", "quantity": 1, "unit": "adet", "unit_price": 200.0, "subtotal": 200.0}],
        }
        normal_img = ps.render_receipt_image(base_sale)
        veresiye_sale = dict(base_sale, note="VERESİYE")
        self.assertTrue(ps._is_veresiye_sale(veresiye_sale))
        veresiye_img = ps.render_receipt_image(veresiye_sale)
        # Veresiye banner adds substantial vertical height at top of slip
        self.assertGreater(veresiye_img.size[1], normal_img.size[1] + 50)

    def test_settings_save_and_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir) / "printer_settings.json"
            with patch.object(ps, "PRINTER_SETTINGS_PATH", tmp_path):
                saved = ps.save_printer_settings(
                    {
                        "enabled": False,
                        "printer_name": "POS-80",
                        "store_name": "GALLUS MAMA",
                        "auto_cut": False,
                    }
                )
                self.assertFalse(saved["enabled"])
                self.assertEqual(saved["printer_name"], "POS-80")
                self.assertEqual(saved["store_name"], "GALLUS MAMA")
                self.assertFalse(saved["auto_cut"])

                loaded = ps.load_printer_settings()
                self.assertEqual(loaded["store_name"], "GALLUS MAMA")
                self.assertFalse(loaded["enabled"])


if __name__ == "__main__":
    unittest.main()

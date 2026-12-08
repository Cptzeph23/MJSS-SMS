from decimal import Decimal

from django.test import SimpleTestCase

from .templatetags.currency import format_ksh


class CurrencyFormattingTests(SimpleTestCase):
    def test_formats_grouping_and_two_decimal_places(self):
        self.assertEqual(format_ksh(Decimal("1234567")), "Ksh. 1,234,567.00")

    def test_preserves_negative_sign_and_formats_display_strings(self):
        self.assertEqual(format_ksh("-12,345.6"), "Ksh. -12,345.60")

    def test_rounds_half_up(self):
        self.assertEqual(format_ksh(Decimal("1.235")), "Ksh. 1.24")

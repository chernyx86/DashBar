import unittest
from decimal import Decimal

from ruled_invoice import best_value, normalize_bottle_pack, reconcile_row


class PrintedAmountsTest(unittest.TestCase):
    def test_uses_the_observed_pack_count_matching_net_price(self):
        row = {}
        reconcile_row(row, {
            'qty': {Decimal('3000'): 3, Decimal('3'): 1},
            'netPrice': {Decimal('12'): 2},
            'netSum': {Decimal('36'): 2},
            'vat': {Decimal('7.2'): 1},
            'gross': {Decimal('43.2'): 1, Decimal('143.2'): 2},
        })
        self.assertEqual(row['qty'], '3')
        self.assertEqual(row['gross'], '43.2')

    def test_missing_quantity_stays_empty_even_if_derivable(self):
        row = {}
        reconcile_row(row, {'qty': {}, 'netPrice': {Decimal('12'): 1},
                            'netSum': {Decimal('36'): 1}})
        self.assertEqual(row['qty'], '')
        self.assertEqual(best_value({Decimal('0.00'): 1}), '0.00')


class PrintedPackTest(unittest.TestCase):
    def test_keeps_printed_volume_and_pack_count(self):
        self.assertEqual(normalize_bottle_pack('Эль БУТ 0.5n°12 шт'),
                         'Эль БУТ 0,5 л*12 шт')

    def test_does_not_guess_missing_pack_separator(self):
        self.assertEqual(normalize_bottle_pack('Пиво БУТ 0.5112'),
                         'Пиво БУТ 0.5112')


class ExplicitDateTest(unittest.TestCase):
    def test_read_labelled_ttn_date(self):
        from ocr import explicit_issue_date

        self.assertEqual(explicit_issue_date('Дата составления 27.11.2026', '', True),
                         '2026-11-27')

    def test_do_not_read_date_from_a_different_invoice(self):
        from ocr import explicit_issue_date

        line = 'Документ об отгрузке УПД № 31141 от 05 ноября 2026 г.'
        self.assertEqual(explicit_issue_date(line, '31141', False), '2026-11-05')
        self.assertEqual(explicit_issue_date(line, '11141', False), '')


class WrappedConsigneeTest(unittest.TestCase):
    def test_reads_a_wrapped_consignee_block(self):
        from ocr import wrapped_delivery_address

        text = ('Грузопопучатель вн.тер. г. муниципальный округ\n'
                'и его адрес. Центральный,\n'
                'ул Тестовая, д. 7, ctp. 2\n(4)')
        self.assertEqual(wrapped_delivery_address(text), 'ул Тестовая, д. 7, стр. 2')

    def test_ignores_the_buyers_address(self):
        from ocr import wrapped_delivery_address

        self.assertEqual(wrapped_delivery_address(
            'Грузополучатель и его адрес: он же (4)\n'
            'Покупатель ООО Тест\nул Тестовая, д. 7'), '')

    def test_does_not_choose_between_two_addresses(self):
        from ocr import wrapped_delivery_address

        self.assertEqual(wrapped_delivery_address(
            'Грузополучатель и его адрес: ул Тестовая, д. 7\n'
            'ул Северная, д. 3'), '')

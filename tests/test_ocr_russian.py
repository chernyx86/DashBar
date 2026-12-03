import io
import shutil
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from PIL import Image, ImageDraw, ImageFont

from ocr import recognize, expanded_grid, transport_grid, split_quantity_grid, extract_expanded_rows, tesseract_options, reconcile_package_quantity, resolve_grid_document, resolve_grid_core, valid_inn, invoice_fields, delivery_address, validate_document_total, item_rows_before_signature, bottle_pack_reading

from ocr import (complete_gross_amounts, recover_document_total, reconcile_printed_total_band,
                 trailing_printed_total, wrapped_company_name)


class FooterRecoveryTest(unittest.TestCase):
    def test_footer_requires_a_separate_printed_match(self):
        image = Image.new("L", (1000, 1000), 255)
        signatures = [(450, 455, 8, "Руководитель")]
        words = [(300, 436, 8, "Всего"), (340, 436, 8, "к"),
                 (380, 436, 8, "оплате"), (630, 436, 8, "1"),
                 (660, 436, 8, "234,50"), *signatures]
        rows = [{"gross": "1000.00"}, {"gross": "", "netSum": "200", "vat": "34.50"}]
        with TemporaryDirectory() as directory:
            scratch = Path(directory) / "footer.png"
            self.assertEqual(recover_document_total(rows, (image, words), scratch, monotonic(), []), "1234.50")
            self.assertEqual(recover_document_total(rows, (image, words[:-1]), scratch, monotonic(), []), "")
            different = [{"gross": "1234.51"}]
            self.assertEqual(recover_document_total(different, (image, words), scratch, monotonic(), []), "")
        complete_gross_amounts(rows, "1234.50")
        self.assertEqual(rows[1]["gross"], "234.50")
        self.assertTrue(rows[1]["calculatedGross"])

    def test_trailing_total_band_is_not_a_product_and_only_unique_correction_survives(self):
        rows = [{"pos": "Вино", "gross": "50", "netSum": "49", "vat": "11"},
                {"pos": "Джин", "gross": "100", "netSum": "80", "vat": "20"}]
        band = {"pos": "", "unit": "—", "qty": "", "netPrice": "",
                "netSum": "129", "vat": "31", "gross": "160"}
        self.assertEqual(trailing_printed_total([*rows, band]), "160.00")
        self.assertEqual(trailing_printed_total([*rows, dict(band, qty="1")]), "")
        ambiguous = [rows[0].copy(), dict(rows[1], netSum="89", vat="21")]
        self.assertFalse(reconcile_printed_total_band(ambiguous, "160"))
        self.assertTrue(reconcile_printed_total_band(rows, "160"))
        self.assertEqual(rows[0]["gross"], "60.00")
        self.assertTrue(rows[0]["needsReview"])

    def test_wrapped_supplier_name_does_not_use_buyer_or_address(self):
        text = ('Продавец: Общество с ограниченной ответственн,\n'
                'юстью "Поставщик Север-Юг\n Статус С) Адрес: Москва\n'
                'Покупатель: ООО «Тест Бар» Инн 123')
        self.assertEqual(wrapped_company_name(text, "продавец"), "ООО Поставщик Север-Юг")
        self.assertEqual(wrapped_company_name(text, "покупатель"), "ООО Тест Бар")
        self.assertEqual(wrapped_company_name("Продавец: ООО «Граница не видна", "продавец"), "")


class ExpandedGridTest(unittest.TestCase):
    def test_signature_block_is_not_a_product(self):
        rows=[{'pos':'Чай','qty':'2'},{'pos':'Руководитель организации иное уполномоченное лицо','qty':'30'},{'pos':'Дата подписи','qty':'1'}]
        self.assertEqual(item_rows_before_signature(rows),rows[:1])
        self.assertEqual(item_rows_before_signature([{'pos':'Книга Руководитель организации'}]),[{'pos':'Книга Руководитель организации'}])

    def test_bottle_litre_glyph_and_decimal_recovery(self):
        self.assertEqual(bottle_pack_reading('Пиво БУТ 0.51*12','Пиво БУТ 0 5п*12'),('Пиво БУТ 0,5 л*12',True))
        self.assertEqual(bottle_pack_reading('Пиво БУТ 0.5n°12'),('Пиво БУТ 0,5 л*12',True))
        self.assertEqual(bottle_pack_reading('Пиво БУТ 0.51*12'),('Пиво БУТ 0.51*12',False))
        self.assertEqual(bottle_pack_reading('Пиво БУТ 0.51*12','Пиво БУТ 0 5п*24'),('Пиво БУТ 0.51*12',False))

    def test_quantity_comma_recovery_requires_independent_piece_count(self):
        self.assertEqual(reconcile_package_quantity([Decimal('4000')],['12','12','2','14'],['48000','48,00','45,00']),Decimal('4'))
        self.assertIsNone(reconcile_package_quantity([Decimal('4000')],['12','12'],['45,00']))
        self.assertEqual(reconcile_package_quantity([Decimal('4000')],['12','12'],['48000']),Decimal('4000'))
        self.assertIsNone(reconcile_package_quantity([Decimal('4000')],['12','14'],['48,00']))

    def test_landscape_upd_with_three_quantity_columns(self):
        image=Image.new('RGB',(900,600),'white')
        draw=ImageDraw.Draw(image)
        edges=(40,54,90,170,183,213,256,275,300,322,349,380,411,472,498,521,569,623,637,667,721,747,776,860)
        for y in (180,247,254,272,290):
            draw.line((40,y,860,y),fill='black',width=2)
        draw.line((40,302,623,302),fill='black',width=2)
        for x in edges:
            draw.line((x,180,x,290),fill='black',width=2)
        words=[(65,45,9,'Продавец'),(65,90,9,'Покупатель'),(335,296,9,'Всего'),(445,296,9,'13150,82'),(550,296,9,'2893,18'),(600,296,9,'16044,00')]
        result=split_quantity_grid(image,words)
        self.assertIsNotNone(result)
        self.assertEqual(len(result[3]),3)
        self.assertEqual(result[5][2],(322,349)) # packages, not 349–380 pieces
        self.assertEqual(result[5][-1],(569,623))

    def test_numbered_header_and_item_boundaries(self):
        image=Image.new('RGB',(900,1200),'white')
        draw=ImageDraw.Draw(image)
        for y in (250,305,315,348,381,414,447,460):
            draw.line((44,y,845,y),fill='black',width=2)
        for x in (44,115,135,282,306,328,363,408,430,457,510,563,598,621,671,727,780,845):
            draw.line((x,315,x,447),fill='black',width=2)
        words=[(183,275,12,'Наименование'),(406,265,12,'Количество'),(468,270,12,'Цена'),(140,453,10,'Всего')]
        result=expanded_grid(image,words)
        self.assertIsNotNone(result)
        self.assertEqual(len(result[3]),5)
        self.assertEqual(len(result[5]),7)

    def test_standard_grid_with_one_item_and_split_quantity_label(self):
        image=Image.new('RGB',(900,1260),'white')
        draw=ImageDraw.Draw(image)
        for y in (350,466,480,506,520,534):
            draw.line((45,y,835,y),fill='black',width=2)
        for x in (45,75,99,222,260,285,329,369,423,490,520,564,618,680,750,835):
            draw.line((x,480,x,506),fill='black',width=2)
        words=[(139,380,12,'Наименование'),(348,390,12,'Коли-'),(348,402,12,'чество'),(395,375,12,'Цена'),(100,513,10,'Всего')]
        result=expanded_grid(image,words)
        self.assertIsNotNone(result)
        self.assertEqual(len(result[3]),2)
        self.assertEqual(len(result[5]),7)

    def test_alphanumeric_document_number_on_next_line(self):
        image=Image.new('RGB',(900,1260),'white')
        words=[(135,65,12,'Счет-фактура'),(210,88,12,'АБ000123'),(260,88,12,'от'),
               (290,88,12,'07'),(320,88,12,'ноября'),(360,88,12,'2026')]
        result=invoice_fields(image,words)
        self.assertEqual(result['number'],'АБ000123')
        self.assertEqual(result['date'],'2026-11-07')

    def test_transport_table_without_vat_columns(self):
        image=Image.new('RGB',(900,1260),'white');draw=ImageDraw.Draw(image)
        for y in (283,326,337,357,376,396,424,434,445):draw.line((45,y,840,y),fill='black',width=2)
        for x in (55,113,164,217,264,313,527,566,605,641,684,747,813,839):draw.line((x,337,x,424),fill='black',width=2)
        words=[(344,301,12,'Наименование'),(274,301,12,'Цена'),(699,298,12,'Сумма'),(170,429,12,'Итого')]
        result=transport_grid(image,words)
        self.assertIsNotNone(result)
        self.assertEqual(len(result[3]),5)
        self.assertEqual(len(result[5]),5)

    @staticmethod
    def row(unit,*values):
        return {'unit':unit,'candidates':[[Decimal(v) for v in group] for group in values]}

    def test_document_total_resolves_only_consistent_rows(self):
        a=self.row('бут',['3'],['100'],['300'],['60'],['360'])
        b=self.row('бут',['2'],['50'],['100'],[],['120','130'])
        resolved=resolve_grid_document([a,b],'480','400')
        self.assertEqual(resolved[1][0],tuple(map(Decimal,['2','50','100','20','120'])))
        self.assertEqual(resolved[1][1],('vat',))
        self.assertIsNone(resolve_grid_document([a,b],'481','400'))

    def test_ambiguous_quantity_is_not_silently_selected(self):
        row=self.row('бут',['2','4'],[],['100'],['20'],['120'])
        self.assertIsNone(resolve_grid_document([row],'120','100'))

    def test_quantity_and_gross_without_tax_or_price(self):
        a=self.row('бут',['3'],[],[],[],['120','150'])
        b=self.row('бут',['2','4'],[],[],[],['200'])
        self.assertEqual(resolve_grid_core([a,b],'320'),[(Decimal('3'),Decimal('120')),(None,Decimal('200'))])
        self.assertIsNone(resolve_grid_core([a,b],'321'))
        self.assertIsNone(resolve_grid_core([a,a],'270'))

    def test_document_total_is_hidden_when_lines_do_not_reconcile(self):
        rows=[{'gross':'120.00','needsReview':False},{'gross':'200.00','needsReview':False}]
        self.assertEqual(validate_document_total(rows,'320'), '320')
        self.assertEqual(validate_document_total(rows,'321'), '')
        self.assertTrue(all(row['needsReview'] for row in rows))
        self.assertEqual(validate_document_total([{'gross':''}],'320'), '')

    def test_invalid_inn_is_rejected(self):
        self.assertTrue(valid_inn('7707083893'))
        self.assertFalse(valid_inn('7707083894'))

    def test_delivery_address_is_not_buyer_legal_address(self):
        image=Image.new('RGB',(900,1260),'white')
        words=[(90,150,12,'Грузополучатель'),(300,150,12,'123456,'),(390,150,12,'г. Москва,'),(470,150,12,'ул.'),(540,150,12,'Тестовая,'),(615,150,12,'д. 7'),(690,150,12,'(4)'),
               (90,250,12,'Покупатель'),(300,250,12,'г. Москва,'),(430,250,12,'ул.'),(550,250,12,'Другая,'),(620,250,12,'д. 9')]
        self.assertEqual(delivery_address(image,words),'123456, г. Москва, ул. Тестовая, д. 7')
        self.assertEqual(delivery_address(image,words[7:]),'')
        self.assertEqual(delivery_address(image,[(90,150,12,'Грузополучатель'),(300,150,12,'ул'),(400,150,12,'по'),(500,150,12,'ОКПО'),(600,150,12,'26')]),'')
        reverse=[(90,150,12,'Грузополучатель'),(300,150,12,'127051,'),(390,150,12,'г. Москва,'),(470,150,12,'Петровка'),(540,150,12,'ул.'),(615,150,12,'дом № 26'),(690,150,12,'стр. 3')]
        self.assertEqual(delivery_address(image,reverse),'127051, г. Москва, Петровка ул. дом № 26 стр. 3')
        omitted=[(90,150,12,'Грузополучатель'),(300,150,12,'127051_Москва'),(390,150,12,'г.'),(470,150,12,'Петровка'),(540,150,12,'дом'),(615,150,12,'26')]
        self.assertEqual(delivery_address(image,omitted),'127051 Москва г. Петровка дом 26')


@unittest.skipUnless(shutil.which("tesseract"), "Требуется Tesseract")
class RussianInvoiceTest(unittest.TestCase):
    def test_split_quantity_cells_with_real_ocr(self):
        image=Image.new('RGB',(2700,1800),'white')
        draw=ImageDraw.Draw(image)
        edges=(40,54,90,170,183,213,256,275,300,322,349,380,411,472,498,521,569,623,637,667,721,747,776,860)
        for y in (180,247,254,274,294):
            draw.line((120,y*3,2580,y*3),fill='black',width=4)
        draw.line((120,306*3,623*3,306*3),fill='black',width=4)
        for x in edges:
            draw.line((x*3,540,x*3,882),fill='black',width=4)
        for x in (411,472,521,569,623):
            draw.line((x*3,882,x*3,918),fill='black',width=4)
        font=ImageFont.truetype('DejaVuSans.ttf',23)
        def label(x,y,value):
            draw.text((x*3,y*3),value,font=font,fill='black',anchor='mm')
        for y,values in [(264,('Сок 0,5л*12','упак','12','4','48','100,00','400,00','80,00','480,00')),
                         (284,('Чай 0,5л*12','упак','12','7','84','100,00','700,00','140,00','840,00'))]:
            for x,value in zip((130,287,311,335,364,395,441,545,596),values):label(x,y,value)
        for x,value in [(335,'Всего'),(441,'1100,00'),(545,'220,00'),(596,'1320,00')]:label(x,300,value)
        words=[(65*3,45*3,24,'Продавец'),(65*3,90*3,24,'Покупатель'),(335*3,300*3,24,'Всего'),(441*3,300*3,24,'1100,00'),(545*3,300*3,24,'220,00'),(596*3,300*3,24,'1320,00')]
        layout=split_quantity_grid(image,words)
        self.assertIsNotNone(layout)
        with TemporaryDirectory() as folder:
            rows,total=extract_expanded_rows(image,words,Path(folder)/'cell.png',monotonic()+90,tesseract_options(),layout)
        self.assertEqual([(Decimal(r['qty']),Decimal(r['gross'])) for r in rows],[(Decimal(4),Decimal(480)),(Decimal(7),Decimal(840))])
        self.assertEqual(Decimal(total),Decimal(1320))

    def sample(self):
        try:
            font = ImageFont.truetype("DejaVuSans.ttf", 31)
        except OSError:
            self.skipTest("Для тестовой накладной нужен шрифт DejaVu Sans")
        width = 1600
        image = Image.new("RGB", (width, 1100), "white")
        draw = ImageDraw.Draw(image)

        def label(fraction, y, text):
            draw.text((fraction * width, y), text, fill="black", font=font, anchor="mm")

        label(.081, 100, "Накладная")
        draw.text((250, 100), "№ 48151 от 21.11.2026", fill="black", font=font, anchor="lm")
        label(.072, 180, "Продавец")
        label(.28, 186, "ООО Северный Бар")
        label(.57, 180, "Покупатель:")
        label(.75, 170, 'ООО «Южный Бар»')
        label(.14, 385, "Наименование")
        label(.38, 385, "Цена")
        rows = [(516, "Сироп", 2, 120, 240, 48, 288), (630, "Тоник", 3, 100, 300, 60, 360)]
        for y, item, qty, price, net, vat, gross in rows:
            values = (item, "шт", qty, price, net, vat, gross)
            for fraction, value in zip((.14, .29, .35, .416, .480, .60, .677), values):
                label(fraction, y, str(value))
        label(.15, 767, "Всего")
        label(.677, 767, "648")
        return image

    def check_invoice(self, image, extension, kind):
        with io.BytesIO() as data:
            image.save(data, format=kind, resolution=150)
            result = recognize(f"test.{extension}", data.getvalue())
        self.assertEqual(result["supplier"], "ООО Северный Бар")
        self.assertEqual(result["buyer"], "ООО Южный Бар")
        self.assertEqual(result["date"], "2026-11-21")
        self.assertEqual(result["number"], "48151")
        self.assertEqual(result["total"], "648")
        self.assertEqual(
            [(row["pos"], row["qty"], row["gross"], row["needsReview"]) for row in result["rows"]],
            [("Сироп", "2", "288", False), ("Тоник", "3", "360", False)],
        )

    def test_png_and_rotated_jpeg(self):
        image = self.sample()
        self.check_invoice(image, "png", "PNG")
        self.check_invoice(image.rotate(90, expand=True), "jpg", "JPEG")

    @unittest.skipUnless(shutil.which("pdfinfo") and shutil.which("pdftoppm"), "Требуется Poppler")
    def test_pdf_scan(self):
        self.check_invoice(self.sample(), "pdf", "PDF")

    @unittest.skipUnless(shutil.which("pdfinfo") and shutil.which("pdftoppm"), "Требуется Poppler")
    def test_pdf_payment_total_on_separate_page(self):
        with self.sample() as first, Image.new("RGB", first.size, "white") as second, io.BytesIO() as data:
            ImageDraw.Draw(first).rectangle((0, 705, 1600, 820), fill="white")
            draw = ImageDraw.Draw(second)
            font = ImageFont.truetype("DejaVuSans.ttf", 31)
            draw.text((120, 765), "Всего к оплате", fill="black", font=font)
            draw.text((1000, 765), "648,00", fill="black", font=font)
            draw.text((120, 805), "Руководитель", fill="black", font=font)
            first.save(data, format="PDF", resolution=150, save_all=True, append_images=[second])
            result = recognize("separate-total.pdf", data.getvalue())
        self.assertEqual(len(result["rows"]), 2)
        self.assertEqual(result["total"], "648.00")

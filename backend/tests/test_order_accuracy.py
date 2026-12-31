"""Regression coverage for merchant email parsing; all fixtures are synthetic."""
import base64
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order_accuracy import (
    confirmed_order_id, confirmed_price, confirmed_status, email_body,
    explicit_products, gmail_date, merge_by_evidence,
    money_fields, merchant_from_sender, parse_order_message, confirmed_event,
)


def item(mid, platform, order_id, name, date, status):
    return SimpleNamespace(
        message_id=mid, platform=platform, order_id=order_id,
        product_name=name, email_date=date, status=status,
        price=None, order_date=None, expected_delivery=None,
        actual_delivery=None, quantity=1,
    )


class EmailAccuracyTests(unittest.TestCase):
    def test_old_out_for_delivery_never_becomes_delivered(self):
        self.assertEqual(confirmed_status("Amazon: out for delivery", ""), "Out for Delivery")

    def test_shipping_states_and_explicit_delivery(self):
        self.assertEqual(confirmed_status("Flipkart: your order has been shipped"), "Shipped")
        self.assertEqual(confirmed_status("Myntra: your order has been delivered"), "Delivered")
        self.assertEqual(confirmed_status("Meesho: order confirmed"), "Ordered")
        self.assertEqual(confirmed_status("AJIO: your order is out for delivery"), "Out for Delivery")
        self.assertEqual(confirmed_status("Nykaa: shipment dispatched"), "Shipped")

    def test_no_price_from_order_number_or_dates(self):
        self.assertIsNone(confirmed_price("Order ID: OD123456789, delivery 12/11/2026"))
        self.assertEqual(confirmed_price("Price: ₹1,299.00"), 1299.0)
        self.assertIsNone(confirmed_price("Grand Total: 849.50"))
        self.assertEqual(money_fields("Grand Total: 849.50")["order_total"], 849.5)
        self.assertIsNone(confirmed_price("Your OTP is 123456"))

    def test_order_id_requires_explicit_label(self):
        self.assertEqual(confirmed_order_id("Order ID: OD123456789"), "OD123456789")
        self.assertEqual(confirmed_order_id("Order # 123-1234567-1234567"), "123-1234567-1234567")
        self.assertIsNone(confirmed_order_id("Shipment AWB123456789"))

    def test_distinct_merchants_cannot_merge(self):
        orders = [
            item("a", "Amazon", "AB12345", "Shirt", "2026-11-01T10:00:00+00:00", "Ordered"),
            item("b", "Flipkart", "AB12345", "Shirt", "2026-11-03T10:00:00+00:00", "Delivered"),
        ]
        self.assertEqual(len(merge_by_evidence(orders)), 2)

    def test_same_product_without_id_not_merged(self):
        orders = [
            item("a", "Meesho", None, "Kurta", "2026-11-01T10:00:00+00:00", "Ordered"),
            item("b", "Meesho", None, "Kurta", "2026-11-02T10:00:00+00:00", "Shipped"),
        ]
        self.assertEqual(len(merge_by_evidence(orders)), 2)

    def test_status_tracks_latest_confirmed_email(self):
        orders = [
            item("new", "Amazon", "123-1234567-1234567", "Book", "2026-11-04T10:00:00+00:00", "Shipped"),
            item("old", "Amazon", "123-1234567-1234567", "Book", "2026-11-02T10:00:00+00:00", "Ordered"),
        ]
        merged = merge_by_evidence(orders)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].status, "Shipped")

    def test_utc_gmail_dates(self):
        self.assertEqual(gmail_date("1762603200000"), "2025-11-08T12:00:00+00:00")
        self.assertEqual(gmail_date(None, "Sat, 08 Nov 2025 17:30:00 +0530"), "2025-11-08T12:00:00+00:00")

    def test_nested_html_only_email(self):
        raw = "<html><style>.hide{display:none}</style><div>Items Ordered:</div><table><tr><td>Blue shirt</td></tr><tr><td>Black jeans</td></tr></table></html>"
        data = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
        body = email_body({"mimeType": "multipart/mixed", "parts": [
            {"mimeType": "multipart/alternative", "parts": [
                {"mimeType": "text/html", "body": {"data": data}}
            ]}
        ]})
        self.assertIn("Blue shirt", body)
        self.assertIn("Black jeans", body)
        self.assertNotIn("display:none", body)

    def test_multiple_products(self):
        body = "Items Ordered:\nCotton kurta\nDenim jeans\nSubtotal: ₹1,299\n"
        self.assertEqual(explicit_products(body), ["Cotton kurta", "Denim jeans"])


class EvidencePipelineTests(unittest.TestCase):
    def parse(self, subject, body, sender="orders@myntra.com", mid="m1", date="2026-12-01T10:00:00+00:00"):
        return parse_order_message(mid, subject, sender, date, body)

    def records(self, rows):
        return [SimpleNamespace(**{"unassigned_events": [], **row}) for row in rows]

    def test_promotions_and_spoofed_domains_do_not_create_orders(self):
        self.assertEqual(self.parse("Shop now and save 50%", "Price: ₹200"), [])
        self.assertEqual(self.parse("Order confirmed", "Order ID: ABC12345", "Myntra <orders@myntra.com.attacker.example>"), [])
        self.assertEqual(self.parse("Order confirmed", "Order ID: ABC12345", "Myntra <orders@random.example>"), [])
        self.assertIsNone(merchant_from_sender("mail@amazonses.com"))

    def test_savana_candidate_domain_and_other_merchants(self):
        for domain, merchant in [("savana.com", "Savana"), ("amazon.in", "Amazon"),
                                 ("flipkart.com", "Flipkart"), ("myntra.com", "Myntra"),
                                 ("nykaa.com", "Nykaa"), ("meeshomails.com", "Meesho"),
                                 ("ajio.com", "Ajio"), ("tirabeauty.com", "Tira")]:
            with self.subTest(merchant=merchant):
                rows = self.parse("Order confirmed", "Order ID: ABC12345\nProduct: Cotton shirt", f"orders@{domain}")
                self.assertEqual(rows[0]["platform"], merchant)

    def test_mrp_shipping_discount_and_total_not_item_price(self):
        text = "MRP: ₹2499\nShipping: ₹40\nDiscount: ₹200\nItem Price: ₹999\nGrand Total: ₹1039"
        self.assertEqual(money_fields(text), {"price": 999, "shipping_charge": 40, "discount": 200, "order_total": 1039})
        self.assertIsNone(confirmed_price("Save ₹200"))
        self.assertEqual(money_fields("Paid: ₹899"), {"order_total": 899})
        self.assertEqual(confirmed_price("Price: ₹0"), 0)
        self.assertIsNone(confirmed_price("Price: ₹12.345"))

    def test_negative_future_and_policy_status(self):
        for subject in ("Do not cancel your order", "Your order has not been delivered",
                        "Your order will be delivered tomorrow", "If your item is delivered"):
            self.assertIsNone(confirmed_status(subject))
        self.assertEqual(confirmed_status("Delivered: shoes"), "Delivered")
        self.assertIsNone(confirmed_status("Refund initiated"))
        self.assertEqual(confirmed_event("Refund initiated")[0], "refund_initiated")
        self.assertEqual(confirmed_event("Return requested")[0], "return_requested")
        self.assertIsNone(confirmed_status("Return requested"))
        self.assertIsNone(confirmed_status("", "Order confirmed\nYour order has been delivered"))

    def test_id_conflicts_not_guessed(self):
        self.assertEqual(confirmed_order_id("Order ID: AB_123456"), "AB_123456")
        self.assertIsNone(confirmed_order_id("Order ID: ABC1234\nOrder # XYZ1234"))
        self.assertEqual(self.parse("Order confirmed", "Order ID: ABC1234\nOrder # XYZ1234\nProduct: Shirt"), [])

    def test_missing_price_quantity_delivery_date_stay_unknown(self):
        rows = self.parse("Your order has been delivered", "Order ID: ABC12345\nProduct: Shirt")
        self.assertIsNone(rows[0]["actual_delivery"])
        self.assertIsNone(rows[0]["quantity"])
        self.assertIsNone(rows[0]["price"])

    def test_explicit_delivery_date(self):
        rows = self.parse("Your order has been delivered", "Order ID: ABC12345\nProduct: Shirt\nDelivered on 2 December 2026")
        self.assertEqual(rows[0]["actual_delivery"], "2026-12-02")

    def test_multiple_items_keep_price_quantity_and_variants(self):
        body = ("Order ID: ABC12345\nItems Ordered:\n"
                "Cotton shirt - Black | Item Price: ₹799 | Qty: 1\n"
                "Denim jeans - Blue | Item Price: ₹1199 | Qty: 2\n"
                "Grand Total: ₹3197")
        rows = self.parse("Order confirmed", body)
        self.assertEqual([(r["product_name"], r["price"], r["quantity"]) for r in rows],
                         [("Cotton shirt - Black", 799, 1), ("Denim jeans - Blue", 1199, 2)])
        self.assertEqual([r["order_total"] for r in rows], [3197, 3197])

    def test_order_total_never_copied_as_item_price(self):
        rows = self.parse("Order confirmed", "Order ID: ABC12345\nItems Ordered:\nShirt\nJeans\nGrand Total: ₹1998")
        self.assertEqual([r["price"] for r in rows], [None, None])

    def test_shipping_message_repeating_original_items_not_applied_to_all(self):
        rows = self.parse("Shipment delivered", "Order ID: ABC12345\nItems Ordered:\nShirt\nJeans")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["product_name"])

    def test_order_id_only_update_does_not_overwrite_multiple_items(self):
        rows = self.parse("Order confirmed", "Order ID: ABC12345\nItems Ordered:\nShirt\nJeans")
        rows += self.parse("Shipment delivered", "Order ID: ABC12345", mid="m2", date="2026-12-02T10:00:00+00:00")
        merged = merge_by_evidence(self.records(rows))
        self.assertEqual(len(merged), 2)
        for entry in merged:
            self.assertEqual(entry.status, "Ordered")
            self.assertEqual(entry.unassigned_events[0]["status"], "Delivered")

    def test_item_id_matches_changed_product_name(self):
        rows = self.parse("Order confirmed", "Order ID: ABC12345\nProduct: Black oversized shirt\nItem ID: I12345\nPrice: ₹799")
        rows += self.parse("Your item has been shipped", "Order ID: ABC12345\nProduct: Black shirt\nItem ID: I12345", mid="m2", date="2026-12-02T10:00:00+00:00")
        merged = merge_by_evidence(self.records(rows))
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].price, 799)
        self.assertEqual(merged[0].status, "Shipped")

    def test_two_same_name_items_remain_separate(self):
        rows = self.parse("Order confirmed", "Order ID: ABC12345\nItems Ordered:\nShirt\nShirt\nGrand Total: ₹1000")
        merged = merge_by_evidence(self.records(rows))
        self.assertEqual(len(merged), 2)

    def test_pending_return_does_not_overwrite_delivered(self):
        rows = self.parse("Your item has been delivered", "Order ID: ABC12345\nProduct: Shirt")
        rows += self.parse("Return requested", "Order ID: ABC12345\nProduct: Shirt", mid="m2", date="2026-12-02T10:00:00+00:00")
        merged = merge_by_evidence(self.records(rows))
        self.assertEqual(merged[0].status, "Delivered")
        self.assertEqual(merged[0].event_type, "return_requested")

    def test_date_and_price_survive_shipping_update(self):
        rows = self.parse("Order confirmed", "Order ID: ABC12345\nProduct: Shirt\nPrice: ₹799\nOrder date: 1 December 2026")
        rows += self.parse("Your item has been shipped", "Order ID: ABC12345\nProduct: Shirt", mid="m2", date="2026-12-02T10:00:00+00:00")
        merged = merge_by_evidence(self.records(rows))
        self.assertEqual((merged[0].price, merged[0].order_date, merged[0].status), (799, "2026-12-01", "Shipped"))

    def test_quoted_history_and_forwarded_messages_ignored(self):
        rows = self.parse("Sale", "Save today\n-----Original Message-----\nOrder confirmed\nOrder ID: ABC12345")
        self.assertEqual(rows, [])
        self.assertEqual(self.parse("Fwd: Order confirmed", "Order ID: ABC12345"), [])

    def test_attachment_and_html_quoted_content_excluded(self):
        encoded = lambda value: base64.urlsafe_b64encode(value.encode()).decode()
        payload = {"mimeType": "multipart/mixed", "parts": [
            {"mimeType": "text/html", "body": {"data": encoded("<div>Order ID: ABC12345</div><blockquote>Your order has been delivered</blockquote>")}},
            {"mimeType": "text/plain", "filename": "other.txt", "body": {"data": encoded("Price: ₹777")}},
        ]}
        body = email_body(payload)
        self.assertIn("ABC12345", body)
        self.assertNotIn("delivered", body)
        self.assertNotIn("777", body)

    def test_html_table_columns_keep_item_values_separate(self):
        html = ("<div>Order ID: ABC12345</div><table>"
                "<tr><th>Product</th><th>Item Price</th><th>Qty</th></tr>"
                "<tr><td>Black shirt</td><td>₹799</td><td>1</td></tr>"
                "<tr><td>Blue jeans</td><td>₹1199</td><td>2</td></tr>"
                "<tr><td>Grand Total</td><td>₹3197</td></tr></table>")
        body = email_body({"mimeType": "text/html", "body": {"data": base64.urlsafe_b64encode(html.encode()).decode()}})
        rows = self.parse("Order confirmed", body)
        self.assertEqual([(r["product_name"], r["price"], r["quantity"]) for r in rows],
                         [("Black shirt", 799, 1), ("Blue jeans", 1199, 2)])
        self.assertEqual(rows[0]["order_total"], 3197)

    def test_common_subject_item_extraction(self):
        rows = self.parse("Shipped: Black shirt", "Order ID: ABC12345")
        self.assertEqual((rows[0]["product_name"], rows[0]["status"]), ("Black shirt", "Shipped"))
        rows = self.parse("Your Amazon.in order of Black shirt has shipped", "Order ID: ABC12345", sender="auto-confirm@amazon.in")
        self.assertEqual((rows[0]["product_name"], rows[0]["status"]), ("Black shirt", "Shipped"))

    def test_duplicate_gmail_message_is_idempotent(self):
        rows = self.parse("Order confirmed", "Order ID: ABC12345\nItems Ordered:\nShirt\nShirt")
        self.assertEqual(len(merge_by_evidence(self.records(rows + rows))), 2)


if __name__ == "__main__":
    unittest.main()

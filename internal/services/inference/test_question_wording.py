"""A question may use other words than the record. The answer check must keep a supported
answer then, and still reject invented facts and facts about another identifier."""
import time
import unittest

import service

HR = ["New hires get 25 days of paid holiday a year, and up to 5 unused days carry over until 31 March.",
      "Parental leave is 20 weeks at full salary for every employee."]
SHOP = ["Our refund window is 30 days from delivery. Items must be unused and in original packaging.",
        "Orders over 60 euros ship free."]
CLINIC = ["Parking behind the building is reserved for staff.",
          "Appointments can be cancelled free of charge up to 24 hours ahead."]
ITEMS = ["The sorting label rl-ya8fe7 is on item-lovenox-7836.", "Item item-rimi-5556 has routing label rl-kvc4kb."]


def ground(texts, question, answer):
    return service.ground_answer(answer, question, [(i, {"id": str(i), "text": t}) for i, t in enumerate(texts)])


class QuestionWordingTests(unittest.TestCase):
    def test_supported_answers_are_kept(self):
        for texts, q, a, cited in (
                (HR, "How much vacation do I get per year?", "New hires get 25 days of paid holiday a year [1].", "0"),
                (SHOP, "How long do customers have to return an item?",
                 "Customers have 30 days from delivery to return an item [1].", "0"),
                (SHOP, "My basket is 80 euros. Is delivery free?",
                 "Yes, delivery is free because orders over 60 euros ship free [2].", "1"),
                (CLINIC, "Can patients park behind the building?",
                 "No, patients cannot park behind the building because that parking is reserved for staff [1].", "0"),
                (ITEMS, "What routing label belongs to item item-lovenox-7836?",
                 "The routing label that belongs to item-lovenox-7836 is rl-ya8fe7 [1].", "0")):
            with self.subTest(q=q):
                out = ground(texts, q, a)
                self.assertFalse(out["abstained"], out)
                self.assertEqual([c["context_id"] for c in out["citations"]], [cited])

    def test_unsupported_answers_are_rejected(self):
        for texts, q, a in (
                (HR, "How many sick days are employees entitled to?", "Employees are entitled to 12 sick days a year [1]."),
                (SHOP, "How long do customers have to return an item?",
                 "Customers have 60 days from delivery to return an item [1]."),
                (CLINIC, "Can patients park behind the building?",
                 "Parking behind the building is not reserved for staff [1]."),
                (ITEMS, "What routing label belongs to item item-lovenox-7836?",
                 "Item item-lovenox-7836 has routing label rl-kvc4kb [2]."),
                (ITEMS, "What routing label belongs to item item-nowhere-1?",
                 "Item item-nowhere-1 has routing label rl-kvc4kb [2].")):
            with self.subTest(q=q, a=a):
                self.assertTrue(ground(texts, q, a)["abstained"])

    def test_a_name_in_no_record_is_missing_but_a_date_is_not(self):
        shown = [(0, {"id": "0", "text": "Support is open Monday to Friday."})]
        self.assertEqual(service.missing_subjects("Can I get help on a Saturday?", shown), [])
        self.assertEqual(service.missing_subjects("What did the Varnholt choir sing?", shown), ["varnhol"])

    def test_plain_numbers_are_not_identifiers(self):
        self.assertEqual(service.question_identifiers("What do I pay on a 25 euro order in 2026?"), set())
        self.assertEqual(service.question_identifiers("Is KX-4471 on item-29?"), {"kx-4471", "item-29"})

    def test_long_questions_stay_cheap(self):
        for q in ("1" * 200_000, "1-" * 100_000, "Ab " * 60_000):
            start = time.process_time()
            service.missing_subjects(q, [(0, {"id": "0", "text": "x " * 1000})])
            self.assertLess(time.process_time() - start, 2.0)


if __name__ == "__main__":
    unittest.main()

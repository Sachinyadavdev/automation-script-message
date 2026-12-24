import json
import unittest

from referral_sender.templating import (
    compute_greeting_name,
    extract_placeholders,
    has_unresolved_placeholders,
    render_template,
    resolve_message_for_contact,
)


class TestTemplating(unittest.TestCase):
    def test_basic_and_double_brace_rendering(self):
        tpl = "Hi {first_name}, excited about {{company}} and {role|Engineering}."
        res = render_template(tpl, {"first_name": "Priya", "company": "Acme", "role": ""})
        self.assertTrue(res.is_valid)
        self.assertEqual(res.text, "Hi Priya, excited about Acme and Engineering.")
        self.assertEqual(res.missing_keys, [])

    def test_nested_fallback(self):
        tpl = "Hi {first_name}, {custom_note|I admire what {company} is building!}"
        res = render_template(tpl, {"first_name": "Arjun", "company": "Northstar AI", "custom_note": ""})
        self.assertTrue(res.is_valid)
        self.assertEqual(res.text, "Hi Arjun, I admire what Northstar AI is building!")

    def test_missing_key_flagged(self):
        res = render_template("Hi {first_name} at {company}", {"first_name": "Maya"})
        self.assertFalse(res.is_valid)
        self.assertEqual(res.missing_keys, ["company"])
        self.assertIn("{company}", has_unresolved_placeholders(res.text))

    def test_extract_placeholders(self):
        tpl = "Hi {first_name}, {custom_note|saw {{company}} ({job_link|careers page})}!"
        self.assertEqual(
            extract_placeholders(tpl),
            ["first_name", "custom_note", "company", "job_link"],
        )

    def test_resolve_prefers_custom_message_and_extra_fields(self):
        contact = {
            "first_name": "Maya",
            "company": "BrightCloud",
            "custom_message": "Hey {first_name}, custom note about {team_name}!",
            "extra_json": json.dumps({"team_name": "Infra"}),
        }
        res = resolve_message_for_contact(contact, "Default {first_name}", prefer_custom_message=True)
        self.assertEqual(res.source, "custom_message")
        self.assertEqual(res.text, "Hey Maya, custom note about Infra!")

        res_tpl = resolve_message_for_contact(contact, "Default {first_name}", prefer_custom_message=False)
        self.assertEqual(res_tpl.source, "template")
        self.assertEqual(res_tpl.text, "Default Maya")

    def test_compute_greeting_name(self):
        self.assertEqual(compute_greeting_name("Er.Rahul"), "Rahul")
        self.assertEqual(compute_greeting_name("Adv. Amit"), "Amit")
        self.assertEqual(compute_greeting_name("A. Sanjana"), "Sanjana")
        self.assertEqual(compute_greeting_name("KULDEEP KUMAR"), "Kuldeep")
        self.assertEqual(compute_greeting_name("HEMADRI"), "Hemadri")
        # Must NOT strip prefixes from normal names without dot/space
        self.assertEqual(compute_greeting_name("Erik"), "Erik")
        self.assertEqual(compute_greeting_name("Drew"), "Drew")
        self.assertEqual(compute_greeting_name("Sriram"), "Sriram")


if __name__ == "__main__":
    unittest.main()
